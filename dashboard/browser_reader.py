"""Private, read-only Chromium reader for browser-only account pages.

Honcho and OpenDesign expose their balances only behind a signed-in web
session, so this module reads the provider's own billing page in a dedicated
headless Chromium profile. It never writes anything to the provider, never
reads the user's everyday browser, and never handles a credential itself:
sign-in is a manual, headed run of::

    python browser_reader.py login honcho
    python browser_reader.py login opendesign

The plugin backend only ever calls :func:`read_provider`, which starts a
bounded child process so a browser hang can never block the dashboard.

States returned: ``ok``, ``login_required``, ``busy``, ``setup``,
``unavailable``. Anything not recognised is ``unavailable`` — a fail-closed
parser never guesses a balance.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

PROVIDERS = ("honcho", "opendesign")
_LOGIN_PATHS = {"honcho": "/login", "opendesign": "/cloud/login"}
_WORKSPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_CHROME_CANDIDATES = ("/usr/bin/google-chrome-stable", "/usr/bin/google-chrome", "/usr/bin/chromium")
_FIREFOX_CANDIDATES = ("/usr/bin/firefox", "/usr/sbin/firefox", "/snap/bin/firefox")
_ENGINES = ("firefox", "chrome")
_EMPTY = {"state": "unavailable", "metrics": [], "reason": None}
_TIMEOUT_SECONDS = 45

_HAS_PLAYWRIGHT: dict[str, bool] = {}


# --------------------------------------------------------------------------
# Locations and configuration
# --------------------------------------------------------------------------


def _xdg_state() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))


def state_base() -> Path:
    return _xdg_state() / "ai-usage-tracker" / "billing-browser"


def config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "ai-usage-tracker" / "browser.env"


def _config_value(key: str) -> str | None:
    """Read one non-secret selector from the plugin's browser.env."""
    path = config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if name.strip() == key:
            value = value.strip().strip("'\"")
            return value or None
    return None


def opendesign_workspace() -> str | None:
    for name in ("AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE", "AI_MONITOR_OPENDESIGN_WORKSPACE"):
        value = os.environ.get(name, "").strip()
        if _WORKSPACE.fullmatch(value):
            return value
    value = _config_value("AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE")
    if value and _WORKSPACE.fullmatch(value):
        return value
    return None


def target(provider: str) -> str | None:
    if provider == "honcho":
        return "https://app.honcho.dev/billing"
    if provider == "opendesign":
        workspace = opendesign_workspace()
        if workspace:
            return "https://open-design.ai/cloud/dashboard?workspaceId=" + workspace
    return None


def engine_name() -> str:
    """Which browser engine the readers use. Firefox is the default here."""
    value = os.environ.get("AI_USAGE_TRACKER_BROWSER_ENGINE", "").strip().lower()
    return value if value in _ENGINES else "firefox"


