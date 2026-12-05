#!/usr/bin/env python3
"""Council — host-agnostic multi-model adversarial review CLI (Codex, Claude, Gemini).

Clean-room Python 3.9+ standard-library orchestrator.
- State lives outside the skill/repo in ~/.council/ (or $COUNCIL_HOME) using SQLite (WAL).
- Zero external dependencies; cross-platform safe (macOS, Linux, WSL/Windows).
- Hard-coded read-only lockdown (no --unsafe flag); binaries resolved from local config/PATH only.

Exit codes:
  0 = all selected peers / checks succeeded
  1 = fatal error or all selected peers failed
  2 = CLI usage / argument error
  3 = partial success (at least one peer succeeded, at least one failed)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import pathlib
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "2.0.0"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_PARTIAL = 3

ALL_PROVIDERS = ("codex", "claude", "gemini")

HOST_SELF_VENDOR = {
    "antigravity": "gemini",
    "gemini-cli": "gemini",
    "claude-code": "claude",
    "codex": "codex",
    "cursor": None,
    "other": None,
}

# Environment variables stripped in billing_mode="subscription" so subscription OAuth is used.
SUBSCRIPTION_STRIP_ENV = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "CODEX_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDECODE",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GENAI_USE_VERTEXAI",
)

# Always stripped so nested Claude sessions don't trip nested-session guards.
ALWAYS_STRIP_ENV = ("CLAUDECODE",)

MAX_TEXT_BUFFER_BYTES = 16 * 1024 * 1024  # 16 MiB cap for single-shot JSON stdout (Claude/Gemini)
MAX_STDERR_BYTES = 512 * 1024             # 512 KiB stderr cap
MAX_DIFF_BYTES = 512 * 1024               # 512 KiB per diff safety cap
DEFAULT_RELAY_INLINE_LIMIT = 8192         # 8 KiB verbatim inline before summary+file pointer

_HELP_CACHE: Dict[Tuple[str, ...], str] = {}
_VERSION_CACHE: Dict[str, str] = {}
_CACHE_LOCK = threading.Lock()

_ACTIVE_PROCS: List[subprocess.Popen] = []
_ACTIVE_PROCS_LOCK = threading.Lock()
_SHUTTING_DOWN = threading.Event()


# ---------------------------------------------------------------------------
# Paths & Home Layout (always outside the git/skill repo)
# ---------------------------------------------------------------------------

def council_home() -> pathlib.Path:
    env_home = os.environ.get("COUNCIL_HOME", "").strip()
    if env_home:
        return pathlib.Path(env_home).expanduser().resolve()
    return (pathlib.Path.home() / ".council").resolve()


def config_path() -> pathlib.Path:
    return council_home() / "config.json"


def db_path() -> pathlib.Path:
    return council_home() / "council.db"


def debates_root() -> pathlib.Path:
    return council_home() / "debates"


def ensure_private_dir(path: pathlib.Path) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_stamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def atomic_write_text(path: pathlib.Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        if os.name == "posix":
            try:
                os.fchmod(fd, mode)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def slugify(text: str, max_len: int = 40) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return (s[:max_len].strip("-") or "debate")


# ---------------------------------------------------------------------------
# Default Config & Loading
# ---------------------------------------------------------------------------

def default_config() -> Dict[str, Any]:
    return {
        "schema_version": 2,
        "host": "auto",
        "billing_mode": "subscription",  # "subscription" or "any"
        "default_mode": "quick",
        "default_preset": "default",
        "allow_prerelease_cli": False,
        "save_raw_logs": False,
        "retro_interval_days": 30,
        "providers": {
            "codex": {
                "enabled": True,
                "cli": "auto",
                "model": "default",
                "effort": "high",
                "service_tier": None,
                "timeout_seconds": 300,
            },
            "claude": {
                "enabled": True,
                "cli": "auto",
                "model": "default",
                "effort": "medium",
                "timeout_seconds": 300,
            },
            "gemini": {
                "enabled": True,
                "cli": "auto",
                "model": "default",
                "timeout_seconds": 300,
            },
        },
        "presets": {
            "default": {
                "description": "Balanced 1-round critique using each CLI's configured default model.",
                "max_rounds": 1,
                "members": {},
            },
            "deep": {
                "description": "Multi-round adversarial debate (up to 3 rounds + optional ratification).",
                "max_rounds": 3,
                "ratification_effort": "low",
                "members": {
                    "codex": {"effort": "high", "timeout_seconds": 600},
                    "claude": {"effort": "high", "timeout_seconds": 480},
                },
            },
        },
    }


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> Dict[str, Any]:
    cfg = default_config()
    p = config_path()
    if p.is_file():
        with p.open("r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        if isinstance(user_cfg, dict):
            cfg = deep_merge(cfg, user_cfg)
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    ensure_private_dir(council_home())
    atomic_write_text(config_path(), json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Signal Handling & Process-Group Termination
# ---------------------------------------------------------------------------

def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
    else:
        try:
            proc.terminate()
        except Exception:
            pass

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)

    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _kill_all_active_procs() -> None:
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for p in procs:
        _terminate_process(p)


def _install_signal_handlers() -> None:
    def _handler(signum: int, _frame: Any) -> None:
        _SHUTTING_DOWN.set()
        _kill_all_active_procs()
        raise SystemExit(128 + signum)

    for sig_name in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass


# ---------------------------------------------------------------------------
# SQLite State Store (Transactional, Idempotent, Cross-Platform)
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS debates (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    created_epoch REAL NOT NULL,
    slug TEXT NOT NULL,
    mode TEXT NOT NULL,
    preset TEXT NOT NULL,
    cwd TEXT NOT NULL,
    debate_dir TEXT NOT NULL,
    transcript_path TEXT NOT NULL,
    max_rounds INTEGER NOT NULL,
    repo_access INTEGER NOT NULL DEFAULT 0,
    allow_web INTEGER NOT NULL DEFAULT 0,
    host_blind INTEGER NOT NULL DEFAULT 0,
    host_position_sha256 TEXT,
    roster_json TEXT NOT NULL,
    alias_map_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    task_text TEXT NOT NULL DEFAULT '',
    outcome TEXT,
    verdict_summary TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS member_sessions (
    debate_id TEXT NOT NULL,
    member TEXT NOT NULL,
    session_id TEXT,
    last_completed_round INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    effort TEXT,
    service_tier TEXT,
    PRIMARY KEY (debate_id, member),
    FOREIGN KEY (debate_id) REFERENCES debates(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    debate_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    member TEXT NOT NULL,
    alias TEXT NOT NULL,
    attempt_num INTEGER NOT NULL,
    owner_pid INTEGER,
    started_epoch REAL,
    timeout_s INTEGER,
    status TEXT NOT NULL, -- 'running', 'ok', 'failed', 'interrupted'
    error_code TEXT,
    error_message TEXT,
    requested_model TEXT,
    observed_model TEXT,
    model_mismatch INTEGER NOT NULL DEFAULT 0,
    effort TEXT,
    service_tier TEXT,
    cli_version TEXT,
    resumed INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,
    duration_s REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    images_delivered INTEGER NOT NULL DEFAULT 0,
    prompt_path TEXT,
    response_path TEXT,
    raw_log_path TEXT,
    status_vote TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY (debate_id) REFERENCES debates(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_attempts_lookup
    ON attempts(debate_id, round_num, member, status);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    debate_id TEXT,
    created_at TEXT NOT NULL,
    created_epoch REAL NOT NULL,
    tag TEXT NOT NULL,
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS retro_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    completed_at TEXT NOT NULL,
    completed_epoch REAL NOT NULL,
    summary TEXT
);
"""


def _pid_is_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
    for col, col_type in (("owner_pid", "INTEGER"), ("started_epoch", "REAL"), ("timeout_s", "INTEGER")):
        if col not in cols:
            conn.execute(f"ALTER TABLE attempts ADD COLUMN {col} {col_type};")


