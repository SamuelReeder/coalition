<div align="center">

# Coalition

### Unify every AI coding CLI you use into one coordinated team.

<p>
  <img src="https://img.shields.io/badge/dependencies-zero-2ea44f?style=for-the-badge" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/API%20keys-none%20needed-0969da?style=for-the-badge" alt="No API Keys" />
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=for-the-badge" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/OS-Linux%20%7C%20macOS%20%7C%20Windows-6e7681?style=for-the-badge" alt="Cross-Platform" />
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-8957e5?style=for-the-badge" alt="MIT License" /></a>
</p>

Prompt **any** coding agent you already pay for — and let it delegate parallel work across **all** of your other CLI subscriptions automatically.

</div>

---

```mermaid
flowchart TB
    U(["You — one prompt in your favorite CLI"]) --> O["Orchestrator Agent<br/>plans · delegates · verifies · merges"]
    O --> W1["Claude Code"]
    O --> W2["Codex CLI"]
    O --> W3["Antigravity / Gemini"]
    O --> W4["Any Custom CLI …"]
    W1 & W2 & W3 & W4 <--> B[("Shared Inter-Agent Board<br/>findings · contracts · blockers")]
```

> [!IMPORTANT]
> **No API keys. No proxies. No extra billing.** Coalition runs directly on the official local CLIs you're already signed into — with zero external dependencies and no MCP or daemon setup.

## Setup

Paste this prompt into **any** coding-agent CLI you use:

> Clone `https://github.com/SamuelReeder/coalition` into `~/coalition`, follow `AGENTS.md` to install the `coalition` skill for my installed CLIs, and verify everything passes.

> [!TIP]
> Works out of the box with **Claude Code**, **Codex**, **Antigravity**, **Gemini CLI**, **OpenCode**, and **Copilot** — and plugs into **any other CLI** (Aider, Goose, Cursor, Qwen Code, internal tools, etc.) with a tiny JSON config in [`examples/harnesses.example.json`](./examples/harnesses.example.json).

## Usage

Open your favorite agent inside any project and just ask it to coordinate the rest:

- **Build faster in parallel**
  > Use Coalition to split this feature into independent parts, delegate them across my available CLIs, and verify tests before merging.

- **Debug from multiple perspectives**
  > Use Coalition to run read-only investigators across different models, have them compare notes on the shared board, and then implement the fix once we converge.

- **Power through long runs without babysitting**
  > Use Coalition to break this into sub-tasks across my subscriptions and automatically pause, resume, or fail over if a model hits its usage limit.

> [!NOTE]
> Want a live view of what every agent is doing? Ask your orchestrator to launch **Mission Control** (`coalition ui`) for a local real-time dashboard.

## Why Coalition?

- **Pool every subscription you own** — Combine different providers and models toward a single goal instead of copy-pasting between terminals.
- **Conflict-free parallel execution** — Workers stay isolated from each other and from your main branch until their changes are verified.
- **Agents actually talk to each other** — A shared message board lets parallel workers exchange discoveries, interfaces, and blockers mid-run.
- **Built for real rate limits** — Tracks per-provider usage windows, pauses and resumes across 5-hour caps, and supports automatic failover to another subscription.
- **Verified, never blind** — Preflights pinned models (catching silent fallbacks) and verifies diffs and commits before integrating anything.
- **Lightweight & portable** — Pure Python stdlib across Linux, macOS, WSL, and native Windows.

---

<div align="center">
  <sub><strong>For agents &amp; contributors:</strong> full setup, architecture, and CLI reference live in <a href="./AGENTS.md">AGENTS.md</a> and <a href="./skill/SKILL.md">skill/SKILL.md</a> · Licensed under <a href="./LICENSE">MIT</a></sub>
</div>