def chrome_binary() -> str | None:
    explicit = os.environ.get("AI_USAGE_TRACKER_CHROME", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    for candidate in _CHROME_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def firefox_binary() -> str | None:
    explicit = os.environ.get("AI_USAGE_TRACKER_FIREFOX", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    for candidate in _FIREFOX_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def browser_binary(engine: str | None = None) -> str | None:
    return firefox_binary() if (engine or engine_name()) == "firefox" else chrome_binary()


def runtime_python() -> str | None:
    """The interpreter that has Playwright, or None when setup has not run."""
    explicit = os.environ.get("AI_USAGE_TRACKER_BROWSER_PYTHON", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    default = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / \
        "ai-usage-tracker" / "browser-runtime" / "bin" / "python"
    if default.is_file():
        return str(default)
    if _has_playwright(sys.executable):
        return sys.executable
    return None


def _has_playwright(python: str) -> bool:
    cached = _HAS_PLAYWRIGHT.get(python)
    if cached is not None:
        return cached
    try:
        result = subprocess.run(
            [python, "-c", "import playwright"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        )
        value = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        value = False
    _HAS_PLAYWRIGHT[python] = value
    return value


# --------------------------------------------------------------------------
# URL and page safety
# --------------------------------------------------------------------------


def _approved(url: str, provider: str, wanted: str) -> bool:
    try:
        current, expected = urlsplit(url), urlsplit(wanted)
        return (
            provider in PROVIDERS
            and url == wanted
            and current.scheme == "https"
            and current.netloc == expected.netloc
            and current.path == expected.path
            and not current.fragment
        )
    except (ValueError, TypeError):
        return False


def _url_state(url: str, provider: str, wanted: str) -> str:
    if _approved(url, provider, wanted):
        return "approved"
    try:
        current, expected = urlsplit(url), urlsplit(wanted)
        if (
            provider in _LOGIN_PATHS
            and current.scheme == "https"
            and current.netloc == expected.netloc
            and current.path == _LOGIN_PATHS[provider]
            and not current.fragment
        ):
            return "login_required"
    except (ValueError, TypeError):
        pass
    return "unavailable"


# --------------------------------------------------------------------------
# Profile handling
# --------------------------------------------------------------------------


def _private_dir(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except FileExistsError:
        raise OSError("invalid profile directory") from None
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError("insecure profile directory")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)  # a parent created by mkdir(parents=True) may be 0755


def profile_dir(provider: str, engine: str | None = None) -> Path:
    if provider not in PROVIDERS:
        raise ValueError("provider")
    engine = engine or engine_name()
    if engine not in _ENGINES:
        raise ValueError("engine")
    base = state_base()
    repo = Path(__file__).resolve().parent.parent
    try:
        if base.resolve().is_relative_to(repo):
            raise OSError("profile inside repository")
    except AttributeError:  # pragma: no cover - Python < 3.9
        pass
    _private_dir(base.parent)
    _private_dir(base)
    _private_dir(base / engine)
    _private_dir(base / engine / provider)
    return base / engine / provider


def _lock(profile: Path):
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(profile.parent / (profile.name + ".lock"), flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise OSError("insecure lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


# --------------------------------------------------------------------------
# Page read (runs inside the child process)
# --------------------------------------------------------------------------


def _page_metrics(page, provider: str, wanted: str) -> list[dict]:
    parser = Path(__file__).with_name("billing_parser.js").read_text(encoding="utf-8")
    body = parser.split("if (typeof module")[0]
    deadline = time.monotonic() + 8
    clicked = False
    while True:
        if _url_state(page.url, provider, wanted) != "approved":
            return []
        metrics = page.evaluate("(" + body + ")", provider)
        if not isinstance(metrics, list):
            return []
        if _url_state(page.url, provider, wanted) != "approved":
            return []
        if metrics:
            return metrics
        # A single unambiguous accessible tab is the only permitted navigation.
        if provider == "opendesign" and not clicked:
            tabs = page.get_by_role("tab", name=re.compile(r"^Subscription$"))
            if tabs.count() == 1 and tabs.first.is_visible():
                clicked = True
                tabs.first.click(timeout=1500)
                if _url_state(page.url, provider, wanted) != "approved":
                    return []
        if time.monotonic() >= deadline:
            return []
        page.wait_for_timeout(250)


def _read_with_browser(provider: str) -> dict:
    wanted = target(provider)
    if not wanted:
        return {
            "state": "setup",
            "metrics": [],
            "reason": "Set AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE (or AI_MONITOR_OPENDESIGN_WORKSPACE) "
                      "to the OpenDesign workspace id.",
        }
    engine = engine_name()
    binary = browser_binary(engine)
    if not binary:
        return {"state": "setup", "metrics": [],
                "reason": f"The {engine} browser was not found on this machine."}
    profile = profile_dir(provider, engine)
    try:
        lock = _lock(profile)
    except BlockingIOError:
        return {"state": "busy", "metrics": [], "reason": "A browser check is already running."}
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            if engine == "firefox":
                # The system Firefox that the user signed in with is newer than
                # Playwright's bundled build; allow it to open that profile.
                context = p.firefox.launch_persistent_context(
                    str(profile), headless=True, timeout=20000, args=["-allow-downgrade"],
                )
            else:
                context = p.chromium.launch_persistent_context(
                    str(profile), executable_path=binary, headless=True, chromium_sandbox=True, timeout=15000,
                )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(8000)
                page.goto(wanted, wait_until="domcontentloaded", timeout=15000)
                state = _url_state(page.url, provider, wanted)
                if state != "approved":
                    return {"state": state, "metrics": [], "reason": None}
                metrics = _page_metrics(page, provider, wanted)
                state = _url_state(page.url, provider, wanted)
                if state != "approved":
                    return {"state": state, "metrics": [], "reason": None}
                if not metrics:
                    return {"state": "unavailable", "metrics": [],
                            "reason": "The billing page did not expose a recognised balance."}
                return {"state": "ok", "metrics": metrics, "reason": None}
            finally:
                context.close()
    finally:
        os.close(lock)


def _login(provider: str) -> dict:
    """Open the system browser on the private profile (no automation flags)."""
    wanted = target(provider)
    if not wanted:
        return {"state": "setup", "metrics": [], "reason": "Set the OpenDesign workspace selector first."}
    engine = engine_name()
    binary = browser_binary(engine)
    if not binary:
        return {"state": "setup", "metrics": [], "reason": f"The {engine} browser was not found on this machine."}
    profile = profile_dir(provider, engine)
    try:
        lock = _lock(profile)
    except BlockingIOError:
        return {"state": "busy", "metrics": [], "reason": "The profile is busy."}
    try:
        if engine == "firefox":
            command = [binary, "--new-instance", "--profile", str(profile), wanted]
        else:
            command = [binary, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                       "--disable-features=Translate", wanted]
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        print(f"Sign in in this {engine} window, verify the billing page shows the intended account, "
              "then close the window to finish.", flush=True)
        try:
            child.wait()
        except KeyboardInterrupt:
            child.terminate()
            child.wait(timeout=5)
        return {"state": "ok", "metrics": [], "reason": "Sign-in window closed."}
    finally:
        os.close(lock)


# --------------------------------------------------------------------------
# Bounded child process
# --------------------------------------------------------------------------


def _child(provider: str, interactive: bool) -> dict:
    try:
        os.setsid()
    except OSError:
        pass
    if interactive:
        return _login(provider)
    return _read_with_browser(provider)


def _child_env() -> dict[str, str]:
    keep = (
        "PATH", "HOME", "LANG", "LC_ALL", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR", "DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
        "AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE", "AI_MONITOR_OPENDESIGN_WORKSPACE",
        "AI_USAGE_TRACKER_CHROME", "AI_USAGE_TRACKER_FIREFOX", "AI_USAGE_TRACKER_BROWSER_ENGINE",
        "AI_USAGE_TRACKER_BROWSER_PYTHON",
    )
    return {key: os.environ[key] for key in keep if key in os.environ}


def _spawn(provider: str, mode: str, timeout: int = _TIMEOUT_SECONDS) -> dict:
    python = runtime_python()
    if not python:
        return {"state": "setup", "metrics": [],
                "reason": "The browser runtime is not installed. Run scripts/setup-browser-runtime.sh once."}
    try:
        completed = subprocess.run(
            [python, "-P", str(Path(__file__).resolve()), mode, provider],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=_child_env(), timeout=timeout, start_new_session=True, cwd=str(Path.home()),
        )
    except subprocess.TimeoutExpired:
        return {"state": "unavailable", "metrics": [], "reason": "The browser check timed out."}
    except OSError:
        return {"state": "unavailable", "metrics": [], "reason": "The browser could not be started."}
    body = completed.stdout.decode("utf-8", "replace").strip()
    try:
        result = json.loads(body)
    except ValueError:
        return {"state": "unavailable", "metrics": [], "reason": "The browser produced no reading."}
    if not isinstance(result, dict) or result.get("state") not in ("ok", "login_required", "busy", "setup", "unavailable"):
        return {"state": "unavailable", "metrics": [], "reason": "The browser produced an invalid reading."}
    metrics = []
    for metric in result.get("metrics") or []:
        if isinstance(metric, dict) and all(isinstance(metric.get(k), str) for k in ("label", "value", "unit")):
            metrics.append({k: metric[k][:200] for k in ("label", "value", "unit")})
    reason = result.get("reason")
    return {
        "state": result["state"],
        "metrics": metrics[:20],
        "reason": reason[:300] if isinstance(reason, str) else None,
    }


def read_provider(provider: str) -> dict:
    """Read one provider in a bounded child process; safe to call from a thread."""
    if provider not in PROVIDERS:
        return dict(_EMPTY)
    if not target(provider):
        return {"state": "setup", "metrics": [],
                "reason": "Set the OpenDesign workspace selector (AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE)."}
    try:
        return _spawn(provider, "read")
    except Exception:  # noqa: BLE001 - a reader must never take the dashboard down
        return {"state": "unavailable", "metrics": [], "reason": "The browser reader failed."}


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] in ("read", "login") and argv[2] in PROVIDERS:
        result = _child(argv[2], argv[1] == "login")
        if argv[1] == "read":
            print(json.dumps(result, separators=(",", ":"), sort_keys=True), flush=True)
            return 0 if result["state"] == "ok" else 1
        print(result.get("reason") or "Done.", flush=True)
        if result["state"] != "ok":
            return 1
        # A closed window is not proof of a session — verify before claiming success.
        check = _read_with_browser(argv[2])
        if check["state"] == "login_required":
            print("Still signed out: the provider did not keep a session in this profile. "
                  "Run the login again and finish the provider's sign-in before closing the window.",
                  file=sys.stderr, flush=True)
            return 1
        if check["state"] == "ok":
            print("Session verified: the billing page loaded.", flush=True)
        else:
            print(f"Session kept, but the billing page reported: {check['state']} "
                  f"({check.get('reason') or 'no detail'}).", file=sys.stderr, flush=True)
        return 0
    print("Usage: python browser_reader.py read|login honcho|opendesign", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
