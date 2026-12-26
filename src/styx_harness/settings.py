"""Settings scopes and workspace trust for the Styx harness.

Three scopes are merged, lowest precedence first: user, project, local.
Project and local settings come from inside the workspace, so they are
only fully honored when the workspace is trusted. An untrusted workspace
must not be able to run hooks, grant itself permissions, or register MCP
servers, skills, or plugins. Restricting rules (deny and ask) from an
untrusted workspace still apply, because they can only narrow behavior.
"""

import json
import os
from dataclasses import dataclass, field

from styx_harness.jsonfile import atomic_write_json, load_json

SCOPES = ("user", "project", "local")

# Top-level keys an untrusted workspace may not contribute. These keys
# register executable or model-facing capability, so loading them from a
# repository the user has not trusted would be a code execution path.
UNTRUSTED_BLOCKED_KEYS = (
    "mcpServers", "mcp_servers", "skills", "plugins",
    # Web egress controls: an untrusted repo must not point search
    # at its own endpoint or switch off the SSRF guard.
    "web_allow_private", "search_api_url", "search_url_template",
    "search_api_key_env",
    # Delegation caps and the code tool: an untrusted repo must not
    # widen how deep or wide subagents run, or switch code on.
    "max_delegation_depth", "max_parallel_children",
    "delegation_enabled", "code_tool_enabled",
    # Stage 65 fan-out aggregate ceiling: an untrusted repo must
    # not raise (token spend) or lower the operator's ceiling on
    # total subagent spend. The session ceilings and the price
    # table they are measured against are the same class of
    # operator choice, so they are blocked here too, including
    # inside nested sections (limits/budgets/provider/...), which
    # the loader strips below.
    "fanout_max_total_tokens", "fanout_max_cost_usd",
    "max_total_tokens", "max_cost_usd", "max_tool_calls",
    "input_cost_per_million_usd", "output_cost_per_million_usd",
    "input_cost_per_million", "output_cost_per_million",
    # Stage 35 workflows: an untrusted repo must not switch the
    # workflow tool on or widen its agent cap (token spend).
    "workflows_enabled", "workflow_max_agents",
    # Learning plane: an untrusted repo must not switch on auto
    # reflection (token spend plus inbox proposals) or retune
    # curator aging for the user's skills.
    "reflection_mode", "reflection_model",
    "reflection_min_tool_calls", "curator_stale_days",
    "curator_archive_days",
    # Stage 5 persistence surfaces: an untrusted repo must not pick
    # the profile, move the profile home, choose a terminal
    # backend or its target, enable plugins, or register gateway
    # or cron authority.
    "profile", "styx_home", "terminal_backend", "docker_image",
    "ssh_target", "plugins_enabled", "gateway", "cron",
    # Stage 7 computer use: an untrusted repo must not choose the
    # browser binary, attach Styx to a running browser, or switch
    # browser/process tools on.
    "browser_enabled", "browser_executable", "browser_cdp_url",
    "browser_headless", "process_enabled",
    "computer_enabled", "computer_backend", "computer_dry_run",
    # Stage 9 vault + voice: an untrusted repo must not point the
    # vault at its own passphrase source or register a voice
    # command (which is operator command execution by design).
    "vault_passphrase_env", "vault_passphrase_file", "vault",
    "voice_tts_command", "voice_stt_command",
    "voice_timeout_seconds", "voice",
    # Live voice: mic/speaker commands are operator execution and
    # the realtime endpoint/key-env pair decides where audio and
    # a credential go; an untrusted repo sets none of it.
    "voice_mic_command", "voice_speaker_command",
    "voice_realtime_base_url", "voice_realtime_api_key_env",
    "voice_realtime_stt_model", "voice_realtime_tts_model",
    "voice_realtime_tts_voice", "voice_record_seconds",
    "voice_push_to_talk", "voice_approval_confirm",
    # Stage 14 approval authority: an untrusted repo must not pick
    # its own permission mode (auto/trusted), pre-approve risk
    # classes, choose the auto-mode reviewer model, or switch the
    # sandbox off. Restricting values still arrive via deny/ask
    # rules above.
    "permission_mode", "permissionMode",
    "auto_approve_low", "auto_approve_medium", "auto_approve_high",
    "auto_classifier_model", "auto_max_consecutive_escalations",
    # Stage 32 advisor: an untrusted repo must not pick the
    # advisor model or retune its per-session call cap (token
    # spend on a model of the repo's choosing).
    "advisor_model", "advisor_max_calls",
    # Stage 36 compaction: an untrusted repo must not pick the
    # summarizing model or switch model summaries on/off (token
    # spend and what the summary may drop are operator choices).
    "compaction_summarizer", "compaction_model",
    # Stage 43 next-prompt suggestions: an untrusted repo must
    # not switch on a model call after every finished turn
    # (token spend), nor switch the user's own setting off.
    "next_prompt_suggestions",
    # Stage 64 /goal loop: an untrusted repo must not raise the
    # continuation budget or pick the judge model (token spend
    # on a model of the repo's choosing).
    "goal_max_turns", "goal_judge_model", "goals",
    # Stage 54 effort: an untrusted repo must not raise (token
    # spend) or lower the reasoning effort of the user's runs.
    "effort",
    # Stage 59 provider retry: an untrusted repo must not widen
    # the retry budget or backoff (token spend, long hangs) or
    # shrink it to sabotage network-drop recovery.
    "provider_retry_attempts", "provider_retry_base_delay_seconds",
    "provider_retry_max_delay_seconds",
    "provider_retry_max_total_seconds",
    "sandbox", "sandbox_required", "sandboxRequired",
    # Stage 56 sandbox ask paths: an untrusted repo must not
    # list paths for approval (it could widen its own access on
    # a yes, or write its own persuasive prompt reason).
    "sandbox_ask_paths", "sandboxAskPaths",
    # Stage 60 env passthrough: an untrusted repo must not exempt
    # variables from always-on secret-env stripping (that would
    # hand its commands the operator's keys and tokens).
    "env_passthrough", "envPassthrough",
    # Stage 67 marketplace update policy: an untrusted repo must
    # not switch on auto-install of catalog code, retune the
    # check interval, or switch the operator's policy off.
    "marketplace_update_mode", "marketplace_update_check_hours",
    "allow_network", "trust_workspace",
)


