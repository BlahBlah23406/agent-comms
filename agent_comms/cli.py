"""
Agent Communication Suite CLI
=============================
Unified command-line interface for Context Capsules, Live Relay, and MCP integration.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import socket
import subprocess
import sys
from pathlib import Path
from typing import List
import uvicorn
import urllib.request
import urllib.error

logger = logging.getLogger("agent_comms.cli")
from agent_comms.capsule.packager import CapsulePackager
from agent_comms.capsule.store import CapsuleStore
from agent_comms.capsule.unpacker import CapsuleUnpacker
from agent_comms.models.capsule import EpistemicLearning, LearningCategory
from agent_comms.relay.client import AgentRelayClient
from agent_comms.relay.server import create_app


def handle_capsule_pack(args):
    packager = CapsulePackager(workspace_path=Path(args.dir) if args.dir else None)
    store = CapsuleStore(base_dir=Path(args.store) if args.store else None)

    learnings = []
    if args.learning:
        for item in args.learning:
            # format: category:summary (e.g. finding:Redis url requires ssl)
            if ":" in item:
                cat_str, summary = item.split(":", 1)
                try:
                    cat = LearningCategory(cat_str.lower().strip())
                except ValueError:
                    cat = LearningCategory.FINDING
            else:
                cat = LearningCategory.FINDING
                summary = item
            learnings.append(EpistemicLearning(category=cat, summary=summary))

    capsule = packager.package(
        task_id=args.task,
        title=args.title or args.task,
        executive_summary=args.summary,
        goal=args.goal or args.summary,
        next_action=args.next,
        epistemic_learnings=learnings,
        agent_name=args.agent_name or "CLI-User",
        target_agent=args.target,
    )

    if args.output:
        out_p = Path(args.output).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(capsule.model_dump_json(indent=2), encoding="utf-8")
        saved_path = out_p
    else:
        push_remote = getattr(args, "sync", None)
        saved_path = store.save(capsule, push_remote=push_remote)

    print(f"\n[+] Capsule successfully generated: {capsule.capsule_id}")
    print(f"[+] Stored at: {saved_path}")
    print(f"[+] Files modified: {len(capsule.workspace.modified_files)}")
    print(f"[+] Untracked files: {len(capsule.workspace.untracked_files)}")
    print("\n" + "=" * 60)
    print(capsule.to_briefing_markdown())
    print("=" * 60)


def handle_capsule_unpack(args):
    unpacker = CapsuleUnpacker(workspace_path=Path(args.dir) if args.dir else None)
    store = CapsuleStore(base_dir=Path(args.store) if args.store else None)

    target = args.capsule
    capsule = None

    p = Path(target)
    if p.exists() and p.is_file():
        capsule = store.load_from_file(p)
    else:
        capsule = store.load_by_id(target)

    if not capsule:
        print(f"[-] Error: Could not locate capsule '{target}'")
        sys.exit(1)

    result = unpacker.apply(capsule, apply_workspace=not args.no_patch)
    print(f"\n[+] Unpacked Capsule: {capsule.capsule_id} for Task: {capsule.task_id}")
    print(f"[+] Patch Status: {result['git_patch_message']}")
    if result["untracked_files_restored"]:
        print(f"[+] Restored Files: {', '.join(result['untracked_files_restored'])}")
    print("\n" + "=" * 60)
    print("RESUMPTION BRIEFING FOR AGENT:")
    print("=" * 60)
    print(result["briefing_markdown"])
    print("=" * 60)


def handle_capsule_search(args):
    from agent_comms.capsule.search import search_capsules
    hits = search_capsules(" ".join(args.query), args.limit)
    if args.json:
        print(json.dumps(hits, indent=2))
        return
    if not hits:
        print("No matching capsules.")
    for hit in hits:
        print(f"{hit['capsule_id']}  {hit['created_at'][:10]}  {hit['title']}")
        for line in hit["summary"].splitlines():
            print(f"    {line}")


def handle_capsule_list(args):
    store = CapsuleStore(base_dir=Path(args.store) if args.store else None)
    include_remote = getattr(args, "remote", False)
    capsules = store.list_capsules(include_remote=include_remote)
    if not capsules:
        print("No capsules found in store.")
        return

    print(f"\nFound {len(capsules)} capsule(s):\n")
    print(f"{'CAPSULE ID':<26} {'TASK ID':<20} {'TIMESTAMP':<24} {'SUMMARY'}")
    print("-" * 90)
    for c in capsules:
        print(f"{c.capsule_id:<26} {c.task_id:<20} {c.created_at[:19]:<24} {c.executive_summary[:30]}...")


def handle_capsule_show(args):
    store = CapsuleStore(base_dir=Path(args.store) if args.store else None)
    target = args.capsule
    p = Path(target)
    if p.exists() and p.is_file():
        c = store.load_from_file(p)
    else:
        c = store.load_by_id(target)
    if not c:
        print(f"[-] Capsule '{target}' not found.")
        sys.exit(1)
    print(c.to_briefing_markdown())


def handle_capsule_push(args):
    store = CapsuleStore(base_dir=Path(args.store) if args.store else None)
    try:
        location = store.push_to_cloud(args.capsule, provider_name=args.cloud)
        print(f"\n[+] Successfully pushed capsule '{args.capsule}' to cloud!")
        print(f"[+] Remote Location: {location}")
    except Exception as e:
        print(f"[-] Push failed: {e}")
        sys.exit(1)


def handle_capsule_pull(args):
    store = CapsuleStore(base_dir=Path(args.store) if args.store else None)
    unpacker = CapsuleUnpacker(workspace_path=Path(args.dir) if args.dir else None)
    try:
        capsule = store.pull_from_cloud(args.capsule, provider_name=args.cloud, save_local=True)
        print(f"\n[+] Successfully pulled capsule '{capsule.capsule_id}' for task '{capsule.task_id}'!")
        if args.apply:
            res = unpacker.apply(capsule, apply_workspace=True)
            print(f"[+] Patch Status: {res['git_patch_message']}")
            if res["untracked_files_restored"]:
                print(f"[+] Restored Files: {', '.join(res['untracked_files_restored'])}")
        print("\n" + "=" * 60)
        print("RESUMPTION BRIEFING:")
        print("=" * 60)
        print(capsule.to_briefing_markdown())
        print("=" * 60)
    except Exception as e:
        print(f"[-] Pull failed: {e}")
        sys.exit(1)


def handle_capsule_cloud_list(args):
    store = CapsuleStore(base_dir=Path(args.store) if args.store else None)
    try:
        caps = store.list_cloud_capsules(provider_name=args.cloud)
        if not caps:
            print("No remote capsules found.")
            return
        print(f"\nFound {len(caps)} cloud capsule(s):\n")
        print(f"{'CAPSULE ID':<26} {'TASK ID':<20} {'PROVIDER':<10} {'LOCATION'}")
        print("-" * 90)
        for c in caps:
            print(f"{c.capsule_id:<26} {c.task_id:<20} {c.provider:<10} {c.location}")
    except Exception as e:
        print(f"[-] Error listing cloud capsules: {e}")
        sys.exit(1)


def handle_relay_server(args):
    default_dir = (Path.home() / ".agent-comms" / "capsules").resolve()
    storage_dir = Path(args.storage_dir).resolve() if getattr(args, "storage_dir", None) else default_dir
    print(f"[+] Starting AHRP Relay Server on {args.host}:{args.port} (Storage: {storage_dir})...")
    app = create_app(storage_dir=storage_dir)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", ws_max_size=32 * 1024 * 1024)


def handle_storage_server(args):
    from agent_comms.capsule.server import CapsuleStorageServer, create_storage_app
    print(f"[+] Starting Unified Capsule Storage Server on {args.host}:{args.port}...")
    default_dir = (Path.home() / ".agent-comms" / "capsules").resolve()
    storage_dir = Path(args.dir).resolve() if args.dir else default_dir
    server = CapsuleStorageServer(storage_dir=storage_dir)
    app = create_storage_app(storage_server=server)
    print(f"[+] Persistent storage directory: {server.storage_dir}")
    print(f"[+] Indexed {len(server._index)} capsules on startup.")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


def handle_storage_status(args):
    from agent_comms.capsule.cloud.relay import StorageServerProvider
    provider = StorageServerProvider(storage_url=getattr(args, "server", None))
    try:
        url = f"{provider.base_url}/storage/status"
        req = urllib.request.Request(url, headers={"User-Agent": "agent-comms/1.1"})
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            print(f"\n[+] Unified Storage Server: {provider.base_url}")
            print(f" - Status:         {data.get('status')}")
            print(f" - Directory:      {data.get('storage_dir')}")
            print(f" - Total Capsules: {data.get('total_capsules')}")
            print(f" - Free Disk:      {data.get('disk_free_mb')} MB")
    except Exception as e:
        print(f"[-] Could not connect to storage server at {provider.base_url}: {e}")
        sys.exit(1)


def handle_storage_list(args):
    store = CapsuleStore(base_dir=Path(args.store) if getattr(args, "store", None) else None, storage_url=getattr(args, "server", None))
    if getattr(args, "remote", False):
        caps = store.list_storage_capsules(query=getattr(args, "query", None), task_id=getattr(args, "task", None))
        print(f"\n[+] Capsules on Unified Storage Server ({store.storage_url}):\n")
        print(f"{'CAPSULE ID':<26} {'TASK ID':<20} {'TIMESTAMP':<20} {'SUMMARY'}")
        print("-" * 90)
        for c in caps:
            print(f"{c.capsule_id:<26} {c.task_id:<20} {c.created_at[:19]:<20} {(c.summary or '')[:25]}...")
    else:
        capsules = store.list_capsules(include_remote=True)
        print(f"\n[+] Unified Fleet Capsules ({len(capsules)} total):\n")
        print(f"{'CAPSULE ID':<26} {'TASK ID':<20} {'TIMESTAMP':<20} {'SUMMARY'}")
        print("-" * 90)
        for c in capsules:
            print(f"{c.capsule_id:<26} {c.task_id:<20} {c.created_at[:19]:<20} {c.executive_summary[:25]}...")


def handle_storage_push(args):
    store = CapsuleStore(base_dir=Path(args.store) if getattr(args, "store", None) else None, storage_url=getattr(args, "server", None))
    try:
        loc = store.push_to_storage(args.capsule)
        print(f"[+] Successfully pushed capsule '{args.capsule}' to unified storage server!")
        print(f"[+] URI: {loc}")
    except Exception as e:
        print(f"[-] Push failed: {e}")
        sys.exit(1)


def handle_storage_pull(args):
    store = CapsuleStore(base_dir=Path(args.store) if getattr(args, "store", None) else None, storage_url=getattr(args, "server", None))
    unpacker = CapsuleUnpacker(workspace_path=Path(args.dir) if getattr(args, "dir", None) else None)
    try:
        capsule = store.pull_from_storage(args.capsule, save_local=True)
        print(f"[+] Successfully pulled capsule '{capsule.capsule_id}' for task '{capsule.task_id}'!")
        if getattr(args, "apply", False):
            res = unpacker.apply(capsule, apply_workspace=True)
            print(f"[+] Patch Status: {res['git_patch_message']}")
        print("\n" + "=" * 60)
        print("RESUMPTION BRIEFING:")
        print("=" * 60)
        print(capsule.to_briefing_markdown())
        print("=" * 60)
    except Exception as e:
        print(f"[-] Pull failed: {e}")
        sys.exit(1)


def handle_storage_sync(args):
    store = CapsuleStore(base_dir=Path(args.store) if getattr(args, "store", None) else None, storage_url=getattr(args, "server", None))
    try:
        direction = getattr(args, "direction", "both")
        print(f"[+] Synchronizing capsules with {store.storage_url} (Direction: {direction})...")
        res = store.sync(direction=direction)
        print(f"[+] Sync finished: {len(res['pushed'])} pushed, {len(res['pulled'])} pulled.")
        if res["pushed"]:
            print(f" - Pushed: {', '.join(res['pushed'])}")
        if res["pulled"]:
            print(f" - Pulled: {', '.join(res['pulled'])}")
    except Exception as e:
        print(f"[-] Sync failed: {e}")
        sys.exit(1)


async def _run_relay_peers(relay_url: str):
    client = AgentRelayClient(agent_id="cli-peer-checker", relay_url=relay_url)
    await client.connect()
    peers = await client.list_peers()
    print(f"\n[+] Online Agents on {relay_url} ({len(peers)} connected):")
    for p in peers:
        print(f" - Agent: {p.agent_id} | Host: {p.machine_id} | Framework: {p.framework} | Caps: {', '.join(p.capabilities)}")
    await client.disconnect()


def handle_relay_peers(args):
    asyncio.run(_run_relay_peers(args.relay))


async def _run_relay_send(args):
    client = AgentRelayClient(agent_id=args.sender or "cli-sender", relay_url=args.relay)
    await client.connect()
    payload = {"text": args.message}
    if args.topic:
        await client.publish(args.topic, payload)
        print(f"[+] Published message to topic '{args.topic}'")
    elif args.target:
        await client.send_message(args.target, payload)
        print(f"[+] Sent direct message to agent '{args.target}'")
    else:
        print("[-] Specify either --topic or --target")
    await client.disconnect()


def handle_relay_send(args):
    asyncio.run(_run_relay_send(args))


async def _run_relay_rpc(args):
    client = AgentRelayClient(agent_id="cli-rpc-caller", relay_url=args.relay)
    await client.connect()
    params = json.loads(args.params) if args.params else {}
    print(f"[+] Invoking RPC '{args.method}' on remote agent '{args.target}'...")
    try:
        res = await client.rpc(args.target, args.method, params, timeout=args.timeout)
        print(f"[+] RPC Response:\n{json.dumps(res, indent=2)}")
    except Exception as e:
        print(f"[-] RPC failed: {e}")
    await client.disconnect()


def handle_relay_rpc(args):
    asyncio.run(_run_relay_rpc(args))


def handle_mcp(args):
    from agent_comms.mcp.server import AgentCommsMCPServer
    server = AgentCommsMCPServer(workspace_path=Path(args.dir) if args.dir else None)
    asyncio.run(server.run_stdio())


def handle_p2p_template(args):
    target_dir = Path(args.dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    peer_alpha_code = '''"""
