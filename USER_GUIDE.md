# Natural Language User Guide: Using Agent Comms with Claude & Antigravity

> **The 10-Second Summary:**  
> You don't need to run terminal commands, write bash scripts, or memorize CLI flags. Because `agent-comms` is installed as an **MCP (Model Context Protocol) tool**, you interact with it simply by **talking naturally to Claude, Antigravity, or Cursor**.

---

## 💬 Everyday Prompt Cheat Sheet

Here are exact phrases you can copy and paste into **Claude Desktop**, **Antigravity**, or **Cursor**:

| What You Want to Do | Exact Prompt to Use | What the AI Does |
| :--- | :--- | :--- |
| **Save your work before switching machines** | *"Hey Claude, please save my current progress into a handoff capsule for task AUTH-01. Note that we switched tokens to HS256 and the next step is running pytest."* | Packages your uncommitted Git diffs, saves any untracked files, structures your mental thoughts, and saves a capsule. |
| **Save and upload directly to Cloud** | *"Antigravity, save my work on AUTH-01 and push the capsule to GitHub (or S3/cloud)."* | Packages the capsule and uploads directly to your configured cloud provider (Gist, S3, GCS, Azure, Relay). |
| **Resume work from another computer** | *"Antigravity, please resume task AUTH-01 from my latest capsule (or cloud)."* | Restores your uncommitted code from local storage or downloads from cloud, and briefs the agent. |
| **Start active cross-session between 2 machines** | *"Antigravity, start an active cross-session with my desktop GPU machine to run these benchmarks."* | Automatically scans LAN, sends wake-up signal to desktop, transmits the code capsule, and establishes live synchronization! |
| **Preemptively save before rate limit lockout** | *"Claude, check our rate limit status. If we are running low on quota, evacuate to a handoff capsule so we can continue in Gemini."* | Proactively monitors quota, captures untracked files and diffs right before 429 exhaustion, and formats a handoff resumption prompt. |
| **Resume after rate limit handoff** | *"Antigravity, resume our evacuated task AUTH-01 from Claude."* | Ingests the evacuation capsule, restores code, and picks up work seamlessly with zero token waste or context loss. |
| **Check what work is saved (locally or in cloud)** | *"What handoff capsules do I have saved?"* or *"List capsules on cloud"* | Queries local store or cloud provider and gives you a clean list of past tasks, authors, and dates. |
| **Handoff a bug with tricky gotchas** | *"Package a capsule for BUG-102. Make sure to record that Postgres on Ubuntu uses port 5433 instead of 5432, and SQLite was rejected due to locking issues."* | Records the gotcha and rejected hypothesis into the capsule so the next agent doesn't repeat your mistakes. |

---

## 🔄 The 3-Step Cross-Device Workflow

### Step 1: Wrap Up on Machine A (e.g. Your Mac)
When you are about to close your laptop, open Claude or Antigravity and say:

```text
"Save a handoff capsule for our current task (DATA-STREAM). We finished the ingestion module, but the batch transform still has a minor syntax bug on line 42."
```

👉 **Result:** The AI automatically invokes `export_handoff_capsule`. Your half-written code and your mental thoughts are securely packaged. **You don't even have to git commit or push broken code.**

---

### Step 2: Sync the Capsule
Capsules are lightweight JSON files stored in `~/.agent-comms/capsules/`.
* If you use iCloud, OneDrive, Dropbox, or Git sync for that folder, it syncs automatically.
* Or you can simply ask the agent to transfer it over Tailscale / SSH.

---

### Step 3: Pick Up on Machine B (e.g. Your Windows PC or Cloud Linux Server)
Sit down at your other computer, open your AI assistant, and say:

```text
"Resume DATA-STREAM from the capsule."
```

👉 **Result:** The AI automatically invokes `import_handoff_capsule`. 
* Your exact uncommitted files reappear on disk.
* The AI immediately says: *"Resumed DATA-STREAM. Ingestion module is complete; ready to fix the syntax bug on line 42 of the transform module."*
* **No token bloat, no copy-pasting chat history, no context loss.**

---

## ⚡ Live Simultaneous Collaboration ("Two Agents, One Mind")

If you want an agent on your **Mac** and an agent on your **Linux Cloud Server** to work on a distributed project **simultaneously in real time**:

```
┌───────────────────────────┐                       ┌───────────────────────────┐
│     Agent on Laptop       │                       │     Agent on Cloud Node   │
│     (e.g. Mac / Windows)  │                       │     (e.g. Ubuntu Linux)   │
│                           │                       │                           │
│  "Let's split the work:   │                       │  "Contract accepted!      │
│   I'll generate batches,  │◄─────[Live Mesh]─────►│   I'll run GPU transforms │
│   you run the transforms" │                       │   and verify Merkle roots"│
└───────────────────────────┘                       └───────────────────────────┘
```

