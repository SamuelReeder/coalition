#!/usr/bin/env python3
"""Cross-platform multi-harness worker orchestrator for agy, claude, and codex.

Capabilities:
- Auto-discovery of agy, claude, and codex executables (Linux/WSL & Windows)
- Parallel preflight verification of pinned models and permissions
- Automatic git worktree isolation per worker with SHA/diff mutation verification
- Async parallel dispatch via detached supervisor with hard wall-clock timeouts
  and process-tree termination
- Session resume / multi-turn follow-ups on existing workers
- Shared inter-agent message board (post, inbox, board) with opt-in, budgeted
  peer wakeups (--wake) and coalesced end-of-turn delivery
- Wait (--all or --any), status (--active), logs, collect, kill, cleanup, prune
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import ctypes
import datetime as dt
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

IS_WINDOWS = platform.system() == "Windows"
IS_LINUX = platform.system() == "Linux"

if IS_WINDOWS:
    import msvcrt
else:
    import fcntl

MAX_BOARD_BODY_BYTES = 8192
MAX_WAKE_HOPS = 3

TERSE_CONTRACT = (
    "\n\n---\n"
    "Response & diff contract: Be terse — facts first, no filler or recap. "
    "Follow minimal-diff discipline (reuse existing helpers, no speculative abstractions, "
    "keep error handling and tests). Keep code, paths, SHAs, commands, and errors verbatim. "
    "End with: base/head SHA (if git), files changed, exact test command + pass/fail counts, "
    "and remaining unknowns."
)

# ---------------------------------------------------------------------------
# Helpers: time, cross-platform file locking, atomic JSON I/O, process control
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout_s: float = 15.0) -> Iterator[None]:
    """Cross-platform exclusive file lock using flock (POSIX) or msvcrt (Windows)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    deadline = time.monotonic() + timeout_s
    acquired = False
    try:
        while True:
            try:
                if IS_WINDOWS:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if IS_WINDOWS:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{secrets.token_hex(3)}")
    payload = json.dumps(data, indent=2, sort_keys=False) + "\n"
    tmp.write_text(payload, encoding="utf-8")
    for attempt in range(8):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if not IS_WINDOWS or attempt == 7:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            time.sleep(0.05 * (attempt + 1))


def read_json(path: Path) -> dict[str, Any]:
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (PermissionError, json.JSONDecodeError):
            if attempt == 4:
                raise
            time.sleep(0.04 * (attempt + 1))
    raise RuntimeError(f"Unreachable read_json failure: {path}")


def slugify(text: str, max_len: int = 32) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip()).strip("-").lower()
    return (s[:max_len] or "job").rstrip("-")


def default_state_dir(repo_or_cwd: Path) -> Path:
    env_override = os.environ.get("COALITION_STATE_DIR") or os.environ.get("MHO_STATE_DIR")
    if env_override:
        return Path(env_override).expanduser().resolve()
    resolved = repo_or_cwd.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:10]
    slug = slugify(resolved.name, 24)
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "coalition"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "coalition"
    return base / f"{slug}-{digest}"


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if IS_WINDOWS:
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    else:
        # Try reaping if it happens to be a direct child (avoids zombies in --wait)
        try:
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
            if waited_pid == pid:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # On Linux, treat zombie ('Z') processes as dead
        if IS_LINUX:
            try:
                stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_txt.rfind(")")
                if rparen != -1:
                    state = stat_txt[rparen + 2 : rparen + 3]
                    if state == "Z":
                        return False
            except OSError:
                return False
        return True


def kill_process_tree(pid: int) -> None:
    if not pid or pid <= 0:
        return
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        pgid: int | None = None
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return
        except OSError:
            pgid = None

        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            time.sleep(0.5)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Pluggable Harness Registry & CLI discovery
# ---------------------------------------------------------------------------

BUILTIN_HARNESSES: dict[str, dict[str, Any]] = {
    "agy": {
        "exe": "agy",
        "native": True,
        "skill_dir": "~/.gemini/config/skills/coalition",
    },
    "claude": {
        "exe": "claude",
        "native": True,
        "skill_dir": "~/.claude/skills/coalition",
    },
    "codex": {
        "exe": "codex",
        "native": True,
        "skill_dir": "~/.codex/skills/coalition",
    },
    "gemini": {
        "exe": "gemini",
        "prompt_via": "stdin",
        "invoke": ["-p", "", "--output-format", "json", "--yolo"],
        "resume": ["-p", "", "--resume", "{session_id}", "--output-format", "json", "--yolo"],
        "model_args": ["--model", "{model}"],
        "read_only_args": ["--approval-mode", "plan"],
        "output_format": "json",
        "session_id_keys": ["session_id", "sessionId", "id"],
        "result_keys": ["response", "result", "text", "output"],
        "model_keys": ["model", "model_id"],
        "skill_dir": "~/.gemini/skills/coalition",
    },
    "opencode": {
        "exe": "opencode",
        "prompt_via": "arg",
        "invoke": ["run", "--format", "json"],
        "resume": ["run", "--session", "{session_id}", "--format", "json"],
        "model_args": ["--model", "{model}"],
        "output_format": "jsonl",
        "session_id_keys": ["sessionID", "session_id", "id"],
        "result_keys": ["text", "content", "result", "response"],
        "model_keys": ["model", "modelID", "model_id"],
        "skill_dir": "~/.config/opencode/skills/coalition",
    },
    "copilot": {
        "exe": "copilot",
        "prompt_via": "flag",
        "prompt_flag": "-p",
        "invoke": ["--allow-all-tools"],
        "model_args": ["--model", "{model}"],
        "output_format": "text",
        "skill_dir": "~/.copilot/skills/coalition",
    },
}


def default_user_harnesses_path() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "coalition"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "coalition"
    return base / "harnesses.json"