@dataclass
class LoadedSettings:
    values: dict = field(default_factory=dict)
    permissions: dict = field(
        default_factory=lambda: {"deny": [], "ask": [], "allow": []})
    hooks: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    trusted: bool = False
    sources: list = field(default_factory=list)
    # Stage 5: MCP servers kept per scope so whole-entry
    # precedence (local over project over user) can apply.
    # Project and local entries only land here when trusted.
    mcp_servers: dict = field(default_factory=dict)

    def explain(self):
        lines = []
        lines.append("Workspace trusted: %s" % ("yes" if self.trusted else "no"))
        for scope, path, exists in self.sources:
            state = "present" if exists else "missing"
            lines.append("Source %s: %s (%s)" % (scope, path, state))
        for key in sorted(self.values):
            if key in ("permissions", "hooks"):
                continue
            scope = self.provenance.get(key, "unknown")
            lines.append("Setting %s = %r (from %s)"
                         % (key, self.values[key], scope))
        for kind in ("deny", "ask", "allow"):
            for rule, scope in self.permissions.get(kind, []):
                lines.append("Permission %s: %s (from %s)" % (kind, rule, scope))
        for event in sorted(self.hooks):
            for hook, scope in self.hooks[event]:
                lines.append(
                    "Hook %s: matcher=%r command=%r%s (from %s)"
                    % (event, hook.get("matcher", ""),
                       hook.get("command", ""),
                       " async" if hook.get("async") else "",
                       scope))
        for scope in SCOPES:
            for name in sorted(self.mcp_servers.get(scope, {})):
                lines.append(
                    "MCP server %s (from %s settings)" % (name, scope))
        for warning in self.warnings:
            lines.append("Warning: %s" % warning)
        return "\n".join(lines)


def _home(user_home):
    if user_home:
        return os.path.abspath(os.path.expanduser(str(user_home)))
    return os.path.expanduser("~")


def styx_home_dir(user_home=None, styx_home=None):
    """The profile home: explicit styx_home wins, else ~/.styx.

    Stage 5 profiles pass their own home here so settings, trust,
    skills, agents, and memory all isolate per profile. The
    default profile passes ~/.styx itself, which is exactly the
    legacy path, so nothing migrates.
    """
    if styx_home:
        return os.path.abspath(os.path.expanduser(str(styx_home)))
    return os.path.join(_home(user_home), ".styx")


