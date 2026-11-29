"""AI Usage Tracker backend — mounted at ``/api/plugins/ai-usage-tracker/``.

Read-only live subscription-quota aggregation, per Hermes profile:

* ``GET /usage?profile=<name>&refresh=0`` — that profile's provider quota windows.
  Omitted ``profile`` = the profile this server runs in.
* ``GET /profiles`` — the profiles this backend can reach (local machine).
* ``GET /health`` — mount probe.

Every probe runs with the *target profile's* ``HERMES_HOME`` bound through
``hermes_constants``' context-local override, which is per-thread — so one
request can resolve another profile's credentials without touching the server's
own. Secrets are resolved in-process and never serialized: the wire carries
``configured``/``source`` labels only.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query

log = logging.getLogger(__name__)
router = APIRouter()

_DASHBOARD_DIR = Path(__file__).resolve().parent


def _local_module(name: str):
    """Load a sibling module by path (the plugin API is loaded by file location)."""
    key = f"hermes_ai_usage_tracker_{name}"
    module = sys.modules.get(key)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(key, _DASHBOARD_DIR / f"{name}.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


_BROWSER_MONITOR = _local_module("browser_monitor")
_GOOGLE = _local_module("google_one_ai")
_BROWSER = _BROWSER_MONITOR.BrowserMonitor()


_CACHE_TTL_SECONDS = 60.0
_PROBE_TIMEOUT = 12.0
_MAX_WORKERS = 6
# How far back a provider's activity still counts as "active" (drives inclusion).
_ACTIVITY_WINDOW_DAYS = 30

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {}

_FALLBACK_LABELS = {
    "nous": "Nous Portal",
    "openrouter": "OpenRouter",
    "anthropic": "Anthropic",
    "openai-codex": "ChatGPT or Codex Subscription",
    "copilot": "GitHub Copilot",
    "gemini": "Google AI Studio",
    "zai": "Z.AI / GLM",
    "minimax": "MiniMax",
    "kimi-coding": "Kimi / Kimi Coding Plan",
    "deepseek": "DeepSeek",
    "xai": "xAI",
    "opencode-zen": "OpenCode Zen",
    "opencode-go": "OpenCode Go",
    "lmstudio": "LM Studio",
    "custom": "Custom endpoint",
}

# Account balances that are not Hermes routing providers but belong on the same
# page: a REST balance (Venice) and two browser-only billing pages plus the
# Google One AI quota that the Antigravity CLI exposes.
_EXTRA_LABELS = {
    "venice": "Venice.ai",
    "open-design": "OpenDesign",
    "honcho": "Honcho",
    "google-one-ai": "Google One AI",
}
_EXTRA_IDS = frozenset(_EXTRA_LABELS)
_BROWSER_PROVIDERS = frozenset({"honcho", "open-design"})
_VENICE_BASES = frozenset({"https://api.venice.ai", "https://api.venice.ai/api/v1"})
_VENICE_KEY_ENV = re.compile(r"(?:VENICE_API_KEY|HERMES_CUSTOM_API_VENICE_AI_[A-Z0-9_]+_API_KEY)\Z")

# Where a card's external action goes. Quota providers with resets get their
# usage page; balance providers get their billing/top-up page.
_USAGE_LINKS = {
    "openai-codex": "https://chatgpt.com/#settings/Usage",
    "anthropic": "https://console.anthropic.com/settings/usage",
    "nous": "https://portal.nousresearch.com/usage",
    "copilot": "https://github.com/settings/billing",
    "opencode-go": "https://opencode.ai/zen",
    "zai": "https://z.ai/manage-apikey/coding-plan/personal/my-plan",
    "kimi-coding": "https://platform.moonshot.ai/console/usage",
    "minimax": "https://platform.minimax.io/",
    "google-one-ai": "https://one.google.com/",
}
_BILLING_LINKS = {
    "openai-codex": "https://chatgpt.com/#settings/Billing",
    "anthropic": "https://console.anthropic.com/settings/billing",
    "nous": "https://portal.nousresearch.com/billing",
    "openrouter": "https://openrouter.ai/settings/credits",
    "copilot": "https://github.com/settings/billing",
    "opencode-go": "https://opencode.ai/zen",
    "opencode-zen": "https://opencode.ai/zen",
    "zai": "https://z.ai/subscribe",
    "kimi-coding": "https://platform.moonshot.ai/console/account",
    "minimax": "https://platform.minimax.io/user-center/payment/balance",
    "deepseek": "https://platform.deepseek.com/top_up",
    "venice": "https://venice.ai/settings/api",
    "honcho": "https://app.honcho.dev/billing",
    "gemini": "https://aistudio.google.com/apikey",
    "xai": "https://console.x.ai/",
    "google-one-ai": "https://one.google.com/",
}
# Providers whose primary card is a quota with resets (usage page first).
_USAGE_FIRST = frozenset({
    "openai-codex", "anthropic", "nous", "copilot", "opencode-go", "zai",
    "kimi-coding", "minimax", "google-one-ai", "open-design",
})


def _opendesign_url() -> Optional[str]:
    try:
        return _local_module("browser_reader").target("opendesign")
    except Exception:  # noqa: BLE001 - a missing workspace is not an error here
        return None


def _link_for(provider: str, quota: Optional[dict[str, Any]] = None) -> tuple[Optional[str], Optional[str]]:
    """``(url, kind)`` — usage for a provider with reset windows, else billing."""
    if provider == "open-design":
        url = _opendesign_url() or "https://open-design.ai/cloud/dashboard"
        return url, "usage"
    has_windows = bool(quota and quota.get("windows")) if quota is not None else provider in _USAGE_FIRST
    order = ((_USAGE_LINKS, "usage"), (_BILLING_LINKS, "billing"))
    if not has_windows:
        order = tuple(reversed(order))
    for links, kind in order:
        url = links.get(provider)
        if url:
            return url, kind
    return None, None


# Providers whose subscription quota can be read live.
_QUOTA_CAPABLE = frozenset({
    "anthropic", "openai-codex", "openrouter", "nous", "copilot",
    "opencode-go", "opencode-zen", "zai", "kimi-coding", "minimax", "deepseek",
}) | _EXTRA_IDS


_ENV_HINTS = {
    "openrouter": "OPENROUTER_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "copilot": "COPILOT_GITHUB_TOKEN",
    "gemini": "GEMINI_API_KEY",
    "vertex": "GOOGLE_APPLICATION_CREDENTIALS",
    "xai": "XAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "zai": "GLM_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "kimi-coding": "KIMI_API_KEY",
    "opencode-zen": "OPENCODE_ZEN_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
    "kilocode": "KILOCODE_API_KEY",
    "huggingface": "HF_TOKEN",
    "alibaba": "DASHSCOPE_API_KEY",
    "xiaomi": "XIAOMI_API_KEY",
    "nous": "NOUS_API_KEY",
}


# --------------------------------------------------------------------------
# Profile scoping
# --------------------------------------------------------------------------


def _run_in_home(home: Optional[Path], fn: Callable[[], Any]) -> Any:
    """Run ``fn`` with ``home`` bound as this thread's Hermes home.

    The override lives in a ContextVar, so it is thread-local: a request can
    resolve another profile's credentials/state without disturbing the server's
    own profile (and ThreadPoolExecutor workers do NOT inherit the caller's
    context, so every worker binds it itself).
    """
    if home is None:
        return fn()
    try:
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    except Exception:  # noqa: BLE001
        return fn()
    token = set_hermes_home_override(home)
    try:
        return fn()
    finally:
        reset_hermes_home_override(token)


def _server_home() -> Path:
    try:
        from hermes_constants import get_process_hermes_home

        return Path(get_process_hermes_home())
    except Exception:  # noqa: BLE001
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def _profile_rows() -> list[dict[str, Any]]:
    """Every local profile this backend can probe, default first."""
    server_home = _server_home()
    try:
        server_home = server_home.resolve()
    except OSError:
        pass
    rows: list[dict[str, Any]] = []
    try:
        from hermes_cli.profiles import list_profiles

        for info in list_profiles():
            try:
                path = Path(info.path).resolve()
            except OSError:
                continue
            rows.append({
                "name": str(info.name),
                "path": str(path),
                "is_default": bool(getattr(info, "is_default", False)),
                "is_server": path == server_home,
                "gateway_running": bool(getattr(info, "gateway_running", False)),
            })
    except Exception:  # noqa: BLE001 - never fail the page because profile listing broke
        log.debug("profile enumeration failed", exc_info=True)
    if not rows:
        rows = [{"name": "default", "path": str(server_home), "is_default": True,
                 "is_server": True, "gateway_running": False}]
    rows.sort(key=lambda row: (not row["is_default"], row["name"].lower()))
    return rows


def _resolve_profile(name: Optional[str]) -> tuple[Optional[Path], Optional[str], Optional[str]]:
    """``(home, resolved_name, error)`` — ``home=None`` means the server's own profile."""
    wanted = str(name or "").strip()
    rows = _profile_rows()
    if not wanted:
        for row in rows:
            if row["is_server"]:
                return Path(row["path"]), row["name"], None
        return None, None, None
    for row in rows:
        if row["name"] == wanted:
            return Path(row["path"]), row["name"], None
    known = ", ".join(row["name"] for row in rows)
    return None, None, f"Unknown profile {wanted!r} on this machine (known: {known})"


