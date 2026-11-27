---
name: coalition
description: >-
  Orchestrate parallel subagent workers across any local AI CLI harnesses
  (built-in: `claude`, `codex`, `agy`, `gemini`, `opencode`, `copilot`, plus
  any custom CLI registered in `harnesses.json`) with pinned models, automatic
  git worktree isolation, async dispatch, session resume, shared inter-agent
  message board, and verified diff/commit collection. Use when the user asks
  you to act as an orchestrator and delegate tasks across their local AI CLI
  subscriptions or specific models.
---

# Coalition — Multi-Harness Orchestrator

Act as the **sole orchestrator** for the user's request. Choose and decompose
tasks, maintain ownership of the main branch, merges, and shared locks, and
delegate granular implementation, proof/solving, debugging, research, and review
tasks to headless worker CLIs via [orchestrate.py](./scripts/orchestrate.py).

## Quick Workflow

### 1. Discover & Preflight (once per session)

Resolve installed CLIs and verify the user's requested `(harness, model, effort)`
specs in parallel before dispatching real work. Never silently fall back to an
unapproved model; `preflight` flags `model_mismatch: true` if a harness reports
a different model than requested.

```bash
python3 scripts/orchestrate.py discover
# Substitute the exact models the user requested:
python3 scripts/orchestrate.py preflight \
  codex:<codex-model>:medium \
  agy:<agy-model> \
  claude:<claude-model>:high
```

*(On Windows, use `python` instead of `python3`. Reference `orchestrate.py` by
its full path inside this skill directory.)*

### 2. Plan Disjoint Work Lanes

Before spawning workers:
- Split the problem into independent, well-scoped sub-tasks with **disjoint
  writable file scopes** so workers never collide on the same files.
- Keep one persistent build cache per lane when compiling heavy projects
  (pass `--env CARGO_TARGET_DIR=...` or similar).
- **Privacy boundary:** All workers sharing the same `--state-dir` can read the
  shared message board (`board.jsonl`). Keep restricted or sensitive data out of
  worker prompts and off the board (or use a separate `--state-dir` for isolated
  trust domains).

### 3. Spawn Parallel Workers (Async + Isolated Worktrees)

By default, `spawn` creates an isolated git worktree + branch
(`coalition/<job_id>`) branched from `HEAD`, runs the worker in a detached
supervisor with a hard timeout, drains stdout/stderr to logs, injects worker
identity env vars (`COALITION_STATE_DIR`, `COALITION_JOB_ID`,
`COALITION_JOB_NAME`, `COALITION_HARNESS`, `COALITION_ORCHESTRATE_PY`), and
returns immediately with a `job_id`.

```bash
python3 scripts/orchestrate.py spawn \
  --harness agy \
  --model <agy-model> \
  --name subproblem-a \
  --terse \
  --timeout 1800 \
  --prompt "Solve/implement <specific scoped task> and verify with <exact test command>."

python3 scripts/orchestrate.py spawn \
  --harness claude \
  --model <claude-model> \
  --effort high \
  --name subproblem-b \
  --terse \
  --prompt-file /path/to/task-brief.md

python3 scripts/orchestrate.py spawn \
  --harness codex \
  --model <codex-model> \
  --effort medium \
  --name audit-lane \
  --read-only \
  --terse \
  --prompt "Read-only audit of recent changes in src/..."
```

Key flags:
- `--terse`: Appends a ~45-token minimal-diff & concise-output contract.
- `--read-only`: Runs in read-only/plan mode without creating a worktree.
- `--no-worktree`: Runs directly in `--cwd` (note: still has write permissions unless `--read-only` is set).
- `--max-wakes N`: Allow up to `N` peer-initiated board wakeups (default `0` = passive board only; opt-in per collaborative lane, e.g. `--max-wakes 2`).
- `--fallback harness[:model[:effort]]`: Opt-in failover target (repeatable) if the primary harness hits a rate/usage limit or is in cooldown — hands off in the **same worktree** preserving partial edits.
- `--retry-on-limit`: If rate-limited and no healthy fallback is available, wait and probe periodically (`--retry-interval 600`, `--max-retry-wait 21600` = 6h) and auto-resume once the limit clears.
- `--ignore-cooldown`: Bypass active cooldown/soft-limit checks when spawning.
- `--base <ref>`: Branch the worktree from a specific commit/branch (default `HEAD`).
- `--env KEY=VAL`: Repeatable per-lane environment variables.
- `--wait`: Block until this worker finishes (exits `124` on timeout).