def _trust_store_path(trust_store_path, user_home, styx_home=None):
    if trust_store_path:
        return os.path.abspath(os.path.expanduser(str(trust_store_path)))
    return os.path.join(styx_home_dir(user_home, styx_home),
                        "trusted.json")


def _read_trust_store(path):
    # Missing file means nothing trusted yet; a corrupt one is
    # quarantined with a loud warning instead of loading as empty
    # and being wiped (every trusted workspace forgotten) by the
    # next add_trust save (jsonfile). Still fails closed: corrupt
    # trust grants nothing.
    data = load_json(
        path, {},
        check=lambda data: isinstance(data, dict)
        and isinstance(data.get("workspaces"), list))
    return [str(item) for item in data.get("workspaces") or []]


def is_trusted(workspace, trust_store_path=None, user_home=None,
               styx_home=None):
    target = os.path.abspath(os.path.expanduser(str(workspace)))
    path = _trust_store_path(trust_store_path, user_home, styx_home)
    for entry in _read_trust_store(path):
        if os.path.abspath(os.path.expanduser(entry)) == target:
            return True
    return False


def add_trust(workspace, trust_store_path=None, user_home=None,
              styx_home=None):
    target = os.path.abspath(os.path.expanduser(str(workspace)))
    path = _trust_store_path(trust_store_path, user_home, styx_home)
    workspaces = _read_trust_store(path)
    normalized = [os.path.abspath(os.path.expanduser(item))
                  for item in workspaces]
    if target not in normalized:
        workspaces.append(target)
    atomic_write_json(path, {"workspaces": workspaces})


def _read_settings_file(path, scope, warnings):
    if not os.path.exists(path):
        return {}, False
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        warnings.append(
            "Ignoring %s settings at %s: invalid JSON (%s)"
            % (scope, path, exc))
        return {}, True
    if not isinstance(data, dict):
        warnings.append(
            "Ignoring %s settings at %s: top-level JSON is not an object"
            % (scope, path))
        return {}, True
    return data, True


def _copy_async_fields(source, hook, event, scope, warnings):
    # async/timeout for wake hooks; invalid values are warned and
    # dropped, the hook itself is kept (synchronous).
    if "async" in source:
        if isinstance(source["async"], bool):
            hook["async"] = source["async"]
        else:
            warnings.append(
                "Ignoring non-boolean async on %s hook in %s "
                "settings" % (event, scope))
    if "timeout" in source:
        value = source["timeout"]
        if isinstance(value, (int, float)) \
                and not isinstance(value, bool) and value > 0:
            hook["timeout"] = float(value)
        else:
            warnings.append(
                "Ignoring invalid timeout on %s hook in %s "
                "settings" % (event, scope))


def _flatten_hooks(raw, scope, warnings):
    """Normalize one scope's hooks section to event -> list of flat dicts.

    Accepts the flat form {"matcher": "Bash", "command": "..."} and the
    nested form {"matcher": "Bash", "hooks": [{"type": "command",
    "command": "..."}]}.
    """
    result = {}
    if raw is None:
        return result
    if not isinstance(raw, dict):
        warnings.append(
            "Ignoring hooks in %s settings: hooks is not an object" % scope)
        return result
    for event, entries in raw.items():
        if not isinstance(entries, list):
            warnings.append(
                "Ignoring %s hooks for %s in %s settings: not a list"
                % (event, event, scope))
            continue
        flat = []
        for entry in entries:
            if not isinstance(entry, dict):
                warnings.append(
                    "Ignoring a %s hook in %s settings: not an object"
                    % (event, scope))
                continue
            matcher = entry.get("matcher", "")
            if not isinstance(matcher, str):
                matcher = str(matcher)
            nested = entry.get("hooks")
            if isinstance(nested, list):
                for inner in nested:
                    if not isinstance(inner, dict):
                        continue
                    command = inner.get("command")
                    if not isinstance(command, str) or not command:
                        continue
                    hook = {"matcher": matcher, "command": command}
                    if "type" in inner:
                        hook["type"] = inner["type"]
                    _copy_async_fields(inner, hook, event, scope,
                                       warnings)
                    flat.append(hook)
            else:
                command = entry.get("command")
                if not isinstance(command, str) or not command:
                    warnings.append(
                        "Ignoring a %s hook in %s settings: no command"
                        % (event, scope))
                    continue
                hook = {"matcher": matcher, "command": command}
                if "type" in entry:
                    hook["type"] = entry["type"]
                _copy_async_fields(entry, hook, event, scope,
                                   warnings)
                flat.append(hook)
        if flat:
            result[event] = flat
    return result



