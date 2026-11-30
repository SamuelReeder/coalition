"""Cross-platform offline unit and integration tests for coalition orchestrate.py."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ORCH = REPO_ROOT / "skill" / "scripts" / "orchestrate.py"
IS_WINDOWS = platform.system() == "Windows"


def _make_mock_cli(directory: Path, name: str, body: str) -> Path:
    """Create an executable mock CLI script that works on both POSIX and Windows."""
    py_file = directory / f"{name}.py"
    py_file.write_text(body, encoding="utf-8")
    if IS_WINDOWS:
        cmd_file = directory / f"{name}.cmd"
        cmd_file.write_text(f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n', encoding="utf-8")
        return cmd_file
    py_file.chmod(0o755)
    return py_file


MOCK_CLAUDE_SRC = """#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path

prompt = sys.stdin.read()
if "SLEEP_SHORT" in prompt:
    time.sleep(2.5)
idx = len(list(Path(".").glob("turn*.txt"))) + 1
Path(f"turn{idx}.txt").write_text(
    f"job={os.environ.get('COALITION_JOB_ID')}\\n"
    f"state={os.environ.get('COALITION_STATE_DIR')}\\n"
    f"{prompt}",
    encoding="utf-8",
)
if Path(".git").exists():
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-m", f"turn {idx}"], check=True, stdout=subprocess.DEVNULL)