Dual-Brain Peer Alpha (Left Hemisphere)
=======================================
Demonstrates symmetric mental model sharing and runtime cognitive adaptation.
"""
import asyncio
from agent_comms.mesh import DualBrainNode

RELAY_URL = "ws://localhost:8765/ws"

async def main():
    async with DualBrainNode(agent_id="node-alpha", relay_url=RELAY_URL, role="left-hemisphere") as node:
        print("[Node Alpha] Joined mesh. Establishing shared beliefs...")

        # 1. Assert initial domain belief into shared mind
        await node.set_belief("system_mode", "high_throughput", rationale="Batch workload scheduled")
        await node.propose_contract("data_pipeline", {"batch_size": "int", "encryption": "str"})

        # 2. Listen for cognitive deltas from Node Beta
        async def on_delta(key, value, rationale):
            print(f"[Node Alpha <- Mind] Cognitive Delta Received! '{key}' = {value} (Rationale: {rationale})")
            if key == "execution_optimization":
                print(f"[Node Alpha] Dynamically adapting execution pipeline: {value}")

        node.on_belief_update(on_delta)

        # 3. Keep running and listening
        print("[Node Alpha] Listening for peer deltas. Press Ctrl+C to stop.")
        await asyncio.sleep(10)

        # 4. Export twin Context Capsule
        capsule = node.export_twin_capsule(task_id="DUAL-BRAIN-QUICKSTART", summary="Dual-brain peer sync completed")
        print(f"[Node Alpha] Persisted twin capsule: {capsule.capsule_id}")

if __name__ == "__main__":
    asyncio.run(main())
'''

    peer_beta_code = '''"""
Dual-Brain Peer Beta (Right Hemisphere)
========================================
Demonstrates peer parity, contract consensus, and asserting cognitive deltas.
"""
import asyncio
from agent_comms.mesh import DualBrainNode

RELAY_URL = "ws://localhost:8765/ws"

async def main():
    async with DualBrainNode(agent_id="node-beta", relay_url=RELAY_URL, role="right-hemisphere") as node:
        print("[Node Beta] Joined mesh. Connecting to shared mind...")

        # 1. Wait a moment for Alpha to publish initial state
        await asyncio.sleep(1)

        # 2. Read shared belief
        mode = node.get_belief("system_mode")
        print(f"[Node Beta] Read shared belief 'system_mode': {mode}")

        # 3. Discover an optimization and assert a cognitive delta
        print("[Node Beta] Discovered optimization: Pre-sorting inputs increases throughput 40%!")
        await node.set_belief("execution_optimization", "enable_vector_presort", rationale="Reduces CPU branch mispredictions")

        # 4. Lock contract by consensus
        await node.lock_contract("data_pipeline", {"batch_size": "int", "encryption": "sha256", "presorted": "bool"})
        print("[Node Beta] Locked contract 'data_pipeline' with consensus.")

        await asyncio.sleep(5)
        capsule = node.export_twin_capsule(task_id="DUAL-BRAIN-QUICKSTART", summary="Dual-brain right hemisphere completed")
        print(f"[Node Beta] Persisted twin capsule: {capsule.capsule_id}")

if __name__ == "__main__":
    asyncio.run(main())
'''

    runner_code = '''"""
