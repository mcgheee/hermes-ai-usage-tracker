# AI Usage Tracker — Hermes desktop plugin (fork with account balances)

Live **subscription quota** and **account balances** for the AI services this machine
actually uses, inside the Hermes desktop: a page (sidebar → *AI usage*), a status-bar
chip showing the worst remaining window, and a per-profile picker.

This fork of [`lvabarajithan/hermes-ai-usage-tracker`](https://github.com/lvabarajithan/hermes-ai-usage-tracker)
adds four account readers:

- **Venice.ai** — REST balance (`api.venice.ai/api/v1/api_keys/rate_limits`).
- **OpenDesign** — background Chromium read of the workspace billing page.
- **Honcho** — background Chromium read of `app.honcho.dev/billing`.
- **Google One AI** — Antigravity CLI status-line quota (Google publishes no quota API).

Scope stays narrow: quota windows and native balances — provider, plan, window name,
% remaining, reset countdown, balance in its own unit. No token counting, no cost
estimates, no period filters, and no figure is combined across providers.

| Provider | Read path |
| --- | --- |
| `openai-codex` | `chatgpt.com/backend-api/wham/usage` (session + weekly windows) |
| `anthropic` | `api.anthropic.com/api/oauth/usage` (OAuth accounts only) |
| `nous` | portal account (subscription credits + renewal) |
| `openrouter` | `api/v1/credits` + `/key` (balance / key limit) |
| `copilot` | `api.github.com/copilot_internal/user` |
| `opencode-go` | `opencode.ai/zen/go/v1/usage` (rolling / weekly / monthly) |
| `opencode-zen` | credits endpoint (pay-as-you-go) |
| `zai` | `api.z.ai/api/monitor/usage/quota/limit` |
| `kimi-coding` | `api.kimi.com/coding/v1/usages` |
| `minimax` | `api.minimax.io/v1/api/openplatform/coding_plan/remains` |
| `deepseek` | `api.deepseek.com/user/balance` |
| `venice` | `api.venice.ai/api/v1/api_keys/rate_limits` (balance pools) |
| `open-design` | billing page in a private headless Chromium profile |
| `honcho` | billing page in a private headless Chromium profile |
| `google-one-ai` | Antigravity CLI status line (5h / weekly windows) |

Providers with no readable path are listed with an explicit reason instead of a
fabricated bar. Absence-path providers (Grok/SuperGrok, Gemini Code Assist OAuth,
Cursor, Kiro) need browser cookies and are deliberately not attempted.


## Install

```bash
# from the curated catalog (once merged):
hermes plugins install ai-usage-tracker --enable

# from this repo directly:
hermes plugins install <owner>/<repo> --enable
```

Or ship an install link in any README/site:

```html
<a href="hermes://plugin/install?repo=<owner>/<repo>&enable=1">Install in Hermes</a>
```

Then enable it **for each profile** you want it in — desktop backends are profile-scoped,
and a plugin enabled only in the default profile 404s on every other:

```bash
for p in forge jewel penny smoke teknium; do
  ln -s ~/.hermes/plugins/ai-usage-tracker ~/.hermes/profiles/$p/plugins/ai-usage-tracker
  hermes --profile $p plugins enable ai-usage-tracker
done
```

Relaunch the desktop app after enabling (backend routes mount at web-server start).

## Account readers (fork additions)

### Venice.ai

The profile's existing Venice key is used — the same `VENICE_API_KEY` (or the
`HERMES_CUSTOM_API_VENICE_AI_*_API_KEY` behind a configured `https://api.venice.ai`
custom provider) that Hermes already uses for inference. The read is
`GET /api/v1/api_keys/rate_limits`, which reports the key's own funding pools:
USD balance, DIEM, bundled credits, key access and pay-per-use. These pools stay
separate and are never added together. No admin key is requested.

### Browser-backed balances (OpenDesign, Honcho)

These two only expose balances behind a signed-in web session. The plugin reads
their billing pages in a **private headless browser profile**, one per provider,
in a bounded child process. It never touches your everyday browser profile.
Firefox is the default engine; sign-in opens the system Firefox directly (no
automation flags) and headless reads use Playwright's Firefox build on the same
profile. Set `AI_USAGE_TRACKER_BROWSER_ENGINE=chrome` to use Chrome instead.