### 4. Inter-Agent Communication (`post`, `inbox`, `board`)

Workers and the orchestrator share a locked append-only message board in
`<state-dir>/board.jsonl` (max 8 KB per message; write large artifacts to a file
and post the path). Because `COALITION_STATE_DIR`, `COALITION_JOB_ID`, and
`COALITION_ORCHESTRATE_PY` are injected automatically, workers can post
findings, lemmas, interface contracts, or blockers directly:

```bash
# Worker or orchestrator posts a note/question/blocker/handoff
python3 "$COALITION_ORCHESTRATE_PY" post --to all --kind note \
  --body "Helper API ready in foo.py (commit abc123); signature: ..."

# Post to a specific peer and wake it if idle (only if target has --max-wakes > 0)
# If target is currently running, the wake coalesces automatically at turn end.
python3 "$COALITION_ORCHESTRATE_PY" post --to <peer_job_id> --kind handoff --wake \
  --body "Helper API ready; please wire it into bar.py."

# Check unread inbox messages (defaults to $COALITION_JOB_ID or 'orchestrator')
python3 scripts/orchestrate.py inbox --ack

# Orchestrator audit view of recent board traffic
python3 scripts/orchestrate.py board --tail 30
```

Wake safety rules:
- `--wake` is forbidden on broadcasts (`--to all`) — single `job_id` only.
- Peer wakes are opt-in (`--max-wakes N`, default `0`) and capped at 3 hops to
  prevent ping-pong loops; orchestrator-initiated wakes are always allowed.
- `status` and `wait` report `unread_board_messages` for `orchestrator`.

### 5. Monitor, Wait Reactively, and Collect Evidence

Never trust exit code `0` alone. Always inspect `collect` output, which verifies
`git rev-parse HEAD`, `git status --porcelain`, `commits_ahead`, `diff_stat`,
`model_mismatch`, and the final message.

```bash
# Overview of active workers + unread board count + quota alerts
python3 scripts/orchestrate.py status --active

# Inspect per-harness usage ledger, active cooldowns, and soft limits
python3 scripts/orchestrate.py quota
python3 scripts/orchestrate.py quota --clear <harness>

# Wait until ANY active worker finishes (reactive loop) or ALL finish
# Returns exit code 124 and timed_out=true if --timeout expires
python3 scripts/orchestrate.py wait --any --timeout 300
python3 scripts/orchestrate.py wait <job_id_1> <job_id_2>

# Full structured report + live git verification
python3 scripts/orchestrate.py collect <job_id>

# Inspect raw logs (--tail 0 prints the entire file) or terminate a stalled job
python3 scripts/orchestrate.py logs <job_id> --stream stderr --tail 100
python3 scripts/orchestrate.py kill <job_id>
```

### 6. Follow Up (Resume), Integrate, and Clean Up

- **Need revisions or a follow-up step?** Resume the same worker session in its
  existing worktree (preserves full conversation context):
  ```bash
  python3 scripts/orchestrate.py resume <job_id> \
    --terse \
    --prompt "Fix the failing edge-case test in tests/foo and re-run."
  ```
- **Ready to integrate?** Review `git diff <base_commit>..<head_commit>` in the
  worker's worktree/branch, then integrate safely with `merge` (verifies clean
  repo, merges/cherry-picks/squashes, and optionally cleans up):
  ```bash
  python3 scripts/orchestrate.py merge <job_id> --strategy cherry-pick --cleanup
  python3 scripts/orchestrate.py prune
  ```
  *(Or run `cleanup <job_id> --delete-branch` manually after merging; `cleanup`
  refuses to remove running jobs, dirty worktrees, or unmerged branches unless
  `--force` is passed.)*

## Orchestrator Discipline

1. **Stay focused on orchestration**: Delegate granular technical work and keep
   independent lanes moving instead of getting pulled into one deep rabbit hole.
2. **Separate proof from hypotheses**: Require workers to report base/head SHA,
   exact verification commands, and pass/fail counts.
3. **Integrate incrementally**: Merge/cherry-pick one verified change at a time
   and re-verify on the integration branch.
4. **Cross-platform details**: See [harness-flags.md](./references/harness-flags.md)
   for exact CLI flags, Windows/macOS/Linux path resolution, sandbox notes, and
   JSON parsing details.
