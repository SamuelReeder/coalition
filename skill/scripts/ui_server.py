#!/usr/bin/env python3
"""Zero-dependency local Mission Control HTTP server for Coalition.

Binds to 127.0.0.1 by default and exposes read/control endpoints backed by the
exact same locked state files (`job.json`, `quota.json`, `board.jsonl`) as
`orchestrate.py`.
"""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import urllib.parse
import webbrowser
from typing import Any

# Ensure sibling orchestrate.py is importable
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import orchestrate as orch  # noqa: E402

UI_INDEX = SCRIPTS_DIR.parent / "ui" / "index.html"


def _read_tail(path: Path, max_lines: int = 120) -> str:
    if not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def _run_orch_subcmd(argv: list[str]) -> tuple[int, str, str]:
    res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "orchestrate.py"), *argv],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return res.returncode, res.stdout, res.stderr


def build_overview(state_dir: Path, repo_root: Path | None, harnesses_file: str | None) -> dict[str, Any]:
    reg = orch.load_harness_registry(repo_root=repo_root, harnesses_file=harnesses_file)
    jobs: list[dict[str, Any]] = []
    for jid in orch._list_job_ids(state_dir):
        jpath = state_dir / "jobs" / jid / "job.json"
        if not jpath.is_file():
            continue
        try:
            j = orch.read_json(jpath)
        except Exception:
            continue
        if j.get("status") in ("starting", "running", "waiting_for_limit"):
            sup = j.get("supervisor_pid")
            if sup and not orch.pid_alive(sup):
                j["status"] = "failed"
                j["error"] = "supervisor exited"
        gv = j.get("git_verification") or {}
        jobs.append(
            {
                "job_id": j["job_id"],
                "name": j.get("name") or j["job_id"],
                "harness": j.get("harness"),
                "model": j.get("model_reported") or j.get("model"),
                "model_mismatch": bool(j.get("model_mismatch", False)),
                "status": j.get("status"),
                "turn": j.get("current_turn", 1),
                "wake_count": j.get("wake_count", 0),
                "max_wakes": j.get("max_wakes", 0),
                "retry_probes": j.get("retry_probes", 0),
                "failovers": len(j.get("failovers") or []),
                "elapsed_s": j.get("elapsed_s"),
                "branch": j.get("branch"),
                "commits_ahead": gv.get("commits_ahead"),
                "dirty_files": gv.get("dirty_file_count"),
                "worktree_cleaned": bool(j.get("worktree_cleaned", False)),
                "updated_at": j.get("updated_at"),
                "created_at": j.get("created_at"),
            }
        )
    jobs.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)

    q_data = orch._load_quota_unlocked(state_dir)
    all_h = sorted(set(reg.keys()) | set(q_data.get("harnesses", {}).keys()))
    quota: list[dict[str, Any]] = []
    for h in all_h:
        ev = orch.evaluate_harness_quota(state_dir, h, adapter=reg.get(h))
        ev["installed"] = bool(orch.resolve_harness_exe(h, adapter=reg.get(h)))
        quota.append(ev)

    board_msgs = orch._read_board_unlocked(state_dir)[-100:]
    unread_orch = len(orch.board_unread_for(state_dir, "orchestrator", include_all=True))

    return {
        "state_dir": str(state_dir),
        "repo_root": str(repo_root) if repo_root else None,
        "jobs": jobs,
        "quota": quota,
        "board": board_msgs,
        "unread_orchestrator": unread_orch,
    }


def build_job_detail(state_dir: Path, job_id: str) -> dict[str, Any] | None:
    job_dir = state_dir / "jobs" / job_id
    job_path = job_dir / "job.json"
    if not job_path.is_file():
        return None
    job = orch.read_json(job_path)
    turn_idx = max(1, int(job.get("current_turn", 1)))
    turn_dir = job_dir / "turns" / f"turn-{turn_idx:03d}"
    result_path = turn_dir / "result.json"
    cwd = Path(job["cwd"])
    live_git = orch.git_verify_state(cwd, job.get("base_commit")) if cwd.exists() else {"exists": False}
    job_compact = {k: v for k, v in job.items() if k not in ("git_verification", "adapter")}
    turn_result = orch.read_json(result_path) if result_path.is_file() else None
    if isinstance(turn_result, dict):
        turn_result = {k: v for k, v in turn_result.items() if k != "git_verification"}
    return {
        "job": job_compact,
        "turn_result": turn_result,
        "git_verification": live_git,
        "final_message": _read_tail(turn_dir / "final_message.txt", 400),
        "stdout_tail": _read_tail(turn_dir / "stdout.log", 150),
        "stderr_tail": _read_tail(turn_dir / "stderr.log", 150),
    }


