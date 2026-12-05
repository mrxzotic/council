# Host-Specific Notes

`/council` works across multiple AI coding hosts using the same `scripts/council.py` engine and `~/.council/` state store.

## Antigravity
- **Skill path:** `~/.gemini/config/skills/council/`
- **Host detection:** automatic via `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_LS_ADDRESS`.
- **Auto-roster:** excludes `gemini`, dispatches to `codex` + `claude` in parallel.
- **Timeouts:** when invoking `council.py ask` / `reply` from `run_command`, pass `NotificationTimeoutSeconds` slightly higher than the slowest peer timeout (e.g., `360` for `quick`, `660` for `deep`).

## Claude Code
- **Skill path:** `~/.claude/skills/council/` (or `~/.agents/skills/council/`).
- **Host detection:** automatic via `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT`.
- **Auto-roster:** excludes `claude`, dispatches to `codex` + `gemini` (or `codex` alone if Gemini CLI is not installed).
- **Timeouts:** Claude Code's Bash tool often caps synchronous commands around 10 minutes. Keep `quick` timeouts at `240–300s` (default) and avoid 15-minute blocking turns.

## Codex CLI
- **Skill path:** `~/.codex/skills/council/` (or `~/.agents/skills/council/`).
- **Host detection:** automatic via `CODEX_THREAD_ID` / `CODEX_HOME`.
- **Auto-roster:** excludes `codex`, dispatches to `claude` + `gemini` (or `claude` alone).

## Cursor / Generic Agents
- **Skill path:** `~/.agents/skills/council/` (or copy `SKILL.md` into your project's `.cursor/rules/` / skills directory).
- Set `"host"` explicitly in `~/.council/config.json` (`"cursor"`, `"claude-code"`, `"codex"`, `"antigravity"`, or `"other"`) if auto-detection doesn't match your host vendor.

## Windows
- Use **WSL (Ubuntu/Debian)** where `codex`, `claude`, `gemini`, and `python3` run cleanly with POSIX process-group cleanup (`killpg`).
