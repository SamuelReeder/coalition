# Coalition

**Unify the AI CLI subscriptions you already pay for into one orchestrated engineering team.**

Coalition lets you prompt **any one** of your local coding-agent CLIs as the orchestrator, and delegate parallel sub-tasks across all of your other AI CLI subscriptions in isolated git worktrees with pinned models, verified diffs, session resume, and a shared inter-agent message board.

- **Built-in support (zero config):** **Claude Code (`claude`)**, **Codex CLI (`codex`)**, **Antigravity (`agy`)**, **Gemini CLI (`gemini`)**, **OpenCode (`opencode`)**, and **Copilot CLI (`copilot`)**.
- **Pluggable to any CLI:** Register *any* other coding-agent CLI (Aider, Goose, Cursor, Qwen Code, internal tools, etc.) in ~10 lines of JSON via `~/.config/coalition/harnesses.json` or `.coalition/harnesses.json` (see [examples/harnesses.example.json](./examples/harnesses.example.json)).
- **Zero API keys, zero extra billing:** Uses the official local CLIs you already installed and authenticated.
- **Zero dependencies, zero MCP/daemon setup:** Pure Python 3.10+ stdlib (`orchestrate.py`) + a portable cross-harness `SKILL.md`.
- **Cross-platform:** Linux, macOS, WSL, and native Windows.

```text
                You (single prompt in claude, codex, or agy)
                                    │
                                    ▼
                        ┌───────────────────────┐
                        │   Orchestrator CLI    │  owns main branch, task
                        │  (claude|codex|agy)   │  decomposition & merges
                        └──────────┬────────────┘
                                   │ orchestrate.py
          ┌────────────────────────┼────────────────────────┐
          ▼                        ▼                        ▼
  ┌───────────────┐        ┌───────────────┐        ┌───────────────┐
  │ Worker: agy   │        │ Worker: claude│        │ Worker: codex │
  │ worktree #1   │◄──────►│ worktree #2   │◄──────►│ worktree #3   │
  └───────────────┘        └───────────────┘        └───────────────┘
                   shared locked board.jsonl + cursors
```

---

## Install in 10 Seconds

### Option A — Agentic Setup (Recommended)
Paste this into **Claude Code**, **Codex**, or **Antigravity**:

> Clone `https://github.com/SamuelReeder/coalition` into `~/coalition`, follow `AGENTS.md` to install the `coalition` skill for my installed CLIs, and verify it passes discovery and tests.

### Option B — Manual Setup
```bash
git clone https://github.com/SamuelReeder/coalition.git ~/coalition
cd ~/coalition
python3 scripts/install.py --verify
```

On Windows PowerShell:
```powershell
git clone https://github.com/SamuelReeder/coalition.git $HOME\coalition
cd $HOME\coalition
python scripts\install.py --verify
```

Sync from WSL to native Windows at the same time:
```bash
python3 scripts/install.py --win-user-dir "/mnt/c/Users/<YourWindowsUser>" --verify
```

---

## Quick Usage

Open **any** installed harness (`claude`, `codex`, or `agy`) inside a project repo and prompt it:

> Use the `coalition` skill. Act as the orchestrator: break this task into independent sub-tasks with disjoint file scopes, preflight the models first, and delegate in parallel across:
> - `agy` (`<your-agy-model>`) for `<lane 1>`
> - `claude` (`<your-claude-model>`, effort `high`) for `<lane 2>`
> - `codex` (`<your-codex-model>`, effort `medium`) for `<lane 3>`
> Have workers post key findings/blockers to the shared board, verify each diff/test run with `collect`, and merge verified commits incrementally.

---

## Key Capabilities

