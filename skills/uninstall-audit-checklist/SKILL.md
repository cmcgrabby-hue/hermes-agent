---
name: uninstall-audit-checklist
description: "Pre-flight audit checklist for uninstalling a tool, daemon, or framework, OR moving its workspace/data paths to a new home. Catches the recurring miss where launchd plists, /.local/bin scripts, hardcoded path fallbacks, and macOS Keychain entries are missed by a naive grep over user code dirs. Load whenever the task is uninstall, decommission, migrate, move paths, rename directories, or remove a system service."
version: 1.0.0
metadata:
  hermes:
    tags: [uninstall, migration, audit, launchd, keychain, paths, decommission]
    related_skills: []
---

# Uninstall / path-move audit checklist

> **Lesson that triggered this skill (2026-05-07):** during the OpenClaw uninstall, an audit grepped `~/.hermes/` and `~/.openclaw/workspace*/` for path references — got 19 actual files needing edit, all expected. Ran the uninstall. Then **12 user-managed launchd services** in `~/Library/LaunchAgents/` started failing because they hardcoded `~/.openclaw/...` paths in their plists. Plus 2 scripts in `~/.local/bin/` had hardcoded `Path.home() / ".openclaw"` defaults. Plus macOS Keychain held cached secrets the daemon was reading at runtime that on-disk grep would never find.
>
> 80 minutes of follow-up work to find and fix all of it. Easy to avoid next time.

## When to load this skill

Any task matching:
- "uninstall X", "remove X", "decommission X"
- "move X paths", "rename X directory", "migrate X to new location"
- "X cleanup" where X is a tool, daemon, framework, vendor

Before touching anything destructive, run the full checklist below.

## The mandatory grep pass

Most code-path audits only cover user code dirs. They miss four other places that hold path references:

```bash
# 1. User code (the obvious one)
grep -r "X" ~/.hermes/ ~/loft-workspaces/ ~/projects/ 2>/dev/null \
  | grep -v node_modules | grep -v "\.git/" | grep -v "__pycache__"

# 2. macOS launchd plists (THE COMMON MISS)
grep -r "X" ~/Library/LaunchAgents/ ~/Library/LaunchDaemons/ 2>/dev/null
# Also system-level if relevant (requires sudo):
# sudo grep -r "X" /Library/LaunchAgents/ /Library/LaunchDaemons/

# 3. User-installed CLI scripts (binaries that hardcode paths internally)
grep -rl "X" ~/.local/bin/ ~/bin/ /opt/homebrew/bin/ 2>/dev/null \
  | head -20
# Per-script verify since these can be 10MB binaries that "match" by accident:
for f in $(grep -lr "X" ~/.local/bin/ 2>/dev/null); do
  file "$f" | grep -q "ASCII\|Python\|shell" && echo "✓ $f (text)" || echo "skip $f (binary)"
done

# 4. Shell rc files
grep -E "X" ~/.zshrc ~/.bashrc ~/.profile ~/.zshenv 2>/dev/null

# 5. macOS Keychain (for credentials/tokens, not paths)
security dump-keychain 2>/dev/null | grep -iE "X-|<X>"
```

Run all 5 BEFORE drafting the migration plan. The plan's scope is whatever they collectively return.

## Common path-reference patterns the naive grep MISSES

| Pattern | Why naive grep misses | Example |
|---|---|---|
| `Path.home() / ".X" / "workspace"` (Python composition) | The literal substring `/.X/workspace` doesn't appear in source | `Path.home() / ".openclaw" / "workspace-reagan"` |
| `os.path.join(home, '.X', 'workspace')` | Same | shell scripts that build paths |
| `${HOME}/.X/...` in shell | Matches if you grep, but might also match unrelated items | `~/.X` in zsh expansion |
| Compiled binaries / .pyc | Strings exist but grep -I excludes them | `.local/bin/some-tool` |
| Hardcoded fallback tokens / keys | Tokens are randomized base64 strings, not the path | `BOT_TOKEN || "MTQ..."` |
| Keychain `find-generic-password -s "X-..."` | Lives in macOS keychain, not on disk | OAuth tokens stored via `security` |
| Launchd `EnvironmentVariables` block | Plist XML, requires reading `~/Library/LaunchAgents/*.plist` | OpenClaw stored creds here |

