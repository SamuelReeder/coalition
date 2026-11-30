<div align="center">

# Coalition

**Throw all your AI CLI subscriptions at one big task.**

Unify **Claude Code**, **Codex**, **Antigravity**, **Gemini CLI**, **OpenCode**, and **Copilot** into one orchestrated engineering team — zero API keys, zero extra billing, zero dependencies.

</div>

---

Coalition lets you prompt **any one** of your local coding-agent CLIs as the orchestrator, and delegate parallel work across all your other AI CLI subscriptions in isolated git worktrees — with verified diffs, session resume, rate-limit failover, and a shared message board so agents stay in sync.

```text
                You (single prompt in any CLI you use)
                                  │
                                  ▼
                      ┌───────────────────────┐
                      │   Orchestrator CLI    │  plans, delegates, verifies
                      │  (claude|codex|agy…)  │  diffs & merges clean commits
                      └───────────┬───────────┘
                                  │
         ┌────────────────────────┼────────────────────────┐
         ▼                        ▼                        ▼
 ┌───────────────┐        ┌───────────────┐        ┌───────────────┐
 │  Claude Code  │        │   Codex CLI   │        │  Antigravity  │
 │  worktree #1  │◄──────►│  worktree #2  │◄──────►│  worktree #3  │
 └───────────────┘        └───────────────┘        └───────────────┘
                       shared inter-agent board
```

## Setup

Paste this prompt into **Claude Code**, **Codex**, **Antigravity**, or whichever coding CLI you use:

> Clone `https://github.com/SamuelReeder/coalition` into `~/coalition`, follow `AGENTS.md` to install the `coalition` skill for my installed CLIs, and verify everything passes.

That's it. Your agent handles installation, CLI discovery, and verification automatically.

## Usage

Once installed, open **any** of your coding CLIs inside a git repo and ask it to use Coalition:

- **Build a big feature in parallel**
  > Use Coalition to split this feature into independent parts and build them in parallel across my available CLIs. Verify tests before merging anything back to main.

- **Investigate a gnarly bug from multiple angles**
  > Use Coalition to spin up read-only investigators across my CLIs to diagnose this bug, compare notes on the board, and then have one worker implement the fix.

- **Throw all your tokens at a long/hard task**
  > Use Coalition to break this into independent sub-problems, run workers in parallel across my subscriptions, and keep going if one hits a rate limit.

You can also watch everything live in a local browser dashboard whenever you want by asking your agent to open Mission Control (`coalition ui`).

## What It Handles Automatically

- **Your existing subscriptions only** — Uses the local CLIs you've already logged into. No API keys, no proxy, no extra billing.
- **No agents stepping on each other** — Every worker runs in its own isolated git worktree and branch; nothing lands on `main` without verified diffs.
- **Model pinning** — Preflights every requested model up front and flags silent CLI fallbacks.
- **Inter-agent coordination** — Workers can share discoveries, interfaces, and blockers through a shared message board.
- **Rate-limit resilience** — Tracks usage limits and reset windows, pauses/resumes across 5-hour caps, and can fail over to another subscription in the same worktree.
- **Zero bloat & cross-platform** — Pure Python stdlib, no MCP or daemon setup, works on Linux, macOS, WSL, and Windows. Built-in support for `claude`, `codex`, `agy`, `gemini`, `opencode`, and `copilot`, plus any custom CLI via [`examples/harnesses.example.json`](./examples/harnesses.example.json).

---

<sub>**For agents & contributors:** full install, architecture, and CLI details live in [`AGENTS.md`](./AGENTS.md) and [`skill/SKILL.md`](./skill/SKILL.md). Licensed under [MIT](./LICENSE).</sub>
