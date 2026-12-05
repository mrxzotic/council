#!/usr/bin/env bash
set -euo pipefail

# Cross-host installer for /council (Antigravity, Claude Code, Codex CLI, ~/.agents/skills)
# Usage: ./scripts/install.sh [--host auto|antigravity|claude-code|codex|agents|all] [--skip-doctor]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOST_MODE="auto"
SKIP_DOCTOR=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host)
      if [[ $# -lt 2 || -z "${2:-}" || "${2:-}" == -* ]]; then
        echo "Error: --host requires a value (auto|antigravity|claude-code|codex|agents|all)" >&2
        exit 2
      fi
      HOST_MODE="$2"
      shift 2
      ;;
    --skip-doctor)
      SKIP_DOCTOR=1
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--host auto|antigravity|claude-code|codex|agents|all] [--skip-doctor]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (3.9+) is required." >&2
  exit 1
fi

python3 -c 'import sys; assert sys.version_info >= (3, 9), f"Python 3.9+ required, got {sys.version}"'

TARGETS=()
add_target() {
  local dir="$1"
  for existing in "${TARGETS[@]+"${TARGETS[@]}"}"; do
    [[ "$existing" == "$dir" ]] && return 0
  done
  TARGETS+=("$dir")
}

case "$HOST_MODE" in
  antigravity)
    add_target "$HOME/.gemini/config/skills/council"
    ;;
  claude-code)
    add_target "$HOME/.claude/skills/council"
    ;;
  codex)
    add_target "$HOME/.codex/skills/council"
    ;;
  agents)
    add_target "$HOME/.agents/skills/council"
    ;;
  all)
    add_target "$HOME/.gemini/config/skills/council"
    add_target "$HOME/.claude/skills/council"
    add_target "$HOME/.codex/skills/council"
    add_target "$HOME/.agents/skills/council"
    ;;
  auto)
    [[ -d "$HOME/.gemini/config" || -d "$HOME/.gemini/antigravity" ]] && add_target "$HOME/.gemini/config/skills/council"
    [[ -d "$HOME/.claude" ]] && add_target "$HOME/.claude/skills/council"
    [[ -d "$HOME/.codex" ]] && add_target "$HOME/.codex/skills/council"
    if [[ ${#TARGETS[@]} -eq 0 ]]; then
      add_target "$HOME/.agents/skills/council"
    fi
    ;;
  *)
    echo "Error: unsupported --host '$HOST_MODE'" >&2
    exit 2
    ;;
esac

for target in "${TARGETS[@]}"; do
  mkdir -p "$target/scripts"
  cp "$REPO_ROOT/SKILL.md" "$target/SKILL.md"
  cp "$REPO_ROOT/scripts/council.py" "$target/scripts/council.py"
  chmod +x "$target/scripts/council.py"
  echo "Installed /council skill to: $target"
done

COUNCIL_HOME_DIR="${COUNCIL_HOME:-$HOME/.council}"
mkdir -p "$COUNCIL_HOME_DIR"
chmod 700 "$COUNCIL_HOME_DIR" 2>/dev/null || true

if [[ ! -f "$COUNCIL_HOME_DIR/config.json" ]]; then
  cp "$REPO_ROOT/config.example.json" "$COUNCIL_HOME_DIR/config.json"
  chmod 600 "$COUNCIL_HOME_DIR/config.json" 2>/dev/null || true
  echo "Created default config: $COUNCIL_HOME_DIR/config.json"
else
  echo "Kept existing config: $COUNCIL_HOME_DIR/config.json"
fi

# Record install metadata so `/council retro` knows where the source repo & tests live
python3 - "$COUNCIL_HOME_DIR/install.json" "$REPO_ROOT" "${TARGETS[@]}" <<'PY'
import json, pathlib, sys, time
out = pathlib.Path(sys.argv[1])
repo_root = sys.argv[2]
targets = sys.argv[3:]
data = {
    "repo_root": repo_root,
    "installed_targets": targets,
    "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
}
out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
chmod 600 "$COUNCIL_HOME_DIR/install.json" 2>/dev/null || true

FIRST_RUNNER="${TARGETS[0]}/scripts/council.py"
if [[ "$SKIP_DOCTOR" -eq 0 ]]; then
  echo ""
  echo "Skill files installed. Running zero-token doctor check..."
  if ! python3 "$FIRST_RUNNER" doctor; then
    echo "" >&2
    echo "Skill files were installed, but doctor reported readiness issues above (exit non-zero)." >&2
    echo "Fix CLI login/config and re-run: python3 \"$FIRST_RUNNER\" doctor" >&2
    exit 1
  fi
fi