# --------------------------------------------------------------------------
# Provider catalog
# --------------------------------------------------------------------------


def _provider_labels() -> dict[str, str]:
    try:
        from hermes_cli.models_catalog_static import _PROVIDER_LABELS  # type: ignore

        labels = {str(k): str(v) for k, v in dict(_PROVIDER_LABELS).items()}
        labels.update(_EXTRA_LABELS)
        return labels or dict(_FALLBACK_LABELS)
    except Exception:  # noqa: BLE001
        log.debug("provider catalog unavailable, using fallback labels", exc_info=True)
    return {**_FALLBACK_LABELS, **_EXTRA_LABELS}


def _normalize_provider(raw: str) -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return "unattributed"
    if value.startswith("custom:"):
        return "custom"
    aliases = {"openai": "openai-api", "gemini-code-assist": "gemini", "glm": "zai", "moonshot": "kimi-coding"}
    return aliases.get(value, value)


def _active_providers(days: int = _ACTIVITY_WINDOW_DAYS) -> tuple[set[str], dict[str, float]]:
    """Providers with recorded usage in the window — ``{id: last_seen}`` (no token math)."""
    db_path = Path(str(_hermes_home())) / "state.db"
    if not db_path.is_file():
        return set(), {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)) as conn:
            rows = conn.execute(
                "SELECT billing_provider, MAX(last_seen) FROM session_model_usage "
                "WHERE last_seen >= ? GROUP BY billing_provider",
                (cutoff,),
            ).fetchall()
    except Exception:  # noqa: BLE001 - a locked/absent DB must not 500 the pane
        log.debug("activity read failed", exc_info=True)
        return set(), {}
    last_seen: dict[str, float] = {}
    for billing_provider, seen in rows:
        pid = _normalize_provider(billing_provider)
        if pid == "unattributed":
            continue
        last_seen[pid] = max(last_seen.get(pid, 0.0), float(seen or 0.0))
    return set(last_seen), last_seen


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