One-time setup and sign-in (interactive; you type your own credentials on the
provider's page — the plugin never sees them). The login command opens the system
browser directly on the private profile, without automation flags, so a provider's
bot check sees a normal browser:

```bash
./scripts/setup-browser-runtime.sh      # Playwright + Firefox build into an isolated runtime
./scripts/browser-login honcho          # sign in, verify the billing page, close the window
./scripts/browser-login opendesign
```

OpenDesign needs the workspace id from the dashboard URL:

```bash
install -d -m 700 ~/.config/ai-usage-tracker
cat > ~/.config/ai-usage-tracker/browser.env <<'EOF'
AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE=<workspace-id>
EOF
chmod 600 ~/.config/ai-usage-tracker/browser.env
```

`AI_MONITOR_OPENDESIGN_WORKSPACE` and the environment variable of the same name
are accepted too. This file holds a selector, never a secret.

Checks run in the background — at first page use, then every 15 minutes — and
`refresh=1` nudges them. The page only reads the cached snapshot, so it never
waits on a browser. A check reports `ok`, `sign-in needed`, `checking…` or
`unavailable`; a failed check keeps the last good balance with its timestamp and
marks it stale, and never shows zero for an unknown figure. If the provider expires
the session, run the login command again.

### Google One AI

Google publishes no quota API for the Google One AI plan. The plugin reads the
**Antigravity CLI status line**, which is the supported account read: an idle
`agy` session pushes its quota object (5h and weekly windows, remaining fraction,
reset time). The refresher starts an idle CLI in a pseudo-terminal and sends no
prompt or keystrokes; nothing is inferred. Requires `agy` signed in on this machine.

- `AI_USAGE_TRACKER_AGY_PROBE=0` disables the automatic probe (the card then shows
  the last snapshot with its age).
- A snapshot shared by another local reader
  (`~/.cache/ai-account-monitor/agy-quota.json`) is also read.
- AI credit balance is not in the status line; use `/credits` in `agy`.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `AI_USAGE_TRACKER_BROWSER_PYTHON` | Interpreter with Playwright (defaults to the fork's runtime) |
| `AI_USAGE_TRACKER_BROWSER_ENGINE` | `firefox` (default) or `chrome` |
| `AI_USAGE_TRACKER_FIREFOX` | System Firefox binary (defaults to `/usr/bin/firefox`) |
| `AI_USAGE_TRACKER_CHROME` | Chrome binary (defaults to `google-chrome-stable`) |
| `AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE` | OpenDesign workspace id |
| `AI_USAGE_TRACKER_AGY_PROBE` | `0` disables the background Antigravity probe |
| `AI_USAGE_TRACKER_AGY_BIN` | `agy` binary path override |

## Profiles

The header picker lists **every profile on this machine** and probes the selected one:
``GET /usage?profile=<name>`` runs the quota probes with that profile's `HERMES_HOME`
bound through `hermes_constants`' context-local override, so credentials, `auth.json`
and `.env` resolve for that profile — not the server's own. The chip follows the same
selection, and the choice is persisted plugin-scoped.

Honest limits:

- **Local machine only.** A profile that lives on a *remote* gateway (another machine
  reached over Tailscale/SSH) cannot be read from this backend — the plugin's REST door
  is profile-scoped to the serving machine, and the SDK exposes no cross-gateway route
  to a plugin's own backend.
- Credential lookup uses the profile's own home first and falls back to the server
  process environment (exactly how Hermes itself resolves them for that profile).

## Hiding providers

Each card has a **✕** control. Hidden providers leave the page and are excluded from the
status-bar chip. The header's **`Hidden N`** toggle reveals them dimmed, with **Unhide all**
to reset. The list persists through `ctx.storage`
(`hermes.plugin.ai-usage-tracker.hidden-providers-v1`).

## Layout (one package, both SDKs)

```
ai-usage-tracker/
├── plugin.yaml              # agent half (no tools/hooks — declares nothing by design)
├── __init__.py              # register(ctx) no-op; exists so plugins.enabled can gate it
├── dashboard/
│   ├── manifest.json        # { "name": "ai-usage-tracker", "api": "plugin_api.py" }
│   ├── plugin_api.py        # FastAPI router → /api/plugins/ai-usage-tracker/{usage,profiles,health}
│   ├── browser_reader.py    # bounded private browser read + login CLI (Firefox/Chrome)
│   ├── browser_monitor.py   # cached 15-minute background checks
│   ├── browser_parser.js    # fail-closed DOM extraction (fixed labels only)
│   ├── google_one_ai.py     # Antigravity snapshot reader + idle-CLI probe
│   ├── agy_hook.py          # status-line sink (sanitised snapshot)
│   └── billing_parser.js    # DOM parser used by browser_reader
├── scripts/
│   ├── setup-browser-runtime.sh
│   └── browser-login
├── tests/                   # offline unittest suite (parser tests use real Chromium)
└── desktop/
    └── plugin.js            # desktop half; Electron copies it to desktop-plugins/<id>/
```

Endpoints: `GET /usage?profile=<name>&refresh=0|1`, `GET /profiles`, `GET /health`.
Responses are cached in-process for 60s per profile; `refresh=1` bypasses. Browser
checks are cached separately and refreshed every 15 minutes.

## Billing and usage links

Every card with a known account page has a small **Usage** or **Billing** button:

- **Usage** — providers whose card is a quota with resets (ChatGPT, Anthropic, GitHub
  Copilot, OpenCode Go, Z.AI, Kimi, MiniMax, Google One AI, OpenDesign). It opens the
  provider's own usage/reset page.
- **Billing** — balance providers (Venice, Honcho, DeepSeek, OpenRouter, OpenCode Zen).
  It opens the top-up/billing page.

The plugin backend opens only fixed, allowlisted URLs (`POST /open-billing` takes a
provider id, never a URL) in your normal browser, so your existing sign-in is used.
Nothing is clicked, paid for or changed on your behalf — you do the top-up.

## Privacy

- Read-only. Nothing is written except the plugin's own cache, the browser profiles
  (`$XDG_STATE_HOME/ai-usage-tracker/billing-browser`, mode 0700) and the two UI prefs.
- Credentials are resolved in-process and **never serialized**; the wire carries
  `configured: true/false` and a source label only.
- The only outbound calls are the provider quota endpoints above, the two billing
  pages, and the local `agy` status line. A browser check never clicks a payment,
  upgrade or top-up control, and never leaves the allowlisted billing URL.
- Antigravity snapshots keep only quota windows, plan, and timestamps; account
  identifiers, prompts and terminal output are discarded.