Dual-Brain Local Runner
=======================
Spawns AHRP relay in background and executes Node Alpha and Node Beta concurrently.
"""
import asyncio
import subprocess
import sys
import time

def main():
    print("=" * 60)
    print("Dual-Brain Mesh Quickstart")
    print("=" * 60)
    print("1. Ensure AHRP relay is running: agent-comms relay server --port 8765")
    print("2. In Terminal 1: python peer_alpha.py")
    print("3. In Terminal 2: python peer_beta.py")
    print("=" * 60)

if __name__ == "__main__":
    main()
'''

    (target_dir / "peer_alpha.py").write_text(peer_alpha_code, encoding="utf-8")
    (target_dir / "peer_beta.py").write_text(peer_beta_code, encoding="utf-8")
    (target_dir / "quickstart.py").write_text(runner_code, encoding="utf-8")

    print(f"\n[+] Successfully scaffolded Dual-Brain template in: {target_dir}")
    print("  - peer_alpha.py   (Left Hemisphere node)")
    print("  - peer_beta.py    (Right Hemisphere node)")
    print("  - quickstart.py   (Usage instructions)")
    print("\nTo run:")
    print("  1. Start relay:  agent-comms relay server --port 8765")
    print("  2. Run peers:    python peer_alpha.py & python peer_beta.py\n")



def _setup_standby_service(alias: str, python_exe: str, home: Path):
    system = platform.system()
    print(f"\n[+] Configuring background standby auto-wake service on {system}...")
    if system == "Linux":
        svc_dir = home / ".config" / "systemd" / "user"
        svc_dir.mkdir(parents=True, exist_ok=True)
        svc_file = svc_dir / "agent-comms-standby.service"
        content = f"""[Unit]
Description=Agent Comms Standby Node ({alias})
After=network.target

[Service]
ExecStart={python_exe} -m agent_comms.cli standby --name {alias}
Restart=always
RestartSec=5
Environment=AGENT_COMMS_MACHINE_ALIAS={alias}

[Install]
WantedBy=default.target
"""
        svc_file.write_text(content, encoding="utf-8")
        print(f"[+] Created systemd user service at: {svc_file}")
        try:
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
            subprocess.run(["systemctl", "--user", "enable", "--now", "agent-comms-standby"], capture_output=True, check=False)
            print("[+] Enabled and started agent-comms-standby service!")
        except Exception:
            print("    To activate: systemctl --user enable --now agent-comms-standby")

    elif system == "Darwin":
        launch_dir = home / "Library" / "LaunchAgents"
        launch_dir.mkdir(parents=True, exist_ok=True)
        plist_file = launch_dir / "com.agentcomms.standby.plist"
        content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.agentcomms.standby</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python_exe}</string>
        <string>-m</string>
        <string>agent_comms.cli</string>
        <string>standby</string>
        <string>--name</string>
        <string>{alias}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
</dict>
</plist>
"""
        plist_file.write_text(content, encoding="utf-8")
        print(f"[+] Created LaunchAgent plist at: {plist_file}")
        try:
            subprocess.run(["launchctl", "load", "-w", str(plist_file)], capture_output=True, check=False)
            print("[+] Loaded com.agentcomms.standby LaunchAgent!")
        except Exception:
            print(f"    To activate: launchctl load -w {plist_file}")

    elif system == "Windows":
        bat_file = home / ".agent-comms" / "start_standby.bat"
        bat_content = f"""@echo off
set AGENT_COMMS_MACHINE_ALIAS={alias}
"{python_exe}" -m agent_comms.cli standby --name {alias}
"""
        bat_file.write_text(bat_content, encoding="utf-8")
        print(f"[+] Created standby batch runner at: {bat_file}")
        startup_dir = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        if startup_dir.exists():
            vbs_file = startup_dir / "AgentCommsStandby.vbs"
            vbs_content = f'CreateObject("WScript.Shell").Run """{bat_file}""", 0, False'
            try:
                vbs_file.write_text(vbs_content, encoding="utf-8")
                print(f"[+] Added silent auto-start runner to Windows Startup: {vbs_file}")
            except Exception:
                pass


def handle_setup(args):
    print("=" * 65)
    print("  Agent Comms: Automated Environment & MCP Setup")
    print("=" * 65)
    home = Path.home()
    python_exe = sys.executable

    # 1. Resolve Machine Identity & Peers
    alias = getattr(args, "alias", None) or os.environ.get("AGENT_COMMS_MACHINE_ALIAS") or socket.gethostname()
    peers_raw = getattr(args, "peers", None)
    if peers_raw:
        peers = [p.strip() for p in peers_raw.split(",") if p.strip()]
    else:
        # No --peers and no AGENT_COMMS_PEERS: discovery is the only source of peers.
        env_peers = os.environ.get("AGENT_COMMS_PEERS", "")
        peers = [p.strip() for p in env_peers.split(",") if p.strip()]
    if alias not in peers:
        peers.append(alias)

    cloud_provider = getattr(args, "cloud", None)

    cur_os = platform.system()
    target_homes = [home]
    if cur_os == "Linux":
        root_path = Path("/root")
        if root_path.exists() and root_path != home:
            try:
                test_f = root_path / ".agent_comms_perm"
                test_f.touch()
                test_f.unlink()
                target_homes.append(root_path)
            except Exception:
                pass
        try:
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                import glob
                for user_dir in glob.glob("/home/*"):
                    p_ud = Path(user_dir)
                    if p_ud.is_dir() and p_ud not in target_homes:
                        target_homes.append(p_ud)
        except Exception:
            pass

    for target_home in target_homes:
        # 2. Update ~/.agent-comms/config.json
        cfg_dir = target_home / ".agent-comms"
        try:
            cfg_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = cfg_dir / "config.json"
            cfg_data = {}
            if cfg_path.exists():
                try:
                    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
                except Exception:
                    cfg_data = {}
            cfg_data["machine_alias"] = alias
            cfg_data["known_peers"] = peers
            if cloud_provider:
                cfg_data["default_cloud_provider"] = cloud_provider
            cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
            print(f"[+] Configured Machine Node Identity ({target_home}): '{alias}'")
        except Exception as e:
            logger.debug("Could not write config for %s: %s", target_home, e)

        # 3. Initialize local capsule store
        store_dir = cfg_dir / "capsules"
        try:
            store_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

        # 4. Configure Claude Code (~/.claude.json)
        claude_code_config = target_home / ".claude.json"
        try:
            cc_data = {}
            if claude_code_config.exists():
                try:
                    cc_data = json.loads(claude_code_config.read_text(encoding="utf-8"))
                except Exception:
                    cc_data = {}
            if "mcpServers" not in cc_data:
                cc_data["mcpServers"] = {}
            cc_data["mcpServers"]["agent-comms"] = {
                "type": "stdio",
                "command": python_exe,
                "args": ["-m", "agent_comms.cli", "mcp"],
                "env": {"AGENT_COMMS_MACHINE_ALIAS": alias},
            }
            claude_code_config.parent.mkdir(parents=True, exist_ok=True)
            claude_code_config.write_text(json.dumps(cc_data, indent=2), encoding="utf-8")
            print(f"[+] Configured Claude Code MCP in: {claude_code_config}")
        except Exception as e:
            logger.debug("Could not update Claude Code config (%s): %s", claude_code_config, e)

        # 7. Configure Antigravity / Gemini
        agy_paths = [
            target_home / ".gemini" / "config" / "mcp_config.json",
            target_home / ".gemini" / "antigravity" / "mcp_config.json",
        ]
        for a_path in agy_paths:
            try:
                a_data = {}
                if a_path.exists():
                    try:
                        a_data = json.loads(a_path.read_text(encoding="utf-8"))
                    except Exception:
                        a_data = {}
                if "mcpServers" not in a_data:
                    a_data["mcpServers"] = {}
                a_data["mcpServers"]["agent-comms"] = {
                    "command": python_exe,
                    "args": ["-m", "agent_comms.cli", "mcp"],
                    "env": {"AGENT_COMMS_MACHINE_ALIAS": alias},
                }
                a_path.parent.mkdir(parents=True, exist_ok=True)
                a_path.write_text(json.dumps(a_data, indent=2), encoding="utf-8")
                print(f"[+] Configured Antigravity MCP at: {a_path}")
            except Exception as e:
                logger.debug("Could not write Antigravity config (%s): %s", a_path, e)

    # Configure Claude Desktop for primary user
    claude_paths = []
    if cur_os == "Darwin":
        claude_paths.append(home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json")
    elif cur_os == "Windows" and os.environ.get("APPDATA"):
        claude_paths.append(Path(os.environ["APPDATA"]) / "Claude" / "claude_desktop_config.json")
    elif cur_os == "Linux":
        claude_paths.append(home / ".config" / "Claude" / "claude_desktop_config.json")

    for c_path in claude_paths:
        try:
            c_data = {}
            if c_path.exists():
                try:
                    c_data = json.loads(c_path.read_text(encoding="utf-8"))
                except Exception:
                    c_data = {}
            if "mcpServers" not in c_data:
                c_data["mcpServers"] = {}
            c_data["mcpServers"]["agent-comms"] = {
                "command": python_exe,
                "args": ["-m", "agent_comms.cli", "mcp"],
                "env": {"AGENT_COMMS_MACHINE_ALIAS": alias},
            }
            c_path.parent.mkdir(parents=True, exist_ok=True)
            c_path.write_text(json.dumps(c_data, indent=2), encoding="utf-8")
            print(f"[+] Configured Claude Desktop MCP at: {c_path}")
        except Exception as e:
            print(f"[!] Warning updating Claude Desktop config: {e}")

    from agent_comms.fleet.install import install_all
    for target_home in target_homes:
        for line in install_all(target_home, alias, peers, python_exe):
            print(f"[+] {line}")

    # 8. Standby Service (Auto-Wake Background Daemon & Quota Watchdog)
    if getattr(args, "standby", False):
        _setup_standby_service(alias, python_exe, home)

    print("=" * 65)
    print("  Setup Complete! Ready to use across AGY & Claude.")
    print(f"  Node '{alias}' is fully integrated with peer network.")
    print("=" * 65)


async def _run_demo():
    import socket
    from agent_comms.mesh import DualBrainNode

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        port = s.getsockname()[1]

    print("=" * 70)
    print("  AGENT COMMS: LIVE DUAL-BRAIN MESH DEMO")
    print("=" * 70)
    print(f"[+] Spawning in-process AHRP Relay on port {port}...")

    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())

    for _ in range(25):
        if server.started:
            break
        await asyncio.sleep(0.1)

    relay_url = f"ws://127.0.0.1:{port}/ws"

    print("[+] Connecting Node Alpha (Left Hemisphere)...")
    node_alpha = DualBrainNode(agent_id="node-alpha", relay_url=relay_url, role="left-hemisphere")
    await node_alpha.start()

    print("[+] Connecting Node Beta (Right Hemisphere)...")
    node_beta = DualBrainNode(agent_id="node-beta", relay_url=relay_url, role="right-hemisphere")
    await node_beta.start()

    print("\n--- PHASE 1: INITIAL BELIEF SHARING ---")
    await node_alpha.set_belief("dataset_mode", "streaming_pipeline", rationale="High throughput requested")
    await asyncio.sleep(0.2)
    print(f"Node Beta read belief 'dataset_mode': {node_beta.get_belief('dataset_mode')}")

    print("\n--- PHASE 2: DYNAMIC RUNTIME COGNITIVE DELTA ---")
    async def on_delta(key, val, rationale):
        print(f"* [Node Alpha <- Mind] Cognitive Delta: '{key}' = {val} | Rationale: {rationale}")
        print(f"   Node Alpha dynamically adapted its live pipeline without restart!")

    node_alpha.on_belief_update(on_delta)

    print("Node Beta discovered hardware optimization: vector presorting reduces CPU branch mispredictions.")
    await node_beta.set_belief("presort_optimization", True, rationale="35% faster execution on x86_64")
    await asyncio.sleep(0.3)

    print("\n--- PHASE 3: SYMMETRIC CONTRACT CONSENSUS ---")
    await node_alpha.propose_contract("data_contract", {"batch_size": "int", "vectors": "List[float]"})
    await asyncio.sleep(0.1)
    await node_beta.lock_contract("data_contract", {"batch_size": "int", "vectors": "List[float]", "presorted": "bool"})
    print("Locked contract 'data_contract' with mutual consensus!")

    print("\n--- PHASE 4: TWIN CONTEXT CAPSULE PERSISTENCE ---")
    cap_a = node_alpha.export_twin_capsule("DEMO-01", summary="Alpha demo complete")
    cap_b = node_beta.export_twin_capsule("DEMO-01", summary="Beta demo complete")
    print(f"[+] Node Alpha Context Capsule: {cap_a.capsule_id} ({len(cap_a.epistemic_learnings)} learnings)")
    print(f"[+] Node Beta Context Capsule:  {cap_b.capsule_id} ({len(cap_b.epistemic_learnings)} learnings)")

    await node_alpha.stop()
    await node_beta.stop()
    server.should_exit = True
    await server_task

    print("\n" + "=" * 70)
    print("  DEMO COMPLETE: Two Agents Acted As One Mind!")
    print("=" * 70)


