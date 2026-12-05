# `/council` — Multi-Model Adversarial Review Skill

Run real, independent second-opinion reviews and structured multi-round debates between **Codex CLI**, **Claude Code CLI**, and **Gemini CLI** directly from your AI coding agent (**Antigravity**, **Claude Code**, **Codex CLI**, or **Cursor**).

Zero external Python dependencies (Python 3.9+ stdlib + SQLite). Uses your existing CLI subscriptions by default (API keys optional).

---

## Why this exists

Asking one model to "critique itself" mostly gets polite agreement. Running **different vendors** in parallel on the exact same evidence catches real bugs, blind spots, and over-engineering — without manually copy-pasting diffs and screenshots between three windows.

Most multi-model prompts online either burn your 5h/7d quotas with 4-round essays or silently leak secrets / fail on retries. `/council` is built for daily production use:

- **Fast by default (`quick` = 1 parallel round):** 70–80% of reviews only need 1 ruthless parallel pass + a crisp 10-line verdict. Escalate with `/council more` or start with `/council deep` when the decision actually warrants multi-round cross-examination.
- **Identical Evidence Pack (`--diff`, `--worktree`, `--file`, `--image`):** stages the exact same git diffs, briefs, and UI screenshots for every peer — no asymmetry where Codex reads `git` while Claude reads a paraphrase.
- **Host-agnostic (3 providers):** automatically excludes your current host's vendor (Antigravity -> Codex + Claude; Claude Code -> Codex + Gemini; Codex -> Claude + Gemini) and works 1-on-1 if you only have one external CLI.
- **Quota & process safety:** SQLite atomic attempt claims (retrying a failed peer **never** double-bills the one that already succeeded), `SIGTERM`/`SIGINT` process-group cleanup (no orphaned background turns burning quota), rate-limit error classification (never auto-retries 429/quota limits), and real token + latency telemetry.
- **Recursive self-improvement (`/council retro`):** every battle is automatically tracked in `~/.council/council.db` with latency, tokens, errors, friction notes, and clickable links to actual transcripts. Run `/council retro` monthly (or hook up a scheduled automation) so your agent reads real past battles and proposes concrete diffs to `SKILL.md` / presets for your approval.

---

## Install (1 minute)

### Option 1: Ask your AI coding agent (recommended)

Paste this into **Antigravity**, **Claude Code**, **Codex CLI**, or **Cursor** — the repo includes [AGENTS.md](AGENTS.md):

```text
Clone https://github.com/mrxzotic/council, read AGENTS.md, install and configure /council for my setup, and verify with `council.py doctor`.
```

### Option 2: Terminal

```bash
git clone --depth 1 https://github.com/mrxzotic/council.git /tmp/council-src
/tmp/council-src/scripts/install.sh --host auto
rm -rf /tmp/council-src
```

Supported `--host` targets: `auto`, `antigravity`, `claude-code`, `codex`, `agents`, `all`.

---

## Usage in Chat

- `/council <task>` — **quick** (default): 1 parallel round, 3–5 concrete findings, short verdict.
- `/council challenge <task>` — Round 1 + 1 targeted cross-examination round (`--auto-relay`) on blocking disagreements.
- `/council more` — escalate the current chat's debate to Round `K+1` with full peer session memory.
- `/council deep <task>` — blind Round 0 host position + up to 3–4 rounds + optional low-effort ratification vote.
- `/council --only codex <task>` — 1-on-1 debate (saves quota when only one peer is needed).
- `/council doctor` — zero-token check of installed CLIs, versions, auth, and flags.
- `/council stats` — 30-day latency P50/P95, token spend, errors, and outcomes.
- `/council retro` — monthly recursive review over real metrics + linked battle transcripts.

### Direct CLI Examples

