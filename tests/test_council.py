#!/usr/bin/env python3
"""Zero-API-call unit tests for council.py (Python 3.9+ stdlib unittest)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import council  # noqa: E402


class TestSemverAndDiscovery(unittest.TestCase):
    def test_stable_beats_newer_prerelease_by_default(self) -> None:
        k_stable = council.parse_semver_key("codex-cli 0.171.0", allow_prerelease=False)
        k_alpha = council.parse_semver_key("codex-cli 0.174.0-alpha.17", allow_prerelease=False)
        self.assertGreater(k_stable, k_alpha)

    def test_mixed_prerelease_types_never_raise_typeerror(self) -> None:
        versions = [
            "codex-cli 0.174.0-1",
            "codex-cli 0.174.0-alpha.17",
            "codex-cli 0.174.0-beta.2",
            "codex-cli 0.174.0-10.rc",
            "codex-cli 0.174.0",
            "unknown",
        ]
        # Must sort cleanly without TypeError
        sorted_v = sorted(versions, key=lambda v: council.parse_semver_key(v, allow_prerelease=True))
        self.assertEqual(sorted_v[-1], "codex-cli 0.174.0")
        self.assertEqual(sorted_v[0], "unknown")


class TestParsersAndClassification(unittest.TestCase):
    def test_codex_incremental_parser_immune_to_large_output(self) -> None:
        parser = council.CodexStreamParser()
        parser.feed_line(json.dumps({"type": "thread.started", "thread_id": "tid-123"}))
        # Simulate > 5 MiB of intermediate tool logs before terminal completion
        giant_item = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "output": "x" * 200000}})
        for _ in range(30):
            parser.feed_line(giant_item)
        parser.feed_line(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Final critique\nSTATUS: AGREE"}}))
        parser.feed_line(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1200, "output_tokens": 350}}))

        self.assertEqual(parser.thread_id, "tid-123")
        self.assertTrue(parser.turn_completed)
        self.assertFalse(parser.turn_failed)
        self.assertIn("Final critique", parser.last_message)
        self.assertEqual(parser.usage.get("input_tokens"), 1200)
        self.assertEqual(council.extract_status_vote(parser.last_message), "AGREE")

    def test_classify_error_distinguishes_rate_limit_and_auth(self) -> None:
        self.assertEqual(council.classify_error("HTTP 429: rate limit exceeded"), "rate_limited")
        self.assertEqual(council.classify_error("You have hit your usage limit for 5h"), "rate_limited")
        self.assertEqual(council.classify_error("Not logged in, please run auth login"), "auth_failed")
        self.assertEqual(council.classify_error("Model gpt-99 does not exist"), "model_unavailable")
        self.assertEqual(council.classify_error("anything", timed_out=True), "timeout")

    def test_status_vote_parser(self) -> None:
        self.assertEqual(council.extract_status_vote("Point 1.\n**STATUS: DISAGREE** — bug in auth"), "DISAGREE")
        self.assertEqual(council.extract_status_vote("Looks solid.\nSTATUS: AGREE"), "AGREE")
        self.assertIsNone(council.extract_status_vote("No explicit status line here"))

    def test_claude_model_mismatch_detection(self) -> None:
        self.assertTrue(council._models_match("claude-fable-5-2", ["claude-fable-5-2-20261101"]))
        self.assertTrue(council._models_match("default", ["claude-opus-5-5"]))
        self.assertFalse(council._models_match("claude-fable-5-2", ["claude-sonnet-4-5"]))


class TestSecurityAndLockdown(unittest.TestCase):
    def test_no_unsafe_flag_in_cli(self) -> None:
        parser = council.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["ask", "--unsafe", "--prompt", "hi"])
        with self.assertRaises(SystemExit):
            parser.parse_args(["reply", "--debate", "d1", "--round", "2", "--unsafe", "--prompt", "hi"])

    def test_subscription_env_strips_all_billing_and_cloud_vars(self) -> None:
        with mock.patch.dict(os.environ, {
            "OPENAI_API_KEY": "sk-test",
            "CODEX_API_KEY": "sk-codex",
            "ANTHROPIC_API_KEY": "sk-ant",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_USE_VERTEX": "1",
            "CLAUDE_CODE_OAUTH_TOKEN": "tok",
            "GEMINI_API_KEY": "gk-test",
            "CLAUDECODE": "1",
            "PATH": os.environ.get("PATH", ""),
        }, clear=True):
            sub_env = council.build_env("subscription")
            for k in (
                "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY",
                "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY", "CLAUDECODE",
            ):
                self.assertNotIn(k, sub_env)
            any_env = council.build_env("any")
            self.assertIn("OPENAI_API_KEY", any_env)
            self.assertNotIn("CLAUDECODE", any_env)

    def test_codex_and_claude_lockdown_flags_applied_on_resume(self) -> None:
        with mock.patch.object(council, "get_cli_help", return_value="--ignore-user-config --ignore-rules --safe-mode --session-id"):
            codex_cmd = council.build_codex_cmd(
                cli_path="/usr/local/bin/codex",
                model="gpt-6.2-astra",
                effort="high",
                service_tier="priority",
                cwd="/tmp/ev",
                out_file=pathlib.Path("/tmp/out.txt"),
                thread_id="tid-abc",
                images=["/tmp/img1.png"],
                allow_web=False,
                ephemeral=False,
                billing_mode="subscription",
            )
            self.assertIn("resume", codex_cmd)
            self.assertIn('sandbox_mode="read-only"', codex_cmd)
            self.assertIn("mcp_servers={}", codex_cmd)
            self.assertIn("--ignore-user-config", codex_cmd)
            self.assertIn("--ignore-rules", codex_cmd)
            self.assertIn('service_tier="priority"', codex_cmd)
            self.assertIn("--image=/tmp/img1.png", codex_cmd)
            self.assertIn("--", codex_cmd)
            self.assertLess(codex_cmd.index("--"), codex_cmd.index("tid-abc"))

            claude_cmd = council.build_claude_cmd(
                cli_path="/usr/local/bin/claude",
                model="claude-fable-5-2",
                effort="medium",
                session_id="sid-123",
                resumed=True,
                repo_access=False,
                has_images=True,
                extra_dirs=["/tmp/ev"],
                allow_web=False,
                no_persistence=False,
                billing_mode="subscription",
            )
            self.assertIn("--safe-mode", claude_cmd)
            self.assertIn("--resume", claude_cmd)
            self.assertIn("dontAsk", claude_cmd)
            # Staged image without repo_access grants ONLY Read + --add-dir
            idx = claude_cmd.index("--tools")
            self.assertEqual(claude_cmd[idx + 1], "Read")
            self.assertIn("--add-dir", claude_cmd)

    def test_claude_fallback_flags_when_safe_mode_unavailable(self) -> None:
        with mock.patch.object(council, "get_cli_help", return_value="--strict-mcp-config --disable-slash-commands"):
            cmd = council.build_claude_cmd(
                cli_path="/usr/local/bin/claude",
                model="default",
                effort=None,
                session_id="sid-1",
                resumed=False,
                repo_access=False,
                has_images=False,
                extra_dirs=[],
                allow_web=False,
                no_persistence=False,
                billing_mode="subscription",
            )
            self.assertNotIn("--safe-mode", cmd)
            self.assertIn("--strict-mcp-config", cmd)
            self.assertIn("--disable-slash-commands", cmd)
            idx = cmd.index("--tools")
            self.assertEqual(cmd[idx + 1], "")

    def test_gemini_policy_denies_writes_and_web_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pol = council.write_gemini_lockdown_policy(
                pathlib.Path(td) / "pol.toml",
                repo_access=False,
                has_images=False,
                allow_web=False,
            )
            txt = pol.read_text(encoding="utf-8")
            self.assertIn('"write_file"', txt)
            self.assertIn('"google_web_search"', txt)
            self.assertIn('"web_fetch"', txt)
            self.assertIn('"read_file"', txt)

            pol_web = council.write_gemini_lockdown_policy(
                pathlib.Path(td) / "pol_web.toml",
                repo_access=True,
                has_images=False,
                allow_web=True,
            )
            txt_web = pol_web.read_text(encoding="utf-8")
            self.assertIn('"write_file"', txt_web)
            self.assertNotIn('"google_web_search"', txt_web)
            self.assertNotIn('"read_file"', txt_web)

    def test_gemini_cmd_fails_closed_without_policy_or_approval_mode(self) -> None:
        with mock.patch.object(council, "get_cli_help", return_value="--output-format json"):
            cmd, err = council.build_gemini_cmd(
                cli_path="/usr/local/bin/gemini",
                model="default",
                session_id="sid-1",
                resumed=False,
                extra_dirs=[],
                policy_path=pathlib.Path("/tmp/p.toml"),
                billing_mode="subscription",
            )
            self.assertIsNone(cmd)
            self.assertIn("--approval-mode", err or "")


class TestSQLiteIdempotencyEvidenceAndRetro(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="council_test_")
        self.home = pathlib.Path(self._td.name)
        self._env_patch = mock.patch.dict(os.environ, {"COUNCIL_HOME": str(self.home)})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()

    def _seed_debate(self, conn) -> str:
        did = "20261205_test_abc123"
        ddir = council.ensure_private_dir(council.debates_root() / did)
        now = council.utc_now_iso()
        conn.execute(
            """
            INSERT INTO debates (
                id, created_at, created_epoch, slug, mode, preset, cwd,
                debate_dir, transcript_path, max_rounds, repo_access, allow_web,
                host_blind, roster_json, alias_map_json, evidence_json, task_text, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, '[]', 'test task', ?)
            """,
            (
                did, now, time.time(), "test", "quick", "default", str(self.home),
                str(ddir), str(ddir / "debate.md"), 3,
                json.dumps(["codex", "claude"]),
                json.dumps({"codex": "peer_a", "claude": "peer_b"}),
                now,
            ),
        )
        return did

    def test_atomic_claim_prevents_double_billing_on_retry(self) -> None:
        conn = council.connect_db()
        try:
            did = self._seed_debate(conn)
            state1, aid1 = council.claim_attempt(conn, did, 1, "claude", "peer_b", "claude-fable-5-2", "medium", None, False)
            self.assertEqual(state1, "claimed")

            # Concurrent duplicate launch must see 'running'
            state_dup, _ = council.claim_attempt(conn, did, 1, "claude", "peer_b", "claude-fable-5-2", "medium", None, False)
            self.assertEqual(state_dup, "running")

            # Complete claude attempt
            resp_file = council.debates_root() / did / "responses" / "r1_peer_b.md"
            council.atomic_write_text(resp_file, "Claude R1 finding")
            council.finish_attempt(conn, aid1, did, 1, "claude", {
                "ok": True,
                "session_id": "sid-claude-1",
                "requested_model": "claude-fable-5-2",
                "observed_model": "claude-fable-5-2",
                "effort": "medium",
                "duration_s": 12.5,
                "input_tokens": 500,
                "output_tokens": 200,
                "response_path": str(resp_file),
            })

            # Retry round 1 without --force returns 'cached' (ZERO double-billing!)
            state_retry, cached = council.claim_attempt(conn, did, 1, "claude", "peer_b", "claude-fable-5-2", "medium", None, False)
            self.assertEqual(state_retry, "cached")
            self.assertEqual(cached["session_id"], "sid-claude-1")
        finally:
            conn.close()

    def test_failed_codex_round1_cannot_advance_to_round2(self) -> None:
        conn = council.connect_db()
        try:
            did = self._seed_debate(conn)
            _, aid = council.claim_attempt(conn, did, 1, "codex", "peer_a", "gpt-6.2-astra", "high", None, False)
            # Timed out WITH a thread_id — must NOT mark round 1 completed!
            council.finish_attempt(conn, aid, did, 1, "codex", {
                "ok": False,
                "interrupted": True,
                "session_id": "tid-interrupted",
                "error_code": "timeout",
                "error": "Codex timed out after 300s",
                "duration_s": 300.0,
            })
            row = conn.execute(
                "SELECT * FROM member_sessions WHERE debate_id = ? AND member = 'codex'",
                (did,),
            ).fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()

    def test_retro_includes_first_debate_and_resets_after_mark_done(self) -> None:
        conn = council.connect_db()
        try:
            did = self._seed_debate(conn)
            _, aid = council.claim_attempt(conn, did, 1, "codex", "peer_a", "gpt-6.2-astra", "high", None, False)
            council.finish_attempt(conn, aid, did, 1, "codex", {
                "ok": True, "session_id": "tid-1", "requested_model": "gpt-6.2-astra",
                "duration_s": 42.0, "input_tokens": 1000, "output_tokens": 400,
            })
            conn.execute(
                "INSERT INTO notes (debate_id, created_at, created_epoch, tag, note) VALUES (?, ?, ?, ?, ?)",
                (did, council.utc_now_iso(), time.time(), "too_verbose", "Prompt needed stricter word cap"),
            )

            # Before any retro_runs row, first debate MUST be included!
            cfg = council.default_config()
            info = council._retro_window_info(conn, cfg)
            self.assertEqual(info["debates_in_window"], 1)
            self.assertEqual(info["notes_in_window"], 1)

            metrics = council._aggregate_metrics(conn, 0.0)
            self.assertEqual(metrics["debates_total"], 1)
            self.assertEqual(metrics["members"]["codex"]["input_tokens"], 1000)
            self.assertEqual(len(metrics["debates_to_inspect"]), 1)
            self.assertTrue(metrics["debates_to_inspect"][0]["transcript_path"].endswith("debate.md"))

            # After marking retro done, window resets cleanly to 0
            conn.execute(
                "INSERT INTO retro_runs (completed_at, completed_epoch, summary) VALUES (?, ?, ?)",
                (council.utc_now_iso(), time.time() + 1.0, "Applied patch 1"),
            )
            info2 = council._retro_window_info(conn, cfg)
            self.assertEqual(info2["debates_in_window"], 0)
        finally:
            conn.close()

    def test_evidence_staging_and_auto_relay_anonymization(self) -> None:
        conn = council.connect_db()
        try:
            did = self._seed_debate(conn)
            ddir = council.debates_root() / did
            src_txt = self.home / "brief.md"
            src_txt.write_text("Revenue is $10k/mo.", encoding="utf-8")
            src_img = self.home / "ui.png"
            src_img.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")

            bundle_md, staged_imgs, manifest = council.stage_evidence_bundle(
                debate_dir=ddir, cwd=str(self.home), diffs=[], worktrees=[],
                files=[str(src_txt)], images=[str(src_img)],
            )
            self.assertIn("Revenue is $10k/mo.", bundle_md)
            self.assertEqual(len(staged_imgs), 1)
            self.assertEqual(len(manifest), 2)

            # Seed Round 1 neutral response for codex (peer_a) and verify claude receives peer_a verbatim without 'codex'
            resp_a = ddir / "responses" / "r1_peer_a_a1.md"
            council.atomic_write_text(resp_a, "Critical flaw: missing rate limit.")
            _, aid = council.claim_attempt(conn, did, 1, "codex", "peer_a", "gpt-6.2-astra", "high", None, False)
            council.finish_attempt(conn, aid, did, 1, "codex", {
                "ok": True, "session_id": "tid-a", "requested_model": "gpt-6.2-astra",
                "duration_s": 10.0, "response_path": str(resp_a),
            })

            relay = council._build_auto_relay_prompt(conn, did, 1, "claude", "Verify the rate limit claim.")
            self.assertIn("peer_a", relay)
            self.assertIn("Critical flaw: missing rate limit.", relay)
            self.assertNotIn("codex", relay.lower())
        finally:
            conn.close()

    def test_host_blind_position_tamper_detection_in_render(self) -> None:
        conn = council.connect_db()
        try:
            did = self._seed_debate(conn)
            ddir = council.debates_root() / did
            r0 = ddir / "host_round_0.md"
            council.atomic_write_text(r0, "Original blind position")
            orig_sha = council.sha256_file(r0)
            conn.execute("UPDATE debates SET host_blind = 1, host_position_sha256 = ? WHERE id = ?", (orig_sha, did))

            out_ok = council.render_debate_markdown(conn, did).read_text(encoding="utf-8")
            self.assertIn("verified", out_ok)

            # Mutate file after hashing -> render must flag MODIFIED!
            council.atomic_write_text(r0, "Retroactively edited position")
            out_tampered = council.render_debate_markdown(conn, did).read_text(encoding="utf-8")
            self.assertIn("MODIFIED", out_tampered)
        finally:
            conn.close()

    def test_stale_running_claim_is_reclaimed_and_history_force_blocked(self) -> None:
        conn = council.connect_db()
        try:
            did = self._seed_debate(conn)
            # Insert a stale running row with an impossible dead PID
            conn.execute(
                """
                INSERT INTO attempts (
                    debate_id, round_num, member, alias, attempt_num,
                    owner_pid, started_epoch, timeout_s, status,
                    requested_model, resumed, started_at
                ) VALUES (?, 1, 'codex', 'peer_a', 1, 9999999, ?, 300, 'running', 'gpt-6.2-astra', 0, ?)
                """,
                (did, time.time() - 10, council.utc_now_iso()),
            )
            state, aid = council.claim_attempt(conn, did, 1, "codex", "peer_a", "gpt-6.2-astra", "high", None, False)
            self.assertEqual(state, "claimed")
            council.finish_attempt(conn, aid, did, 1, "codex", {"ok": True, "session_id": "t1", "duration_s": 5.0})

            # Complete round 2, then verify --force on round 1 is blocked (history_locked)
            state2, aid2 = council.claim_attempt(conn, did, 2, "codex", "peer_a", "gpt-6.2-astra", "high", None, True)
            self.assertEqual(state2, "claimed")
            council.finish_attempt(conn, aid2, did, 2, "codex", {"ok": True, "session_id": "t1", "duration_s": 5.0})

            locked_state, msg = council.claim_attempt(conn, did, 1, "codex", "peer_a", "gpt-6.2-astra", "high", None, False, force=True)
            self.assertEqual(locked_state, "history_locked")
            self.assertIn("round 2", msg)
        finally:
            conn.close()

    def test_diff_injection_rejected_and_dynamic_fences_and_round_images(self) -> None:
        ddir = council.ensure_private_dir(council.debates_root() / "ev_test")
        # Reject option-like diff spec
        with self.assertRaises(ValueError):
            council.stage_evidence_bundle(ddir, str(self.home), ["--output=/tmp/pwn"], [], [], [])

        # Dynamic backtick fence strictly exceeds nested ``` blocks
        tricky = self.home / "doc.md"
        tricky.write_text("Intro\n```bash\necho hi\n```\nAfter\n````\nfour\n````", encoding="utf-8")
        img1 = self.home / "s1.png"
        img2 = self.home / "s2.png"
        img1.write_bytes(b"PNG-ONE")
        img2.write_bytes(b"PNG-TWO")

        md1, imgs1, m1 = council.stage_evidence_bundle(ddir, str(self.home), [], [], [str(tricky)], [str(img1)], round_num=1)
        self.assertIn("`````text", md1)
        _, imgs2, m2 = council.stage_evidence_bundle(ddir, str(self.home), [], [], [], [str(img2)], round_num=2)
        # Round 2 image must NOT overwrite Round 1 image!
        self.assertNotEqual(imgs1[0], imgs2[0])
        self.assertEqual(pathlib.Path(imgs1[0]).read_bytes(), b"PNG-ONE")
        self.assertEqual(pathlib.Path(imgs2[0]).read_bytes(), b"PNG-TWO")

    def test_purge_rejects_negative_days(self) -> None:
        parser = council.build_parser()
        args = parser.parse_args(["purge", "--older-than-days", "-1"])
        rc = council.cmd_purge(args)
        self.assertEqual(rc, council.EXIT_USAGE)

    def test_retro_through_epoch_preserves_mid_review_debates(self) -> None:
        conn = council.connect_db()
        try:
            did1 = self._seed_debate(conn)
            upper = time.time() + 0.01
            # Simulate a debate created AFTER retro report snapshot
            did2 = "20261205_later_def456"
            ddir2 = council.ensure_private_dir(council.debates_root() / did2)
            now = council.utc_now_iso()
            conn.execute(
                """
                INSERT INTO debates (
                    id, created_at, created_epoch, slug, mode, preset, cwd,
                    debate_dir, transcript_path, max_rounds, repo_access, allow_web,
                    host_blind, roster_json, alias_map_json, evidence_json, task_text, updated_at
                ) VALUES (?, ?, ?, ?, 'quick', 'default', ?, ?, ?, 1, 0, 0, 0, '["codex"]', '{"codex":"peer_a"}', '[]', 'later', ?)
                """,
                (did2, now, upper + 5.0, "later", str(self.home), str(ddir2), str(ddir2 / "debate.md"), now),
            )
            # Mark done through `upper` -> did2 must remain visible in next window!
            conn.execute(
                "INSERT INTO retro_runs (completed_at, completed_epoch, summary) VALUES (?, ?, ?)",
                (now, upper, "done"),
            )
            info = council._retro_window_info(conn, council.default_config())
            self.assertEqual(info["debates_in_window"], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
