"""Isolate both Path.home()-based stores and the already-loaded configuration."""
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from agent_comms.config import config_manager


@contextmanager
def capsule_sandbox(home: Path):
    config_dir = home / ".agent-comms"
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {
            "HOME": str(home), "USERPROFILE": str(home),
            "AGENT_COMMS_AUTO_SYNC": "false", "AGENT_COMMS_STORAGE_URL": "",
            "AGENT_COMMS_RELAY_URL": "", "AGENT_COMMS_RELAY": "",
            "AGENT_COMMS_CLOUD_PROVIDER": "",
        }))
        stack.enter_context(patch.object(config_manager, "config_dir", config_dir))
        stack.enter_context(patch.object(config_manager, "_data", {}))
        config_manager.load()
        yield config_manager