```bash
# 1-round PR review with identical git diff staged for both peers
python3 ~/.gemini/config/skills/council/scripts/council.py ask \
  --mode quick --cwd /path/to/repo --diff main..HEAD \
  --prompt "Audit this PR for bugs, race conditions, and edge cases."

# Visual UX critique with screenshots
python3 ~/.gemini/config/skills/council/scripts/council.py ask \
  --mode quick --image ./screen-mobile.png --image ./screen-desktop.png \
  --prompt "Critique hierarchy, copy clarity, and conversion friction."

# Escalate to Round 2 with automatic anonymized verbatim relay
python3 ~/.gemini/config/skills/council/scripts/council.py reply \
  --debate <DEBATE_ID> --round 2 --auto-relay \
  --prompt "Focus on whether the retry backoff causes thundering herd."
```

---

## Configuration & Presets (`~/.council/config.json`)

Personal settings and state live **outside the repo** in `~/.council/` (`config.json`, `council.db`, `debates/`):

- Default public config uses `"model": "default"` so every CLI picks the default model on your plan.
- Override models, efforts, timeouts, or add custom presets (`ux`, `fast`, `deep`) in `~/.council/config.json`.
- **Billing mode:** `"subscription"` (default) strips API-key / Bedrock / Vertex env vars and verifies OAuth login before calling any peer. Set `"billing_mode": "any"` if you intentionally use API keys.
- **Codex speed tiers:** `"service_tier": null` by default. Set `"priority"` (2× speed/usage) or `"ultrafast"` (~6× allowance, Sol models only) only when you explicitly want it.

---

## Security, Privacy & Limitations (Read Before Use)

- **Data leaves your machine:** prompts, staged diffs, files, and images are sent to the peer CLI providers you select (OpenAI / Anthropic / Google) under your CLI accounts, and those CLIs may retain session history per your provider settings. Do not pass secrets or `.env` files.
- **Staged-only by default:** peers run without workspace tools unless you explicitly pass `--repo-access`. Note that Codex's `sandbox_mode="read-only"` still permits read-only shell commands on the local filesystem — treat `--repo-access` and sensitive local directories accordingly.
- **No `--unsafe` switch:** lockdown flags (`read-only`, `mcp_servers={}`, `--disable hooks`, Claude `--safe-mode` / `--permission-mode dontAsk`, Gemini `--approval-mode plan`) are hard-coded and re-applied on every resumed turn.
- **Binaries never come from session state:** CLI executables are resolved strictly from `~/.council/config.json` or local discovery on every run (preferring stable releases over prereleases).
- **Clean up old transcripts anytime:** `council.py purge --older-than-days 30` (or `--all`).

---

## Recursive Monthly Improvement

See [docs/recursive-review.md](docs/recursive-review.md) for setting up a monthly review automation in **Antigravity Automations**, **Claude Code**, or **cron**. Automations inspect real `council.db` telemetry + battle transcripts and propose concrete diffs — never silently self-modifying `council.py`.

## Host Notes

See [docs/hosts.md](docs/hosts.md) for Antigravity, Claude Code, Codex CLI, Cursor, and WSL details.

---

## Коротко по-русски

`/council` — скилл для честных мультимодельных дебатов (**Codex + Claude Code + Gemini CLI**) прямо из твоего агента (Antigravity, Claude Code, Codex, Cursor).

- **По умолчанию 1 быстрый параллельный раунд (`quick`)**, а не 40-минутная простыня на 4 раунда. Если есть реальный спор — добиваешь через `/council more` или запускаешь `/council deep`.
- **Одинаковые факты для всех пиров:** `--diff`, `--worktree`, `--file`, `--image` (скриншоты, два репозитория, брифы).
- **Защита квот:** SQLite-блокировка попыток (ретрай никогда не перебиллит уже ответившего пира), чистый `killpg` при таймауте хоста, запрет авто-ретрая на rate limit.
- **Рекурсивное улучшение (`/council retro`):** каждый батл автоматически пишется в `~/.council/council.db` (время, токены, ошибки, ссылки на полные протоколы). Раз в месяц агент читает реальные провалы/тормоза и предлагает точечные патчи скилла на твоё подтверждение.
- **Установка одной фразой:** скинь ссылку на эту репу своему агенту и напиши `прочитай AGENTS.md, поставь и настрой мне /council`.

## License

MIT — see [LICENSE](LICENSE).