def load_harness_registry(
    repo_root: Path | None = None, harnesses_file: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load built-in harnesses merged with user, repo, env, and CLI harnesses.json."""
    reg: dict[str, dict[str, Any]] = {
        name: {**cfg, "source": "builtin"} for name, cfg in BUILTIN_HARNESSES.items()
    }
    sources: list[Path] = [default_user_harnesses_path()]
    if repo_root:
        sources.append(repo_root / ".coalition" / "harnesses.json")
    env_file = os.environ.get("COALITION_HARNESSES_FILE")
    if env_file:
        sources.append(Path(env_file).expanduser())
    if harnesses_file:
        sources.append(Path(harnesses_file).expanduser())

    for src in sources:
        if not src.is_file():
            continue
        raw = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise SystemExit(f"Invalid harnesses config in {src}: expected a JSON object")
        entries = raw.get("harnesses") if isinstance(raw.get("harnesses"), dict) else raw
        for name, cfg in entries.items():
            if not isinstance(cfg, dict):
                continue
            key = name.strip().lower()
            merged = {**reg.get(key, {}), **cfg, "source": str(src)}
            # If a user overrides a native harness with custom invoke args, disable native shortcut
            if "invoke" in cfg and "native" not in cfg:
                merged["native"] = False
            reg[key] = merged
    return reg


def _windows_candidates(harness: str, exe_name: str) -> list[Path]:
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    roaming_app = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    if harness == "agy":
        return [
            local_app / "Microsoft" / "WinGet" / "Links" / "agy.exe",
            home / ".local" / "bin" / "agy.exe",
            local_app / "Programs" / "Antigravity" / "agy.exe",
        ]
    if harness == "claude":
        return [
            home / ".local" / "bin" / "claude.exe",
            local_app / "Programs" / "claude" / "claude.exe",
            roaming_app / "npm" / "claude.cmd",
        ]
    if harness == "codex":
        return [
            local_app / "Programs" / "OpenAI" / "Codex" / "codex.exe",
            home / ".local" / "bin" / "codex.exe",
            roaming_app / "npm" / "codex.cmd",
        ]
    return [
        home / ".local" / "bin" / f"{exe_name}.exe",
        local_app / "Microsoft" / "WinGet" / "Links" / f"{exe_name}.exe",
        roaming_app / "npm" / f"{exe_name}.cmd",
    ]


def _posix_candidates(exe_name: str) -> list[Path]:
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / exe_name,
        Path("/usr/local/bin") / exe_name,
        Path("/usr/bin") / exe_name,
    ]
    nvm_dir = home / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        for ver in sorted(nvm_dir.iterdir(), reverse=True):
            candidates.append(ver / "bin" / exe_name)
    return candidates


def resolve_harness_exe(harness: str, adapter: dict[str, Any] | None = None) -> str | None:
    env_key = re.sub(r"[^A-Z0-9]+", "_", harness.upper())
    env_val = os.environ.get(f"COALITION_{env_key}_BIN") or os.environ.get(f"MHO_{env_key}_BIN")
    if env_val:
        p = Path(env_val).expanduser()
        if p.exists():
            return str(p)
    exe_spec = str((adapter or {}).get("exe") or harness)
    exe_path = Path(exe_spec).expanduser()
    if exe_path.is_file():
        return str(exe_path.resolve())
    found = shutil.which(exe_spec)
    if IS_WINDOWS:
        # Prefer native .exe over .cmd shims (avoids cmd.exe 8KB limit & metachar issues)
        if found and found.lower().endswith(".exe"):
            return found
        for c in _windows_candidates(harness, exe_spec):
            if c.is_file() and c.suffix.lower() == ".exe":
                return str(c)
        if found:
            return found
        for c in _windows_candidates(harness, exe_spec):
            if c.is_file():
                return str(c)
        return None
    if found:
        return found
    for c in _posix_candidates(exe_spec):
        if c.is_file():
            return str(c)
    return None


def probe_version(exe: str) -> str | None:
    try:
        res = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
        out = (res.stdout or res.stderr).strip().splitlines()
        return out[0].strip() if out else None
    except Exception as exc:
        return f"error: {exc}"


# ---------------------------------------------------------------------------
# Git helpers (worktree-aware canonical repo root!)
# ---------------------------------------------------------------------------


def git_run(args: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
    )


def git_repo_root(path: Path) -> Path | None:
    """Return canonical main repository root, even when called inside a linked worktree."""
    res = git_run(["rev-parse", "--git-common-dir"], cwd=path)
    if res.returncode == 0 and res.stdout.strip():
        common = Path(res.stdout.strip())
        if not common.is_absolute():
            common = (path / common).resolve()
        else:
            common = common.resolve()
        if common.name == ".git":
            return common.parent
        # Bare repo fallback
        return common
    res2 = git_run(["rev-parse", "--show-toplevel"], cwd=path)
    if res2.returncode == 0 and res2.stdout.strip():
        return Path(res2.stdout.strip()).resolve()
    return None


def git_head_sha(path: Path) -> str | None:
    res = git_run(["rev-parse", "HEAD"], cwd=path)
    return res.stdout.strip() if res.returncode == 0 else None


def git_verify_state(cwd: Path, base_commit: str | None) -> dict[str, Any]:
    if not git_repo_root(cwd):
        return {"is_git": False}
    head = git_head_sha(cwd)
    status_res = git_run(["status", "--porcelain"], cwd=cwd)
    dirty_lines = [line for line in status_res.stdout.splitlines() if line.strip()]
    info: dict[str, Any] = {
        "is_git": True,
        "base_commit": base_commit,
        "head_commit": head,
        "dirty_file_count": len(dirty_lines),
        "dirty_files": dirty_lines[:50],
    }
    if base_commit and head:
        ahead_res = git_run(["rev-list", "--count", f"{base_commit}..{head}"], cwd=cwd)
        if ahead_res.returncode == 0:
            try:
                info["commits_ahead"] = int(ahead_res.stdout.strip())
            except ValueError:
                info["commits_ahead"] = 0
        diff_res = git_run(["diff", "--stat", base_commit], cwd=cwd)
        info["diff_stat"] = diff_res.stdout.strip()
        log_res = git_run(["log", "--oneline", f"{base_commit}..{head}"], cwd=cwd)
        info["new_commits"] = [l for l in log_res.stdout.splitlines() if l.strip()]
    return info


def create_worktree(repo_root: Path, wt_path: Path, branch: str, base_ref: str) -> str:
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    res = git_run(["worktree", "add", "-b", branch, str(wt_path), base_ref], cwd=repo_root)
    if res.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {res.stderr.strip() or res.stdout.strip()}")
    sha = git_head_sha(wt_path)
    if not sha:
        raise RuntimeError("Could not determine HEAD SHA of newly created worktree")
    return sha


# ---------------------------------------------------------------------------
# Harness command construction, argv redaction & output parsing
# ---------------------------------------------------------------------------


def _expand_template(tokens: list[str], mapping: dict[str, str]) -> list[str]:
    out: list[str] = []
    for tok in tokens:
        s = str(tok)
        for k, v in mapping.items():
            s = s.replace("{" + k + "}", v)
        out.append(s)
    return out


def build_harness_command(
    *,
    harness: str,
    exe: str,
    prompt: str,
    cwd: Path,
    turn_dir: Path,
    model: str | None,
    effort: str | None,
    timeout_s: int,
    session_id: str | None,
    extra_args: list[str],
    skip_git_check: bool = False,
    read_only: bool = False,
    adapter: dict[str, Any] | None = None,
) -> tuple[list[str], str | None]:
    """Return (argv, stdin_text) for the given harness and turn."""
    use_native = (adapter or {}).get("native", harness in ("codex", "claude", "agy"))

    if use_native and harness == "codex":
        last_msg_path = turn_dir / "codex_last_message.txt"
        perm_flags = ["-s", "read-only"] if read_only else ["--dangerously-bypass-approvals-and-sandbox"]
        if session_id:
            argv = [exe, "exec", "resume"]
            if model:
                argv += ["-m", model]
            if effort:
                argv += ["-c", f'model_reasoning_effort="{effort}"']
            argv += [*perm_flags, "--json", "-o", str(last_msg_path)]
            if skip_git_check:
                argv.append("--skip-git-repo-check")
            argv += extra_args
            argv += [session_id, "-"]
        else:
            argv = [exe, "exec", "-C", str(cwd)]
            if model:
                argv += ["-m", model]
            if effort:
                argv += ["-c", f'model_reasoning_effort="{effort}"']
            argv += [*perm_flags, "--json", "-o", str(last_msg_path)]
            if skip_git_check:
                argv.append("--skip-git-repo-check")
            argv += extra_args
            argv.append("-")
        return argv, prompt

    if use_native and harness == "claude":
        argv = [exe, "-p"]
        if session_id:
            argv += ["--resume", session_id]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if read_only:
            argv += ["--permission-mode", "plan", "--output-format", "stream-json", "--verbose"]
        else:
            argv += ["--dangerously-skip-permissions", "--output-format", "stream-json", "--verbose"]
        argv += extra_args
        return argv, prompt

    if use_native and harness == "agy":
        effective_prompt = prompt
        # Avoid Windows command-line limits (32KB CreateProcess / 8KB .cmd shim)
        max_inline = 4000 if (IS_WINDOWS and exe.lower().endswith(".cmd")) else 20000
        if IS_WINDOWS and len(prompt) > max_inline:
            prompt_file = turn_dir / "prompt_input.md"
            prompt_file.write_text(prompt, encoding="utf-8")
            effective_prompt = (
                f"Read and execute the complete task instructions in {prompt_file}. "
                "Do not skip any requirements."
            )
        argv = [exe, "-p", effective_prompt]
        if session_id:
            argv += ["--resume", session_id]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        argv += [
            "--mode",
            "plan" if read_only else "auto",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--print-timeout",
            f"{timeout_s}s",
        ]
        argv += extra_args
        return argv, None

    # Declarative adapter (built-in gemini/opencode/copilot or custom harnesses.json)
    cfg = adapter or BUILTIN_HARNESSES.get(harness)
    if not cfg:
        raise ValueError(f"Unknown harness '{harness}'. Register it in harnesses.json.")

    prompt_via = str(cfg.get("prompt_via", "stdin")).lower()
    effective_prompt = prompt
    if prompt_via in ("arg", "flag") and IS_WINDOWS:
        max_inline = 4000 if exe.lower().endswith(".cmd") else 20000
        if len(prompt) > max_inline:
            prompt_file = turn_dir / "prompt_input.md"
            prompt_file.write_text(prompt, encoding="utf-8")
            effective_prompt = (
                f"Read and execute the complete task instructions in {prompt_file}. "
                "Do not skip any requirements."
            )

    mapping = {
        "cwd": str(cwd),
        "model": model or "",
        "effort": effort or "",
        "timeout": str(timeout_s),
        "session_id": session_id or "",
        "prompt": effective_prompt,
    }
    if session_id and cfg.get("resume"):
        base_tokens = list(cfg["resume"])
    else:
        base_tokens = list(cfg.get("invoke") or [])

    has_prompt_placeholder = any("{prompt}" in str(t) for t in base_tokens)
    argv = [exe, *_expand_template(base_tokens, mapping)]
    if model and cfg.get("model_args"):
        argv += _expand_template(list(cfg["model_args"]), mapping)
    if effort and cfg.get("effort_args"):
        argv += _expand_template(list(cfg["effort_args"]), mapping)
    if read_only and cfg.get("read_only_args"):
        argv += _expand_template(list(cfg["read_only_args"]), mapping)
    argv += extra_args

    if prompt_via == "stdin":
        return argv, prompt
    if prompt_via == "flag":
        if not has_prompt_placeholder:
            argv += [str(cfg.get("prompt_flag", "-p")), effective_prompt]
        return argv, None
    if prompt_via == "arg":
        if not has_prompt_placeholder:
            argv.append(effective_prompt)
        return argv, None
    raise ValueError(f"Unsupported prompt_via '{prompt_via}' for harness '{harness}'")


def redact_argv(argv: list[str]) -> list[str]:
    """Redact inline prompt strings so result.json stays compact."""
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-p", "--prompt") and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            out.append(tok)
            out.append(f"<prompt: {len(argv[i + 1])} chars>")
            i += 2
            continue
        if len(tok) > 300 and i > 0:
            out.append(f"<arg: {len(tok)} chars>")
        else:
            out.append(tok)
        i += 1
    return out


def _extract_last_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Try single-line JSON from the end
    for line in reversed(stripped.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    # Fallback: multi-line JSON object preceded by non-JSON log lines
    decoder = json.JSONDecoder()
    starts = [m.start() for m in re.finditer(r"(?:^|\n)\{", stripped)]
    for pos in reversed(starts):
        idx = pos + 1 if stripped[pos] == "\n" else pos
        try:
            obj, _ = decoder.raw_decode(stripped, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def check_model_mismatch(requested: str | None, reported: str | None) -> bool:
    if not requested or not reported:
        return False
    req = requested.strip().lower()
    # reported may be comma-separated (e.g. Claude modelUsage keys)
    rep_tokens = [t.strip().lower() for t in reported.split(",") if t.strip()]
    for tok in rep_tokens:
        if req == tok or req in tok or tok in req:
            return False
    return True


def parse_harness_output(
    harness: str, stdout_text: str, turn_dir: Path, adapter: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Extract session_id, model_reported, final_text, is_error, error_message, parse_ok."""
    parsed: dict[str, Any] = {
        "session_id": None,
        "model_reported": None,
        "final_text": "",
        "is_error": False,
        "error_message": None,
        "parse_ok": False,
    }
    cfg = adapter or BUILTIN_HARNESSES.get(harness) or {}
    use_native = cfg.get("native", harness in ("codex", "claude", "agy"))

    if use_native and harness == "codex":
        last_msg_path = turn_dir / "codex_last_message.txt"
        events: list[dict[str, Any]] = []
        for line in stdout_text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
                if isinstance(ev, dict):
                    events.append(ev)
            except json.JSONDecodeError:
                continue
        if events:
            parsed["parse_ok"] = True
        last_agent_text = ""
        for ev in events:
            ev_type = ev.get("type", "")
            if ev_type == "thread.started" and ev.get("thread_id"):
                parsed["session_id"] = ev["thread_id"]
            if not parsed["session_id"]:
                for k in ("thread_id", "session_id", "conversation_id"):
                    if ev.get(k):
                        parsed["session_id"] = ev[k]
                        break
            if ev.get("model") and not parsed["model_reported"]:
                parsed["model_reported"] = str(ev["model"])
            if ev_type in ("error", "turn.failed"):
                parsed["is_error"] = True
                err_obj = ev.get("error")
                msg = (
                    err_obj.get("message")
                    if isinstance(err_obj, dict) and err_obj.get("message")
                    else ev.get("message")
                )
                if isinstance(msg, str) and msg.strip():
                    parsed["error_message"] = msg.strip()
            if ev_type == "turn.completed" and isinstance(ev.get("usage"), dict):
                u = ev["usage"]
                parsed["usage"] = {
                    "input_tokens": int(u.get("input_tokens") or 0),
                    "output_tokens": int(u.get("output_tokens") or 0),
                    "cached_tokens": int(u.get("cached_input_tokens") or 0),
                }
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    last_agent_text = txt
        if last_msg_path.is_file():
            file_txt = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
            if file_txt:
                last_agent_text = file_txt
        parsed["final_text"] = last_agent_text
        return parsed

    if use_native and harness == "claude":
        # Support both streaming JSONL (--output-format stream-json --verbose) and single JSON.
        events = []
        for line in stdout_text.splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
                if isinstance(ev, dict):
                    events.append(ev)
            except json.JSONDecodeError:
                continue
        if events and any(ev.get("type") in ("system", "assistant", "result", "rate_limit_event") for ev in events):
            parsed["parse_ok"] = True
            last_assistant_text = ""
            result_ev: dict[str, Any] | None = None
            for ev in events:
                if ev.get("session_id") and not parsed["session_id"]:
                    parsed["session_id"] = str(ev["session_id"])
                if ev.get("type") == "system" and ev.get("model") and not parsed["model_reported"]:
                    parsed["model_reported"] = str(ev["model"])
                if ev.get("type") == "assistant":
                    msg_obj = ev.get("message")
                    if isinstance(msg_obj, dict):
                        if msg_obj.get("model") and not parsed["model_reported"]:
                            parsed["model_reported"] = str(msg_obj["model"])
                        content = msg_obj.get("content")
                        if isinstance(content, list):
                            parts = [
                                str(blk.get("text"))
                                for blk in content
                                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text")
                            ]
                            if parts:
                                last_assistant_text = "\n".join(parts)
                if ev.get("type") == "result":
                    result_ev = ev
            if result_ev is not None:
                if result_ev.get("session_id"):
                    parsed["session_id"] = str(result_ev["session_id"])
                parsed["final_text"] = str(result_ev.get("result") or last_assistant_text or "")
                parsed["is_error"] = bool(result_ev.get("is_error", False))
                if parsed["is_error"]:
                    err_txt = result_ev.get("result") or result_ev.get("error")
                    if isinstance(err_txt, str) and err_txt.strip():
                        parsed["error_message"] = err_txt.strip()
                model_usage = result_ev.get("modelUsage")
                if isinstance(model_usage, dict) and model_usage:
                    parsed["model_reported"] = ", ".join(model_usage.keys())
                    in_tok = sum(int(v.get("inputTokens") or 0) for v in model_usage.values() if isinstance(v, dict))
                    out_tok = sum(int(v.get("outputTokens") or 0) for v in model_usage.values() if isinstance(v, dict))
                    cache_tok = sum(
                        int(v.get("cacheReadInputTokens") or 0) + int(v.get("cacheCreationInputTokens") or 0)
                        for v in model_usage.values()
                        if isinstance(v, dict)
                    )
                    parsed["usage"] = {
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "cached_tokens": cache_tok,
                    }
                if result_ev.get("total_cost_usd") is not None:
                    parsed["cost_usd"] = result_ev["total_cost_usd"]
                    parsed.setdefault("usage", {})["cost_usd"] = float(result_ev["total_cost_usd"])
            else:
                parsed["final_text"] = last_assistant_text
            return parsed

    output_fmt = str(cfg.get("output_format", "json")).lower()
    sess_keys = tuple(cfg.get("session_id_keys") or ("session_id", "conversation_id", "conversationId", "sessionId", "id"))
    res_keys = tuple(cfg.get("result_keys") or ("result", "response", "text", "output", "message", "content"))
    mod_keys = tuple(cfg.get("model_keys") or ("model", "model_id", "modelId"))

    if not use_native and output_fmt == "text":
        parsed["parse_ok"] = True
        parsed["final_text"] = stdout_text.strip()
        return parsed

    if not use_native and output_fmt == "jsonl":
        events = []
        for line in stdout_text.splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
                if isinstance(ev, dict):
                    events.append(ev)
            except json.JSONDecodeError:
                continue
        if not events:
            parsed["final_text"] = stdout_text.strip()[-4000:]
            return parsed
        parsed["parse_ok"] = True
        last_text = ""
        for ev in events:
            if not parsed["session_id"]:
                for k in sess_keys:
                    if ev.get(k):
                        parsed["session_id"] = str(ev[k])
                        break
            if not parsed["model_reported"]:
                for k in mod_keys:
                    if ev.get(k):
                        parsed["model_reported"] = str(ev[k])
                        break
            if ev.get("is_error") or ev.get("error"):
                parsed["is_error"] = True
            for k in res_keys:
                val = ev.get(k)
                if isinstance(val, str) and val.strip():
                    last_text = val
                    break
        parsed["final_text"] = last_text
        return parsed

    data = _extract_last_json_object(stdout_text)
    if data is None:
        parsed["final_text"] = stdout_text.strip()[-4000:]
        return parsed

    parsed["parse_ok"] = True
    for key in sess_keys:
        if data.get(key):
            parsed["session_id"] = str(data[key])
            break

    if use_native and harness == "claude":
        parsed["final_text"] = str(data.get("result") or "")
        parsed["is_error"] = bool(data.get("is_error", False))
        model_usage = data.get("modelUsage")
        if isinstance(model_usage, dict) and model_usage:
            parsed["model_reported"] = ", ".join(model_usage.keys())
            in_tok = sum(int(v.get("inputTokens") or 0) for v in model_usage.values() if isinstance(v, dict))
            out_tok = sum(int(v.get("outputTokens") or 0) for v in model_usage.values() if isinstance(v, dict))
            cache_tok = sum(
                int(v.get("cacheReadInputTokens") or 0) + int(v.get("cacheCreationInputTokens") or 0)
                for v in model_usage.values()
                if isinstance(v, dict)
            )
            parsed["usage"] = {
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cached_tokens": cache_tok,
            }
        elif data.get("model"):
            parsed["model_reported"] = str(data["model"])
        if data.get("total_cost_usd") is not None:
            parsed["cost_usd"] = data["total_cost_usd"]
            parsed.setdefault("usage", {})["cost_usd"] = float(data["total_cost_usd"])
    else:
        for key in res_keys:
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                parsed["final_text"] = val
                break
        parsed["is_error"] = bool(data.get("is_error") or data.get("error"))
        for key in mod_keys:
            if data.get(key):
                parsed["model_reported"] = str(data[key])
                break
        if isinstance(data.get("usage"), dict):
            u = data["usage"]
            parsed["usage"] = {
                "input_tokens": int(u.get("input_tokens") or u.get("prompt_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or u.get("completion_tokens") or 0),
                "cached_tokens": int(u.get("cached_tokens") or u.get("cached_input_tokens") or 0),
            }
        if data.get("total_cost_usd") is not None or data.get("cost_usd") is not None:
            c = float(data.get("total_cost_usd") if data.get("total_cost_usd") is not None else data.get("cost_usd"))
            parsed["cost_usd"] = c
            parsed.setdefault("usage", {})["cost_usd"] = c
    return parsed


# ---------------------------------------------------------------------------
# Usage Ledger, Rate-Limit Detection & Failover
# ---------------------------------------------------------------------------

RATE_LIMIT_PATTERNS = [
    re.compile(r"rate[\s_-]*limit", re.IGNORECASE),
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"\bhttp\s*429\b|\bstatus[:\s]+429\b|\b429\s+too\s+many", re.IGNORECASE),
    re.compile(r"usage[\s_-]*limit", re.IGNORECASE),
    re.compile(r"quota[\s_-]*exceeded|resource_exhausted|out of quota", re.IGNORECASE),
    re.compile(r"hit your limit|limit reached|overloaded|capacity exhausted", re.IGNORECASE),
    re.compile(r"credit balance is too low|insufficient_quota", re.IGNORECASE),
]


def _parse_retry_seconds(text: str, default_s: int = 900) -> int:
    """Extract an approximate retry/cooldown duration in seconds from error text."""
    # e.g. "in 2h 30m", "in 1 hour 15 minutes", "in 45m", "retry after 120s"
    m_hm = re.search(r"(\d+)\s*h(?:ours?|rs?)?\s*(\d+)\s*m(?:in(?:utes?)?)?", text, re.IGNORECASE)
    if m_hm:
        return max(30, int(m_hm.group(1)) * 3600 + int(m_hm.group(2)) * 60)
    m_single = re.search(
        r"(?:try again in|retry[- ]?after|resets? in|wait)\s+(\d+)\s*(s(?:ec(?:ond)?s?)?|m(?:in(?:ute)?s?)?|h(?:our)?s?)",
        text,
        re.IGNORECASE,
    )
    if m_single:
        val = int(m_single.group(1))
        unit = m_single.group(2).lower()
        if unit.startswith("h"):
            return max(30, val * 3600)
        if unit.startswith("m"):
            return max(30, val * 60)
        return max(5, val)
    return default_s


def detect_rate_limit(
    stdout_text: str, stderr_text: str, *, exit_code: int, is_error: bool, default_cooldown_s: int = 900
) -> tuple[bool, str | None, int]:
    """Return (is_rate_limited, reason_snippet, cooldown_s)."""
    if exit_code == 0 and not is_error:
        return False, None, 0
    combined = f"{stderr_text}\n{stdout_text}"
    for pat in RATE_LIMIT_PATTERNS:
        m = pat.search(combined)
        if m:
            start = max(0, m.start() - 60)
            end = min(len(combined), m.end() + 140)
            snippet = " ".join(combined[start:end].split())
            cooldown_s = _parse_retry_seconds(combined, default_s=default_cooldown_s)
            return True, snippet, cooldown_s
    return False, None, 0


def _quota_path(state_dir: Path) -> Path:
    return state_dir / "quota.json"


def _quota_lock_path(state_dir: Path) -> Path:
    return state_dir / "quota.lock"


def _load_quota_unlocked(state_dir: Path) -> dict[str, Any]:
    qp = _quota_path(state_dir)
    if not qp.is_file():
        return {"harnesses": {}}
    try:
        data = read_json(qp)
        if isinstance(data, dict) and isinstance(data.get("harnesses"), dict):
            return data
    except Exception:
        pass
    return {"harnesses": {}}


def record_quota_turn(
    state_dir: Path,
    *,
    harness: str,
    model: str | None,
    usage: dict[str, Any] | None,
    rate_limited: bool,
    rate_limit_reason: str | None,
    cooldown_s: int,
) -> None:
    now_ts = time.time()
    cutoff_24h = now_ts - 86400
    with file_lock(_quota_lock_path(state_dir)):
        q = _load_quota_unlocked(state_dir)
        entry = q["harnesses"].setdefault(
            harness,
            {
                "total_turns": 0,
                "total_input_tokens": 0,
                "total_output_tokens": 0,
                "total_cached_tokens": 0,
                "total_cost_usd": 0.0,
                "recent_turns": [],
                "cooldown_until": None,
                "last_rate_limit_reason": None,
            },
        )
        u = usage or {}
        in_t = int(u.get("input_tokens") or 0)
        out_t = int(u.get("output_tokens") or 0)
        cache_t = int(u.get("cached_tokens") or 0)
        cost = float(u.get("cost_usd") or 0.0)

        entry["total_turns"] = int(entry.get("total_turns", 0)) + 1
        entry["total_input_tokens"] = int(entry.get("total_input_tokens", 0)) + in_t
        entry["total_output_tokens"] = int(entry.get("total_output_tokens", 0)) + out_t
        entry["total_cached_tokens"] = int(entry.get("total_cached_tokens", 0)) + cache_t
        entry["total_cost_usd"] = round(float(entry.get("total_cost_usd", 0.0)) + cost, 6)

        recent = [r for r in entry.get("recent_turns", []) if float(r.get("ts", 0)) >= cutoff_24h]
        recent.append(
            {
                "ts": now_ts,
                "model": model,
                "input_tokens": in_t,
                "output_tokens": out_t,
                "cached_tokens": cache_t,
                "cost_usd": cost,
                "rate_limited": rate_limited,
            }
        )
        entry["recent_turns"] = recent[-500:]
        if rate_limited:
            entry["cooldown_until"] = now_ts + max(5, cooldown_s)
            entry["last_rate_limit_reason"] = rate_limit_reason
            entry["last_rate_limit_at"] = utc_now()
        atomic_write_json(_quota_path(state_dir), q)


def _count_active_jobs_by_harness(state_dir: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for jid in _list_job_ids(state_dir):
        jpath = state_dir / "jobs" / jid / "job.json"
        if not jpath.is_file():
            continue
        try:
            j = read_json(jpath)
        except Exception:
            continue
        if j.get("status") in ("starting", "running"):
            sup = j.get("supervisor_pid")
            if sup is None or pid_alive(sup):
                h = str(j.get("harness", ""))
                counts[h] = counts.get(h, 0) + 1
    return counts


def evaluate_harness_quota(
    state_dir: Path, harness: str, adapter: dict[str, Any] | None = None
) -> dict[str, Any]:
    now_ts = time.time()
    q = _load_quota_unlocked(state_dir)
    entry = q["harnesses"].get(harness, {})
    recent = entry.get("recent_turns", [])
    recent_1h = [r for r in recent if float(r.get("ts", 0)) >= now_ts - 3600]
    recent_24h = [r for r in recent if float(r.get("ts", 0)) >= now_ts - 86400]

    turns_1h = len(recent_1h)
    tokens_1h = sum(int(r.get("input_tokens", 0)) + int(r.get("output_tokens", 0)) for r in recent_1h)
    active_counts = _count_active_jobs_by_harness(state_dir)
    active_jobs = active_counts.get(harness, 0)

    cooldown_until = entry.get("cooldown_until")
    cooldown_rem = max(0, int(round(float(cooldown_until) - now_ts))) if cooldown_until else 0

    cfg = adapter or {}
    max_conc = cfg.get("max_concurrent")
    max_tph = cfg.get("max_turns_per_hour")
    max_tokph = cfg.get("max_tokens_per_hour")

    reasons: list[str] = []
    if cooldown_rem > 0:
        reasons.append(f"rate_limited_cooldown ({cooldown_rem}s remaining)")
    if max_conc is not None and active_jobs >= int(max_conc):
        reasons.append(f"max_concurrent_reached ({active_jobs}/{max_conc})")
    if max_tph is not None and turns_1h >= int(max_tph):
        reasons.append(f"max_turns_per_hour_reached ({turns_1h}/{max_tph})")
    if max_tokph is not None and tokens_1h >= int(max_tokph):
        reasons.append(f"max_tokens_per_hour_reached ({tokens_1h}/{max_tokph})")

    return {
        "harness": harness,
        "available_now": len(reasons) == 0,
        "unavailable_reasons": reasons,
        "active_jobs": active_jobs,
        "cooldown_remaining_s": cooldown_rem,
        "last_rate_limit_reason": entry.get("last_rate_limit_reason") if cooldown_rem > 0 else None,
        "turns_1h": turns_1h,
        "turns_24h": len(recent_24h),
        "total_turns": int(entry.get("total_turns", 0)),
        "tokens_1h": tokens_1h,
        "total_input_tokens": int(entry.get("total_input_tokens", 0)),
        "total_output_tokens": int(entry.get("total_output_tokens", 0)),
        "total_cost_usd": round(float(entry.get("total_cost_usd", 0.0)), 6),
        "limits": {
            "max_concurrent": max_conc,
            "max_turns_per_hour": max_tph,
            "max_tokens_per_hour": max_tokph,
        },
    }


def _parse_spec(raw_spec: str) -> tuple[str, str | None, str | None]:
    parts = raw_spec.split(":")
    h = parts[0].strip().lower()
    m = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    e = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
    return h, m, e


def _probe_harness_available(
    harness: str,
    exe: str,
    model: str | None,
    effort: str | None,
    adapter: dict[str, Any] | None,
    timeout_s: int = 45,
) -> bool:
    """Run a tiny 1-word probe to test whether a rate-limited harness has recovered."""
    probe_prompt = "Reply with OK."
    with tempfile.TemporaryDirectory(prefix="coalition-probe-") as td:
        td_path = Path(td)
        argv, stdin_text = build_harness_command(
            harness=harness,
            exe=exe,
            prompt=probe_prompt,
            cwd=td_path,
            turn_dir=td_path,
            model=model,
            effort=effort,
            timeout_s=timeout_s,
            session_id=None,
            extra_args=[],
            skip_git_check=True,
            adapter=adapter,
        )
        try:
            res = subprocess.run(
                argv,
                input=stdin_text,
                cwd=str(td_path),
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except Exception:
            return False
        parsed = parse_harness_output(harness, res.stdout or "", td_path, adapter=adapter)
        rl, _, _ = detect_rate_limit(
            res.stdout or "",
            res.stderr or "",
            exit_code=res.returncode,
            is_error=bool(parsed.get("is_error")),
        )
        return res.returncode == 0 and not parsed.get("is_error") and not rl


def _clear_harness_cooldown(state_dir: Path, harness: str) -> None:
    with file_lock(_quota_lock_path(state_dir)):
        q = _load_quota_unlocked(state_dir)
        if harness in q["harnesses"]:
            q["harnesses"][harness]["cooldown_until"] = None
            q["harnesses"][harness]["last_rate_limit_reason"] = None
            atomic_write_json(_quota_path(state_dir), q)


def _format_table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(cell))
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [fmt.format(*headers), fmt.format(*["-" * w for w in widths])]
    for r in rows:
        lines.append(fmt.format(*r))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Shared Inter-Agent Message Board (locked JSONL + per-actor cursors)
# ---------------------------------------------------------------------------


def _board_path(state_dir: Path) -> Path:
    return state_dir / "board.jsonl"


def _board_lock_path(state_dir: Path) -> Path:
    return state_dir / "board.lock"


def _cursor_path(state_dir: Path, actor: str) -> Path:
    return state_dir / "board_cursors" / f"{slugify(actor, 64)}.json"


def _read_board_unlocked(state_dir: Path) -> list[dict[str, Any]]:
    bp = _board_path(state_dir)
    if not bp.is_file():
        return []
    msgs: list[dict[str, Any]] = []
    for line in bp.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                msgs.append(obj)
        except json.JSONDecodeError:
            continue
    return msgs


def _get_cursor(state_dir: Path, actor: str) -> int:
    cp = _cursor_path(state_dir, actor)
    if not cp.is_file():
        return 0
    try:
        return int(read_json(cp).get("last_seq", 0))
    except Exception:
        return 0


def _set_cursor(state_dir: Path, actor: str, seq: int) -> None:
    atomic_write_json(_cursor_path(state_dir, actor), {"actor": actor, "last_seq": seq, "updated_at": utc_now()})


def board_append(
    state_dir: Path,
    *,
    sender: str,
    recipient: str,
    body: str,
    kind: str = "note",
    wake: bool = False,
    hop: int = 0,
) -> dict[str, Any]:
    encoded = body.encode("utf-8")
    if len(encoded) > MAX_BOARD_BODY_BYTES:
        raise SystemExit(
            f"Board message body exceeds {MAX_BOARD_BODY_BYTES} bytes ({len(encoded)} bytes). "
            "Write large payloads to a file and post the file path instead."
        )
    with file_lock(_board_lock_path(state_dir)):
        existing = _read_board_unlocked(state_dir)
        next_seq = (existing[-1]["seq"] + 1) if existing else 1
        entry = {
            "seq": next_seq,
            "ts": utc_now(),
            "from": sender,
            "to": recipient,
            "kind": kind,
            "body": body,
            "wake": wake,
            "hop": hop,
        }
        bp = _board_path(state_dir)
        bp.parent.mkdir(parents=True, exist_ok=True)
        with bp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
    return entry


def board_unread_for(state_dir: Path, actor: str, include_all: bool = True) -> list[dict[str, Any]]:
    cursor = _get_cursor(state_dir, actor)
    msgs = _read_board_unlocked(state_dir)
    out: list[dict[str, Any]] = []
    for m in msgs:
        if int(m.get("seq", 0)) <= cursor:
            continue
        to = m.get("to")
        if to == actor or (include_all and to == "all" and m.get("from") != actor):
            out.append(m)
    return out


def _format_wake_prompt(messages: list[dict[str, Any]]) -> str:
    lines = [
        "You have new peer/orchestrator message(s) on the shared board. "
        "Review and address them while strictly respecting your original writable file scope and constraints:"
    ]
    for m in messages:
        lines.append(
            f"\n[Board msg #{m['seq']} | from={m['from']} | kind={m.get('kind', 'note')} | hop={m.get('hop', 0)}]\n"
            f"{m['body']}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Supervisor (runs inside detached background process)
# ---------------------------------------------------------------------------


def _drain_stream(stream: Any, out_path: Path) -> None:
    with out_path.open("wb") as fh:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            fh.write(chunk)
            fh.flush()


def _job_lock_path(state_dir: Path, job_id: str) -> Path:
    return state_dir / "jobs" / job_id / "job.lock"


def _dispatch_turn_locked(
    state_dir: Path,
    job: dict[str, Any],
    *,
    prompt: str,
    resume_session_id: str | None,
    model: str | None,
    effort: str | None,
    timeout_s: int,
    extra_args: list[str],
    is_wake: bool = False,
    wake_hop: int = 0,
) -> int:
    """Prepare turn directory + turn_spec, update job.json under lock, and launch supervisor."""
    job_id = job["job_id"]
    job_dir = state_dir / "jobs" / job_id
    next_turn = int(job.get("current_turn", 0)) + 1
    turn_dir = job_dir / "turns" / f"turn-{next_turn:03d}"
    turn_dir.mkdir(parents=True, exist_ok=True)
    (turn_dir / "prompt.txt").write_text(prompt, encoding="utf-8")

    turn_spec = {
        "turn": next_turn,
        "model": model or job.get("model"),
        "effort": effort or job.get("effort"),
        "timeout_s": timeout_s,
        "resume_session_id": resume_session_id,
        "extra_args": extra_args,
        "is_wake": is_wake,
        "wake_hop": wake_hop,
    }
    atomic_write_json(turn_dir / "turn_spec.json", turn_spec)

    job["status"] = "starting"
    job["supervisor_pid"] = None
    job["worker_pid"] = None
    job["current_turn"] = next_turn
    job["current_hop"] = wake_hop
    if is_wake:
        job["wake_count"] = int(job.get("wake_count", 0)) + 1
    job["updated_at"] = utc_now()
    atomic_write_json(job_dir / "job.json", job)

    # IMPORTANT: Do NOT write job.json again in the parent after launching supervisor!
    return _launch_supervisor(state_dir, job_id, next_turn)


def cmd_supervise(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    job_id = args.job_id
    job_dir = state_dir / "jobs" / job_id
    job_path = job_dir / "job.json"
    turn_idx = args.turn
    turn_dir = job_dir / "turns" / f"turn-{turn_idx:03d}"
    turn_dir.mkdir(parents=True, exist_ok=True)

    with file_lock(_job_lock_path(state_dir, job_id)):
        job = read_json(job_path)
        turn_spec = read_json(turn_dir / "turn_spec.json")
        job["status"] = "running"
        job["supervisor_pid"] = os.getpid()
        job["current_turn"] = turn_idx
        job["updated_at"] = utc_now()
        atomic_write_json(job_path, job)

    harness = job["harness"]
    exe = job["exe"]
    cwd = Path(job["cwd"])
    model = turn_spec.get("model") or job.get("model")
    effort = turn_spec.get("effort") or job.get("effort")
    timeout_s = int(turn_spec.get("timeout_s", job.get("timeout_s", 1800)))
    session_id = turn_spec.get("resume_session_id")
    extra_args = turn_spec.get("extra_args", [])
    skip_git_check = bool(job.get("skip_git_check", False))
    read_only = bool(job.get("read_only", False))
    prompt = (turn_dir / "prompt.txt").read_text(encoding="utf-8")

    argv, stdin_text = build_harness_command(
        harness=harness,
        exe=exe,
        prompt=prompt,
        cwd=cwd,
        turn_dir=turn_dir,
        model=model,
        effort=effort,
        timeout_s=timeout_s,
        session_id=session_id,
        extra_args=extra_args,
        skip_git_check=skip_git_check,
        read_only=read_only,
        adapter=job.get("adapter"),
    )

    env = os.environ.copy()
    # Preserve common POSIX user toolchain directories in non-login worker subshells
    if not IS_WINDOWS:
        cur_path = env.get("PATH", "")
        path_parts = [p for p in cur_path.split(os.pathsep) if p]
        for extra_bin in (Path.home() / ".local" / "bin", Path.home() / ".cargo" / "bin", Path.home() / ".elan" / "bin"):
            s_bin = str(extra_bin)
            if extra_bin.is_dir() and s_bin not in path_parts:
                path_parts.insert(0, s_bin)
        env["PATH"] = os.pathsep.join(path_parts)
    # Always inject worker self-identity and canonical state_dir
    env["COALITION_STATE_DIR"] = str(state_dir)
    env["COALITION_JOB_ID"] = job_id
    env["COALITION_JOB_NAME"] = str(job.get("name") or job_id)
    env["COALITION_HARNESS"] = harness
    env["COALITION_ORCHESTRATE_PY"] = str(Path(__file__).resolve())
    env["MHO_STATE_DIR"] = str(state_dir)
    env["MHO_JOB_ID"] = job_id
    env["MHO_ORCHESTRATE_PY"] = str(Path(__file__).resolve())
    for k, v in (job.get("env") or {}).items():
        env[str(k)] = str(v)

    stdout_path = turn_dir / "stdout.log"
    stderr_path = turn_dir / "stderr.log"

    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    started_at = utc_now()
    t0 = time.monotonic()

    timed_out = False
    exit_code = -1

    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
        with file_lock(_job_lock_path(state_dir, job_id)):
            jcur = read_json(job_path)
            jcur["worker_pid"] = proc.pid
            jcur["updated_at"] = utc_now()
            atomic_write_json(job_path, jcur)

        t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, stdout_path), daemon=True)
        t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, stderr_path), daemon=True)
        t_out.start()
        t_err.start()

        if stdin_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_text.encode("utf-8"))
                proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        try:
            exit_code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_process_tree(proc.pid)
            try:
                exit_code = proc.wait(timeout=10)
            except Exception:
                exit_code = -9

        t_out.join(timeout=5)
        t_err.join(timeout=5)
    except Exception as exc:
        stderr_path.write_text(f"Supervisor launch error: {exc}\n", encoding="utf-8")
        exit_code = -2

    elapsed_s = round(time.monotonic() - t0, 2)
    finished_at = utc_now()

    stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
    stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
    parsed = parse_harness_output(harness, stdout_text, turn_dir, adapter=job.get("adapter"))

    final_msg_path = turn_dir / "final_message.txt"
    final_msg_path.write_text(parsed.get("final_text", ""), encoding="utf-8")

    git_info = git_verify_state(cwd, job.get("base_commit"))
    model_reported = parsed.get("model_reported")
    model_mismatch = check_model_mismatch(model, model_reported)
    default_cd = int((job.get("adapter") or {}).get("cooldown_default_s", 900))
    is_rate_limited, rl_reason, rl_cooldown_s = detect_rate_limit(
        stdout_text,
        stderr_text,
        exit_code=exit_code,
        is_error=bool(parsed.get("is_error")),
        default_cooldown_s=default_cd,
    )
    record_quota_turn(
        state_dir,
        harness=harness,
        model=model_reported or model,
        usage=parsed.get("usage"),
        rate_limited=is_rate_limited,
        rate_limit_reason=rl_reason,
        cooldown_s=rl_cooldown_s,
    )

    # Atomically finalize job.json and check for failover or coalesced end-of-turn peer wakes
    with file_lock(_job_lock_path(state_dir, job_id)):
        latest_job = read_json(job_path)
        if latest_job.get("status") == "killed":
            final_status = "killed"
        elif timed_out:
            final_status = "timed_out"
        elif exit_code == 0 and not parsed.get("is_error"):
            final_status = "completed"
        elif is_rate_limited:
            final_status = "rate_limited"
        else:
            final_status = "failed"

        turn_result = {
            "turn": turn_idx,
            "status": final_status,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "rate_limited": is_rate_limited,
            "rate_limit_reason": rl_reason,
            "cooldown_s": rl_cooldown_s if is_rate_limited else 0,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_s": elapsed_s,
            "argv": redact_argv(argv),
            "session_id": parsed.get("session_id") or session_id,
            "model_requested": model,
            "model_reported": model_reported,
            "model_mismatch": model_mismatch,
            "parse_ok": parsed.get("parse_ok", False),
            "is_error": parsed.get("is_error", False),
            "error_message": parsed.get("error_message"),
            "stdout_log": str(stdout_path),
            "stderr_log": str(stderr_path),
            "final_message_file": str(final_msg_path),
            "final_message_preview": (parsed.get("final_text") or "")[:600],
            "stderr_tail": stderr_text[-600:] if stderr_text else "",
            "git_verification": git_info,
        }
        if parsed.get("usage"):
            turn_result["usage"] = parsed["usage"]
        if "cost_usd" in parsed:
            turn_result["cost_usd"] = parsed["cost_usd"]

        atomic_write_json(turn_dir / "result.json", turn_result)

        latest_job["status"] = final_status
        latest_job["exit_code"] = exit_code
        latest_job["updated_at"] = finished_at
        latest_job["finished_at"] = finished_at
        latest_job["elapsed_s"] = elapsed_s
        if parsed.get("error_message"):
            latest_job["error_message"] = parsed["error_message"]
        if is_rate_limited:
            latest_job["rate_limit_reason"] = rl_reason
        if turn_result["session_id"]:
            latest_job["session_id"] = turn_result["session_id"]
        if model_reported:
            latest_job["model_reported"] = model_reported
        latest_job["model_mismatch"] = model_mismatch
        latest_job["git_verification"] = git_info
        latest_job["last_turn_result"] = str(turn_dir / "result.json")
        turns_list = latest_job.get("turns", [])
        turns_list.append(
            {
                "turn": turn_idx,
                "harness": harness,
                "model": model_reported or model,
                "status": final_status,
                "exit_code": exit_code,
                "elapsed_s": elapsed_s,
                "result_file": str(turn_dir / "result.json"),
            }
        )
        latest_job["turns"] = turns_list
        atomic_write_json(job_path, latest_job)

        # Opt-in automatic failover on rate_limited into the SAME worktree
        if (
            final_status == "rate_limited"
            and latest_job.get("fallbacks")
            and not latest_job.get("worktree_cleaned")
            and Path(latest_job["cwd"]).is_dir()
        ):
            repo_root_p = Path(latest_job["repo_root"]) if latest_job.get("repo_root") else None
            reg = load_harness_registry(repo_root=repo_root_p, harnesses_file=latest_job.get("harnesses_file"))
            remaining = list(latest_job.get("fallbacks") or [])
            chosen: dict[str, Any] | None = None
            while remaining:
                cand_spec = remaining.pop(0)
                fb_h, fb_m, fb_e = _parse_spec(cand_spec)
                fb_adapter = reg.get(fb_h)
                if not fb_adapter:
                    continue
                fb_exe = resolve_harness_exe(fb_h, adapter=fb_adapter)
                if not fb_exe:
                    continue
                q_eval = evaluate_harness_quota(state_dir, fb_h, adapter=fb_adapter)
                if not q_eval["available_now"]:
                    continue
                chosen = {
                    "spec": cand_spec,
                    "harness": fb_h,
                    "exe": fb_exe,
                    "adapter": fb_adapter,
                    "model": fb_m,
                    "effort": fb_e,
                }
                break
            if chosen:
                orig_prompt = (job_dir / "turns" / "turn-001" / "prompt.txt").read_text(encoding="utf-8")
                handoff_prompt = (
                    f"[Automatic Failover] Previous worker ({harness}) hit a usage/rate limit "
                    f"({rl_reason}). Inspect any partial edits already present in this worktree "
                    f"(`git status`, `git diff`, `git log -n 3`) and complete the original task:\n\n"
                    f"{orig_prompt}"
                )
                latest_job.setdefault("failovers", []).append(
                    {
                        "from_harness": harness,
                        "to_harness": chosen["harness"],
                        "to_model": chosen["model"],
                        "reason": rl_reason,
                        "at": utc_now(),
                    }
                )
                latest_job["fallbacks"] = remaining
                latest_job["harness"] = chosen["harness"]
                latest_job["exe"] = chosen["exe"]
                latest_job["adapter"] = chosen["adapter"]
                latest_job["model"] = chosen["model"]
                latest_job["effort"] = chosen["effort"]
                latest_job["session_id"] = None
                _dispatch_turn_locked(
                    state_dir,
                    latest_job,
                    prompt=handoff_prompt,
                    resume_session_id=None,
                    model=chosen["model"],
                    effort=chosen["effort"],
                    timeout_s=int(latest_job.get("timeout_s", 1800)),
                    extra_args=[],
                )
                return 0

        # Opt-in 5h-window wait-and-probe retry on rate_limited
        should_retry_wait = (
            final_status == "rate_limited"
            and bool(latest_job.get("retry_on_limit"))
            and not latest_job.get("worktree_cleaned")
            and Path(latest_job["cwd"]).is_dir()
        )
        if should_retry_wait:
            retry_interval = max(1, int(latest_job.get("retry_interval_s", 600)))
            max_wait = max(retry_interval, int(latest_job.get("max_retry_wait_s", 21600)))
            latest_job["status"] = "waiting_for_limit"
            latest_job["retry_deadline"] = utc_now()
            latest_job["updated_at"] = utc_now()
            atomic_write_json(job_path, latest_job)

    if should_retry_wait:
        retry_deadline = time.monotonic() + max_wait
        probe_attempt = 0
        recovered = False
        killed = False
        while time.monotonic() < retry_deadline:
            # Sleep in 1s slices so `kill` is responsive
            sleep_for = min(retry_interval, max(1, int(retry_deadline - time.monotonic())))
            sleep_end = time.monotonic() + sleep_for
            while time.monotonic() < sleep_end:
                time.sleep(min(1.0, max(0.1, sleep_end - time.monotonic())))
                try:
                    if read_json(job_path).get("status") == "killed":
                        killed = True
                        break
                except Exception:
                    pass
            if killed:
                return 0
            probe_attempt += 1
            if _probe_harness_available(harness, exe, model, effort, job.get("adapter")):
                recovered = True
                break
            with file_lock(_job_lock_path(state_dir, job_id)):
                jtmp = read_json(job_path)
                if jtmp.get("status") == "killed":
                    return 0
                jtmp["retry_probes"] = probe_attempt
                jtmp["updated_at"] = utc_now()
                atomic_write_json(job_path, jtmp)

        with file_lock(_job_lock_path(state_dir, job_id)):
            jfin = read_json(job_path)
            if jfin.get("status") == "killed":
                return 0
            if recovered:
                _clear_harness_cooldown(state_dir, harness)
                orig_prompt = (job_dir / "turns" / "turn-001" / "prompt.txt").read_text(encoding="utf-8")
                retry_prompt = (
                    f"[Auto-Retry After Usage Limit Cleared (probe #{probe_attempt})] "
                    f"Inspect any partial progress already in this worktree and complete the task:\n\n"
                    f"{orig_prompt}"
                )
                jfin["retry_probes"] = probe_attempt
                _dispatch_turn_locked(
                    state_dir,
                    jfin,
                    prompt=retry_prompt,
                    resume_session_id=jfin.get("session_id"),
                    model=jfin.get("model"),
                    effort=jfin.get("effort"),
                    timeout_s=int(jfin.get("timeout_s", 1800)),
                    extra_args=[],
                )
            else:
                jfin["status"] = "rate_limited"
                jfin["retry_exhausted"] = True
                jfin["retry_probes"] = probe_attempt
                jfin["updated_at"] = utc_now()
                atomic_write_json(job_path, jfin)
        return 0

    # Re-acquire lock only for coalesced end-of-turn peer wakes on completed jobs
    with file_lock(_job_lock_path(state_dir, job_id)):
        latest_job = read_json(job_path)
        if (
            final_status == "completed"
            and latest_job.get("status") == "completed"
            and latest_job.get("session_id")
            and not latest_job.get("worktree_cleaned")
            and Path(latest_job["cwd"]).is_dir()
        ):
            unread = board_unread_for(state_dir, job_id, include_all=False)
            wake_msgs = [m for m in unread if m.get("wake")]
            if wake_msgs:
                max_wakes = int(latest_job.get("max_wakes", 0))
                wake_count = int(latest_job.get("wake_count", 0))
                from_orch = any(m.get("from") == "orchestrator" for m in wake_msgs)
                next_hop = max(int(m.get("hop", 0)) for m in wake_msgs)
                if (from_orch or wake_count < max_wakes) and next_hop <= MAX_WAKE_HOPS:
                    _set_cursor(state_dir, job_id, max(int(m["seq"]) for m in wake_msgs))
                    wake_prompt = _format_wake_prompt(wake_msgs)
                    _dispatch_turn_locked(
                        state_dir,
                        latest_job,
                        prompt=wake_prompt,
                        resume_session_id=latest_job["session_id"],
                        model=latest_job.get("model"),
                        effort=latest_job.get("effort"),
                        timeout_s=int(latest_job.get("timeout_s", 1800)),
                        extra_args=[],
                        is_wake=not from_orch,
                        wake_hop=next_hop,
                    )
    return 0