### How to trigger it naturally:
1. **On your server**, keep the relay broker active:
   ```bash
   agent-comms relay server --port 8765
   ```
2. **Tell your local agent**:
   > *"Launch our dual-brain peer session with remote-worker at ws://<server-ip>:8765/ws. Have the remote worker run the telemetry probe while we verify the results here."*

3. **What happens:**
   Both agents join the shared **Cognitive Blackboard**. When the Linux agent discovers a performance trick (like CPU memory alignment), it broadcasts a **Cognitive Delta**, and your local agent **dynamically adapts its code on the fly without stopping the session.**

---

## 🧠 Model Routing & "The Coordinator Works Too"

When you ask your agent to tackle a multi-part task, it splits the work across your available agent CLIs (`claude`, `codex`, `agy`, `gemini`, `ollama`):

### The Coordinator Works Too
Instead of handing off 100% of the implementation and sitting idle waiting for helpers to finish, **the coordinator keeps one real part of the work for itself** while helpers handle the other 70–80%. As soon as the coordinator finishes its own slice, it uses `check_jobs(any_done=true)` to review and integrate each helper's result as it lands, and only block-waits when it has nothing left to do.

### Per-Task Model Routing
Every helper task is assigned a tier (`light`, `standard`, or `heavy`) — either chosen by the coordinator or guessed automatically from the task wording:
- **`light` (0.25x cost weight):** Lookups, summaries, docstrings, README updates, renames, and formatting.
- **`standard` (0.6x cost weight):** Ordinary feature implementation, module edits, and unit tests.
- **`heavy` (1.0x cost weight):** Architecture, redesigns, concurrency/race conditions, security, and root-cause debugging.

| Provider | `light` (0.25x) | `standard` (0.6x) | `heavy` (1.0x) |
| :--- | :--- | :--- | :--- |
| **claude** | `haiku` | `sonnet` | `opus` |
| **codex** | `gpt-6-luna` | `gpt-6.2-sol` | `gpt-6.2-astra` |
| **agy** | `gemini-3.8-flash-medium` | `gemini-4-argon-medium` | `gemini-4-neon-high` |
| **gemini** | *(CLI default)* | *(CLI default)* | *(CLI default)* |
| **ollama** | *(CLI default)* | *(CLI default)* | *(CLI default)* |

If a CLI rejects the selected model (for instance, if a model name isn't available on that account), `agent-comms` automatically retries with that CLI's default model.

You can view the active model routing table, test task classification, or customize models and tier-fit weights (`fleet_models` and `fleet_fit` in `~/.agent-comms/config.json`) via `agent-comms config`:
```bash
agent-comms models
agent-comms models classify "Investigate the intermittent deadlock in the worker pool"

# Override a single tier model or set a JSON map in ~/.agent-comms/config.json
agent-comms config set fleet_models.claude.light haiku
agent-comms config set fleet_models '{"codex":{"light":"gpt-6-luna","standard":"gpt-6.2-sol","heavy":"gpt-6.2-astra"}}'
agent-comms config set fleet_fit '{"light":{"claude":3.0},"heavy":{"agy":3.0,"ollama":10.0,"gemini":3.0}}'
```

---

## ❓ Frequently Asked Questions

### 1. Do I need to be a programmer to use this?
**No.** As long as you have Claude Desktop, Antigravity, or Cursor running, you can speak to it in plain English. The AI knows how to call the underlying tools.

### 2. Why not just copy and paste my chat history?
Copy-pasting chat history wastes 50,000+ tokens, costs money, slows down the AI, and causes "context drift" (the AI forgets details from earlier). A Context Capsule compresses only the **diffs and essential decisions**, keeping the AI sharp and fast.

### 3. Why not just use Git commits (`git commit -m "wip"`)?
Git commits are meant for clean, working checkpoints. If your code doesn't compile yet, or you have half-tested scratch files, committing to Git pollutes your project history. A Context Capsule lets you save **dirty, uncommitted, in-progress workspace state** without touching your Git commit tree.

### 4. Which AI apps work with this?
* **Claude Desktop** (via MCP)
* **Google Antigravity (`agy` & IDE)** (via MCP & Skills)
* **Cursor & Windsurf** (via MCP configuration)
* **Terminal / Python** (via `agent-comms` CLI and Python SDK)