| Capability | How Coalition Handles It |
| --- | --- |
| **Pinned-model preflight** | `preflight` checks all requested `harness:model[:effort]` specs in parallel and flags `model_mismatch: true` if a CLI silently falls back. |
| **Git worktree isolation** | Every `spawn` gets its own linked git worktree + branch (`coalition/<job_id>`), with canonical `--git-common-dir` state resolution. |
| **Async parallel dispatch** | Detached supervisor drains stdout/stderr to logs, enforces hard wall-clock timeouts with full process-tree kill, and supports `wait --any` / `wait --all`. |
| **Verified mutation collection** | Never trusts exit code `0` alone: `collect` verifies `HEAD`, `commits_ahead`, `dirty_files`, `diff_stat`, and model match. |
| **Multi-turn session resume** | `resume <job_id>` continues a finished worker's native session inside its existing worktree. |
| **Inter-agent message board** | Locked append-only `board.jsonl` with `post`, `inbox --ack`, `board`, and opt-in budgeted peer wakeups (`--max-wakes N`, default `0`, 3-hop cap, coalesced end-of-turn delivery). |
| **Usage limits & failover** | Detects 429/rate-limit/quota errors (`status: "rate_limited"`), parses reset windows into a per-harness `quota` ledger (1h/24h turns, tokens, cost, cooldowns, optional soft caps), and supports opt-in same-worktree `--fallback`. |
| **Safe cleanup** | `cleanup` refuses to delete running jobs, dirty worktrees, or unmerged branches unless `--force` is passed. |

---

## CLI Quick Reference

*(After running `install.py`, you can use `coalition` directly if `~/.local/bin` is on your `PATH`, or `python3 skill/scripts/orchestrate.py`.)*

```bash
# Discover installed CLIs & verify pinned models
coalition discover
coalition preflight claude:<model>:high agy:<model>

# Spawn parallel workers (with optional failover & 5h limit retry)
coalition spawn --harness agy --model <model> --name lane-a --terse --retry-on-limit --prompt "..."
coalition spawn --harness claude --model <model> --effort high --fallback codex:<model> --name lane-b --terse --prompt "..."
coalition spawn --harness codex --model <model> --read-only --name audit --prompt "..."

# Monitor (JSON for agents, --table for terminal, or live web dashboard)
coalition ui                          # opens Mission Control at http://127.0.0.1:7842
coalition status --table
coalition quota --table
coalition wait --any --timeout 300
coalition collect <job_id>
coalition resume <job_id> --prompt "Address the edge case in ..."

# Shared inter-agent board
coalition post --to all --kind note --body "Interface contract finalized."
coalition inbox --ack
coalition board --tail 20

# Safely merge a verified worker branch and clean up
coalition merge <job_id> --strategy cherry-pick --cleanup
coalition prune

# Overnight / 5-hour-limit orchestrator watchdog (auto-probes & resumes on limit)
coalition run-orchestrator --harness claude --model <model> \
  --fallback codex:<model> --retry-interval 600 --max-retry-wait 21600 \
  --prompt-file orchestrator-plan.md
```

---

## Starter Prompts (Copy & Paste)

- **Parallel feature build:** *"Use the `coalition` skill. Break this feature into independent modules with disjoint file scopes, preflight my installed CLIs, fan out implementation across `claude` and `codex`, verify tests with `collect`, and integrate with `coalition merge --cleanup`."*
- **Bug hunt / audit:** *"Use the `coalition` skill. Spawn `--read-only` investigators across `agy`, `claude`, and `codex` to diagnose `<bug>` from different angles, have them post hypotheses to the shared board, then spawn a single fix worker once we converge."*
- **Math / proofs / granular problem solving:** *"Use the `coalition` skill. Pick the highest-leverage open sub-problems, delegate independent lemmas to parallel workers with `--retry-on-limit`, have them post proved helper signatures to the board, and merge verified proofs one by one."*
- **Overnight 5-hour-limit run:** Launch with `coalition run-orchestrator --harness claude --model <model> --retry-interval 600 --max-retry-wait 21600 --prompt-file plan.md` so both the orchestrator and its workers automatically pause, probe, and resume when 5-hour windows reset.

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests use local mock CLIs (zero network calls, zero API usage) and run on Linux, macOS, and Windows.

## License

MIT — see [LICENSE](./LICENSE).