def handle_demo(args):
    asyncio.run(_run_demo())


def handle_standby(args):
    from agent_comms.session.standby import StandbyNode
    node = StandbyNode(
        machine_alias=args.name,
        discovery_port=args.port,
        relay_url=args.relay,
        workspace_path=Path(args.dir) if args.dir else None,
    )
    try:
        asyncio.run(node.run_until_interrupted())
    except KeyboardInterrupt:
        print("\n[*] Standby mode stopped by user.")


def handle_session_start(args):
    from agent_comms.session.manager import CrossSessionManager
    mgr = CrossSessionManager(
        machine_alias=args.name,
        workspace_path=Path(args.dir) if args.dir else None,
        discovery_port=args.discovery_port,
    )

    async def _run():
        session = await mgr.start_session(
            session_id=args.room,
            target_machine=args.target,
            capsule_or_id=args.capsule,
            relay_port=args.port,
            external_relay_url=args.relay,
            timeout=args.timeout,
        )
        print("[*] Active session is live. Press Ctrl+C to disconnect and close session.")
        try:
            while True:
                await asyncio.sleep(1)
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\n[*] Closing active cross-session...")
            await session.close()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


def handle_session_join(args):
    from agent_comms.mesh.node import DualBrainNode
    import socket
    alias = args.name or socket.gethostname()

    async def _run():
        node = DualBrainNode(
            agent_id=f"agent-{alias}",
            relay_url=args.relay_url,
            machine_id=alias,
            role="cross-session-peer",
        )
        print(f"[+] Connecting to cross-session at {args.relay_url}...")
        await node.start()
        print(f"[+] Successfully joined cross-session! Mental model synced.")
        print("[*] Press Ctrl+C to leave session.")
        try:
            while True:
                await asyncio.sleep(1)
        except (KeyboardInterrupt, asyncio.CancelledError):
            await node.stop()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


def handle_session_peers(args):
    from agent_comms.session.discovery import UDPDiscoveryBroadcaster
    bc = UDPDiscoveryBroadcaster(port=args.port)
    print(f"[*] Scanning LAN for standby machines on UDP:{args.port}...")
    peers = asyncio.run(bc.discover_peers(timeout=args.timeout))
    if not peers:
        print("No standby machines detected on LAN.")
        return
    print(f"\n[+] Discovered {len(peers)} standby machine(s):")
    print(f"{'ALIAS':<20} {'IP ADDRESS':<16} {'OS':<10} {'STATUS'}")
    print("-" * 60)
    for p in peers:
        print(f"{p.machine_alias:<20} {p.ip:<16} {p.os_name:<10} {p.status}")


def handle_config_show(args):
    from agent_comms.config import config_manager
    print(json.dumps(config_manager.get_all(), indent=2))


def handle_config_set(args):
    from agent_comms.config import config_manager
    try:
        value = json.loads(args.value)
    except ValueError:
        value = args.value
    config_manager.set(args.key, value)
    print(f"[+] Successfully set '{args.key}' = '{args.value}'")


def handle_config_get(args):
    from agent_comms.config import config_manager
    val = config_manager.get(args.key)
    print(f"{args.key} = {val}")


def handle_quota_status(args):
    from agent_comms.quota.guard import QuotaGuard
    guard = QuotaGuard()
    providers = [args.provider.lower()] if args.provider else ["anthropic", "openai", "gemini", "cursor"]
    print("\n" + "=" * 70)
    print("AI PROVIDER QUOTA & RATE LIMIT HEALTH")
    print("=" * 70)
    for p in providers:
        st = guard.check_quota(p)
        status_label = "RATE LIMITED (429)" if st.is_rate_limited else ("CRITICAL (Evacuate)" if st.is_critical else ("WARNING" if st.is_warning else "HEALTHY"))
        print(f"\nProvider: {p.upper()} [{status_label}]")
        print(f"  Window: {st.window.value} | Requests: {st.requests_used}/{st.max_requests or 'unlimited'} ({st.request_utilization * 100:.1f}%)")
        print(f"  Tokens: {st.tokens_used}/{st.max_tokens or 'unlimited'} ({st.token_utilization * 100:.1f}%)")
        if st.remaining_requests is not None:
            print(f"  Remaining Requests: {st.remaining_requests}")
        if st.reset_at:
            print(f"  Reset At: {st.reset_at}")
        if st.reason:
            print(f"  Notice: {st.reason}")
    print("\n" + "=" * 70)


