"""Google One AI (Antigravity) quota snapshot reader.

Google exposes no quota API for the Google One AI plan. The supported read
path is the Antigravity CLI status line: an idle ``agy`` session pushes the
same quota object the CLI renders, and this module keeps only the fields it
needs (window names, remaining fraction, reset time, plan tier).

A snapshot is shared with any other local reader through
``$XDG_CACHE_HOME/ai-account-monitor/agy-quota.json`` when it exists. Fresh
reads are written to the plugin's own cache. The probe sends no prompt and
performs no inference; it starts an idle CLI in a pseudo-terminal, lets the
status line fire, and terminates it.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
import pty
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

MAX_AGE_SECONDS = 300
PROBE_MAX_AGE_SECONDS = 120
INTERVAL_SECONDS = 900
_NAME = re.compile(r"^[A-Za-z0-9_. -]{1,80}$")
# The only quota windows Antigravity reports today. Unknown keys are dropped:
# a status-line payload is not trusted to invent new fields.
_KNOWN_WINDOWS = frozenset({"gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"})

_lock = threading.Lock()
_refresh_event = threading.Event()
_thread: threading.Thread | None = None
_probe_lock = threading.Lock()


# --------------------------------------------------------------------------
# Paths and validation
# --------------------------------------------------------------------------


def cache_path() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "ai-usage-tracker" / "agy-quota.json"


def shared_cache_path() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "ai-account-monitor" / "agy-quota.json"


def agy_binary() -> str | None:
    explicit = os.environ.get("AI_USAGE_TRACKER_AGY_BIN", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("agy")
    if found:
        return found
    if Path("/opt/AntigravityCLI/agy").is_file():
        return "/opt/AntigravityCLI/agy"
    return None


def _number(value: Any, low: float = 0, high: float = 1e12) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and low <= value <= high


def _safe_name(value: Any) -> str | None:
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def sanitize_snapshot(payload: Any, now: float | None = None) -> dict[str, Any]:
    """Keep a fixed, validated subset of the CLI payload; drop everything else."""
    if not isinstance(payload, dict):
        raise ValueError("invalid payload")
    result: dict[str, Any] = {"observed_at": time.time() if now is None else now, "quota": {}}
    plan = _safe_name(payload.get("plan_tier"))
    if plan:
        result["plan"] = plan
    quota = payload.get("quota")
    if isinstance(quota, dict):
        for key, value in list(quota.items())[:50]:
            if not _safe_name(key) or key not in _KNOWN_WINDOWS or not isinstance(value, dict):
                continue
            item: dict[str, Any] = {}
            for field, high in (("remaining_fraction", 1), ("remaining_amount", 1e12), ("reset_in_seconds", 1e9)):
                if _number(value.get(field), 0, high):
                    item[field] = value[field]
            stamp = value.get("reset_time")
            if isinstance(stamp, str) and len(stamp) <= 40:
                try:
                    parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if parsed.tzinfo is not None and parsed.year >= 2000:
                        item["reset_time"] = parsed.astimezone(dt.timezone.utc).isoformat()
                except ValueError:
                    pass
            if isinstance(value.get("disabled"), bool):
                item["disabled"] = value["disabled"]
            if item:
                result["quota"][key] = item
    return result


def _valid_snapshot(path: Path) -> dict[str, Any] | None:
    try:
        with path.open(encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    observed = raw.get("observed_at")
    if isinstance(observed, bool) or not isinstance(observed, (int, float)) or not _number(observed, 0, 253402300799):
        return None
    observed_value = float(observed)
    try:
        return sanitize_snapshot({"plan_tier": raw.get("plan"), "quota": raw.get("quota")}, observed_value)
    except ValueError:
        return None


def snapshot() -> dict[str, Any] | None:
    """Freshest valid snapshot from the plugin cache or the shared cache."""
    candidates = []
    for path in (cache_path(), shared_cache_path()):
        value = _valid_snapshot(path)
        if value is not None:
            candidates.append(value)
    if not candidates:
        return None
    return max(candidates, key=lambda item: item["observed_at"])


def _write_cache(payload: dict[str, Any]) -> None:
    path = cache_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".agy-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, allow_nan=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# --------------------------------------------------------------------------
# Probe
# --------------------------------------------------------------------------


def _kill_marked(marker: str) -> None:
    """Kill every process that inherited this probe's marker (agy may detach)."""
    encoded = marker.encode("utf-8", "replace")
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            environment = (entry / "environ").read_bytes()
        except OSError:
            continue
        if encoded in environment:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


