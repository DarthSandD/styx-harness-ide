"""Configuration for Styx.

Sources, in increasing priority: defaults, config file, environment
variables, CLI arguments (applied by the CLI after loading).

The default provider route is the local Styx Router. Native
Anthropic and other OpenAI-compatible endpoints are also available,
and the mock provider keeps the demo fully offline.

No secret is ever given a default value. API keys come only from the
environment, never from a checked-in file. See .env.example.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields

DEFAULT_BASE_URL = "http://127.0.0.1:20127/v1"
# Default combo served by the local Styx Router. Only the router
# route gets this default; Anthropic and other OpenAI-compatible
# endpoints need an explicit model.
DEFAULT_ROUTER_MODEL = "darren1"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"

# Reasoning effort dial (Stage 54). "" is auto: the effort key is
# omitted from the provider payload and the route decides. The
# named levels run low to max; providers that top out lower clamp
# (OpenAI-compatible reasoning_effort has no "max", so it sends
# "xhigh"). Effort is operator configuration: blocked from
# untrusted workspace settings like the advisor/compaction models.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def normalize_effort(value):
    """Canonical effort: "" (auto) or a level, else None.

    Accepts "auto"/empty/None as auto and case/space variants of
    the levels. Anything else is invalid (None), never guessed.
    """
    if value is None:
        return ""
    text = str(value).strip().lower()
    if text in ("", "auto"):
        return ""
    return text if text in EFFORT_LEVELS else None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float_any(names: tuple[str, ...], default: float) -> float:
    for name in names:
        raw = os.environ.get(name)
        if raw:
            try:
                return float(raw)
            except ValueError:
                return default
    return default


@dataclass
class StyxConfig:
    workspace: str = "./workspace"
    provider: str = "styx_router"
    model: str = ""
    base_url: str = DEFAULT_BASE_URL
    api_key_env: str = "STYX_API_KEY"
    anthropic_api_key_env: str = "ANTHROPIC_API_KEY"
    anthropic_base_url: str = DEFAULT_ANTHROPIC_BASE_URL
    max_tokens: int = 4096
    stream: bool = True
    max_iterations: int = 20
    max_consecutive_failures: int = 3
    # Stage 59 network-drop turn resume. A transient provider
    # failure (connection error, timeout, HTTP 408/429/5xx)
    # retries the same turn with exponential backoff plus jitter:
    # provider_retry_attempts total attempts including the first,
    # delays starting at provider_retry_base_delay_seconds,
    # doubling, each capped at provider_retry_max_delay_seconds
    # (a server Retry-After is honoured up to that cap), and the
    # total wait bounded by provider_retry_max_total_seconds.
    # Fatal failures (other HTTP 4xx) stop at once; unknown
    # failures keep the max_consecutive_failures loop above.
    # Values are clamped at use (attempts 1-12, delays bounded),
    # and an untrusted workspace may not retune them.
    provider_retry_attempts: int = 6
    provider_retry_base_delay_seconds: float = 1.0
    provider_retry_max_delay_seconds: float = 30.0
    provider_retry_max_total_seconds: float = 120.0
    max_approvals: int = 10
    max_session_seconds: float = 600.0
    command_timeout_seconds: float = 30.0
    max_output_chars: int = 20000
    # A budget of 0 means unlimited for tool calls, tokens, and cost.
    max_tool_calls: int = 0
    max_total_tokens: int = 0
    max_cost_usd: float = 0.0
    # Stage 65 fan-out aggregate ceiling: total tokens / cost all
    # subagent descendants of one root session may spend together,
    # reserved before each child starts so parallel siblings share
    # one ceiling instead of each getting the full parent cap.
    # 0 means no separate fan-out ceiling; the parent session
    # budget above still bounds the aggregate when it is set.
    # Operator choices (token spend), blocked from untrusted
    # workspace settings.
    fanout_max_total_tokens: int = 0
    fanout_max_cost_usd: float = 0.0
    stuck_repeat_limit: int = 3
    # Optional local price table. Both stay 0 unless the user sets
    # them, in which case cost is reported as unknown, never invented.
    input_cost_per_million_usd: float = 0.0
    output_cost_per_million_usd: float = 0.0
    auto_approve_low: bool = True
    auto_approve_medium: bool = False
    auto_approve_high: bool = False
    allow_network: bool = False
    # observe, ask, auto, trusted, or plan. Plan is a permission
    # state: read-only tools only, edits and mutating commands
    # blocked. Auto sends low/medium exact approvals to a
    # classifier model first (policy/auto_review.py); high risk,
    # rule asks, and force-approval actions still need the human.
    permission_mode: str = "ask"
    # Stage 54 reasoning effort: "" (auto, omitted from the
    # provider payload) or low|medium|high|xhigh|max. See
    # EFFORT_LEVELS/normalize_effort above.
    effort: str = ""
    output_style: str = "default"
    # Stage 14 auto mode. auto_classifier_model names a second
    # model on the same provider route for approval review; empty
    # reviews with the session provider/model. Review stops for
    # the session after this many escalations in a row (0 = never).
    auto_classifier_model: str = ""
    auto_max_consecutive_escalations: int = 3
    # Stage 32 advisor consult. advisor_model names a second
    # (typically stronger) model on the same provider route for
    # advisory second opinions; empty consults the session model.
    # advisor_max_calls caps consults per session; 0 disables the
    # advisor tool and /advisor entirely.
    advisor_model: str = ""
    advisor_max_calls: int = 5
    # Stage 36 model-written compaction. compaction_summarizer is
    # "model" (default: stage B asks a model, extractive summary on
    # any failure) or "extractive" (never call a model to compact).
    # compaction_model names the summarizing model on the same
    # provider route; empty uses the session model.
    compaction_summarizer: str = "model"
    compaction_model: str = ""
    # Stage 43 next-prompt ghost suggestions in the full-screen
    # TUI (desktop has its own settings toggle). On by default;
    # live providers predict through the session route, which is
    # a model call per finished turn, so the key is blocked from
    # untrusted workspace settings like the advisor/compaction
    # model choices.
    next_prompt_suggestions: bool = True
    # Stage 64 /goal loop. goal_max_turns is the default
    # continuation-turn budget for a standing goal (settings:
    # goal_max_turns or goals.max_turns; env STYX_GOAL_MAX_TURNS).
    # goal_judge_model names the judging model on the same
    # provider route; empty judges with the session model. Both
    # are operator choices (token spend), blocked from untrusted
    # workspace settings.
    goal_max_turns: int = 250
    goal_judge_model: str = ""
    # Sandbox dial, separate from approvals: off, workspace-write,
    # or read-only. required makes a missing backend fail closed
    # instead of running unsandboxed with a warning label.
    sandbox: str = "off"
    sandbox_required: bool = False
    # Stage 56 sandbox ask paths (Claude Code 2.1.354
    # sandbox.filesystem.ask): paths a sandboxed command cannot
    # open until the human approves them. Entries are path
    # strings or {path, access, reason, yesLasts} objects; see
    # sandbox.parse_ask_paths. Operator configuration only:
    # blocked from untrusted workspace settings.
    sandbox_ask_paths: list = field(default_factory=list)
    # Stage 60 env passthrough (Hermes v1.1.0 always-on terminal
    # secret stripping): exact environment variable names exempt
    # from secret-env stripping for local commands, in every
    # sandbox mode. Operator configuration only: blocked from
    # untrusted workspace settings, no wildcards.
    env_passthrough: list = field(default_factory=list)
    # Treat the workspace as trusted for this run (project hooks and
    # allow rules load). Persisted trust lives in ~/.styx/trusted.json.
    trust_workspace: bool = False
    # Shadow-git checkpoints before mutating tool batches.
    checkpoints: bool = True
    # Stage 2 context engine. context_window_tokens drives staged
    # compaction thresholds and the /context inspector; 0 disables
    # automatic compaction. repomap_tokens is the repo-map budget in
    # the session prompt; 0 disables the map.
    context_window_tokens: int = 200000
    repomap_tokens: int = 1024
    skills_enabled: bool = True
    mcp_enabled: bool = True
    # Web tools. web_allow_private is the explicit SSRF opt-in for
    # local development (fetching localhost); off by default and
    # dropped from untrusted workspace settings. The search API key
    # itself only ever comes from the environment variable named by
    # search_api_key_env, never from a settings or config file.
    web_allow_private: bool = False
    search_api_url: str = ""
    search_api_key_env: str = "STYX_SEARCH_API_KEY"
    search_url_template: str = ""
    data_dir: str = "./data"
    session_id: str = ""
    # Stage 3 delegation. Depth counts child levels below the root
    # session (root 0, its children 1); a child at the cap cannot
    # delegate further. Parallel children caps how many delegate
    # calls from one parent run at once; the rest queue in order.
    delegation_enabled: bool = True
    max_delegation_depth: int = 2
    max_parallel_children: int = 4
    code_tool_enabled: bool = True
    # Stage 35 dynamic workflows. workflows_enabled offers the
    # workflow tool to the root session; workflow_max_agents caps
    # agent steps per run (hard ceiling 32 in workflows.py).
    workflows_enabled: bool = True
    workflow_max_agents: int = 32
    # Stage 4 learning plane. Reflection proposes memory and skill
    # updates into the approval inbox on session completion:
    # off, manual (styx reflect or REPL /reflect), or auto.
    # Manual is the default: reflection costs tokens and learned
    # writes always need human approval either way.
    reflection_mode: str = "manual"
    reflection_model: str = ""
    reflection_min_tool_calls: int = 3
    curator_stale_days: int = 14
    curator_archive_days: int = 30
    # Stage 5 persistence surfaces. profile selects the isolated
    # home (see profiles.py for the path mapping); styx_home is the
    # resolved profile home directory, filled in by the CLI, never
    # a place for secrets. terminal_backend is local, docker, or
    # ssh; docker_image and ssh_target name the target and are
    # operator configuration, blocked from untrusted workspaces.
    profile: str = "default"
    styx_home: str = ""
    terminal_backend: str = "local"
    docker_image: str = ""
    ssh_target: str = ""
    plugins_enabled: bool = True
    # Stage 67 marketplace update policy: off, check (default,
    # report only), approve (exact phrase per update), or auto
    # (gated same-source/publisher, risk not higher, backup
    # retained). Operator choice only, blocked from untrusted
    # workspace settings: a repo must not switch on code
    # auto-install. Check interval hours; 0 disables the
    # scheduled session-start check.
    marketplace_update_mode: str = "check"
    marketplace_update_check_hours: float = 24
    # Stage 7 computer use. browser_executable and browser_cdp_url
    # are operator configuration (which binary runs, which running
    # browser to attach to), blocked from untrusted workspaces.
    # The browser launches headless unless browser_headless is off.
    browser_enabled: bool = True
    browser_executable: str = ""
    browser_cdp_url: str = ""
    browser_headless: bool = True
    process_enabled: bool = True
    # OS computer use (tools/computer_use.py) is opt-in: it drives
    # the real desktop, so the tool is only registered when
    # computer_enabled is on. Backend/dry-run are operator config,
    # blocked from untrusted workspace settings.
    computer_enabled: bool = False
    computer_backend: str = "auto"
    computer_dry_run: bool = False
    # Stage 9 credential vault + voice seam. The vault passphrase
    # itself never lives in config: vault_passphrase_env names the
    # environment variable holding it, vault_passphrase_file names
    # a chmod-600 file. Voice commands are operator-configured
    # argv templates (see voice.py); empty means unconfigured and
    # the tools say so. All of these are blocked from untrusted
    # workspace settings.
    vault_passphrase_env: str = "STYX_VAULT_PASSPHRASE"
    vault_passphrase_file: str = ""
    voice_tts_command: str = ""
    voice_stt_command: str = ""
    voice_timeout_seconds: float = 120.0
    # Live voice loop (voice_live.py): mic/speaker argv templates
    # plus an optional OpenAI-compatible realtime HTTP endpoint
    # for STT/TTS. The realtime key itself never lives in config:
    # voice_realtime_api_key_env names the variable holding it.
    voice_mic_command: str = ""
    voice_speaker_command: str = ""
    voice_realtime_base_url: str = ""
    voice_realtime_api_key_env: str = "OPENAI_API_KEY"
    voice_realtime_stt_model: str = "whisper-1"
    voice_realtime_tts_model: str = "tts-1"
    voice_realtime_tts_voice: str = "alloy"
    voice_record_seconds: float = 8.0
    voice_push_to_talk: bool = True
    voice_approval_confirm: bool = True

    @classmethod
    def from_env(cls) -> "StyxConfig":
        defaults = cls()
        return cls(
            workspace=os.environ.get("STYX_WORKSPACE", defaults.workspace),
            provider=os.environ.get("STYX_PROVIDER", defaults.provider),
            model=os.environ.get("STYX_MODEL", defaults.model),
            base_url=os.environ.get("STYX_BASE_URL", defaults.base_url),
            api_key_env=os.environ.get("STYX_API_KEY_ENV", defaults.api_key_env),
            anthropic_api_key_env=os.environ.get(
                "STYX_ANTHROPIC_API_KEY_ENV", defaults.anthropic_api_key_env),
            anthropic_base_url=os.environ.get(
                "STYX_ANTHROPIC_BASE_URL", defaults.anthropic_base_url),
            max_tokens=_env_int("STYX_MAX_TOKENS", defaults.max_tokens),
            stream=_env_bool("STYX_STREAM", defaults.stream),
            max_iterations=_env_int("STYX_MAX_ITERATIONS", defaults.max_iterations),
            max_consecutive_failures=_env_int(
                "STYX_MAX_CONSECUTIVE_FAILURES", defaults.max_consecutive_failures),
            provider_retry_attempts=_env_int(
                "STYX_PROVIDER_RETRY_ATTEMPTS",
                defaults.provider_retry_attempts),
            provider_retry_base_delay_seconds=_env_float(
                "STYX_PROVIDER_RETRY_BASE_DELAY_SECONDS",
                defaults.provider_retry_base_delay_seconds),
            provider_retry_max_delay_seconds=_env_float(
                "STYX_PROVIDER_RETRY_MAX_DELAY_SECONDS",
                defaults.provider_retry_max_delay_seconds),
            provider_retry_max_total_seconds=_env_float(
                "STYX_PROVIDER_RETRY_MAX_TOTAL_SECONDS",
                defaults.provider_retry_max_total_seconds),
            max_approvals=_env_int("STYX_MAX_APPROVALS", defaults.max_approvals),
            max_session_seconds=_env_float(
                "STYX_MAX_SESSION_SECONDS", defaults.max_session_seconds),
            command_timeout_seconds=_env_float(
                "STYX_COMMAND_TIMEOUT", defaults.command_timeout_seconds),
            max_output_chars=_env_int("STYX_MAX_OUTPUT_CHARS", defaults.max_output_chars),
            max_tool_calls=_env_int("STYX_MAX_TOOL_CALLS", defaults.max_tool_calls),
            max_total_tokens=_env_int("STYX_MAX_TOTAL_TOKENS", defaults.max_total_tokens),
            max_cost_usd=_env_float("STYX_MAX_COST_USD", defaults.max_cost_usd),
            fanout_max_total_tokens=_env_int(
                "STYX_FANOUT_MAX_TOTAL_TOKENS",
                defaults.fanout_max_total_tokens),
            fanout_max_cost_usd=_env_float(
                "STYX_FANOUT_MAX_COST_USD", defaults.fanout_max_cost_usd),
            stuck_repeat_limit=_env_int(
                "STYX_STUCK_REPEAT_LIMIT", defaults.stuck_repeat_limit),
            input_cost_per_million_usd=_env_float_any(
                ("STYX_INPUT_COST_PER_MILLION_USD", "STYX_INPUT_COST_PER_MILLION"),
                defaults.input_cost_per_million_usd),
            output_cost_per_million_usd=_env_float_any(
                ("STYX_OUTPUT_COST_PER_MILLION_USD", "STYX_OUTPUT_COST_PER_MILLION"),
                defaults.output_cost_per_million_usd),
            auto_approve_low=_env_bool("STYX_AUTO_APPROVE_LOW", defaults.auto_approve_low),
            auto_approve_medium=_env_bool(
                "STYX_AUTO_APPROVE_MEDIUM", defaults.auto_approve_medium),
            auto_approve_high=_env_bool(
                "STYX_AUTO_APPROVE_HIGH", defaults.auto_approve_high),
            allow_network=_env_bool("STYX_ALLOW_NETWORK", defaults.allow_network),
            permission_mode=os.environ.get("STYX_PERMISSION_MODE", defaults.permission_mode),
            effort=normalize_effort(
                os.environ.get("STYX_EFFORT", defaults.effort)) or "",
            output_style=os.environ.get("STYX_OUTPUT_STYLE", defaults.output_style),
            auto_classifier_model=os.environ.get(
                "STYX_AUTO_CLASSIFIER_MODEL", defaults.auto_classifier_model),
            auto_max_consecutive_escalations=_env_int(
                "STYX_AUTO_MAX_CONSECUTIVE_ESCALATIONS",
                defaults.auto_max_consecutive_escalations),
            advisor_model=os.environ.get(
                "STYX_ADVISOR_MODEL", defaults.advisor_model),
            advisor_max_calls=_env_int(
                "STYX_ADVISOR_MAX_CALLS", defaults.advisor_max_calls),
            compaction_summarizer=os.environ.get(
                "STYX_COMPACTION_SUMMARIZER",
                defaults.compaction_summarizer),
            compaction_model=os.environ.get(
                "STYX_COMPACTION_MODEL", defaults.compaction_model),
            next_prompt_suggestions=_env_bool(
                "STYX_NEXT_PROMPT_SUGGESTIONS",
                defaults.next_prompt_suggestions),
            goal_max_turns=_env_int(
                "STYX_GOAL_MAX_TURNS", defaults.goal_max_turns),
            goal_judge_model=os.environ.get(
                "STYX_GOAL_JUDGE_MODEL", defaults.goal_judge_model),
            sandbox=os.environ.get("STYX_SANDBOX", defaults.sandbox),
            sandbox_required=_env_bool("STYX_SANDBOX_REQUIRED", defaults.sandbox_required),
            sandbox_ask_paths=[
                p for p in os.environ.get(
                    "STYX_SANDBOX_ASK_PATHS", "").split(os.pathsep)
                if p.strip()] or list(defaults.sandbox_ask_paths),
            env_passthrough=[
                p.strip() for p in os.environ.get(
                    "STYX_ENV_PASSTHROUGH", "").split(",")
                if p.strip()] or list(defaults.env_passthrough),
            trust_workspace=_env_bool("STYX_TRUST_WORKSPACE", defaults.trust_workspace),
            checkpoints=_env_bool("STYX_CHECKPOINTS", defaults.checkpoints),
            context_window_tokens=_env_int(
                "STYX_CONTEXT_WINDOW_TOKENS", defaults.context_window_tokens),
            repomap_tokens=_env_int(
                "STYX_REPOMAP_TOKENS", defaults.repomap_tokens),
            skills_enabled=_env_bool(
                "STYX_SKILLS_ENABLED", defaults.skills_enabled),
            mcp_enabled=_env_bool("STYX_MCP_ENABLED", defaults.mcp_enabled),
            web_allow_private=_env_bool(
                "STYX_WEB_ALLOW_PRIVATE", defaults.web_allow_private),
            search_api_url=os.environ.get(
                "STYX_SEARCH_API_URL", defaults.search_api_url),
            search_api_key_env=os.environ.get(
                "STYX_SEARCH_API_KEY_ENV", defaults.search_api_key_env),
            search_url_template=os.environ.get(
                "STYX_SEARCH_URL_TEMPLATE", defaults.search_url_template),
            data_dir=os.environ.get("STYX_DATA_DIR", defaults.data_dir),
            session_id=os.environ.get("STYX_SESSION_ID", defaults.session_id),
            delegation_enabled=_env_bool(
                "STYX_DELEGATION_ENABLED", defaults.delegation_enabled),
            max_delegation_depth=_env_int(
                "STYX_MAX_DELEGATION_DEPTH", defaults.max_delegation_depth),
            max_parallel_children=_env_int(
                "STYX_MAX_PARALLEL_CHILDREN", defaults.max_parallel_children),
            code_tool_enabled=_env_bool(
                "STYX_CODE_TOOL_ENABLED", defaults.code_tool_enabled),
            workflows_enabled=_env_bool(
                "STYX_WORKFLOWS_ENABLED", defaults.workflows_enabled),
            workflow_max_agents=_env_int(
                "STYX_WORKFLOW_MAX_AGENTS",
                defaults.workflow_max_agents),
            reflection_mode=os.environ.get(
                "STYX_REFLECTION_MODE", defaults.reflection_mode),
            reflection_model=os.environ.get(
                "STYX_REFLECTION_MODEL", defaults.reflection_model),
            reflection_min_tool_calls=_env_int(
                "STYX_REFLECTION_MIN_TOOL_CALLS",
                defaults.reflection_min_tool_calls),
            curator_stale_days=_env_int(
                "STYX_CURATOR_STALE_DAYS", defaults.curator_stale_days),
            curator_archive_days=_env_int(
                "STYX_CURATOR_ARCHIVE_DAYS",
                defaults.curator_archive_days),
            profile=os.environ.get("STYX_PROFILE", defaults.profile),
            terminal_backend=os.environ.get(
                "STYX_TERMINAL_BACKEND", defaults.terminal_backend),
            docker_image=os.environ.get(
                "STYX_DOCKER_IMAGE", defaults.docker_image),
            ssh_target=os.environ.get(
                "STYX_SSH_TARGET", defaults.ssh_target),
            plugins_enabled=_env_bool(
                "STYX_PLUGINS_ENABLED", defaults.plugins_enabled),
            marketplace_update_mode=os.environ.get(
                "STYX_MARKETPLACE_UPDATE_MODE",
                defaults.marketplace_update_mode),
            marketplace_update_check_hours=_env_float(
                "STYX_MARKETPLACE_UPDATE_CHECK_HOURS",
                defaults.marketplace_update_check_hours),
            browser_enabled=_env_bool(
                "STYX_BROWSER_ENABLED", defaults.browser_enabled),
            browser_executable=os.environ.get(
                "STYX_BROWSER_EXECUTABLE", defaults.browser_executable),
            browser_cdp_url=os.environ.get(
                "STYX_BROWSER_CDP_URL", defaults.browser_cdp_url),
            browser_headless=_env_bool(
                "STYX_BROWSER_HEADLESS", defaults.browser_headless),
            process_enabled=_env_bool(
                "STYX_PROCESS_ENABLED", defaults.process_enabled),
            computer_enabled=_env_bool(
                "STYX_COMPUTER_ENABLED", defaults.computer_enabled),
            computer_backend=os.environ.get(
                "STYX_COMPUTER_BACKEND", defaults.computer_backend),
            computer_dry_run=_env_bool(
                "STYX_COMPUTER_DRY_RUN", defaults.computer_dry_run),
            vault_passphrase_env=os.environ.get(
                "STYX_VAULT_PASSPHRASE_ENV",
                defaults.vault_passphrase_env),
            vault_passphrase_file=os.environ.get(
                "STYX_VAULT_PASSPHRASE_FILE",
                defaults.vault_passphrase_file),
            voice_tts_command=os.environ.get(
                "STYX_VOICE_TTS_COMMAND", defaults.voice_tts_command),
            voice_stt_command=os.environ.get(
                "STYX_VOICE_STT_COMMAND", defaults.voice_stt_command),
            voice_timeout_seconds=_env_float(
                "STYX_VOICE_TIMEOUT_SECONDS",
                defaults.voice_timeout_seconds),
            voice_mic_command=os.environ.get(
                "STYX_VOICE_MIC_COMMAND",
                defaults.voice_mic_command),
            voice_speaker_command=os.environ.get(
                "STYX_VOICE_SPEAKER_COMMAND",
                defaults.voice_speaker_command),
            voice_realtime_base_url=os.environ.get(
                "STYX_VOICE_REALTIME_BASE_URL",
                defaults.voice_realtime_base_url),
            voice_realtime_api_key_env=os.environ.get(
                "STYX_VOICE_REALTIME_API_KEY_ENV",
                defaults.voice_realtime_api_key_env),
            voice_realtime_stt_model=os.environ.get(
                "STYX_VOICE_REALTIME_STT_MODEL",
                defaults.voice_realtime_stt_model),
            voice_realtime_tts_model=os.environ.get(
                "STYX_VOICE_REALTIME_TTS_MODEL",
                defaults.voice_realtime_tts_model),
            voice_realtime_tts_voice=os.environ.get(
                "STYX_VOICE_REALTIME_TTS_VOICE",
                defaults.voice_realtime_tts_voice),
            voice_record_seconds=_env_float(
                "STYX_VOICE_RECORD_SECONDS",
                defaults.voice_record_seconds),
            voice_push_to_talk=_env_bool(
                "STYX_VOICE_PUSH_TO_TALK",
                defaults.voice_push_to_talk),
            voice_approval_confirm=_env_bool(
                "STYX_VOICE_APPROVAL_CONFIRM",
                defaults.voice_approval_confirm),
        )

    def effective_model(self) -> str:
        if self.model:
            return self.model
        if (self.provider or "").strip().lower() == "styx_router":
            return DEFAULT_ROUTER_MODEL
        return ""

    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")

    def anthropic_api_key(self) -> str:
        return os.environ.get(self.anthropic_api_key_env, "")


def _minimal_yaml_load(text: str) -> dict:
    """Minimal YAML reader for flat and nested scalar maps and lists.

    Only for the documented example config. Full YAML needs PyYAML, which
    is optional and never required to run the harness. Keys are simple
    strings, values are strings, numbers, booleans, or null, plus nested
    maps by two-space indentation and dash lists.
    """
    root: dict = {}
    stack: list[tuple[int, object]] = [(-1, root)]
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.strip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if line.startswith("- "):
            value = _yaml_scalar(line[2:].strip())
            if isinstance(parent, list):
                parent.append(value)
            continue
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip().strip('"').strip("'")
        rest = rest.strip()
        if rest == "":
            container: dict = {}
            if isinstance(parent, dict):
                parent[key] = container
            stack.append((indent, container))
        else:
            if isinstance(parent, dict):
                parent[key] = _yaml_scalar(rest)
    return root


def _yaml_scalar(text: str) -> object:
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def load_config_file(path: str) -> dict:
    if not path or not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    if path.endswith(".json"):
        return json.loads(text)
    if path.endswith((".yaml", ".yml")):
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(text)
            return data if isinstance(data, dict) else {}
        except ImportError:
            return _minimal_yaml_load(text)
    raise ValueError("config file must end in .json, .yaml, or .yml")


# Shorter aliases accepted in config files for the cost rate fields.
_FIELD_ALIASES = {
    "permissionMode": "permission_mode",
    "sandboxRequired": "sandbox_required",
    "sandboxAskPaths": "sandbox_ask_paths",
    "envPassthrough": "env_passthrough",
    "input_cost_per_million": "input_cost_per_million_usd",
    "output_cost_per_million": "output_cost_per_million_usd",
    "command_timeout": "command_timeout_seconds",
}

_FIELD_TYPES = {f.name: f.type for f in fields(StyxConfig)}


def _coerce(key: str, value):
    kind = _FIELD_TYPES.get(key, "")
    if value is None:
        return value
    try:
        if kind == "int" and not isinstance(value, bool):
            return int(value)
        if kind == "float" and not isinstance(value, bool):
            return float(value)
        if kind == "bool" and isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        if kind == "str" and not isinstance(value, str):
            return str(value)
    except (TypeError, ValueError):
        return value
    return value


def _apply_mapping(config: StyxConfig, data: dict) -> None:
    for key, value in data.items():
        key = _FIELD_ALIASES.get(key, key)
        if key in _FIELD_TYPES and value is not None and not isinstance(value, dict):
            setattr(config, key, _coerce(key, value))


def apply_config_dict(config: StyxConfig, data: dict) -> StyxConfig:
    if not isinstance(data, dict):
        return config
    _apply_mapping(config, data)
    # Nested sections in the example file, for example
    # limits: {max_iterations: 10} or budgets: {max_cost_usd: 1.0}.
    for section in ("limits", "budgets", "cost", "pricing",
                    "learning", "reflection", "curator"):
        nested = data.get(section)
        if isinstance(nested, dict):
            _apply_mapping(config, nested)
    # Claude Code-shaped sandbox section:
    # sandbox: {mode, required, filesystem: {ask: [...]}}.
    sandbox_section = data.get("sandbox")
    if isinstance(sandbox_section, dict):
        if sandbox_section.get("mode"):
            config.sandbox = str(sandbox_section["mode"])
        if "required" in sandbox_section:
            config.sandbox_required = bool(sandbox_section["required"])
        filesystem = sandbox_section.get("filesystem")
        if isinstance(filesystem, dict) and "ask" in filesystem:
            ask = filesystem["ask"]
            config.sandbox_ask_paths = (
                list(ask) if isinstance(ask, (list, tuple)) else [ask])
        if "ask_paths" in sandbox_section:
            ask = sandbox_section["ask_paths"]
            config.sandbox_ask_paths = (
                list(ask) if isinstance(ask, (list, tuple)) else [ask])
    elif isinstance(sandbox_section, str):
        config.sandbox = sandbox_section
    goals_section = data.get("goals")
    if isinstance(goals_section, dict):
        if "max_turns" in goals_section:
            config.goal_max_turns = _coerce(
                "goal_max_turns", goals_section["max_turns"])
        if "judge_model" in goals_section:
            config.goal_judge_model = str(
                goals_section["judge_model"] or "")
    provider = data.get("provider")
    if isinstance(provider, dict):
        if "name" in provider:
            config.provider = str(provider["name"])
        rest = {k: v for k, v in provider.items() if k != "name"}
        _apply_mapping(config, rest)
    return config