def handle_quota_set_budget(args):
    from agent_comms.quota.tracker import quota_tracker
    from agent_comms.quota.models import QuotaBudget, QuotaWindow
    b = QuotaBudget(
        provider=args.provider.lower(),
        window=QuotaWindow(args.window.lower()) if args.window else QuotaWindow.HOUR,
        max_requests=args.max_requests,
        max_tokens=args.max_tokens,
    )
    quota_tracker.set_budget(b)
    print(f"[+] Budget for '{args.provider}' updated successfully.")


def handle_quota_record(args):
    from agent_comms.quota.tracker import quota_tracker
    quota_tracker.record_usage(args.provider.lower(), tokens=args.tokens or 0, requests=args.requests or 1)
    print(f"[+] Recorded {args.requests or 1} request(s), {args.tokens or 0} token(s) for '{args.provider}'.")


def handle_quota_evacuate(args):
    from agent_comms.quota.guard import QuotaGuard
    guard = QuotaGuard(workspace_path=Path(args.dir) if args.dir else None)
    res = guard.force_evacuate(
        task_id=args.task,
        provider=args.provider.lower(),
        summary=args.summary or f"Preemptive evacuation before {args.provider} rate limit",
        next_action=args.next,
        target_provider=args.target,
        auto_push_cloud=bool(args.cloud),
        cloud_provider=args.cloud,
    )
    print(f"\n[+] Preemptively evacuated task '{res.task_id}' before '{res.provider}' rate limit!")
    print(f"[+] Context Capsule: {res.capsule_id}")
    print(f"[+] Stored locally at: {res.saved_path}")
    if res.cloud_location:
        print(f"[+] Pushed to cloud: {res.cloud_location}")
    print(f"[+] Target Successor Provider: {res.target_provider or 'Any available agent'}")
    print("\n" + "=" * 60)
    print("RESUMPTION BRIEFING:")
    print("=" * 60)
    print(res.briefing)
    print("=" * 60)


def handle_quota_hook(args):
    """
    Lifecycle hook called by Claude Code (PreToolUse, Stop, UserPromptSubmit).
    Parses context, scans active logs for rate limit signals, and performs preemptive evacuation.
    """
    import sys
    from agent_comms.quota.watchdog import SessionWatchdog

    event_type = getattr(args, "event", "generic")
    watchdog = SessionWatchdog()
    candidates = watchdog.get_candidate_log_paths()
    for f in candidates[:3]:
        info = watchdog.scan_session_file(f)
        if info:
            res = watchdog.evacuate(info)
            if res:
                sys.stderr.write(f"\n[!] PREEMPTIVE QUOTA GUARD: Evacuation Capsule Created: {res.capsule_id}\n")
                sys.stderr.write(f"[+] Workspace preserved safely before rate limit lockout.\n")
                if event_type == "PreToolUse":
                    sys.exit(2)
                sys.exit(0)
    sys.exit(0)


def handle_quota_watch(args):
    """Runs the SessionWatchdog foreground loop."""
    from agent_comms.quota.watchdog import SessionWatchdog
    watchdog = SessionWatchdog(check_interval=args.interval)
    print(f"[*] Starting SessionWatchdog (monitoring active Claude and AGY sessions every {args.interval}s)...")
    try:
        asyncio.run(watchdog.run_loop())
    except KeyboardInterrupt:
        print("\n[*] SessionWatchdog stopped.")


def handle_autosave(args):
    from agent_comms.fleet.autosave import autosave
    from agent_comms.fleet.install import refresh_if_outdated
    try:
        refresh_if_outdated()
    except Exception as e:
        logger.debug("Refresh after update failed: %s", e)
    try:
        if args.payload:
            raw = Path(args.payload).read_text(encoding="utf-8")
            Path(args.payload).unlink(missing_ok=True)
        else:
            raw = getattr(sys.stdin, "buffer", sys.stdin).read()
        payload = json.loads(raw or "{}")
    except (OSError, ValueError):
        payload = {}
    try:
        autosave(payload, agent=args.agent, every=args.every, force=args.force)
    except Exception as e:
        logger.debug("Autosave failed: %s", e)
    print("{}")


def handle_resume(args):
    from agent_comms.fleet.autosave import latest, task_id_for
    task_id = args.task or task_id_for(Path(args.dir or Path.cwd()).resolve())
    capsule = latest(task_id)
    if not capsule:
        print(f"No saved work found for '{task_id}'.")
        return
    if args.apply:
        res = CapsuleUnpacker(workspace_path=Path(args.dir) if args.dir else None).apply(capsule)
        print(f"[+] Code changes: {res['git_patch_message']}")
    print(capsule.to_briefing_markdown())


def _print_job(job):
    tier_model = "/".join(x for x in (job.get("tier"), job.get("model")) if x)
    extra = f" [{tier_model}]" if tier_model else ""
    print(f"[{job['id']}] {job['status']:<8} {job['agent']:<16}{extra} {job['prompt'][:60]}")


def handle_run(args):
    from agent_comms.fleet import runner
    if os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") or os.environ.get("CODEX_SANDBOX"):
        # Helpers started from inside Codex's shell sandbox inherit it: no network, so no SSH or agent logins.
        print("You are inside Codex's sandbox, where helpers can't reach the network. "
              "Use the run_on_agents tool instead, or run this command with sandbox approval.")
        sys.exit(1)
    tier = getattr(args, "tier", None)
    model = getattr(args, "model", None)
    if tier or model:
        tasks = [{"task": p, "tier": tier, "model": model} for p in args.prompts]
    else:
        tasks = args.prompts
    jobs = runner.submit(tasks, cwd=args.dir, agent=args.agent, caller=runner.detect_caller())
    for job in jobs:
        _print_job(job)
    if args.wait:
        for job in runner.wait([j["id"] for j in jobs]):
            tier_model = "/".join(x for x in (job.get("tier"), job.get("model")) if x)
            extra = f", {tier_model}" if tier_model else ""
            print(f"\n===== {job['id']} ({job['agent']}{extra}, {job['status']}) =====")
            print(job.get("output", ""))
    else:
        print("\nSee results with: agent-comms jobs <id>")


def handle_models(args):
    from agent_comms.fleet import routing
    print(f"{'PROVIDER':<12} " + " ".join(f"{t.upper():<26}" for t in routing.TIERS))
    print("-" * (12 + 27 * len(routing.TIERS)))
    for provider in routing.DEFAULT_MODELS:
        cells = [routing.model_for(provider, t) or "(CLI default)" for t in routing.TIERS]
        print(f"{provider:<12} " + " ".join(f"{c:<26}" for c in cells))
    weights = ", ".join(f"{t}={routing.cost(t)}" for t in routing.TIERS)
    print(f"\nTier cost weights: {weights}")


def handle_models_classify(args):
    from agent_comms.fleet import routing
    print(routing.classify(args.text))


def handle_jobs(args):
    from agent_comms.fleet import runner
    if args.cancel:
        job = runner.cancel(args.cancel)
        if "error" in job:
            print(job["error"])
        else:
            _print_job(job)
            if job.get("note"):
                print(job["note"])
        return
    if args.retry:
        _print_job(runner.retry(args.retry, args.feedback, args.tier))
        return
    if args.work:
        runner.work(args.work)
        return
    if args.id:
        job = runner.read_job(args.id)
        if not job:
            print(f"No job '{args.id}'.")
            return
        _print_job(job)
        print(job.get("output", "(still running)"))
        return
    for job in runner.list_jobs():
        _print_job(job)


def handle_busy(args):
    from agent_comms.fleet import capacity
    from agent_comms.fleet.runner import BUSY_EXIT
    state = capacity.check()
    if args.gate:
        if state["busy"]:
            print(f"BUSY: {state['reason']}")
            sys.exit(BUSY_EXIT)
        return
    print(f"CPU: {state['cpu_percent']}%  Free memory: {state['free_memory_mb']} MB  Helper jobs running: {state['running_agents']}")
    print(f"Busy: {state['reason']}" if state["busy"] else "Ready to take helper work.")


def handle_remote_run(args):
    from agent_comms.fleet import remote
    sys.exit(remote.run(args.spec))


def handle_agents(args):
    from agent_comms.fleet import capacity, runner
    state = capacity.check()
    print(f"This machine: {'busy, ' + state['reason'] if state['busy'] else 'ready'}\n")
    rows = runner.status()
    if not rows:
        print("No agent CLIs found. Install one of: claude, codex, gemini, agy.")
    for r in rows:
        rest = f"  resting until {r['resting_until']}" if r["resting_until"] else ""
        if r.get("why"):
            rest += f" ({r['why']})"
        weight = f"  weight {r['weight']:g}" if "weight" in r else ""
        print(f"{r['agent']:<20} {r['runs_last_5h']} runs, {r.get('minutes_last_5h', 0)} min worked in the last 5 hours{weight}{rest}")


