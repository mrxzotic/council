# Recursive Monthly Skill Review (`/council retro`)

Every `/council` run automatically logs structured telemetry into `~/.council/council.db`:
- mode, preset, workspace, and full `transcript_path`
- per-peer requested vs observed model, effort, duration, input/output tokens, status, and `error_code`
- optional structured friction notes (`council.py note --debate <id> --tag ... "..."`)

Once a month, an agent reviews those real metrics **and reads the actual transcripts of the highest-friction battles** (`debates_to_inspect`), then proposes **2–5 small, concrete patches** to `SKILL.md`, `~/.council/config.json`, or `scripts/council.py`.

> **Safety rule:** Never let an unattended schedule silently edit `scripts/council.py` or `SKILL.md`. The automation prepares a review report and concrete diff proposals; you approve what gets applied, tests run, and `council.py retro --mark-done` resets the 30-day window.

---

## 1. Manual Trigger (Any Host)

In chat:
```text
/council retro
```

Or from terminal (zero LLM calls — inspects data only):
```bash
python3 ~/.gemini/config/skills/council/scripts/council.py retro
```

---

## 2. Antigravity Scheduled Automation (`sidecar.json`)

Create `~/.gemini/config/sidecars/monthly-council-review/sidecar.json` (replace `Europe/Moscow` and `<USER>` with your timezone and home path), then **enable it manually** in the Antigravity **Automations** dashboard:

```json
{
  "builtin": "schedule",
  "args": [
    "CRON_TZ=Europe/Moscow 0 10 1 * *",
    "agentapi",
    "new-conversation",
    "--",
    "Run a monthly recursive review of the /council skill. Step 1: Run `python3 /Users/<USER>/.gemini/config/skills/council/scripts/council.py retro` and inspect KPIs (latency P50/P95, timeout/rate_limited rates, token spend, outcomes, and notes) plus record `window_upper_epoch`. Step 2: If debates_total == 0, reply briefly that no new debates occurred and stop. Step 3: Read 3-5 full transcripts listed in `debates_to_inspect` (failed, split, noted, or slowest battles). Step 4: Present 2-5 concrete, evidence-backed patch proposals (minimal diffs) for SKILL.md, ~/.council/config.json, or council.py. DO NOT edit files automatically — wait for user approval, then after applying approved edits run tests and call `council.py retro --mark-done --through-epoch <window_upper_epoch>`."
  ],
  "restart_policy": "always",
  "display_name": "Monthly Council Skill Review",
  "description": "On the 1st of every month at 10:00, audits /council telemetry and real debate transcripts and prepares concrete improvement diffs for approval.",
  "agent_permissions": {
    "access_grants": [
      "command(python3 /Users/<USER>/.gemini/config/skills/council/scripts/council.py retro)",
      "command(python3 /Users/<USER>/.gemini/config/skills/council/scripts/council.py stats)",
      "command(python3 /Users/<USER>/.gemini/config/skills/council/scripts/council.py doctor)",
      "read_file(/Users/<USER>/.council)",
      "read_file(/Users/<USER>/.gemini/config/skills/council)"
    ]
  }
}
```

## 3. Claude Code / Generic Cron

Run a lightweight monthly snapshot via `cron` (zero tokens) and open it in your agent whenever convenient:

```cron
0 10 1 * * python3 ~/.claude/skills/council/scripts/council.py retro > ~/.council/last_retro_report.json
```

Then ask your agent: *"Read `~/.council/last_retro_report.json` and the linked battle transcripts, and propose 2–5 concrete improvements to my `/council` skill."*
