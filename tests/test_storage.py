"""
Unit & Integration Tests for Unified Capsule Storage Server
===========================================================
Tests CapsuleStorageServer, REST API endpoints, StorageServerProvider,
and CapsuleStore fleet-wide synchronization.
"""

import json
import os
import shutil
import threading
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from fastapi.testclient import TestClient

from agent_comms.capsule.server import CapsuleStorageServer, create_storage_app
from agent_comms.capsule.cloud.relay import StorageServerProvider, reset_unreachable_cache
from agent_comms.capsule.store import CapsuleStore
from agent_comms.models.capsule import (
    AgentMetadata,
    ContextCapsule,
    EpistemicLearning,
    LearningCategory,
    TaskGraph,
    TaskStep,
    StepStatus,
    WorkspacePatch,
)


def create_sample_capsule(task_id: str = "TASK-STORAGE-1", title: str = "Test Storage Capsule") -> ContextCapsule:
    return ContextCapsule(
        capsule_id=f"cap-{task_id.lower()}",
        task_id=task_id,
        title=title,
        executive_summary="Verified unified storage architecture.",
        task_graph=TaskGraph(
            goal="Test persistent disk storage server",
            next_action="Verify retrieval and briefings",
            steps=[TaskStep(id="s1", description="Store capsule", status=StepStatus.COMPLETED)],
        ),
        epistemic_learnings=[
            EpistemicLearning(
                category=LearningCategory.FINDING,
                summary="Storage server correctly persists JSON and MD",
            )
        ],
        workspace=WorkspacePatch(
            git_diff="diff --git a/test.txt b/test.txt\n+hello world",
            modified_files=["test.txt"],
        ),
        generator=AgentMetadata(
            agent_name="StorageTester",
            machine_id="test-node",
            os_name="Linux",
        ),
    )


class TestCapsuleStorageServer(unittest.TestCase):

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="agent_comms_test_storage_")).resolve()
        self.server = CapsuleStorageServer(storage_dir=self.temp_dir)

    def tearDown(self):
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_store_and_retrieve_capsule(self):
        cap = create_sample_capsule()
        rec = self.server.store_capsule(cap.model_dump())

        self.assertEqual(rec["capsule_id"], cap.capsule_id)
        self.assertEqual(rec["task_id"], cap.task_id)

        # Retrieve JSON
        loaded = self.server.get_capsule(cap.capsule_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["task_id"], cap.task_id)

        # Retrieve Markdown briefing
        briefing = self.server.get_briefing(cap.capsule_id)
        self.assertIsNotNone(briefing)
        self.assertIn("Verified unified storage architecture", briefing)

    def test_list_and_search_capsules(self):
        cap1 = create_sample_capsule("TASK-ALPHA", "Alpha Feature")
        cap2 = create_sample_capsule("TASK-BETA", "Beta Refactoring")

        self.server.store_capsule(cap1.model_dump())
        self.server.store_capsule(cap2.model_dump())

        all_caps = self.server.list_capsules()
        self.assertEqual(len(all_caps), 2)

        # Filter by query
        filtered = self.server.list_capsules(query="refactoring")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["task_id"], "TASK-BETA")

    def test_delete_capsule(self):
        cap = create_sample_capsule("TASK-DEL", "To Delete")
        self.server.store_capsule(cap.model_dump())

        self.assertIsNotNone(self.server.get_capsule(cap.capsule_id))
        deleted = self.server.delete_capsule(cap.capsule_id)
        self.assertTrue(deleted)
        self.assertIsNone(self.server.get_capsule(cap.capsule_id))

    def test_reload_index(self):
        cap = create_sample_capsule("TASK-RELOAD", "Reload Test")
        self.server.store_capsule(cap.model_dump())

        # Create a new server instance pointing to same directory
        new_server = CapsuleStorageServer(storage_dir=self.temp_dir)
        self.assertEqual(len(new_server._index), 1)
        self.assertIsNotNone(new_server.get_capsule(cap.capsule_id))


    def test_detects_file_written_after_startup(self):
        cap = create_sample_capsule("TASK-LATE", "Written Directly")
        self.assertEqual(self.server.list_capsules(), [])
        (self.temp_dir / f"{cap.task_id}_{cap.capsule_id}.json").write_text(
            cap.model_dump_json(indent=2), encoding="utf-8"
        )
        self.assertEqual([r["capsule_id"] for r in self.server.list_capsules()], [cap.capsule_id])
        self.assertIsNotNone(self.server.get_capsule(cap.capsule_id))
        (self.temp_dir / f"{cap.task_id}_{cap.capsule_id}.json").unlink()
        self.assertEqual(self.server.list_capsules(), [])
        self.assertEqual(self.server.get_status()["total_capsules"], 0)