## Sequencing rules

1. **Snapshot first, always.** `tar -czf ~/Desktop/X-runtime-$(date +%Y%m%d-%H%M).tar.gz ~/.X` plus a separate snapshot of any workspace dirs you're moving. Cheap insurance for irreversible operations.

2. **Stop daemons BEFORE moving directories.** Live moves on a directory with open file handles can leave stale state. Either:
   - Unload the daemon first (`launchctl unload ~/Library/LaunchAgents/X.plist`), then move
   - OR briefly pause Hermes-side gateways during the move window
   
3. **Update plists BEFORE reload.** When a service's plist points at a moved path:
   - `cp X.plist X.plist.bak-pre-uninstall` (insurance)
   - `sed -i '' 's|/old/path|/new/path|g' X.plist`
   - `launchctl unload X.plist; launchctl load X.plist`

4. **Re-grep checkpoint between path rewrites and trash.** After all sed passes, re-run all 5 grep queries. Must return zero (or only intentional refs in archived/historical files) before you `trash ~/.X`. Otherwise something silently breaks at the next cron fire and you're hunting it for a week.

5. **Differentiate "exit=1 because broken" from "exit=1 because alerting".** Many smoke-test / health-check services use exit=1 as a SIGNAL that they detected a problem (drift, downtime, etc.) — not that the service itself is broken. Always read the stdout/stderr log before fixing anything.

## Decommission triage

When a service fails post-rewrite, three categories:

| Category | Action |
|---|---|
| **Path issue** — script lives somewhere known, just needs path update | Fix the path, reload |
| **Dead architecture** — superseded by current setup, only kept running by inertia | Decommission the plist (`trash ~/Library/LaunchAgents/X.plist`) |
| **Genuinely broken** — needed but mis-configured | Fix or escalate |

Tell-tale signs of dead architecture:
- Hardcoded fallback creds resolve to deleted bot/user (`Discord API returns "deleted_user_*"`)
- Crash loop has been running for weeks with no functional output
- Replaced by a newer system that does the same job (e.g., an inter-agent throttler superseded by gateway-level scaffolding-leak filters)

## Specific OpenClaw-style gotchas (worth remembering)

- macOS keychain entries with prefixes like `X-{agent}-{platform}` (e.g. `openclaw-schmidt-discord`) — enumerate with `security dump-keychain | grep '"svce".*X-'`
- Long-running services have stale argv. After plist rewrite + launchctl reload, the EXISTING process keeps running with old paths until the next respawn cycle. `launchctl kickstart -k gui/$(id -u)/X.label` forces immediate replacement.
- The runtime daemon's own working dir cache may keep `~/.X/` recreated even after trash. Verify with a 30s wait, then re-trash, until it stays gone.
- `tar -xzf` with `--strip-components` can introduce nested duplicate directories. Verify with `ls` after extract; flatten with `mv subdir/* . && rmdir subdir` if needed.

## Hermes-specific notes

If the thing being uninstalled previously coexisted with Hermes:
- Each agent's `~/.hermes/profiles/<name>/skills/` may have synced bundled skills referencing the old paths. Run skills_sync per-profile after the source SKILL.md changes.
- Hermes' own gateway code may have legacy migration helpers (e.g. `hermes_cli/claw.py`) that intentionally reference the old name. Don't rewrite those.
- `~/.hermes/profiles/<name>/.env` may have env-var references like `OBSIDIAN_VAULT_PATH=/Users/.../X/vault`. Catch them in step 1 of the audit.

## After-action: write the result

When the uninstall completes, capture in the agent's MEMORY.md:
- What was uninstalled, when, why
- Where data was moved (if applicable)
- Any orphan keychain entries left intentionally (with reason)
- Any decommissioned services (so future incident triage doesn't try to revive them)

Future-you will thank past-you when something looks "off" and the memory entry explains exactly what changed.