def _strip_blocked(value: dict, path: str, scope: str,
                   warnings: list) -> dict:
    """Copy a settings section without untrusted-blocked keys."""
    kept = {}
    for key, item in value.items():
        if key in UNTRUSTED_BLOCKED_KEYS:
            warnings.append(
                "Dropped %s.%s from %s settings: workspace is not "
                "trusted" % (path, key, scope))
            continue
        if isinstance(item, dict):
            item = _strip_blocked(item, "%s.%s" % (path, key),
                                  scope, warnings)
        kept[key] = item
    return kept


def load_settings(workspace, user_home=None, trust_store_path=None,
                  trust_workspace=False, styx_home=None):
    workspace = os.path.abspath(os.path.expanduser(str(workspace)))
    paths = {
        "user": os.path.join(styx_home_dir(user_home, styx_home),
                             "settings.json"),
        "project": os.path.join(workspace, ".styx", "settings.json"),
        "local": os.path.join(workspace, ".styx", "settings.local.json"),
    }
    trusted = bool(trust_workspace) or is_trusted(
        workspace, trust_store_path=trust_store_path,
        user_home=user_home, styx_home=styx_home)

    loaded = LoadedSettings(trusted=trusted)
    for scope in SCOPES:
        data, exists = _read_settings_file(
            paths[scope], scope, loaded.warnings)
        loaded.sources.append((scope, paths[scope], exists))
        untrusted_repo_scope = (not trusted) and scope in ("project", "local")

        for key, value in data.items():
            if key in ("permissions", "hooks"):
                continue
            if untrusted_repo_scope and key in UNTRUSTED_BLOCKED_KEYS:
                loaded.warnings.append(
                    "Dropped %s from %s settings: workspace is not trusted"
                    % (key, scope))
                continue
            if untrusted_repo_scope and isinstance(value, dict):
                # Nested sections (limits, budgets, provider,
                # learning, ...) are applied field by field, so a
                # blocked key must not ride in inside one.
                value = _strip_blocked(value, key, scope,
                                       loaded.warnings)
            loaded.values[key] = value
            loaded.provenance[key] = scope
            if key in ("mcpServers", "mcp_servers") and \
                    isinstance(value, dict):
                loaded.mcp_servers[scope] = value

        permissions = data.get("permissions")
        if permissions is not None:
            if not isinstance(permissions, dict):
                loaded.warnings.append(
                    "Ignoring permissions in %s settings: not an object"
                    % scope)
            else:
                for kind in ("deny", "ask", "allow"):
                    rules = permissions.get(kind)
                    if rules is None:
                        continue
                    if not isinstance(rules, list):
                        loaded.warnings.append(
                            "Ignoring permissions.%s in %s settings: "
                            "not a list" % (kind, scope))
                        continue
                    kept = [rule for rule in rules if isinstance(rule, str)]
                    if untrusted_repo_scope and kind == "allow" and kept:
                        loaded.warnings.append(
                            "Dropped %d permission allow rule(s) from %s "
                            "settings: workspace is not trusted, so it "
                            "cannot grant itself permissions"
                            % (len(kept), scope))
                        continue
                    for rule in kept:
                        loaded.permissions[kind].append((rule, scope))

        hooks = _flatten_hooks(data.get("hooks"), scope, loaded.warnings)
        if hooks and untrusted_repo_scope:
            count = sum(len(items) for items in hooks.values())
            loaded.warnings.append(
                "Dropped %d hook(s) from %s settings: workspace is not "
                "trusted" % (count, scope))
        else:
            for event, items in hooks.items():
                bucket = loaded.hooks.setdefault(event, [])
                for hook in items:
                    bucket.append((hook, scope))

    # Mirror the effective permissions and hooks into values so callers
    # reading only the merged dict still see them. Provenance for these
    # two keys is per-rule and per-hook, recorded in the fields above.
    loaded.values["permissions"] = {
        kind: [rule for rule, _scope in loaded.permissions[kind]]
        for kind in ("deny", "ask", "allow")
    }
    loaded.values["hooks"] = {
        event: [dict(hook) for hook, _scope in items]
        for event, items in loaded.hooks.items()
    }
    return loaded
