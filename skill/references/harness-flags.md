# Harness Flags, Paths, and Troubleshooting Reference

This reference documents how [orchestrate.py](../scripts/orchestrate.py) invokes
and parses each CLI harness on Linux, macOS, WSL, and Windows.

## Exact Headless Invocations

### Antigravity (`agy`)
- **Initial turn**:
  ```text
  agy -p <prompt> --model <model> [--effort <effort>] --mode <auto|plan> \
      --dangerously-skip-permissions --disable-slash-commands \
      --output-format json --print-timeout <N>s
  ```
- **Resume turn**: adds `--resume <session_id>`.
- **Windows long prompts**: If `len(prompt) > 20000` (or `> 4000` when invoked
  via a `.cmd` shim) on Windows, `orchestrate.py` writes `prompt_input.md` in
  the turn directory and passes a short `-p` pointer to avoid command-line
  length limits.
- **Default install paths**:
  - Linux/macOS/WSL: `~/.local/bin/agy`
  - Windows: `%LOCALAPPDATA%\Microsoft\WinGet\Links\agy.exe`
- **Sandbox note**: `agy` writes runtime state to `~/.gemini/antigravity-cli`
  (or `%USERPROFILE%\.gemini\antigravity-cli` on Windows). If invoked from
  inside a restricted nested sandbox that makes that directory read-only, run
  `orchestrate.py` outside the sandbox or grant write access to that directory.

### Claude Code (`claude`)
- **Initial turn**:
  ```text
  claude -p --model <model> [--effort <effort>] \
         [--permission-mode plan | --dangerously-skip-permissions] \
         --output-format json
  ```
  *(Prompt is delivered via stdin; `--fallback-model` is intentionally omitted
  so pinned-model failures surface immediately.)*
- **Resume turn**: adds `--resume <session_id>`.
- **Default install paths**:
  - Linux/macOS/WSL: `~/.local/bin/claude`
  - Windows: `%USERPROFILE%\.local\bin\claude.exe` (preferred over `.cmd` shims)

### Codex CLI (`codex`)
- **Initial turn**:
  ```text
  codex exec -C <cwd> -m <model> [-c model_reasoning_effort="<effort>"] \
        [-s read-only | --dangerously-bypass-approvals-and-sandbox] --json \
        -o <turn_dir>/codex_last_message.txt -
  ```
  *(Prompt is delivered via stdin via `-`.)*
- **Resume turn**:
  ```text
  codex exec resume -m <model> [-c model_reasoning_effort="<effort>"] \
        [-s read-only | --dangerously-bypass-approvals-and-sandbox] --json \
        -o <turn_dir>/codex_last_message.txt <session_id> -
  ```
- **Default install paths**:
  - Linux/macOS/WSL: `~/.nvm/versions/node/<ver>/bin/codex` or `PATH`
  - Windows: `%LOCALAPPDATA%\Programs\OpenAI\Codex\codex.exe` (preferred over `.cmd` shims)

## Built-In Declarative Harnesses

In addition to the three native adapters (`agy`, `claude`, `codex`), Coalition
ships built-in declarative adapters for:
- **`gemini`** (`gemini -p "" --output-format json --yolo`, prompt via stdin, `--resume {session_id}`, `--model {model}`)
- **`opencode`** (`opencode run --format json <prompt>`, JSONL output, `--session {session_id}`, `--model {model}`)
- **`copilot`** (`copilot --allow-all-tools -p <prompt>`, text output, `--model {model}`)

## Adding Any Custom CLI (`harnesses.json`)

Coalition automatically merges custom harness adapters from (in increasing
priority order):
1. `~/.config/coalition/harnesses.json` (Windows: `%APPDATA%\coalition\harnesses.json`)
2. `<repo-root>/.coalition/harnesses.json`
3. `$COALITION_HARNESSES_FILE`
4. `--harnesses-file <path>`

Example entry:
```json
{
  "harnesses": {
    "my-cli": {
      "exe": "my-cli",
      "prompt_via": "stdin",
      "invoke": ["run", "--json"],
      "resume": ["run", "--resume", "{session_id}", "--json"],
      "model_args": ["--model", "{model}"],
      "effort_args": ["--effort", "{effort}"],
      "read_only_args": ["--read-only"],
      "output_format": "json",
      "session_id_keys": ["session_id", "id"],
      "result_keys": ["result", "response", "text"],
      "model_keys": ["model"],
      "skill_dir": "~/.my-cli/skills/coalition"
    }
  }
}
```
Supported `prompt_via` values: `"stdin"`, `"arg"`, `"flag"` (with `prompt_flag`, default `"-p"`).
Supported `output_format` values: `"json"`, `"jsonl"`, `"text"` (raw stdout as final message).

## Environment Variables

**User overrides:**
- `COALITION_STATE_DIR`: Override default state directory
  (`~/.cache/coalition/<repo>-<hash>` on Linux/macOS/WSL,
  `%LOCALAPPDATA%\coalition\<repo>-<hash>` on Windows). Canonical repo root is
  resolved via `git rev-parse --git-common-dir`, so commands run inside linked
  worktrees automatically resolve to the same `state_dir`.
- `COALITION_HARNESSES_FILE`: Path to an extra `harnesses.json` adapter file.
- `COALITION_<HARNESS>_BIN`: Override auto-resolved executable path for any
  harness (e.g., `COALITION_CLAUDE_BIN`, `COALITION_MY_CLI_BIN`).

**Injected into every spawned worker:**
- `COALITION_STATE_DIR`, `COALITION_JOB_ID`, `COALITION_JOB_NAME`,
  `COALITION_HARNESS`, `COALITION_ORCHESTRATE_PY`

## Inter-Agent Board Storage

- `<state-dir>/board.jsonl`: Locked append-only JSONL log (`board.lock` via
  `fcntl.flock` on POSIX, `msvcrt.locking` on Windows). Max 8 KB per message.
- `<state-dir>/board_cursors/<actor>.json`: Per-actor read cursor (`last_seq`).
- `<state-dir>/jobs/<job_id>/job.lock`: Per-job lock serializing `job.json`
  state transitions across `spawn`, `resume`, `post --wake`, `kill`, `cleanup`,
  and `_supervise`.