# --------------------------------------------------------------------------
# Live quota probes
# --------------------------------------------------------------------------


def _window(label: str, used: Optional[float], reset_at: Any = None, detail: Optional[str] = None) -> dict[str, Any]:
    used_value = None if used is None else max(0.0, min(100.0, float(used)))
    return {
        "label": label,
        "used_percent": used_value,
        "remaining_percent": None if used_value is None else max(0.0, min(100.0, 100.0 - used_value)),
        "reset_at": reset_at if isinstance(reset_at, str) else _iso(reset_at),
        "detail": detail,
    }


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return None


def _unavailable(reason: str, *, source: str = "") -> dict[str, Any]:
    return {"available": False, "source": source, "title": "Account limits", "plan": None,
            "windows": [], "details": [], "unavailable_reason": reason, "fetched_at": None}


class _ProbeAuthError(Exception):
    """Credential missing/rejected — reported as an auth reason, never a stack trace."""


class _ProbeUnsupported(Exception):
    """Endpoint exists in the wild but not for this account — report plainly."""


def _runtime_key(provider: str) -> Optional[str]:
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider

        runtime = resolve_runtime_provider(requested=provider) or {}
        key = str(runtime.get("api_key") or "").strip()
        return key or None
    except Exception:  # noqa: BLE001 - missing creds are a normal state, not an error
        log.debug("runtime key resolution failed for %s", provider, exc_info=True)
        return None


def _get_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    with httpx.Client(timeout=_PROBE_TIMEOUT) as client:
        response = client.get(url, headers=headers)
        if response.status_code in (401, 403):
            raise _ProbeAuthError(f"HTTP {response.status_code} — credential rejected or expired")
        response.raise_for_status()
        body = response.text
        if body.strip() == "Not Found":
            raise _ProbeUnsupported("endpoint not offered for this account tier")
        return response.json() or {}


def _serialize_snapshot(snapshot: Any) -> dict[str, Any]:
    windows = []
    for window in getattr(snapshot, "windows", ()) or ():
        used = getattr(window, "used_percent", None)
        windows.append({
            "label": str(getattr(window, "label", "") or "Window"),
            "used_percent": None if used is None else max(0.0, min(100.0, float(used))),
            "remaining_percent": None if used is None else max(0.0, min(100.0, 100.0 - float(used))),
            "reset_at": _iso(getattr(window, "reset_at", None)),
            "detail": getattr(window, "detail", None),
        })
    return {
        "available": bool(getattr(snapshot, "available", False)),
        "source": str(getattr(snapshot, "source", "") or ""),
        "title": str(getattr(snapshot, "title", "") or "Account limits"),
        "plan": getattr(snapshot, "plan", None),
        "windows": windows,
        "details": [str(d) for d in (getattr(snapshot, "details", ()) or ())],
        "unavailable_reason": getattr(snapshot, "unavailable_reason", None),
        "fetched_at": _iso(getattr(snapshot, "fetched_at", None)),
    }


def _probe_standard(provider: str) -> dict[str, Any]:
    from agent.account_usage import fetch_account_usage

    snapshot = fetch_account_usage(provider)
    if snapshot is None:
        return _unavailable("No credentials for this provider in this profile.", source="usage_api")
    return _serialize_snapshot(snapshot)


def _probe_nous() -> dict[str, Any]:
    from agent.account_usage import build_nous_credits_snapshot

    def _fetch():
        from hermes_cli.nous_account import get_nous_portal_account_info

        return get_nous_portal_account_info(force_fresh=True)

    with ThreadPoolExecutor(max_workers=1) as pool:
        info = pool.submit(_fetch).result(timeout=_PROBE_TIMEOUT)
    snapshot = build_nous_credits_snapshot(info)
    if snapshot is None:
        return _unavailable("Not signed in to Nous Portal, or the portal returned no subscription data.",
                            source="portal-account")
    return _serialize_snapshot(snapshot)


