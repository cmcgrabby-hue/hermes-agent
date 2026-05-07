---
name: browser-use
description: "Browser Use cloud API — REMOTE rail for browser automation. Correct browser_use_sdk import path (top-level, not .v3 subpath), real REST base path /api/v2/ for tasks (NOT /api/v3/ — that's mostly 404), X-Browser-Use-API-Key header, Python venv requirement (>=3.10), per-task profile attachment with --profile-id (per-service profiles for X/Reddit/HN logins via helpers/profile.py), and start_remote_daemon usage. Best for PUBLIC web QA, link audits, scheduled scraping, parallel cloud automation, agent.market work, AND any site that bot-blocks local browsers on first paint (Reddit reCAPTCHA, HN posting — verified 2026-05-06 that local Harness got walled, this rail passed clean). ROUTING — for auth-gated SaaS in KADE's accounts (Levanta, Refersion, Impact, Stripe, GitHub, real merchant dashboards) where his live Chrome session is the whole point, load `browser-harness-delegation` instead. Use Browser Use when the task needs a clean cloud session at scale or stealth IPs; use Harness when it needs Kade's identity. Triggers: browser_use_sdk, BrowserUse client, BROWSER_USE_API_KEY, bu_ keys, BU profiles, agent.market, start_remote_daemon, Reddit posting, parallel browser tasks."
version: 1.0.0
metadata:
  hermes:
    tags: [browser, browser-use, automation, cloud-api, sdk, rest, browser-harness, remote-browser]
    related_skills: []
---

# Browser Use Cloud — SDK and REST reference

You almost certainly hit this skill because you tried `from browser_use_sdk.v3 import ...` (which fails) or curled `/v3/sessions` and got a 404. Both wrong. Use the patterns below — they're verified live against this swarm's account.

## How this swarm is wired (already configured)

Don't re-do any of this. It's already set up.

