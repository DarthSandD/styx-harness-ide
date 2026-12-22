"""Stage 5 CLI commands: profile, cron, gateway, recipe, mcp,
plugins, plus Stage 51 shared projects.

Kept beside cli.py so the parser stays readable. Every command
resolves its profile explicitly and prints it where it matters:
a job, a message, and a recipe run always know whose home they
are using. Secrets come from the environment only and are never
printed.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

from styx_harness.logging.audit import redact_text


def _cli():
    from styx_harness import cli

    return cli


def _parse_params(pairs) -> dict:
    params = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise ValueError(
                "param %r must be key=value" % pair)
        key, _, value = pair.partition("=")
        params[key.strip()] = value
    return params


def _shared_mock(args):
    cli = _cli()
    script = cli._load_mock_script(
        getattr(args, "mock_script", "") or "")
    if script is None:
        return None
    from styx_harness.models.mock import MockProvider

    return MockProvider(script)


# -- profile ------------------------------------------------------------------


def cmd_profile(args) -> int:
    from styx_harness.profiles import ProfileStore

    store = ProfileStore()
    action = args.action
    try:
        if action == "list":
            current = store.selected_name(
                getattr(args, "profile", "") or "")
            for profile in store.list_profiles():
                marker = "*" if profile.name == current else " "
                print("%s %s  home %s  data %s"
                      % (marker, profile.name, profile.home,
                         profile.data_dir))
            print("Selected profile: %s (--profile, then "
                  "STYX_PROFILE, then the profile use pointer, "
                  "then default)" % current)
            return 0
        if action == "create":
            if not args.name:
                print("profile create needs a name", file=sys.stderr)
                return 2
            profile = store.create(
                args.name,
                description=getattr(args, "description", "") or "")
            print("Created profile %s" % profile.name)
            print("  home: %s" % profile.home)
            print("  data: %s" % profile.data_dir)
            print("Use it with --profile %s, STYX_PROFILE=%s, or "
                  "`styx profile use %s`"
                  % (profile.name, profile.name, profile.name))
            return 0
        if action == "show":
            profile = store.resolve(
                args.name or getattr(args, "profile", "") or "")
            if getattr(args, "json", False):
                print(json.dumps(profile.to_dict(), indent=2,
                                 sort_keys=True))
                return 0
            print("profile: %s%s" % (
                profile.name,
                " (default, legacy paths)" if profile.is_default
                else ""))
            print("exists: %s" % ("yes" if profile.exists else "no"))
            print("home: %s" % profile.home)
            print("data_dir: %s" % profile.data_dir)
            print("cron_dir: %s" % profile.cron_dir)
            print("gateway_dir: %s" % profile.gateway_dir)
            print("recipes_dir: %s" % profile.recipes_dir)
            print("plugins_dir: %s" % profile.plugins_dir)
            if profile.identity:
                print("identity: %s" % json.dumps(
                    profile.identity, sort_keys=True))
            return 0
        if action == "use":
            if not args.name:
                print("profile use needs a name", file=sys.stderr)
                return 2
            profile = store.use(args.name)
            print("Current profile: %s (home %s)"
                  % (profile.name, profile.home))
            return 0
        if action == "clone":
            dest = getattr(args, "to", "") or ""
            if not args.name or not dest:
                print("usage: styx profile clone <source> --to "
                      "<dest>", file=sys.stderr)
                return 2
            result = store.clone(args.name, dest)
            print("Cloned profile %s to %s (home %s)"
                  % (result["source"], result["dest"],
                     result["home"]))
            print("Copied (%d): %s" % (
                len(result["copied"]),
                ", ".join(result["copied"]) or "nothing"))
            print("Excluded, never cloned (%d): %s" % (
                len(result["excluded"]),
                ", ".join(result["excluded"]) or "nothing"))
            print("Sessions, cron, gateway allowlists, workspace "
                  "trust, and credentials do not clone.")
            return 0
        if action == "delete":
            if not args.name:
                print("profile delete needs a name",
                      file=sys.stderr)
                return 2
            result = store.delete(
                args.name, confirm=bool(getattr(args, "yes", False)))
            print("Deleted profile %s (%s)"
                  % (result["deleted"], result["home"]))
            if result["current_reset_to_default"]:
                print("Current profile reset to default.")
            return 0
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    print("unknown profile action", file=sys.stderr)
    return 2


# -- project (Stage 51: shared across profiles) -------------------------------


def _shared_with_text(shared_with) -> str:
    if shared_with == ["*"]:
        return "* (all profiles)"
    return ", ".join(shared_with) if shared_with else "-"


def _print_project(project: dict) -> None:
    print("name: %s" % project["name"])
    print("path: %s%s" % (project["path"],
                          "" if project["path_exists"]
                          else "  [missing path]"))
    print("description: %s" % (project["description"] or "-"))
    print("owner: %s" % project["owner"])
    print("access: %s" % project["access"])
    print("shared_with: %s"
          % _shared_with_text(project["shared_with"]))
    print("created_at: %s" % project["created_at"])
    print("updated_at: %s" % project["updated_at"])


def cmd_project(args) -> int:
    from styx_harness.profiles import ProfileStore
    from styx_harness.projects import ProjectStore

    store = ProjectStore()
    action = args.action
    name = getattr(args, "name", "") or ""
    rest = list(getattr(args, "rest", None) or [])
    try:
        profile = ProfileStore().selected_name(
            getattr(args, "profile", "") or "")
        if action == "list":
            projects = store.list_for(profile)
            if not projects:
                print("no projects visible to profile %s" % profile)
                return 0
            for project in projects:
                print("%s  %s  owner %s  access %s  shared_with %s%s"
                      % (project["name"], project["path"],
                         project["owner"], project["access"],
                         _shared_with_text(project["shared_with"]),
                         "" if project["path_exists"]
                         else "  [missing path]"))
            return 0
        if not name:
            print("usage: styx project %s <name> ..." % action,
                  file=sys.stderr)
            return 2
        if action == "add":
            if len(rest) != 1:
                print("usage: styx project add <name> <path> "
                      "[--description TEXT] [--share a,b] [--all]",
                      file=sys.stderr)
                return 2
            shared = []
            for chunk in getattr(args, "share", None) or []:
                shared.extend(part.strip()
                              for part in chunk.split(",")
                              if part.strip())
            if getattr(args, "share_all", False):
                shared = ["*"]
            project = store.add(
                name, rest[0], owner=profile,
                description=getattr(args, "description", "") or "",
                shared_with=shared)
            print("Added project %s" % project["name"])
            _print_project(project)
            return 0
        if action == "show":
            _print_project(store.get(name, profile))
            return 0
        if action in ("share", "unshare"):
            if getattr(args, "share_all", False) and rest:
                print("styx project %s: give profile names or "
                      "--all, not both" % action, file=sys.stderr)
                return 2
            if not rest and not getattr(args, "share_all", False):
                print("usage: styx project %s <name> <profile>... "
                      "| --all" % action, file=sys.stderr)
                return 2
            targets = ["*"] if getattr(args, "share_all", False) \
                else rest
            if action == "share":
                project = store.share(name, profile, targets)
            else:
                project = store.unshare(name, profile, targets)
            print("Project %s shared_with: %s"
                  % (project["name"],
                     _shared_with_text(project["shared_with"])))
            return 0
        if action == "remove":
            project = store.get(name, profile)
            if not getattr(args, "yes", False):
                print("Removing project %s only unregisters it "
                      "(owner %s, path %s); the directory itself "
                      "is not touched. Re-run with --yes to "
                      "confirm; nothing was removed."
                      % (project["name"], project["owner"],
                         project["path"]), file=sys.stderr)
                return 1
            removed = store.remove(name, profile)
            print("Removed project %s (%s); the directory itself "
                  "was not touched."
                  % (removed["name"], removed["path"]))
            return 0
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    print("unknown project action", file=sys.stderr)
    return 2


# -- cron -----------------------------------------------------------------------


def _cron_store_for(profile_name: str):
    from styx_harness.cronjobs import CronStore
    from styx_harness.profiles import ProfileStore

    profile = ProfileStore().resolve(profile_name)
    return CronStore(profile.cron_dir), profile


def _cron_runner(args, mock_provider):
    cli = _cli()

    def runner(job: dict) -> dict:
        config = cli.load_config(cli._args_for_profile(
            args, job["profile"],
            workspace=job.get("workspace") or ""))
        policy = job.get("tool_policy") or {}
        config.permission_mode = policy.get(
            "permission_mode", "ask")
        budget = job.get("budget") or {}
        if budget.get("max_iterations"):
            config.max_iterations = budget["max_iterations"]
        if budget.get("max_total_tokens"):
            config.max_total_tokens = budget["max_total_tokens"]
        if budget.get("max_cost_usd"):
            config.max_cost_usd = budget["max_cost_usd"]
        if budget.get("max_session_seconds"):
            config.max_session_seconds = \
                budget["max_session_seconds"]
        allowed_tools = policy.get("allowed_tools") or None
        allow_rules = policy.get("allow_rules") or []
        deny_rules = policy.get("deny_rules") or []
        if job.get("recipe"):
            return _run_recipe_for_job(
                args, config, job, mock_provider,
                allowed_tools, allow_rules, deny_rules)
        task = str(job.get("prompt", "") or "")
        if job.get("skill"):
            task = _skill_task(config, job)
        return cli.execute_task(
            config, task, mock_script=mock_provider,
            approval_callback=None, allowed_tools=allowed_tools,
            extra_allow_rules=allow_rules,
            extra_deny_rules=deny_rules, unattended=True)

    return runner


def _skill_task(config, job: dict) -> str:
    from styx_harness.skills import SkillLibrary

    loaded = getattr(config, "loaded_settings", None)
    library = SkillLibrary.discover(
        os.path.abspath(config.workspace),
        trusted=bool(loaded.trusted) if loaded is not None
        else False,
        styx_home=config.styx_home or None)
    body = library.invoke(job["skill"])
    return ("Run the following skill now, unattended. Anything "
            "that needs exact approval will be denied and "
            "recorded.\n\n%s" % body)


def _run_recipe_for_job(args, config, job, mock_provider,
                        allowed_tools, allow_rules, deny_rules):
    cli = _cli()
    from styx_harness.recipes import RecipeLibrary, RecipeRunner

    library = RecipeLibrary(
        os.path.join(config.styx_home, "recipes"))
    recipe = library.get(job["recipe"])
    parent_tools = allowed_tools or _default_tool_names()

    def step_runner(task, effective_tools, _recipe, _step):
        return cli.execute_task(
            config, task, mock_script=mock_provider,
            approval_callback=None,
            allowed_tools=effective_tools,
            extra_allow_rules=allow_rules,
            extra_deny_rules=deny_rules, unattended=True)

    runner = RecipeRunner(
        library, os.path.abspath(config.workspace), step_runner,
        parent_tools=parent_tools, profile=config.profile)
    record = runner.run(recipe, job.get("params") or {})
    denied = []
    for step in record["steps"]:
        denied.extend(step.get("denied_actions") or [])
    return {
        "status": record["status"],
        "summary": record["summary"],
        "session_id": "",
        "profile": config.profile,
        "denied_actions": denied,
        "error": record.get("error", ""),
        "usage": {},
    }


def _default_tool_names() -> list:
    return ["read", "edit", "write", "glob", "grep", "bash",
            "web_fetch", "web_search", "skill", "tool_search",
            "mcp_call", "memory_propose", "skill_propose",
            "session_search", "delegate", "code", "plugin_tool"]


def _gateway_deliver_fn(args):
    def deliver(job: dict, text: str) -> str:
        target = str(job.get("delivery_target", "") or "")
        channel, _, chat_id = target.partition(":")
        if channel not in ("telegram", "discord", "slack",
                           "email", "signal", "whatsapp") \
                or not chat_id:
            raise ValueError(
                "gateway delivery target must be "
                "telegram:<chat_id>, discord:<channel_id>, "
                "slack:<channel_id>, email:<address>, "
                "signal:<recipient> or whatsapp:<number>"
                " (got %r)" % target)
        from styx_harness.gateway import (
            DiscordAdapter, EmailAdapter, SignalAdapter,
            SlackAdapter, TelegramAdapter, WhatsAppAdapter)

        if channel == "whatsapp":
            adapter = WhatsAppAdapter(
                api_base=getattr(args, "api_base", "") or "")
            if not adapter.can_send:
                raise ValueError(
                    "STYX_WHATSAPP_TOKEN and "
                    "STYX_WHATSAPP_PHONE_NUMBER_ID must be "
                    "set; gateway delivery cannot send "
                    "(free-form text also needs Meta's "
                    "24-hour customer service window)")
        elif channel == "signal":
            adapter = SignalAdapter(
                api_base=getattr(args, "api_base", "") or "")
            if not adapter.configured:
                raise ValueError(
                    "STYX_SIGNAL_NUMBER is not set; gateway "
                    "delivery cannot send")
        elif channel == "email":
            adapter = EmailAdapter()
            if not adapter.configured:
                raise ValueError(
                    "STYX_EMAIL_ADDRESS, STYX_EMAIL_PASSWORD, "
                    "STYX_EMAIL_IMAP_HOST and "
                    "STYX_EMAIL_SMTP_HOST must be set; gateway "
                    "delivery cannot send")
        elif channel == "slack":
            adapter = SlackAdapter(
                api_base=getattr(args, "api_base", "") or "")
            if not adapter.token:
                raise ValueError(
                    "STYX_SLACK_TOKEN is not set; gateway "
                    "delivery cannot send")
        elif channel == "discord":
            adapter = DiscordAdapter(
                api_base=getattr(args, "api_base", "") or "")
            if not adapter.token:
                raise ValueError(
                    "STYX_DISCORD_TOKEN is not set; gateway "
                    "delivery cannot send")
        else:
            adapter = TelegramAdapter(
                api_base=getattr(args, "api_base", "") or "")
            if not adapter.configured:
                raise ValueError(
                    "STYX_TELEGRAM_TOKEN is not set; gateway "
                    "delivery cannot send")
        adapter.send_message(chat_id, text)
        return "delivered to %s chat %s" % (channel, chat_id)

    return deliver


def cmd_cron(args) -> int:
    from styx_harness.cronjobs import (
        CronSchedule, daemon_loop, parse_natural_schedule,
        run_job_once, tick)
    from styx_harness.profiles import ProfileStore

    cli = _cli()
    action = args.action
    try:
        if action == "parse":
            text = (getattr(args, "schedule", "") or ""
                    or args.job_id or "").strip()
            if not text:
                print('usage: styx cron parse "every weekday at '
                      '9am"', file=sys.stderr)
                return 2
            try:
                canonical = " ".join(text.split())
                CronSchedule(canonical)
            except ValueError as cron_error:
                try:
                    canonical = parse_natural_schedule(text)
                except ValueError:
                    # Cron-shaped attempt: keep the precise cron
                    # error, same as cron add.
                    tokens = text.split()
                    if len(tokens) == 5 and all(
                            all(ch in "0123456789*,/-" for ch in tok)
                            for tok in tokens):
                        raise cron_error
                    raise
            schedule = CronSchedule(canonical)
            print("schedule: %s" % canonical)
            if canonical != " ".join(text.split()):
                print('from: "%s"' % text)
            print("next fire: %s (local time)" % schedule.next_fire(
                datetime.now().astimezone()).isoformat())
            return 0
        if action == "add":
            profile_name = getattr(args, "job_profile", "") or \
                cli.resolve_profile(args).name
            store, _profile = _cron_store_for(profile_name)
            job = {
                "id": args.job_id,
                "schedule": args.schedule,
                "prompt": getattr(args, "prompt", "") or "",
                "recipe": getattr(args, "recipe", "") or "",
                "skill": getattr(args, "skill", "") or "",
                "profile": profile_name,
                "workspace": getattr(args, "job_workspace", "")
                             or getattr(args, "workspace", "")
                             or "",
                "tool_policy": {
                    "allow_rules": list(
                        getattr(args, "allow_rule", []) or []),
                    "deny_rules": list(
                        getattr(args, "deny_rule", []) or []),
                    "allowed_tools": list(
                        getattr(args, "tool", []) or []),
                    "permission_mode": getattr(
                        args, "job_permission_mode", "ask") or "ask",
                },
                "budget": {
                    "max_iterations": getattr(
                        args, "budget_iterations", 0) or 0,
                    "max_total_tokens": getattr(
                        args, "budget_tokens", 0) or 0,
                    "max_cost_usd": getattr(
                        args, "budget_cost", 0) or 0,
                    "max_session_seconds": getattr(
                        args, "budget_seconds", 0) or 0,
                },
                "delivery": getattr(args, "delivery", "file")
                            or "file",
                "delivery_target": getattr(
                    args, "delivery_target", "") or "",
                "overlap": getattr(args, "overlap", "skip")
                           or "skip",
                "missed": getattr(args, "missed", "skip") or "skip",
                "jitter_seconds": getattr(
                    args, "jitter_seconds", 0) or 0,
                "enabled": not bool(
                    getattr(args, "disabled", False)),
                "params": _parse_params(
                    getattr(args, "param", []) or []),
            }
            saved = store.add_job(job)
            if saved.get("skill"):
                _register_skill_reference(saved, add=True)
            schedule = CronSchedule(saved["schedule"])
            print("Added cron job %s (profile %s, schedule %s)"
                  % (saved["id"], saved["profile"],
                     saved["schedule"]))
            if saved.get("schedule_text"):
                print('Schedule text: "%s"'
                      % saved["schedule_text"])
            if saved.get("jitter_seconds"):
                print("Jitter: each fire delayed a deterministic "
                      "0-%ds" % saved["jitter_seconds"])
            print("Next fire: %s" % schedule.next_fire(
                datetime.now().astimezone()).isoformat())
            print("Unattended policy: exact approvals deny and are "
                  "recorded; allow rules pre-authorize narrow "
                  "actions only.")
            return 0

        # Actions on one profile store, or every profile for tick.
        if action in ("tick", "daemon") and getattr(
                args, "all_profiles", False):
            stores = []
            for profile in ProfileStore().list_profiles():
                store, _p = _cron_store_for(profile.name)
                stores.append((profile.name, store))
        else:
            profile_name = cli.resolve_profile(args).name
            store, _profile = _cron_store_for(profile_name)
            stores = [(profile_name, store)]

        if action == "list":
            for profile_name, store in stores:
                jobs = store.load_jobs()
                if not jobs:
                    print("no cron jobs for profile %s"
                          % profile_name)
                for job in jobs:
                    schedule = CronSchedule(job["schedule"])
                    text = ('  "%s"' % job["schedule_text"]
                            if job.get("schedule_text") else "")
                    jitter = ("  jitter %ds"
                              % job["jitter_seconds"]
                              if job.get("jitter_seconds") else "")
                    print("%s  [%s] %s  %s%s%s  next %s" % (
                        job["id"], profile_name,
                        "enabled" if job["enabled"] else "disabled",
                        job["schedule"], text, jitter,
                        schedule.next_fire(
                            datetime.now().astimezone()
                        ).strftime("%Y-%m-%d %H:%M")))
            return 0
        if action == "show":
            job = stores[0][1].get_job(args.job_id)
            if job is None:
                print("Styx: unknown cron job %r" % args.job_id,
                      file=sys.stderr)
                return 1
            print(json.dumps(job, indent=2, sort_keys=True))
            return 0
        if action == "remove":
            job = stores[0][1].get_job(args.job_id)
            if job is None or not stores[0][1].remove_job(
                    args.job_id):
                print("Styx: unknown cron job %r" % args.job_id,
                      file=sys.stderr)
                return 1
            if job.get("skill"):
                _register_skill_reference(job, add=False)
            print("Removed cron job %s" % args.job_id)
            return 0
        if action in ("enable", "disable"):
            job = stores[0][1].set_enabled(
                args.job_id, action == "enable")
            print("Cron job %s %s" % (job["id"], action + "d"))
            return 0
        if action == "history":
            entries = stores[0][1].history(
                job_id=args.job_id or "",
                limit=getattr(args, "limit", 50) or 50)
            if not entries:
                print("no cron run history")
                return 0
            for entry in entries:
                print("%s  %s  %s  %s" % (
                    entry.get("finished_at")
                    or entry.get("started_at", ""),
                    entry.get("job_id", ""),
                    entry.get("status", ""),
                    (entry.get("summary", "") or "")[:80]))
                for denied in entry.get("denied_actions") or []:
                    print("    denied: %s" % denied)
            return 0
        if action == "run-now":
            job = stores[0][1].get_job(args.job_id)
            if job is None:
                print("Styx: unknown cron job %r" % args.job_id,
                      file=sys.stderr)
                return 1
            if getattr(args, "dry_run", False):
                print("dry run: would run cron job %s now "
                      "(profile %s, unattended policy)"
                      % (job["id"], job["profile"]))
                return 0
            record = run_job_once(
                stores[0][1], job,
                _cron_runner(args, _shared_mock(args)),
                datetime.now().astimezone(),
                deliver_fn=_gateway_deliver_fn(args),
                trigger="manual")
            _print_cron_record(record)
            return 0 if record["status"] in (
                "finished", "finished_with_denials") else 1
        if action == "tick":
            runner = _cron_runner(args, _shared_mock(args))
            total = []
            for _profile_name, store in stores:
                total.extend(tick(
                    store, runner,
                    deliver_fn=_gateway_deliver_fn(args),
                    dry_run=bool(getattr(args, "dry_run", False))))
            if not total:
                print("cron tick: nothing due")
                return 0
            for record in total:
                _print_cron_record(record)
            return 0
        if action == "daemon":
            if len(stores) != 1:
                print("cron daemon runs one profile; drop "
                      "--all-profiles or select a profile",
                      file=sys.stderr)
                return 2
            store = stores[0][1]
            print("Cron daemon for profile %s (lock %s). "
                  "Ctrl-C to stop."
                  % (stores[0][0], store.lock_path))
            try:
                ticks = daemon_loop(
                    store, _cron_runner(args, _shared_mock(args)),
                    deliver_fn=_gateway_deliver_fn(args),
                    interval_seconds=getattr(
                        args, "interval", 20.0) or 20.0,
                    max_ticks=getattr(args, "max_ticks", None))
            except KeyboardInterrupt:
                print("Cron daemon stopped.")
                return 0
            print("Cron daemon ran %d tick(s)." % ticks)
            return 0
    except ValueError as exc:
        print("Styx: %s" % redact_text(str(exc)), file=sys.stderr)
        return 1
    print("unknown cron action", file=sys.stderr)
    return 2


def _print_cron_record(record: dict) -> None:
    print("cron %s: %s (profile %s, scheduled %s)" % (
        record.get("job_id", ""), record.get("status", ""),
        record.get("profile", ""),
        record.get("scheduled_for", "")))
    if record.get("jitter_seconds"):
        print("  jitter: offset %ss (window %ss, effective %s)"
              % (record.get("jitter_offset_seconds", 0),
                 record["jitter_seconds"],
                 record.get("effective_at", "")))
    if record.get("summary"):
        print("  %s" % str(record["summary"])[:300])
    for denied in record.get("denied_actions") or []:
        print("  denied: %s" % denied)
    delivery = record.get("delivery") or {}
    if delivery:
        print("  delivery %s: %s (%s)" % (
            delivery.get("target", ""),
            "ok" if delivery.get("ok") else "failed",
            delivery.get("detail", "")))


def _register_skill_reference(job: dict, add: bool) -> None:
    try:
        from styx_harness.learning import LearningStore
        from styx_harness.profiles import ProfileStore

        profile = ProfileStore().resolve(job["profile"])
        data_dir = profile.data_dir
        if profile.is_default:
            data_dir = os.environ.get("STYX_DATA_DIR", "./data")
        store = LearningStore(data_dir, styx_home=profile.home)
        reference = "cron:%s" % job["id"]
        if add:
            store.add_reference(job["skill"], reference)
        else:
            store.remove_reference(job["skill"], reference)
    except Exception as exc:
        print("Cron warning: curator reference update failed: %s"
              % exc, file=sys.stderr)


# -- gateway ----------------------------------------------------------------------


def cmd_gateway(args) -> int:
    cli = _cli()
    channel = args.channel
    action = args.action
    config = cli.load_config(args)
    from styx_harness.gateway import (
        DiscordAdapter, DiscordError, EmailAdapter, EmailError,
        GatewayCore, GatewayStore, SignalAdapter, SignalError,
        SlackAdapter, SlackError, TelegramAdapter, TelegramError,
        WhatsAppAdapter, WhatsAppError)

    store = GatewayStore(os.path.join(config.styx_home, "gateway"))
    if channel not in ("telegram", "discord", "slack",
                       "email", "signal", "whatsapp"):
        print("Styx: unknown gateway channel %r" % channel,
              file=sys.stderr)
        return 2
    api_base = getattr(args, "api_base", "") or ""
    if channel == "whatsapp":
        adapter = WhatsAppAdapter(api_base=api_base)
    elif channel == "email":
        adapter = EmailAdapter()
    elif channel == "signal":
        adapter = SignalAdapter(api_base=api_base)
    elif channel == "slack":
        adapter = SlackAdapter(api_base=api_base)
    elif channel == "discord":
        adapter = DiscordAdapter(api_base=api_base)
    else:
        adapter = TelegramAdapter(api_base=api_base)
    token_env = {"slack": "STYX_SLACK_TOKEN",
                 "discord": "STYX_DISCORD_TOKEN",
                 "signal": "STYX_SIGNAL_NUMBER",
                 "whatsapp": "STYX_WHATSAPP_TOKEN, "
                             "STYX_WHATSAPP_PHONE_NUMBER_ID, "
                             "STYX_WHATSAPP_VERIFY_TOKEN and "
                             "STYX_WHATSAPP_APP_SECRET",
                 "email": "STYX_EMAIL_ADDRESS, "
                          "STYX_EMAIL_PASSWORD, "
                          "STYX_EMAIL_IMAP_HOST and "
                          "STYX_EMAIL_SMTP_HOST"}.get(
                     channel, "STYX_TELEGRAM_TOKEN")
    if action == "status":
        status = adapter.status()
        status["profile"] = config.profile
        status["allowlisted"] = [
            {"platform_user_id": p.platform_user_id,
             "profile": p.profile,
             "permission_mode": p.permission_mode,
             "allowed_tools": p.allowed_tools}
            for p in store.principals()
            if p.channel == channel]
        if channel != "whatsapp":
            status["whatsapp"] = WhatsAppAdapter().status()
        print(json.dumps(status, indent=2, sort_keys=True))
        return 0
    if action == "pair":
        record = store.create_pairing_code(
            channel, config.profile,
            permission_mode=getattr(
                args, "pair_permission_mode", "ask") or "ask",
            allowed_tools=list(getattr(args, "tool", []) or []))
        print("Pairing code: %s" % record["code"])
        print("Send this to the %s within 10 minutes as:"
              % ("mailbox" if channel == "email"
                 else "Signal number" if channel == "signal"
                 else "WhatsApp business number"
                 if channel == "whatsapp" else "bot"))
        print("  pair %s" % record["code"])
        print("It allowlists that %s user for profile %s "
              "only, once." % (channel, config.profile))
        return 0
    if action == "run":
        if not adapter.configured:
            if channel == "whatsapp":
                print("Styx: %s must all be set in the "
                      "environment. WhatsApp uses Meta's "
                      "official Cloud API; the webhook "
                      "listener is loopback by default and "
                      "needs a public HTTPS URL (tunnel or "
                      "reverse proxy) in front of it."
                      % token_env, file=sys.stderr)
                return 2
            if channel == "signal":
                print("Styx: STYX_SIGNAL_NUMBER is not set. "
                      "Set it to the number registered with "
                      "your local signal-cli-rest-api instance "
                      "(STYX_SIGNAL_API_BASE, default "
                      "http://127.0.0.1:8080); Styx bundles no "
                      "Signal registration.",
                      file=sys.stderr)
                return 2
            print("Styx: %s is not set%s. The token comes from "
                  "the environment only, never a config file."
                  % (token_env,
                     " or %s names no channel" % (
                         "STYX_SLACK_CHANNELS"
                         if channel == "slack"
                         else "STYX_DISCORD_CHANNELS")
                     if channel in ("discord", "slack")
                     and adapter.token
                     else ""), file=sys.stderr)
            return 2
        mock_provider = _shared_mock(args)

        core_holder = {}
        # Presence (Stage 54): a chat's bound session is "open" in
        # the gateway between messages, so another surface
        # resuming it gets the also-open notice. Registered on
        # bind, released on rebind; process exit releases via the
        # handle's atexit backstop. Own resumes refcount silently.
        bound_presence = {}

        def runner(principal, chat_id, text, approval_callback,
                   allowed_tools, session_id="", wake_depth=0):
            job_config = cli.load_config(cli._args_for_profile(
                args, principal.profile))
            job_config.permission_mode = principal.permission_mode

            def wake_callback(event, wake_text, contexts,
                              system_messages, wake_id):
                # Async shell hook finished after the chat went
                # idle: start a new turn in the same chat/session.
                # Text is labelled hook output, never user words.
                core = core_holder.get("core")
                if core is None:
                    return
                labelled = (
                    "[Hook wake from %s. This comes from a "
                    "user-configured hook, not from the user or "
                    "the model.]\n%s"
                    % (event, redact_text(wake_text)))
                for context in contexts or []:
                    labelled += (
                        "\n\n[Hook additional context from %s.]\n%s"
                        % (event, redact_text(context)))
                core.wake(principal, chat_id, labelled, wake_id,
                          wake_depth=wake_depth + 1)

            result = cli.execute_task(
                job_config, text, mock_script=mock_provider,
                approval_callback=approval_callback,
                allowed_tools=allowed_tools,
                resume_session_id=session_id,
                wake_callback=wake_callback,
                wake_depth=wake_depth)
            bound_id = str(result.get("session_id", "") or "")
            if bound_id:
                key = (principal.channel, str(chat_id))
                held = bound_presence.get(key)
                if held is None or held.session_id != bound_id:
                    if held is not None:
                        held.release()
                    try:
                        from styx_harness.sessions.presence import (
                            acquire)

                        handle, _warnings = acquire(
                            job_config.data_dir, bound_id,
                            "gateway")
                        bound_presence[key] = handle
                    except Exception:
                        bound_presence.pop(key, None)
            return result

        def send_fn(_channel, chat_id, text):
            adapter.send_message(chat_id, text)

        core = GatewayCore(
            store, runner, send_fn,
            approval_timeout=getattr(
                args, "approval_timeout", 300.0) or 300.0)
        core_holder["core"] = core
        print("%s gateway running for profile %s "
              "(allowlist enforced, exact approvals in chat). "
              "Ctrl-C to stop."
              % (channel.capitalize(), config.profile))
        try:
            if channel in ("discord", "slack", "email",
                           "signal", "whatsapp"):
                rounds = adapter.run(
                    core,
                    max_rounds=getattr(args, "max_rounds", None))
            else:
                rounds = adapter.run(
                    core,
                    max_rounds=getattr(args, "max_rounds", None),
                    poll_timeout=getattr(args, "poll_timeout", 25)
                    or 25)
        except (TelegramError, DiscordError, SlackError,
                EmailError, SignalError, WhatsAppError) as exc:
            print("Styx: %s" % redact_text(str(exc)),
                  file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("%s gateway stopped." % channel.capitalize())
            return 0
        print("%s gateway ran %d round(s)."
              % (channel.capitalize(), rounds))
        return 0
    print("unknown gateway action", file=sys.stderr)
    return 2


# -- recipe -----------------------------------------------------------------------


def cmd_recipe(args) -> int:
    cli = _cli()
    config = cli.load_config(args)
    from styx_harness.recipes import RecipeLibrary, RecipeRunner

    library = RecipeLibrary(os.path.join(config.styx_home,
                                         "recipes"))
    action = args.action
    try:
        if action == "list":
            recipes, warnings = library.list_recipes()
            for warning in warnings:
                print("Recipe warning: %s" % warning,
                      file=sys.stderr)
            if not recipes:
                print("no recipes in %s" % library.recipes_dir)
                return 0
            for recipe in recipes:
                print("%s  %s" % (recipe["name"],
                                  recipe["description"][:100]))
            return 0
        if not args.name:
            print("recipe %s needs a name or path" % action,
                  file=sys.stderr)
            return 2
        recipe = library.get(args.name)
        if action == "show":
            print(json.dumps(recipe, indent=2, sort_keys=True,
                             default=str))
            return 0
        if action == "validate":
            print("Recipe %s is valid: %d step(s), params %s, "
                  "tools %s" % (
                      recipe["name"], len(recipe["steps"]),
                      ", ".join(sorted(recipe["params"]))
                      or "none",
                      ", ".join(recipe["tools"]) or "parent set"))
            return 0
        if action == "run":
            params = _parse_params(getattr(args, "param", []) or [])
            mock_provider = _shared_mock(args)
            interactive = bool(getattr(args, "interactive", False))

            def step_runner(task, effective_tools, _recipe, _step):
                return cli.execute_task(
                    config, task, mock_script=mock_provider,
                    approval_callback=(
                        cli.cli_approval_callback
                        if interactive else None),
                    allowed_tools=effective_tools,
                    unattended=not interactive)

            runner = RecipeRunner(
                library, os.path.abspath(config.workspace),
                step_runner, parent_tools=_default_tool_names(),
                parallel=bool(getattr(args, "parallel", False)),
                profile=config.profile)
            record = runner.run(recipe, params)
            if getattr(args, "json", False):
                print(json.dumps(record, indent=2, sort_keys=True,
                                 default=str))
            else:
                print("Recipe %s: %s (profile %s)" % (
                    record["recipe"], record["status"],
                    record["profile"]))
                for step in record["steps"]:
                    print("  step %s: %s (%d attempt(s))" % (
                        step["id"], step["status"],
                        step["attempt_count"]))
                    if step.get("verifier"):
                        check = step["verifier"]
                        print("    verifier %s: %s" % (
                            "passed" if check["ok"] else "failed",
                            check["command"]))
                    for denied in step.get("denied_actions") or []:
                        print("    denied: %s" % denied)
                if record["summary"]:
                    print(record["summary"])
                if record.get("error"):
                    print("Error: %s" % record["error"],
                          file=sys.stderr)
                print("Run record: %s"
                      % record.get("run_record_path", ""))
            return 0 if record["status"] == "finished" else 1
    except ValueError as exc:
        print("Styx: %s" % redact_text(str(exc)), file=sys.stderr)
        return 1
    print("unknown recipe action", file=sys.stderr)
    return 2


# -- mcp ----------------------------------------------------------------------------


def cmd_mcp(args) -> int:
    cli = _cli()
    config = cli.load_config(args)
    loaded = getattr(config, "loaded_settings", None)
    from styx_harness.mcp import McpRegistry

    if args.action == "serve":
        from styx_harness import __version__
        from styx_harness.surface import McpServer
        return McpServer(os.path.abspath(config.workspace),
                         version=__version__).serve()
    registry = McpRegistry.from_scopes(
        getattr(loaded, "mcp_servers", {}) or {},
        os.path.abspath(config.workspace),
        trusted=bool(loaded.trusted) if loaded is not None
        else False)
    try:
        for warning in registry.warnings:
            print("MCP warning: %s" % warning, file=sys.stderr)
        if args.action == "list":
            rows = registry.describe()
            if not rows:
                print("no MCP servers configured for profile %s"
                      % config.profile)
                return 0
            for row in rows:
                print("%s  [%s/%s] tools: %s" % (
                    row["name"], row["scope"], row["transport"],
                    ", ".join(row["tools"]) or "none"))
                if row.get("prompts"):
                    print("    prompts (skills): %s" % ", ".join(
                        "mcp__%s__%s" % (row["name"], prompt)
                        for prompt in row["prompts"]))
                limits = []
                if row["allow_tools"]:
                    limits.append("allow %s"
                                  % ",".join(row["allow_tools"]))
                if row["deny_tools"]:
                    limits.append("deny %s"
                                  % ",".join(row["deny_tools"]))
                limits.append("timeout %ss"
                              % row["timeout_seconds"])
                limits.append("output cap %d"
                              % row["max_output_chars"])
                if row["rate_limit_per_minute"]:
                    limits.append("rate %d/min"
                                  % row["rate_limit_per_minute"])
                print("    limits: %s" % "; ".join(limits))
            return 0
        if args.action == "tools":
            index = registry.tool_index()
            prompts = registry.prompt_index()
            if not index and not prompts:
                print("no MCP tools available")
                return 0
            for server, tool, description in index:
                print("%s/%s: %s" % (server, tool, description))
            for server, prompt, description, arguments in prompts:
                print("mcp__%s__%s: %s (MCP prompt skill)"
                      % (server, prompt, description))
            print("Schemas are deferred: tool_search loads one, "
                  "mcp_call needs exact approval. MCP prompts "
                  "invoke as /mcp__<server>__<prompt> in the REPL.")
            return 0
        if args.action == "health":
            rows = registry.health()
            if not rows:
                print("no MCP servers configured")
                return 0
            ok = True
            for row in rows:
                print("%s  [%s/%s] %s  %dms  tools: %s%s" % (
                    row["name"], row["scope"], row["transport"],
                    "healthy" if row["ok"] else "UNHEALTHY",
                    row["latency_ms"],
                    ", ".join(row["tools"]) or "none",
                    ("  error: %s" % row["error"])
                    if row["error"] else ""))
                ok = ok and row["ok"]
            return 0 if ok else 1
    finally:
        registry.stop_all()
    print("unknown mcp action", file=sys.stderr)
    return 2


# -- plugins --------------------------------------------------------------------------


def cmd_plugins(args) -> int:
    cli = _cli()
    config = cli.load_config(args)
    loaded = getattr(config, "loaded_settings", None)
    from styx_harness.plugins import PluginRegistry

    registry = PluginRegistry.discover(
        config.styx_home,
        workspace=os.path.abspath(config.workspace),
        trusted=bool(loaded.trusted) if loaded is not None
        else False)
    try:
        if args.action == "list":
            if not registry.plugins and not registry.refused:
                print("no plugins for profile %s (%s)"
                      % (config.profile,
                         os.path.join(config.styx_home, "plugins")))
                return 0
            for plugin in registry.plugins.values():
                manifest = plugin.manifest
                print("%s %s  [%s] capabilities: %s  hooks: %d  "
                      "tools: %s" % (
                          plugin.name, manifest["version"],
                          plugin.source,
                          ", ".join(manifest["capabilities"])
                          or "none",
                          len(manifest["hooks"]),
                          ", ".join(t["name"]
                                    for t in manifest["tools"])
                          or "none"))
            for refused in registry.refused:
                print("refused %s [%s]: %s" % (
                    refused["name"], refused["source"],
                    refused["reason"]))
            for warning in registry.warnings:
                print("Plugins warning: %s" % warning,
                      file=sys.stderr)
            return 0
        if args.action == "show":
            plugin = registry.plugins.get(args.name or "")
            if plugin is None:
                print("Styx: unknown plugin %r" % args.name,
                      file=sys.stderr)
                return 1
            print(json.dumps({
                "name": plugin.name,
                "source": plugin.source,
                "directory": plugin.directory,
                "manifest": plugin.manifest,
                "checksum": "pinned and matching"
                            if plugin.manifest["entrypoint"]
                            else "no entrypoint",
            }, indent=2, sort_keys=True))
            return 0
    finally:
        registry.stop_all()
    print("unknown plugins action", file=sys.stderr)
    return 2
