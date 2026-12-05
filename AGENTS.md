# Agent Setup & Customization Guide (`council`)

If a user asked you to install, configure, or customize `/council` on their machine, follow this short checklist. Keep all steps auditable and avoid unnecessary LLM calls during installation.

## 1. Prerequisites Check

- Python 3.9+ (`python3 --version`) — standard library only, zero `pip install`.
- OS: macOS or Linux (on native Windows, run inside **WSL**).
- Check which AI coding CLIs the user has installed (at least **1 external CLI** different from the current host is enough):
  - `which codex claude gemini` (and note `council.py doctor` also checks `nvm`, `volta`, `fnm`, `mise`, `asdf`, `bun`, Homebrew, `~/.local/bin`, and macOS `.app` bundles).

## 2. Run Unit Tests & Install Skill

From this repository root:

```bash
python3 -m unittest discover -s tests -v
./scripts/install.sh --host auto
```

Supported `--host` targets:
- `auto` — detects Antigravity (`~/.gemini/config/skills/council`), Claude Code (`~/.claude/skills/council`), Codex CLI (`~/.codex/skills/council`), and generic `~/.agents/skills/council`.
- Or pass `--host antigravity`, `--host claude-code`, `--host codex`, `--host agents`, or `--host all`.

What `install.sh` does:
1. Copies `SKILL.md` and `scripts/council.py` (chmod `+x`) into the target skill directory.
2. Creates `~/.council/config.json` from `config.example.json` **only if it does not already exist** (never overwrites user presets).
3. Runs zero-token `council.py doctor` to report detected CLIs and auth status.

## 3. Configure for the User's Subscriptions & Models

Inspect `council.py doctor` output:
- **If a CLI is missing:** leave it installed-as-disabled or ignore it — `council.py` automatically skips unavailable CLIs and excludes the current host's own vendor.
- **If auth failed:** instruct the user to log in interactively (`codex login`, `claude auth login`, or `gemini`). Do NOT pass API keys unless the user explicitly wants API billing — in that case set `"billing_mode": "any"` in `~/.council/config.json`.
- **Custom model presets:** `config.example.json` ships with `"model": "default"` so every plan works out of the box. If the user wants specific flagship models (e.g. `gpt-6.2-astra`, `gpt-6.2-sol`, `claude-fable-5-2`, `claude-opus-5-5`, or specific Gemini models), edit `~/.council/config.json` (never commit personal model/plan prefs back to the repo).
- **Speed tiers (Codex):** keep `"service_tier": null` by default. Only set `"priority"` (2× speed/usage) or `"ultrafast"` (~6× allowance, Sol models only) if the user explicitly asks for it.

## 4. Optional: Recursive Monthly Review Automation

If the user wants automated monthly reviews of their past battles (`council.py retro`), follow [docs/recursive-review.md](docs/recursive-review.md):
- **Antigravity:** create a paused scheduled sidecar (`Monthly Council Skill Review`) and direct the user to enable it in the Automations dashboard. Never auto-enable it and never auto-edit `council.py` without user approval.
- **Claude Code / Codex / cron:** provide the matching schedule command from `docs/recursive-review.md`.

## 5. Verify (Zero-Token by Default)

Confirm `doctor` exits `0`:
```bash
python3 <INSTALLED_SKILL_DIR>/scripts/council.py doctor
```
Only run a live smoke test (`council.py selftest` or one `quick` run) if the user asks to verify end-to-end inference (it consumes ~1–2 turns per enabled peer).