| Where | Setting |
|---|---|
| All 10 profile `.env` files | `BROWSER_USE_API_KEY=bu_VK...` (perms 600) |
| Reagan + Nick `config.yaml` | `browser.cloud_provider: browser-use` (Hermes' native `browser` toolset routes here) |
| Other 8 agents | `BROWSER_USE_API_KEY` in `.env` enables `start_remote_daemon` from `browser-harness` CLI when invoked via terminal toolset |
| User's `~/.zshrc` | Same export — interactive shell sessions can use remote mode too |

Auth is proven working. If you get a 401 or auth error, the issue is your code, not the key.

## Correct SDK usage (v3.5.0+)

```python
from browser_use_sdk import BrowserUse, AsyncBrowserUse

client = BrowserUse()  # auto-reads BROWSER_USE_API_KEY from env
# or: client = BrowserUse(api_key="bu_...") if you must inject manually
```

**WRONG:** `from browser_use_sdk.v3 import ...` — the `v3/` subdir exists internally but is not the public import surface in 3.5+.

### Subresources

```python
client.sessions   # create | list | get | update | delete
client.tasks      # create | list | get | update
client.profiles   # create | list | get | update | delete
client.skills     # create | list | get | update | delete
client.files      # task workspace files (download via task)
```

### Minimal working example — create a task, watch it run

```python
import time
from browser_use_sdk import BrowserUse

client = BrowserUse()

task = client.tasks.create(
    task="Go to syndicatelinks.co and report the H1 text on the homepage.",
)
print(f"task id:    {task.id}")
print(f"live url:   {task.live_url}")

while True:
    t = client.tasks.get(task.id)
    if t.status in ("finished", "failed", "stopped"):
        print(f"status: {t.status}")
        print(f"output: {t.output}")
        break
    time.sleep(3)
```

### Async variant (use when you don't want to block)

```python
from browser_use_sdk import AsyncBrowserUse
import asyncio

async def run():
    client = AsyncBrowserUse()
    task = await client.tasks.create(task="...")
    return task

asyncio.run(run())
```

## Python version requirement

The `browser-use-sdk` package uses PEP 604 union syntax (`str | None`) which requires **Python ≥ 3.10**. On macOS, the system `python3` is **3.9** — that won't work. Always use the Hermes venv Python:

```bash
# WRONG (system Python 3.9, will fail on import):
python3 -c "from browser_use_sdk import BrowserUse"

# RIGHT:
~/.hermes/hermes-agent/venv/bin/python3 -c "from browser_use_sdk import BrowserUse"
```

If you're invoking from your terminal toolset, prefix with the absolute path. Or use the venv shebang in any standalone script: `#!/Users/crabbymcgrabby/.hermes/hermes-agent/venv/bin/python3`.

## Correct raw HTTP calls

**Base URL:** `https://api.browser-use.com/api/v2/` — note **v2**, not v3. `llms.txt` says "always use v3" but that's aspirational: only `/api/v3/sessions` and `/api/v3/profiles` actually exist on v3 right now (and the response shape differs from v2). The SDK and every other endpoint live on v2. Use v2 unless you specifically need a v3-only feature.

**Header:** `X-Browser-Use-API-Key: bu_...` — `Authorization: Bearer ...` is silently rejected (404, not 401).

```bash
# List sessions
curl -H "X-Browser-Use-API-Key: $BROWSER_USE_API_KEY" \
  https://api.browser-use.com/api/v2/sessions

# Create a task
curl -X POST \
  -H "X-Browser-Use-API-Key: $BROWSER_USE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"task":"Visit example.com and report the page title"}' \
  https://api.browser-use.com/api/v2/tasks

# Get task status
curl -H "X-Browser-Use-API-Key: $BROWSER_USE_API_KEY" \
  https://api.browser-use.com/api/v2/tasks/<task_id>
```

## Verified endpoints (live tested 2026-05-06)

| Method | Path | Status |
|---|---|---|
| `GET` | `/api/v2/sessions` | ✅ `{ items[], totalItems, pageNumber, pageSize }` |
| `POST` | `/api/v2/sessions` | ✅ create new session |
| `GET` | `/api/v2/tasks` | ✅ list — same shape as sessions |
| `POST` | `/api/v2/tasks` | ✅ create new task |
| `GET` | `/api/v2/tasks/<id>` | ✅ task detail |
| `GET` | `/api/v2/profiles` | ✅ saved browser profiles |
| `GET` | `/api/v2/skills` | ✅ deterministic-rerun skills |
| `GET` | `/api/v3/sessions` | ⚠️ exists but different shape `{"sessions":[...]}` — not what the SDK uses |
| `GET` | `/api/v3/profiles` | ⚠️ same shape as v2 |
| `GET` | `/api/v3/tasks` | ❌ 404 |
| `GET` | `/api/v3/skills` | ❌ 404 |

The SDK transparently uses v2 for everything, so if you're calling through the SDK you don't need to think about this. Only matters when curling raw.

## Using browser-harness in remote mode (CLI from terminal toolset)

If you're shelling out to `browser-harness` from your terminal tool — your `BROWSER_USE_API_KEY` is already in your subprocess env, so remote mode just works:

```bash
browser-harness <<'PY'
start_remote_daemon("my-task")          # spins up isolated cloud browser
new_tab("https://example.com")
wait_for_load()
print(page_info())
PY
```

**Why remote, not local:**
- Local mode attaches to the user's running Chrome — fragile under launchd, you don't have access to their session, and you'll fight with their browsing
- Remote spins up a clean isolated cloud browser, returns a `liveUrl` the user can watch, costs metered against the workspace plan
- For parallel sub-agents, give each a unique `BU_NAME=foo` so they don't collide:
  ```bash
  BU_NAME=task-a browser-harness <<'PY' ... PY  # one process
  BU_NAME=task-b browser-harness <<'PY' ... PY  # another, isolated
  ```

Profile reuse for logged-in sites:

```python
list_cloud_profiles()                                    # see what's already saved
start_remote_daemon("work", profileName="my-shopify")    # reuse a profile
```

See `~/Developer/browser-harness/SKILL.md` and `interaction-skills/profile-sync.md` for the full skill ref. This Hermes skill only covers the API/SDK side.

## Cost awareness

Each task / session bills against the workspace's remote plan. Rough order of magnitude per the data we've seen on the live workspace: a 3-step task ~$0.40 ($0.18 LLM + $0.24 browser). Don't run experiments in tight loops without the user's say-so.

## When you don't need this skill

- Pure local browsing where you want to use the user's logged-in Chrome (e.g. "browse my LinkedIn and find X") — use `browser-harness` in default local mode (no `start_remote_daemon` call needed)
- Hermes' native `browser` toolset — that goes through `tools/browser_tool.py` and the `cloud_provider` config, not the SDK directly. You'd only touch this skill if you're scripting against the API explicitly.

## Reference

- Canonical guide: https://docs.browser-use.com/cloud/llms-full.txt (paths there work, just remember the `/api/` prefix)
- OpenAPI spec: https://docs.browser-use.com/cloud/openapi/v3.json
- Dashboard: https://cloud.browser-use.com — see live sessions, costs, recordings
