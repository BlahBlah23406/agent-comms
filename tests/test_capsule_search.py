import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from agent_comms.capsule.cloud.relay import RelayCloudProvider
from agent_comms.capsule.search import search_capsules
from agent_comms.capsule.server import CapsuleStorageServer
from agent_comms.capsule.store import CapsuleStore
from agent_comms.mcp.server import AgentCommsMCPServer


class CapsuleSearchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = CapsuleStore(Path(folder.name))
        offline = patch("urllib.request.urlopen", side_effect=URLError("offline"))
        self.urlopen = offline.start()
        self.addCleanup(offline.stop)

    def write(self, cid, title, year=2024, **fields):
        data = dict(capsule_id=cid, title=title, created_at=f"{year}-01-01T00:00:00Z",
                    task_id="auto-demo", task_graph={"goal": "diagnostics"}, executive_summary="",
                    generator=dict(agent_name="test", machine_id="node", os_name="test"))
        data.update(fields)
        (self.store.base_dir / f"{cid}.json").write_text(json.dumps(data), encoding="utf8")
        return data

    def test_rank_prefix_age_offline_and_legacy(self):
        self.write("body", "notes", 2026, executive_summary="robot calibration")
        self.write("old", "RobotArm_Dashboard")
        self.write("new", "RobotArm_Dashboard", 2025, summary="Ready to test.")
        (self.store.base_dir / "broken.json").write_text("{")
        hits = search_capsules("the robot", folder="demo", store=self.store)
        self.assertEqual([r["capsule_id"] for r in hits], ["new", "old", "body"])
        self.assertEqual(hits[-1]["summary"], "robot calibration")
        self.assertEqual(hits[0]["machine"], "node")
        self.assertEqual(search_capsules("", 1, store=self.store)[0]["capsule_id"], "body")
        self.assertTrue(self.urlopen.called)

    def test_server_indexes_summary_on_upload_and_reload(self):
        data = self.write("cap", "diagnostics", summary="Calibration complete.")
        server = CapsuleStorageServer(self.store.base_dir / "server")
        server.store_capsule(data)
        self.assertEqual(server.list_capsules(query="calibration")[0]["summary"], data["summary"])
        server.reload_index()
        self.assertEqual(server.list_capsules(query="calibration")[0]["goal"], "diagnostics")

    def test_remote_dedupe_before_ranking(self):
        self.write("dup", "local", 2023)
        rows = [dict(capsule_id="dup", task_id="auto-demo", created_at=f"{year}-01-01",
                     title=title, summary="indexed") for year, title in [(2024, "discard"), (2025, "robot")]]
        urls = ["http://one", "http://two"]
        provider = RelayCloudProvider(storage_url=",".join(urls))
        self.urlopen.side_effect = None
        self.urlopen.return_value.__enter__.return_value.read.side_effect = [
            json.dumps([r]).encode() for r in rows]
        with patch("agent_comms.capsule.search.RelayCloudProvider", return_value=provider):
            hits = search_capsules("", store=self.store)
        self.assertEqual([(r["title"], r["source"]) for r in hits], [("robot", urls[1])])

    def test_mcp_search_and_read(self):
        self.write("test-id", "dashboard", summary="Robot calibration complete.")
        server = AgentCommsMCPServer.__new__(AgentCommsMCPServer)
        server.store = self.store
        def call(name, **arguments):
            return asyncio.run(server.handle_tool_call(name, arguments))
        hits = json.loads(call("search_capsules", query="calibration"))
        self.assertIn(hits[0]["summary"], call("read_capsule", capsule_id=hits[0]["capsule_id"]))
        with patch.object(RelayCloudProvider, "download_briefing", return_value="remote briefing"):
            self.assertEqual(call("read_capsule", capsule_id="remote"), "remote briefing")


class TestServerKeepsUnknownFields(unittest.TestCase):
    def test_store_capsule_keeps_fields_the_server_does_not_know(self):
        import json
        import tempfile
        from pathlib import Path
        from agent_comms.capsule.server import CapsuleStorageServer
        from agent_comms.models.capsule import AgentMetadata, ContextCapsule, TaskGraph

        cap = ContextCapsule(task_id="t", title="T", executive_summary="e",
                             generator=AgentMetadata(agent_name="a", machine_id="m", os_name="Darwin"), task_graph=TaskGraph(goal="g"))
        data = json.loads(cap.model_dump_json())
        data["field_from_newer_version"] = "kept"
        with tempfile.TemporaryDirectory() as tmp:
            CapsuleStorageServer(storage_dir=Path(tmp)).store_capsule(data)
            saved = json.loads(next(Path(tmp).glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(saved["field_from_newer_version"], "kept")