# Log noise + pretty-printed multiline JSON to exercise raw_decode fallback
print("[startup] mock claude ready")
print(json.dumps({
    "session_id": "sess-mock-1001",
    "result": f"Done turn {idx}",
    "is_error": False,
    "modelUsage": {"mock-opus": {"inputTokens": 10}},
}, indent=2))
"""


class CoalitionOrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="coalition-test-")
        self.td = Path(self._tmp.name)
        self.repo = self.td / "repo"
        self.repo.mkdir()
        self.state_dir = self.td / "state"

        self.mock_claude = _make_mock_cli(self.td, "mock-claude", MOCK_CLAUDE_SRC)
        self.env = os.environ.copy()
        self.env["COALITION_CLAUDE_BIN"] = str(self.mock_claude)

        self._run(["git", "init", "-b", "main"], cwd=self.repo)
        self._run(["git", "config", "user.email", "test@example.com"], cwd=self.repo)
        self._run(["git", "config", "user.name", "Test User"], cwd=self.repo)
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self._run(["git", "add", "."], cwd=self.repo)
        self._run(["git", "commit", "-m", "initial"], cwd=self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(
        self, cmd: list[str], cwd: Path | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(cmd, env=self.env, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
        if check and res.returncode != 0:
            self.fail(f"Command failed ({res.returncode}): {cmd}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        return res

    def _orch(self, *args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        return self._run([sys.executable, str(ORCH), *args], cwd=cwd, check=check)

    def test_preflight_parallel_and_mismatch(self) -> None:
        ok = json.loads(self._orch("preflight", "claude:mock-opus:medium", "claude:mock-opus:high").stdout)
        self.assertTrue(ok["all_ok"])
        self.assertEqual(len(ok["preflight"]), 2)

        bad = self._orch("preflight", "claude:other-model:medium", check=False)
        self.assertEqual(bad.returncode, 1)
        bad_json = json.loads(bad.stdout)
        self.assertFalse(bad_json["all_ok"])
        self.assertTrue(bad_json["preflight"][0]["model_mismatch"])

    def test_wait_edge_cases(self) -> None:
        # Missing job_id must fail fast
        missing = self._orch("wait", "does-not-exist", "--state-dir", str(self.state_dir), check=False)
        self.assertNotEqual(missing.returncode, 0)

        # Idle state returns active=0 instead of dumping history
        idle = json.loads(self._orch("wait", "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(idle["active"], 0)
        self.assertEqual(idle["jobs"], [])

    def test_spawn_resume_worktree_state_and_cleanup(self) -> None:
        sp = json.loads(
            self._orch(
                "spawn",
                "--harness", "claude",
                "--model", "mock-opus",
                "--name", "lane-a",
                "--terse",
                "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir),
                "--prompt", "Task turn 1",
            ).stdout
        )
        jid = sp["job_id"]
        self.assertTrue(sp["branch"].startswith("coalition/"))
        wt_path = Path(sp["cwd"])
        self.assertTrue(wt_path.is_dir())

        # Canonical state_dir resolution inside linked worktree matches main repo
        st_main = json.loads(self._orch("status", "--cwd", str(self.repo)).stdout)["state_dir"]
        st_wt = json.loads(self._orch("status", "--cwd", str(wt_path)).stdout)["state_dir"]
        self.assertEqual(st_main, st_wt)

        wt = json.loads(self._orch("wait", jid, "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(wt["jobs"][0]["status"], "completed")

        col = json.loads(self._orch("collect", jid, "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(col["job"]["session_id"], "sess-mock-1001")
        self.assertEqual(col["git_verification"]["commits_ahead"], 1)
        self.assertNotIn("git_verification", col["job"])
        self.assertNotIn("git_verification", col["turn_result"])

        # Resume in same worktree
        res = json.loads(
            self._orch(
                "resume", jid, "--wait", "--state-dir", str(self.state_dir), "--prompt", "Task turn 2"
            ).stdout
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["current_turn"], 2)

        col2 = json.loads(self._orch("collect", jid, "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(col2["git_verification"]["commits_ahead"], 2)
        self.assertIn("Done turn 2", col2["final_message"])

        # Cleanup + prune
        cl = json.loads(
            self._orch("cleanup", jid, "--delete-branch", "--force", "--state-dir", str(self.state_dir)).stdout
        )
        self.assertTrue(cl["worktree_removed"])
        self.assertTrue(cl["branch_deleted"])
        pr = json.loads(self._orch("prune", "--state-dir", str(self.state_dir)).stdout)
        self.assertIn(jid, pr["pruned"])

    def test_board_peer_wake_coalesce_and_guards(self) -> None:
        sp_a = json.loads(
            self._orch(
                "spawn", "--harness", "claude", "--model", "mock-opus", "--name", "worker-a",
                "--cwd", str(self.repo), "--state-dir", str(self.state_dir), "--prompt", "Work A",
            ).stdout
        )
        sp_b = json.loads(
            self._orch(
                "spawn", "--harness", "claude", "--model", "mock-opus", "--name", "worker-b",
                "--max-wakes", "1", "--cwd", str(self.repo), "--state-dir", str(self.state_dir),
                "--prompt", "Work B SLEEP_SHORT",
            ).stdout
        )
        jid_a, jid_b = sp_a["job_id"], sp_b["job_id"]

        # wait --timeout exits 124 while worker B is running
        wt_to = self._orch("wait", jid_b, "--timeout", "1", "--state-dir", str(self.state_dir), check=False)
        self.assertEqual(wt_to.returncode, 124)
        self.assertTrue(json.loads(wt_to.stdout)["timed_out"])

        # Post with --wake from A to B (either coalesces at turn end or wakes immediately)
        p1 = json.loads(
            self._orch(
                "post", "--from", jid_a, "--to", jid_b, "--kind", "handoff", "--wake",
                "--body", "Lemma ready", "--state-dir", str(self.state_dir),
            ).stdout
        )
        self.assertTrue(p1["wake"]["woken"] or p1["wake"].get("deferred"))

        deadline = time.monotonic() + 20
        col_b: dict = {}
        while time.monotonic() < deadline:
            col_b = json.loads(self._orch("collect", jid_b, "--state-dir", str(self.state_dir)).stdout)
            if col_b["job"]["current_turn"] >= 2 and col_b["job"]["status"] == "completed":
                break
            time.sleep(0.3)
        self.assertEqual(col_b["job"]["current_turn"], 2)
        self.assertEqual(col_b["job"]["wake_count"], 1)

        # Second peer wake must be blocked by max_wakes=1
        p2 = json.loads(
            self._orch(
                "post", "--from", jid_a, "--to", jid_b, "--wake",
                "--body", "Second wake", "--state-dir", str(self.state_dir),
            ).stdout
        )
        self.assertFalse(p2["wake"]["woken"])
        self.assertIn("max_wakes_reached", p2["wake"]["reason"])

        # Broadcast --wake must be rejected
        bcast = self._orch(
            "post", "--from", jid_a, "--to", "all", "--wake",
            "--body", "No storms", "--state-dir", str(self.state_dir), check=False
        )
        self.assertNotEqual(bcast.returncode, 0)

        # Orchestrator inbox + ack
        self._orch(
            "post", "--from", jid_a, "--to", "orchestrator", "--kind", "blocker",
            "--body", "Need decision", "--state-dir", str(self.state_dir),
        )
        st1 = json.loads(self._orch("status", "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(st1["unread_board_messages"], 1)
        ibx = json.loads(self._orch("inbox", "--ack", "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(ibx["count"], 1)
        st2 = json.loads(self._orch("status", "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(st2["unread_board_messages"], 0)

        # Cleanup
        self._orch("wait", jid_a, "--state-dir", str(self.state_dir))
        self._orch("cleanup", jid_a, "--delete-branch", "--force", "--state-dir", str(self.state_dir))
        self._orch("cleanup", jid_b, "--delete-branch", "--force", "--state-dir", str(self.state_dir))

    def test_custom_pluggable_harnesses_json_and_text(self) -> None:
        mock_json_cli = _make_mock_cli(
            self.td,
            "mock-custom-json",
            """#!/usr/bin/env python3
