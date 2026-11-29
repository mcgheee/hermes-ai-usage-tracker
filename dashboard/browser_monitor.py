"""Background, cached browser-balance checks.

The browser is slow and should never sit between the page and its data, so
checks run on a daemon thread and the API only reads the latest snapshot. A
failed check keeps the last good metrics with their own timestamp and marks
the row stale; it never zeroes a balance.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

PROVIDERS = ("honcho", "opendesign")
INTERVAL_SECONDS = 900
STALE_AFTER_SECONDS = 900
COOLDOWN_SECONDS = 10

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _parse_epoch(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def cache_path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / \
        "ai-usage-tracker" / "billing-cache.json"


_reader_lock = threading.Lock()


def _default_reader(provider: str) -> dict:
    import importlib.util
    import sys

    key = "hermes_ai_usage_tracker_browser_reader"
    with _reader_lock:
        module = sys.modules.get(key)
        if module is None:
            path = Path(__file__).with_name("browser_reader.py")
            spec = importlib.util.spec_from_file_location(key, path)
            if spec is None or spec.loader is None:
                raise ImportError("cannot load browser_reader")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)  # publish only after a complete load
            sys.modules[key] = module
    return module.read_provider(provider)


class BrowserMonitor:
    def __init__(
        self,
        reader: Callable[[str], dict] | None = None,
        interval: int = INTERVAL_SECONDS,
        stale_after: int = STALE_AFTER_SECONDS,
        cooldown: int = COOLDOWN_SECONDS,
    ) -> None:
        self.reader = reader or _default_reader
        self.interval = interval
        self.stale_after = stale_after
        self.cooldown = cooldown
        self._lock = threading.Lock()
        self._scheduler: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_trigger: float | None = None
        self.rows: dict[str, dict[str, Any]] = {
            provider: {
                "state": "unavailable", "metrics": [], "reason": "Not checked yet.",
                "last_attempt": None, "last_success": None, "success_epoch": None, "running": False,
            }
            for provider in PROVIDERS
        }
        self._load()

    # -- persistence ------------------------------------------------------

    def _load(self) -> None:
        try:
            with cache_path().open(encoding="utf-8") as handle:
                saved = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(saved, dict):
            return
        for provider in PROVIDERS:
            row = saved.get(provider)
            if not isinstance(row, dict) or row.get("state") != "ok":
                continue
            metrics = self._clean_metrics(row.get("metrics"))
            if not metrics:
                continue
            epoch = _parse_epoch(row.get("last_success"))
            if epoch is None:
                continue
            self.rows[provider].update(
                state="ok", metrics=metrics, reason=None,
                last_success=row.get("last_success"), success_epoch=epoch,
            )

    def _save(self, provider: str) -> None:
        row = self.rows[provider]
        if row["state"] != "ok" or not row["metrics"]:
            return
        path = cache_path()
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._lock:
                payload = {
                    provider: {
                        "state": "ok", "metrics": self.rows[provider]["metrics"],
                        "last_success": self.rows[provider]["last_success"],
                    }
                    for provider in PROVIDERS
                    if self.rows[provider]["state"] == "ok" and self.rows[provider]["metrics"]
                }
            fd, tmp = tempfile.mkstemp(prefix=".billing-", dir=path.parent)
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
        except OSError:
            pass  # a cache write must never break a check

    @staticmethod
    def _clean_metrics(value: Any) -> list[dict[str, str]]:
        metrics = []
        if not isinstance(value, list):
            return metrics
        for metric in value[:20]:
            if isinstance(metric, dict) and all(isinstance(metric.get(k), str) for k in ("label", "value", "unit")):
                metrics.append({k: metric[k][:200] for k in ("label", "value", "unit")})
        return metrics

    # -- scheduling -------------------------------------------------------

    def ensure_started(self) -> None:
        with self._lock:
            if self._scheduler is not None and self._scheduler.is_alive():
                return
            self._scheduler = threading.Thread(target=self._schedule, name="browser-balance-monitor", daemon=True)
            self._scheduler.start()

    def close(self) -> None:
        self._stop.set()

    def _schedule(self) -> None:
        while not self._stop.is_set():
            self.trigger(force=True)
            if self._stop.wait(self.interval):
                break

    def trigger(self, force: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            if any(self.rows[p]["running"] for p in PROVIDERS):
                return "busy"
            if not force and self._last_trigger is not None and now - self._last_trigger < self.cooldown:
                return "cooldown"
            self._last_trigger = now
            for provider in PROVIDERS:
                self.rows[provider]["running"] = True
                self.rows[provider]["last_attempt"] = _now_iso()
                thread = threading.Thread(target=self._run, args=(provider,), name=f"billing-{provider}", daemon=True)
                thread.start()
            return "started"

    def _run(self, provider: str) -> None:
        state, metrics, reason = "unavailable", [], None
        try:
            result = self.reader(provider)
            if not isinstance(result, dict) or result.get("state") not in (
                "ok", "login_required", "busy", "setup", "unavailable",
            ):
                raise ValueError("invalid reader result")
            state = result["state"]
            metrics = self._clean_metrics(result.get("metrics"))
            reason = result.get("reason") if isinstance(result.get("reason"), str) else None
            if state != "ok" and not metrics:
                state = result["state"]
        except Exception:  # noqa: BLE001 - one provider must never sink the monitor
            log.debug("browser reader failed for %s", provider, exc_info=True)
            state, metrics, reason = "unavailable", [], "The browser reader failed."
        with self._lock:
            row = self.rows[provider]
            row["state"] = state
            if state == "ok" and metrics:
                row["metrics"] = metrics
                row["last_success"] = _now_iso()
                row["success_epoch"] = time.time()
            row["reason"] = reason
            row["running"] = False
        if state == "ok" and metrics:
            self._save(provider)

    # -- read -------------------------------------------------------------

    def snapshot(self, provider: str) -> dict[str, Any]:
        with self._lock:
            row = dict(self.rows[provider])
        now = time.time()
        epoch = row.pop("success_epoch", None)
        stale = epoch is None or (now - epoch) >= self.stale_after
        row["stale"] = bool(stale)
        return row
