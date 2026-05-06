---
name: browser-use
description: "Browser Use cloud API (browser_use_sdk + REST). Correct import path for v3.5+, working /api/v3/ endpoint shape, X-Browser-Use-API-Key header, and start_remote_daemon usage from the browser-harness CLI. Load whenever the task involves browser_use_sdk, BrowserUse client, BROWSER_USE_API_KEY, bu_ keys, /v3/ endpoints, or start_remote_daemon."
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

## Correct raw HTTP calls

**Base URL:** `https://api.browser-use.com/api/v3/` — note the `/api/` prefix. Bare `/v3/` returns 404.

**Header:** `X-Browser-Use-API-Key: bu_...` — `Authorization: Bearer ...` is silently rejected (also 404, not 401).

```bash
# List sessions
curl -H "X-Browser-Use-API-Key: $BROWSER_USE_API_KEY" \
  https://api.browser-use.com/api/v3/sessions

# Create a task
curl -X POST \
  -H "X-Browser-Use-API-Key: $BROWSER_USE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"task":"Visit example.com and report the page title"}' \
  https://api.browser-use.com/api/v3/tasks

# Get task status
curl -H "X-Browser-Use-API-Key: $BROWSER_USE_API_KEY" \
  https://api.browser-use.com/api/v3/tasks/<task_id>
```

## Verified endpoints

| Method | Path | Returns |
|---|---|---|
| `GET` | `/api/v3/sessions` | `SessionListResponse { items[], total, page, pageSize }` |
| `POST` | `/api/v3/sessions` | New session |
| `GET` | `/api/v3/sessions/<id>` | Session detail (output, status, screenshots, costs) |
| `POST` | `/api/v3/tasks` | Create a task |
| `GET` | `/api/v3/tasks/<id>` | Task detail |
| `GET` | `/api/v3/profiles` | Saved browser profiles |

`/api/v3/users/me` and `/api/v3/agent` do **not** exist — those were guesses, they 404.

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
