import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.capsule_sandbox import capsule_sandbox
from agent_comms.capsule.store import CapsuleStore
from agent_comms.config import config_manager
from agent_comms.fleet import install, titler
from agent_comms.fleet.autosave import autosave, capsule_id_for, latest, task_id_for
from agent_comms.models.capsule import AgentMetadata, ContextCapsule, TaskGraph

autosave_mod = importlib.import_module("agent_comms.fleet.autosave")


def _make_capsule(task_id: str, capsule_id: str, title: str, autosave_flag: bool = False) -> ContextCapsule:
    return ContextCapsule(
        capsule_id=capsule_id,
        task_id=task_id,
        title=title,
        generator=AgentMetadata(
            agent_name="claude",
            machine_id="test-host",
            os_name="Darwin",
            session_id="manual",
        ),
        executive_summary="Summary text",
        task_graph=TaskGraph(goal="Do work"),
        extra_metadata={"autosave": True} if autosave_flag else {},
    )


class TestAutosave(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._tmp.name)
        self.enterContext(capsule_sandbox(self.temp_dir / "home"))
        self.enterContext(patch.object(titler.runner, "_which", return_value="agy"))
        self.enterContext(patch.object(titler, "_logged_in", return_value=True))
        self.cfg_dir = self.temp_dir / "config"
        self.cfg_dir.mkdir()
        self.capsules_dir = self.temp_dir / "capsules"
        self.store = CapsuleStore(base_dir=self.capsules_dir)
        self.cwd = self.temp_dir / "RobotArm_Dashboard"
        self.cwd.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _clean_env(self):
        env = dict(os.environ)
        env.pop("AGENT_COMMS_HELPER", None)
        env.pop("CODEX_SANDBOX", None)
        env.pop("CODEX_SANDBOX_NETWORK_DISABLED", None)
        return patch.dict(os.environ, env, clear=True)

    def test_cli_hook_transcripts_and_helper_exclusion(self):
        config_manager.set("install_version", install.INSTALL_VERSION)
        config_manager.set("capsule_titler", "off")
        goal = "Repair the café export"
        reply = "<report>Export repaired.</report>"
        cases = {
            "codex": [
                {"type": "session_meta", "payload": {"id": "fixture"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "# AGENTS.md instructions\nRules"}]}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": goal}},
                {"type": "event_msg", "payload": {"type": "agent_message", "message": "Investigating."}},
                {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
                {"type": "event_msg", "payload": {"type": "token_count"}},
            ],
            "claude": [
                {"type": "user", "message": {"role": "user", "content": goal}},
                {"type": "assistant", "message": {"role": "assistant",
                 "content": [{"type": "text", "text": reply}]}},
            ],
            "agy": [
                {"type": "USER_INPUT", "content": f"<USER_REQUEST>{goal}</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "content": reply},
                {"type": "GENERIC", "content": "Tool finished."},
            ],
        }
        for agent, rows in cases.items():
            with self.subTest(agent=agent):
                transcript = self.temp_dir / f"{agent}.jsonl"
                transcript.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
                hook = {"cwd": str(self.cwd), "session_id": agent, "transcript_path": str(transcript)}
                if agent == "agy":
                    hook["conversationId"] = hook.pop("session_id")
                    del hook["transcript_path"]
                    logs = Path.home() / ".gemini" / "antigravity-cli" / "brain" / agent / ".system_generated" / "logs"
                    logs.mkdir(parents=True)
                    transcript.rename(logs / "transcript.jsonl")
                command = [sys.executable, "-m", "agent_comms.cli", "autosave", "--agent", agent]
                directory = Path.home() / ".agent-comms" / "capsules"
                filename = f"*_{capsule_id_for(agent, agent)}.json"
                for helper in ("1", "0"):
                    result = subprocess.run(command, input=json.dumps(hook), text=True, capture_output=True,
                                            check=True, timeout=15, env={**os.environ, "AGENT_COMMS_HELPER": helper})
                    self.assertEqual(json.loads(result.stdout), {})
                    paths = list(directory.glob(filename))
                    if helper == "1":
                        self.assertEqual(paths, [])
                self.assertEqual(len(paths), 1)
                saved = json.loads(paths[0].read_text(encoding="utf-8"))
                self.assertEqual(saved["task_graph"]["goal"], goal)
                self.assertEqual(saved["executive_summary"], reply)
                self.assertTrue(saved["title"].strip())
                self.assertIn(reply, saved["summary"])

    def test_single_transcript_record_and_later_hook_without_transcript(self):
        transcript = self.temp_dir / "single.jsonl"
        transcript.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": "Fixed."}))
        hook = {"cwd": str(self.cwd), "session_id": "single", "transcript_path": str(transcript), "prompt": "Fix export"}
        with self._clean_env(), patch.object(titler, "pick_agent", return_value=None):
            saved = autosave(hook, "agy", store=self.store)
            self.assertEqual(saved.executive_summary, "Fixed.")
            transcript.unlink()
            again = autosave({**hook, "cwd": str(self.temp_dir), "prompt": "continue"}, "agy", store=self.store)
            self.assertEqual(len(list(self.store.base_dir.glob("*.json"))), 1)
            self.assertEqual(again.capsule_id, saved.capsule_id)
            self.assertEqual(again.executive_summary, "Fixed.")
            self.assertEqual(again.task_graph.goal, "Fix export")

    def test_every_stop_saves_and_overwrites_one_capsule_per_conversation(self):
        transcript = self.temp_dir / "chat.jsonl"
        transcript.write_text(
            json.dumps({"role": "user", "content": "hey can you fix the joint mapping in the robot arm 3d view thanks"})
            + "\n"
            + json.dumps({"role": "assistant", "content": "I inspected joint_map.ts and found the inverted wrist axis."})
            + "\n",
            encoding="utf-8",
        )

        with self._clean_env(), patch.object(config_manager, "config_dir", self.cfg_dir), patch.object(
            config_manager, "get", return_value=None
        ), patch.object(titler, "spawn_titler") as mock_spawn:
            p1 = {
                "cwd": str(self.cwd),
                "session_id": "conv-abc",
                "transcript_path": str(transcript),
                "last_assistant_message": "Found the inverted wrist axis in joint_map.ts.",
            }
            c1 = autosave(p1, agent="claude", store=self.store)
            self.assertIsNotNone(c1)
            expected_id = capsule_id_for("claude", "conv-abc")
            self.assertTrue(expected_id.startswith("chat-"))
            self.assertEqual(len(expected_id), len("chat-") + 12)
            self.assertEqual(c1.capsule_id, expected_id)
            self.assertEqual(c1.extra_metadata["turns"], 1)
            self.assertEqual(c1.extra_metadata["agent"], "claude")
            self.assertEqual(c1.extra_metadata["folder"], str(self.cwd.resolve()))
            self.assertEqual(c1.extra_metadata["started_at"], c1.extra_metadata["updated_at"])
            self.assertTrue(c1.extra_metadata["summary"])
            self.assertIn("RobotArm_Dashboard:", c1.title)
            self.assertEqual(mock_spawn.call_count, 1)

            started_at = c1.extra_metadata["started_at"]
            time.sleep(0.02)

            # Turn 2: saves immediately (every Stop), overwrites SAME capsule id, keeps started_at.
            transcript.write_text(
                transcript.read_text(encoding="utf-8")
                + json.dumps({"role": "user", "content": "Also clamp elbow pitch to 135 degrees"})
                + "\n",
                encoding="utf-8",
            )
            p2 = {
                "cwd": str(self.cwd),
                "session_id": "conv-abc",
                "transcript_path": str(transcript),
                "last_assistant_message": "Added pitch clamping and verified kinematics tests pass.",
            }
            c2 = autosave(p2, agent="claude", store=self.store)
            self.assertIsNotNone(c2)
            self.assertEqual(c2.capsule_id, expected_id)
            self.assertEqual(c2.extra_metadata["turns"], 2)
            self.assertEqual(c2.extra_metadata["started_at"], started_at)
            self.assertGreater(c2.extra_metadata["updated_at"], started_at)
            # Only one conversation capsule file exists locally for this chat.
            json_files = list(self.capsules_dir.glob("*.json"))
            self.assertEqual(len(json_files), 1)
            # Turn 2 is not a cadence turn (1, 3, 8, ...), so titler is NOT spawned again.
            self.assertEqual(mock_spawn.call_count, 1)

            # Turn 3 hits cadence -> spawns titler again.
            p3 = {
                "cwd": str(self.cwd),
                "session_id": "conv-abc",
                "transcript_path": str(transcript),
                "last_assistant_message": "All 12 tests passing now.",
            }
            c3 = autosave(p3, agent="claude", store=self.store)
            self.assertEqual(c3.capsule_id, expected_id)
            self.assertEqual(c3.extra_metadata["turns"], 3)
            self.assertEqual(mock_spawn.call_count, 2)

            # Different session gets a different capsule_id.
            c_other = autosave({"cwd": str(self.cwd), "session_id": "conv-xyz", "prompt": "Add logging"}, agent="claude", store=self.store)
            self.assertNotEqual(c_other.capsule_id, expected_id)
            self.assertEqual(len(list(self.capsules_dir.glob("*.json"))), 2)

            # latest() returns the most recently updated conversation.
            newest = latest(task_id_for(self.cwd), store=self.store)
            self.assertEqual(newest.capsule_id, c_other.capsule_id)

    def test_every_stop_ignores_legacy_autosave_every_config(self):
        with self._clean_env(), patch.object(config_manager, "config_dir", self.cfg_dir), patch.object(
            config_manager, "get", side_effect=lambda k, d=None: 2 if k == "autosave_every" else d
        ), patch.object(titler, "spawn_titler"):
            c1 = autosave(
                {"cwd": str(self.cwd), "session_id": "legacy-cfg-sess", "prompt": "Fix bug"},
                agent="claude",
                store=self.store,
            )
            self.assertIsNotNone(c1)
            self.assertEqual(c1.extra_metadata["turns"], 1)

    def test_helper_env_skips_completely(self):
        with patch.dict(os.environ, {"AGENT_COMMS_HELPER": "1"}), patch.object(
            config_manager, "config_dir", self.cfg_dir
        ), patch.object(titler, "spawn_titler") as mock_spawn:
            res = autosave(
                {"cwd": str(self.cwd), "session_id": "helper-sess", "prompt": "Do helper task"},
                agent="claude",
                store=self.store,
            )
            self.assertIsNone(res)
            self.assertEqual(list(self.capsules_dir.glob("*.json")), [])
            self.assertFalse((self.cfg_dir / "turns.json").exists())
            mock_spawn.assert_not_called()

            # Even force=True is skipped when AGENT_COMMS_HELPER=1.
            res_force = autosave(
                {"cwd": str(self.cwd), "session_id": "helper-sess"},
                agent="claude",
                store=self.store,
                force=True,
            )
            self.assertIsNone(res_force)

    def test_prune_keeps_40_newest_chats_and_preserves_non_autosave_capsules(self):
        tid = task_id_for(self.cwd)

        # Create 3 manual (non-autosave) capsules with the same task_id.
        manual_ids = ["capsule-manual000001", "capsule-manual000002", "capsule-manual000003"]
        for i, mid in enumerate(manual_ids):
            cap = _make_capsule(tid, mid, f"Manual handover {i}", autosave_flag=False)
            p = self.store.save(cap, push_remote=False)
            # Make manual capsules VERY old to prove they are never pruned.
            os.utime(p, (1_000_000 + i, 1_000_000 + i))

        # Create 45 autosave conversation capsules with increasing mtimes.
        chat_ids = []
        base_time = 1_700_000_000
        for i in range(45):
            cid = capsule_id_for("claude", f"session-{i:03d}")
            chat_ids.append(cid)
            cap = _make_capsule(tid, cid, f"Chat {i}", autosave_flag=True)
            p = self.store.save(cap, push_remote=False)
            os.utime(p, (base_time + i, base_time + i))

        with patch.object(config_manager, "get", return_value=None):
            autosave_mod._prune(self.store, tid)

        remaining = {p.stem.removeprefix(f"{tid}_") for p in self.capsules_dir.glob("*.json")}
        # All 3 manual capsules must still exist!
        for mid in manual_ids:
            self.assertIn(mid, remaining)
        # Exactly the newest 40 chats (indices 5..44) remain; oldest 5 (0..4) are pruned (json + md).
        for old_cid in chat_ids[:5]:
            self.assertNotIn(old_cid, remaining)
            self.assertFalse((self.capsules_dir / f"{tid}_{old_cid}.md").exists())
        for kept_cid in chat_ids[5:]:
            self.assertIn(kept_cid, remaining)

        # Respect custom autosave_keep config.
        with patch.object(config_manager, "get", side_effect=lambda k, d=None: 10 if k == "autosave_keep" else d):
            autosave_mod._prune(self.store, tid)

        remaining_after = {p.stem.removeprefix(f"{tid}_") for p in self.capsules_dir.glob("*.json")}
        for mid in manual_ids:
            self.assertIn(mid, remaining_after)
        self.assertEqual(len(remaining_after - set(manual_ids)), 10)
        self.assertEqual(remaining_after - set(manual_ids), set(chat_ids[-10:]))

    def test_preserves_llm_title_and_updates_summary_on_intermediate_turns(self):
        with self._clean_env(), patch.object(config_manager, "config_dir", self.cfg_dir), patch.object(
            config_manager, "get", return_value=None
        ), patch.object(titler, "spawn_titler") as mock_spawn:
            c1 = autosave(
                {"cwd": str(self.cwd), "session_id": "llm-keep", "prompt": "hey fix joint map"},
                agent="claude",
                store=self.store,
            )
            self.assertEqual(mock_spawn.call_count, 1)

            # Simulate the background titler updating turn 1's capsule with an LLM title & summary.
            c1.title = "RobotArm_Dashboard: fix 3D wrist joint mapping"
            titler.set_capsule_summary(c1, "Fixed inverted wrist roll axis in joint_map.ts. Ready for elbow clamping.")
            c1.extra_metadata["title_source"] = "llm"
            c1.extra_metadata["llm_titled_turn"] = 1
            self.store.save(c1, push_remote=False)

            # Turn 2 keeps the title and summarizes the new reply.
            c2 = autosave(
                {
                    "cwd": str(self.cwd),
                    "session_id": "llm-keep",
                    "prompt": "now add tests",
                    "last_assistant_message": "Added unit tests for wrist roll.",
                },
                agent="claude",
                store=self.store,
            )
            self.assertEqual(c2.title, "RobotArm_Dashboard: fix 3D wrist joint mapping")
            self.assertIn("Added unit tests for wrist roll", titler.get_capsule_summary(c2))
            self.assertEqual(c2.extra_metadata["title_source"], "llm")
            self.assertEqual(c2.extra_metadata["turns"], 2)
            self.assertIn("Added unit tests", c2.executive_summary)
            # Still not spawned on turn 2.
            self.assertEqual(mock_spawn.call_count, 1)

    def test_hook_returns_fast_with_detached_background_titler(self):
        real_popen = subprocess.Popen
        titler_calls = []

        def fake_popen(cmd, **kwargs):
            if isinstance(cmd, (list, tuple)) and "agent_comms.fleet.titler" in cmd:
                titler_calls.append((cmd, kwargs))
                self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
                self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
                self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)
                self.assertTrue(kwargs.get("start_new_session"))
                self.assertEqual(kwargs.get("env", {}).get("AGENT_COMMS_HELPER"), "1")
                return MagicMock(pid=99999)
            return real_popen(cmd, **kwargs)

        with self._clean_env(), patch.object(config_manager, "config_dir", self.cfg_dir), patch.object(
            config_manager, "get", return_value=None
        ), patch.object(titler.runner, "_which", return_value="/usr/local/bin/agy"), patch.object(
            titler.subprocess, "Popen", side_effect=fake_popen
        ):
            t0 = time.monotonic()
            cap = autosave(
                {
                    "cwd": str(self.cwd),
                    "session_id": "fast-hook",
                    "prompt": "hey can you fix the joint mapping in the robot arm 3d view thanks",
                    "last_assistant_message": "Done fixing joint mapping.",
                },
                agent="claude",
                store=self.store,
            )
            elapsed = time.monotonic() - t0
            self.assertIsNotNone(cap)
            self.assertLess(elapsed, 5.0)
            self.assertEqual(len(titler_calls), 1)

    def test_storage_push_happens_on_every_update_with_same_id(self):
        remote_store = CapsuleStore(base_dir=self.capsules_dir, storage_url="http://127.0.0.1:9999")
        uploaded = []

        def fake_upload(self_provider, capsule):
            uploaded.append((capsule.capsule_id, capsule.extra_metadata.get("turns"), capsule.title))
            return f"storage://http://127.0.0.1:9999/capsules/{capsule.capsule_id}"

        def fake_cfg(k, default=None):
            if k == "auto_sync_storage":
                return True
            if k == "capsule_titler":
                return "off"
            return default

        with self._clean_env(), patch.object(config_manager, "config_dir", self.cfg_dir), patch.object(
            config_manager, "get", side_effect=fake_cfg
        ), patch("agent_comms.capsule.store.StorageServerProvider.upload", new=fake_upload):
            c1 = autosave({"cwd": str(self.cwd), "session_id": "sync-sess", "prompt": "Start work"}, agent="claude", store=remote_store)
            c2 = autosave({"cwd": str(self.cwd), "session_id": "sync-sess", "prompt": "Continue work"}, agent="claude", store=remote_store)

        self.assertEqual(len(uploaded), 2)
        self.assertEqual(uploaded[0][0], c1.capsule_id)
        self.assertEqual(uploaded[1][0], c2.capsule_id)
        self.assertEqual(uploaded[0][0], uploaded[1][0])
        self.assertEqual([u[1] for u in uploaded], [1, 2])

    def test_summary_helper_works_with_or_without_model_summary_field(self):
        class CapsuleWithSummary(ContextCapsule):
            summary: str = ""

        c_plain = _make_capsule("auto-x", "chat-111111111111", "T", autosave_flag=True)
        titler.set_capsule_summary(c_plain, "Plain summary text.")
        self.assertEqual(c_plain.extra_metadata["summary"], "Plain summary text.")
        self.assertEqual(titler.get_capsule_summary(c_plain), "Plain summary text.")

        c_with = CapsuleWithSummary(
            capsule_id="chat-222222222222",
            task_id="auto-x",
            title="T",
            generator=c_plain.generator,
            executive_summary="Exec",
            task_graph=c_plain.task_graph,
        )
        titler.set_capsule_summary(c_with, "Model field summary.")
        self.assertEqual(c_with.summary, "Model field summary.")
        self.assertEqual(c_with.extra_metadata["summary"], "Model field summary.")
        self.assertEqual(titler.get_capsule_summary(c_with), "Model field summary.")

    def test_huge_and_non_utf8_transcript_fast_and_preserves_goal_and_reply(self):
        big_path = self.temp_dir / "huge.jsonl"
        first_line = json.dumps({"role": "user", "content": "Build the orbital thruster telemetry parser"}) + "\n"
        filler_line = json.dumps({"role": "assistant", "content": "x" * 4000}) + "\n"
        last_line = json.dumps({"role": "assistant", "content": "Telemetry parser complete and verified."}) + "\n"
        # Exceed MAX_TRANSCRIPT_BYTES (~5 MB) with non-UTF8 bytes embedded in the middle.
        with open(big_path, "wb") as f:
            f.write(first_line.encode("utf-8"))
            chunk = filler_line.encode("utf-8")
            for _ in range(1300):
                f.write(chunk)
            f.write(b"\xff\xfe\x80invalid-utf8-line\n")
            f.write(last_line.encode("utf-8"))

        t0 = time.monotonic()
        with self._clean_env(), patch.object(config_manager, "config_dir", self.cfg_dir), patch.object(
            config_manager, "get", return_value=None
        ), patch.object(titler, "pick_agent", return_value=None):
            cap = autosave(
                {"cwd": str(self.cwd), "session_id": "huge-sess", "transcript_path": str(big_path)},
                agent="claude",
                store=self.store,
            )
        elapsed = time.monotonic() - t0
        self.assertIsNotNone(cap)
        self.assertLess(elapsed, 2.0)
        self.assertEqual(cap.task_graph.goal, "Build the orbital thruster telemetry parser")
        self.assertEqual(cap.executive_summary, "Telemetry parser complete and verified.")

    def test_corrupt_turns_and_slow_storage_server_do_not_block_or_crash(self):
        (self.cfg_dir / "turns.json").write_text('{"slow-sess": "not-an-int"}', encoding="utf-8")
        remote_store = CapsuleStore(base_dir=self.capsules_dir, storage_url="http://127.0.0.1:9999")

        def hanging_upload(self_provider, capsule):
            time.sleep(10.0)
            return "storage://http://127.0.0.1:9999/capsules/x"

        def fake_cfg(k, default=None):
            if k == "auto_sync_storage":
                return True
            if k == "capsule_titler":
                return "off"
            return default

        with self._clean_env(), patch.object(config_manager, "config_dir", self.cfg_dir), patch.object(
            config_manager, "get", side_effect=fake_cfg
        ), patch.object(autosave_mod, "SAVE_SYNC_TIMEOUT", 0.3), patch(
            "agent_comms.capsule.store.StorageServerProvider.upload", new=hanging_upload
        ):
            t0 = time.monotonic()
            cap = autosave(
                {"cwd": str(self.cwd), "session_id": "slow-sess", "prompt": "Test slow sync"},
                agent="claude",
                store=remote_store,
            )
            elapsed = time.monotonic() - t0

        self.assertIsNotNone(cap)
        self.assertLess(elapsed, 2.0)
        # Local capsule file was still written before the hanging upload timed out.
        self.assertEqual(len(list(self.capsules_dir.glob(f"*_{cap.capsule_id}.json"))), 1)


if __name__ == "__main__":
    unittest.main()