import json, subprocess, sys
from pathlib import Path
prompt = sys.stdin.read()
is_resume = "--resume" in sys.argv
fname = "custom_t2.txt" if is_resume else "custom_t1.txt"
Path(fname).write_text(prompt, encoding="utf-8")
if Path(".git").exists():
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-m", fname], check=True, stdout=subprocess.DEVNULL)
print(json.dumps({
    "conv_id": "custom-sess-42",
    "reply": f"Custom JSON {fname}",
    "model_id": "custom-model-v1",
}))
""",
        )
        mock_text_cli = _make_mock_cli(
            self.td,
            "mock-custom-text",
            """#!/usr/bin/env python3
import sys
print("TEXT_OK:" + sys.argv[-1])
""",
        )
        cfg_path = self.td / "harnesses.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "harnesses": {
                        "my-json": {
                            "exe": str(mock_json_cli),
                            "prompt_via": "stdin",
                            "invoke": ["run", "--json"],
                            "resume": ["run", "--resume", "{session_id}", "--json"],
                            "model_args": ["--model", "{model}"],
                            "output_format": "json",
                            "session_id_keys": ["conv_id"],
                            "result_keys": ["reply"],
                            "model_keys": ["model_id"],
                        },
                        "my-text": {
                            "exe": str(mock_text_cli),
                            "prompt_via": "arg",
                            "invoke": ["--non-interactive"],
                            "output_format": "text",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        # discover lists both built-ins and custom harnesses
        disc = json.loads(self._orch("discover", "--harnesses-file", str(cfg_path)).stdout)
        self.assertIn("gemini", disc["harnesses"])
        self.assertIn("opencode", disc["harnesses"])
        self.assertTrue(disc["harnesses"]["my-json"]["available"])
        self.assertTrue(disc["harnesses"]["my-text"]["available"])

        # preflight both custom harnesses in parallel
        pf = json.loads(
            self._orch(
                "preflight", "my-json:custom-model-v1", "my-text", "--harnesses-file", str(cfg_path)
            ).stdout
        )
        self.assertTrue(pf["all_ok"], pf)

        # spawn + resume custom JSON harness (note: resume works WITHOUT passing --harnesses-file!)
        sp = json.loads(
            self._orch(
                "spawn",
                "--harness", "my-json",
                "--model", "custom-model-v1",
                "--harnesses-file", str(cfg_path),
                "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir),
                "--wait",
                "--prompt", "Turn 1 custom",
            ).stdout
        )
        self.assertEqual(sp["status"], "completed")
        jid = sp["job_id"]
        res = json.loads(
            self._orch(
                "resume", jid, "--wait", "--state-dir", str(self.state_dir), "--prompt", "Turn 2 custom"
            ).stdout
        )
        self.assertEqual(res["status"], "completed")
        col = json.loads(self._orch("collect", jid, "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(col["git_verification"]["commits_ahead"], 2)
        self.assertIn("Custom JSON custom_t2.txt", col["final_message"])
        self._orch("cleanup", jid, "--delete-branch", "--force", "--state-dir", str(self.state_dir))

        # spawn text-only harness in read-only mode
        sp_txt = json.loads(
            self._orch(
                "spawn",
                "--harness", "my-text",
                "--harnesses-file", str(cfg_path),
                "--read-only",
                "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir),
                "--wait",
                "--prompt", "HelloText",
            ).stdout
        )
        self.assertEqual(sp_txt["status"], "completed")
        col_txt = json.loads(
            self._orch("collect", sp_txt["job_id"], "--state-dir", str(self.state_dir)).stdout
        )
        self.assertIn("TEXT_OK:HelloText", col_txt["final_message"])

    def test_quota_rate_limit_cooldown_and_failover(self) -> None:
        mock_rl = _make_mock_cli(
            self.td,
            "mock-rl",
            """#!/usr/bin/env python3