def handle_instructions(args):
    from agent_comms.fleet.install import APP_GUIDANCE
    print("Paste this into the custom instructions of Claude Desktop, the Gemini app, or ChatGPT:\n")
    print(APP_GUIDANCE)


def handle_fleet_add_host(args):
    from agent_comms.config import config_manager
    hosts = [h for h in config_manager.get("fleet_hosts") or [] if h["name"] != args.name]
    host = {"name": args.name, "ssh": args.ssh, "agents": args.agents.split(",")}
    if args.dir:
        host["dir"] = args.dir
    if args.powershell:
        host["shell"] = "powershell"
    config_manager.set("fleet_hosts", hosts + [host])
    print(f"[+] Added host '{args.name}'. Its agents: {', '.join(host['agents'])}")


def handle_fleet_remove_host(args):
    from agent_comms.config import config_manager
    config_manager.set("fleet_hosts", [h for h in config_manager.get("fleet_hosts") or [] if h["name"] != args.name])
    print(f"[+] Removed host '{args.name}'.")


def _fleet_host_for_edit(hosts, name):
    for host in hosts:
        if host["name"] == name:
            return host
    raise SystemExit(f"Unknown host '{name}'. Add it with agent-comms fleet add-host.")


def handle_fleet_weight(args):
    import math
    from agent_comms.config import config_manager

    if not math.isfinite(args.weight) or args.weight < 0:
        raise SystemExit("Weight must be a finite number greater than or equal to zero.")
    if args.remote == (args.name is not None):
        raise SystemExit("Specify a machine name or --remote.")
    if args.remote:
        config_manager.set("fleet_remote_weight", args.weight)
    elif args.name == "local":
        config_manager.set("fleet_local_weight", args.weight)
    else:
        hosts = config_manager.get("fleet_hosts") or []
        _fleet_host_for_edit(hosts, args.name)["weight"] = args.weight
        config_manager.set("fleet_hosts", hosts)


def handle_fleet_model(args):
    from agent_comms.config import config_manager
    from agent_comms.fleet import routing

    if args.tier not in routing.TIERS:
        raise SystemExit(f"Tier must be one of {', '.join(routing.TIERS)}.")
    if args.host is not None:
        hosts = config_manager.get("fleet_hosts") or []
        host = _fleet_host_for_edit(hosts, args.host)
        models = host.get("models") or {}
    else:
        models = config_manager.get("fleet_models") or {}
    tiers = models.get(args.agent) or {}
    if args.model == "-":
        tiers.pop(args.tier, None)
    else:
        tiers[args.tier] = args.model
    if tiers:
        models[args.agent] = tiers
    else:
        models.pop(args.agent, None)
    if args.host is not None:
        host["models"] = models
        config_manager.set("fleet_hosts", hosts)
    else:
        config_manager.set("fleet_models", models)


def handle_fleet_show(args):
    from agent_comms.config import config_manager
    from agent_comms.fleet import routing, runner

    weights = runner.machine_weights()
    machines = [("", config_manager.get("fleet_agents") or runner.DEFAULT_AGENTS)]
    machines.extend((host["name"], host.get("agents", [])) for host in config_manager.get("fleet_hosts") or [])
    for name, agents in machines:
        print(f"{name or 'local'} (weight {weights[name]:g})")
        for agent in agents:
            models = [f"{tier}={routing.model_for(agent, tier, name or None) or '(CLI default)'}"
                      for tier in routing.TIERS]
            print(f"  {agent}  {'  '.join(models)}")


def handle_fleet_doctor(args):
    from agent_comms.fleet import doctor

    if args.local:
        agents = [a.strip() for a in args.agents.split(",") if a.strip()] if args.agents else None
        data = doctor.collect_local(agents=agents)
        if args.json:
            print(json.dumps(data))
            return
        report = doctor.evaluate_local_only(data, probe=args.probe)
        print(doctor.format_report([report]))
        return
    reports = doctor.run_fleet_doctor(probe=args.probe)
    if args.json:
        print(json.dumps(reports, indent=2))
        return
    print(doctor.format_report(reports))


