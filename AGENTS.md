# AGENTS.md — Agentic Setup & Development Guide

This file is designed so any coding agent (`claude`, `codex`, `agy`, etc.) can
install, verify, or contribute to **Coalition** deterministically in minimal
steps.

## 1. Agentic Installation Procedure

When a user asks you to install `coalition` on their machine:

1. **Install the skill** into the user's detected CLI skill directories and
   verify which local CLIs are available:
   ```bash
   python3 scripts/install.py --verify
   ```
   - Use `--all` if the user wants it installed into all three directories
     (`~/.gemini/config/skills/coalition`, `~/.claude/skills/coalition`,
     `~/.codex/skills/coalition`) even before installing a CLI.
   - On WSL, if the user also uses native Windows CLIs, pass
     `--win-user-dir "/mnt/c/Users/<WindowsUser>"`.
   - On Windows, use `python scripts\install.py --verify` (copies files instead
     of symlinking).

2. **Run the offline test suite** (zero network/API calls, ~2 seconds):
   ```bash
   python3 -m unittest discover -s tests -v
   ```

3. **Adding a custom CLI harness (if requested)**:
   - Run `<cli> --help` to identify non-interactive prompt flags, model flags,
     optional resume flags, and output format (`json`, `jsonl`, or `text`).
   - Add an entry to `~/.config/coalition/harnesses.json` (or
     `.coalition/harnesses.json` for a single repo), following
     `examples/harnesses.example.json`.
   - Verify with `python3 skill/scripts/orchestrate.py discover` and
     `preflight <name>:<model>`.

4. **Report back concisely**:
   - Which skill paths were installed.
   - Which harnesses (`agy`, `claude`, `codex`) were detected by `discover`.
   - Test suite pass/fail count.
   - Reminder to restart or open a new CLI session if the harness caches skill
     discovery at startup.

## 2. Repository Layout

- `skill/SKILL.md` — Cross-harness skill runbook loaded by `agy`, `claude`, and `codex`.
- `skill/scripts/orchestrate.py` — Zero-dependency Python 3.10+ dispatcher CLI.
- `skill/references/harness-flags.md` — Exact CLI invocation flags and env var docs.
- `scripts/install.py` — Cross-platform installer, verifier, and uninstaller.
- `tests/test_orchestrate.py` — Offline `unittest` suite using mock CLIs.

## 3. Coding Conventions

- **Zero third-party Python dependencies** — stdlib only, Python 3.10+.
- **Cross-platform parity** — Keep Linux, macOS, WSL, and Windows working
  (use `pathlib.Path`, cross-platform `file_lock`, and avoid POSIX-only shell
  assumptions).
- **Never hardcode personal paths, usernames, or private model names** in
  committed files.
- **Test every change** with `python3 -m unittest discover -s tests -v`.
