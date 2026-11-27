#!/usr/bin/env python3
"""Install, sync, verify, or uninstall the `coalition` skill across AI CLI harnesses.

Supports:
- Antigravity (`agy`)    -> ~/.gemini/config/skills/coalition
- Claude Code (`claude`) -> ~/.claude/skills/coalition
- Codex CLI (`codex`)    -> ~/.codex/skills/coalition

Works on Linux, macOS, WSL, and Windows (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path

SKILL_NAME = "coalition"
REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_SOURCE = REPO_ROOT / "skill"
ORCHESTRATE_PY = SKILL_SOURCE / "scripts" / "orchestrate.py"

HARNESS_REL_PATHS: dict[str, tuple[str, ...]] = {
    "agy": (".gemini", "config", "skills", SKILL_NAME),
    "claude": (".claude", "skills", SKILL_NAME),
    "codex": (".codex", "skills", SKILL_NAME),
}


def target_for(home: Path, harness: str) -> Path:
    return home.joinpath(*HARNESS_REL_PATHS[harness])


def detect_harnesses(home: Path) -> list[str]:
    """Return harnesses that appear installed (CLI on PATH or config dir exists)."""
    detected: list[str] = []
    for h, rel in HARNESS_REL_PATHS.items():
        if shutil.which(h) or (home / rel[0]).is_dir():
            detected.append(h)
    return detected or list(HARNESS_REL_PATHS.keys())


def install_to(dest: Path, use_symlink: bool) -> str:
    if dest.exists() and not dest.is_symlink() and dest.resolve() == SKILL_SOURCE.resolve():
        return f"skipped {dest} (same as source)"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)

    if use_symlink:
        dest.symlink_to(SKILL_SOURCE, target_is_directory=True)
        return f"symlinked {dest} -> {SKILL_SOURCE}"
    shutil.copytree(
        SKILL_SOURCE,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    return f"copied {SKILL_SOURCE} -> {dest}"


def uninstall_from(dest: Path) -> str:
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
        return f"removed symlink {dest}"
    if dest.is_dir():
        if dest.resolve() == SKILL_SOURCE.resolve():
            return f"skipped {dest} (same as source)"
        shutil.rmtree(dest)
        return f"removed directory {dest}"
    return f"not present: {dest}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install or sync the coalition skill across agy, claude, and codex."
    )
    parser.add_argument(
        "--harnesses",
        nargs="+",
        choices=list(HARNESS_REL_PATHS.keys()),
        default=None,
        help="Specific harnesses to install for (default: auto-detect installed harnesses, or all if none found)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Install for all three harnesses (agy, claude, codex) regardless of detection",
    )
    parser.add_argument(
        "--copy",
        action="store_true",
        help="Copy files instead of symlinking (always used on Windows and for --win-user-dir)",
    )
    parser.add_argument(
        "--win-user-dir",
        default=None,
        help="Optional Windows user profile path from WSL, e.g. '/mnt/c/Users/<YourUser>'",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Run 'orchestrate.py discover' after installing to verify available CLIs",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove installed coalition skill symlinks/copies",
    )
    args = parser.parse_args()

    if not SKILL_SOURCE.is_dir():
        raise SystemExit(f"Skill source directory not found: {SKILL_SOURCE}")

    home = Path.home()
    if args.harnesses:
        selected = args.harnesses
    elif args.all or args.uninstall:
        selected = list(HARNESS_REL_PATHS.keys())
    else:
        selected = detect_harnesses(home)

    is_windows = platform.system() == "Windows"
    use_symlink = not is_windows and not args.copy

    if args.uninstall:
        for h in selected:
            print(uninstall_from(target_for(home, h)))
        if args.win_user_dir:
            win_home = Path(args.win_user_dir)
            for h in selected:
                print(uninstall_from(target_for(win_home, h)))
        return 0

    for h in selected:
        print(install_to(target_for(home, h), use_symlink=use_symlink))

    if args.win_user_dir:
        win_home = Path(args.win_user_dir)
        if not win_home.is_dir():
            raise SystemExit(f"Windows user dir not accessible: {win_home}")
        for h in selected:
            print(install_to(target_for(win_home, h), use_symlink=False))

    if args.verify:
        res = subprocess.run([sys.executable, str(ORCHESTRATE_PY), "discover"], capture_output=True, text=True)
        if res.returncode != 0:
            print(res.stderr, file=sys.stderr)
            return res.returncode
        data = json.loads(res.stdout)
        print("\nVerification (orchestrate.py discover):")
        for h, info in data.get("harnesses", {}).items():
            status = f"OK ({info.get('version') or info.get('exe')})" if info.get("available") else "not found"
            print(f"  - {h:6s}: {status}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