import sys
sys.stderr.write("Error: HTTP 429 Too Many Requests - usage limit reached, try again in 15 minutes.\\n")
sys.exit(1)
""",
        )
        cfg_path = self.td / "rl_harnesses.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "harnesses": {
                        "rl-cli": {
                            "exe": str(mock_rl),
                            "prompt_via": "stdin",
                            "invoke": ["run"],
                            "output_format": "text",
                            "max_concurrent": 1,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        # 1. Spawn without fallback -> marks status=rate_limited and sets ~15m cooldown
        sp1 = self._orch(
            "spawn",
            "--harness", "rl-cli",
            "--harnesses-file", str(cfg_path),
            "--cwd", str(self.repo),
            "--state-dir", str(self.state_dir),
            "--wait",
            "--prompt", "Try task",
            check=False,
        )
        self.assertEqual(sp1.returncode, 1)
        sp1_json = json.loads(sp1.stdout)
        self.assertEqual(sp1_json["status"], "rate_limited")

        q1 = json.loads(
            self._orch("quota", "--harnesses-file", str(cfg_path), "--state-dir", str(self.state_dir)).stdout
        )
        self.assertFalse(q1["harnesses"]["rl-cli"]["available_now"])
        self.assertGreater(q1["harnesses"]["rl-cli"]["cooldown_remaining_s"], 800)

        # 2. Second spawn without fallback or --ignore-cooldown must fail fast
        blocked = self._orch(
            "spawn",
            "--harness", "rl-cli",
            "--harnesses-file", str(cfg_path),
            "--cwd", str(self.repo),
            "--state-dir", str(self.state_dir),
            "--prompt", "Blocked task",
            check=False,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("harness_unavailable", blocked.stderr)

        # 3. Clear cooldown, then spawn with --fallback claude:mock-opus -> live end-of-turn failover in same worktree!
        self._orch(
            "quota", "--clear", "rl-cli", "--harnesses-file", str(cfg_path), "--state-dir", str(self.state_dir)
        )
        sp_fb = json.loads(
            self._orch(
                "spawn",
                "--harness", "rl-cli",
                "--fallback", "claude:mock-opus",
                "--harnesses-file", str(cfg_path),
                "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir),
                "--wait",
                "--prompt", "Solve with failover",
            ).stdout
        )
        self.assertEqual(sp_fb["status"], "completed")
        self.assertEqual(sp_fb["harness"], "claude")
        self.assertEqual(len(sp_fb["failovers"]), 1)
        self.assertEqual(sp_fb["failovers"][0]["from_harness"], "rl-cli")
        self.assertEqual(sp_fb["failovers"][0]["to_harness"], "claude")

        # Verify claude usage tokens were recorded in quota ledger
        q2 = json.loads(
            self._orch("quota", "--harnesses-file", str(cfg_path), "--state-dir", str(self.state_dir)).stdout
        )
        self.assertGreaterEqual(q2["harnesses"]["claude"]["total_input_tokens"], 10)
        self.assertGreaterEqual(q2["harnesses"]["claude"]["turns_1h"], 1)

        # Cleanup worktrees
        self._orch("cleanup", sp1_json["job_id"], "--delete-branch", "--force", "--state-dir", str(self.state_dir))
        self._orch("cleanup", sp_fb["job_id"], "--delete-branch", "--force", "--state-dir", str(self.state_dir))

    def test_retry_on_limit_watchdog_merge_and_tables(self) -> None:
        # Stateful mock CLI: fails with 429 on call #1, succeeds on probe (#2) and retry (#3)
        counter_file = self.td / "flaky_count.txt"
        counter_file.write_text("0", encoding="utf-8")
        mock_flaky = _make_mock_cli(
            self.td,
            "mock-flaky",
            f"""#!/usr/bin/env python3
import json, subprocess, sys
from pathlib import Path
cf = Path({str(counter_file)!r})
n = int(cf.read_text(encoding="utf-8").strip()) + 1
cf.write_text(str(n), encoding="utf-8")
prompt = sys.stdin.read()
if n == 1:
    sys.stderr.write("HTTP 429 rate limit exceeded, try again in 5 hours\\n")
    sys.exit(1)
