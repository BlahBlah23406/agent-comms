import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_comms.capsule.store import CapsuleStore
from agent_comms.config import config_manager
from agent_comms.fleet import titler
from agent_comms.models.capsule import AgentMetadata, ContextCapsule, TaskGraph


def _sample_capsule(capsule_id: str = "chat-a1b2c3d4e5f6") -> ContextCapsule:
    return ContextCapsule(
        capsule_id=capsule_id,
        task_id="auto-RobotArm_Dashboard",
        title="RobotArm_Dashboard: fix the joint mapping in the robot arm 3d view",
        generator=AgentMetadata(
            agent_name="claude",
            machine_id="triskelion",
            os_name="Darwin",
            session_id="sess-1",
        ),
        executive_summary="Updated joint_map.ts to invert wrist roll.",
        task_graph=TaskGraph(goal="Fix joint mapping"),
        extra_metadata={
            "autosave": True,
            "turns": 1,
            "title_source": "heuristic",
            "summary": "Goal: fix the joint mapping in the robot arm 3d view.",
        },
    )


class TestTitler(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_heuristic_title_quality(self):
        t1 = titler.heuristic_title(
            "RobotArm_Dashboard",
            ["hey can you fix the joint mapping in the robot arm 3d view thanks"],
        )
        self.assertTrue(t1.startswith("RobotArm_Dashboard: "))
        self.assertLessEqual(len(t1), 70)
        self.assertNotIn("hey", t1.lower())
        self.assertNotIn("can you", t1.lower())
        self.assertNotIn("thanks", t1.lower())
        self.assertIn("joint mapping", t1.lower())
        self.assertIn("3d view", t1.lower())

        t2 = titler.heuristic_title(
            "api-server",
            ["Hi Claude, could you please help me add OAuth2 PKCE login to FastAPI? Thank you so much!"],
        )
        self.assertTrue(t2.startswith("api-server: "))
        self.assertLessEqual(len(t2), 70)
        self.assertIn("OAuth2 PKCE", t2)
        self.assertNotIn("thank you", t2.lower())

        # Skips trivial opener like "continue" or "hey!" and uses next substantive message.
        t3 = titler.heuristic_title(
            "worker",
            ["continue", "Hey!", "Debug flaky Redis lock timeout in tests/test_lock.py"],
        )
        self.assertEqual(t3, "worker: Debug flaky Redis lock timeout in tests/test_lock.py")

        # Long message truncated cleanly at word boundary <= 70 chars.
        t4 = titler.heuristic_title(
            "my_project",
            [
                "Please refactor the asynchronous websocket reconnection backoff loop so that transient "
                "disconnects never hammer the relay server with rapid retry storms"
            ],
        )
        self.assertLessEqual(len(t4), 70)
        self.assertTrue(t4.startswith("my_project: refactor"))

        # Does not double-prefix if topic already starts with folder name.
        t5 = titler.heuristic_title("RobotArm_Dashboard", ["RobotArm_Dashboard: calibrate servo zero offsets"])
        self.assertEqual(t5, "RobotArm_Dashboard: calibrate servo zero offsets")

    def test_heuristic_summary_quality(self):
        s = titler.heuristic_summary(
            first_request="Hey can you fix the joint mapping in the robot arm 3D view thanks",
            latest_request="Also clamp elbow pitch to 135 degrees",
            last_reply="Updated joint_map.ts with inverted wrist roll and elbow pitch clamping. All unit tests pass.",
            folder_name="RobotArm_Dashboard",
        )
        self.assertLessEqual(len(s), 400)
        self.assertIn("joint mapping", s.lower())
        self.assertIn("elbow pitch", s.lower())
        self.assertIn("joint_map.ts", s)

        # Identical or trivial latest request is not duplicated.
        s_same = titler.heuristic_summary(
            first_request="Fix joint mapping",
            latest_request="continue",
            last_reply="Done fixing joint mapping.",
        )
        self.assertNotIn("Latest request:", s_same)
        self.assertLessEqual(len(s_same), 400)

    def test_cadence_sequence(self):
        # Expected cadence: 1, 3, 8, 18, 28, 38, ...
        fired = []
        last = None
        for turn in range(1, 41):
            if titler.should_title(turn, last):
                fired.append(turn)
                last = turn
        self.assertEqual(fired, [1, 3, 8, 18, 28, 38])

    def test_pick_agent_order_and_config(self):
        with patch.object(config_manager, "get", return_value="auto"):
            with patch.object(titler.runner, "_which", side_effect=lambda n: f"/bin/{n}" if n in ("agy", "codex", "claude") else None):
                self.assertEqual(titler.pick_agent(), "agy")
            with patch.object(titler.runner, "_which", side_effect=lambda n: f"/bin/{n}" if n in ("codex", "claude") else None):
                self.assertEqual(titler.pick_agent(), "codex")
            with patch.object(titler.runner, "_which", side_effect=lambda n: f"/bin/{n}" if n == "claude" else None):
                self.assertEqual(titler.pick_agent(), "claude")
            with patch.object(titler.runner, "_which", return_value=None):
                self.assertIsNone(titler.pick_agent())

        with patch.object(config_manager, "get", return_value="off"), patch.object(
            titler.runner, "_which", return_value="/bin/agy"
        ):
            self.assertIsNone(titler.pick_agent())

        with patch.object(config_manager, "get", return_value="claude"), patch.object(
            titler.runner, "_which", side_effect=lambda n: f"/bin/{n}" if n in ("agy", "claude") else None
        ):
            self.assertEqual(titler.pick_agent(), "claude")

    def test_build_titler_command_uses_light_model_and_readonly_flags(self):
        with patch.object(titler.runner, "_which", side_effect=lambda n: f"/usr/bin/{n}"):
            agy_cmd = titler.build_titler_command("agy", "hello", model="gemini-4-hydrogen-medium", timeout=90)
            self.assertEqual(agy_cmd[0], "/usr/bin/agy")
            self.assertIn("--model", agy_cmd)
            self.assertIn("gemini-4-hydrogen-medium", agy_cmd)
            self.assertIn("--disable-slash-commands", agy_cmd)
            self.assertEqual(agy_cmd[-2:], ["-p", "hello"])

            codex_cmd = titler.build_titler_command("codex", "hello", model="gpt-6-luna", timeout=90)
            self.assertEqual(codex_cmd[:3], ["/usr/bin/codex", "-m", "gpt-6-luna"])
            self.assertIn("read-only", codex_cmd)
            self.assertIn("--skip-git-repo-check", codex_cmd)

            claude_cmd = titler.build_titler_command("claude", "hello", model="haiku", timeout=90)
            self.assertEqual(claude_cmd[:3], ["/usr/bin/claude", "--model", "haiku"])
            self.assertIn("--tools", claude_cmd)
            self.assertIn("--no-session-persistence", claude_cmd)

    def test_build_prompt_respects_6000_char_budget(self):
        huge_users = [f"User message {i}: " + ("x" * 2000) for i in range(10)]
        huge_reply = "Reply detail: " + ("y" * 5000)
        prompt = titler.build_prompt("RobotArm_Dashboard", huge_users, huge_reply)
        self.assertLessEqual(len(prompt), 6000)
        self.assertIn("RobotArm_Dashboard", prompt)
        self.assertIn("User message 0", prompt)
        self.assertIn("User message 9", prompt)

    def test_parse_titler_response_robustness(self):
        # 1. Clean JSON
        res = titler.parse_titler_response(
            '{"title": "RobotArm_Dashboard: fix 3D wrist joint mapping", '
            '"summary": "Fixed the inverted wrist roll axis in joint_map.ts. Verified kinematics tests pass."}'
        )
        self.assertEqual(
            res,
            (
                "RobotArm_Dashboard: fix 3D wrist joint mapping",
                "Fixed the inverted wrist roll axis in joint_map.ts. Verified kinematics tests pass.",
            ),
        )

        # 2. Markdown code fence + preamble/postamble
        fenced = (
            "Here is the summary:\n"
            "```json\n"
            '{"title": "2026-12-01: \\"RobotArm_Dashboard: wrist joint fix\\"", '
            '"summary": "Investigated and fixed inverted wrist roll mapping. Tests now pass."}\n'
            "```\n"
            "tokens used\n321"
        )
        res2 = titler.parse_titler_response(fenced)
        self.assertIsNotNone(res2)
        self.assertEqual(res2[0], "RobotArm_Dashboard: wrist joint fix")
        self.assertNotIn("2026-12-01", res2[0])

        # 3. Multiple JSON blocks (e.g. echoed placeholder then real answer) -> picks last valid
        multi = (
            'Prompt example: {"title": "...", "summary": "..."}\n'
            'Final: {"title": "agent-comms: per-conversation autosave", '
            '"summary": "Switched autosave to one capsule per chat with detached LLM titling. All tests pass."}'
        )
        res3 = titler.parse_titler_response(multi)
        self.assertEqual(res3[0], "agent-comms: per-conversation autosave")

        # 4. Slightly long title trimmed to <= 70 chars
        long_title_json = json.dumps({
            "title": "RobotArm_Dashboard: fix joint mapping and clamp elbow pitch limits in 3D arm viewer",
            "summary": "Fixed wrist roll and elbow pitch limits. Verified unit tests pass.",
        })
        res4 = titler.parse_titler_response(long_title_json)
        self.assertIsNotNone(res4)
        self.assertLessEqual(len(res4[0]), 70)

        # 5. Junk / failures return None
        for junk in (
            "",
            "not json at all",
            '{"title": "ok"}',
            '{"title": "Sorry, I cannot help with that", "summary": "I am unable to access files."}',
            '{"title": "Usage limit reached", "summary": "Please try again later."}',
            '{"title": "...", "summary": "..."}',
            '{"title": "a", "summary": "short"}',
        ):
            with self.subTest(junk=junk):
                self.assertIsNone(titler.parse_titler_response(junk))

    def test_call_llm_titler_sets_helper_env_tempdir_and_retries_rejected_model(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            self.assertEqual(kwargs["env"].get("AGENT_COMMS_HELPER"), "1")
            self.assertEqual(kwargs["timeout"], 90)
            self.assertTrue(Path(kwargs["cwd"]).is_dir())
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="Error: model 'gemini-4-hydrogen-medium' not found"
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='{"title": "RobotArm_Dashboard: fix 3D joint mapping", "summary": "Fixed wrist axis mapping in joint_map.ts. Unit tests pass."}',
                stderr="",
            )

        with patch.object(
            config_manager, "get", side_effect=lambda k, d=None: "auto" if k == "capsule_titler" else d
        ), patch.object(
            titler.runner, "_which", side_effect=lambda n: "/bin/agy" if n == "agy" else None
        ), patch.object(titler.subprocess, "run", side_effect=fake_run):
            out = titler.call_llm_titler("RobotArm_Dashboard", ["fix joint map"], "Done.")

        self.assertEqual(len(calls), 2)
        self.assertIn("--model", calls[0][0])
        self.assertNotIn("--model", calls[1][0])
        self.assertEqual(out[0], "RobotArm_Dashboard: fix 3D joint mapping")
        self.assertEqual(out[2], "agy")
        self.assertIsNone(out[3])

    def test_run_titler_job_updates_capsule_and_respects_lock_and_failures(self):
        store = CapsuleStore(base_dir=self.temp_dir / "capsules")
        cap = _sample_capsule()
        saved_path = store.save(cap, push_remote=False)

        job = {
            "capsule_path": str(saved_path),
            "capsule_id": cap.capsule_id,
            "task_id": cap.task_id,
            "store_dir": str(store.base_dir),
            "storage_url": None,
            "folder_name": "RobotArm_Dashboard",
            "user_messages": ["hey can you fix the joint mapping in the robot arm 3d view thanks"],
            "last_reply": cap.executive_summary,
            "turn": 1,
            "push_remote": False,
        }

        # 1. Lock busy -> skips without calling LLM!
        lock_path = store.base_dir / f".{cap.capsule_id}.titler.lock"
        lock_path.write_text("12345\n", encoding="utf-8")
        with patch.object(titler, "call_llm_titler") as mock_llm:
            self.assertFalse(titler.run_titler_job(job))
            mock_llm.assert_not_called()

        # 2. Stale lock (>180s) -> recovered, LLM runs, updates capsule cleanly!
        old_time = time.time() - 300
        os.utime(lock_path, (old_time, old_time))
        with patch.object(
            titler,
            "call_llm_titler",
            return_value=(
                "RobotArm_Dashboard: fix 3D wrist joint mapping",
                "Fixed inverted wrist roll axis in joint_map.ts. Kinematics tests now pass.",
                "agy",
                "gemini-4-hydrogen-medium",
            ),
        ):
            self.assertTrue(titler.run_titler_job(job))

        # Lock cleaned up after completion.
        self.assertFalse(lock_path.exists())
        reloaded = store.load_from_file(saved_path)
        self.assertEqual(reloaded.title, "RobotArm_Dashboard: fix 3D wrist joint mapping")
        self.assertEqual(
            titler.get_capsule_summary(reloaded),
            "Fixed inverted wrist roll axis in joint_map.ts. Kinematics tests now pass.",
        )
        self.assertEqual(reloaded.extra_metadata["title_source"], "llm")
        self.assertEqual(reloaded.extra_metadata["llm_titled_turn"], 1)
        self.assertEqual(reloaded.extra_metadata["llm_titler_agent"], "agy")
        # Companion markdown was updated too.
        md_text = saved_path.with_suffix(".md").read_text(encoding="utf-8")
        self.assertIn("RobotArm_Dashboard: fix 3D wrist joint mapping", md_text)

        # 3. If LLM fails / returns None, existing title & summary stay untouched.
        with patch.object(titler, "call_llm_titler", return_value=None):
            self.assertFalse(titler.run_titler_job({**job, "turn": 3}))
        reloaded2 = store.load_from_file(saved_path)
        self.assertEqual(reloaded2.title, "RobotArm_Dashboard: fix 3D wrist joint mapping")
        self.assertEqual(reloaded2.extra_metadata["llm_titled_turn"], 1)

        # A detached job for an older reply must preserve the newer summary.
        reloaded2.executive_summary = "All wrist-roll tests passed."
        titler.set_capsule_summary(reloaded2, "Wrist-roll verification finished.")
        store.save(reloaded2, push_remote=False)
        with patch.object(titler, "call_llm_titler", return_value=("Updated joint mapping", "Old reply.", "agy", None)):
            self.assertTrue(titler.run_titler_job(job))
        self.assertEqual(titler.get_capsule_summary(store.load_from_file(saved_path)), "Wrist-roll verification finished.")

    def test_spawn_titler_skips_when_off(self):
        cfg_dir = self.temp_dir / "cfg"
        cfg_dir.mkdir()
        with patch.object(config_manager, "config_dir", cfg_dir), patch.object(
            config_manager, "get", return_value="off"
        ), patch.object(titler.subprocess, "Popen") as mock_popen:
            proc = titler.spawn_titler(
                capsule_path=self.temp_dir / "c.json",
                capsule_id="chat-1234567890ab",
                task_id="auto-test",
                store_dir=self.temp_dir,
                storage_url=None,
                folder_name="test",
                user_messages=["hi"],
                last_reply="ok",
                turn=1,
            )
            self.assertIsNone(proc)
            mock_popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestTitlerLoginGuard(unittest.TestCase):
    def test_skips_clis_not_set_up_in_this_home(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from agent_comms.fleet import titler
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)), \
                patch.object(titler.runner, "_which", return_value="/bin/true"):
            self.assertIsNone(titler.pick_agent("auto"))
            self.assertIsNone(titler.pick_agent("agy"))
            (Path(home) / ".codex").mkdir()
            (Path(home) / ".codex" / "auth.json").write_text("{}")
            self.assertEqual(titler.pick_agent("auto"), "codex")