class _LiveServer:
    def __init__(self, storage_dir: Path):
        import uvicorn

        app = create_storage_app(storage_server=CapsuleStorageServer(storage_dir=storage_dir))
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> int:
        import time

        self.thread.start()
        for _ in range(100):
            if self.server.started and self.server.servers and self.server.servers[0].sockets:
                return self.server.servers[0].sockets[0].getsockname()[1]
            time.sleep(0.05)
        raise RuntimeError("live storage server did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)


class TestMultiServerFailover(unittest.TestCase):

    def setUp(self):
        reset_unreachable_cache()
        self.temp_dir = Path(tempfile.mkdtemp(prefix="agent_comms_test_failover_")).resolve()
        self.live = _LiveServer(self.temp_dir / "srv")
        port = self.live.start()
        self.provider = StorageServerProvider(storage_url=f"http://127.0.0.1:1,http://127.0.0.1:{port}")
        self.live_url = f"http://127.0.0.1:{port}"

    def tearDown(self):
        self.live.stop()
        reset_unreachable_cache()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_failover_upload_download_list(self):
        cap = create_sample_capsule("TASK-FAILOVER", "Failover")
        uri = self.provider.upload(cap)
        self.assertIn(self.live_url, uri)
        self.assertEqual(self.provider.download(cap.capsule_id).capsule_id, cap.capsule_id)
        self.assertEqual([r.capsule_id for r in self.provider.list_capsules()], [cap.capsule_id])
        with self.assertRaises(FileNotFoundError):
            self.provider.download("does-not-exist")

    def test_all_down_raises(self):
        reset_unreachable_cache()
        p = StorageServerProvider(storage_url="http://127.0.0.1:1,http://127.0.0.1:2")
        with self.assertRaises(RuntimeError):
            p.upload(create_sample_capsule())


class TestPendingSync(unittest.TestCase):

    def setUp(self):
        reset_unreachable_cache()
        self.temp_dir = Path(tempfile.mkdtemp(prefix="agent_comms_test_pending_")).resolve()
        self.live = _LiveServer(self.temp_dir / "srv")
        port = self.live.start()
        self.store = CapsuleStore(base_dir=self.temp_dir / "capsules", storage_url=f"http://127.0.0.1:{port}")

    def tearDown(self):
        self.live.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _save_in_sandbox(self, cap):
        with mock.patch.dict(os.environ, {"CODEX_SANDBOX_NETWORK_DISABLED": "1"}):
            self.store.save(cap, push_remote=True)

    def test_sandbox_queues_then_flush_uploads(self):
        cap = create_sample_capsule("TASK-PEND", "Pending")
        self._save_in_sandbox(cap)
        self.assertEqual(self.store._get_pending_sync(), [cap.capsule_id])
        self.assertTrue(self.store.pending_sync_file.exists())
        self.assertEqual(self.store.list_storage_capsules(), [])

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_SANDBOX_NETWORK_DISABLED", None)
            os.environ.pop("CODEX_SANDBOX", None)
            self.assertEqual(self.store.flush_pending_sync(), [cap.capsule_id])
        self.assertFalse(self.store.pending_sync_file.exists())
        self.assertEqual([r.capsule_id for r in self.store.list_storage_capsules()], [cap.capsule_id])

    def test_list_capsules_flushes_pending(self):
        cap = create_sample_capsule("TASK-PEND2", "Pending 2")
        self._save_in_sandbox(cap)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_SANDBOX_NETWORK_DISABLED", None)
            os.environ.pop("CODEX_SANDBOX", None)
            self.store.list_capsules(include_remote=True)
        self.assertEqual(self.store._get_pending_sync(), [])
        self.assertEqual([r.capsule_id for r in self.store.list_storage_capsules()], [cap.capsule_id])


class TestStorageRESTAPI(unittest.TestCase):

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="agent_comms_test_api_")).resolve()
        self.server = CapsuleStorageServer(storage_dir=self.temp_dir)
        self.app = create_storage_app(storage_server=self.server)
        self.client = TestClient(self.app)

    def tearDown(self):
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_api_health(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "healthy")

    def test_api_upload_and_download(self):
        cap = create_sample_capsule("TASK-API-1", "REST API Capsule")
        upload_resp = self.client.post("/capsules", json=cap.model_dump())
        self.assertEqual(upload_resp.status_code, 200)
        up_data = upload_resp.json()
        self.assertEqual(up_data["status"], "stored")

        # Download JSON
        get_resp = self.client.get(f"/capsules/{cap.capsule_id}")
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.json()["capsule_id"], cap.capsule_id)

        # Download Briefing
        briefing_resp = self.client.get(f"/capsules/{cap.capsule_id}/briefing")
        self.assertEqual(briefing_resp.status_code, 200)
        self.assertIn("Context Capsule Handover", briefing_resp.text)

        # List
        list_resp = self.client.get("/capsules")
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(len(list_resp.json()), 1)

        # Delete
        del_resp = self.client.delete(f"/capsules/{cap.capsule_id}")
        self.assertEqual(del_resp.status_code, 200)

        # 404 after delete
        self.assertEqual(self.client.get(f"/capsules/{cap.capsule_id}").status_code, 404)