if "Reply with OK" in prompt:
    print(json.dumps({{"session_id": "probe-ok", "result": "OK", "is_error": False}}))
    sys.exit(0)
Path("recovered.txt").write_text(prompt, encoding="utf-8")
if Path(".git").exists():
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-m", "recovered work"], check=True, stdout=subprocess.DEVNULL)
print(json.dumps({{"session_id": "flaky-sess-1", "result": "Recovered OK", "is_error": False}}))
""",
        )
        cfg_path = self.td / "flaky_harnesses.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "harnesses": {
                        "flaky": {
                            "exe": str(mock_flaky),
                            "prompt_via": "stdin",
                            "invoke": ["run"],
                            "resume": ["run", "--resume", "{session_id}"],
                            "output_format": "json",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        # 1. Worker --retry-on-limit recovers after probe and commits
        sp = json.loads(
            self._orch(
                "spawn",
                "--harness", "flaky",
                "--harnesses-file", str(cfg_path),
                "--retry-on-limit",
                "--retry-interval", "1",
                "--max-retry-wait", "15",
                "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir),
                "--wait",
                "--prompt", "Do resilient task",
            ).stdout
        )
        self.assertEqual(sp["status"], "completed")
        jid = sp["job_id"]

        # 2. --table views on status and quota
        st_tbl = self._orch("status", "--table", "--state-dir", str(self.state_dir)).stdout
        self.assertIn("JOB_ID", st_tbl)
        self.assertIn(jid, st_tbl)
        q_tbl = self._orch("quota", "--table", "--harnesses-file", str(cfg_path), "--state-dir", str(self.state_dir)).stdout
        self.assertIn("HARNESS", q_tbl)
        self.assertIn("flaky", q_tbl)

        # 3. Safe merge --strategy cherry-pick --cleanup
        mg = json.loads(
            self._orch(
                "merge", jid, "--strategy", "cherry-pick", "--cleanup", "--state-dir", str(self.state_dir)
            ).stdout
        )
        self.assertTrue(mg["merged"])
        self.assertTrue(mg["cleaned"])
        self.assertEqual(mg["commits_merged"], 1)
        self.assertTrue((self.repo / "recovered.txt").is_file())

        # 4. Orchestrator watchdog (run-orchestrator) recovers across a simulated rate limit
        counter_file.write_text("0", encoding="utf-8")
        ro = json.loads(
            self._orch(
                "run-orchestrator",
                "--harness", "flaky",
                "--harnesses-file", str(cfg_path),
                "--retry-interval", "1",
                "--max-retry-wait", "15",
                "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir),
                "--prompt", "Orchestrate overnight",
            ).stdout
        )
        self.assertEqual(ro["status"], "completed")
        self.assertEqual(ro["attempts"], 2)

    def test_ui_server_endpoints(self) -> None:
        import http.server
        import threading
        import urllib.request

        scripts_dir = str(REPO_ROOT / "skill" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import ui_server

        # Spawn one job so overview & detail have live data
        sp = json.loads(
            self._orch(
                "spawn", "--harness", "claude", "--model", "mock-opus", "--name", "ui-worker",
                "--cwd", str(self.repo), "--state-dir", str(self.state_dir), "--wait", "--prompt", "UI test",
            ).stdout
        )
        jid = sp["job_id"]
        self._orch("quota", "--set-cooldown", "claude", "120", "--state-dir", str(self.state_dir))

        handler = ui_server.make_handler(self.state_dir, self.repo, None)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            # GET /
            html = urllib.request.urlopen(base + "/").read().decode("utf-8")
            self.assertIn("Coalition Mission Control", html)

            # GET /api/overview
            ov = json.loads(urllib.request.urlopen(base + "/api/overview").read().decode("utf-8"))
            self.assertEqual(len(ov["jobs"]), 1)
            self.assertEqual(ov["jobs"][0]["job_id"], jid)

            # GET /api/jobs/<jid>
            det = json.loads(urllib.request.urlopen(f"{base}/api/jobs/{jid}").read().decode("utf-8"))
            self.assertEqual(det["job"]["job_id"], jid)
            self.assertIn("Done turn 1", det["final_message"])

            # POST /api/board/post
            req = urllib.request.Request(
                base + "/api/board/post",
                data=json.dumps({"to": "all", "kind": "note", "body": "Hello from UI"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            post_res = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
            self.assertTrue(post_res["ok"])

            # POST /api/quota/claude/clear
            req2 = urllib.request.Request(base + "/api/quota/claude/clear", data=b"{}", method="POST")
            clr_res = json.loads(urllib.request.urlopen(req2).read().decode("utf-8"))
            self.assertTrue(clr_res["ok"])

            ov2 = json.loads(urllib.request.urlopen(base + "/api/overview").read().decode("utf-8"))
            self.assertEqual(len(ov2["board"]), 1)
            claude_q = [q for q in ov2["quota"] if q["harness"] == "claude"][0]
            self.assertEqual(claude_q["cooldown_remaining_s"], 0)
        finally:
            srv.shutdown()
            srv.server_close()
            self._orch("cleanup", jid, "--delete-branch", "--force", "--state-dir", str(self.state_dir))

    def test_stream_json_codex_error_and_leading_global_flags(self) -> None:
        # 1. Leading --cwd / --state-dir before subcommand must parse cleanly
        st = json.loads(
            self._orch("--cwd", str(self.repo), "--state-dir", str(self.state_dir), "status").stdout
        )
        self.assertEqual(st["jobs"], [])

        # 2. Claude stream-json preserves session_id & model even when terminated early (no result event)
        stream_claude = _make_mock_cli(
            self.td,
            "mock-claude-stream",
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "prompt = sys.stdin.read()\n"
            "print(json.dumps({'type':'system','subtype':'init','session_id':'sess-stream-99','model':'mock-opus-5-5'}), flush=True)\n"
            "if 'TIMEOUT_ME' in prompt:\n"
            "    time.sleep(10)\n"
            "print(json.dumps({'type':'assistant','session_id':'sess-stream-99','message':{'model':'mock-opus-5-5','content':[{'type':'text','text':'Streaming hello'}]}}), flush=True)\n"
            "print(json.dumps({'type':'result','subtype':'success','session_id':'sess-stream-99','is_error':False,'result':'Stream OK','modelUsage':{'mock-opus-5-5':{'inputTokens':12,'outputTokens':5}}}), flush=True)\n",
        )
        self.env["COALITION_CLAUDE_BIN"] = str(stream_claude)

        sp = json.loads(
            self._orch(
                "spawn", "--harness", "claude", "--model", "mock-opus-5-5",
                "--name", "stream-timeout", "--timeout", "1", "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir), "--prompt", "TIMEOUT_ME",
            ).stdout
        )
        jid = sp["job_id"]
        self._orch("wait", jid, "--state-dir", str(self.state_dir), "--timeout", "15")
        col = json.loads(self._orch("collect", jid, "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(col["job"]["status"], "timed_out")
        self.assertEqual(col["job"]["session_id"], "sess-stream-99")
        self.assertEqual(col["job"]["model_reported"], "mock-opus-5-5")
        self._orch("cleanup", jid, "--delete-branch", "--force", "--state-dir", str(self.state_dir))

        # 3. Codex turn.failed error message is captured & surfaced in collect
        err_codex = _make_mock_cli(
            self.td,
            "mock-codex-err",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "_ = sys.stdin.read()\n"
            "print(json.dumps({'type':'thread.started','thread_id':'th-err-1'}))\n"
            "print(json.dumps({'type':'error','message':'Policy refusal details'}))\n"
            "print(json.dumps({'type':'turn.failed','error':{'message':'Turn failed due to guardrail'}}))\n"
            "sys.exit(1)\n",
        )
        self.env["COALITION_CODEX_BIN"] = str(err_codex)
        sp2 = json.loads(
            self._orch(
                "spawn", "--harness", "codex", "--model", "mock-astra",
                "--name", "codex-err", "--cwd", str(self.repo),
                "--state-dir", str(self.state_dir), "--prompt", "hi",
            ).stdout
        )
        jid2 = sp2["job_id"]
        self._orch("wait", jid2, "--state-dir", str(self.state_dir), "--timeout", "15")
        col2 = json.loads(self._orch("collect", jid2, "--state-dir", str(self.state_dir)).stdout)
        self.assertEqual(col2["job"]["status"], "failed")
        self.assertEqual(col2["error_message"], "Turn failed due to guardrail")
        self.assertEqual(col2["turn_result"]["error_message"], "Turn failed due to guardrail")
        self._orch("cleanup", jid2, "--delete-branch", "--force", "--state-dir", str(self.state_dir))


if __name__ == "__main__":
    unittest.main()