def _probe_copilot() -> dict[str, Any]:
    from hermes_cli.copilot_auth import resolve_copilot_token

    try:
        token, _ = resolve_copilot_token()
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"No GitHub Copilot token available ({type(exc).__name__}).")
    if not token:
        return _unavailable("No GitHub Copilot token available. Run `hermes auth` to sign in.")
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "Editor-Version": "vscode/1.96.2",
        "Editor-Plugin-Version": "copilot-chat/0.23.0",
        "User-Agent": "GitHubCopilotChat/0.23.0",
    }
    try:
        with httpx.Client(timeout=_PROBE_TIMEOUT) as client:
            response = client.get("https://api.github.com/copilot_internal/user", headers=headers)
            if response.status_code in (401, 403):
                return _unavailable("GitHub rejected the Copilot token (HTTP %d) — re-run `hermes auth`."
                                    % response.status_code, source="copilot_internal")
            if response.status_code >= 400:
                return _unavailable(f"Copilot quota endpoint returned HTTP {response.status_code}.",
                                    source="copilot_internal")
            payload = response.json() or {}
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Copilot quota probe failed: {type(exc).__name__}: {exc}", source="copilot_internal")

    snapshots = payload.get("quota_snapshots") or {}
    reset_at = payload.get("quota_reset_date") or payload.get("limited_user_reset_date")
    windows: list[dict[str, Any]] = []
    details: list[str] = []
    for key, label in (("premium_interactions", "Premium requests"), ("chat", "Chat"), ("completions", "Completions")):
        entry = snapshots.get(key) or {}
        percent_remaining = entry.get("percent_remaining")
        entitlement, remaining = entry.get("entitlement"), entry.get("remaining")
        if entry.get("unlimited"):
            windows.append({"label": label, "used_percent": None, "remaining_percent": 100.0,
                            "reset_at": reset_at, "detail": "unlimited"})
            continue
        if isinstance(entitlement, (int, float)) and entitlement <= 0:
            details.append(f"{label}: not included in this plan")
            continue
        if percent_remaining is None:
            continue
        detail = (f"{remaining:g} of {entitlement:g} left"
                  if isinstance(entitlement, (int, float)) and isinstance(remaining, (int, float)) else None)
        windows.append(_window(label, 100.0 - float(percent_remaining), reset_at, detail))
    plan = payload.get("copilot_plan") or payload.get("access_type_sku")
    if isinstance(plan, str) and plan:
        details.append(f"Plan: {plan}")
    overage = (snapshots.get("premium_interactions") or {}).get("overage_count")
    if isinstance(overage, (int, float)) and overage > 0:
        details.append(f"Overage requests used: {overage:g}")
    if not windows and not details:
        return _unavailable("Copilot returned no quota windows for this account.", source="copilot_internal")
    return {"available": True, "source": "copilot_internal", "title": "GitHub Copilot limits",
            "plan": plan if isinstance(plan, str) else None, "windows": windows, "details": details,
            "unavailable_reason": None, "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_opencode_go() -> dict[str, Any]:
    key = _runtime_key("opencode-go")
    if not key:
        return _unavailable("No OpenCode Go API key (OPENCODE_GO_API_KEY) in this profile.", source="zen_go_usage")
    try:
        payload = _get_json("https://opencode.ai/zen/go/v1/usage",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"OpenCode Go rejected the API key ({exc}).", source="zen_go_usage")
    except _ProbeUnsupported as exc:  # noqa: BLE001
        return _unavailable(f"OpenCode Go quota not available for this account ({exc}).", source="zen_go_usage")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"OpenCode Go quota probe failed: {type(exc).__name__}: {exc}", source="zen_go_usage")
    usage = payload.get("usage") or {}
    windows = []
    for field, label in (("rolling", "Rolling (5h)"), ("weekly", "Weekly"), ("monthly", "Monthly")):
        entry = usage.get(field) or {}
        percent = entry.get("percent")
        if percent is None:
            continue
        status = entry.get("status")
        windows.append(_window(label, float(percent), entry.get("resetsAt"),
                               None if status in (None, "ok") else f"status: {status}"))
    if not windows:
        return _unavailable("OpenCode Go returned no usage windows.", source="zen_go_usage")
    return {"available": True, "source": "zen_go_usage", "title": "OpenCode Go limits", "plan": "Go",
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_opencode_zen() -> dict[str, Any]:
    key = _runtime_key("opencode-zen")
    if not key:
        return _unavailable("No OpenCode Zen API key (OPENCODE_ZEN_API_KEY) in this profile.", source="zen_credits")
    for url in ("https://api.opencode.ai/v1/credits", "https://opencode.ai/zen/v1/credits"):
        try:
            payload = _get_json(url, {"Authorization": f"Bearer {key}", "Accept": "application/json"})
        except _ProbeUnsupported:
            continue
        except _ProbeAuthError as exc:  # noqa: BLE001
            return _unavailable(f"OpenCode Zen rejected the API key ({exc}).", source="zen_credits")
        except Exception:  # noqa: BLE001
            continue
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        total, used, remaining = data.get("total_credits"), data.get("used_credits"), data.get("remaining_credits")
        windows: list[dict[str, Any]] = []
        details: list[str] = []
        if isinstance(total, (int, float)) and isinstance(used, (int, float)) and total > 0:
            windows.append(_window("Credits", float(used) / float(total) * 100.0, None,
                                   f"${float(remaining or 0):,.2f} of ${float(total):,.2f} left"))
        elif isinstance(remaining, (int, float)):
            details.append(f"Credits remaining: ${float(remaining):,.2f}")
        if windows or details:
            return {"available": True, "source": "zen_credits", "title": "OpenCode Zen credits", "plan": None,
                    "windows": windows, "details": details, "unavailable_reason": None,
                    "fetched_at": datetime.now(timezone.utc).isoformat()}
    return _unavailable("OpenCode Zen exposes no reachable credits/usage endpoint for this key — "
                        "it is pay-as-you-go.", source="zen_credits")


def _probe_zai() -> dict[str, Any]:
    key = _runtime_key("zai")
    if not key:
        return _unavailable("No Z.AI / GLM API key (GLM_API_KEY) in this profile.", source="zai_quota")
    try:
        payload = _get_json("https://api.z.ai/api/monitor/usage/quota/limit",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"Z.AI rejected the API key ({exc}).", source="zai_quota")
    except _ProbeUnsupported as exc:  # noqa: BLE001
        return _unavailable(f"Z.AI quota not available for this account ({exc}).", source="zai_quota")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Z.AI quota probe failed: {type(exc).__name__}: {exc}", source="zai_quota")
    windows: list[dict[str, Any]] = []
    for item in payload.get("limits") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").upper()
        percent = item.get("percentage")
        total, current, usage_value = item.get("total"), item.get("currentValue"), item.get("usage")
        if percent is None and isinstance(current, (int, float)) and isinstance(total or usage_value, (int, float)):
            base = total or usage_value
            if base:
                percent = float(current) / float(base) * 100.0
        if kind == "TOKENS_LIMIT":
            label = "Session (5h)"
        elif kind == "TIME_LIMIT":
            label = "Tool quota"
        elif item.get("unit") == 6:
            label = "Weekly"
        else:
            label = kind.replace("_", " ").title() or "Limit"
        remaining = item.get("remaining")
        window = _window(label, percent, None, f"{remaining} left" if remaining is not None else None)
        if window["used_percent"] is not None:
            windows.append(window)
    if not windows:
        return _unavailable("Z.AI returned no parseable quota limits.", source="zai_quota")
    return {"available": True, "source": "zai_quota", "title": "Z.AI coding plan limits", "plan": None,
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_kimi() -> dict[str, Any]:
    key = _runtime_key("kimi-coding")
    if not key:
        return _unavailable("No Kimi API key (KIMI_API_KEY) in this profile.", source="kimi_usages")
    try:
        payload = _get_json("https://api.kimi.com/coding/v1/usages",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"Kimi rejected the API key ({exc}).", source="kimi_usages")
    except _ProbeUnsupported as exc:  # noqa: BLE001
        return _unavailable(f"Kimi coding plan quota not available for this account ({exc}).", source="kimi_usages")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Kimi quota probe failed: {type(exc).__name__}: {exc}", source="kimi_usages")

    windows: list[dict[str, Any]] = []
    usage = payload.get("usage") or {}

    def _num(value: Any) -> Optional[float]:
        try:
            return float(str(value))
        except (TypeError, ValueError):
            return None

    used, limit = _num(usage.get("used")), _num(usage.get("limit"))
    if used is not None and limit:
        windows.append(_window("Weekly", used / limit * 100.0, usage.get("resetTime"),
                               f"{max(0.0, limit - used):g} of {limit:g} left"))
    for entry in payload.get("limits") or []:
        if isinstance(entry, dict) and entry.get("percentage") is not None:
            windows.append(_window(str(entry.get("window") or entry.get("name") or "Limit"),
                                   float(entry["percentage"]),
                                   entry.get("resetTime") or entry.get("reset_time")))
    if not windows:
        return _unavailable("Kimi returned no parseable usage windows.", source="kimi_usages")
    return {"available": True, "source": "kimi_usages", "title": "Kimi coding plan limits", "plan": None,
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_minimax() -> dict[str, Any]:
    key = _runtime_key("minimax")
    if not key:
        return _unavailable("No MiniMax API key (MINIMAX_API_KEY) in this profile.", source="minimax_remains")
    payload = None
    last_error: Optional[str] = None
    for url in ("https://api.minimax.io/v1/api/openplatform/coding_plan/remains",
                "https://www.minimax.io/v1/api/openplatform/coding_plan/remains"):
        try:
            payload = _get_json(url, {"Authorization": f"Bearer {key}", "Accept": "application/json"})
            break
        except _ProbeAuthError as exc:  # noqa: BLE001
            return _unavailable(f"MiniMax rejected the API key ({exc}).", source="minimax_remains")
        except _ProbeUnsupported as exc:  # noqa: BLE001
            return _unavailable(f"MiniMax coding plan quota not available for this account ({exc}).",
                                source="minimax_remains")
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
    if payload is None:
        return _unavailable(f"MiniMax quota probe failed: {last_error}", source="minimax_remains")

    windows: list[dict[str, Any]] = []
    for row in payload.get("model_remains") or []:
        if not isinstance(row, dict):
            continue
        model_name = str(row.get("model_name") or "Model")
        for total_key, remaining_key, label in (("current_interval_total_count", "current_interval_usage_count", "5h"),
                                                ("current_weekly_total_count", "current_weekly_usage_count", "weekly")):
            total, remaining = row.get(total_key), row.get(remaining_key)
            if isinstance(total, (int, float)) and total > 0 and isinstance(remaining, (int, float)):
                left = min(max(remaining, 0), total)
                windows.append(_window(f"{model_name} · {label}", (total - left) / total * 100.0, None,
                                       f"{left:g} of {total:g} left"))
    if not windows:
        return _unavailable("MiniMax returned no parseable coding-plan rows.", source="minimax_remains")
    return {"available": True, "source": "minimax_remains", "title": "MiniMax coding plan limits", "plan": None,
            "windows": windows, "details": [], "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _probe_deepseek() -> dict[str, Any]:
    key = _runtime_key("deepseek")
    if not key:
        return _unavailable("No DeepSeek API key (DEEPSEEK_API_KEY) in this profile.", source="deepseek_balance")
    try:
        payload = _get_json("https://api.deepseek.com/user/balance",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"DeepSeek balance probe failed: {type(exc).__name__}: {exc}", source="deepseek_balance")
    details = [f"{info.get('currency') or ''} {info.get('total_balance')} balance".strip()
               for info in payload.get("balance_infos") or []
               if isinstance(info, dict) and info.get("total_balance") is not None]
    if not details:
        return _unavailable("DeepSeek returned no balance rows.", source="deepseek_balance")
    return {"available": True, "source": "deepseek_balance", "title": "DeepSeek balance", "plan": None,
            "windows": [], "details": details, "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def _venice_key() -> Optional[str]:
    """The profile's Venice inference key, resolved in-process (never serialized)."""
    key = _runtime_key("venice")
    if key:
        return key
    environment = str(os.environ.get("VENICE_API_KEY") or "").strip()
    if environment:
        return environment
    try:
        from hermes_cli.config import get_env_value_prefer_dotenv, load_config_readonly

        for provider in load_config_readonly().get("custom_providers") or []:
            if not isinstance(provider, dict):
                continue
            if str(provider.get("base_url") or "").rstrip("/") not in _VENICE_BASES:
                continue
            ref = provider.get("key_env")
            if not isinstance(ref, str) or not _VENICE_KEY_ENV.fullmatch(ref):
                continue
            value = get_env_value_prefer_dotenv(ref)
            if isinstance(value, str) and value.strip() and not value.startswith("op://"):
                return value.strip()
    except Exception:  # noqa: BLE001 - missing config is a normal state
        log.debug("Venice config lookup failed", exc_info=True)
    try:
        from vaultknox import AutonomousSecretsStore

        value = AutonomousSecretsStore().get("VENICE_API_KEY")
        if isinstance(value, str) and value.strip():
            return value.strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _money(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _probe_venice() -> dict[str, Any]:
    key = _venice_key()
    if not key:
        return _unavailable(
            "No Venice API key for this profile — set VENICE_API_KEY (or the configured Venice custom "
            "provider) to read the account balance.",
            source="venice_rate_limits",
        )
    try:
        payload = _get_json("https://api.venice.ai/api/v1/api_keys/rate_limits",
                            {"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except _ProbeAuthError as exc:  # noqa: BLE001
        return _unavailable(f"Venice rejected the API key ({exc}).", source="venice_rate_limits")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(f"Venice balance probe failed: {type(exc).__name__}: {exc}",
                            source="venice_rate_limits")

    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload
    balances = data.get("balances")
    if not isinstance(balances, dict):
        balances = {}
    details: list[str] = []
    usd = _money(balances.get("USD"))
    if usd is not None:
        details.append(f"USD balance: ${usd:,.2f}")
    diem = _money(balances.get("DIEM"))
    if diem is not None:
        details.append(f"DIEM remaining: {diem:g} DIEM")
    bundled = _money(balances.get("BUNDLED_CREDITS"))
    if bundled is not None:
        details.append(f"Bundled credits: ${bundled:,.2f}")
    access = data.get("accessPermitted")
    if isinstance(access, bool):
        details.append("Key access permitted: " + ("Yes" if access else "No"))
    tier = data.get("apiTier")
    if not isinstance(tier, dict):
        tier = {}
    if isinstance(tier.get("isCharged"), bool):
        details.append("Pay per use: " + ("Yes" if tier["isCharged"] else "No"))
    if not details:
        return _unavailable("Venice returned no balance fields for this key.", source="venice_rate_limits")
    return {"available": True, "source": "venice_rate_limits", "title": "Venice account balance", "plan": None,
            "windows": [], "details": details, "unavailable_reason": None,
            "fetched_at": datetime.now(timezone.utc).isoformat()}


_BROWSER_STATE_TEXT = {
    "login_required": "sign-in needed",
    "busy": "check in progress",
    "setup": "setup needed",
    "unavailable": "unavailable",
}


def _local_time(iso: Any) -> Optional[str]:
    if not isinstance(iso, str):
        return None
    try:
        value = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value.astimezone().strftime("%-d %b, %H:%M local")


def _browser_quota(provider: str, row: dict[str, Any]) -> dict[str, Any]:
    metrics = row.get("metrics") or []
    details: list[str] = []
    plan = None
    reset_duration = None
    weekly_remaining = None
    for metric in metrics:
        label, value, unit = metric.get("label"), metric.get("value"), metric.get("unit")
        if label == "Credit balance":
            details.append(f"Credit balance: ${value} USD" if unit == "USD" else f"Credit balance: {value} {unit}".strip())
        elif label == "Weekly quota remaining":
            try:
                weekly_remaining = float(value)
            except (TypeError, ValueError):
                weekly_remaining = None
        elif label == "Remaining reset duration":
            reset_duration = value
        elif label == "Plan":
            plan = value
        elif label == "End date":
            details.append(f"Period ends: {value}")

    windows = []
    if weekly_remaining is not None:
        windows.append(_window("Weekly", 100.0 - weekly_remaining, None,
                               f"resets in {reset_duration}" if reset_duration else None))

    state = row.get("state")
    if state != "ok":
        state_text = str(state or "unavailable")
        text = _BROWSER_STATE_TEXT.get(state_text, state_text)
        details.append(f"Latest check: {text}.")
    if row.get("stale") and row.get("last_success"):
        details.append(f"Last good reading: {_local_time(row['last_success'])}.")
    title = "OpenDesign balance" if provider == "open-design" else "Honcho balance"
    source = "opendesign_browser" if provider == "open-design" else "honcho_browser"
    reason = row.get("reason")
    if not metrics and state == "login_required":
        command = "scripts/browser-login " + ("opendesign" if provider == "open-design" else "honcho")
        reason = f"Sign-in needed — run {command} on the machine running Hermes, then Refresh."
    if not metrics:
        error = _unavailable(reason or "No balance has been read yet.", source=source)
        error["title"] = title
        return error
    return {"available": True, "source": source, "title": title, "plan": plan,
            "windows": windows, "details": details,
            "unavailable_reason": None if state == "ok" else reason,
            "fetched_at": row.get("last_success")}


def _probe_browser(provider: str) -> dict[str, Any]:
    _BROWSER.ensure_started()
    monitor_id = "opendesign" if provider == "open-design" else provider
    title = "OpenDesign balance" if provider == "open-design" else "Honcho balance"
    source = "opendesign_browser" if provider == "open-design" else "honcho_browser"
    row = _BROWSER.snapshot(monitor_id)
    if row.get("running") and not row.get("metrics"):
        error = _unavailable("Reading the billing page in the background — this can take up to a minute.",
                             source=source)
        error["title"] = title
        return error
    return _browser_quota(provider, row)


def _probe_google_one_ai() -> dict[str, Any]:
    _GOOGLE.ensure_refreshing()
    return _GOOGLE.quota()


_PROBES: dict[str, Callable[[], dict[str, Any]]] = {
    "anthropic": lambda: _probe_standard("anthropic"),
    "openai-codex": lambda: _probe_standard("openai-codex"),
    "openrouter": lambda: _probe_standard("openrouter"),
    "nous": _probe_nous,
    "copilot": _probe_copilot,
    "opencode-go": _probe_opencode_go,
    "opencode-zen": _probe_opencode_zen,
    "zai": _probe_zai,
    "kimi-coding": _probe_kimi,
    "minimax": _probe_minimax,
    "deepseek": _probe_deepseek,
    "venice": _probe_venice,
    "honcho": lambda: _probe_browser("honcho"),
    "open-design": lambda: _probe_browser("open-design"),
    "google-one-ai": _probe_google_one_ai,
}


def _configured_providers() -> set[str]:
    """Providers with resolvable credentials in the bound profile — names only."""
    configured: set[str] = set()
    for provider in _provider_labels():
        try:
            from hermes_cli.auth import get_provider_auth_state

            state = get_provider_auth_state(provider)
        except Exception:  # noqa: BLE001
            state = None
        if state:
            configured.add(provider)
            continue
        try:
            from hermes_cli.auth import read_credential_pool

            pool = read_credential_pool(provider)
            entries = pool if isinstance(pool, list) else [
                e for e in ((pool or {}).get(provider) or (pool or {}).get("entries") or []) if isinstance(e, dict)
            ]
            if entries:
                configured.add(provider)
                continue
        except Exception:  # noqa: BLE001
            log.debug("credential pool read failed for %s", provider, exc_info=True)
        env_hint = _ENV_HINTS.get(provider)
        if env_hint and os.environ.get(env_hint):
            configured.add(provider)
    # Account-level readers: Venice needs a key, the browser pages and the
    # Antigravity snapshot do not depend on Hermes credentials.
    for provider in _EXTRA_IDS:
        if provider == "venice":
            if _venice_key():
                configured.add(provider)
        elif provider == "google-one-ai":
            if _GOOGLE.snapshot():
                configured.add(provider)
        else:
            configured.add(provider)
    return configured


# --------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------


def _build_payload(home: Optional[Path], profile_name: Optional[str], refresh: bool = False) -> dict[str, Any]:
    started = time.time()
    # Start the cached account readers lazily: no browser or CLI is launched
    # until the page is actually opened. A manual refresh nudges them.
    _BROWSER.ensure_started()
    _GOOGLE.ensure_refreshing()
    if refresh:
        _BROWSER.trigger()
        _GOOGLE.request_refresh()
    labels = _provider_labels()
    active, last_seen = _run_in_home(home, _active_providers)
    configured = _run_in_home(home, _configured_providers)

    targets = sorted(((active | configured) & _QUOTA_CAPABLE) | _EXTRA_IDS)
    probes: dict[str, dict[str, Any]] = {}
    if targets:
        with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(targets))) as pool:
            futures = {
                pool.submit(_run_in_home, home, _PROBES[pid]): pid
                for pid in targets
            }
            for future in as_completed(futures):
                pid = futures[future]
                try:
                    probes[pid] = future.result()
                except Exception as exc:  # noqa: BLE001 - one probe must never sink the page
                    log.debug("quota probe failed for %s", pid, exc_info=True)
                    probes[pid] = _unavailable(f"Probe failed: {type(exc).__name__}: {exc}")

    names = sorted(active | configured | _EXTRA_IDS, key=lambda pid: (labels.get(pid) or pid).lower())

    providers = []
    for pid in names:
        quota = probes.get(pid) or _unavailable(
            "No public subscription-quota API for this provider." if pid in labels
            else "Provider not in the Hermes catalog.",
            source="none",
        )
        link_url, link_kind = _link_for(pid, quota)
        providers.append({
            "id": pid,
            "label": labels.get(pid, pid.replace("-", " ").title()),
            "configured": pid in configured,
            "quota_capable": pid in _QUOTA_CAPABLE,
            "active": pid in active,
            "last_active_at": last_seen.get(pid),
            "billing_url": link_url,
            "link_kind": link_kind,
            "quota": quota,
        })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profile": profile_name,
        "probe_seconds": round(time.time() - started, 2),
        "profiles": _profile_rows(),
        "providers": providers,
    }


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@router.get("/profiles")
def get_profiles() -> dict[str, Any]:
    return {"profiles": _profile_rows()}


@router.get("/usage")
def get_usage(
    profile: Optional[str] = Query(None, description="Hermes profile name; omit for this server's own"),
    refresh: bool = Query(False),
) -> dict[str, Any]:
    home, resolved, error = _resolve_profile(profile)
    if error:
        raise HTTPException(status_code=404, detail=error)
    key = f"profile={resolved or ''}"
    now = time.time()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and not refresh and (now - entry["at"]) < _CACHE_TTL_SECONDS:
            payload = dict(entry["payload"])
            payload["cached"] = True
            payload["cache_age_seconds"] = round(now - entry["at"], 1)
            return payload
    payload = _build_payload(home, resolved, refresh)
    payload["cached"] = False
    payload["cache_age_seconds"] = 0.0
    with _cache_lock:
        _cache[key] = {"at": time.time(), "payload": payload}
    return payload


@router.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "plugin": "ai-usage-tracker", "cached_profiles": sorted(_cache)}


@router.post("/open-billing")
def open_billing(payload: dict[str, Any]) -> dict[str, Any]:
    """Open a provider's own usage or billing page in the user's browser.

    Only the fixed links in ``_USAGE_LINKS``/``_BILLING_LINKS`` can be opened —
    the request names a provider, never a URL — and nothing is clicked or paid
    for on the user's behalf.
    """
    provider = str(payload.get("provider") or "").strip()
    if not provider or provider not in _provider_labels():
        raise HTTPException(status_code=404, detail="Unknown provider")
    url, kind = _link_for(provider)
    if not url:
        raise HTTPException(status_code=404, detail="No billing page for this provider")
    try:
        subprocess.Popen(
            ["xdg-open", url],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not open the browser: {exc}") from exc
    log.info("opened %s page for %s", kind, provider)
    return {"opened": True, "provider": provider, "kind": kind, "url": url}
