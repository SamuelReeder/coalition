#!/usr/bin/env python3
"""Install, sync, verify, or uninstall the `coalition` skill across AI CLI harnesses.

Built-in skill directories:
- Antigravity (`agy`)    -> ~/.gemini/config/skills/coalition
- Claude Code (`claude`) -> ~/.claude/skills/coalition
- Codex CLI (`codex`)    -> ~/.codex/skills/coalition
- Gemini CLI (`gemini`)  -> ~/.gemini/skills/coalition
- OpenCode (`opencode`)  -> ~/.config/opencode/skills/coalition
- Copilot (`copilot`)    -> ~/.copilot/skills/coalition

Also honors custom harnesses with a `skill_dir` field in
`~/.config/coalition/harnesses.json` (or `--harnesses-file`).
Works on Linux, macOS, WSL, and Windows (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

SKILL_NAME = "coalition"
REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_SOURCE = REPO_ROOT / "skill"
ORCHESTRATE_PY = SKILL_SOURCE / "scripts" / "orchestrate.py"
IS_WINDOWS = platform.system() == "Windows"

BUILTIN_SKILL_REL_PATHS: dict[str, tuple[str, ...]] = {
    "agy": (".gemini", "config", "skills", SKILL_NAME),
    "claude": (".claude", "skills", SKILL_NAME),
    "codex": (".codex", "skills", SKILL_NAME),
    "gemini": (".gemini", "skills", SKILL_NAME),
    "opencode": (".config", "opencode", "skills", SKILL_NAME),
    "copilot": (".copilot", "skills", SKILL_NAME),
}


def default_user_harnesses_path() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "coalition"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "coalition"
    return base / "harnesses.json"


def load_skill_targets(home: Path, harnesses_file: str | None = None) -> dict[str, Path]:
    targets: dict[str, Path] = {
        h: home.joinpath(*rel) for h, rel in BUILTIN_SKILL_REL_PATHS.items()
    }
    sources = [default_user_harnesses_path()]
    if os.environ.get("COALITION_HARNESSES_FILE"):
        sources.append(Path(os.environ["COALITION_HARNESSES_FILE"]).expanduser())
    if harnesses_file:
        sources.append(Path(harnesses_file).expanduser())
    for src in sources:
        if not src.is_file():
            continue
        raw = json.loads(src.read_text(encoding="utf-8"))
        entries = raw.get("harnesses") if isinstance(raw.get("harnesses"), dict) else raw
        if not isinstance(entries, dict):
            continue
        for name, cfg in entries.items():
            if isinstance(cfg, dict) and cfg.get("skill_dir"):
                sdir = str(cfg["skill_dir"])
                if sdir.startswith("~/"):
                    targets[name.strip().lower()] = home / sdir[2:]
                else:
                    targets[name.strip().lower()] = Path(sdir).expanduser()
    return targets


def detect_harnesses(home: Path, targets: dict[str, Path]) -> list[str]:
    """Return harnesses that appear installed (CLI on PATH or top-level config dir exists)."""
    detected: list[str] = []
    for h, dest in targets.items():
        cli_found = bool(shutil.which(h))
        rel_exists = False
        if h in BUILTIN_SKILL_REL_PATHS:
            rel = BUILTIN_SKILL_REL_PATHS[h]
            # Check e.g. ~/.claude, ~/.codex, ~/.gemini/config, ~/.config/opencode
            check_dir = home.joinpath(*rel[:2]) if rel[0] in (".config", ".gemini") and len(rel) > 3 else home / rel[0]
            rel_exists = check_dir.is_dir()
        if cli_found or rel_exists:
            detected.append(h)
    return detected or ["agy", "claude", "codex"]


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


def install_cli_shim(home: Path, orchestrate_target: Path, windows: bool) -> str:
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if windows:
        shim = bin_dir / "coalition.cmd"
        shim.write_text(f'@echo off\r\npython "{orchestrate_target}" %*\r\n', encoding="utf-8")
        return f"installed CLI shim {shim}"
    shim = bin_dir / "coalition"
    shim.write_text(f'#!/usr/bin/env bash\nexec python3 "{orchestrate_target}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return f"installed CLI shim {shim}"


def uninstall_cli_shim(home: Path, windows: bool) -> str:
    shim = home / ".local" / "bin" / ("coalition.cmd" if windows else "coalition")
    if shim.exists() or shim.is_symlink():
        shim.unlink()
        return f"removed CLI shim {shim}"
    return f"not present: {shim}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install or sync the coalition skill across installed AI CLI harnesses."
    )
    parser.add_argument(
        "--harnesses",
        nargs="+",
        default=None,
        help="Specific harnesses to install for (default: auto-detect installed harnesses)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Install for all registered harnesses regardless of detection",
    )
    parser.add_argument(
        "--harnesses-file",
        default=None,
        help="Optional custom harnesses.json defining additional skill_dir targets",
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
        "--no-bin",
        action="store_true",
        help="Do not install the 'coalition' CLI shim into ~/.local/bin",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove installed coalition skill symlinks/copies and CLI shim",
    )
    args = parser.parse_args()

    if not SKILL_SOURCE.is_dir():
        raise SystemExit(f"Skill source directory not found: {SKILL_SOURCE}")

    home = Path.home()
    targets = load_skill_targets(home, harnesses_file=args.harnesses_file)

    if args.harnesses:
        unknown = [h for h in args.harnesses if h not in targets]
        if unknown:
            raise SystemExit(f"Unknown harness(es): {', '.join(unknown)}. Known: {', '.join(sorted(targets))}")
        selected = args.harnesses
    elif args.all or args.uninstall:
        selected = list(targets.keys())
    else:
        selected = detect_harnesses(home, targets)

    use_symlink = not IS_WINDOWS and not args.copy

    if args.uninstall:
        for h in selected:
            print(uninstall_from(targets[h]))
        if not args.no_bin:
            print(uninstall_cli_shim(home, windows=IS_WINDOWS))
        if args.win_user_dir:
            win_home = Path(args.win_user_dir)
            win_targets = load_skill_targets(win_home, harnesses_file=args.harnesses_file)
            for h in selected:
                if h in win_targets:
                    print(uninstall_from(win_targets[h]))
            if not args.no_bin:
                print(uninstall_cli_shim(win_home, windows=True))
        return 0

    for h in selected:
        print(install_to(targets[h], use_symlink=use_symlink))
    if not args.no_bin:
        print(install_cli_shim(home, ORCHESTRATE_PY, windows=IS_WINDOWS))

    if args.win_user_dir:
        win_home = Path(args.win_user_dir)
        if not win_home.is_dir():
            raise SystemExit(f"Windows user dir not accessible: {win_home}")
        win_targets = load_skill_targets(win_home, harnesses_file=args.harnesses_file)
        for h in selected:
            if h in win_targets:
                print(install_to(win_targets[h], use_symlink=False))
        if not args.no_bin and selected:
            win_orch = win_targets[selected[0]] / "scripts" / "orchestrate.py"
            print(install_cli_shim(win_home, win_orch, windows=True))

    if args.verify:
        cmd = [sys.executable, str(ORCHESTRATE_PY), "discover"]
        if args.harnesses_file:
            cmd += ["--harnesses-file", args.harnesses_file]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            print(res.stderr, file=sys.stderr)
            return res.returncode
        data = json.loads(res.stdout)
        print("\nVerification (orchestrate.py discover):")
        for h, info in data.get("harnesses", {}).items():
            status = f"OK ({info.get('version') or info.get('exe')})" if info.get("available") else "not found"
            print(f"  - {h:10s}: {status}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
