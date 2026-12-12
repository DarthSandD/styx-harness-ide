"""Recipes and the DAG runner (Stage 5).

A recipe is a validated, reusable task definition: typed params,
instructions, a tool allowlist, steps with dependencies, optional
sub-recipes, verifier shell checks with retry, and an optional
JSON response schema. Recipes live in the profile recipes
directory (<profile-home>/recipes/*.yaml or *.json) and can also
be loaded from a path.

The standard library has no YAML parser, so this module carries a
bounded YAML subset parser: block maps, block lists, flow lists
and maps of scalars, quoted and plain scalars, literal and folded
block strings, comments. Anchors, tags, multi-document files,
tabs, and anything else outside the subset raise a clear error
with the line number. JSON recipes are accepted as-is. The subset
covers recipe files comfortably; it is not a general YAML library
and does not pretend to be.

Execution is a deterministic DAG runner: steps run in topological
order (dependencies first, declaration order as tiebreak, optional
parallel batches for independent steps), cycles are a validation
error, and each step is an agent task whose tool allowlist is the
recipe allowlist capped by the parent permissions. Declaring a
tool in a recipe grants nothing the parent does not already have.

Verifiers are shell checks the operator wrote in the recipe. They
run after a step (or after the whole recipe) in the workspace.
A failing verifier retries its step up to the configured count,
feeding the verifier output back into the retry prompt, and then
fails honestly: the run record says failed, with the check output,
never a quiet pass. Verifier commands are operator configuration,
like hooks; they are not model input, and the hard floor still
applies to what the agent itself may do.

Every run is recorded as JSON under
<profile-home>/recipes/runs/ with per-step status, attempts,
verifier results, and the final response.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

RECIPE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PARAM_TYPES = ("string", "number", "integer", "boolean", "enum")
ON_FAILURE = ("fail", "continue")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- bounded YAML subset parser -------------------------------------------


class YamlSubsetError(ValueError):
    pass


def _strip_comment(line: str) -> str:
    in_single = in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            if index == 0 or line[index - 1] in " \t":
                return line[:index].rstrip()
    return line.rstrip()


def _yaml_scalar(text: str, line_no: int):
    text = text.strip()
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            return json.loads(text)
        except ValueError:
            raise YamlSubsetError(
                "line %d: invalid double-quoted string" % line_no)
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_yaml_scalar(part, line_no)
                for part in _split_flow(inner, line_no)]
    if text.startswith("{") and text.endswith("}"):
        inner = text[1:-1].strip()
        result = {}
        if inner:
            for part in _split_flow(inner, line_no):
                if ":" not in part:
                    raise YamlSubsetError(
                        "line %d: flow map entry %r needs key: value"
                        % (line_no, part))
                key, _, value = part.partition(":")
                result[str(_yaml_scalar(key, line_no))] = \
                    _yaml_scalar(value, line_no)
        return result
    if text[0] in "&*!|>%@`":
        raise YamlSubsetError(
            "line %d: %r is outside the supported YAML subset "
            "(no anchors, tags, or directives); use plain maps, "
            "lists, scalars, and block strings" % (line_no, text[:20]))
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def _split_flow(inner: str, line_no: int) -> list[str]:
    parts, depth, current = [], 0, []
    in_single = in_double = False
    for char in inner:
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            elif char == "," and depth == 0:
                parts.append("".join(current).strip())
                current = []
                continue
        current.append(char)
    if in_single or in_double or depth != 0:
        raise YamlSubsetError(
            "line %d: unbalanced flow collection" % line_no)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_yaml_subset(text: str):
    """Parse the bounded YAML subset. Raises YamlSubsetError."""
    raw_lines = text.splitlines()
    lines = []  # (indent, content, line_no)
    index = 0
    while index < len(raw_lines):
        raw = raw_lines[index]
        line_no = index + 1
        index += 1
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raise YamlSubsetError(
                "line %d: tabs are not supported for indentation; "
                "use spaces" % line_no)
        stripped = _strip_comment(raw)
        if not stripped.strip():
            continue
        if stripped.strip() in ("---", "..."):
            raise YamlSubsetError(
                "line %d: multi-document YAML is outside the "
                "supported subset" % line_no)
        indent = len(stripped) - len(stripped.lstrip(" "))
        content = stripped.strip()
        # Block strings: key: | or key: > (with optional -/+).
        match = re.match(r"^([^:]+):\s*([|>])([+-]?)\s*$", content)
        if match:
            key = match.group(1).strip().strip('"').strip("'")
            style = match.group(2)
            block = []
            block_indent = None
            while index < len(raw_lines):
                nxt = raw_lines[index]
                if nxt.strip():
                    nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                    if block_indent is None:
                        if nxt_indent <= indent:
                            break
                        block_indent = nxt_indent
                    if nxt_indent < block_indent:
                        break
                    block.append(nxt[block_indent:])
                else:
                    block.append("")
                index += 1
            while block and block[-1] == "":
                block.pop()
            if style == "|":
                value = "\n".join(block)
            else:
                value = " ".join(part.strip() for part in block)
            if match.group(3) != "-":
                value += "\n"
            lines.append((indent, ("__block__", key, value), line_no))
            continue
        lines.append((indent, content, line_no))
    if not lines:
        return {}
    value, pos = _parse_block(lines, 0, lines[0][0])
    if pos != len(lines):
        raise YamlSubsetError(
            "line %d: unexpected content %r (check indentation)"
            % (lines[pos][2], str(lines[pos][1])[:40]))
    return value


def _parse_block(lines, pos, indent):
    if pos >= len(lines):
        return None, pos
    first = lines[pos][1]
    if isinstance(first, str) and (first == "-" or
                                   first.startswith("- ")):
        return _parse_list(lines, pos, indent)
    return _parse_map(lines, pos, indent)


def _parse_map(lines, pos, indent):
    result = {}
    while pos < len(lines):
        line_indent, content, line_no = lines[pos]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise YamlSubsetError(
                "line %d: unexpected indentation" % line_no)
        if isinstance(content, tuple):
            _tag, key, value = content
            result[key] = value
            pos += 1
            continue
        if content == "-" or content.startswith("- "):
            break
        if ":" not in content:
            raise YamlSubsetError(
                "line %d: expected 'key: value', got %r"
                % (line_no, content[:40]))
        key, _, rest = content.partition(":")
        key = key.strip().strip('"').strip("'")
        if not key:
            raise YamlSubsetError("line %d: empty key" % line_no)
        rest = rest.strip()
        pos += 1
        if rest:
            result[key] = _yaml_scalar(rest, line_no)
        elif pos < len(lines) and lines[pos][0] > indent:
            result[key], pos = _parse_block(
                lines, pos, lines[pos][0])
        elif pos < len(lines) and lines[pos][0] == indent and \
                isinstance(lines[pos][1], str) and \
                (lines[pos][1] == "-" or
                 lines[pos][1].startswith("- ")):
            # YAML allows a block list at the parent indent.
            result[key], pos = _parse_list(lines, pos, indent)
        else:
            result[key] = None
    return result, pos


def _parse_list(lines, pos, indent):
    result = []
    while pos < len(lines):
        line_indent, content, line_no = lines[pos]
        if line_indent != indent or not isinstance(content, str) \
                or not (content == "-" or content.startswith("- ")):
            break
        rest = content[1:].strip()
        pos += 1
        if not rest:
            if pos < len(lines) and lines[pos][0] > indent:
                value, pos = _parse_block(lines, pos, lines[pos][0])
                result.append(value)
            else:
                result.append(None)
            continue
        if ":" in rest and not rest.startswith(
                ('"', "'", "[", "{")):
            # Inline first key of a map item: rewrite as a map line
            # at a virtual indent and parse the map from there.
            virtual = indent + 2
            sub = [(virtual, rest, line_no)]
            while pos < len(lines) and lines[pos][0] > indent:
                sub.append(lines[pos])
                pos += 1
            value, consumed = _parse_map(sub, 0, virtual)
            if consumed != len(sub):
                raise YamlSubsetError(
                    "line %d: unexpected content in list item"
                    % sub[consumed][2])
            result.append(value)
        else:
            result.append(_yaml_scalar(rest, line_no))
    return result, pos


# -- recipe schema ----------------------------------------------------------


def validate_recipe(data, source: str = "") -> dict:
    """Validate and normalize a recipe dict. Raises ValueError."""
    if not isinstance(data, dict):
        raise ValueError("recipe %s must be a mapping" % source)
    recipe = dict(data)
    name = str(recipe.get("name", "") or "").strip()
    if not RECIPE_NAME_RE.match(name):
        raise ValueError(
            "recipe name %r is invalid: lowercase letters, digits, "
            "dash, underscore" % name)
    recipe["name"] = name
    recipe["description"] = str(recipe.get("description", "") or "")
    recipe["instructions"] = str(recipe.get("instructions", "") or "")
    tools = recipe.get("tools") or []
    if not isinstance(tools, list) or \
            not all(isinstance(t, str) for t in tools):
        raise ValueError("recipe %s tools must be a list of names"
                         % name)
    recipe["tools"] = list(tools)

    params = recipe.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("recipe %s params must be a mapping" % name)
    normalized_params = {}
    for param_name, spec in params.items():
        if not isinstance(spec, dict):
            spec = {"type": "string", "default": spec}
        param_type = str(spec.get("type", "string") or "string")
        if param_type not in PARAM_TYPES:
            raise ValueError(
                "recipe %s param %s type must be one of: %s"
                % (name, param_name, ", ".join(PARAM_TYPES)))
        entry = {"type": param_type,
                 "required": bool(spec.get("required", False)),
                 "description": str(spec.get("description", "") or "")}
        if "default" in spec:
            entry["default"] = spec["default"]
        if param_type == "enum":
            choices = spec.get("choices") or []
            if not choices:
                raise ValueError(
                    "recipe %s param %s is enum but has no choices"
                    % (name, param_name))
            entry["choices"] = list(choices)
        normalized_params[str(param_name)] = entry
    recipe["params"] = normalized_params

    steps = recipe.get("steps") or []
    if not steps and not recipe["instructions"]:
        raise ValueError(
            "recipe %s needs instructions or at least one step" % name)
    if not isinstance(steps, list):
        raise ValueError("recipe %s steps must be a list" % name)
    normalized_steps = []
    seen_ids = set()
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("recipe %s steps must be mappings" % name)
        step_id = str(step.get("id", "") or "").strip()
        if not step_id or step_id in seen_ids:
            raise ValueError(
                "recipe %s step id %r is missing or duplicated"
                % (name, step_id))
        seen_ids.add(step_id)
        kind_count = sum(1 for kind in ("task", "recipe")
                         if str(step.get(kind, "") or "").strip())
        if kind_count != 1:
            raise ValueError(
                "recipe %s step %s needs exactly one of task or "
                "recipe (sub-recipe)" % (name, step_id))
        depends = step.get("depends_on") or []
        if isinstance(depends, str):
            depends = [depends]
        on_failure = str(step.get("on_failure", "fail") or "fail")
        if on_failure not in ON_FAILURE:
            raise ValueError(
                "recipe %s step %s on_failure must be fail or "
                "continue" % (name, step_id))
        normalized_steps.append({
            "id": step_id,
            "task": str(step.get("task", "") or ""),
            "recipe": str(step.get("recipe", "") or ""),
            "params": step.get("params") or {},
            "depends_on": [str(d) for d in depends],
            "tools": [str(t) for t in (step.get("tools") or [])],
            "verifier": _validate_verifier(
                step.get("verifier"), name, step_id),
            "retries": int(step.get("retries", 0) or 0),
            "on_failure": on_failure,
        })
        if normalized_steps[-1]["retries"] < 0:
            raise ValueError("recipe %s step %s retries cannot be "
                             "negative" % (name, step_id))
    for step in normalized_steps:
        for dependency in step["depends_on"]:
            if dependency not in seen_ids:
                raise ValueError(
                    "recipe %s step %s depends on unknown step %r"
                    % (name, step["id"], dependency))
    recipe["steps"] = normalized_steps
    topo_order(recipe)  # cycle check at validation time
    recipe["verifier"] = _validate_verifier(
        recipe.get("verifier"), name, "")
    recipe["retries"] = int(recipe.get("retries", 0) or 0)
    schema = recipe.get("response_schema")
    if schema is not None and not isinstance(schema, dict):
        raise ValueError(
            "recipe %s response_schema must be a JSON Schema object"
            % name)
    recipe["response_schema"] = schema
    recipe["source"] = source
    return recipe


def _validate_verifier(verifier, recipe_name, step_id):
    if verifier is None:
        return None
    if isinstance(verifier, str):
        verifier = {"command": verifier}
    if not isinstance(verifier, dict) or \
            not str(verifier.get("command", "") or "").strip():
        raise ValueError(
            "recipe %s step %s verifier needs a command"
            % (recipe_name, step_id or "(recipe)"))
    return {
        "command": str(verifier["command"]),
        "timeout_seconds": float(
            verifier.get("timeout_seconds", 60) or 60),
        "expect_exit": int(verifier.get("expect_exit", 0) or 0),
    }


def topo_order(recipe: dict) -> list[list[dict]]:
    """Steps grouped into dependency levels, declaration order kept.

    Raises ValueError on a cycle, naming the steps involved.
    """
    steps = recipe.get("steps") or []
    by_id = {step["id"]: step for step in steps}
    done: set = set()
    levels: list[list[dict]] = []
    remaining = list(steps)
    while remaining:
        level = [step for step in remaining
                 if all(dep in done for dep in step["depends_on"])]
        if not level:
            raise ValueError(
                "recipe %s has a dependency cycle involving: %s"
                % (recipe.get("name", "?"),
                   ", ".join(step["id"] for step in remaining)))
        levels.append(level)
        done.update(step["id"] for step in level)
        remaining = [step for step in remaining
                     if step["id"] not in done]
    return levels


def resolve_params(recipe: dict, provided: dict | None) -> dict:
    """Apply defaults and type-check provided params."""
    provided = dict(provided or {})
    unknown = sorted(set(provided) - set(recipe["params"]))
    if unknown:
        raise ValueError(
            "recipe %s has no param(s): %s (declared: %s)"
            % (recipe["name"], ", ".join(unknown),
               ", ".join(sorted(recipe["params"])) or "none"))
    resolved = {}
    for name, spec in recipe["params"].items():
        if name in provided:
            value = provided[name]
        elif "default" in spec:
            value = spec["default"]
        elif spec["required"]:
            raise ValueError(
                "recipe %s param %s is required" % (recipe["name"],
                                                    name))
        else:
            continue
        resolved[name] = _coerce_param(recipe["name"], name, spec,
                                       value)
    return resolved


def _coerce_param(recipe_name, name, spec, value):
    kind = spec["type"]
    try:
        if kind == "string":
            if isinstance(value, (dict, list)):
                raise ValueError("not a string")
            return str(value)
        if kind == "integer":
            if isinstance(value, bool):
                raise ValueError("not an integer")
            return int(value)
        if kind == "number":
            if isinstance(value, bool):
                raise ValueError("not a number")
            return float(value)
        if kind == "boolean":
            if isinstance(value, bool):
                return value
            if str(value).strip().lower() in ("true", "1", "yes"):
                return True
            if str(value).strip().lower() in ("false", "0", "no"):
                return False
            raise ValueError("not a boolean")
        if kind == "enum":
            if value not in spec["choices"]:
                raise ValueError(
                    "must be one of: %s"
                    % ", ".join(str(c) for c in spec["choices"]))
            return value
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "recipe %s param %s must be %s (got %r): %s"
            % (recipe_name, name, kind, value, exc))
    return value


def render_template(text: str, params: dict) -> str:
    """Substitute {{param}} placeholders. Unknown names error."""
    def replace(match):
        key = match.group(1).strip()
        if key not in params:
            raise ValueError(
                "template placeholder {{%s}} has no param value"
                % key)
        return str(params[key])

    return re.sub(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}", replace,
                  text or "")


# -- loading ------------------------------------------------------------------


def load_recipe_file(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    if path.endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError("recipe %s is not valid JSON: %s"
                             % (path, exc))
    elif path.endswith((".yaml", ".yml")):
        data = parse_yaml_subset(text)
    else:
        raise ValueError(
            "recipe file %s must end in .yaml, .yml, or .json" % path)
    return validate_recipe(data, source=path)


class RecipeLibrary:
    """Recipes in one profile recipes directory."""

    def __init__(self, recipes_dir: str):
        self.recipes_dir = os.path.abspath(
            os.path.expanduser(str(recipes_dir)))

    def list_recipes(self) -> tuple[list[dict], list[str]]:
        recipes, warnings = [], []
        try:
            entries = sorted(os.listdir(self.recipes_dir))
        except OSError:
            return recipes, warnings
        for entry in entries:
            if not entry.endswith((".yaml", ".yml", ".json")):
                continue
            path = os.path.join(self.recipes_dir, entry)
            if not os.path.isfile(path):
                continue
            try:
                recipes.append(load_recipe_file(path))
            except (OSError, ValueError) as exc:
                warnings.append("%s: %s" % (entry, exc))
        return recipes, warnings

    def get(self, name_or_path: str) -> dict:
        if os.path.isfile(name_or_path):
            return load_recipe_file(name_or_path)
        recipes, _warnings = self.list_recipes()
        for recipe in recipes:
            if recipe["name"] == name_or_path:
                return recipe
        raise ValueError(
            "unknown recipe %r in %s (available: %s)"
            % (name_or_path, self.recipes_dir,
               ", ".join(r["name"] for r in recipes) or "none"))


# -- runner ---------------------------------------------------------------------


def run_verifier(verifier: dict, workspace: str,
                 params: dict | None = None) -> dict:
    command = render_template(verifier["command"], params or {})
    try:
        proc = subprocess.run(
            ["sh", "-c", command], cwd=workspace,
            capture_output=True, text=True,
            timeout=verifier["timeout_seconds"])
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return {"command": command, "exit_code": proc.returncode,
                "ok": proc.returncode == verifier["expect_exit"],
                "output": output[-2000:]}
    except subprocess.TimeoutExpired:
        return {"command": command, "exit_code": 124, "ok": False,
                "output": "verifier timed out after %s seconds"
                          % verifier["timeout_seconds"]}
    except OSError as exc:
        return {"command": command, "exit_code": 1, "ok": False,
                "output": "verifier failed to start: %s" % exc}


def cap_tools(declared, parent_tools):
    """Recipe tools capped by parent permissions.

    Returns (effective, dropped). Declaring a tool grants nothing
    the parent does not already offer.
    """
    declared = [str(t) for t in (declared or [])]
    if not declared:
        return None, []
    parent = set(parent_tools or [])
    effective = [t for t in declared if t in parent]
    dropped = [t for t in declared if t not in parent]
    return effective, dropped


class RecipeRunner:
    """Deterministic DAG execution over an agent step runner.

    step_runner(task, allowed_tools, recipe, step) -> result dict
    with status, summary, session_id, denied_actions. The caller
    owns permissions; this class owns order, retries, verifiers,
    sub-recipes, and the persisted run record.
    """

    def __init__(self, library: RecipeLibrary, workspace: str,
                 step_runner, parent_tools=None, parallel: bool = False,
                 profile: str = "default", max_depth: int = 3):
        self.library = library
        self.workspace = workspace
        self.step_runner = step_runner
        self.parent_tools = parent_tools
        self.parallel = bool(parallel)
        self.profile = profile
        self.max_depth = max_depth

    def run(self, recipe: dict, params: dict | None = None,
            depth: int = 0) -> dict:
        if depth > self.max_depth:
            raise ValueError(
                "recipe nesting exceeds depth %d (sub-recipe cycle?)"
                % self.max_depth)
        resolved = resolve_params(recipe, params)
        started = _now_iso()
        record = {
            "recipe": recipe["name"],
            "profile": self.profile,
            "params": resolved,
            "started_at": started,
            "status": "running",
            "steps": [],
            "summary": "",
            "error": "",
        }
        steps = recipe["steps"]
        if not steps:
            steps = [{
                "id": "main", "task": recipe["instructions"],
                "recipe": "", "params": {}, "depends_on": [],
                "tools": recipe["tools"],
                "verifier": recipe["verifier"],
                "retries": recipe["retries"],
                "on_failure": "fail",
            }]
            working = dict(recipe, steps=steps)
        else:
            working = recipe
        failed = False
        summaries: dict[str, str] = {}
        for level in topo_order(working):
            level_results = []
            if self.parallel and len(level) > 1:
                with ThreadPoolExecutor(
                        max_workers=min(4, len(level))) as pool:
                    futures = [
                        pool.submit(self._run_step, recipe, step,
                                    resolved, summaries, depth)
                        for step in level]
                    level_results = [f.result() for f in futures]
            else:
                for step in level:
                    level_results.append(self._run_step(
                        recipe, step, resolved, summaries, depth))
            for step, step_record in zip(level, level_results):
                record["steps"].append(step_record)
                summaries[step["id"]] = step_record.get("summary", "")
                if step_record["status"] != "finished" \
                        and step["on_failure"] == "fail":
                    failed = True
            if failed:
                break
        record["finished_at"] = _now_iso()
        record["summary"] = "\n".join(
            summaries[step["id"]] for step in working["steps"]
            if summaries.get(step["id"]))
        if failed:
            record["status"] = "failed"
            failed_steps = [
                "%s: %s" % (step["id"], step["error"])
                for step in record["steps"]
                if step["status"] != "finished"]
            record["error"] = "step failed: %s" % "; ".join(
                failed_steps)
        else:
            record["status"] = "finished"
        # Recipe-level verifier with retry of the whole recipe is
        # handled by the caller re-running; here it is a final
        # honest check when steps carried no verifier of their own.
        if recipe["verifier"] and steps is not recipe["steps"]:
            pass  # already applied as the main step verifier
        elif recipe["verifier"] and record["status"] == "finished":
            check = run_verifier(recipe["verifier"], self.workspace,
                                 resolved)
            record["verifier"] = check
            if not check["ok"]:
                record["status"] = "failed"
                record["error"] = (
                    "recipe verifier failed: %s" % check["output"])
        if recipe.get("response_schema") is not None:
            from styx_harness.schema_output import check_answer

            parsed, errors = check_answer(
                record["summary"], recipe["response_schema"])
            record["response"] = parsed if not errors else None
            record["schema_errors"] = errors
            if errors and record["status"] == "finished":
                record["status"] = "schema_invalid"
                record["error"] = (
                    "response does not match response_schema: %s"
                    % "; ".join(errors))
        self._persist(record)
        return record

    def _run_step(self, recipe, step, params, summaries, depth):
        attempts = []
        max_attempts = 1 + int(step["retries"] or 0)
        verifier_feedback = ""
        for attempt in range(1, max_attempts + 1):
            if step["recipe"]:
                sub = self.library.get(step["recipe"])
                sub_params = {
                    key: render_template(str(value), params)
                    if isinstance(value, str) else value
                    for key, value in (step["params"] or {}).items()}
                sub_record = self.run(sub, sub_params,
                                      depth=depth + 1)
                result = {
                    "status": sub_record["status"],
                    "summary": sub_record["summary"],
                    "session_id": "",
                    "denied_actions": [],
                    "sub_recipe": sub_record,
                }
            else:
                task = render_template(step["task"], params)
                context = []
                if recipe["instructions"] and recipe["steps"]:
                    context.append(
                        "Recipe instructions: %s"
                        % render_template(recipe["instructions"],
                                          params))
                for dependency in step["depends_on"]:
                    if summaries.get(dependency):
                        context.append(
                            "Result of step %s: %s"
                            % (dependency, summaries[dependency]))
                if verifier_feedback:
                    context.append(
                        "The verifier check failed on the previous "
                        "attempt. Fix this and try again:\n%s"
                        % verifier_feedback)
                full_task = "\n\n".join(context + [task]) \
                    if context else task
                declared = step["tools"] or recipe["tools"]
                effective, dropped = cap_tools(
                    declared, self.parent_tools)
                result = self.step_runner(
                    full_task, effective, recipe, step) or {}
                result = dict(result)
                if dropped:
                    result["tools_dropped_by_cap"] = dropped
            attempt_record = {
                "attempt": attempt,
                "status": str(result.get("status", "failed")),
                "summary": str(result.get("summary", "") or ""),
                "session_id": str(result.get("session_id", "") or ""),
                "denied_actions": list(
                    result.get("denied_actions") or []),
            }
            if result.get("tools_dropped_by_cap"):
                attempt_record["tools_dropped_by_cap"] = \
                    result["tools_dropped_by_cap"]
            verifier = step["verifier"]
            if verifier is not None:
                check = run_verifier(verifier, self.workspace, params)
                attempt_record["verifier"] = check
                if not check["ok"]:
                    verifier_feedback = (
                        "command: %s\nexit code: %d\noutput:\n%s"
                        % (check["command"], check["exit_code"],
                           check["output"]))
                    attempt_record["status"] = "verifier_failed"
                    attempts.append(attempt_record)
                    continue
            attempts.append(attempt_record)
            break
        final = attempts[-1]
        status = "finished" if final["status"] == "finished" \
            else "failed"
        return {
            "id": step["id"],
            "status": status,
            "attempts": attempts,
            "attempt_count": len(attempts),
            "summary": final["summary"],
            "session_id": final["session_id"],
            "denied_actions": final["denied_actions"],
            "verifier": final.get("verifier"),
            "error": "" if status == "finished" else
                ("verifier check failed after %d attempt(s)"
                 % len(attempts)
                 if final["status"] == "verifier_failed"
                 else "step %s" % final["status"]),
        }

    def _persist(self, record: dict) -> None:
        runs_dir = os.path.join(self.library.recipes_dir, "runs")
        try:
            os.makedirs(runs_dir, exist_ok=True)
            stamp = record["started_at"].replace(":", "").replace(
                "-", "")
            path = os.path.join(
                runs_dir, "%s-%s.json" % (record["recipe"], stamp))
            suffix = 1
            while os.path.exists(path):
                suffix += 1
                path = os.path.join(
                    runs_dir, "%s-%s-%d.json"
                    % (record["recipe"], stamp, suffix))
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(record, handle, indent=2, sort_keys=True,
                          default=str)
                handle.write("\n")
            record["run_record_path"] = path
        except OSError:
            record["run_record_path"] = ""