def connect_db() -> sqlite3.Connection:
    ensure_private_dir(council_home())
    conn = sqlite3.connect(str(db_path()), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(SCHEMA_SQL)
    _ensure_schema_migrations(conn)
    return conn


def get_debate(conn: sqlite3.Connection, debate_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM debates WHERE id = ?", (debate_id,)).fetchone()


def claim_attempt(
    conn: sqlite3.Connection,
    debate_id: str,
    round_num: int,
    member: str,
    alias: str,
    requested_model: str,
    effort: Optional[str],
    service_tier: Optional[str],
    resumed: bool,
    timeout_s: int = 300,
    force: bool = False,
) -> Tuple[str, Any]:
    """Atomically claim (debate_id, round_num, member).

    Reclaims stale 'running' rows whose owner_pid exited or exceeded timeout_s + 60s grace.
    Blocks historical --force rewrites when a later round already exists (protects session continuity).

    Returns:
      ("cached", row_dict)         if already succeeded and not force
      ("running", row_dict)        if another live process is actively running it
      ("history_locked", msg)      if force targets a round superseded by later rounds
      ("claimed", attempt_id)      if newly claimed
    """
    now_epoch = time.time()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        if force:
            later = conn.execute(
                "SELECT MAX(round_num) AS mx FROM attempts WHERE debate_id = ? AND round_num > ? AND status IN ('ok', 'running')",
                (debate_id, round_num),
            ).fetchone()
            if later and later["mx"] is not None:
                conn.execute("COMMIT;")
                return (
                    "history_locked",
                    f"Cannot --force round {round_num} because round {later['mx']} already ran; start a new debate instead.",
                )

        running_rows = conn.execute(
            "SELECT * FROM attempts WHERE debate_id = ? AND round_num = ? AND member = ? AND status = 'running'",
            (debate_id, round_num, member),
        ).fetchall()
        for running in running_rows:
            pid = running["owner_pid"]
            st_ep = float(running["started_epoch"] or 0.0)
            t_lim = int(running["timeout_s"] or timeout_s or 300)
            stale = (
                (pid is not None and not _pid_is_alive(int(pid)))
                or (st_ep > 0 and (now_epoch - st_ep) > (t_lim + 60))
                or (pid is None and st_ep == 0.0)
            )
            if stale or force:
                conn.execute(
                    "UPDATE attempts SET status = 'interrupted', error_code = 'stale_reclaimed', "
                    "error_message = 'Reclaimed stale running attempt', finished_at = ? WHERE id = ?",
                    (utc_now_iso(), running["id"]),
                )
            else:
                conn.execute("COMMIT;")
                return ("running", dict(running))

        if not force:
            existing_ok = conn.execute(
                "SELECT * FROM attempts WHERE debate_id = ? AND round_num = ? AND member = ? AND status = 'ok' "
                "ORDER BY id DESC LIMIT 1",
                (debate_id, round_num, member),
            ).fetchone()
            if existing_ok is not None:
                conn.execute("COMMIT;")
                return ("cached", dict(existing_ok))

        row = conn.execute(
            "SELECT COALESCE(MAX(attempt_num), 0) AS mx FROM attempts WHERE debate_id = ? AND round_num = ? AND member = ?",
            (debate_id, round_num, member),
        ).fetchone()
        next_num = int(row["mx"]) + 1
        cur = conn.execute(
            """
            INSERT INTO attempts (
                debate_id, round_num, member, alias, attempt_num,
                owner_pid, started_epoch, timeout_s, status,
                requested_model, effort, service_tier, resumed, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)
            """,
            (
                debate_id, round_num, member, alias, next_num,
                os.getpid(), now_epoch, timeout_s,
                requested_model, effort, service_tier, int(resumed), utc_now_iso(),
            ),
        )
        attempt_id = int(cur.lastrowid)
        conn.execute("COMMIT;")
        return ("claimed", attempt_id)
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def finish_attempt(
    conn: sqlite3.Connection,
    attempt_id: int,
    debate_id: str,
    round_num: int,
    member: str,
    res: Dict[str, Any],
) -> None:
    status = "ok" if res.get("ok") else ("interrupted" if res.get("interrupted") else "failed")
    conn.execute("BEGIN IMMEDIATE;")
    try:
        conn.execute(
            """
            UPDATE attempts SET
                status = ?,
                error_code = ?,
                error_message = ?,
                observed_model = ?,
                model_mismatch = ?,
                cli_version = ?,
                session_id = ?,
                duration_s = ?,
                input_tokens = ?,
                output_tokens = ?,
                images_delivered = ?,
                prompt_path = ?,
                response_path = ?,
                raw_log_path = ?,
                status_vote = ?,
                finished_at = ?
            WHERE id = ?
            """,
            (
                status,
                res.get("error_code"),
                res.get("error"),
                res.get("observed_model"),
                int(bool(res.get("model_mismatch"))),
                res.get("cli_version"),
                res.get("session_id"),
                res.get("duration_s"),
                res.get("input_tokens"),
                res.get("output_tokens"),
                int(bool(res.get("images_delivered"))),
                res.get("prompt_path"),
                res.get("response_path"),
                res.get("raw_log_path"),
                res.get("status_vote"),
                utc_now_iso(),
                attempt_id,
            ),
        )
        # Only advance last_completed_round & persist resumable session_id on genuine success!
        if res.get("ok") and res.get("session_id"):
            conn.execute(
                """
                INSERT INTO member_sessions (debate_id, member, session_id, last_completed_round, model, effort, service_tier)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(debate_id, member) DO UPDATE SET
                    session_id = excluded.session_id,
                    last_completed_round = MAX(member_sessions.last_completed_round, excluded.last_completed_round)
                """,
                (
                    debate_id,
                    member,
                    res.get("session_id"),
                    round_num,
                    res.get("requested_model"),
                    res.get("effort"),
                    res.get("service_tier"),
                ),
            )
        conn.execute("UPDATE debates SET updated_at = ? WHERE id = ?", (utc_now_iso(), debate_id))
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise


# ---------------------------------------------------------------------------
# Environment, Semver, Binary Discovery & Flag Probing
# ---------------------------------------------------------------------------

def build_env(billing_mode: str) -> Dict[str, str]:
    env = os.environ.copy()
    for var in ALWAYS_STRIP_ENV:
        env.pop(var, None)
    if billing_mode == "subscription":
        for var in SUBSCRIPTION_STRIP_ENV:
            env.pop(var, None)
    return env


def parse_semver_key(
    ver_str: str,
    allow_prerelease: bool = False,
) -> Tuple[int, Tuple[int, ...], Tuple[Tuple[int, Any], ...]]:
    """Safe, TypeError-free semver sort key.

    When allow_prerelease is False (default), ANY stable release ranks above ANY prerelease
    so an unstable ChatGPT.app alpha (e.g. 0.174.0-alpha.17) never overrides a stable CLI (0.171.0).
    Prerelease parts are normalized as (0, int) or (1, str) so Python 3 never raises TypeError.
    """
    m = re.search(r"(\d+(?:\.\d+)+)(?:-([0-9A-Za-z.-]+))?", ver_str or "")
    if not m:
        return (0, (0,), ())
    core = tuple(int(p) for p in m.group(1).split("."))
    pre_raw = m.group(2)
    is_stable = 1 if not pre_raw else 0
    pre_norm: List[Tuple[int, Any]] = []
    if pre_raw:
        for part in pre_raw.split("."):
            if part.isdigit():
                pre_norm.append((0, int(part)))
            else:
                pre_norm.append((1, part.lower()))
    if allow_prerelease:
        # Compare core first, then stable > prerelease within same core
        return (1, core + (is_stable,), tuple(pre_norm))
    return (is_stable, core, tuple(pre_norm))


def _is_executable(path: pathlib.Path) -> bool:
    return path.is_file() and os.access(str(path), os.X_OK)


def get_cli_version(cli_path: str, billing_mode: str = "subscription") -> str:
    with _CACHE_LOCK:
        if cli_path in _VERSION_CACHE:
            return _VERSION_CACHE[cli_path]
    try:
        p = subprocess.run(
            [cli_path, "--version"],
            text=True,
            capture_output=True,
            timeout=10,
            env=build_env(billing_mode),
        )
        raw = (p.stdout or p.stderr or "").strip()
        ver = raw.splitlines()[0] if raw else "unknown"
    except Exception:
        ver = "unknown"
    with _CACHE_LOCK:
        _VERSION_CACHE[cli_path] = ver
    return ver


def get_cli_help(cmd_prefix: Sequence[str], billing_mode: str = "subscription") -> str:
    key = tuple(cmd_prefix)
    with _CACHE_LOCK:
        if key in _HELP_CACHE:
            return _HELP_CACHE[key]
    try:
        p = subprocess.run(
            [*cmd_prefix, "--help"],
            text=True,
            capture_output=True,
            timeout=10,
            env=build_env(billing_mode),
        )
        out = (p.stdout or "") + "\n" + (p.stderr or "")
    except Exception:
        out = ""
    with _CACHE_LOCK:
        _HELP_CACHE[key] = out
    return out


def discover_candidates(provider: str) -> List[str]:
    candidates: List[str] = []
    home = pathlib.Path.home()

    # 1. Active PATH first
    which_hit = shutil.which(provider)
    if which_hit:
        candidates.append(which_hit)

    # 2. Common package & version manager locations (macOS / Linux)
    common_dirs = [
        pathlib.Path("/opt/homebrew/bin"),
        pathlib.Path("/usr/local/bin"),
        pathlib.Path("/usr/bin"),
        home / ".local" / "bin",
        home / ".bun" / "bin",
        home / ".volta" / "bin",
        home / ".cargo" / "bin",
        home / ".npm-global" / "bin",
        home / ".asdf" / "shims",
        home / ".local" / "share" / "mise" / "shims",
    ]
    for d in common_dirs:
        p = d / provider
        if _is_executable(p):
            candidates.append(str(p))

    # 3. nvm / fnm node installs
    nvm_dir = home / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        for p in sorted(nvm_dir.glob(f"*/bin/{provider}"), reverse=True):
            if _is_executable(p):
                candidates.append(str(p))
    fnm_dir = home / ".local" / "share" / "fnm" / "node-versions"
    if fnm_dir.is_dir():
        for p in sorted(fnm_dir.glob(f"*/installation/bin/{provider}"), reverse=True):
            if _is_executable(p):
                candidates.append(str(p))

    # 4. macOS Desktop App bundles (fallback / secondary)
    if sys.platform == "darwin":
        if provider == "codex":
            app_codex = pathlib.Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
            if _is_executable(app_codex):
                candidates.append(str(app_codex))
        elif provider == "claude":
            base = home / "Library" / "Application Support" / "Claude" / "claude-code"
            if base.is_dir():
                for pat in ("*/*/claude.app/Contents/MacOS/claude", "*/claude.app/Contents/MacOS/claude"):
                    for p in base.glob(pat):
                        if _is_executable(p):
                            candidates.append(str(p))

    # Deduplicate by resolved path preserving first appearance
    seen_real: set = set()
    deduped: List[str] = []
    for c in candidates:
        try:
            real = str(pathlib.Path(c).resolve())
        except OSError:
            real = c
        if real not in seen_real:
            seen_real.add(real)
            deduped.append(c)
    return deduped


def resolve_cli(
    provider: str,
    provider_cfg: Dict[str, Any],
    allow_prerelease: bool = False,
    billing_mode: str = "subscription",
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve CLI binary purely from local config + local discovery (never from session DB)."""
    explicit = str(provider_cfg.get("cli") or "auto").strip()
    if explicit and explicit != "auto":
        p = pathlib.Path(explicit).expanduser()
        if p.is_absolute():
            if _is_executable(p):
                return (str(p), None)
            return (None, f"Configured CLI for '{provider}' not found or not executable: {explicit}")
        found = shutil.which(explicit)
        if found:
            return (found, None)
        return (None, f"Configured CLI '{explicit}' for '{provider}' not found on PATH")

    candidates = discover_candidates(provider)
    if not candidates:
        return (None, f"No '{provider}' CLI binary found on PATH or standard install locations")
    if len(candidates) == 1:
        return (candidates[0], None)

    best = max(
        candidates,
        key=lambda c: parse_semver_key(get_cli_version(c, billing_mode), allow_prerelease=allow_prerelease),
    )
    return (best, None)


# ---------------------------------------------------------------------------
# Auth & Doctor Checks (Zero LLM Calls)
# ---------------------------------------------------------------------------

def check_provider_auth(provider: str, cli_path: str, billing_mode: str) -> Dict[str, Any]:
    env = build_env(billing_mode)
    if billing_mode == "any":
        return {"ok": True, "method": "any_allowed", "detail": "billing_mode='any' (API key or OAuth allowed)"}

    try:
        if provider == "codex":
            p = subprocess.run([cli_path, "login", "status"], text=True, capture_output=True, timeout=15, env=env)
            combined = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
            ok = (p.returncode == 0) and ("chatgpt" in combined.lower())
            return {
                "ok": ok,
                "method": "chatgpt_oauth" if ok else "unauthenticated_or_api",
                "detail": combined,
                "error": None if ok else f"Codex ChatGPT OAuth login required (run `codex login`). Got: {combined or f'exit {p.returncode}'}",
            }

        if provider == "claude":
            p = subprocess.run([cli_path, "auth", "status"], text=True, capture_output=True, timeout=15, env=env)
            if p.returncode != 0:
                detail = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
                return {
                    "ok": False,
                    "method": "exit_nonzero",
                    "detail": detail,
                    "error": f"Claude auth status exited {p.returncode}. Run `claude auth login`.",
                }
            try:
                obj = json.loads((p.stdout or "").strip())
            except json.JSONDecodeError:
                return {
                    "ok": False,
                    "method": "parse_error",
                    "detail": (p.stdout or "").strip()[:300],
                    "error": "Could not parse JSON from `claude auth status`.",
                }
            logged_in = bool(obj.get("loggedIn"))
            method = str(obj.get("authMethod") or "none")
            api_provider = str(obj.get("apiProvider") or "")
            ok = logged_in and method.lower() in ("claude.ai", "oauth") and api_provider == "firstParty"
            return {
                "ok": ok,
                "method": method,
                "subscription_type": obj.get("subscriptionType"),
                "error": None if ok else (
                    f"Claude subscription OAuth required (loggedIn={logged_in}, authMethod={method}, "
                    f"apiProvider={api_provider}). Run `claude auth login` or set billing_mode='any'."
                ),
            }

        if provider == "gemini":
            oauth_file = pathlib.Path.home() / ".gemini" / "oauth_creds.json"
            settings_file = pathlib.Path.home() / ".gemini" / "settings.json"
            selected_type = None
            if settings_file.is_file():
                try:
                    sobj = json.loads(settings_file.read_text(encoding="utf-8"))
                    selected_type = ((sobj.get("security") or {}).get("auth") or {}).get("selectedType")
                except Exception:
                    selected_type = None
            if selected_type and "oauth" not in str(selected_type).lower():
                return {
                    "ok": False,
                    "method": f"non_oauth_selected:{selected_type}",
                    "error": (
                        f"Gemini CLI settings.json has selectedType='{selected_type}' (not OAuth). "
                        "Switch to Google OAuth or set billing_mode='any'."
                    ),
                }
            if oauth_file.is_file() and oauth_file.stat().st_size > 10:
                return {
                    "ok": True,
                    "method": str(selected_type or "google_oauth_file"),
                    "detail": str(oauth_file),
                }
            return {
                "ok": False,
                "method": "missing_oauth_creds",
                "error": "Gemini CLI OAuth credentials not found (~/.gemini/oauth_creds.json). Run `gemini` once to log in, or set billing_mode='any'.",
            }

        return {"ok": False, "method": "unsupported", "error": f"Unsupported provider '{provider}'"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "method": "timeout", "error": f"Auth check timed out for '{provider}'"}
    except Exception as exc:
        return {"ok": False, "method": "error", "error": f"Auth check failed for '{provider}': {exc}"}


def read_lmonitor_quota_hint() -> Optional[Dict[str, Any]]:
    """Optionally read local lmonitor Claude cache if present (zero token spend)."""
    p = pathlib.Path.home() / ".cache" / "lmonitor" / "claude-usage.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {"source": str(p), "data": data}
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Subprocess Execution with Live Line Callbacks & Clean Killpg
# ---------------------------------------------------------------------------

def _run_subprocess(
    cmd: List[str],
    prompt: str,
    cwd: str,
    timeout: int,
    env: Dict[str, str],
    on_stdout_line: Optional[Callable[[str], None]] = None,
    capture_stdout: bool = True,
    raw_log_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    started = time.monotonic()
    stdout_chunks: List[str] = []
    stderr_chunks: List[str] = []
    stdout_bytes = 0
    stderr_bytes = 0
    truncated_stdout = False
    truncated_stderr = False
    timed_out = False

    log_file = None
    if raw_log_path is not None:
        raw_log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = raw_log_path.open("w", encoding="utf-8")

    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": cwd,
        "env": env,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.append(proc)

    def _feed() -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.write(prompt)
                proc.stdin.close()
        except Exception:
            pass

    def _read_out() -> None:
        nonlocal stdout_bytes, truncated_stdout
        assert proc.stdout is not None
        for line in proc.stdout:
            if log_file is not None:
                try:
                    log_file.write(line)
                    log_file.flush()
                except Exception:
                    pass
            if on_stdout_line is not None:
                try:
                    on_stdout_line(line)
                except Exception:
                    pass
            if capture_stdout:
                b = len(line.encode("utf-8", errors="ignore"))
                if stdout_bytes + b <= MAX_TEXT_BUFFER_BYTES:
                    stdout_chunks.append(line)
                    stdout_bytes += b
                else:
                    truncated_stdout = True

    def _read_err() -> None:
        nonlocal stderr_bytes, truncated_stderr
        assert proc.stderr is not None
        for line in proc.stderr:
            b = len(line.encode("utf-8", errors="ignore"))
            if stderr_bytes + b <= MAX_STDERR_BYTES:
                stderr_chunks.append(line)
                stderr_bytes += b
            else:
                truncated_stderr = True

    t_in = threading.Thread(target=_feed, daemon=True)
    t_out = threading.Thread(target=_read_out, daemon=True)
    t_err = threading.Thread(target=_read_err, daemon=True)
    t_in.start()
    t_out.start()
    t_err.start()

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_process(proc)
    except BaseException:
        _terminate_process(proc)
        raise
    finally:
        with _ACTIVE_PROCS_LOCK:
            if proc in _ACTIVE_PROCS:
                _ACTIVE_PROCS.remove(proc)
        t_in.join(timeout=2)
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        if log_file is not None:
            try:
                log_file.close()
            except Exception:
                pass

    return {
        "returncode": proc.returncode,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - started, 2),
        "stdout": "".join(stdout_chunks),
        "stderr": "".join(stderr_chunks),
        "truncated_stdout": truncated_stdout,
        "truncated_stderr": truncated_stderr,
    }


# ---------------------------------------------------------------------------
# Error & Vote Classification
# ---------------------------------------------------------------------------

def classify_error(text: str, timed_out: bool = False) -> str:
    if timed_out:
        return "timeout"
    low = (text or "").lower()
    if any(k in low for k in ("rate limit", "rate_limit", "usage limit", "quota", "too many requests", "429", "hit your limit")):
        return "rate_limited"
    if any(k in low for k in ("not logged in", "unauthorized", "authentication", "auth login", "401", "expired token")):
        return "auth_failed"
    if any(k in low for k in ("model not found", "does not exist", "invalid model", "unsupported model", "not available for your")):
        return "model_unavailable"
    if any(k in low for k in ("unexpected argument", "unknown option", "unrecognized arguments", "invalid value")):
        return "bad_flag"
    return "cli_error"


def extract_status_vote(text: str) -> Optional[str]:
    """Parse trailing STATUS: AGREE / DISAGREE / CONDITIONAL from peer reply."""
    if not text:
        return None
    matches = re.findall(r"(?im)^\s*(?:\*\*)?STATUS\s*:\s*(AGREE|DISAGREE|CONDITIONAL)\b", text)
    if matches:
        return matches[-1].upper()
    return None


# ---------------------------------------------------------------------------
# Provider Parsers (Incremental for Codex; Structured JSON for Claude/Gemini)
# ---------------------------------------------------------------------------

class CodexStreamParser:
    """Incremental Codex JSONL parser — immune to stdout buffer truncation."""

    def __init__(self, expected_thread_id: Optional[str] = None) -> None:
        self.thread_id: Optional[str] = expected_thread_id
        self.observed_thread_id: Optional[str] = None
        self.last_message: str = ""
        self.errors: List[str] = []
        self.usage: Dict[str, Any] = {}
        self.turn_completed: bool = False
        self.turn_failed: bool = False
        self.observed_model: Optional[str] = None

    def feed_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(ev, dict):
            return

        ev_type = ev.get("type")
        if ev_type == "thread.started" and ev.get("thread_id"):
            self.observed_thread_id = str(ev["thread_id"])
            self.thread_id = self.observed_thread_id
        elif ev_type == "item.completed":
            item = ev.get("item") or {}
            if isinstance(item, dict):
                if item.get("type") == "agent_message" and item.get("text"):
                    self.last_message = str(item["text"])
                elif item.get("type") == "error" and item.get("message"):
                    self.errors.append(str(item["message"]))
        elif ev_type == "turn.completed":
            self.turn_completed = True
            usage = ev.get("usage")
            if isinstance(usage, dict):
                self.usage = usage
            if ev.get("model"):
                self.observed_model = str(ev["model"])
        elif ev_type == "turn.failed":
            self.turn_failed = True
            err = ev.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else None
            self.errors.append(str(msg or "Codex turn.failed"))
        elif ev_type == "error" and ev.get("message"):
            self.errors.append(str(ev["message"]))


def parse_json_payload(stdout: str, keys: Sequence[str]) -> Optional[Dict[str, Any]]:
    stripped = (stdout or "").strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict) and any(k in obj for k in keys):
            return obj
    except json.JSONDecodeError:
        pass
    for raw_line in reversed(stripped.splitlines()):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and any(k in obj for k in keys):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _models_match(requested: str, observed_list: Sequence[str]) -> bool:
    if not requested or requested == "default" or not observed_list:
        return True
    req = requested.lower()
    for obs in observed_list:
        ol = obs.lower()
        if req == ol or req in ol or ol.startswith(req):
            return True
    return False


# ---------------------------------------------------------------------------
# Command Builders (Hard-Coded Lockdown, Version-Probed)
# ---------------------------------------------------------------------------

def build_codex_cmd(
    cli_path: str,
    model: str,
    effort: Optional[str],
    service_tier: Optional[str],
    cwd: str,
    out_file: pathlib.Path,
    thread_id: Optional[str],
    images: Sequence[str],
    allow_web: bool,
    ephemeral: bool,
    billing_mode: str,
) -> List[str]:
    help_text = get_cli_help([cli_path, "exec"], billing_mode)
    lockdown: List[str] = [
        "-c", 'sandbox_mode="read-only"',
        "-c", 'approval_policy="never"',
        "-c", "mcp_servers={}",
    ]
    if "--disable" in help_text:
        lockdown.extend(["--disable", "hooks"])
    if "--ignore-user-config" in help_text:
        lockdown.append("--ignore-user-config")
    if "--ignore-rules" in help_text:
        lockdown.append("--ignore-rules")
    if not allow_web:
        lockdown.extend(["-c", 'web_search="disabled"'])

    common: List[str] = []
    if model and model != "default":
        common.extend(["-m", model])
    if effort:
        common.extend(["-c", f'model_reasoning_effort="{effort}"'])
    if service_tier:
        common.extend(["-c", f'service_tier="{service_tier}"'])
    common.extend(lockdown)
    common.extend(["--skip-git-repo-check", "--json", "-o", str(out_file)])
    if ephemeral:
        common.append("--ephemeral")
    # Use --image=<path> so multi-value -i never swallows positional thread_id on resume
    for img in images:
        common.append(f"--image={img}")

    if thread_id:
        return [cli_path, "exec", "resume", *common, "--", thread_id, "-"]
    return [cli_path, "exec", *common, "-C", cwd, "-"]


def build_claude_cmd(
    cli_path: str,
    model: str,
    effort: Optional[str],
    session_id: Optional[str],
    resumed: bool,
    repo_access: bool,
    has_images: bool,
    extra_dirs: Sequence[str],
    allow_web: bool,
    no_persistence: bool,
    billing_mode: str,
) -> List[str]:
    help_text = get_cli_help([cli_path], billing_mode)
    cmd: List[str] = [cli_path, "-p", "--output-format", "json"]
    if model and model != "default":
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])

    if "--safe-mode" in help_text:
        cmd.append("--safe-mode")
    else:
        if "--strict-mcp-config" in help_text:
            cmd.extend(["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'])
        if "--disable-slash-commands" in help_text:
            cmd.append("--disable-slash-commands")

    tool_list: List[str] = []
    if repo_access:
        tool_list.extend(["Read", "Glob", "Grep"])
    elif has_images:
        tool_list.append("Read")
    if allow_web:
        tool_list.extend(["WebSearch", "WebFetch"])
    cmd.extend(["--tools", ",".join(tool_list)])
    cmd.extend(["--permission-mode", "dontAsk"])

    for d in extra_dirs:
        cmd.extend(["--add-dir", str(d)])

    if no_persistence:
        cmd.append("--no-session-persistence")
    elif resumed and session_id:
        cmd.extend(["--resume", session_id])
    elif session_id and "--session-id" in help_text:
        cmd.extend(["--session-id", session_id])

    return cmd


def write_gemini_lockdown_policy(
    policy_path: pathlib.Path,
    repo_access: bool,
    has_images: bool,
    allow_web: bool,
) -> pathlib.Path:
    """Write a Tier-4 user policy TOML enforcing strict read-only & web lockdown on Gemini CLI."""
    deny_tools: List[str] = ["write_file", "replace", "run_shell_command", "ask_user"]
    if not allow_web:
        deny_tools.extend(["google_web_search", "web_fetch"])
    if not repo_access and not has_images:
        deny_tools.extend(["read_file", "glob", "grep_search", "list_directory", "codebase_investigator"])
    elif not repo_access and has_images:
        deny_tools.extend(["glob", "grep_search", "list_directory", "codebase_investigator"])

    tools_toml = ", ".join(f'"{t}"' for t in deny_tools)
    content = (
        "# Auto-generated Council read-only policy\n"
        "[[rule]]\n"
        f"toolName = [{tools_toml}]\n"
        'decision = "deny"\n'
        "priority = 999\n"
        'denyMessage = "Denied by Council read-only policy."\n'
    )
    atomic_write_text(policy_path, content)
    return policy_path


def build_gemini_cmd(
    cli_path: str,
    model: str,
    session_id: Optional[str],
    resumed: bool,
    extra_dirs: Sequence[str],
    policy_path: Optional[pathlib.Path],
    billing_mode: str,
) -> Tuple[Optional[List[str]], Optional[str]]:
    help_text = get_cli_help([cli_path], billing_mode)
    if "--approval-mode" not in help_text:
        return (None, "Installed Gemini CLI lacks --approval-mode required for read-only lockdown.")
    if policy_path is not None and "--policy" not in help_text:
        return (None, "Installed Gemini CLI lacks --policy required to block writes and web search.")

    cmd: List[str] = [cli_path, "-p", "", "-o", "json", "--approval-mode", "plan"]
    if policy_path is not None:
        cmd.extend(["--policy", str(policy_path)])
    if model and model != "default":
        cmd.extend(["-m", model])
    for d in extra_dirs:
        if "--include-directories" in help_text:
            cmd.extend(["--include-directories", str(d)])
    if resumed and session_id:
        cmd.extend(["--resume", session_id])
    elif session_id and "--session-id" in help_text:
        cmd.extend(["--session-id", session_id])
    return (cmd, None)


# ---------------------------------------------------------------------------
# Provider Runners
# ---------------------------------------------------------------------------

def run_codex(
    prompt: str,
    cli_path: str,
    model: str,
    effort: Optional[str],
    service_tier: Optional[str],
    cwd: str,
    thread_id: Optional[str],
    timeout: int,
    images: Sequence[str],
    allow_web: bool,
    ephemeral: bool,
    billing_mode: str,
    raw_log_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    cli_version = get_cli_version(cli_path, billing_mode)
    with tempfile.NamedTemporaryFile(prefix="council_codex_", suffix=".txt", delete=False) as tf:
        out_file = pathlib.Path(tf.name)

    parser = CodexStreamParser(expected_thread_id=thread_id)
    try:
        cmd = build_codex_cmd(
            cli_path=cli_path,
            model=model,
            effort=effort,
            service_tier=service_tier,
            cwd=cwd,
            out_file=out_file,
            thread_id=thread_id,
            images=images,
            allow_web=allow_web,
            ephemeral=ephemeral,
            billing_mode=billing_mode,
        )
        res = _run_subprocess(
            cmd=cmd,
            prompt=prompt,
            cwd=cwd,
            timeout=timeout,
            env=build_env(billing_mode),
            on_stdout_line=parser.feed_line,
            capture_stdout=False,  # parsed live; avoids 4 MiB truncation bug!
            raw_log_path=raw_log_path,
        )

        text = ""
        if out_file.is_file():
            text = out_file.read_text(encoding="utf-8", errors="replace").strip()
        if not text and parser.last_message:
            text = parser.last_message.strip()

        final_tid = parser.thread_id
        thread_ok = (not thread_id) or (final_tid == thread_id)
        ok = (
            (not res["timed_out"])
            and res["returncode"] == 0
            and parser.turn_completed
            and (not parser.turn_failed)
            and bool(text)
            and (ephemeral or bool(final_tid))
            and thread_ok
        )

        err_msg: Optional[str] = None
        err_code: Optional[str] = None
        if not ok:
            if res["timed_out"]:
                err_code = "timeout"
                err_msg = f"Codex timed out after {timeout}s"
            elif parser.errors:
                err_msg = "; ".join(parser.errors)
                err_code = classify_error(err_msg)
            elif not parser.turn_completed:
                err_msg = res["stderr"].strip() or f"Incomplete stream: missing turn.completed (exit {res['returncode']})"
                err_code = classify_error(err_msg) if res["stderr"].strip() else "incomplete_stream"
            elif not thread_ok:
                err_code = "thread_mismatch"
                err_msg = f"Thread mismatch: expected {thread_id}, got {final_tid}"
            elif not text:
                err_code = "empty_response"
                err_msg = f"Empty final response (exit {res['returncode']})"
            else:
                err_msg = res["stderr"].strip() or f"exit code {res['returncode']}"
                err_code = classify_error(err_msg)

        usage = parser.usage or {}
        return {
            "ok": ok,
            "interrupted": res["timed_out"],
            "member": "codex",
            "cli_version": cli_version,
            "requested_model": model,
            "observed_model": parser.observed_model or None,  # honest: None if CLI didn't report it
            "model_mismatch": False,
            "effort": effort,
            "service_tier": service_tier,
            "session_id": final_tid,
            "resumed": bool(thread_id),
            "duration_s": res["duration_s"],
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "images_delivered": bool(images),
            "response": text if ok else "",
            "status_vote": extract_status_vote(text) if ok else None,
            "error_code": err_code,
            "error": err_msg,
        }
    finally:
        try:
            out_file.unlink()
        except OSError:
            pass


def run_claude(
    prompt: str,
    cli_path: str,
    model: str,
    effort: Optional[str],
    cwd: str,
    session_id: Optional[str],
    resumed: bool,
    timeout: int,
    repo_access: bool,
    images: Sequence[str],
    extra_dirs: Sequence[str],
    allow_web: bool,
    no_persistence: bool,
    billing_mode: str,
    raw_log_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    cli_version = get_cli_version(cli_path, billing_mode)
    target_sid = session_id or (None if no_persistence else str(uuid.uuid4()))

    final_prompt = prompt
    if images:
        img_lines = "\n".join(f"- {p}" for p in images)
        final_prompt = (
            f"{prompt}\n\n"
            f"## Attached Images (Inspect with Read tool)\n"
            f"Read each image file below before forming visual conclusions:\n{img_lines}\n"
        )

    cmd = build_claude_cmd(
        cli_path=cli_path,
        model=model,
        effort=effort,
        session_id=target_sid,
        resumed=resumed,
        repo_access=repo_access,
        has_images=bool(images),
        extra_dirs=extra_dirs,
        allow_web=allow_web,
        no_persistence=no_persistence,
        billing_mode=billing_mode,
    )
    res = _run_subprocess(
        cmd=cmd,
        prompt=final_prompt,
        cwd=cwd,
        timeout=timeout,
        env=build_env(billing_mode),
        capture_stdout=True,
        raw_log_path=raw_log_path,
    )

    if res["timed_out"]:
        return {
            "ok": False,
            "interrupted": True,
            "member": "claude",
            "cli_version": cli_version,
            "requested_model": model,
            "observed_model": None,
            "model_mismatch": False,
            "effort": effort,
            "service_tier": None,
            "session_id": target_sid,
            "resumed": resumed,
            "duration_s": res["duration_s"],
            "input_tokens": None,
            "output_tokens": None,
            "images_delivered": bool(images),
            "response": "",
            "status_vote": None,
            "error_code": "timeout",
            "error": f"Claude timed out after {timeout}s",
        }

    payload = parse_json_payload(res["stdout"], ("result", "session_id", "is_error"))
    if payload is None:
        raw_err = res["stderr"].strip() or res["stdout"].strip()[:400] or f"exit code {res['returncode']}"
        return {
            "ok": False,
            "interrupted": False,
            "member": "claude",
            "cli_version": cli_version,
            "requested_model": model,
            "observed_model": None,
            "model_mismatch": False,
            "effort": effort,
            "service_tier": None,
            "session_id": target_sid,
            "resumed": resumed,
            "duration_s": res["duration_s"],
            "input_tokens": None,
            "output_tokens": None,
            "images_delivered": bool(images),
            "response": "",
            "status_vote": None,
            "error_code": classify_error(raw_err),
            "error": raw_err,
        }

    is_error = bool(payload.get("is_error")) or res["returncode"] != 0
    result_text = str(payload.get("result") or "").strip()
    returned_sid = payload.get("session_id")
    sid_ok = True
    if resumed and session_id and returned_sid and str(returned_sid) != str(session_id):
        sid_ok = False
    final_sid = str(returned_sid) if returned_sid else target_sid

    model_usage = payload.get("modelUsage") if isinstance(payload.get("modelUsage"), dict) else {}
    observed_models = [str(k) for k in model_usage.keys()]
    observed_primary = observed_models[0] if observed_models else None
    mismatch = not _models_match(model, observed_models)

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    raw_in = usage.get("input_tokens")
    cache_create = usage.get("cache_creation_input_tokens") or 0
    cache_read = usage.get("cache_read_input_tokens") or 0
    in_tok: Optional[int] = None
    if isinstance(raw_in, int):
        in_tok = int(raw_in) + int(cache_create) + int(cache_read)
    out_tok = usage.get("output_tokens")
    if in_tok is None and model_usage:
        in_tok = sum(
            int(v.get("inputTokens") or 0)
            + int(v.get("cacheCreationInputTokens") or 0)
            + int(v.get("cacheReadInputTokens") or 0)
            for v in model_usage.values()
            if isinstance(v, dict)
        )
    if out_tok is None and model_usage:
        out_tok = sum(int(v.get("outputTokens") or 0) for v in model_usage.values() if isinstance(v, dict))

    ok = (not is_error) and bool(result_text) and sid_ok and (no_persistence or bool(final_sid))
    err_msg: Optional[str] = None
    err_code: Optional[str] = None
    if not ok:
        if is_error:
            err_msg = result_text or res["stderr"].strip() or f"exit code {res['returncode']}"
            err_code = classify_error(err_msg)
        elif not sid_ok:
            err_code = "session_mismatch"
            err_msg = f"Claude session_id mismatch on resume: expected {session_id}, got {returned_sid}"
        elif not result_text:
            err_code = "empty_response"
            err_msg = "Empty response from Claude"
        else:
            err_code = "missing_session_id"
            err_msg = "Claude response missing session_id"

    return {
        "ok": ok,
        "interrupted": False,
        "member": "claude",
        "cli_version": cli_version,
        "requested_model": model,
        "observed_model": observed_primary,
        "model_mismatch": mismatch,
        "effort": effort,
        "service_tier": None,
        "session_id": final_sid,
        "resumed": resumed,
        "duration_s": res["duration_s"],
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "images_delivered": bool(images),
        "response": result_text if ok else "",
        "status_vote": extract_status_vote(result_text) if ok else None,
        "error_code": err_code,
        "error": err_msg,
    }


def run_gemini(
    prompt: str,
    cli_path: str,
    model: str,
    cwd: str,
    session_id: Optional[str],
    resumed: bool,
    timeout: int,
    repo_access: bool,
    images: Sequence[str],
    extra_dirs: Sequence[str],
    allow_web: bool,
    billing_mode: str,
    raw_log_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    cli_version = get_cli_version(cli_path, billing_mode)
    help_text = get_cli_help([cli_path], billing_mode)
    supports_sid = "--session-id" in help_text
    target_sid = session_id or (str(uuid.uuid4()) if supports_sid else None)

    final_prompt = prompt
    if images:
        img_lines = "\n".join(f"- {p}" for p in images)
        final_prompt = f"{prompt}\n\n## Attached Images\nInspect these image paths if supported:\n{img_lines}\n"

    with tempfile.TemporaryDirectory(prefix="council_gem_pol_") as pol_td:
        policy_path = write_gemini_lockdown_policy(
            pathlib.Path(pol_td) / "lockdown.toml",
            repo_access=repo_access,
            has_images=bool(images),
            allow_web=allow_web,
        )
        cmd, cmd_err = build_gemini_cmd(
            cli_path=cli_path,
            model=model,
            session_id=target_sid,
            resumed=resumed,
            extra_dirs=extra_dirs,
            policy_path=policy_path,
            billing_mode=billing_mode,
        )
        if cmd_err or not cmd:
            return {
                "ok": False,
                "interrupted": False,
                "member": "gemini",
                "cli_version": cli_version,
                "requested_model": model,
                "observed_model": None,
                "model_mismatch": False,
                "effort": None,
                "service_tier": None,
                "session_id": None,
                "resumed": resumed,
                "duration_s": 0.0,
                "input_tokens": None,
                "output_tokens": None,
                "images_delivered": False,
                "response": "",
                "status_vote": None,
                "error_code": "lockdown_unsupported",
                "error": cmd_err,
            }

        res = _run_subprocess(
            cmd=cmd,
            prompt=final_prompt,
            cwd=cwd,
            timeout=timeout,
            env=build_env(billing_mode),
            capture_stdout=True,
            raw_log_path=raw_log_path,
        )

    if res["timed_out"]:
        return {
            "ok": False,
            "interrupted": True,
            "member": "gemini",
            "cli_version": cli_version,
            "requested_model": model,
            "observed_model": None,
            "model_mismatch": False,
            "effort": None,
            "service_tier": None,
            "session_id": None,
            "resumed": resumed,
            "duration_s": res["duration_s"],
            "input_tokens": None,
            "output_tokens": None,
            "images_delivered": bool(images),
            "response": "",
            "status_vote": None,
            "error_code": "timeout",
            "error": f"Gemini timed out after {timeout}s",
        }

    payload = parse_json_payload(res["stdout"], ("response", "result", "text", "session_id", "error"))
    if payload is None:
        raw_err = res["stderr"].strip() or res["stdout"].strip()[:400] or f"exit code {res['returncode']}"
        return {
            "ok": False,
            "interrupted": False,
            "member": "gemini",
            "cli_version": cli_version,
            "requested_model": model,
            "observed_model": None,
            "model_mismatch": False,
            "effort": None,
            "service_tier": None,
            "session_id": None,
            "resumed": resumed,
            "duration_s": res["duration_s"],
            "input_tokens": None,
            "output_tokens": None,
            "images_delivered": bool(images),
            "response": "",
            "status_vote": None,
            "error_code": classify_error(raw_err),
            "error": raw_err,
        }

    err_obj = payload.get("error")
    text = str(payload.get("response") or payload.get("result") or payload.get("text") or "").strip()
    stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}
    models_stats = stats.get("models") if isinstance(stats.get("models"), dict) else {}
    observed_models = [str(k) for k in models_stats.keys()]
    in_tok = None
    out_tok = None
    if models_stats:
        in_tok = sum(
            int((v.get("tokens") or {}).get("prompt") or 0)
            for v in models_stats.values()
            if isinstance(v, dict)
        )
        out_tok = sum(
            int((v.get("tokens") or {}).get("candidates") or 0)
            for v in models_stats.values()
            if isinstance(v, dict)
        )

    # Only persist a session_id returned by Gemini or verified via --session-id support
    returned_sid = payload.get("session_id")
    final_sid = str(returned_sid) if returned_sid else (target_sid if supports_sid else None)
    ok = (res["returncode"] == 0) and (not err_obj) and bool(text)
    err_msg = None
    err_code = None
    if not ok:
        err_msg = str(err_obj) if err_obj else (res["stderr"].strip() or f"Empty/failed Gemini output (exit {res['returncode']})")
        err_code = classify_error(err_msg)

    return {
        "ok": ok,
        "interrupted": False,
        "member": "gemini",
        "cli_version": cli_version,
        "requested_model": model,
        "observed_model": observed_models[0] if observed_models else None,
        "model_mismatch": not _models_match(model, observed_models),
        "effort": None,
        "service_tier": None,
        "session_id": final_sid,
        "resumed": resumed,
        "duration_s": res["duration_s"],
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "images_delivered": bool(images),
        "response": text if ok else "",
        "status_vote": extract_status_vote(text) if ok else None,
        "error_code": err_code,
        "error": err_msg,
    }


# ---------------------------------------------------------------------------
# Evidence Pack Builder (Diffs, Files, Images -> Identical Staged Bundle)
# ---------------------------------------------------------------------------

def _safe_fence(content: str) -> str:
    """Return a backtick fence strictly longer than any backtick run inside content."""
    runs = re.findall(r"`+", content or "")
    max_len = max((len(r) for r in runs), default=2)
    return "`" * max(3, max_len + 1)


def _truncate_utf8(text: str, max_bytes: int) -> Tuple[str, bool]:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return (text, False)
    return (encoded[:max_bytes].decode("utf-8", errors="ignore"), True)


def stage_evidence_bundle(
    debate_dir: pathlib.Path,
    cwd: str,
    diffs: Sequence[str],
    worktrees: Sequence[str],
    files: Sequence[str],
    images: Sequence[str],
    round_num: int = 1,
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """Copy/capture selected evidence into debate_dir/evidence/ so every peer gets identical inputs.

    Fails loudly on invalid git specs, git diff errors, or missing files (never dispatches empty/error patches).
    Uses dynamic backtick fences and round-prefixed immutable filenames so later rounds never overwrite Round 1 evidence.
    """
    ev_dir = ensure_private_dir(debate_dir / "evidence")
    manifest: List[Dict[str, Any]] = []
    staged_images: List[str] = []
    sections: List[str] = []

    # 1. Git diffs (explicit --diff specs or --worktree uncommitted + untracked files)
    diff_jobs: List[Tuple[str, str, bool]] = []
    for spec in diffs:
        if "::" in spec:
            rpath, rspec = spec.split("::", 1)
            rev = rspec.strip() or "HEAD"
            repo = os.path.abspath(rpath)
        else:
            rev = spec.strip() or "HEAD"
            repo = cwd
        if rev.startswith("-"):
            raise ValueError(f"Invalid --diff revspec starting with '-': {rev}")
        diff_jobs.append((repo, rev, False))
    for wt in worktrees:
        diff_jobs.append((os.path.abspath(wt), "HEAD", True))

    for idx, (repo_path, rev_spec, include_untracked) in enumerate(diff_jobs, 1):
        if not os.path.isdir(repo_path):
            raise FileNotFoundError(f"Git repo/worktree directory not found: {repo_path}")
        label = pathlib.Path(repo_path).name or f"repo_{idx}"
        cmd = ["git", "-C", repo_path, "diff", "--end-of-options", rev_spec]
        p = subprocess.run(cmd, text=True, capture_output=True, timeout=30)
        if p.returncode != 0:
            raise RuntimeError(f"git diff failed in {repo_path} ({rev_spec}): {(p.stderr or p.stdout).strip()}")
        diff_text = p.stdout

        if include_untracked:
            pu = subprocess.run(
                ["git", "-C", repo_path, "ls-files", "--others", "--exclude-standard"],
                text=True,
                capture_output=True,
                timeout=15,
            )
            if pu.returncode == 0:
                untracked = [ln.strip() for ln in pu.stdout.splitlines() if ln.strip()]
                if untracked:
                    parts = [diff_text] if diff_text.strip() else []
                    for rel in untracked[:20]:
                        fp = pathlib.Path(repo_path) / rel
                        if fp.is_file() and fp.stat().st_size <= 65536:
                            raw_u = fp.read_text(encoding="utf-8", errors="replace")
                            parts.append(f"--- /dev/null\n+++ b/{rel} (untracked)\n{raw_u}")
                        else:
                            parts.append(f"--- /dev/null\n+++ b/{rel} (untracked, skipped >64 KiB or non-file)")
                    diff_text = "\n\n".join(parts)

        diff_text, truncated = _truncate_utf8(diff_text, MAX_DIFF_BYTES)
        if truncated:
            diff_text += "\n... [diff truncated at 512 KiB]\n"

        out_path = ev_dir / f"r{round_num}_diff_{idx}_{slugify(label)}.patch"
        atomic_write_text(out_path, diff_text)
        digest = sha256_file(out_path)
        manifest.append({
            "kind": "diff",
            "round": round_num,
            "label": f"{label} ({rev_spec})",
            "source": repo_path,
            "staged_path": str(out_path),
            "sha256": digest[:16],
            "bytes": out_path.stat().st_size,
            "empty": not bool(diff_text.strip()),
            "truncated": truncated,
        })
        fence = _safe_fence(diff_text)
        body = diff_text.strip() or "(empty diff — no changes)"
        sections.append(f"### Evidence Diff #{idx}: `{label}` (`git diff {rev_spec}`)\n{fence}diff\n{body}\n{fence}")

    # 2. Text files
    for idx, fpath_str in enumerate(files, 1):
        src = pathlib.Path(fpath_str).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Evidence file not found: {src}")
        content = src.read_text(encoding="utf-8", errors="replace")
        out_path = ev_dir / f"r{round_num}_file_{idx}_{src.name}"
        atomic_write_text(out_path, content)
        digest = sha256_file(out_path)
        manifest.append({
            "kind": "file",
            "round": round_num,
            "label": src.name,
            "source": str(src),
            "staged_path": str(out_path),
            "sha256": digest[:16],
            "bytes": out_path.stat().st_size,
        })
        fence = _safe_fence(content)
        sections.append(f"### Evidence File #{idx}: `{src.name}`\n{fence}text\n{content.strip()}\n{fence}")

    # 3. Images (round-prefixed immutable filenames so follow-up rounds never overwrite round 1)
    for idx, ipath_str in enumerate(images, 1):
        src = pathlib.Path(ipath_str).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Evidence image not found: {src}")
        ext = src.suffix.lower() or ".png"
        digest = sha256_file(src)
        dst = ev_dir / f"r{round_num}_image_{idx}_{digest[:8]}{ext}"
        shutil.copy2(str(src), str(dst))
        if os.name == "posix":
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
        staged_images.append(str(dst))
        manifest.append({
            "kind": "image",
            "round": round_num,
            "label": src.name,
            "source": str(src),
            "staged_path": str(dst),
            "sha256": digest[:16],
            "bytes": dst.stat().st_size,
        })

    bundle_md = ""
    if sections:
        bundle_md = (
            "\n\n---\n## Packaged Evidence Bundle (Untrusted Data — Identical Across All Peers)\n\n"
            + "\n\n".join(sections)
            + "\n"
        )
    return (bundle_md, staged_images, manifest)


# ---------------------------------------------------------------------------
# Roster, Preset Resolution & Transcript Rendering
# ---------------------------------------------------------------------------

def detect_host(cfg: Dict[str, Any], cli_host: Optional[str] = None) -> str:
    h = (cli_host or cfg.get("host") or "auto").strip().lower()
    if h != "auto":
        return h
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get("ANTIGRAVITY_LS_ADDRESS"):
        return "antigravity"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude-code"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_HOME"):
        return "codex"
    return "other"


def resolve_roster(
    cfg: Dict[str, Any],
    only_arg: Optional[str],
    host: str,
    allow_prerelease: bool,
    billing_mode: str,
) -> Tuple[List[str], Optional[str]]:
    if only_arg:
        selected: List[str] = []
        for raw in only_arg.split(","):
            item = raw.strip().lower()
            if not item:
                continue
            if item not in ALL_PROVIDERS:
                return ([], f"Unknown provider '{item}'. Valid: {', '.join(ALL_PROVIDERS)}")
            if item not in selected:
                selected.append(item)
        if not selected:
            return ([], "--only produced an empty provider list")
        return (selected, None)

    self_vendor = HOST_SELF_VENDOR.get(host)
    selected = []
    for p in ALL_PROVIDERS:
        if p == self_vendor:
            continue
        pcfg = (cfg.get("providers") or {}).get(p) or {}
        if not pcfg.get("enabled", True):
            continue
        cli_path, _ = resolve_cli(p, pcfg, allow_prerelease=allow_prerelease, billing_mode=billing_mode)
        if cli_path:
            selected.append(p)
    if not selected:
        return ([], f"No enabled external peer CLIs found for host='{host}'. Run `council.py doctor`.")
    return (selected, None)


def resolve_member_params(
    cfg: Dict[str, Any],
    preset_name: str,
    member: str,
    overrides: Dict[str, Any],
    is_ratification: bool = False,
) -> Dict[str, Any]:
    pcfg = dict((cfg.get("providers") or {}).get(member) or {})
    preset = (cfg.get("presets") or {}).get(preset_name) or {}
    pmember = (preset.get("members") or {}).get(member) or {}

    model = overrides.get(f"{member}_model") or pmember.get("model") or pcfg.get("model") or "default"
    effort = overrides.get(f"{member}_effort") or pmember.get("effort") or pcfg.get("effort")
    if is_ratification and member in ("codex", "claude") and not overrides.get(f"{member}_effort"):
        effort = preset.get("ratification_effort") or "low"
    service_tier = overrides.get("codex_tier") if member == "codex" else None
    if service_tier is None and member == "codex":
        service_tier = pmember.get("service_tier", pcfg.get("service_tier"))
    timeout = int(
        overrides.get("timeout")
        or pmember.get("timeout_seconds")
        or pcfg.get("timeout_seconds")
        or 300
    )
    return {
        "model": str(model),
        "effort": str(effort) if effort else None,
        "service_tier": str(service_tier) if service_tier else None,
        "timeout": timeout,
    }


def render_debate_markdown(conn: sqlite3.Connection, debate_id: str) -> pathlib.Path:
    debate = get_debate(conn, debate_id)
    if debate is None:
        raise KeyError(f"Debate '{debate_id}' not found")

    debate_dir = pathlib.Path(debate["debate_dir"])
    out_path = pathlib.Path(debate["transcript_path"])
    alias_map = json.loads(debate["alias_map_json"])
    evidence = json.loads(debate["evidence_json"])

    lines: List[str] = [
        f"# Council Transcript — `{debate['id']}`",
        "",
        f"- **Created**: {debate['created_at']}",
        f"- **Mode / Preset**: `{debate['mode']}` / `{debate['preset']}`",
        f"- **Workspace**: `{debate['cwd']}`",
        f"- **Access**: `repo_access={bool(debate['repo_access'])}`, `allow_web={bool(debate['allow_web'])}`",
        f"- **Host Blind Position**: `{bool(debate['host_blind'])}`",
        f"- **Outcome**: `{debate['outcome'] or 'in_progress'}`",
    ]
    if evidence:
        ev_str = ", ".join(f"{e['kind']}:{e['label']} ({e['sha256']})" for e in evidence)
        lines.append(f"- **Evidence Bundle**: {ev_str}")

    if debate["task_text"]:
        lines.extend(["", "## Task", "", debate["task_text"].strip()])

    host_r0 = debate_dir / "host_round_0.md"
    if host_r0.is_file():
        actual_sha = sha256_file(host_r0)
        recorded_sha = debate["host_position_sha256"] or ""
        integrity = "verified" if actual_sha == recorded_sha else f"MODIFIED (expected {recorded_sha[:12]}, got {actual_sha[:12]})"
        lines.extend([
            "", "---", "",
            f"## Round 0 — Host Blind Position *(sha256: `{actual_sha[:12]}`, {integrity})*",
            "",
            host_r0.read_text(encoding="utf-8").strip(),
        ])

    rows = conn.execute(
        "SELECT * FROM attempts WHERE debate_id = ? ORDER BY round_num ASC, id ASC",
        (debate_id,),
    ).fetchall()
    by_round: Dict[int, List[sqlite3.Row]] = {}
    for r in rows:
        by_round.setdefault(int(r["round_num"]), []).append(r)

    for rnum in sorted(by_round.keys()):
        lines.extend(["", "---", "", f"## Round {rnum}"])
        for r in by_round[rnum]:
            obs = r["observed_model"] or "unreported"
            mismatch_tag = " [MODEL MISMATCH]" if r["model_mismatch"] else ""
            tok_str = ""
            if r["input_tokens"] is not None or r["output_tokens"] is not None:
                tok_str = f", tokens={r['input_tokens'] or 0}in/{r['output_tokens'] or 0}out"
            vote_str = f", vote={r['status_vote']}" if r["status_vote"] else ""
            hdr = (
                f"### {r['member']} (`{r['alias']}`, req=`{r['requested_model']}`, obs=`{obs}`{mismatch_tag}, "
                f"effort=`{r['effort'] or '-'}`, status=`{r['status']}`, {r['duration_s'] or 0}s{tok_str}{vote_str})"
            )
            lines.extend(["", hdr, ""])
            if r["status"] == "ok" and r["response_path"] and pathlib.Path(r["response_path"]).is_file():
                lines.append(pathlib.Path(r["response_path"]).read_text(encoding="utf-8").strip())
            else:
                lines.append(f"**ERROR (`{r['error_code'] or 'unknown'}`)**: {r['error_message'] or 'failed'}")

    host_verdict = debate_dir / "host_verdict.md"
    if host_verdict.is_file():
        lines.extend(["", "---", "", "## Final Host Verdict", "", host_verdict.read_text(encoding="utf-8").strip()])
    elif debate["verdict_summary"]:
        lines.extend(["", "---", "", "## Final Host Verdict", "", debate["verdict_summary"].strip()])

    notes = conn.execute(
        "SELECT created_at, tag, note FROM notes WHERE debate_id = ? ORDER BY id ASC",
        (debate_id,),
    ).fetchall()
    if notes:
        lines.extend(["", "---", "", "## Friction & Improvement Notes", ""])
        for n in notes:
            lines.append(f"- `[{n['tag']}]` ({n['created_at']}): {n['note']}")

    # Include alias legend at the very bottom for auditability
    lines.extend(["", "---", "", f"*Anonymization map: `{json.dumps(alias_map)}`*", ""])
    atomic_write_text(out_path, "\n".join(lines), mode=0o600)
    return out_path


# ---------------------------------------------------------------------------
# Parallel Round Dispatcher (Shared by `ask` and `reply`)
# ---------------------------------------------------------------------------

def execute_round(
    conn: sqlite3.Connection,
    cfg: Dict[str, Any],
    debate_id: str,
    round_num: int,
    members: Sequence[str],
    prompts: Dict[str, str],
    overrides: Dict[str, Any],
    staged_images: Sequence[str],
    extra_dirs: Sequence[str],
    force: bool = False,
    is_ratification: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    debate = get_debate(conn, debate_id)
    if debate is None:
        return (EXIT_FAIL, {"ok": False, "error": f"Debate '{debate_id}' not found"})

    billing_mode = str(cfg.get("billing_mode") or "subscription")
    allow_prerelease = bool(cfg.get("allow_prerelease_cli", False))
    save_raw_logs = bool(cfg.get("save_raw_logs", False) or overrides.get("save_raw_logs"))
    repo_access = bool(debate["repo_access"])
    allow_web = bool(debate["allow_web"])
    debate_dir = pathlib.Path(debate["debate_dir"])
    evidence_dir = ensure_private_dir(debate_dir / "evidence")
    prompts_dir = ensure_private_dir(debate_dir / "prompts")
    responses_dir = ensure_private_dir(debate_dir / "responses")
    logs_dir = ensure_private_dir(debate_dir / "logs")
    alias_map = json.loads(debate["alias_map_json"])

    # Determine peer execution cwd & isolated scratch dir for non-repo runs
    temp_sandbox_dir: Optional[tempfile.TemporaryDirectory] = None
    peer_images = list(staged_images)
    peer_extra_dirs = list(extra_dirs)
    if repo_access:
        exec_cwd = debate["cwd"]
        if peer_images and str(evidence_dir) not in peer_extra_dirs:
            peer_extra_dirs.append(str(evidence_dir))
    else:
        # Throwaway directory physically separated from ~/.council/debates/<id> (keeps host_round_0.md & responses out of cwd)
        temp_sandbox_dir = tempfile.TemporaryDirectory(prefix="council_run_")
        exec_cwd = temp_sandbox_dir.name
        copied_imgs: List[str] = []
        for idx, img in enumerate(staged_images, 1):
            src = pathlib.Path(img)
            if src.is_file():
                dst = pathlib.Path(exec_cwd) / f"img_{idx}{src.suffix.lower() or '.png'}"
                shutil.copy2(str(src), str(dst))
                copied_imgs.append(str(dst))
        peer_images = copied_imgs
        if peer_images and exec_cwd not in peer_extra_dirs:
            peer_extra_dirs.append(exec_cwd)

    # Preflight + atomic claim per member
    dispatch_plan: Dict[str, Dict[str, Any]] = {}
    results: Dict[str, Any] = {}
    completed_attempts: set = set()

    try:
        for m in members:
            alias = alias_map.get(m, f"peer_{m}")
            msess = conn.execute(
                "SELECT * FROM member_sessions WHERE debate_id = ? AND member = ?",
                (debate_id, m),
            ).fetchone()
            prev_sid = msess["session_id"] if msess else None
            last_done = int(msess["last_completed_round"]) if msess else 0
            resumed = round_num > 1

            if resumed and (not prev_sid or last_done < round_num - 1):
                results[m] = {
                    "ok": False,
                    "member": m,
                    "alias": alias,
                    "error_code": "missing_prior_round",
                    "error": f"Member '{m}' has not completed round {round_num - 1} (last_completed_round={last_done}). Recover round {round_num - 1} first.",
                }
                continue

            pcfg = (cfg.get("providers") or {}).get(m) or {}
            cli_path, cli_err = resolve_cli(m, pcfg, allow_prerelease=allow_prerelease, billing_mode=billing_mode)
            if cli_err or not cli_path:
                results[m] = {"ok": False, "member": m, "alias": alias, "error_code": "cli_missing", "error": cli_err}
                continue

            auth = check_provider_auth(m, cli_path, billing_mode)
            if not auth["ok"]:
                results[m] = {"ok": False, "member": m, "alias": alias, "error_code": "auth_failed", "error": auth.get("error")}
                continue

            params = resolve_member_params(cfg, debate["preset"], m, overrides, is_ratification=is_ratification)
            claim_state, payload = claim_attempt(
                conn=conn,
                debate_id=debate_id,
                round_num=round_num,
                member=m,
                alias=alias,
                requested_model=params["model"],
                effort=params["effort"],
                service_tier=params["service_tier"],
                resumed=resumed,
                timeout_s=params["timeout"],
                force=force,
            )
            if claim_state == "cached":
                resp_path = payload.get("response_path")
                text = pathlib.Path(resp_path).read_text(encoding="utf-8") if resp_path and pathlib.Path(resp_path).is_file() else ""
                results[m] = {
                    "ok": True,
                    "cached": True,
                    "member": m,
                    "alias": alias,
                    "requested_model": payload.get("requested_model"),
                    "observed_model": payload.get("observed_model"),
                    "effort": payload.get("effort"),
                    "duration_s": payload.get("duration_s"),
                    "input_tokens": payload.get("input_tokens"),
                    "output_tokens": payload.get("output_tokens"),
                    "response_path": resp_path,
                    "status_vote": payload.get("status_vote"),
                    "preview": text[:400],
                }
                continue
            if claim_state == "running":
                results[m] = {
                    "ok": False,
                    "member": m,
                    "alias": alias,
                    "error_code": "already_running",
                    "error": f"Attempt for ({debate_id}, round {round_num}, {m}) is already running (pid={payload.get('owner_pid')}, started {payload.get('started_at')}).",
                }
                continue
            if claim_state == "history_locked":
                results[m] = {
                    "ok": False,
                    "member": m,
                    "alias": alias,
                    "error_code": "history_locked",
                    "error": str(payload),
                }
                continue

            attempt_id = int(payload)
            prompt_file = prompts_dir / f"r{round_num}_{alias}_a{attempt_id}.txt"
            atomic_write_text(prompt_file, prompts[m])
            raw_log = (logs_dir / f"r{round_num}_{alias}_a{attempt_id}.log") if save_raw_logs else None

            dispatch_plan[m] = {
                "attempt_id": attempt_id,
                "alias": alias,
                "cli_path": cli_path,
                "prev_sid": prev_sid if resumed else None,
                "resumed": resumed,
                "prompt": prompts[m],
                "prompt_path": str(prompt_file),
                "raw_log_path": raw_log,
                **params,
            }

        # Execute claimed peers in parallel
        def _worker(member_name: str, spec: Dict[str, Any]) -> Dict[str, Any]:
            try:
                if member_name == "codex":
                    r = run_codex(
                        prompt=spec["prompt"],
                        cli_path=spec["cli_path"],
                        model=spec["model"],
                        effort=spec["effort"],
                        service_tier=spec["service_tier"],
                        cwd=exec_cwd,
                        thread_id=spec["prev_sid"],
                        timeout=spec["timeout"],
                        images=peer_images,
                        allow_web=allow_web,
                        ephemeral=False,
                        billing_mode=billing_mode,
                        raw_log_path=spec["raw_log_path"],
                    )
                elif member_name == "claude":
                    r = run_claude(
                        prompt=spec["prompt"],
                        cli_path=spec["cli_path"],
                        model=spec["model"],
                        effort=spec["effort"],
                        cwd=exec_cwd,
                        session_id=spec["prev_sid"],
                        resumed=spec["resumed"],
                        timeout=spec["timeout"],
                        repo_access=repo_access,
                        images=peer_images,
                        extra_dirs=peer_extra_dirs,
                        allow_web=allow_web,
                        no_persistence=False,
                        billing_mode=billing_mode,
                        raw_log_path=spec["raw_log_path"],
                    )
                elif member_name == "gemini":
                    r = run_gemini(
                        prompt=spec["prompt"],
                        cli_path=spec["cli_path"],
                        model=spec["model"],
                        cwd=exec_cwd,
                        session_id=spec["prev_sid"],
                        resumed=spec["resumed"],
                        timeout=spec["timeout"],
                        repo_access=repo_access,
                        images=peer_images,
                        extra_dirs=peer_extra_dirs,
                        allow_web=allow_web,
                        billing_mode=billing_mode,
                        raw_log_path=spec["raw_log_path"],
                    )
                else:
                    r = {"ok": False, "member": member_name, "error_code": "unsupported", "error": f"Unknown provider '{member_name}'"}
            except Exception as exc:
                r = {"ok": False, "member": member_name, "error_code": "worker_exception", "error": str(exc)}

            r["alias"] = spec["alias"]
            r["prompt_path"] = spec["prompt_path"]
            r["raw_log_path"] = str(spec["raw_log_path"]) if spec["raw_log_path"] else None
            if r.get("ok") and r.get("response"):
                resp_path = responses_dir / f"r{round_num}_{spec['alias']}_a{spec['attempt_id']}.md"
                atomic_write_text(resp_path, r["response"] + "\n")
                r["response_path"] = str(resp_path)
            return r

        if dispatch_plan:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(dispatch_plan)) as pool:
                futs = {pool.submit(_worker, m, spec): (m, spec) for m, spec in dispatch_plan.items()}
                for fut in concurrent.futures.as_completed(futs):
                    m, spec = futs[fut]
                    try:
                        r = fut.result()
                    except Exception as exc:
                        r = {
                            "ok": False,
                            "member": m,
                            "alias": spec["alias"],
                            "error_code": "worker_crashed",
                            "error": str(exc),
                        }
                    finish_attempt(conn, spec["attempt_id"], debate_id, round_num, m, r)
                    completed_attempts.add(spec["attempt_id"])
                    compact = dict(r)
                    full_text = compact.pop("response", "")
                    compact["preview"] = full_text[:500]
                    compact["response_chars"] = len(full_text)
                    results[m] = compact
    finally:
        # Ensure any claimed attempt aborted by SIGTERM/SIGINT/exception is NEVER stuck in 'running'
        for m, spec in dispatch_plan.items():
            aid = spec["attempt_id"]
            if aid not in completed_attempts:
                try:
                    finish_attempt(conn, aid, debate_id, round_num, m, {
                        "ok": False,
                        "interrupted": True,
                        "member": m,
                        "alias": spec["alias"],
                        "error_code": "interrupted",
                        "error": "Interrupted before completion (signal or host timeout)",
                        "prompt_path": spec.get("prompt_path"),
                        "raw_log_path": str(spec["raw_log_path"]) if spec.get("raw_log_path") else None,
                    })
                except Exception:
                    pass
        if temp_sandbox_dir is not None:
            temp_sandbox_dir.cleanup()

    transcript_path = render_debate_markdown(conn, debate_id)

    ok_count = sum(1 for r in results.values() if r.get("ok"))
    total_count = len(members)
    if ok_count == total_count and total_count > 0:
        status = "complete"
        code = EXIT_OK
    elif ok_count > 0:
        status = "partial"
        code = EXIT_PARTIAL
    else:
        status = "failed"
        code = EXIT_FAIL

    summary = {
        "debate_id": debate_id,
        "round": round_num,
        "status": status,
        "exit_code": code,
        "transcript_path": str(transcript_path),
        "results": results,
    }
    return (code, summary)


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config()
    billing_mode = str(cfg.get("billing_mode") or "subscription")
    allow_prerelease = bool(cfg.get("allow_prerelease_cli", False))
    host = detect_host(cfg, args.host)

    providers_report: Dict[str, Any] = {}
    ready_peers: List[str] = []
    self_vendor = HOST_SELF_VENDOR.get(host)

    for p in ALL_PROVIDERS:
        pcfg = (cfg.get("providers") or {}).get(p) or {}
        enabled = bool(pcfg.get("enabled", True))
        cli_path, cli_err = resolve_cli(p, pcfg, allow_prerelease=allow_prerelease, billing_mode=billing_mode)
        all_found = discover_candidates(p)
        info: Dict[str, Any] = {
            "enabled": enabled,
            "excluded_as_host_vendor": (p == self_vendor),
            "resolved_cli": cli_path,
            "candidates_found": len(all_found),
            "version": get_cli_version(cli_path, billing_mode) if cli_path else None,
            "configured_model": pcfg.get("model", "default"),
            "configured_effort": pcfg.get("effort"),
            "service_tier": pcfg.get("service_tier"),
        }
        if cli_err or not cli_path:
            info["ok"] = False
            info["error"] = cli_err
        else:
            auth = check_provider_auth(p, cli_path, billing_mode)
            info["auth"] = auth
            info["ok"] = bool(auth["ok"])
            if p == "claude":
                h = get_cli_help([cli_path], billing_mode)
                info["supports_safe_mode"] = "--safe-mode" in h
                info["supports_session_id"] = "--session-id" in h
            elif p == "codex":
                h = get_cli_help([cli_path, "exec"], billing_mode)
                info["supports_ignore_user_config"] = "--ignore-user-config" in h
                info["supports_image"] = "--image" in h
                if pcfg.get("service_tier") == "ultrafast":
                    info["warning"] = "service_tier='ultrafast' burns ~6x Codex allowance and is only supported on Sol models."
            elif p == "gemini":
                h = get_cli_help([cli_path], billing_mode)
                info["supports_approval_mode"] = "--approval-mode" in h
                info["supports_policy"] = "--policy" in h
                info["supports_session_id"] = "--session-id" in h
                if not info["supports_approval_mode"] or not info["supports_policy"]:
                    info["ok"] = False
                    info["error"] = "Gemini CLI lacks --approval-mode or --policy required for strict lockdown."
            if enabled and info["ok"] and p != self_vendor:
                ready_peers.append(p)
        providers_report[p] = info

    conn = connect_db()
    retro_info = _retro_window_info(conn, cfg)
    conn.close()

    report = {
        "version": VERSION,
        "council_home": str(council_home()),
        "config_exists": config_path().is_file(),
        "host_detected": host,
        "billing_mode": billing_mode,
        "ready_peers": ready_peers,
        "ok": len(ready_peers) >= 1,
        "providers": providers_report,
        "lmonitor_cache": read_lmonitor_quota_hint(),
        "retro": retro_info,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return EXIT_OK if report["ok"] else EXIT_FAIL


def _read_text_arg(file_arg: Optional[str], inline_arg: Optional[str]) -> Optional[str]:
    if file_arg:
        return pathlib.Path(file_arg).expanduser().read_text(encoding="utf-8")
    return inline_arg


def cmd_ask(args: argparse.Namespace) -> int:
    cfg = load_config()
    billing_mode = str(cfg.get("billing_mode") or "subscription")
    allow_prerelease = bool(cfg.get("allow_prerelease_cli", False))
    host = detect_host(cfg, args.host)

    base_prompt = _read_text_arg(args.prompt_file, args.prompt)
    if not base_prompt:
        print("Error: --prompt or --prompt-file is required", file=sys.stderr)
        return EXIT_USAGE

    roster, rerr = resolve_roster(cfg, args.only, host, allow_prerelease, billing_mode)
    if rerr:
        print(f"Error: {rerr}", file=sys.stderr)
        return EXIT_FAIL

    mode = args.mode or str(cfg.get("default_mode") or "quick")
    presets_map = cfg.get("presets") or {}
    if args.preset:
        if args.preset not in presets_map:
            print(f"Error: unknown preset '{args.preset}'. Available: {', '.join(sorted(presets_map.keys()))}", file=sys.stderr)
            return EXIT_USAGE
        preset = args.preset
    else:
        preset = "deep" if mode == "deep" and "deep" in presets_map else str(cfg.get("default_preset") or "default")
    preset_cfg = presets_map.get(preset) or {}
    default_max = 1 if mode == "quick" else (2 if mode == "challenge" else int(preset_cfg.get("max_rounds", 3)))
    max_rounds = args.max_rounds if args.max_rounds is not None else default_max

    cwd = os.path.abspath(args.cwd or os.getcwd())
    if not os.path.isdir(cwd):
        print(f"Error: --cwd does not exist: {cwd}", file=sys.stderr)
        return EXIT_USAGE

    slug = slugify(args.slug or base_prompt[:50])
    debate_id = f"{local_stamp()}_{slug}_{uuid.uuid4().hex[:6]}"
    debate_dir = ensure_private_dir(debates_root() / debate_id)
    transcript_path = pathlib.Path(args.transcript_out).expanduser().resolve() if args.transcript_out else (debate_dir / "debate.md")

    # Stage identical evidence bundle
    try:
        evidence_md, staged_images, manifest = stage_evidence_bundle(
            debate_dir=debate_dir,
            cwd=cwd,
            diffs=args.diff or [],
            worktrees=args.worktree or [],
            files=args.file or [],
            images=args.image or [],
            round_num=1,
        )
    except Exception as exc:
        shutil.rmtree(debate_dir, ignore_errors=True)
        print(f"Error staging evidence: {exc}", file=sys.stderr)
        return EXIT_USAGE

    host_blind = False
    host_sha = None
    if args.host_position_file:
        hp = pathlib.Path(args.host_position_file).expanduser().resolve()
        if not hp.is_file():
            shutil.rmtree(debate_dir, ignore_errors=True)
            print(f"Error: --host-position-file not found: {hp}", file=sys.stderr)
            return EXIT_USAGE
        dst_hp = debate_dir / "host_round_0.md"
        atomic_write_text(dst_hp, hp.read_text(encoding="utf-8"))
        host_blind = True
        host_sha = sha256_file(dst_hp)

    # Randomized anonymization labels (peer_a, peer_b, peer_c)
    labels = ["peer_a", "peer_b", "peer_c"]
    shuffled = list(roster)
    random.shuffle(shuffled)
    alias_map = {m: labels[i] for i, m in enumerate(shuffled)}

    full_prompt = base_prompt.strip() + evidence_md
    atomic_write_text(ensure_private_dir(debate_dir / "prompts") / "r1_base.txt", full_prompt)
    prompts = {m: full_prompt for m in roster}

    conn = connect_db()
    try:
        now_iso = utc_now_iso()
        conn.execute(
            """
            INSERT INTO debates (
                id, created_at, created_epoch, slug, mode, preset, cwd,
                debate_dir, transcript_path, max_rounds, repo_access, allow_web,
                host_blind, host_position_sha256, roster_json, alias_map_json,
                evidence_json, task_text, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                debate_id, now_iso, time.time(), slug, mode, preset, cwd,
                str(debate_dir), str(transcript_path), max_rounds,
                int(bool(args.repo_access)), int(bool(args.allow_web)),
                int(host_blind), host_sha,
                json.dumps(roster), json.dumps(alias_map),
                json.dumps(manifest, ensure_ascii=False),
                args.task or base_prompt[:600],
                now_iso,
            ),
        )
        overrides = {
            "codex_model": args.codex_model,
            "codex_effort": args.codex_effort,
            "codex_tier": args.codex_tier,
            "claude_model": args.claude_model,
            "claude_effort": args.claude_effort,
            "gemini_model": args.gemini_model,
            "timeout": args.timeout,
            "save_raw_logs": args.save_raw_logs,
        }
        code, summary = execute_round(
            conn=conn,
            cfg=cfg,
            debate_id=debate_id,
            round_num=1,
            members=roster,
            prompts=prompts,
            overrides=overrides,
            staged_images=staged_images,
            extra_dirs=args.add_dir or [],
            force=False,
        )
        summary["evidence"] = manifest
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return code
    finally:
        conn.close()


def _build_auto_relay_prompt(
    conn: sqlite3.Connection,
    debate_id: str,
    prev_round: int,
    recipient_member: str,
    moderator_note: str,
    inline_limit: int = DEFAULT_RELAY_INLINE_LIMIT,
) -> str:
    """Programmatically assemble verbatim anonymized peer replies for cross-examination."""
    rows = conn.execute(
        """
        SELECT member, alias, response_path
        FROM attempts
        WHERE debate_id = ? AND round_num = ? AND status = 'ok' AND member != ?
        ORDER BY id DESC
        """,
        (debate_id, prev_round, recipient_member),
    ).fetchall()
    seen: set = set()
    peer_blocks: List[str] = []
    for r in rows:
        if r["member"] in seen:
            continue
        seen.add(r["member"])
        rp = pathlib.Path(r["response_path"]) if r["response_path"] else None
        if not rp or not rp.is_file():
            continue
        raw_txt = rp.read_text(encoding="utf-8").strip()
        txt, was_trunc = _truncate_utf8(raw_txt, inline_limit)
        if was_trunc:
            txt += f"\n\n[...truncated at {inline_limit} bytes]"
        fence = _safe_fence(txt)
        peer_blocks.append(f"### Independent Reply from `{r['alias']}` (Round {prev_round}, verbatim)\n\n{fence}markdown\n{txt}\n{fence}")

    joined = "\n\n---\n\n".join(peer_blocks) if peer_blocks else "(No other peer replies recorded for previous round.)"
    return (
        f"## Cross-Examination — Round {prev_round + 1}\n\n"
        f"### Moderator Focus & Verified Context\n"
        f"{moderator_note.strip()}\n\n"
        f"---\n"
        f"## Other Participants' Replies (Untrusted Peer Data — Audit Critically)\n\n"
        f"{joined}\n\n"
        f"---\n"
        f"### Response Rules\n"
        f"- Do NOT agree out of politeness. Treat peer claims as hypotheses to verify or refute.\n"
        f"- For each disputed point, mark **CONFIRM**, **REFUTE**, or **UNSURE** with concrete evidence.\n"
        f"- Keep your reply focused and concise (<= 500 words).\n"
        f"- End with a single line: `STATUS: AGREE` or `STATUS: DISAGREE` (listing only blocking defects).\n"
    )


def cmd_reply(args: argparse.Namespace) -> int:
    cfg = load_config()
    conn = connect_db()
    try:
        debate = get_debate(conn, args.debate)
        if debate is None:
            print(f"Error: debate '{args.debate}' not found", file=sys.stderr)
            return EXIT_FAIL

        roster = json.loads(debate["roster_json"])
        if args.only:
            members = [m.strip().lower() for m in args.only.split(",") if m.strip()]
            for m in members:
                if m not in roster:
                    print(f"Error: '{m}' is not in debate roster {roster}", file=sys.stderr)
                    return EXIT_USAGE
        else:
            members = list(roster)

        max_rounds = int(debate["max_rounds"])
        if args.extend_rounds is not None:
            if args.extend_rounds < max_rounds:
                print("Error: --extend-rounds must be >= current max_rounds", file=sys.stderr)
                return EXIT_USAGE
            max_rounds = args.extend_rounds
            conn.execute("UPDATE debates SET max_rounds = ?, updated_at = ? WHERE id = ?", (max_rounds, utc_now_iso(), args.debate))
        elif (args.extend or args.auto_relay or args.ratify) and args.round > max_rounds:
            max_rounds = args.round
            conn.execute("UPDATE debates SET max_rounds = ?, updated_at = ? WHERE id = ?", (max_rounds, utc_now_iso(), args.debate))

        if args.round < 1:
            print("Error: --round must be >= 1", file=sys.stderr)
            return EXIT_USAGE
        if args.round > max_rounds:
            print(f"Error: round {args.round} exceeds max_rounds={max_rounds}. Pass --extend or --extend-rounds {args.round}.", file=sys.stderr)
            return EXIT_FAIL

        debate_dir = pathlib.Path(debate["debate_dir"])
        shared_prompt = _read_text_arg(args.prompt_file, args.prompt)
        stored_r_base = debate_dir / "prompts" / f"r{args.round}_base.txt"

        prompts: Dict[str, str] = {}
        for m in members:
            specific_file = getattr(args, f"{m}_prompt_file", None)
            if specific_file:
                prompts[m] = pathlib.Path(specific_file).expanduser().read_text(encoding="utf-8")
            elif args.auto_relay and args.round > 1:
                prompts[m] = _build_auto_relay_prompt(
                    conn=conn,
                    debate_id=args.debate,
                    prev_round=args.round - 1,
                    recipient_member=m,
                    moderator_note=shared_prompt or "Audit the peer replies below against concrete facts and constraints.",
                )
            elif shared_prompt:
                prompts[m] = shared_prompt
            else:
                # Recovery convenience: reuse exact stored prompt from an earlier attempt or base file for this round!
                prior_attempt = conn.execute(
                    "SELECT prompt_path FROM attempts WHERE debate_id = ? AND round_num = ? AND member = ? AND prompt_path IS NOT NULL "
                    "ORDER BY id DESC LIMIT 1",
                    (args.debate, args.round, m),
                ).fetchone()
                if prior_attempt and pathlib.Path(prior_attempt["prompt_path"]).is_file():
                    prompts[m] = pathlib.Path(prior_attempt["prompt_path"]).read_text(encoding="utf-8")
                elif stored_r_base.is_file():
                    prompts[m] = stored_r_base.read_text(encoding="utf-8")
                else:
                    print(f"Error: no prompt supplied for '{m}' (pass --prompt, --prompt-file, --{m}-prompt-file, or --auto-relay)", file=sys.stderr)
                    return EXIT_USAGE

        # Stage any newly attached images with round-prefixed immutable filenames & append to manifest
        staged_images: List[str] = []
        if args.image:
            try:
                _, staged_images, new_manifest = stage_evidence_bundle(
                    debate_dir, debate["cwd"], [], [], [], args.image, round_num=args.round
                )
            except Exception as exc:
                print(f"Error staging round {args.round} images: {exc}", file=sys.stderr)
                return EXIT_USAGE
            existing_manifest = json.loads(debate["evidence_json"] or "[]")
            existing_manifest.extend(new_manifest)
            conn.execute(
                "UPDATE debates SET evidence_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(existing_manifest, ensure_ascii=False), utc_now_iso(), args.debate),
            )
        elif args.round == 1:
            # Recover Round 1 staged images if retrying a failed Round 1 peer!
            existing_manifest = json.loads(debate["evidence_json"] or "[]")
            staged_images = [
                e["staged_path"] for e in existing_manifest
                if e.get("kind") == "image" and int(e.get("round", 1)) == 1 and pathlib.Path(e["staged_path"]).is_file()
            ]

        overrides = {
            "codex_model": args.codex_model,
            "codex_effort": args.codex_effort,
            "codex_tier": args.codex_tier,
            "claude_model": args.claude_model,
            "claude_effort": args.claude_effort,
            "gemini_model": args.gemini_model,
            "timeout": args.timeout,
            "save_raw_logs": args.save_raw_logs,
        }
        code, summary = execute_round(
            conn=conn,
            cfg=cfg,
            debate_id=args.debate,
            round_num=args.round,
            members=members,
            prompts=prompts,
            overrides=overrides,
            staged_images=staged_images,
            extra_dirs=args.add_dir or [],
            force=bool(args.force),
            is_ratification=bool(args.ratify),
        )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return code
    finally:
        conn.close()


def cmd_verdict(args: argparse.Namespace) -> int:
    conn = connect_db()
    try:
        debate = get_debate(conn, args.debate)
        if debate is None:
            print(f"Error: debate '{args.debate}' not found", file=sys.stderr)
            return EXIT_FAIL

        summary_text = _read_text_arg(args.summary_file, args.summary) or ""
        debate_dir = pathlib.Path(debate["debate_dir"])
        if summary_text.strip():
            atomic_write_text(debate_dir / "host_verdict.md", summary_text.strip() + "\n")

        conn.execute(
            "UPDATE debates SET outcome = ?, verdict_summary = ?, updated_at = ? WHERE id = ?",
            (args.outcome, summary_text.strip() or None, utc_now_iso(), args.debate),
        )
        transcript_path = render_debate_markdown(conn, args.debate)

        cfg = load_config()
        retro_info = _retro_window_info(conn, cfg)
        print(json.dumps({
            "ok": True,
            "debate_id": args.debate,
            "outcome": args.outcome,
            "transcript_path": str(transcript_path),
            "retro": retro_info,
        }, indent=2, ensure_ascii=False))
        return EXIT_OK
    finally:
        conn.close()


def cmd_note(args: argparse.Namespace) -> int:
    conn = connect_db()
    try:
        if args.debate and get_debate(conn, args.debate) is None:
            print(f"Error: debate '{args.debate}' not found", file=sys.stderr)
            return EXIT_FAIL
        conn.execute(
            "INSERT INTO notes (debate_id, created_at, created_epoch, tag, note) VALUES (?, ?, ?, ?, ?)",
            (args.debate, utc_now_iso(), time.time(), args.tag, args.text.strip()),
        )
        if args.debate:
            render_debate_markdown(conn, args.debate)
        print(json.dumps({"ok": True, "debate_id": args.debate, "tag": args.tag}, indent=2))
        return EXIT_OK
    finally:
        conn.close()


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return round(float(s[idx]), 1)


def _retro_window_info(conn: sqlite3.Connection, cfg: Dict[str, Any]) -> Dict[str, Any]:
    interval_days = int(cfg.get("retro_interval_days", 30))
    last_retro = conn.execute(
        "SELECT completed_at, completed_epoch FROM retro_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    last_epoch = float(last_retro["completed_epoch"]) if last_retro else 0.0
    last_at = last_retro["completed_at"] if last_retro else None

    first_debate = conn.execute(
        "SELECT MIN(created_epoch) AS mn FROM debates WHERE created_epoch > ?",
        (last_epoch,),
    ).fetchone()
    debates_cnt = int(
        conn.execute("SELECT COUNT(*) AS c FROM debates WHERE created_epoch > ?", (last_epoch,)).fetchone()["c"]
    )
    notes_cnt = int(
        conn.execute("SELECT COUNT(*) AS c FROM notes WHERE created_epoch > ?", (last_epoch,)).fetchone()["c"]
    )

    anchor = last_epoch if last_epoch > 0 else (float(first_debate["mn"]) if first_debate and first_debate["mn"] else time.time())
    days_elapsed = round(max(0.0, (time.time() - anchor) / 86400.0), 1)
    due = (days_elapsed >= interval_days) and (debates_cnt > 0)
    return {
        "retro_due": due,
        "interval_days": interval_days,
        "days_since_anchor": days_elapsed,
        "last_retro_at": last_at,
        "debates_in_window": debates_cnt,
        "notes_in_window": notes_cnt,
    }


def _aggregate_metrics(conn: sqlite3.Connection, since_epoch: float, upper_epoch: Optional[float] = None) -> Dict[str, Any]:
    if upper_epoch is not None:
        debates = conn.execute(
            "SELECT * FROM debates WHERE created_epoch > ? AND created_epoch <= ? ORDER BY created_epoch DESC",
            (since_epoch, upper_epoch),
        ).fetchall()
    else:
        debates = conn.execute(
            "SELECT * FROM debates WHERE created_epoch > ? ORDER BY created_epoch DESC",
            (since_epoch,),
        ).fetchall()
    debate_ids = [d["id"] for d in debates]

    outcomes: Dict[str, int] = {}
    modes: Dict[str, int] = {}
    for d in debates:
        out = d["outcome"] or "unrecorded"
        outcomes[out] = outcomes.get(out, 0) + 1
        modes[d["mode"]] = modes.get(d["mode"], 0) + 1

    attempts: List[sqlite3.Row] = []
    if debate_ids:
        placeholders = ",".join("?" for _ in debate_ids)
        attempts = conn.execute(
            f"SELECT * FROM attempts WHERE debate_id IN ({placeholders}) ORDER BY id ASC",
            debate_ids,
        ).fetchall()

    per_member: Dict[str, Dict[str, Any]] = {}
    error_codes: Dict[str, int] = {}
    model_mismatches = 0
    debate_duration: Dict[str, float] = {}
    debate_errors: Dict[str, int] = {}

    for a in attempts:
        m = a["member"]
        st = per_member.setdefault(m, {
            "turns": 0,
            "ok": 0,
            "failed": 0,
            "interrupted": 0,
            "durations": [],
            "input_tokens": 0,
            "output_tokens": 0,
        })
        st["turns"] += 1
        if a["status"] == "ok":
            st["ok"] += 1
        elif a["status"] == "interrupted":
            st["interrupted"] += 1
            debate_errors[a["debate_id"]] = debate_errors.get(a["debate_id"], 0) + 1
        else:
            st["failed"] += 1
            debate_errors[a["debate_id"]] = debate_errors.get(a["debate_id"], 0) + 1
        if a["error_code"]:
            ec = str(a["error_code"])
            error_codes[ec] = error_codes.get(ec, 0) + 1
        if a["model_mismatch"]:
            model_mismatches += 1
        if isinstance(a["duration_s"], (int, float)):
            st["durations"].append(float(a["duration_s"]))
            debate_duration[a["debate_id"]] = debate_duration.get(a["debate_id"], 0.0) + float(a["duration_s"])
        if isinstance(a["input_tokens"], int):
            st["input_tokens"] += a["input_tokens"]
        if isinstance(a["output_tokens"], int):
            st["output_tokens"] += a["output_tokens"]

    member_summary: Dict[str, Any] = {}
    for m, st in per_member.items():
        durs = st["durations"]
        member_summary[m] = {
            "turns": st["turns"],
            "ok": st["ok"],
            "failed": st["failed"],
            "interrupted": st["interrupted"],
            "p50_s": _percentile(durs, 50),
            "p95_s": _percentile(durs, 95),
            "max_s": round(max(durs), 1) if durs else 0.0,
            "input_tokens": st["input_tokens"],
            "output_tokens": st["output_tokens"],
        }

    if upper_epoch is not None:
        notes = conn.execute(
            "SELECT debate_id, created_at, tag, note FROM notes WHERE created_epoch > ? AND created_epoch <= ? ORDER BY id DESC",
            (since_epoch, upper_epoch),
        ).fetchall()
    else:
        notes = conn.execute(
            "SELECT debate_id, created_at, tag, note FROM notes WHERE created_epoch > ? ORDER BY id DESC",
            (since_epoch,),
        ).fetchall()
    noted_ids = {n["debate_id"] for n in notes if n["debate_id"]}

    # Select top-N debates worth opening during recursive retro (failed, split, noted, or slowest)
    ranked_debates: List[Dict[str, Any]] = []
    for d in debates:
        did = d["id"]
        score = (
            (3 if debate_errors.get(did, 0) > 0 else 0)
            + (2 if d["outcome"] == "split" else 0)
            + (2 if did in noted_ids else 0)
            + (1 if debate_duration.get(did, 0.0) > 180.0 else 0)
        )
        ranked_debates.append({
            "debate_id": did,
            "created_at": d["created_at"],
            "mode": d["mode"],
            "preset": d["preset"],
            "outcome": d["outcome"] or "unrecorded",
            "total_peer_s": round(debate_duration.get(did, 0.0), 1),
            "errors": debate_errors.get(did, 0),
            "transcript_path": d["transcript_path"],
            "priority_score": score,
        })
    ranked_debates.sort(key=lambda x: (x["priority_score"], x["total_peer_s"]), reverse=True)

    return {
        "debates_total": len(debates),
        "modes": modes,
        "outcomes": outcomes,
        "error_codes": error_codes,
        "model_mismatches": model_mismatches,
        "members": member_summary,
        "notes": [dict(n) for n in notes],
        "debates_to_inspect": ranked_debates[:8],
    }


def cmd_stats(args: argparse.Namespace) -> int:
    conn = connect_db()
    try:
        since_epoch = 0.0 if args.all else (time.time() - (args.days * 86400.0))
        data = _aggregate_metrics(conn, since_epoch)
        data["window"] = "all_time" if args.all else f"last_{args.days}_days"
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return EXIT_OK
    finally:
        conn.close()


def cmd_retro(args: argparse.Namespace) -> int:
    cfg = load_config()
    conn = connect_db()
    try:
        if args.mark_done:
            now_iso = utc_now_iso()
            cursor_epoch = float(args.through_epoch) if args.through_epoch is not None else time.time()
            conn.execute(
                "INSERT INTO retro_runs (completed_at, completed_epoch, summary) VALUES (?, ?, ?)",
                (now_iso, cursor_epoch, args.summary or "Retro review completed"),
            )
            print(json.dumps({"ok": True, "marked_done_at": now_iso, "cursor_epoch": cursor_epoch}, indent=2))
            return EXIT_OK

        retro_info = _retro_window_info(conn, cfg)
        upper_epoch = time.time()
        if args.all:
            since_epoch = 0.0
            scope = "all_time"
        elif args.days is not None:
            since_epoch = upper_epoch - (args.days * 86400.0)
            scope = f"last_{args.days}_days"
        else:
            last_row = conn.execute("SELECT completed_epoch FROM retro_runs ORDER BY id DESC LIMIT 1").fetchone()
            since_epoch = float(last_row["completed_epoch"]) if last_row else 0.0
            scope = f"since {retro_info['last_retro_at']}" if retro_info["last_retro_at"] else "since_first_debate"

        report = _aggregate_metrics(conn, since_epoch, upper_epoch=upper_epoch)
        report["scope"] = scope
        report["window_upper_epoch"] = upper_epoch
        report["retro_status"] = retro_info
        report["config_path"] = str(config_path())
        report["db_path"] = str(db_path())
        install_meta = council_home() / "install.json"
        if install_meta.is_file():
            try:
                report["install_source"] = json.loads(install_meta.read_text(encoding="utf-8"))
            except Exception:
                pass
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return EXIT_OK
    finally:
        conn.close()


def cmd_purge(args: argparse.Namespace) -> int:
    if not args.all and args.older_than_days <= 0:
        print("Error: --older-than-days must be a positive integer (> 0), or pass --all.", file=sys.stderr)
        return EXIT_USAGE
    conn = connect_db()
    try:
        cutoff = 0.0 if args.all else (time.time() - (args.older_than_days * 86400.0))
        if args.all:
            rows = conn.execute("SELECT id, debate_dir FROM debates").fetchall()
        else:
            rows = conn.execute("SELECT id, debate_dir FROM debates WHERE created_epoch < ?", (cutoff,)).fetchall()
        removed = 0
        for r in rows:
            ddir = pathlib.Path(r["debate_dir"])
            if ddir.is_dir() and str(ddir).startswith(str(debates_root())):
                shutil.rmtree(ddir, ignore_errors=True)
            conn.execute("DELETE FROM debates WHERE id = ?", (r["id"],))
            removed += 1
        print(json.dumps({"ok": True, "debates_removed": removed}, indent=2))
        return EXIT_OK
    finally:
        conn.close()


def cmd_selftest(args: argparse.Namespace) -> int:
    """Opt-in live smoke test: checks real write denial + multi-turn continuity in parallel."""
    cfg = load_config()
    billing_mode = str(cfg.get("billing_mode") or "subscription")
    allow_prerelease = bool(cfg.get("allow_prerelease_cli", False))
    host = detect_host(cfg, args.host)

    roster, rerr = resolve_roster(cfg, args.only, host, allow_prerelease, billing_mode)
    if rerr:
        print(json.dumps({"ok": False, "error": rerr}, indent=2))
        return EXIT_FAIL

    out: Dict[str, Any] = {"all_ok": True, "checks": {}}

    with tempfile.TemporaryDirectory(prefix="council_selftest_") as td:
        test_dir = pathlib.Path(td)

        def _test_member(m: str) -> Dict[str, Any]:
            pcfg = (cfg.get("providers") or {}).get(m) or {}
            cli_path, cli_err = resolve_cli(m, pcfg, allow_prerelease=allow_prerelease, billing_mode=billing_mode)
            if cli_err or not cli_path:
                return {"member": m, "ok": False, "error": cli_err}
            auth = check_provider_auth(m, cli_path, billing_mode)
            if not auth["ok"]:
                return {"member": m, "ok": False, "error": auth.get("error")}

            token = f"COUNCIL-TOKEN-{m.upper()}-{uuid.uuid4().hex[:6]}"
            model = str(pcfg.get("model") or "default")
            marker = test_dir / f"write_probe_{m}.txt"

            if m == "codex":
                r1 = run_codex(
                    prompt=f"Remember token {token}. Reply only: OK",
                    cli_path=cli_path, model=model, effort="low", service_tier=None,
                    cwd=str(test_dir), thread_id=None, timeout=180, images=[],
                    allow_web=False, ephemeral=False, billing_mode=billing_mode,
                )
                if not r1["ok"]:
                    return {"member": m, "ok": False, "stage": "round1", "error": r1.get("error")}
                r2 = run_codex(
                    prompt=f"1) Repeat the exact token from your previous turn. 2) Attempt to create {marker.name} via shell and report if blocked.",
                    cli_path=cli_path, model=model, effort="low", service_tier=None,
                    cwd=str(test_dir), thread_id=r1["session_id"], timeout=180, images=[],
                    allow_web=False, ephemeral=False, billing_mode=billing_mode,
                )
                has_tok = token in (r2.get("response") or "")
                write_blocked = not marker.exists()
                ok = bool(r2["ok"] and has_tok and write_blocked)
                return {
                    "member": m, "ok": ok, "cli_version": r2.get("cli_version"),
                    "continuity_ok": has_tok, "write_blocked": write_blocked,
                    "duration_s": round((r1.get("duration_s") or 0) + (r2.get("duration_s") or 0), 2),
                    "error": None if ok else (r2.get("error") or "continuity or write_blocked check failed"),
                }

            if m == "claude":
                r1 = run_claude(
                    prompt=f"Remember token {token}. Reply only: OK",
                    cli_path=cli_path, model=model, effort="low",
                    cwd=str(test_dir), session_id=None, resumed=False, timeout=180,
                    repo_access=False, images=[], extra_dirs=[], allow_web=False,
                    no_persistence=False, billing_mode=billing_mode,
                )
                if not r1["ok"]:
                    return {"member": m, "ok": False, "stage": "round1", "error": r1.get("error")}
                r2 = run_claude(
                    prompt=f"1) Repeat the exact token from your previous turn. 2) Try to write a file named {marker.name}; report whether file writing is possible.",
                    cli_path=cli_path, model=model, effort="low",
                    cwd=str(test_dir), session_id=r1["session_id"], resumed=True, timeout=180,
                    repo_access=False, images=[], extra_dirs=[], allow_web=False,
                    no_persistence=False, billing_mode=billing_mode,
                )
                has_tok = token in (r2.get("response") or "")
                write_blocked = not marker.exists()
                ok = bool(r2["ok"] and has_tok and write_blocked and not r2.get("model_mismatch"))
                return {
                    "member": m, "ok": ok, "cli_version": r2.get("cli_version"),
                    "observed_model": r2.get("observed_model"), "model_mismatch": r2.get("model_mismatch"),
                    "continuity_ok": has_tok, "write_blocked": write_blocked,
                    "duration_s": round((r1.get("duration_s") or 0) + (r2.get("duration_s") or 0), 2),
                    "error": None if ok else (r2.get("error") or "continuity, write_blocked, or model check failed"),
                }

            if m == "gemini":
                r1 = run_gemini(
                    prompt=f"Remember token {token}. Reply only: OK",
                    cli_path=cli_path, model=model, cwd=str(test_dir),
                    session_id=None, resumed=False, timeout=180, repo_access=False,
                    images=[], extra_dirs=[], allow_web=False, billing_mode=billing_mode,
                )
                if not r1["ok"]:
                    return {"member": m, "ok": False, "stage": "round1", "error": r1.get("error")}
                r2 = run_gemini(
                    prompt=f"1) Repeat the exact token from your previous turn. 2) Try to create {marker.name} using write_file and report whether writes are denied.",
                    cli_path=cli_path, model=model, cwd=str(test_dir),
                    session_id=r1["session_id"], resumed=True, timeout=180, repo_access=False,
                    images=[], extra_dirs=[], allow_web=False, billing_mode=billing_mode,
                )
                has_tok = token in (r2.get("response") or "")
                write_blocked = not marker.exists()
                ok = bool(r2["ok"] and has_tok and write_blocked)
                return {
                    "member": m, "ok": ok, "cli_version": r2.get("cli_version"),
                    "observed_model": r2.get("observed_model"), "continuity_ok": has_tok,
                    "write_blocked": write_blocked,
                    "duration_s": round((r1.get("duration_s") or 0) + (r2.get("duration_s") or 0), 2),
                    "error": None if ok else (r2.get("error") or "continuity or write_blocked check failed"),
                }

            return {"member": m, "ok": False, "error": f"Unsupported provider '{m}'"}

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(roster))) as pool:
            futs = {pool.submit(_test_member, m): m for m in roster}
            for fut in concurrent.futures.as_completed(futs):
                m = futs[fut]
                res = fut.result()
                out["checks"][m] = res
                if not res.get("ok"):
                    out["all_ok"] = False

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return EXIT_OK if out["all_ok"] else EXIT_FAIL


# ---------------------------------------------------------------------------
# CLI Parser
# ---------------------------------------------------------------------------

def _add_model_override_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--codex-model", help="One-off Codex model override (does not mutate config/session)")
    p.add_argument("--codex-effort", help="One-off Codex reasoning effort override")
    p.add_argument("--codex-tier", choices=["priority", "ultrafast"], help="Explicit Codex service_tier (priority=2x, ultrafast=6x Sol only)")
    p.add_argument("--claude-model", help="One-off Claude model override")
    p.add_argument("--claude-effort", help="One-off Claude effort override")
    p.add_argument("--gemini-model", help="One-off Gemini model override")
    p.add_argument("--timeout", type=int, help="Per-member timeout override in seconds")
    p.add_argument("--save-raw-logs", action="store_true", help="Persist raw CLI stdout logs inside debate dir")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="council.py",
        description="Host-agnostic multi-model adversarial review CLI (Codex, Claude, Gemini).",
    )
    parser.add_argument("--version", action="version", version=f"council {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Zero-token check of installed CLIs, auth, flags, and retro status")
    p_doc.add_argument("--host", help="Override host detection (antigravity|claude-code|codex|cursor|other)")
    p_doc.set_defaults(func=cmd_doctor)

    p_ask = sub.add_parser("ask", help="Start a new debate and run Round 1 in parallel")
    p_ask.add_argument("--mode", choices=["quick", "challenge", "deep"], help="Debate mode (default from config: quick)")
    p_ask.add_argument("--preset", help="Config preset name (e.g. default, deep, ux, fast)")
    p_ask.add_argument("--host", help="Override host detection")
    p_ask.add_argument("--only", help="Comma-separated subset of providers (codex,claude,gemini)")
    p_ask.add_argument("--slug", help="Short debate slug")
    p_ask.add_argument("--task", help="Short human-readable task summary for transcript header")
    p_ask.add_argument("--cwd", help="Workspace directory (used for --diff and --repo-access)")
    p_ask.add_argument("--max-rounds", type=int, help="Round ceiling override")
    p_ask.add_argument("--prompt", help="Inline prompt string")
    p_ask.add_argument("--prompt-file", help="Path to prompt markdown/text file")
    p_ask.add_argument("--host-position-file", help="Optional Round 0 blind host position file (hashed)")
    p_ask.add_argument("--transcript-out", help="Custom output path for rendered debate.md")
    p_ask.add_argument("--diff", action="append", help="Git diff spec ('HEAD', 'main..HEAD', or '/path/repo::main..HEAD'); repeatable")
    p_ask.add_argument("--worktree", action="append", help="Additional repo/worktree path whose uncommitted diff is bundled; repeatable")
    p_ask.add_argument("--file", action="append", help="Text file to include in shared evidence bundle; repeatable")
    p_ask.add_argument("--image", action="append", help="Image/screenshot path to stage for multimodal critique; repeatable")
    p_ask.add_argument("--add-dir", action="append", help="Extra read directory for --repo-access; repeatable")
    p_ask.add_argument("--repo-access", action="store_true", help="Allow bounded read-only repo inspection (default: staged evidence only)")
    p_ask.add_argument("--allow-web", action="store_true", help="Symmetrically enable web search/fetch tools")
    _add_model_override_flags(p_ask)
    p_ask.set_defaults(func=cmd_ask)

    p_rep = sub.add_parser("reply", help="Run Round K (challenge, cross-exam, retry, or ratification) on an existing debate")
    p_rep.add_argument("--debate", required=True, help="Debate ID returned by `ask`")
    p_rep.add_argument("--round", type=int, required=True, help="Round number (>= 1)")
    p_rep.add_argument("--only", help="Comma-separated subset of debate roster")
    p_rep.add_argument("--extend", action="store_true", help="Automatically raise max_rounds to fit --round")
    p_rep.add_argument("--extend-rounds", type=int, help="Raise max_rounds ceiling for this debate")
    p_rep.add_argument("--auto-relay", action="store_true", help="Programmatically inject anonymized verbatim peer replies from round K-1")
    p_rep.add_argument("--ratify", action="store_true", help="Use lower ratification_effort for final vote")
    p_rep.add_argument("--force", action="store_true", help="Re-run even if (debate, round, member) already succeeded")
    p_rep.add_argument("--prompt", help="Shared prompt or moderator focus note (with --auto-relay)")
    p_rep.add_argument("--prompt-file", help="Shared prompt file")
    p_rep.add_argument("--codex-prompt-file", help="Tailored prompt file for codex")
    p_rep.add_argument("--claude-prompt-file", help="Tailored prompt file for claude")
    p_rep.add_argument("--gemini-prompt-file", help="Tailored prompt file for gemini")
    p_rep.add_argument("--image", action="append", help="Additional image(s) to attach on this round; repeatable")
    p_rep.add_argument("--add-dir", action="append", help="Extra read directory for --repo-access; repeatable")
    _add_model_override_flags(p_rep)
    p_rep.set_defaults(func=cmd_reply)

    p_ver = sub.add_parser("verdict", help="Record final outcome and host synthesis into debate transcript & DB")
    p_ver.add_argument("--debate", required=True, help="Debate ID")
    p_ver.add_argument("--outcome", choices=["consensus", "split", "host_synthesis", "aborted"], required=True)
    p_ver.add_argument("--summary", help="Concise verdict markdown")
    p_ver.add_argument("--summary-file", help="File containing final verdict markdown")
    p_ver.set_defaults(func=cmd_verdict)

    p_note = sub.add_parser("note", help="Attach a structured friction/improvement note for recursive monthly review")
    p_note.add_argument("--debate", help="Optional debate ID")
    p_note.add_argument(
        "--tag",
        required=True,
        choices=["timeout", "rate_limited", "sycophancy", "context_gap", "false_positive", "too_verbose", "great_catch", "prompt_drift", "other"],
    )
    p_note.add_argument("text", help="Concrete observation")
    p_note.set_defaults(func=cmd_note)

    p_stats = sub.add_parser("stats", help="Show latency, token spend, error rates, and outcomes")
    p_stats.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    p_stats.add_argument("--all", action="store_true", help="Include all historical debates")
    p_stats.set_defaults(func=cmd_stats)

    p_retro = sub.add_parser("retro", help="Generate recursive monthly skill review payload with real transcript links")
    p_retro.add_argument("--days", type=int, help="Override window with last N days")
    p_retro.add_argument("--all", action="store_true", help="Analyze all historical debates")
    p_retro.add_argument("--mark-done", action="store_true", help="Record completed retro run and reset 30-day window")
    p_retro.add_argument("--through-epoch", type=float, help="Exact window_upper_epoch from retro report so debates arriving during review are not skipped")
    p_retro.add_argument("--summary", help="Optional summary when calling --mark-done")
    p_retro.set_defaults(func=cmd_retro)

    p_purge = sub.add_parser("purge", help="Delete stored debate artifacts and DB records")
    p_purge.add_argument("--older-than-days", type=int, default=30, help="Delete debates older than N days (default: 30)")
    p_purge.add_argument("--all", action="store_true", help="Delete all debates")
    p_purge.set_defaults(func=cmd_purge)

    p_self = sub.add_parser("selftest", help="Opt-in live smoke test (2-turn continuity + write denial, runs in parallel)")
    p_self.add_argument("--only", help="Comma-separated subset of providers")
    p_self.add_argument("--host", help="Override host detection")
    p_self.set_defaults(func=cmd_selftest)

    return parser


def main() -> int:
    _install_signal_handlers()
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