def make_handler(state_dir: Path, repo_root: Path | None, harnesses_file: str | None) -> type[BaseHTTPRequestHandler]:
    class CoalitionUIHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Keep terminal quiet unless debugging
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html_bytes: bytes) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html_bytes)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 262144))
            try:
                obj = json.loads(raw.decode("utf-8"))
                return obj if isinstance(obj, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                if not UI_INDEX.is_file():
                    self._send_json(500, {"error": f"UI template missing: {UI_INDEX}"})
                    return
                self._send_html(UI_INDEX.read_bytes())
                return
            if path == "/api/overview":
                self._send_json(200, build_overview(state_dir, repo_root, harnesses_file))
                return
            if path.startswith("/api/jobs/"):
                jid = urllib.parse.unquote(path[len("/api/jobs/") :]).strip("/")
                detail = build_job_detail(state_dir, jid)
                if detail is None:
                    self._send_json(404, {"error": f"Job not found: {jid}"})
                    return
                self._send_json(200, detail)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()

            if path == "/api/board/post":
                to = str(body.get("to") or "all").strip()
                msg = str(body.get("body") or "").strip()
                kind = str(body.get("kind") or "note").strip()
                wake = bool(body.get("wake", False))
                if not msg:
                    self._send_json(400, {"error": "body is required"})
                    return
                cmd = ["post", "--to", to, "--kind", kind, "--body", msg, "--state-dir", str(state_dir)]
                if wake:
                    cmd.append("--wake")
                rc, out, err = _run_orch_subcmd(cmd)
                self._send_json(200 if rc == 0 else 400, {"ok": rc == 0, "stdout": out, "stderr": err})
                return

            if path.startswith("/api/quota/") and path.endswith("/clear"):
                h = urllib.parse.unquote(path[len("/api/quota/") : -len("/clear")]).strip("/")
                orch._clear_harness_cooldown(state_dir, h)
                self._send_json(200, {"ok": True, "harness": h})
                return

            if path.startswith("/api/jobs/"):
                parts = [urllib.parse.unquote(p) for p in path[len("/api/jobs/") :].strip("/").split("/")]
                if len(parts) == 2:
                    jid, action = parts
                    if action == "kill":
                        rc, out, err = _run_orch_subcmd(["kill", jid, "--state-dir", str(state_dir)])
                        self._send_json(200 if rc == 0 else 400, {"ok": rc == 0, "stdout": out, "stderr": err})
                        return
                    if action == "cleanup":
                        cmd = ["cleanup", jid, "--delete-branch", "--state-dir", str(state_dir)]
                        if body.get("force"):
                            cmd.append("--force")
                        rc, out, err = _run_orch_subcmd(cmd)
                        self._send_json(200 if rc == 0 else 400, {"ok": rc == 0, "stdout": out, "stderr": err})
                        return
                    if action == "merge":
                        strat = str(body.get("strategy") or "cherry-pick")
                        cmd = ["merge", jid, "--strategy", strat, "--state-dir", str(state_dir)]
                        if body.get("cleanup", True):
                            cmd.append("--cleanup")
                        rc, out, err = _run_orch_subcmd(cmd)
                        self._send_json(200 if rc == 0 else 400, {"ok": rc == 0, "stdout": out, "stderr": err})
                        return
                    if action == "resume":
                        prompt = str(body.get("prompt") or "").strip()
                        if not prompt:
                            self._send_json(400, {"error": "prompt is required"})
                            return
                        rc, out, err = _run_orch_subcmd(
                            ["resume", jid, "--prompt", prompt, "--state-dir", str(state_dir)]
                        )
                        self._send_json(200 if rc == 0 else 400, {"ok": rc == 0, "stdout": out, "stderr": err})
                        return

            self._send_json(404, {"error": "unknown endpoint"})

    return CoalitionUIHandler


def serve(
    *,
    state_dir: Path,
    repo_root: Path | None,
    harnesses_file: str | None = None,
    host: str = "127.0.0.1",
    port: int = 7842,
    open_browser: bool = True,
) -> None:
    handler_cls = make_handler(state_dir, repo_root, harnesses_file)
    server = ThreadingHTTPServer((host, port), handler_cls)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    print(f"Coalition Mission Control listening at {url}")
    print(f"State dir: {state_dir}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Coalition Mission Control.")
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Coalition Mission Control web dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7842)
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--harnesses-file", default=None)
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()

    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    repo_root = orch.git_repo_root(cwd)
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else orch.default_state_dir(repo_root or cwd)
    )
    serve(
        state_dir=state_dir,
        repo_root=repo_root,
        harnesses_file=args.harnesses_file,
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