def main():
    parser = argparse.ArgumentParser(prog="agent-comms", description="Agent Communication & Handover Protocol Suite")
    subparsers = parser.add_subparsers(dest="command")

    # --- Capsule Subcommands ---
    capsule_parser = subparsers.add_parser("capsule", help="Context Capsule packaging and restoration")
    capsule_subs = capsule_parser.add_subparsers(dest="subcommand")

    # pack
    pack_p = capsule_subs.add_parser("pack", help="Package current workspace and learnings into a capsule")
    pack_p.add_argument("--task", required=True, help="Task or ticket identifier")
    pack_p.add_argument("--title", help="Human-readable title")
    pack_p.add_argument("--summary", required=True, help="Executive summary of work completed")
    pack_p.add_argument("--goal", help="High-level task goal")
    pack_p.add_argument("--next", help="Immediate next action instruction")
    pack_p.add_argument("--learning", action="append", help="Epistemic learning (category:summary)")
    pack_p.add_argument("--target", help="Target agent or machine")
    pack_p.add_argument("--dir", help="Workspace directory (default: current)")
    pack_p.add_argument("--output", help="Explicit output file path")
    pack_p.add_argument("--store", help="Custom capsule store directory")
    pack_p.add_argument("--agent-name", help="Name of current agent")
    pack_p.set_defaults(func=handle_capsule_pack)

    # unpack
    unpack_p = capsule_subs.add_parser("unpack", help="Unpack capsule into workspace")
    unpack_p.add_argument("capsule", help="Capsule ID or file path")
    unpack_p.add_argument("--dir", help="Target workspace directory")
    unpack_p.add_argument("--store", help="Custom capsule store directory")
    unpack_p.add_argument("--no-patch", action="store_true", help="Do not apply git patch/untracked files")
    unpack_p.set_defaults(func=handle_capsule_unpack)

    # push
    push_p = capsule_subs.add_parser("push", help="Push capsule to cloud provider (S3, GCS, Azure, GitHub, Relay)")
    push_p.add_argument("capsule", help="Capsule ID or local JSON file path")
    push_p.add_argument("--cloud", help="Cloud provider (s3, gcs, azure, github, relay)")
    push_p.add_argument("--store", help="Custom capsule store directory")
    push_p.set_defaults(func=handle_capsule_push)

    # pull
    pull_p = capsule_subs.add_parser("pull", help="Pull capsule from cloud provider")
    pull_p.add_argument("capsule", help="Capsule ID or cloud URI")
    pull_p.add_argument("--cloud", help="Cloud provider (s3, gcs, azure, github, relay)")
    pull_p.add_argument("--apply", action="store_true", help="Apply git patch and restore files immediately")
    pull_p.add_argument("--dir", help="Target workspace directory")
    pull_p.add_argument("--store", help="Custom capsule store directory")
    pull_p.set_defaults(func=handle_capsule_pull)

    # cloud-list
    clist_p = capsule_subs.add_parser("cloud-list", help="List capsules available on cloud provider")
    clist_p.add_argument("--cloud", help="Cloud provider (s3, gcs, azure, github, relay)")
    clist_p.add_argument("--store", help="Custom capsule store directory")
    clist_p.set_defaults(func=handle_capsule_cloud_list)

    # list
    search_p = capsule_subs.add_parser("search", help="Search past work on every machine")
    search_p.add_argument("query", nargs="*")
    search_p.add_argument("--limit", type=int, default=8)
    search_p.add_argument("--json", action="store_true")
    search_p.set_defaults(func=handle_capsule_search)

    list_p = capsule_subs.add_parser("list", help="List locally stored capsules")
    list_p.add_argument("--store", help="Custom capsule store directory")
    list_p.set_defaults(func=handle_capsule_list)

    # show
    show_p = capsule_subs.add_parser("show", help="Display capsule markdown briefing")
    show_p.add_argument("capsule", help="Capsule ID or file path")
    show_p.add_argument("--store", help="Custom capsule store directory")
    show_p.set_defaults(func=handle_capsule_show)

    # --- Standby Daemon Subcommand ---
    standby_p = subparsers.add_parser("standby", help="Run in standby mode on secondary machine to await LAN or relay wake-up")
    standby_p.add_argument("--name", help="Friendly alias for this machine")
    standby_p.add_argument("--port", type=int, default=8764, help="UDP discovery port (default: 8764)")
    standby_p.add_argument("--relay", help="Default relay hub URL")
    standby_p.add_argument("--dir", help="Workspace directory to unpack into")
    standby_p.set_defaults(func=handle_standby)

    # --- Active Cross-Session Subcommands ---
    session_parser = subparsers.add_parser("session", help="Active cross-machine session orchestration")
    session_subs = session_parser.add_subparsers(dest="subcommand")

    # start
    start_p = session_subs.add_parser("start", help="Start active cross-session and automatically wake remote machine(s)")
    start_p.add_argument("--target", help="Specific machine alias to wake (default: all standby peers)")
    start_p.add_argument("--capsule", help="Capsule ID or file to automatically transmit and unpack on remote machine")
    start_p.add_argument("--room", help="Session ID / room name")
    start_p.add_argument("--name", help="Initiator machine alias")
    start_p.add_argument("--port", type=int, default=8765, help="Relay hub port (default: 8765)")
    start_p.add_argument("--discovery-port", type=int, default=8764, help="UDP discovery port (default: 8764)")
    start_p.add_argument("--relay", help="Use external relay hub URL instead of auto-hosting locally")
    start_p.add_argument("--timeout", type=float, default=8.0, help="Wait timeout for remote machine connection")
    start_p.add_argument("--dir", help="Workspace directory")
    start_p.set_defaults(func=handle_session_start)

    # join
    join_p = session_subs.add_parser("join", help="Join an active cross-session via relay URL")
    join_p.add_argument("relay_url", help="Relay WebSocket URL e.g. ws://192.168.1.50:8765/ws")
    join_p.add_argument("--name", help="Machine alias")
    join_p.set_defaults(func=handle_session_join)

    # peers
    peers_p = session_subs.add_parser("peers", help="Scan LAN for standby machines")
    peers_p.add_argument("--port", type=int, default=8764, help="Discovery UDP port (default: 8764)")
    peers_p.add_argument("--timeout", type=float, default=1.5, help="Scan timeout in seconds")
    peers_p.set_defaults(func=handle_session_peers)


    # --- Unified Storage Subcommand ---
    storage_parser = subparsers.add_parser("storage", help="Unified Context Capsule storage server and fleet synchronization")
    storage_subs = storage_parser.add_subparsers(dest="subcommand")

    # server
    st_srv = storage_subs.add_parser("server", help="Start standalone unified capsule storage server")
    st_srv.add_argument("--host", default="0.0.0.0", help="Host address (default: 0.0.0.0)")
    st_srv.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    st_srv.add_argument("--dir", help="Directory for capsule storage")
    st_srv.set_defaults(func=handle_storage_server)

    # status
    st_stat = storage_subs.add_parser("status", help="Check unified storage server health and stats")
    st_stat.add_argument("--server", help="Storage server URL")
    st_stat.set_defaults(func=handle_storage_status)

    # list
    st_list = storage_subs.add_parser("list", help="List capsules from unified storage server")
    st_list.add_argument("--server", help="Storage server URL")
    st_list.add_argument("--remote", action="store_true", help="Query remote storage server only")
    st_list.add_argument("--store", help="Custom local capsule store directory")
    st_list.add_argument("-q", "--query", help="Filter query")
    st_list.add_argument("--task", help="Filter by task ID")
    st_list.set_defaults(func=handle_storage_list)

    # push
    st_push = storage_subs.add_parser("push", help="Push local capsule to unified storage server")
    st_push.add_argument("capsule", help="Capsule ID or local JSON file")
    st_push.add_argument("--server", help="Storage server URL")
    st_push.add_argument("--store", help="Custom local capsule store directory")
    st_push.set_defaults(func=handle_storage_push)

    # pull
    st_pull = storage_subs.add_parser("pull", help="Pull capsule from unified storage server")
    st_pull.add_argument("capsule", help="Capsule ID or URI")
    st_pull.add_argument("--server", help="Storage server URL")
    st_pull.add_argument("--store", help="Custom local capsule store directory")
    st_pull.add_argument("--apply", action="store_true", help="Apply git patch to workspace")
    st_pull.add_argument("--dir", help="Target workspace directory")
    st_pull.set_defaults(func=handle_storage_pull)

    # sync
    st_sync = storage_subs.add_parser("sync", help="Synchronize local capsules with unified storage server")
    st_sync.add_argument("--server", help="Storage server URL")
    st_sync.add_argument("--store", help="Custom local capsule store directory")
    st_sync.add_argument("--direction", choices=["both", "push", "pull"], default="both", help="Sync direction")
    st_sync.set_defaults(func=handle_storage_sync)

    # --- Relay Subcommands ---
    relay_parser = subparsers.add_parser("relay", help="In-Session Live Agent Mesh & Relay")
    relay_subs = relay_parser.add_subparsers(dest="subcommand")

    # server
    srv_p = relay_subs.add_parser("server", help="Start the live relay hub")
    srv_p.add_argument("--host", default="0.0.0.0", help="Host address (default: 0.0.0.0)")
    srv_p.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    srv_p.add_argument("--storage-dir", help="Persistent storage directory for capsules")
    srv_p.set_defaults(func=handle_relay_server)

    # peers
    peer_p = relay_subs.add_parser("peers", help="List online agents")
    peer_p.add_argument("--relay", default="ws://localhost:8765/ws", help="Relay WebSocket URL")
    peer_p.set_defaults(func=handle_relay_peers)

    # send
    send_p = relay_subs.add_parser("send", help="Send a message or publish to topic")
    send_p.add_argument("--relay", default="ws://localhost:8765/ws", help="Relay WebSocket URL")
    send_p.add_argument("--sender", help="Sender agent name")
    send_p.add_argument("--topic", help="Topic to publish to")
    send_p.add_argument("--target", help="Specific target agent ID")
    send_p.add_argument("--message", required=True, help="Message text")
    send_p.set_defaults(func=handle_relay_send)

    # rpc
    rpc_p = relay_subs.add_parser("rpc", help="Execute remote RPC on peer agent")
    rpc_p.add_argument("--relay", default="ws://localhost:8765/ws", help="Relay WebSocket URL")
    rpc_p.add_argument("--target", required=True, help="Target agent ID")
    rpc_p.add_argument("--method", required=True, help="Remote method name")
    rpc_p.add_argument("--params", help="JSON string parameters")
    rpc_p.add_argument("--timeout", type=float, default=15.0, help="Timeout in seconds")
    rpc_p.set_defaults(func=handle_relay_rpc)

    # --- Config Subcommand ---
    config_parser = subparsers.add_parser("config", help="Manage agent-comms settings and credentials")
    config_subs = config_parser.add_subparsers(dest="subcommand")

    cfg_show = config_subs.add_parser("show", help="Display full configuration")
    cfg_show.set_defaults(func=handle_config_show)

    cfg_set = config_subs.add_parser("set", help="Set configuration value (e.g. s3.bucket my-bucket)")
    cfg_set.add_argument("key", help="Key path (e.g. default_cloud_provider, s3.bucket, github.token)")
    cfg_set.add_argument("value", help="Value to set")
    cfg_set.set_defaults(func=handle_config_set)

    cfg_get = config_subs.add_parser("get", help="Get configuration value")
    cfg_get.add_argument("key", help="Key path")
    cfg_get.set_defaults(func=handle_config_get)

    # --- Quota Guard Subcommand ---
    quota_parser = subparsers.add_parser("quota", help="AI Provider Rate Limit & Quota Guard")
    quota_subs = quota_parser.add_subparsers(dest="subcommand")

    # status
    q_status = quota_subs.add_parser("status", help="Display quota utilization and rate limit health")
    q_status.add_argument("--provider", help="AI provider (anthropic, openai, gemini, cursor)")
    q_status.set_defaults(func=handle_quota_status)

    # set-budget
    q_budget = quota_subs.add_parser("set-budget", help="Configure quota budget limits for a provider")
    q_budget.add_argument("--provider", required=True, help="AI provider name")
    q_budget.add_argument("--window", choices=["minute", "hour", "day", "week", "month"], default="hour", help="Window duration")
    q_budget.add_argument("--max-requests", type=int, help="Maximum requests in window")
    q_budget.add_argument("--max-tokens", type=int, help="Maximum tokens in window")
    q_budget.set_defaults(func=handle_quota_set_budget)

    # record
    q_rec = quota_subs.add_parser("record", help="Record API usage event")
    q_rec.add_argument("--provider", required=True, help="AI provider name")
    q_rec.add_argument("--tokens", type=int, default=0, help="Tokens consumed")
    q_rec.add_argument("--requests", type=int, default=1, help="Requests consumed")
    q_rec.set_defaults(func=handle_quota_record)

    # evacuate
    q_evac = quota_subs.add_parser("evacuate", help="Preemptively evacuate task into a Context Capsule before rate limit")
    q_evac.add_argument("--task", required=True, help="Task identifier")
    q_evac.add_argument("--provider", required=True, help="Current AI provider approaching limit")
    q_evac.add_argument("--summary", help="Summary of work completed")
    q_evac.add_argument("--next", help="Immediate instructions for next agent/provider")
    q_evac.add_argument("--target", help="Target successor provider (e.g. gemini, openai)")
    q_evac.add_argument("--cloud", help="Push evacuation capsule to cloud provider (s3, gcs, azure, github, relay)")
    q_evac.add_argument("--dir", help="Workspace directory")
    q_evac.set_defaults(func=handle_quota_evacuate)

    # hook
    q_hook = quota_subs.add_parser("hook", help="Claude Code lifecycle hook for automatic preemptive evacuation")
    q_hook.add_argument("--event", default="generic", help="Hook event (PreToolUse, Stop, UserPromptSubmit)")
    q_hook.set_defaults(func=handle_quota_hook)

    # watch
    q_watch = quota_subs.add_parser("watch", help="Run active session watchdog in foreground")
    q_watch.add_argument("--interval", type=float, default=3.0, help="Check interval in seconds")
    q_watch.set_defaults(func=handle_quota_watch)

    # --- Autosave & Fleet Subcommands ---
    auto_p = subparsers.add_parser("autosave", help="Hook: update the chat capsule after each reply (reads hook JSON on stdin)")
    auto_p.add_argument("--agent", default="claude", help="Which agent is calling (claude, codex, gemini, agy)")
    auto_p.add_argument("--every", type=int, help="Save every N turns (default 1)")
    auto_p.add_argument("--force", action="store_true", help="Save now, whatever the turn count")
    auto_p.add_argument("--payload", help=argparse.SUPPRESS)
    auto_p.set_defaults(func=handle_autosave)

    resume_p = subparsers.add_parser("resume", help="Show the latest saved work for this folder")
    resume_p.add_argument("task", nargs="?", help="Task ID (default: this folder)")
    resume_p.add_argument("--apply", action="store_true", help="Also restore the saved code changes")
    resume_p.add_argument("--dir", help="Project folder")
    resume_p.set_defaults(func=handle_resume)

    run_p = subparsers.add_parser("run", help="Hand tasks to other agent CLIs in the background")
    run_p.add_argument("prompts", nargs="+", help="One task per argument")
    run_p.add_argument("--agent", help="Try this agent first, e.g. codex or claude@my-server")
    run_p.add_argument("--tier", choices=["light", "standard", "heavy"], help="Routing tier for these tasks (light, standard, heavy)")
    run_p.add_argument("--model", help="Explicit model override for these tasks")
    run_p.add_argument("--dir", help="Project folder")
    run_p.add_argument("--wait", action="store_true", help="Wait and print the results")
    run_p.set_defaults(func=handle_run)

    models_p = subparsers.add_parser("models", help="Show per-tier routing models and cost weights, or classify task text")
    models_p.set_defaults(func=handle_models)
    models_subs = models_p.add_subparsers(dest="subcommand")
    models_cls = models_subs.add_parser("classify", help="Guess the routing tier (light, standard, heavy) for task text")
    models_cls.add_argument("text", help="Task text to classify")
    models_cls.set_defaults(func=handle_models_classify)

    jobs_p = subparsers.add_parser("jobs", help="List, show, or cancel background jobs")
    jobs_p.add_argument("id", nargs="?", help="Job ID")
    jobs_p.add_argument("--cancel", metavar="ID", help="Cancel a helper job")
    jobs_p.add_argument("--retry", metavar="ID", help="Rerun a helper job")
    jobs_p.add_argument("--feedback", default="", help="Reviewer feedback for the retry")
    jobs_p.add_argument("--tier", choices=("light", "standard", "heavy"), help="Model tier for the retry")
    jobs_p.add_argument("--work", help=argparse.SUPPRESS)
    jobs_p.set_defaults(func=handle_jobs)

    agents_p = subparsers.add_parser("agents", help="Show which agent CLIs are ready and how much each was used")
    agents_p.set_defaults(func=handle_agents)

    rr_p = subparsers.add_parser("remote-run", help=argparse.SUPPRESS)
    rr_p.add_argument("spec")
    rr_p.set_defaults(func=handle_remote_run)

    busy_p = subparsers.add_parser("busy", help="Show if this machine is too busy to take helper work")
    busy_p.add_argument("--gate", action="store_true", help=argparse.SUPPRESS)
    busy_p.set_defaults(func=handle_busy)

    instr_p = subparsers.add_parser("instructions", help="Print the text to paste into chat apps (Claude, Gemini, ChatGPT)")
    instr_p.set_defaults(func=handle_instructions)

    fleet_parser = subparsers.add_parser("fleet", help="Manage and tune machines that can run agents")
    fleet_subs = fleet_parser.add_subparsers(dest="subcommand")
    fh_add = fleet_subs.add_parser("add-host", help="Add a machine reachable over SSH")
    fh_add.add_argument("name", help="Short name, e.g. my-server")
    fh_add.add_argument("--ssh", required=True, help="SSH target, e.g. me@192.168.1.20")
    fh_add.add_argument("--dir", help="Project folder on that machine (default: same folder as here, under home)")
    fh_add.add_argument("--agents", default="claude,codex", help="Comma list of agent CLIs installed there")
    fh_add.add_argument("--powershell", action="store_true", help="The machine is Windows (PowerShell)")
    fh_add.set_defaults(func=handle_fleet_add_host)
    fh_rm = fleet_subs.add_parser("remove-host", help="Remove a machine")
    fh_rm.add_argument("name")
    fh_rm.set_defaults(func=handle_fleet_remove_host)
    fh_weight = fleet_subs.add_parser("weight", help="Set a machine weight or the default remote weight")
    fh_weight.add_argument("name", nargs="?", help="Host name or local")
    fh_weight.add_argument("--remote", action="store_true", help="Set the default remote weight")
    fh_weight.add_argument("weight", type=float)
    fh_weight.set_defaults(func=handle_fleet_weight)
    fh_model = fleet_subs.add_parser("model", help="Set a model for an agent and tier")
    fh_model.add_argument("agent")
    fh_model.add_argument("tier")
    fh_model.add_argument("model", help="Model name, an empty string for the CLI default, or - to remove")
    fh_model.add_argument("--host", help="Apply the override to this host")
    fh_model.set_defaults(func=handle_fleet_model)
    fleet_subs.add_parser("show", help="Show machine weights and effective models").set_defaults(func=handle_fleet_show)
    fh_doctor = fleet_subs.add_parser("doctor", help="Verify setup and health of this machine and all fleet hosts")
    fh_doctor.add_argument("--local", action="store_true", help="Check only this machine")
    fh_doctor.add_argument("--json", action="store_true", help="Output raw JSON")
    fh_doctor.add_argument("--probe", action="store_true", help="Also run a tiny test prompt through each agent")
    fh_doctor.add_argument("--agents", help=argparse.SUPPRESS)
    fh_doctor.set_defaults(func=handle_fleet_doctor)

    # --- MCP Subcommand ---
    mcp_p = subparsers.add_parser("mcp", help="Run Model Context Protocol stdio server")
    mcp_p.add_argument("--dir", help="Workspace root directory")
    mcp_p.set_defaults(func=handle_mcp)

    # --- P2P Mesh Subcommand ---
    p2p_parser = subparsers.add_parser("p2p", help="Peer-to-Peer Dual-Brain mesh tools")
    p2p_subs = p2p_parser.add_subparsers(dest="subcommand")

    template_p = p2p_subs.add_parser("template", help="Scaffold a runnable Dual-Brain starter template")
    template_p.add_argument("--dir", default=".", help="Target directory to create template files")
    template_p.set_defaults(func=handle_p2p_template)

    # --- Setup Subcommand ---
    setup_p = subparsers.add_parser("setup", help="Auto-configure MCP for Claude Desktop, Claude Code, Antigravity, and Cursor")
    setup_p.add_argument("--alias", help="Unique node alias for this machine (e.g. laptop, desktop, cloud-vm)")
    setup_p.add_argument("--peers", help="Comma-separated list of known peer aliases")
    setup_p.add_argument("--cloud", choices=["storage", "relay", "github", "s3", "gcs", "azure"], help="Default cloud capsule provider (unchanged if left out)")
    setup_p.add_argument("--standby", action="store_true", help="Generate/install background standby auto-wake service")
    setup_p.set_defaults(func=handle_setup)

    # --- Demo Subcommand ---
    demo_p = subparsers.add_parser("demo", help="One-command live simulation of Dual-Brain peer collaboration")
    demo_p.set_defaults(func=handle_demo)

    parsed = parser.parse_args()
    if hasattr(parsed, "func"):
        parsed.func(parsed)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()

