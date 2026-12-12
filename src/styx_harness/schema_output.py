"""Schema-typed headless output: a JSON Schema subset validator.

Stdlib only, so the validator covers the subset headless callers
actually use: type (single or list), properties, required, enum,
const, items, additionalProperties (boolean or schema), minimum,
maximum, minLength, maxLength, minItems, maxItems, and pattern.
Unknown keywords are ignored, never guessed at, and every failure
is reported with a JSON path so a repair prompt can quote it.
"""
from __future__ import annotations

import json
import re

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _type_matches(value, type_name: str) -> bool:
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) \
            and not isinstance(value, bool)
    expected = _TYPES.get(type_name)
    if expected is None:
        return True  # unknown type name: do not invent a failure
    if type_name == "boolean":
        return isinstance(value, bool)
    return isinstance(value, expected) and not (
        type_name != "boolean" and isinstance(value, bool))


def validate_schema(value, schema, path: str = "$") -> list:
    """Return a list of error strings; empty means valid."""
    errors: list = []
    if not isinstance(schema, dict):
        return errors
    if "const" in schema and value != schema["const"]:
        errors.append("%s must equal %r" % (path, schema["const"]))
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        errors.append("%s must be one of %s" % (path, json.dumps(enum)))
    type_spec = schema.get("type")
    if type_spec is not None:
        names = type_spec if isinstance(type_spec, list) else [type_spec]
        if not any(_type_matches(value, str(name)) for name in names):
            errors.append("%s must be of type %s"
                          % (path, " or ".join(str(n) for n in names)))
            return errors  # deeper checks would only add noise
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        if not isinstance(properties, dict):
            properties = {}
        for key in schema.get("required") or []:
            if key not in value:
                errors.append("%s is missing required property %r"
                              % (path, key))
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            child_path = "%s.%s" % (path, key)
            if key in properties:
                errors.extend(validate_schema(
                    item, properties[key], child_path))
            elif additional is False:
                errors.append("%s has additional property %r, which "
                              "the schema forbids" % (path, key))
            elif isinstance(additional, dict):
                errors.extend(validate_schema(
                    item, additional, child_path))
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                errors.extend(validate_schema(
                    item, items, "%s[%d]" % (path, index)))
        if isinstance(schema.get("minItems"), int) \
                and len(value) < schema["minItems"]:
            errors.append("%s must have at least %d items"
                          % (path, schema["minItems"]))
        if isinstance(schema.get("maxItems"), int) \
                and len(value) > schema["maxItems"]:
            errors.append("%s must have at most %d items"
                          % (path, schema["maxItems"]))
    if isinstance(value, str):
        if isinstance(schema.get("minLength"), int) \
                and len(value) < schema["minLength"]:
            errors.append("%s must be at least %d characters"
                          % (path, schema["minLength"]))
        if isinstance(schema.get("maxLength"), int) \
                and len(value) > schema["maxLength"]:
            errors.append("%s must be at most %d characters"
                          % (path, schema["maxLength"]))
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if not re.search(pattern, value):
                    errors.append("%s must match pattern %r"
                                  % (path, pattern))
            except re.error:
                pass
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(schema.get("minimum"), (int, float)) \
                and value < schema["minimum"]:
            errors.append("%s must be at least %s"
                          % (path, schema["minimum"]))
        if isinstance(schema.get("maximum"), (int, float)) \
                and value > schema["maximum"]:
            errors.append("%s must be at most %s"
                          % (path, schema["maximum"]))
    return errors


def parse_json_answer(text: str):
    """Parse a final answer as JSON. Returns (value, error)."""
    candidate = (text or "").strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            candidate = "\n".join(lines[1:-1]).strip()
    if not candidate:
        return None, "final answer is empty, not JSON"
    try:
        return json.loads(candidate), ""
    except ValueError as exc:
        return None, "final answer is not valid JSON: %s" % exc


def check_answer(text: str, schema: dict):
    """Returns (parsed value or None, list of errors)."""
    value, error = parse_json_answer(text)
    if error:
        return None, [error]
    return value, validate_schema(value, schema)


def repair_prompt(schema: dict, errors: list) -> str:
    return (
        "Your previous final answer did not match the required "
        "output schema. Errors:\n- %s\n"
        "Reply with only a JSON value matching this schema, no "
        "prose and no code fence:\n%s"
        % ("\n- ".join(errors), json.dumps(schema, indent=2)))
