"""Styx ecosystem interconnect: one-shot Styx Router connection.

Discovery probes the known local Router ports (20128 current,
20127 legacy default), checks health via the OpenAI-compatible
``/v1/models`` endpoint, lists served models, and writes the
shared user settings (``~/.styx/settings.json``) so every Styx
surface picks the same provider route. No secret is written;
the API key stays in the environment (``STYX_API_KEY``).
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

ROUTER_CANDIDATES = (
    "http://127.0.0.1:20128",
    "http://localhost:20128",
    "http://127.0.0.1:20127",
)


def _get_json(url, api_key="", timeout=3.0):
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        **({"Authorization": "Bearer " + api_key} if api_key else {}),
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, json.loads(
            response.read().decode("utf-8", "replace"))


def probe_router(base, api_key="", timeout=3.0):
    """Health + models for one Router base URL (no trailing /v1)."""
    base = str(base).rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    result = {"url": base, "ok": False, "models": [], "version": "",
              "error": ""}
    try:
        _status, payload = _get_json(base + "/v1/models", api_key,
                                     timeout)
        data = payload.get("data") if isinstance(payload, dict) else None
        result["models"] = [str(item.get("id")) for item in (data or [])
                            if isinstance(item, dict) and item.get("id")]
        result["ok"] = True
    except Exception as exc:  # connection refused, timeout, bad JSON
        result["error"] = str(exc)
        return result
    try:
        _status, payload = _get_json(base + "/api/version", api_key,
                                     timeout)
        if isinstance(payload, dict):
            result["version"] = str(payload.get("version")
                                    or payload.get("current") or "")
    except Exception:
        pass
    return result


def discover_router(url="", api_key="", timeout=3.0):
    """First healthy Router: explicit url, env, then local ports."""
    candidates = []
    for value in (url, os.environ.get("STYX_ROUTER_URL", "")):
        if value and value.rstrip("/") not in candidates:
            candidates.append(value.rstrip("/"))
    if not candidates:
        candidates = list(ROUTER_CANDIDATES)
    attempts = []
    for candidate in candidates:
        probe = probe_router(candidate, api_key, timeout)
        attempts.append(probe)
        if probe["ok"]:
            probe["attempts"] = attempts
            return probe
    return {"url": candidates[0], "ok": False, "models": [],
            "version": "", "error": attempts[-1]["error"] if attempts
            else "no candidates", "attempts": attempts}


def pick_model(models, requested=""):
    if requested:
        return requested
    for preferred in ("darren1",):
        if preferred in models:
            return preferred
    return models[0] if models else ""


def write_shared_config(styx_home, probe, model):
    """Merge the Router route into ~/.styx/settings.json."""
    os.makedirs(styx_home, exist_ok=True)
    path = os.path.join(styx_home, "settings.json")
    existing = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                existing = json.load(handle)
            if not isinstance(existing, dict):
                existing = {}
        except (OSError, ValueError):
            existing = {}
        backup = path + ".bak-styx-connect"
        if not os.path.exists(backup):
            with open(path, "rb") as src, open(backup, "wb") as dst:
                dst.write(src.read())
    existing.update({
        "provider": "styx_router",
        "base_url": probe["url"] + "/v1",
        "model": model,
    })
    ecosystem = existing.get("ecosystem")
    if not isinstance(ecosystem, dict):
        ecosystem = {}
    ecosystem["router"] = {
        "url": probe["url"],
        "version": probe.get("version", ""),
        "models": probe.get("models", []),
        "connected_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    existing["ecosystem"] = ecosystem
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(existing, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)
    return path


def connect_router(url="", model="", styx_home="", api_key="",
                   write=True, timeout=3.0):
    probe = discover_router(url, api_key, timeout)
    result = {"ok": probe["ok"], "url": probe["url"],
              "version": probe.get("version", ""),
              "models": probe.get("models", []),
              "error": probe.get("error", ""), "model": "",
              "config_path": ""}
    if not probe["ok"]:
        return result
    result["model"] = pick_model(probe["models"], model)
    if write and styx_home:
        result["config_path"] = write_shared_config(
            styx_home, probe, result["model"])
    return result