def _probe_once() -> bool:
    """Run an idle agy with a private status line; True when a snapshot landed."""
    agy = agy_binary()
    if not agy:
        return False
    if not _probe_lock.acquire(blocking=False):
        return False
    marker = f"ai-usage-tracker-probe-{os.getpid()}-{time.time_ns()}"
    try:
        hook = str(Path(__file__).with_name("agy_hook.py"))
        settings = {
            "statusLine": {
                "type": "command",
                "enabled": True,
                "stack_with_default": True,
                "command": shlex.join([sys.executable, hook]),
            }
        }
        master, slave = pty.openpty()
        child = None
        try:
            start = time.time()
            deadline = time.monotonic() + 12
            env = {k: v for k, v in os.environ.items()}
            env["TERM"] = "xterm-256color"
            env["AI_USAGE_TRACKER_AGY_CACHE"] = str(cache_path())
            env["AI_USAGE_TRACKER_PROBE_ID"] = marker
            child = subprocess.Popen(
                [agy, "--settings", json.dumps(settings)],
                cwd=str(Path.home()), env=env, stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True,
            )
            while child.poll() is None and time.monotonic() < deadline:
                if select.select([master], [], [], 0.2)[0]:
                    os.read(master, 65536)  # discard; terminal output may carry account details
                try:
                    if cache_path().stat().st_mtime >= start:
                        return True
                except FileNotFoundError:
                    pass
            try:
                return cache_path().stat().st_mtime >= start
            except FileNotFoundError:
                return False
        finally:
            if child is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=1)
                for stream in (child.stdin, child.stdout, child.stderr):
                    with contextlib.suppress(Exception):
                        if stream is not None:
                            stream.close()
            os.close(slave)
            os.close(master)
            _kill_marked(marker)
    finally:
        _probe_lock.release()


def probe_enabled() -> bool:
    return os.environ.get("AI_USAGE_TRACKER_AGY_PROBE", "1") != "0"


def refresh(force: bool = False) -> dict[str, Any] | None:
    """Return a snapshot, probing first when it is old and probing is enabled."""
    current = snapshot()
    now = time.time()
    age = None if current is None else now - current["observed_at"]
    if current is not None and not force and age is not None and age <= PROBE_MAX_AGE_SECONDS:
        return current
    if probe_enabled() and agy_binary():
        _probe_once()
        current = snapshot() or current
    return current


def ensure_refreshing() -> None:
    """Start one daemon refresher (immediate check, then every 15 minutes)."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, name="google-one-ai-refresh", daemon=True)
        _thread.start()


def request_refresh() -> None:
    _refresh_event.set()


def _loop() -> None:
    while True:
        try:
            refresh(force=True)
        except Exception:  # noqa: BLE001 - the refresher must survive a failed probe
            pass
        if _refresh_event.wait(INTERVAL_SECONDS):
            _refresh_event.clear()


# --------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------


def _window(label: str, remaining: float, reset_at: str | None, detail: str | None = None) -> dict[str, Any]:
    remaining = max(0.0, min(100.0, float(remaining)))
    return {
        "label": label,
        "used_percent": 100.0 - remaining,
        "remaining_percent": remaining,
        "reset_at": reset_at,
        "detail": detail,
    }


_LABELS = {
    "gemini-5h": "5h window",
    "gemini-weekly": "Weekly",
    "3p-5h": "3P 5h",
    "3p-weekly": "3P weekly",
}


def quota() -> dict[str, Any]:
    """Standard quota dict for the AI usage payload."""
    current = snapshot()
    if current is None:
        return {
            "available": False, "source": "agy-statusline", "title": "Google One AI limits", "plan": None,
            "windows": [], "details": [],
            "unavailable_reason": "No Antigravity quota snapshot yet — run `agy` once, or enable the "
                                  "background probe (AI_USAGE_TRACKER_AGY_PROBE=1, the default).",
            "fetched_at": None,
        }
    windows: list[dict[str, Any]] = []
    details: list[str] = []
    for key, item in (current.get("quota") or {}).items():
        label = _LABELS.get(key, str(key).replace("-", " ").title())
        if "remaining_fraction" in item:
            fraction = float(item["remaining_fraction"]) * 100.0
            reset = item.get("reset_time") if isinstance(item.get("reset_time"), str) else None
            windows.append(_window(label, fraction, reset, "disabled" if item.get("disabled") is True else None))
        elif "remaining_amount" in item and _number(item["remaining_amount"]):
            details.append(f"{label} remaining: {item['remaining_amount']:g}")
    observed = dt.datetime.fromtimestamp(float(current["observed_at"]), dt.timezone.utc)
    age = max(0.0, time.time() - float(current["observed_at"]))
    details.append("Observed: " + observed.astimezone().strftime("%-d %b, %H:%M local"))
    if age > MAX_AGE_SECONDS:
        details.append(f"Snapshot is {int(age // 60)} min old — not a live reading; run `agy` for a fresh one.")
    if not windows:
        return {
            "available": False, "source": "agy-statusline", "title": "Google One AI limits",
            "plan": current.get("plan"), "windows": [], "details": details,
            "unavailable_reason": "The snapshot carried no quota windows.",
            "fetched_at": observed.isoformat(),
        }
    return {
        "available": True, "source": "agy-statusline", "title": "Google One AI limits",
        "plan": current.get("plan"), "windows": windows, "details": details,
        "unavailable_reason": None, "fetched_at": observed.isoformat(),
    }