def _launch_supervisor(state_dir: Path, job_id: str, turn_idx: int) -> int:
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_supervise",
        "--state-dir",
        str(state_dir),
        "--job-id",
        job_id,
        "--turn",
        str(turn_idx),
    ]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return proc.pid


# ---------------------------------------------------------------------------
# Public subcommands
# ---------------------------------------------------------------------------


def cmd_discover(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve() if getattr(args, "cwd", None) else Path.cwd().resolve()
    repo_root = git_repo_root(cwd)
    registry = load_harness_registry(repo_root=repo_root, harnesses_file=getattr(args, "harnesses_file", None))
    result: dict[str, Any] = {
        "platform": platform.system(),
        "python": platform.python_version(),
        "user_harnesses_file": str(default_user_harnesses_path()),
        "harnesses": {},
    }
    for h, cfg in registry.items():
        exe = resolve_harness_exe(h, adapter=cfg)
        entry: dict[str, Any] = {
            "available": bool(exe),
            "exe": exe,
            "source": cfg.get("source", "builtin"),
        }
        if exe:
            entry["version"] = probe_version(exe)
            if h == "agy" and args.list_models:
                try:
                    mres = subprocess.run([exe, "models"], capture_output=True, text=True, timeout=15)
                    entry["models_output"] = (mres.stdout or mres.stderr).strip()
                except Exception as exc:
                    entry["models_error"] = str(exc)
        result["harnesses"][h] = entry
    print(json.dumps(result, indent=2))
    return 0


def _preflight_one(
    idx: int,
    raw_spec: str,
    tmp_path: Path,
    timeout_s: int,
    registry: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    probe_prompt = (
        "Preflight check: respond with exactly the single word OK and nothing else. "
        "Do not run any tools or edit any files."
    )
    parts = raw_spec.split(":")
    harness = parts[0].strip().lower()
    model = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    effort = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
    adapter = registry.get(harness)
    if not adapter:
        known = ", ".join(sorted(registry.keys()))
        return {
            "spec": raw_spec,
            "harness": harness,
            "ok": False,
            "error": f"unknown harness '{harness}' (known: {known})",
        }
    exe = resolve_harness_exe(harness, adapter=adapter)
    if not exe:
        return {"spec": raw_spec, "harness": harness, "ok": False, "error": f"{harness} executable not found"}
    turn_dir = tmp_path / f"{idx:02d}-{slugify(raw_spec, 24)}"
    turn_dir.mkdir(parents=True, exist_ok=True)
    argv, stdin_text = build_harness_command(
        harness=harness,
        exe=exe,
        prompt=probe_prompt,
        cwd=tmp_path,
        turn_dir=turn_dir,
        model=model,
        effort=effort,
        timeout_s=timeout_s,
        session_id=None,
        extra_args=[],
        skip_git_check=True,
        adapter=adapter,
    )
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            argv,
            input=stdin_text,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        elapsed = round(time.monotonic() - t0, 2)
        parsed = parse_harness_output(harness, res.stdout or "", turn_dir, adapter=adapter)
        model_reported = parsed.get("model_reported")
        mismatch = check_model_mismatch(model, model_reported)
        ok = (
            res.returncode == 0
            and not parsed.get("is_error")
            and bool(parsed.get("final_text"))
            and not mismatch
        )
        return {
            "spec": raw_spec,
            "harness": harness,
            "exe": exe,
            "model_requested": model,
            "effort": effort,
            "ok": ok,
            "exit_code": res.returncode,
            "elapsed_s": elapsed,
            "session_id": parsed.get("session_id"),
            "model_reported": model_reported,
            "model_mismatch": mismatch,
            "response_preview": (parsed.get("final_text") or "")[:200],
            "stderr_tail": (res.stderr or "")[-400:] if not ok else "",
        }
    except subprocess.TimeoutExpired:
        return {"spec": raw_spec, "harness": harness, "ok": False, "error": f"timed out after {timeout_s}s"}
    except Exception as exc:
        return {"spec": raw_spec, "harness": harness, "ok": False, "error": str(exc)}


def cmd_preflight(args: argparse.Namespace) -> int:
    """Verify one or more harness:model[:effort] specs in parallel."""
    cwd = Path(args.cwd).expanduser().resolve() if getattr(args, "cwd", None) else Path.cwd().resolve()
    repo_root = git_repo_root(cwd)
    registry = load_harness_registry(repo_root=repo_root, harnesses_file=getattr(args, "harnesses_file", None))
    specs = args.spec
    with tempfile.TemporaryDirectory(prefix="coalition-preflight-") as tmpdir:
        tmp_path = Path(tmpdir)
        with ThreadPoolExecutor(max_workers=min(len(specs), 6)) as pool:
            futs = [
                pool.submit(_preflight_one, i, s, tmp_path, args.timeout, registry)
                for i, s in enumerate(specs)
            ]
            results = [f.result() for f in futs]
    print(json.dumps({"preflight": results, "all_ok": all(r["ok"] for r in results)}, indent=2))
    return 0 if all(r["ok"] for r in results) else 1


def _resolve_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        return Path(args.prompt_file).read_text(encoding="utf-8")
    if args.prompt == "-":
        return sys.stdin.read()
    if args.prompt:
        return args.prompt
    raise SystemExit("Either --prompt or --prompt-file is required.")


def _parse_env_pairs(pairs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in pairs or []:
        if "=" not in p:
            raise SystemExit(f"Invalid --env '{p}': expected KEY=VALUE")
        k, v = p.split("=", 1)
        out[k] = v
    return out


def _resolve_existing_state_dir(args: argparse.Namespace) -> Path:
    if getattr(args, "state_dir", None):
        return Path(args.state_dir).expanduser().resolve()
    cwd = Path(args.cwd).expanduser().resolve() if getattr(args, "cwd", None) else Path.cwd().resolve()
    repo_root = git_repo_root(cwd)
    return default_state_dir(repo_root or cwd)


def _list_job_ids(state_dir: Path) -> list[str]:
    jobs_root = state_dir / "jobs"
    if not jobs_root.is_dir():
        return []
    return sorted(p.name for p in jobs_root.iterdir() if (p / "job.json").is_file())


def _wait_for_jobs(
    state_dir: Path, job_ids: list[str], wait_any: bool, timeout_s: int | None
) -> tuple[list[dict[str, Any]], bool]:
    terminal = {"completed", "failed", "timed_out", "killed", "rate_limited"}
    deadline = time.monotonic() + timeout_s if timeout_s else None
    while True:
        statuses: dict[str, dict[str, Any]] = {}
        done_list: list[dict[str, Any]] = []
        for jid in job_ids:
            jpath = state_dir / "jobs" / jid / "job.json"
            if not jpath.is_file():
                continue
            j = read_json(jpath)
            if j.get("status") in ("starting", "running", "waiting_for_limit"):
                sup_pid = j.get("supervisor_pid")
                if sup_pid and not pid_alive(sup_pid):
                    with file_lock(_job_lock_path(state_dir, jid)):
                        j = read_json(jpath)
                        if j.get("status") in ("starting", "running", "waiting_for_limit") and not pid_alive(j.get("supervisor_pid")):
                            j["status"] = "failed"
                            j["error"] = "supervisor process exited unexpectedly"
                            j["updated_at"] = utc_now()
                            atomic_write_json(jpath, j)
            statuses[jid] = j
            if j.get("status") in terminal:
                done_list.append(j)
        if wait_any and done_list:
            return done_list, False
        if not wait_any and len(done_list) == len(job_ids):
            return done_list, False
        if deadline and time.monotonic() >= deadline:
            return list(statuses.values()), True
        time.sleep(0.5)


def cmd_spawn(args: argparse.Namespace) -> int:
    repo_or_cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    repo_root = git_repo_root(repo_or_cwd)
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else default_state_dir(repo_root or repo_or_cwd)
    )

    harness_name = args.harness.strip().lower()
    harnesses_file = getattr(args, "harnesses_file", None)
    registry = load_harness_registry(repo_root=repo_root, harnesses_file=harnesses_file)
    adapter = registry.get(harness_name)
    if not adapter:
        known = ", ".join(sorted(registry.keys()))
        raise SystemExit(
            f"Unknown harness '{harness_name}'. Known harnesses: {known}. "
            "Register custom CLIs in ~/.config/coalition/harnesses.json or .coalition/harnesses.json."
        )

    chosen_model = args.model
    chosen_effort = args.effort
    remaining_fallbacks = list(args.fallback or [])
    rerouted_from: dict[str, Any] | None = None

    if not args.ignore_cooldown:
        q_eval = evaluate_harness_quota(state_dir, harness_name, adapter=adapter)
        if not q_eval["available_now"]:
            # Try explicit user-supplied --fallback specs before failing fast
            picked = False
            while remaining_fallbacks:
                fb_spec = remaining_fallbacks.pop(0)
                fb_h, fb_m, fb_e = _parse_spec(fb_spec)
                fb_adapter = registry.get(fb_h)
                if not fb_adapter or not resolve_harness_exe(fb_h, adapter=fb_adapter):
                    continue
                fb_q = evaluate_harness_quota(state_dir, fb_h, adapter=fb_adapter)
                if fb_q["available_now"]:
                    rerouted_from = {
                        "harness": harness_name,
                        "model": chosen_model,
                        "reasons": q_eval["unavailable_reasons"],
                    }
                    harness_name = fb_h
                    adapter = fb_adapter
                    chosen_model = fb_m
                    chosen_effort = fb_e
                    picked = True
                    break
            if not picked:
                raise SystemExit(
                    json.dumps(
                        {
                            "error": "harness_unavailable",
                            "harness": harness_name,
                            "reasons": q_eval["unavailable_reasons"],
                            "cooldown_remaining_s": q_eval["cooldown_remaining_s"],
                            "hint": "Pick another healthy harness, pass --fallback harness:model, or --ignore-cooldown.",
                        },
                        indent=2,
                    )
                )

    exe = resolve_harness_exe(harness_name, adapter=adapter)
    if not exe:
        raise SystemExit(f"Harness '{harness_name}' executable not found. Run 'discover' to check paths.")

    prompt = _resolve_prompt(args)
    if args.terse:
        prompt = prompt.rstrip() + TERSE_CONTRACT

    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    name_slug = slugify(args.name or args.harness, 24)
    job_id = f"{name_slug}-{ts}-{secrets.token_hex(2)}"

    use_worktree = bool(repo_root) and not args.no_worktree and not args.read_only
    branch: str | None = None
    work_cwd = repo_or_cwd
    base_commit = git_head_sha(repo_root) if repo_root else None

    if use_worktree and repo_root:
        branch = args.branch or f"coalition/{job_id}"
        wt_path = (
            Path(args.worktree_path).expanduser().resolve()
            if args.worktree_path
            else (state_dir / "worktrees" / job_id)
        )
        base_commit = create_worktree(repo_root, wt_path, branch, args.base)
        work_cwd = wt_path

    job_dir = state_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    env_map = _parse_env_pairs(args.env)

    job_record = {
        "job_id": job_id,
        "name": args.name or name_slug,
        "harness": harness_name,
        "exe": exe,
        "adapter": adapter,
        "harnesses_file": harnesses_file,
        "fallbacks": remaining_fallbacks,
        "failovers": ([rerouted_from] if rerouted_from else []),
        "retry_on_limit": bool(args.retry_on_limit),
        "retry_interval_s": int(args.retry_interval),
        "max_retry_wait_s": int(args.max_retry_wait),
        "model": chosen_model,
        "effort": chosen_effort,
        "timeout_s": args.timeout,
        "read_only": bool(args.read_only),
        "max_wakes": int(args.max_wakes),
        "wake_count": 0,
        "current_hop": 0,
        "repo_root": str(repo_root) if repo_root else None,
        "cwd": str(work_cwd),
        "is_worktree": use_worktree,
        "branch": branch,
        "base_commit": base_commit,
        "skip_git_check": not bool(repo_root),
        "env": env_map,
        "status": "starting",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "current_turn": 0,
        "session_id": None,
        "model_reported": None,
        "model_mismatch": False,
        "supervisor_pid": None,
        "worker_pid": None,
        "state_dir": str(state_dir),
        "job_dir": str(job_dir),
        "turns": [],
    }

    with file_lock(_job_lock_path(state_dir, job_id)):
        sup_pid = _dispatch_turn_locked(
            state_dir,
            job_record,
            prompt=prompt,
            resume_session_id=None,
            model=chosen_model,
            effort=chosen_effort,
            timeout_s=args.timeout,
            extra_args=args.extra_arg or [],
        )

    if args.wait:
        wait_cap = args.timeout + (args.max_retry_wait if args.retry_on_limit else 0) + 30
        done, timed_out = _wait_for_jobs(state_dir, [job_id], wait_any=False, timeout_s=wait_cap)
        out = done[0] if done else job_record
        print(json.dumps(out, indent=2))
        if timed_out:
            return 124
        return 0 if out.get("status") == "completed" else 1

    print(
        json.dumps(
            {
                "job_id": job_id,
                "status": "running",
                "harness": args.harness,
                "model": args.model,
                "effort": args.effort,
                "read_only": bool(args.read_only),
                "max_wakes": int(args.max_wakes),
                "cwd": str(work_cwd),
                "branch": branch,
                "base_commit": base_commit,
                "supervisor_pid": sup_pid,
                "state_dir": str(state_dir),
                "job_dir": str(job_dir),
            },
            indent=2,
        )
    )
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    job_dir = state_dir / "jobs" / args.job_id
    job_path = job_dir / "job.json"
    if not job_path.is_file():
        raise SystemExit(f"Job not found: {args.job_id} in {state_dir}")

    prompt = _resolve_prompt(args)
    if args.terse:
        prompt = prompt.rstrip() + TERSE_CONTRACT

    with file_lock(_job_lock_path(state_dir, args.job_id)):
        job = read_json(job_path)
        if not Path(job["cwd"]).is_dir():
            raise SystemExit(f"Job {args.job_id} working directory no longer exists: {job['cwd']}")
        if job.get("status") in ("starting", "running") and pid_alive(job.get("supervisor_pid")):
            raise SystemExit(
                f"Job {args.job_id} is still running (pid {job.get('supervisor_pid')}). Wait or kill first."
            )
        session_id = args.session_id or job.get("session_id")
        if not session_id:
            raise SystemExit(f"Job {args.job_id} has no recorded session_id to resume.")

        timeout_s = args.timeout or int(job.get("timeout_s", 1800))
        sup_pid = _dispatch_turn_locked(
            state_dir,
            job,
            prompt=prompt,
            resume_session_id=session_id,
            model=args.model,
            effort=args.effort,
            timeout_s=timeout_s,
            extra_args=args.extra_arg or [],
        )
        next_turn = job["current_turn"]

    if args.wait:
        done, timed_out = _wait_for_jobs(state_dir, [args.job_id], wait_any=False, timeout_s=timeout_s + 30)
        out = done[0] if done else job
        print(json.dumps(out, indent=2))
        if timed_out:
            return 124
        return 0 if out.get("status") == "completed" else 1

    print(
        json.dumps(
            {
                "job_id": args.job_id,
                "turn": next_turn,
                "status": "running",
                "session_id": session_id,
                "cwd": job["cwd"],
                "supervisor_pid": sup_pid,
            },
            indent=2,
        )
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    jids = [args.job_id] if args.job_id else _list_job_ids(state_dir)
    rows: list[dict[str, Any]] = []
    for jid in jids:
        jpath = state_dir / "jobs" / jid / "job.json"
        if not jpath.is_file():
            continue
        j = read_json(jpath)
        if j.get("status") in ("starting", "running"):
            sup_pid = j.get("supervisor_pid")
            if sup_pid and not pid_alive(sup_pid):
                with file_lock(_job_lock_path(state_dir, jid)):
                    j = read_json(jpath)
                    if j.get("status") in ("starting", "running") and not pid_alive(j.get("supervisor_pid")):
                        j["status"] = "failed"
                        j["error"] = "supervisor process no longer alive"
                        j["updated_at"] = utc_now()
                        atomic_write_json(jpath, j)
        if args.active and j.get("status") not in ("starting", "running", "waiting_for_limit"):
            continue
        gv = j.get("git_verification") or {}
        elapsed_val = j.get("elapsed_s")
        live_elapsed = False
        if elapsed_val is None and j.get("status") in ("starting", "running") and j.get("created_at"):
            try:
                created_dt = dt.datetime.fromisoformat(str(j["created_at"]))
                elapsed_val = round(max(0.0, (dt.datetime.now(dt.timezone.utc) - created_dt).total_seconds()), 1)
                live_elapsed = True
            except ValueError:
                elapsed_val = None
        rows.append(
            {
                "job_id": j["job_id"],
                "harness": j["harness"],
                "model": j.get("model_reported") or j.get("model"),
                "model_mismatch": bool(j.get("model_mismatch", False)),
                "status": j["status"],
                "turn": j.get("current_turn", 1),
                "wake_count": j.get("wake_count", 0),
                "max_wakes": j.get("max_wakes", 0),
                "elapsed_s": elapsed_val,
                "live_elapsed": live_elapsed,
                "error_message": j.get("error_message"),
                "session_id": j.get("session_id"),
                "branch": j.get("branch"),
                "commits_ahead": gv.get("commits_ahead"),
                "dirty_files": gv.get("dirty_file_count"),
                "cwd": j.get("cwd"),
            }
        )
    unread_orch = board_unread_for(state_dir, "orchestrator", include_all=True)
    cwd = Path(args.cwd).expanduser().resolve() if getattr(args, "cwd", None) else Path.cwd().resolve()
    reg = load_harness_registry(repo_root=git_repo_root(cwd), harnesses_file=getattr(args, "harnesses_file", None))
    q_data = _load_quota_unlocked(state_dir)
    quota_alerts: dict[str, Any] = {}
    for h in sorted(set(reg.keys()) | set(q_data.get("harnesses", {}).keys())):
        ev = evaluate_harness_quota(state_dir, h, adapter=reg.get(h))
        if not ev["available_now"]:
            quota_alerts[h] = {
                "reasons": ev["unavailable_reasons"],
                "cooldown_remaining_s": ev["cooldown_remaining_s"],
            }
    if getattr(args, "table", False):
        if not rows:
            print(f"No jobs in {state_dir}")
        else:
            t_rows = [
                [
                    r["job_id"],
                    r["harness"],
                    str(r["model"] or "-"),
                    r["status"],
                    str(r["turn"]),
                    str(r["commits_ahead"] if r["commits_ahead"] is not None else "-"),
                    str(r["dirty_files"] if r["dirty_files"] is not None else "-"),
                    f"{r['elapsed_s']}s{'*' if r.get('live_elapsed') else ''}" if r["elapsed_s"] is not None else "-",
                ]
                for r in rows
            ]
            print(_format_table(["JOB_ID", "HARNESS", "MODEL", "STATUS", "TURN", "AHEAD", "DIRTY", "ELAPSED"], t_rows))
        if unread_orch:
            print(f"\nUnread board messages for orchestrator: {len(unread_orch)}")
        if quota_alerts:
            print("\nQuota alerts:")
            for h, info in quota_alerts.items():
                print(f"  - {h}: {', '.join(info['reasons'])}")
        return 0

    print(
        json.dumps(
            {
                "state_dir": str(state_dir),
                "jobs": rows,
                "unread_board_messages": len(unread_orch),
                "quota_alerts": quota_alerts,
            },
            indent=2,
        )
    )
    return 0


def cmd_quota(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    cwd = Path(args.cwd).expanduser().resolve() if getattr(args, "cwd", None) else Path.cwd().resolve()
    reg = load_harness_registry(repo_root=git_repo_root(cwd), harnesses_file=getattr(args, "harnesses_file", None))

    if args.clear:
        h = args.clear.strip().lower()
        _clear_harness_cooldown(state_dir, h)

    if args.set_cooldown:
        h = args.set_cooldown[0].strip().lower()
        secs = int(args.set_cooldown[1])
        with file_lock(_quota_lock_path(state_dir)):
            q = _load_quota_unlocked(state_dir)
            entry = q["harnesses"].setdefault(h, {"total_turns": 0, "recent_turns": []})
            entry["cooldown_until"] = time.time() + max(0, secs)
            entry["last_rate_limit_reason"] = f"manual cooldown ({secs}s)"
            atomic_write_json(_quota_path(state_dir), q)

    q_data = _load_quota_unlocked(state_dir)
    all_harnesses = sorted(set(reg.keys()) | set(q_data.get("harnesses", {}).keys()))
    report: dict[str, Any] = {}
    for h in all_harnesses:
        ev = evaluate_harness_quota(state_dir, h, adapter=reg.get(h))
        ev["installed"] = bool(resolve_harness_exe(h, adapter=reg.get(h)))
        report[h] = ev

    if getattr(args, "table", False):
        t_rows = [
            [
                h,
                "yes" if ev["installed"] else "no",
                "yes" if ev["available_now"] else "NO",
                str(ev["active_jobs"]),
                f"{ev['cooldown_remaining_s']}s" if ev["cooldown_remaining_s"] else "-",
                str(ev["turns_1h"]),
                str(ev["tokens_1h"]),
                f"${ev['total_cost_usd']:.4f}" if ev["total_cost_usd"] else "-",
            ]
            for h, ev in report.items()
        ]
        print(_format_table(["HARNESS", "INSTALLED", "AVAIL", "ACTIVE", "COOLDOWN", "1H_TURNS", "1H_TOKENS", "COST"], t_rows))
        return 0

    print(json.dumps({"state_dir": str(state_dir), "harnesses": report}, indent=2))
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    """Safely integrate a completed worker's branch into the main repository."""
    state_dir = _resolve_existing_state_dir(args)
    job_path = state_dir / "jobs" / args.job_id / "job.json"
    if not job_path.is_file():
        raise SystemExit(f"Job not found: {args.job_id}")
    job = read_json(job_path)

    if job.get("status") in ("starting", "running", "waiting_for_limit") and pid_alive(job.get("supervisor_pid")):
        raise SystemExit(f"Job {args.job_id} is still active (status={job.get('status')}). Wait for it first.")
    if not job.get("is_worktree") or not job.get("branch") or not job.get("repo_root"):
        raise SystemExit(f"Job {args.job_id} does not have an isolated worktree branch to merge.")

    repo_root = Path(job["repo_root"])
    wt_path = Path(job["cwd"])
    branch = job["branch"]
    base_commit = job.get("base_commit")

    # Verify main repo working tree is clean
    main_dirty = [l for l in git_run(["status", "--porcelain"], cwd=repo_root).stdout.splitlines() if l.strip()]
    if main_dirty:
        raise SystemExit(
            f"Main repo {repo_root} has {len(main_dirty)} uncommitted change(s). Commit or stash before merging."
        )

    # Verify worker worktree is clean and has commits ahead
    if wt_path.is_dir():
        wt_info = git_verify_state(wt_path, base_commit)
        if not args.allow_dirty and wt_info.get("dirty_file_count", 0) > 0:
            raise SystemExit(
                f"Worker worktree {wt_path} has {wt_info['dirty_file_count']} uncommitted file(s). "
                "Commit them in the worker or pass --allow-dirty."
            )
    ahead_res = git_run(["rev-list", "--count", f"{base_commit}..{branch}"], cwd=repo_root)
    commits_ahead = int(ahead_res.stdout.strip()) if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit() else 0
    if commits_ahead == 0:
        raise SystemExit(f"Branch {branch} has 0 commits ahead of {base_commit}; nothing to merge.")

    strategy = args.strategy
    if strategy == "merge":
        msg = args.message or f"Merge {branch} ({args.job_id})"
        mres = git_run(["merge", "--no-ff", "-m", msg, branch], cwd=repo_root)
    elif strategy == "squash":
        mres = git_run(["merge", "--squash", branch], cwd=repo_root)
        if mres.returncode == 0 and args.message:
            mres = git_run(["commit", "-m", args.message], cwd=repo_root)
    elif strategy == "cherry-pick":
        mres = git_run(["cherry-pick", f"{base_commit}..{branch}"], cwd=repo_root)
    else:
        raise SystemExit(f"Unknown strategy: {strategy}")

    if mres.returncode != 0:
        raise SystemExit(
            f"git {strategy} failed (resolve conflicts or abort in {repo_root}):\n"
            f"{mres.stderr.strip() or mres.stdout.strip()}"
        )

    new_head = git_head_sha(repo_root)
    cleaned = False
    if args.cleanup:
        if wt_path.exists():
            git_run(["worktree", "remove", *(["--force"] if args.allow_dirty else []), str(wt_path)], cwd=repo_root)
        bflag = "-D" if strategy in ("squash", "cherry-pick") else "-d"
        git_run(["branch", bflag, branch], cwd=repo_root)
        with file_lock(_job_lock_path(state_dir, args.job_id)):
            jcur = read_json(job_path)
            jcur["worktree_cleaned"] = True
            jcur["merged_head"] = new_head
            jcur["updated_at"] = utc_now()
            atomic_write_json(job_path, jcur)
        cleaned = True

    print(
        json.dumps(
            {
                "job_id": args.job_id,
                "merged": True,
                "strategy": strategy,
                "branch": branch,
                "commits_merged": commits_ahead,
                "head_commit": new_head,
                "cleaned": cleaned,
            },
            indent=2,
        )
    )
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    """Launch the local Mission Control web dashboard (127.0.0.1)."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import ui_server

    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    repo_root = git_repo_root(cwd)
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else default_state_dir(repo_root or cwd)
    )
    ui_server.serve(
        state_dir=state_dir,
        repo_root=repo_root,
        harnesses_file=getattr(args, "harnesses_file", None),
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
    )
    return 0


def cmd_run_orchestrator(args: argparse.Namespace) -> int:
    """Foreground watchdog that runs an orchestrator session and auto-retries across 5h usage limits."""
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    repo_root = git_repo_root(cwd)
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else default_state_dir(repo_root or cwd)
    )
    registry = load_harness_registry(repo_root=repo_root, harnesses_file=getattr(args, "harnesses_file", None))
    harness = args.harness.strip().lower()
    adapter = registry.get(harness)
    if not adapter:
        raise SystemExit(f"Unknown harness '{harness}'.")
    exe = resolve_harness_exe(harness, adapter=adapter)
    if not exe:
        raise SystemExit(f"Harness '{harness}' executable not found.")

    prompt = _resolve_prompt(args)
    model = args.model
    effort = args.effort
    fallbacks = list(args.fallback or [])
    session_id: str | None = None
    attempt = 0
    retry_interval = max(1, int(args.retry_interval))
    max_wait = max(retry_interval, int(args.max_retry_wait))
    deadline = time.monotonic() + max_wait

    with tempfile.TemporaryDirectory(prefix="coalition-orch-") as td:
        td_path = Path(td)
        while True:
            attempt += 1
            turn_dir = td_path / f"attempt-{attempt:03d}"
            turn_dir.mkdir(parents=True, exist_ok=True)
            turn_prompt = (
                prompt
                if attempt == 1
                else (
                    "[Orchestrator Watchdog Resume] Your previous turn paused on a usage/rate limit "
                    "which has now cleared (or failed over). Check `coalition status` and `coalition inbox` "
                    "and continue orchestrating the task to completion:\n\n"
                    + prompt
                )
            )
            argv, stdin_text = build_harness_command(
                harness=harness,
                exe=exe,
                prompt=turn_prompt,
                cwd=cwd,
                turn_dir=turn_dir,
                model=model,
                effort=effort,
                timeout_s=args.timeout,
                session_id=session_id,
                extra_args=args.extra_arg or [],
                skip_git_check=not bool(repo_root),
                adapter=adapter,
            )
            res = subprocess.run(
                argv,
                input=stdin_text,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=args.timeout,
            )
            parsed = parse_harness_output(harness, res.stdout or "", turn_dir, adapter=adapter)
            if parsed.get("session_id"):
                session_id = parsed["session_id"]
            is_rl, rl_reason, rl_cd = detect_rate_limit(
                res.stdout or "",
                res.stderr or "",
                exit_code=res.returncode,
                is_error=bool(parsed.get("is_error")),
                default_cooldown_s=int(adapter.get("cooldown_default_s", 900)),
            )
            record_quota_turn(
                state_dir,
                harness=harness,
                model=parsed.get("model_reported") or model,
                usage=parsed.get("usage"),
                rate_limited=is_rl,
                rate_limit_reason=rl_reason,
                cooldown_s=rl_cd,
            )
            if res.returncode == 0 and not parsed.get("is_error"):
                print(
                    json.dumps(
                        {
                            "status": "completed",
                            "harness": harness,
                            "model": parsed.get("model_reported") or model,
                            "attempts": attempt,
                            "session_id": session_id,
                            "final_message": parsed.get("final_text", ""),
                        },
                        indent=2,
                    )
                )
                return 0

            if not is_rl:
                print(
                    json.dumps(
                        {
                            "status": "failed",
                            "harness": harness,
                            "exit_code": res.returncode,
                            "attempts": attempt,
                            "session_id": session_id,
                            "stderr_tail": (res.stderr or "")[-600:],
                            "final_message": parsed.get("final_text", ""),
                        },
                        indent=2,
                    )
                )
                return res.returncode or 1

            # Rate-limited: try opt-in fallback first, otherwise wait & probe until limit clears
            switched = False
            while fallbacks:
                fb_h, fb_m, fb_e = _parse_spec(fallbacks.pop(0))
                fb_ad = registry.get(fb_h)
                fb_ex = resolve_harness_exe(fb_h, adapter=fb_ad) if fb_ad else None
                if fb_ad and fb_ex and evaluate_harness_quota(state_dir, fb_h, adapter=fb_ad)["available_now"]:
                    harness, exe, adapter, model, effort = fb_h, fb_ex, fb_ad, fb_m, fb_e
                    session_id = None
                    switched = True
                    break
            if switched:
                continue

            recovered = False
            while time.monotonic() < deadline:
                sleep_for = min(retry_interval, max(1, int(deadline - time.monotonic())))
                time.sleep(sleep_for)
                if _probe_harness_available(harness, exe, model, effort, adapter):
                    _clear_harness_cooldown(state_dir, harness)
                    recovered = True
                    break
            if not recovered:
                print(
                    json.dumps(
                        {
                            "status": "rate_limited",
                            "retry_exhausted": True,
                            "harness": harness,
                            "attempts": attempt,
                            "reason": rl_reason,
                        },
                        indent=2,
                    )
                )
                return 1


def cmd_wait(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    if args.job_id:
        missing = [jid for jid in args.job_id if not (state_dir / "jobs" / jid / "job.json").is_file()]
        if missing:
            raise SystemExit(f"Job(s) not found in {state_dir}: {', '.join(missing)}")
        jids = args.job_id
    else:
        all_ids = _list_job_ids(state_dir)
        active = []
        for jid in all_ids:
            j = read_json(state_dir / "jobs" / jid / "job.json")
            if j.get("status") in ("starting", "running", "waiting_for_limit"):
                active.append(jid)
        if not active:
            unread_orch = board_unread_for(state_dir, "orchestrator", include_all=True)
            print(
                json.dumps(
                    {
                        "jobs": [],
                        "active": 0,
                        "timed_out": False,
                        "unread_board_messages": len(unread_orch),
                        "message": "no active jobs",
                    },
                    indent=2,
                )
            )
            return 0
        jids = active

    results, timed_out = _wait_for_jobs(state_dir, jids, wait_any=args.any, timeout_s=args.timeout)
    unread_orch = board_unread_for(state_dir, "orchestrator", include_all=True)
    print(
        json.dumps(
            {
                "jobs": results,
                "timed_out": timed_out,
                "unread_board_messages": len(unread_orch),
            },
            indent=2,
        )
    )
    return 124 if timed_out else 0


def cmd_collect(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    job_dir = state_dir / "jobs" / args.job_id
    job_path = job_dir / "job.json"
    if not job_path.is_file():
        raise SystemExit(f"Job not found: {args.job_id}")
    job = read_json(job_path)
    turn_idx = args.turn or int(job.get("current_turn", 1))
    turn_dir = job_dir / "turns" / f"turn-{turn_idx:03d}"
    result_path = turn_dir / "result.json"
    final_msg_path = turn_dir / "final_message.txt"

    cwd = Path(job["cwd"])
    live_git = git_verify_state(cwd, job.get("base_commit")) if cwd.exists() else {"exists": False}

    # Deduplicate verbose nested fields to save orchestrator context tokens
    job_compact = {k: v for k, v in job.items() if k not in ("git_verification", "adapter")}
    turn_result = read_json(result_path) if result_path.is_file() else None
    if isinstance(turn_result, dict):
        turn_result = {k: v for k, v in turn_result.items() if k != "git_verification"}

    payload: dict[str, Any] = {
        "job": job_compact,
        "turn_result": turn_result,
        "final_message": final_msg_path.read_text(encoding="utf-8", errors="replace")
        if final_msg_path.is_file()
        else "",
        "error_message": (turn_result or {}).get("error_message") or job_compact.get("error_message"),
        "git_verification": live_git,
    }
    print(json.dumps(payload, indent=2))
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    job_dir = state_dir / "jobs" / args.job_id
    job = read_json(job_dir / "job.json")
    turn_idx = args.turn or int(job.get("current_turn", 1))
    turn_dir = job_dir / "turns" / f"turn-{turn_idx:03d}"
    target = turn_dir / (
        "stderr.log" if args.stream == "stderr" else "final_message.txt" if args.stream == "final" else "stdout.log"
    )
    if not target.is_file():
        raise SystemExit(f"Log file not found: {target}")
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    selected = lines if args.tail <= 0 else lines[-args.tail :]
    for line in selected:
        print(line)
    return 0


def cmd_kill(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    job_path = state_dir / "jobs" / args.job_id / "job.json"
    if not job_path.is_file():
        raise SystemExit(f"Job not found: {args.job_id}")
    with file_lock(_job_lock_path(state_dir, args.job_id)):
        job = read_json(job_path)
        job["status"] = "killed"
        job["updated_at"] = utc_now()
        atomic_write_json(job_path, job)
        worker_pid = job.get("worker_pid")
        sup_pid = job.get("supervisor_pid")

    # Kill worker first so supervisor can cleanly flush result.json before exiting
    if worker_pid and pid_alive(worker_pid):
        kill_process_tree(worker_pid)
    if sup_pid:
        deadline = time.monotonic() + 2.0
        while pid_alive(sup_pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        if pid_alive(sup_pid):
            kill_process_tree(sup_pid)
    print(json.dumps({"job_id": args.job_id, "status": "killed"}, indent=2))
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    job_path = state_dir / "jobs" / args.job_id / "job.json"
    if not job_path.is_file():
        raise SystemExit(f"Job not found: {args.job_id}")
    with file_lock(_job_lock_path(state_dir, args.job_id)):
        job = read_json(job_path)
        if not args.force and job.get("status") in ("starting", "running") and pid_alive(job.get("supervisor_pid")):
            raise SystemExit(
                f"Refusing to clean up running job {args.job_id} (pid {job.get('supervisor_pid')}). "
                "Kill it first or pass --force."
            )
        if not job.get("is_worktree"):
            print(json.dumps({"job_id": args.job_id, "cleaned": False, "reason": "job did not create a worktree"}))
            return 0
        wt_path = Path(job["cwd"])
        repo_root = Path(job["repo_root"])
        if wt_path.exists():
            gv = git_verify_state(wt_path, job.get("base_commit"))
            if not args.force and (gv.get("dirty_file_count", 0) > 0):
                raise SystemExit(
                    f"Refusing to remove dirty worktree {wt_path} ({gv['dirty_file_count']} dirty files). "
                    "Pass --force to override."
                )
            res = git_run(["worktree", "remove", *(["--force"] if args.force else []), str(wt_path)], cwd=repo_root)
            if res.returncode != 0:
                raise SystemExit(f"git worktree remove failed: {res.stderr.strip()}")
        branch_deleted = False
        if args.delete_branch and job.get("branch"):
            flag = "-D" if args.force else "-d"
            bres = git_run(["branch", flag, job["branch"]], cwd=repo_root)
            if bres.returncode != 0:
                raise SystemExit(f"git branch {flag} {job['branch']} failed: {bres.stderr.strip()}")
            branch_deleted = True
        job["worktree_cleaned"] = True
        job["updated_at"] = utc_now()
        atomic_write_json(job_path, job)
    print(
        json.dumps(
            {"job_id": args.job_id, "worktree_removed": True, "branch_deleted": branch_deleted},
            indent=2,
        )
    )
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Remove old job metadata directories for finished jobs whose worktrees are already cleaned."""
    state_dir = _resolve_existing_state_dir(args)
    terminal = {"completed", "failed", "timed_out", "killed"}
    pruned: list[str] = []
    skipped: list[str] = []
    for jid in _list_job_ids(state_dir):
        jdir = state_dir / "jobs" / jid
        j = read_json(jdir / "job.json")
        if j.get("status") not in terminal:
            skipped.append(jid)
            continue
        if j.get("is_worktree") and not j.get("worktree_cleaned") and Path(j["cwd"]).exists():
            skipped.append(jid)
            continue
        shutil.rmtree(jdir)
        pruned.append(jid)
    print(json.dumps({"state_dir": str(state_dir), "pruned": pruned, "skipped": skipped}, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Board subcommands: post, inbox, board
# ---------------------------------------------------------------------------


def cmd_post(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    sender = args.from_actor or os.environ.get("COALITION_JOB_ID") or os.environ.get("MHO_JOB_ID") or "orchestrator"
    recipient = args.to.strip()

    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    elif args.body == "-":
        body = sys.stdin.read()
    elif args.body is not None:
        body = args.body
    else:
        raise SystemExit("Either --body or --body-file is required.")

    if args.wake and recipient in ("all", "*"):
        raise SystemExit("--wake is forbidden on broadcasts (--to all). Target a single job_id instead.")

    # Compute hop count from sender's current_hop if sender is a worker job
    hop = 0
    if sender != "orchestrator":
        sender_job_path = state_dir / "jobs" / sender / "job.json"
        if sender_job_path.is_file():
            hop = int(read_json(sender_job_path).get("current_hop", 0)) + 1

    entry = board_append(
        state_dir,
        sender=sender,
        recipient=recipient,
        body=body,
        kind=args.kind,
        wake=bool(args.wake),
        hop=hop,
    )

    wake_info: dict[str, Any] = {"requested": bool(args.wake), "woken": False}
    if args.wake and recipient != "orchestrator":
        target_path = state_dir / "jobs" / recipient / "job.json"
        if not target_path.is_file():
            wake_info["reason"] = f"target job not found: {recipient}"
        else:
            with file_lock(_job_lock_path(state_dir, recipient)):
                tjob = read_json(target_path)
                status = tjob.get("status")
                from_orch = sender == "orchestrator"
                max_wakes = int(tjob.get("max_wakes", 0))
                wake_count = int(tjob.get("wake_count", 0))

                if status == "killed" or tjob.get("worktree_cleaned") or not Path(tjob["cwd"]).is_dir():
                    wake_info["reason"] = f"target not wakeable (status={status}, cleaned={tjob.get('worktree_cleaned')})"
                elif not from_orch and hop > MAX_WAKE_HOPS:
                    wake_info["reason"] = f"max_hops_exceeded ({hop} > {MAX_WAKE_HOPS})"
                elif not from_orch and wake_count >= max_wakes:
                    wake_info["reason"] = f"max_wakes_reached ({wake_count}/{max_wakes})"
                elif status in ("starting", "running") and pid_alive(tjob.get("supervisor_pid")):
                    # Coalesced end-of-turn wakeup will pick this up automatically
                    wake_info["deferred"] = True
                    wake_info["reason"] = "target_running_will_coalesce_at_turn_end"
                elif not tjob.get("session_id"):
                    wake_info["reason"] = "target has no session_id yet"
                else:
                    unread = board_unread_for(state_dir, recipient, include_all=False)
                    to_deliver = unread or [entry]
                    _set_cursor(state_dir, recipient, max(int(m["seq"]) for m in to_deliver))
                    wake_prompt = _format_wake_prompt(to_deliver)
                    sup_pid = _dispatch_turn_locked(
                        state_dir,
                        tjob,
                        prompt=wake_prompt,
                        resume_session_id=tjob["session_id"],
                        model=tjob.get("model"),
                        effort=tjob.get("effort"),
                        timeout_s=int(tjob.get("timeout_s", 1800)),
                        extra_args=[],
                        is_wake=not from_orch,
                        wake_hop=hop,
                    )
                    wake_info["woken"] = True
                    wake_info["turn"] = tjob["current_turn"]
                    wake_info["supervisor_pid"] = sup_pid

    print(json.dumps({"message": entry, "wake": wake_info}, indent=2))
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    actor = args.for_actor or os.environ.get("COALITION_JOB_ID") or os.environ.get("MHO_JOB_ID") or "orchestrator"
    if args.all:
        msgs = [
            m
            for m in _read_board_unlocked(state_dir)
            if m.get("to") == actor or (m.get("to") == "all" and m.get("from") != actor)
        ]
    else:
        msgs = board_unread_for(state_dir, actor, include_all=True)

    if args.ack and msgs:
        _set_cursor(state_dir, actor, max(int(m["seq"]) for m in msgs))

    print(json.dumps({"actor": actor, "count": len(msgs), "messages": msgs}, indent=2))
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    state_dir = _resolve_existing_state_dir(args)
    msgs = _read_board_unlocked(state_dir)
    if args.since is not None:
        msgs = [m for m in msgs if int(m.get("seq", 0)) > args.since]
    if args.to:
        msgs = [m for m in msgs if m.get("to") == args.to]
    if args.from_actor:
        msgs = [m for m in msgs if m.get("from") == args.from_actor]
    if args.tail and args.tail > 0:
        msgs = msgs[-args.tail :]
    print(json.dumps({"state_dir": str(state_dir), "count": len(msgs), "messages": msgs}, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="orchestrate.py", description="Coalition — multi-harness AI CLI orchestrator")
    sub = p.add_subparsers(dest="cmd", required=True)

    # discover
    sp = sub.add_parser("discover", help="Resolve all registered harness executables and versions")
    sp.add_argument("--list-models", action="store_true", help="Also run 'agy models'")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--harnesses-file", default=None, help="Extra harnesses.json adapter config file")
    sp.set_defaults(func=cmd_discover)

    # preflight
    sp = sub.add_parser("preflight", help="Verify pinned harness:model[:effort] specs in parallel")
    sp.add_argument("spec", nargs="+", help="Format: harness[:model[:effort]]")
    sp.add_argument("--timeout", type=int, default=60, help="Per-spec timeout in seconds (default: 60)")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--harnesses-file", default=None, help="Extra harnesses.json adapter config file")
    sp.set_defaults(func=cmd_preflight)

    # spawn
    sp = sub.add_parser("spawn", help="Launch a headless worker (async by default)")
    sp.add_argument("--harness", required=True, help="Registered harness name (built-in or from harnesses.json)")
    sp.add_argument("--harnesses-file", default=None, help="Extra harnesses.json adapter config file")
    sp.add_argument("--model", default=None, help="Pinned model ID")
    sp.add_argument("--effort", default=None, help="Reasoning effort (low|medium|high|...)")
    sp.add_argument("--name", default=None, help="Short human-readable worker name")
    sp.add_argument("--prompt", default=None, help="Prompt string, or '-' to read stdin")
    sp.add_argument("--prompt-file", default=None, help="Path to a file containing the prompt")
    sp.add_argument("--cwd", default=None, help="Repo or working directory (default: current dir)")
    sp.add_argument("--state-dir", default=None, help="Override orchestrator state directory")
    sp.add_argument("--no-worktree", action="store_true", help="Run directly in --cwd without creating a git worktree")
    sp.add_argument("--read-only", action="store_true", help="Run in read-only/plan mode without creating a worktree")
    sp.add_argument("--worktree-path", default=None, help="Explicit path for the new git worktree")
    sp.add_argument("--branch", default=None, help="Explicit branch name for the new git worktree")
    sp.add_argument("--base", default="HEAD", help="Git ref to branch worktree from (default: HEAD)")
    sp.add_argument("--timeout", type=int, default=1800, help="Hard wall-clock timeout in seconds (default: 1800)")
    sp.add_argument("--max-wakes", type=int, default=0, help="Max peer-initiated wakes allowed (default: 0 = opt-in)")
    sp.add_argument(
        "--fallback",
        action="append",
        help="Opt-in failover harness[:model[:effort]] if rate-limited or in cooldown (repeatable)",
    )
    sp.add_argument(
        "--ignore-cooldown",
        action="store_true",
        help="Dispatch even if harness is in cooldown or at soft limit",
    )
    sp.add_argument(
        "--retry-on-limit",
        action="store_true",
        help="If rate-limited (and no healthy fallback), wait & probe periodically until the limit clears (e.g. 5h window)",
    )
    sp.add_argument(
        "--retry-interval",
        type=int,
        default=600,
        help="Seconds between reset probes when --retry-on-limit is set (default: 600)",
    )
    sp.add_argument(
        "--max-retry-wait",
        type=int,
        default=21600,
        help="Max seconds to wait for a usage limit to clear (default: 21600 = 6h)",
    )
    sp.add_argument("--terse", action="store_true", help="Append compact terse + minimal-diff contract")
    sp.add_argument("--env", action="append", help="Extra env var KEY=VALUE (repeatable)")
    sp.add_argument("--extra-arg", action="append", help="Extra raw CLI arg passed to harness (repeatable)")
    sp.add_argument("--wait", action="store_true", help="Wait synchronously until the worker finishes")
    sp.set_defaults(func=cmd_spawn)

    # resume
    sp = sub.add_parser("resume", help="Send a follow-up prompt to an existing worker session")
    sp.add_argument("job_id", help="Existing job_id to resume")
    sp.add_argument("--prompt", default=None, help="Follow-up prompt string, or '-' to read stdin")
    sp.add_argument("--prompt-file", default=None, help="Path to file containing follow-up prompt")
    sp.add_argument("--session-id", default=None, help="Override recorded session_id")
    sp.add_argument("--model", default=None, help="Override model for this turn")
    sp.add_argument("--effort", default=None, help="Override effort for this turn")
    sp.add_argument("--timeout", type=int, default=None, help="Override timeout in seconds")
    sp.add_argument("--terse", action="store_true", help="Append compact terse contract")
    sp.add_argument("--extra-arg", action="append", help="Extra raw CLI arg (repeatable)")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--wait", action="store_true", help="Wait synchronously for this turn to finish")
    sp.set_defaults(func=cmd_resume)

    # status
    sp = sub.add_parser("status", help="Show status of one or all jobs")
    sp.add_argument("job_id", nargs="?", default=None)
    sp.add_argument("--active", action="store_true", help="Only show starting/running/waiting jobs")
    sp.add_argument("--table", action="store_true", help="Render human-friendly terminal table instead of JSON")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--harnesses-file", default=None)
    sp.set_defaults(func=cmd_status)

    # quota
    sp = sub.add_parser("quota", help="Show per-harness usage ledger, cooldowns, and availability")
    sp.add_argument("--clear", default=None, help="Clear active cooldown for a harness")
    sp.add_argument("--set-cooldown", nargs=2, metavar=("HARNESS", "SECONDS"), help="Manually set cooldown seconds")
    sp.add_argument("--table", action="store_true", help="Render human-friendly terminal table instead of JSON")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--harnesses-file", default=None)
    sp.set_defaults(func=cmd_quota)

    # merge
    sp = sub.add_parser("merge", help="Safely merge/squash/cherry-pick a completed worker's branch into main repo")
    sp.add_argument("job_id")
    sp.add_argument("--strategy", choices=["merge", "squash", "cherry-pick"], default="merge")
    sp.add_argument("--message", default=None, help="Commit message (for merge or squash)")
    sp.add_argument("--cleanup", action="store_true", help="Also remove worktree and delete branch after clean merge")
    sp.add_argument("--allow-dirty", action="store_true", help="Allow merging even if worker worktree has untracked/dirty files")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_merge)

    # run-orchestrator
    sp = sub.add_parser("run-orchestrator", help="Foreground orchestrator watchdog with 5h rate-limit retry & failover")
    sp.add_argument("--harness", required=True, help="Orchestrator harness name")
    sp.add_argument("--model", default=None)
    sp.add_argument("--effort", default=None)
    sp.add_argument("--prompt", default=None, help="Orchestrator prompt string, or '-' for stdin")
    sp.add_argument("--prompt-file", default=None, help="Path to orchestrator prompt file")
    sp.add_argument("--fallback", action="append", help="Opt-in failover harness[:model[:effort]] (repeatable)")
    sp.add_argument("--timeout", type=int, default=3600, help="Per-turn timeout in seconds (default: 3600)")
    sp.add_argument("--retry-interval", type=int, default=600, help="Seconds between reset probes (default: 600)")
    sp.add_argument("--max-retry-wait", type=int, default=21600, help="Max seconds to wait across limits (default: 21600 = 6h)")
    sp.add_argument("--extra-arg", action="append")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--harnesses-file", default=None)
    sp.set_defaults(func=cmd_run_orchestrator)

    # wait
    sp = sub.add_parser("wait", help="Wait for job(s) to finish (exits 124 on timeout)")
    sp.add_argument("job_id", nargs="*", help="Job IDs to wait on (default: all active)")
    sp.add_argument("--any", action="store_true", help="Return as soon as any watched job finishes")
    sp.add_argument("--timeout", type=int, default=None, help="Max seconds to wait")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_wait)

    # collect
    sp = sub.add_parser("collect", help="Collect full result, final message, and live git verification")
    sp.add_argument("job_id")
    sp.add_argument("--turn", type=int, default=None)
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_collect)

    # logs
    sp = sub.add_parser("logs", help="Tail stdout, stderr, or final message of a job")
    sp.add_argument("job_id")
    sp.add_argument("--stream", choices=["stdout", "stderr", "final"], default="stdout")
    sp.add_argument("--turn", type=int, default=None)
    sp.add_argument("--tail", type=int, default=80, help="Lines to show (0 = all)")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_logs)

    # kill
    sp = sub.add_parser("kill", help="Terminate a running job and its process tree")
    sp.add_argument("job_id")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_kill)

    # cleanup
    sp = sub.add_parser("cleanup", help="Remove a job's git worktree (and optionally branch)")
    sp.add_argument("job_id")
    sp.add_argument("--delete-branch", action="store_true", help="Also delete the worker's git branch")
    sp.add_argument("--force", action="store_true", help="Force removal even if running, dirty, or unmerged")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_cleanup)

    # prune
    sp = sub.add_parser("prune", help="Remove metadata for finished jobs with no remaining worktree")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_prune)

    # post
    sp = sub.add_parser("post", help="Post a message to the shared inter-agent board")
    sp.add_argument("--to", required=True, help="Recipient job_id, 'orchestrator', or 'all'")
    sp.add_argument("--body", default=None, help="Message text, or '-' to read stdin (max 8KB)")
    sp.add_argument("--body-file", default=None, help="Path to file containing message text")
    sp.add_argument("--kind", choices=["note", "question", "blocker", "handoff"], default="note")
    sp.add_argument("--from", dest="from_actor", default=None, help="Sender ID (default: $COALITION_JOB_ID or 'orchestrator')")
    sp.add_argument("--wake", action="store_true", help="Wake idle single-recipient peer (requires target --max-wakes > 0)")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_post)

    # inbox
    sp = sub.add_parser("inbox", help="Read messages addressed to an actor (default: unread only)")
    sp.add_argument("--for", dest="for_actor", default=None, help="Actor ID (default: $COALITION_JOB_ID or 'orchestrator')")
    sp.add_argument("--all", action="store_true", help="Show all messages, ignoring read cursor")
    sp.add_argument("--ack", action="store_true", help="Advance read cursor to latest returned message")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_inbox)

    # board
    sp = sub.add_parser("board", help="Read-only audit view of the shared board")
    sp.add_argument("--tail", type=int, default=40, help="Show last N messages (0 = all)")
    sp.add_argument("--since", type=int, default=None, help="Only show messages with seq > N")
    sp.add_argument("--to", default=None, help="Filter by recipient")
    sp.add_argument("--from", dest="from_actor", default=None, help="Filter by sender")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.set_defaults(func=cmd_board)

    # ui
    sp = sub.add_parser("ui", help="Launch local Mission Control web dashboard (127.0.0.1:7842)")
    sp.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    sp.add_argument("--port", type=int, default=7842, help="Bind port (default: 7842)")
    sp.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--harnesses-file", default=None)
    sp.set_defaults(func=cmd_ui)

    # internal supervisor
    sp = sub.add_parser("_supervise", help=argparse.SUPPRESS)
    sp.add_argument("--state-dir", required=True)
    sp.add_argument("--job-id", required=True)
    sp.add_argument("--turn", type=int, required=True)
    sp.set_defaults(func=cmd_supervise)

    return p


def _normalize_leading_global_flags(argv: list[str]) -> list[str]:
    """Allow --cwd, --state-dir, --harnesses-file to appear before the subcommand."""
    global_opts = ("--cwd", "--state-dir", "--harnesses-file")
    leading: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-h", "--help"):
            return argv
        if any(tok.startswith(f"{opt}=") for opt in global_opts):
            leading.append(tok)
            i += 1
            continue
        if tok in global_opts and i + 1 < len(argv):
            leading.extend([tok, argv[i + 1]])
            i += 2
            continue
        break
    if leading and i < len(argv):
        return [argv[i], *leading, *argv[i + 1 :]]
    return argv


def main() -> int:
    parser = build_parser()
    args = parser.parse_args(_normalize_leading_global_flags(sys.argv[1:]))
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
