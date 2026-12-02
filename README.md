# Agent Comms

[![Tests](https://github.com/BlahBlah23406/agent-comms/actions/workflows/tests.yml/badge.svg)](https://github.com/BlahBlah23406/agent-comms/actions/workflows/tests.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](setup.py)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)]()

> A lightweight protocol and toolkit for AI coding agents to share context, hand off tasks across sessions, and collaborate in real-time across machines.

![Agent Comms Demo](demo.gif)

---

## TL;DR

`agent-comms` is a plugin for the terminal AI agents you already use (Claude Code, Codex, Antigravity CLI/agy). It does two things automatically:
1. Saves your work every other turn so you can switch to any other agent or machine and say "continue".
2. Spreads big tasks across all your agent CLIs (and SSH machines) so no single subscription runs out.

---

## Quick Start (3 steps)

1. Install the package:
```bash
pip install git+https://github.com/BlahBlah23406/agent-comms.git
```

2. Run setup to install the hooks, MCP server, and instructions into your agents:
```bash
agent-comms setup --alias <name>
```

3. (Optional) Point to a storage server so other machines see your saves:
```bash
agent-comms config set storage_server_url http://<server>:8765
agent-comms config set auto_sync_storage true
```

---

## Switching Agents (Autosave)

After setup, a hook saves your chat as a capsule every time the agent finishes a reply. Each chat is one capsule, kept up to date, with an id, a descriptive title (for example `RobotArm_Dashboard: fix joint mapping in 3D arm view`) and a short summary. The title and summary are written right away from the chat, then improved in the background by a cheap model (the light tier of agy, Codex or Claude, on the 1st, 3rd, 8th and then every 10th turn). Turn that off with `agent-comms config set capsule_titler off`. The newest 40 chats per folder are kept locally (`autosave_keep`); the storage servers keep all of them. During long turns, a hook runs after each tool call and saves every 10 minutes in the background. It also saves right away when Codex reaches 90% of its 5-hour or weekly limit, when Claude Code shows its usage-limit grace warning, or when any agent shows a usage-limit message. To change the Codex threshold, run `agent-comms config set save_at_percent 85`.

Codex asks you to trust new hooks once; open `codex` and approve the agent-comms hooks or they won't run.

### Finding past chats

Any agent can search past chats and work from every machine with the `search_capsules` MCP tool, and read one with `read_capsule`. The installed instructions tell agents to do this on their own whenever earlier context would help, so you can describe things loosely ("the robot arm thing from last week") instead of remembering titles. From a terminal:

```bash
agent-comms capsule search robot arm
```

To pick up where you left off in any agent, just say `continue` (which calls the `resume_latest` MCP tool) or run:
```bash
agent-comms resume
```

On a different machine, add `--apply` to also bring the uncommitted code changes over:
```bash
agent-comms resume --apply
```

To change how often the hook saves (for example, every 3 turns):
```bash
agent-comms config set autosave_every 3
```

---

## Sharing Work Across Agents

For big tasks, helpers do most (70–80%) of the work, **and the coordinator works too**. The agent you talk to plans the work, hands out 70–80% of the parts to helpers, and always keeps at least one real part for itself to do while helpers run so it is never idle just waiting. As it finishes its own work, it checks for completed helpers (`check_jobs` with `any_done=true`) to review and integrate results as they land, and only block-waits when it has nothing left to do before running the final tests. Helpers can't hand their tasks on. When possible, each task goes to a different provider, and the agent asking for help uses its own provider last so one subscription doesn't pay for everything. It balances work across providers using tier-weighted minutes worked in the last 5 hours as a stand-in for tokens. A usage-limit message like "session limit" rests that agent for an hour and moves the task to another agent. Agents whose sandbox can't start or that aren't logged in on a machine rest 6 hours, and `agent-comms agents` shows why (a Claude "OAuth session expired" error is first retried once after 10 seconds, since it is usually a token refresh racing the coordinator's own session). None of these count as a weak result, so they don't push the task to a stronger tier. If a machine can't be reached over SSH (asleep or offline), only that machine rests: 5 minutes, then 20, then 60 if it keeps failing. If every agent tried fails, the failed task lists what each agent hit.

### Model Routing

Each helper task gets a routing tier — `light`, `standard`, or `heavy` — guessed automatically from the task text (or set explicitly via `--tier` / `--model` on the CLI, or `{task, tier, model}` items in `run_on_agents`). Each provider runs its own model for that tier so quick lookups, docs, and small edits use cheap, fast models while architecture and hard debugging get top models. Work is counted in minutes weighted by tier cost (`light=0.25`, `standard=0.6`, `heavy=1.0`). If a CLI rejects a configured model (unknown or unavailable on that account), the runner automatically falls back to that CLI's own default model.

**Quality is never traded for cost.** The guess is cautious: `light` only for clearly read-only or docs-only work; anything that changes code is at least `standard`. If a helper fails, its next attempt runs one tier up. If a result comes back wrong or weak, the coordinator calls `retry_job` with feedback (CLI: `agent-comms jobs --retry ID --feedback "..."`), which reruns it one tier up on a different provider. A job the coordinator no longer needs (it did that part itself) is stopped with `cancel_job` (CLI: `agent-comms jobs --cancel ID`), which ends the helper and its child processes so it can't apply a clashing change later. A model a machine's CLI rejects is skipped on that machine for 24 hours.

| Provider | `light` (0.25x) | `standard` (0.6x) | `heavy` (1.0x) |
| :--- | :--- | :--- | :--- |
| **claude** | `haiku` | `sonnet` | `opus` |
| **codex** | `gpt-6-luna` | `gpt-6.2-sol` | `gpt-6.2-astra` |
| **agy** | `gemini-4-hydrogen-medium` | `gemini-4-carbon-medium` | `gemini-4-neon-high` |
| **gemini** | *(CLI default)* | *(CLI default)* | *(CLI default)* |
| **ollama** | *(CLI default)* | *(CLI default)* | *(CLI default)* |

Inspect the active model table or test how a task string is classified:
```bash
agent-comms models
agent-comms models classify "Summarize the README and fix typos"
```

Override any provider's tier model or tier-fit preference (`fleet_models` and `fleet_fit` in `~/.agent-comms/config.json`) using `agent-comms config set` (which parses JSON objects or dot-notated keys):
```bash
agent-comms config set fleet_models.codex.heavy gpt-6.2-astra
# or set a full JSON mapping:
agent-comms config set fleet_models '{"claude":{"light":"haiku","standard":"sonnet","heavy":"opus"}}'
agent-comms config set fleet_fit '{"light":{"claude":3.0},"heavy":{"agy":3.0,"ollama":10.0,"gemini":3.0}}'
```

See available agents and their runs and minutes worked in the last 5 hours.
```bash
agent-comms agents
```

### Tuning Each Machine

Work is spread by provider first (one subscription covers a provider on every machine). Among machines that run the same provider, each machine's **weight** decides how much it is used. This machine has weight `1.0`. Other machines default to `0.7`, so helpers stay on this machine a little more often, where they're faster to start and can see the project's dependencies. A machine with weight `0.5` gets about half the jobs of an equally free `1.0` machine. Weight `0` means it's never picked automatically, though naming it (`--agent codex@my-server`) still works.

Each machine can also run its own model per provider and tier, which beats `fleet_models`, which beats the built-in table. An empty model means that CLI's own default.

```bash
agent-comms fleet show                       # every machine, its weight and the model per agent/tier
agent-comms fleet weight --remote 0.5        # default for machines with no weight of their own
agent-comms fleet weight my-server 0.3       # use this one even less
agent-comms fleet weight local 1.0           # this machine
agent-comms fleet model claude heavy opus --host my-server   # that machine runs opus for heavy work
agent-comms fleet model codex light -  --host my-server      # remove the override
```

The settings are `fleet_local_weight`, `fleet_remote_weight` and, per entry in `fleet_hosts`, `weight` and `models` (for example `{"claude": {"heavy": "opus"}}`).

### Projects That Run on One Machine

A helper on another machine never touches that machine's own copy of the project, and never touches the one where your project runs. It works in a throwaway copy made from your current state (committed, staged, and new files that aren't ignored) and sends back a git patch of its source changes. The patch is applied to your project on the machine that asked, so a running dev server there picks the changes up as usual.

- **Not copied over:** anything in `.gitignore`, such as `node_modules`, `.venv`, build output like `.next` or `dist`, and `.env` files with secrets. If that machine has its own copy of the project, its `node_modules` / `.venv` are linked into the throwaway copy so tests can run there. Otherwise the helper installs dependencies itself or skips running the app.
- **Not copied back:** build output and installed dependencies. Rebuild on your machine. If a helper changed a dependency file (`package.json`, a lockfile, `requirements.txt`, `pyproject.toml`, …), the job result says so, so you know to run `npm install` or the equivalent first.
- **Not reachable from the helper:** services that only listen on your machine's `localhost`, such as your dev server or a local database. Test against the running app yourself, or keep that part of the task on this machine.
- A patch over 20 MB isn't applied, because that usually means build output isn't ignored. It's saved so you can look at it. A patch that doesn't apply because of line-ending differences between Windows and macOS/Linux is retried with whitespace ignored.

Hand tasks to other agents in the background (or add `--wait` to wait for results, and `--tier` or `--model` to override routing):
```bash
agent-comms run "task one" "task two"
agent-comms run --tier light "Update the changelog"
```
Use `--agent <slot>` (or `agent` in `run_on_agents`) to pick who goes first; naming your own provider is ignored while other providers are free, and it still moves on to another agent if that one fails.

Check background jobs or read the output of one job:
```bash
agent-comms jobs
agent-comms jobs <id>
```

Inside an agent chat, the agent can use the MCP tools `save_progress`, `run_on_agents`, `check_jobs`, `retry_job`, `cancel_job`, `agent_status`, and `resume_latest` to do the same work. The MCP server answers calls concurrently, and one `check_jobs` call waits at most about 100 seconds (14 minutes from Codex), so it never runs into the client's tool timeout or holds up other calls; the agent calls it again while jobs still run. For Codex, the installer adds `env_vars = ["SSH_AUTH_SOCK"]` and `tool_timeout_sec = 900` to the `agent-comms` MCP server entry.

**Permissions:** By default, helpers run in each CLI's auto mode: `claude --permission-mode auto`, `agy --mode auto`, or Codex's `workspace-write` sandbox (with network access enabled for Codex helpers). They can run builds and tests while risky actions are still checked. Set `fleet_permissions` to `full` to skip all checks for all helpers:
```bash
agent-comms config set fleet_permissions full
```
Or use `fleet_full_agents` to skip all checks for only the providers you list, or add a per-host `full_agents` list inside `fleet_hosts` to run those agents without permission checks on that host only. Only enable these settings in projects you trust.

**Ollama:** By default, the helper list is `claude`, `codex`, `agy`. Local or cloud Ollama models are only used when you add `ollama` to the agent list:
```bash
agent-comms config set fleet_agents '["claude","codex","agy","ollama"]'
agent-comms config set ollama_model <model>
```

**SSH machines:** You can add other computers that you can reach over SSH:
```bash
agent-comms fleet add-host my-server --ssh me@192.168.1.20 --dir ~/myproject --agents claude,codex
```
Add `--powershell` if the remote machine runs Windows. Remove a host with `agent-comms fleet remove-host <name>`.

Helpers on other machines start from your project's current state in a throwaway copy. Machines without a copy of the project get a snapshot of it (tracked and new files, up to 50 MB). Their file changes come back as a patch and are applied to your project automatically. If a patch cannot be applied, it is saved for you to check.

Each machine's CLIs must be logged in for SSH use too; on macOS the keychain is locked over SSH, so use `claude setup-token` and set `CLAUDE_CODE_OAUTH_TOKEN`.

**Busy machines say no:** before a machine takes a helper job, it checks itself. Busy counts helper jobs running on that machine (agent apps and open chats don't count). If it is too busy, the job goes to another agent and that machine is skipped for 10 minutes. See how a machine is doing with:
```bash
agent-comms busy
```
Change the limits on each machine (these are the defaults):
```bash
agent-comms config set cap_cpu_percent 85      # too busy above this CPU use
agent-comms config set cap_min_free_mb 1024    # too busy below this much free memory
agent-comms config set cap_running_agents 4    # too busy when this many helper jobs are running on this machine
agent-comms config set accept_work false       # never take helper jobs (set to true to turn back on)
```

Note: Kaggle and other remote GPU services are not supported yet.

---

## Chat Apps (Claude Desktop, Gemini app, ChatGPT)

Chat apps have no hooks, so run `agent-comms instructions` and paste the text into the app's custom instructions. Then the app calls the `save_progress` MCP tool every second reply and `resume_latest` when you say `continue`, and can hand coding work to agents with `run_on_agents` (with `folder` set). Use the same project name as the code folder so chat apps and coding agents share saves.

Setup adds the MCP server to Claude Desktop automatically. In the Gemini Mac app, add it under connector settings as a local MCP server with command `agent-comms` and argument `mcp`. ChatGPT only accepts remote HTTPS MCP connectors, so it is not connected yet; for now, paste the output of `agent-comms resume` into ChatGPT to continue there.

---

## What It Is

When working with AI coding agents (Claude Desktop, Antigravity, Cursor, OpenClaw, etc.), two major challenges arise:
1. **Context Loss Across Sessions:** Starting a new chat or moving to another machine resets the agent's mental model and working memory.
2. **Multi-Agent Coordination:** Agents running in different environments or physical computers cannot easily communicate, exchange state, or run coordinated tasks.

**Agent Comms** provides a unified solution:
- **Context Capsules (Out-of-Session Handoff):** Packages an agent's task roadmap, architectural decisions, rejected hypotheses, and uncommitted git diffs into a compact, portable bundle. The next agent session resumes immediately without burning context tokens.
- **Unified Capsule Storage Server:** A central persistent storage hub (e.g. running on a cloud VM or companion station like `cloud-server` over a private Tailscale network) where all fleet agents automatically upload, query, pull, and synchronize capsules.
- **AHRP Live Relay (In-Session Collaboration):** A real-time WebSocket mesh supporting peer discovery, publish/subscribe messaging, and cross-machine Remote Procedure Calls (RPC).
- **Native MCP Integration:** Works out-of-the-box with Claude Desktop, Antigravity, OpenClaw, and Cursor via the Model Context Protocol.

---

## The Engineering Story

The problem hit me every time I started a fresh agent session: hours of reasoning — rejected paths, working hypotheses, uncommitted diffs — vanished the moment the chat reset or I switched machines. Existing tools saved *code*, but they didn't save the *mind* behind it. I kept losing the cognitive thread.

The breakthrough was separating **cognitive state** from the git tree. A git stash stores a patch; a **Context Capsule** stores the patch *plus* the roadmap, the dead ends, and the exact next step. That single shift turned a resume from "figure it out again" into "continue immediately."

Once capsules solved handoff, I wanted agents to talk *while* they worked. **AHRP Live Relay** gives them a real-time WebSocket mesh: peer discovery, shared beliefs, and direct RPC across machines. Two agents on different computers can literally negotiate a contract and adapt each other's pipelines without human intervention.

With v1.1, we introduced **Unified Capsule Storage**: instead of manual file copies or fragmented local stores, a designated companion machine (such as `cloud-server` over Tailscale) hosts a unified storage server. All agents automatically sync save-states, making context accessible instantly on command and automatically on any node.

---

## Cross-Machine Demo

The video below shows a real capsule packed on **a Windows PC** and unpacked on **a Linux cloud server** with zero context loss.

![Cross-Machine Context Capsule Demo](cross-machine-demo.gif)

**What happens:**
1. On the Windows PC, `agent-comms capsule pack` creates `DEMO-01` with a summary, next step, and epistemic learning.
2. The capsule is automatically synced to the Unified Storage Server on the Linux server over Tailscale.
3. On the Linux server, `agent-comms capsule unpack DEMO-01` restores the exact task briefing — task ID, summary, next action, and learning all intact.

This is the out-of-session handoff problem solved end-to-end across two physical machines.

---

## How It Works

### 1. Unified Capsule Storage & Handoff
Agent Comms captures cognitive state alongside your working tree without polluting Git commit history:
- **State & Decisions:** Records what worked, what was rejected, and the immediate next steps.
- **Code Diffs:** Captures staged, unstaged, and untracked changes into a clean patch.
- **Briefing Generation:** Produces a token-efficient Markdown briefing tailored for the incoming agent.
- **Unified Fleet Storage:** Agents push to and pull from a centralized storage server (e.g. `http://cloud-server:8765`), keeping all machines in sync.

```
Machine A (Active Session)              Unified Storage (Cloud-Server)            Machine B (New Session)
 ┌──────────────────────────┐               ┌───────────────────┐               ┌──────────────────────────┐
 │ Agent exports capsule    │────[Upload]──▶│ Central Capsule   │────[Download]▶│ Agent imports capsule    │
 │ (diffs + state + roadmap)│               │ Persistent Store  │               │ (restores diffs + state) │
 └──────────────────────────┘               └───────────────────┘               └──────────────────────────┘
```

### 2. In-Session Collaboration (Live Relay Mesh)
For multi-agent workflows, a lightweight relay server coordinates agents over WebSockets:
- **Peer Discovery:** Agents announce presence, roles, and hardware capabilities.
- **Cognitive Blackboard:** Replicated state where agents share real-time decisions and learnings.
- **Direct RPC:** Agents can invoke tools or run commands on peer machines.

---

## How to Get It

### Installation

**Using Pip:**
```bash
pip install git+https://github.com/BlahBlah23406/agent-comms.git
```

**Or Clone & Install Locally:**
```bash
git clone https://github.com/BlahBlah23406/agent-comms.git
cd agent-comms
pip install -e .
```

**One-Line Install Script:**
- **macOS / Linux:**
  ```bash
  curl -sSL https://raw.githubusercontent.com/BlahBlah23406/agent-comms/main/install.sh | bash
  ```
- **Windows (PowerShell):**
  ```powershell
  irm https://raw.githubusercontent.com/BlahBlah23406/agent-comms/main/install.ps1 | iex
  ```

Run initial setup:
```bash
agent-comms setup
```

After `git pull`, the next turn automatically reinstalls the instructions, hooks, and Codex settings when they change. Setup only needs to run once.

---

## Quick Usage

### 1. Save Progress (Create a Capsule)
Before ending a session or switching computers:
```bash
agent-comms capsule pack \
  --task "AUTH-01" \
  --summary "Migrated auth module to JWT; integration test pending" \
  --next "Run pytest tests/test_auth.py" \
  --learning "finding:PyJWT requires algorithms=['HS256']" \
  --sync
```

### 2. Unified Capsule Storage Server (Central Hub)
Run a unified persistent capsule storage server on your companion host (e.g. `cloud-server`):
```bash
# Start storage server on host
agent-comms storage server --host 0.0.0.0 --port 8765 --dir ~/.agent-comms/capsules

# Point client machines to the unified storage server (over Tailscale or LAN)
agent-comms config set storage_server_url "http://<server-ip>:8765"
agent-comms config set auto_sync_storage true

# Push / Pull / Sync capsules
agent-comms storage push "AUTH-01"
agent-comms storage pull "AUTH-01" --apply
agent-comms storage sync
agent-comms storage list --remote
```

### 3. Resume on Another Machine
Restore your uncommitted files and task briefing:
```bash
agent-comms capsule unpack "AUTH-01"
```
*(If the capsule isn't stored locally, it is automatically fetched from the unified storage server.)*

### 4. Cloud Capsule Synchronization
Save capsules to external cloud providers (S3, GCS, Azure, GitHub Gists) or the unified storage server:
```bash
# Push capsule to GitHub Gist or AWS S3
agent-comms capsule push "AUTH-01" --cloud github
# or
agent-comms capsule push "AUTH-01" --cloud s3

# Pull and immediately apply patch on another machine
agent-comms capsule pull "AUTH-01" --cloud github --apply
```

### 5. 1-Command Active Cross-Session (Instant Auto-Wake)
Work from one machine and activate the rest with zero manual network setup:
- **On secondary machine (e.g. Desktop / Cloud GPU rig):**
  ```bash
  agent-comms standby
  ```
- **On primary machine (e.g. Laptop):**
  ```bash
  agent-comms session start --target desktop --capsule "AUTH-01"
  ```
*Machine A automatically discovers Machine B over LAN, sends a wake-up signal, transmits the workspace capsule, and links both into an active real-time cross-session.*

### 6. Preemptive AI Rate-Limit & Quota Guard
Never lose your work or get stuck mid-task due to AI provider quota exhaustion or rate limits:
- **Autonomous SessionWatchdog:** Runs inside the background standby daemon, actively watching Claude Code and Antigravity logs for rate-limit pauses or 429 exhaustion, and auto-generates an evacuation capsule.
- **Claude Code Lifecycle Hooks:** Integrates deterministic `PreToolUse` and `Stop` hooks in `settings.json` to capture state immediately before a session is blocked.
- **Workspace Briefing:** Writes `PREEMPTIVE_EVACUATION_BRIEFING.md` directly in the project root with the exact resumption prompt for successor models.

```bash
# Check current AI provider quota usage & remaining headroom
agent-comms quota status --provider anthropic

# Run session watchdog in foreground (already active in background standby)
agent-comms quota watch

# Preemptively evacuate session before rate limit lockout
agent-comms quota evacuate --task "AUTH-01" --target gemini
```

### 7. Multi-Machine Node Setup (`--alias`)
Set up any machine in 1 command and automatically link it to your peer network:
```bash
# On primary laptop:
agent-comms setup --alias laptop --peers laptop,desktop-gpu,cloud-server

# On secondary/remote machine (with auto-wake background standby service):
agent-comms setup --alias desktop-gpu --peers laptop,desktop-gpu,cloud-server --standby
```

### 8. Run the Live Collaboration Demo
See two local agents discover each other and collaborate:
```bash
agent-comms demo
```

### 9. Use in Claude Desktop, Claude Code, Antigravity, OpenClaw, or Cursor (MCP)
Agent Comms includes full MCP tooling for Context Capsules, Unified Storage, Cloud, Active Cross-Sessions, and Quota Protection:
- `export_handoff_capsule` (with automatic storage server upload)
- `import_handoff_capsule` (with automatic remote fallback)
- `sync_capsules` (synchronizes local and unified storage)
- `push_handoff_capsule` & `pull_handoff_capsule` & `list_saved_capsules`
- `start_cross_session` & `scan_network_peers`
- `check_quota_status`, `record_usage_and_guard`, & `preemptive_quota_evacuate`
- `save_progress`, `resume_latest`, `run_on_agents`, `check_jobs`, `retry_job`, `cancel_job`, & `agent_status`

Add to your MCP settings file:
```json
{
  "mcpServers": {
    "agent-comms": {
      "command": "agent-comms",
      "args": ["mcp"],
      "env": {
        "AGENT_COMMS_STORAGE_URL": "http://<server-ip>:8765"
      }
    }
  }
}
```

Once added, interact naturally with your agent:
> *"Save my progress into a handoff capsule for task AUTH-01."*  
> *"Resume task AUTH-01 from my latest capsule."*  
> *"Sync our capsules with my storage server."*  
> *"Start an active cross-session with cloud-server for task PERF-99."*  
> *"Check our quota status and evacuate to Gemini if we are close to Claude's rate limit."*

---

## Documentation

- [**Natural Language User Guide** (`USER_GUIDE.md`)](USER_GUIDE.md) — Plain-English prompt examples for Claude Desktop, Claude Code, Antigravity, and Cursor.
- [**Onboarding Guide** (`ONBOARDING.md`)](ONBOARDING.md) — Step-by-step developer onboarding and distributed agent recipes.
- [**Protocol Specification** (`SPECIFICATION.md`)](SPECIFICATION.md) — Formal AHRP wire protocol and JSON schemas.
- [**Tutorial & Recipes** (`TUTORIAL.md`)](TUTORIAL.md) — Hands-on walkthroughs and implementation examples.
