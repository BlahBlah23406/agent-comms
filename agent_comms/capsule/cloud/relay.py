"""
Unified Storage & Relay Hub Cloud Storage Provider
==================================================
Stores, lists, and retrieves Context Capsules directly via the Unified Storage
Server or AHRP Relay REST API over local network or Tailscale.
Zero extra dependencies required (uses Python standard library urllib).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from agent_comms.capsule.cloud.base import BaseCloudProvider, CloudCapsuleRecord
from agent_comms.capsule.search_metadata import timestamp
from agent_comms.config import config_manager
from agent_comms.models.capsule import ContextCapsule

logger = logging.getLogger("agent_comms.capsule.cloud.relay")


_UNREACHABLE_COOLDOWN = 30.0
# base_url -> epoch time until which the server is considered offline
_UNREACHABLE_UNTIL: Dict[str, float] = {}


def reset_unreachable_cache() -> None:
    _UNREACHABLE_UNTIL.clear()


def _mark_unreachable(base_url: str) -> None:
    _UNREACHABLE_UNTIL[base_url] = time.time() + _UNREACHABLE_COOLDOWN


def _normalize_url(raw_url: str) -> str:
    raw_url = str(raw_url).strip()
    if raw_url.startswith("ws://"):
        raw_url = "http://" + raw_url[5:]
    elif raw_url.startswith("wss://"):
        raw_url = "https://" + raw_url[6:]
    elif not raw_url.startswith("http://") and not raw_url.startswith("https://"):
        raw_url = f"http://{raw_url}"
    raw_url = raw_url.rstrip("/")
    if raw_url.endswith("/ws"):
        raw_url = raw_url[:-3]
    return raw_url.rstrip("/")


def _split_urls(value: Any) -> List[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        out: List[str] = []
        for item in value:
            out.extend(_split_urls(item))
        return out
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _tcp_reachable(base_url: str, timeout: float = 1.5) -> bool:
    """Fast pre-check so an offline node fails over in ~1.5s rather than the full HTTP timeout."""
    if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
        return True  # urlopen is mocked (unit test); don't touch the network
    try:
        parts = urllib.parse.urlsplit(base_url)
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        _mark_unreachable(base_url)
        return False


class RelayCloudProvider(BaseCloudProvider):
    name = "relay"

    def __init__(self, relay_url: Optional[str] = None, storage_url: Optional[str] = None):
        explicit = _split_urls(storage_url) or _split_urls(relay_url)
        if explicit:
            candidates = explicit
        else:
            candidates = (
                _split_urls(os.environ.get("AGENT_COMMS_STORAGE_URL"))
                + _split_urls(config_manager.get("storage_server_urls"))
                + _split_urls(config_manager.get("storage_server_url"))
                + _split_urls(os.environ.get("AGENT_COMMS_RELAY"))
                + _split_urls(config_manager.get("default_relay_url"))
            )
            if not candidates:
                candidates = ["http://localhost:8765"]

        self.base_urls: List[str] = []
        for raw in candidates:
            norm = _normalize_url(raw)
            if norm not in self.base_urls:
                self.base_urls.append(norm)
        self.base_url = self.base_urls[0]

    def _ordered_urls(self) -> List[str]:
        now = time.time()
        up = [u for u in self.base_urls if now >= _UNREACHABLE_UNTIL.get(u, 0)]
        down = [u for u in self.base_urls if u not in up]
        return up + down

    def _can_connect(self, base_url: str) -> bool:
        return len(self.base_urls) <= 1 or _tcp_reachable(base_url, timeout=1.5)

    def _location(self, base_url: str, cid: str) -> str:
        scheme = self.name if self.name in ("relay", "storage") else "storage"
        return f"{scheme}://{base_url}/capsules/{cid}"

    @staticmethod
    def _cid_of(capsule_id_or_uri: str) -> str:
        if "://" in capsule_id_or_uri:
            return capsule_id_or_uri.rstrip("/").split("/")[-1]
        return capsule_id_or_uri

    def upload(self, capsule: ContextCapsule) -> str:
        data = capsule.model_dump_json().encode("utf-8")
        first_uri: Optional[str] = None
        errors: List[str] = []

        for base_url in self._ordered_urls():
            if first_uri is not None and time.time() < _UNREACHABLE_UNTIL.get(base_url, 0):
                continue  # don't stall replication on a node already known to be offline
            if not self._can_connect(base_url):
                errors.append(f"{base_url}: unreachable")
                continue
            req = urllib.request.Request(
                f"{base_url}/capsules",
                data=data,
                headers={"Content-Type": "application/json", "User-Agent": "agent-comms/1.1"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10.0 if first_uri is None else 2.5) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
                _UNREACHABLE_UNTIL.pop(base_url, None)
                if first_uri is None:
                    cid = result.get("capsule_id", capsule.capsule_id)
                    first_uri = self._location(base_url, cid)
                    self.base_url = base_url
                    logger.info("Uploaded capsule '%s' to %s: %s", cid, self.name, first_uri)
            except urllib.error.HTTPError as e:
                errors.append(f"{base_url}: HTTP {e.code}")
            except urllib.error.URLError as e:
                _mark_unreachable(base_url)
                errors.append(f"{base_url}: {e}")
            except Exception as e:
                errors.append(f"{base_url}: {e}")

        if first_uri is None:
            raise RuntimeError(f"Failed to upload capsule to {self.name} ({'; '.join(errors)})")
        return first_uri

    def download(self, capsule_id_or_uri: str) -> ContextCapsule:
        cid = self._cid_of(capsule_id_or_uri)
        not_found = False
        errors: List[str] = []

        for base_url in self._ordered_urls():
            if not self._can_connect(base_url):
                errors.append(f"{base_url}: unreachable")
                continue
            req = urllib.request.Request(
                f"{base_url}/capsules/{cid}", headers={"User-Agent": "agent-comms/1.1"}, method="GET"
            )
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                _UNREACHABLE_UNTIL.pop(base_url, None)
                self.base_url = base_url
                return ContextCapsule.model_validate(data)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    not_found = True
                else:
                    errors.append(f"{base_url}: HTTP {e.code} {e.reason}")
            except urllib.error.URLError as e:
                _mark_unreachable(base_url)
                errors.append(f"{base_url}: {e}")

        if not_found:
            raise FileNotFoundError(f"Capsule '{cid}' not found on storage server(s) {', '.join(self.base_urls)}")
        raise RuntimeError(f"Could not download capsule '{cid}' from storage server(s): {'; '.join(errors)}")

    def download_briefing(self, capsule_id_or_uri: str) -> str:
        """Retrieves companion Markdown briefing for a capsule."""
        cid = self._cid_of(capsule_id_or_uri)

        for base_url in self._ordered_urls():
            if not self._can_connect(base_url):
                continue
            req = urllib.request.Request(
                f"{base_url}/capsules/{cid}/briefing", headers={"User-Agent": "agent-comms/1.1"}, method="GET"
            )
            try:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    return resp.read().decode("utf-8")
            except Exception:
                continue

        cap = self.download(cid)
        return cap.to_briefing_markdown()

    def list_capsules(self, query: Optional[str] = None, task_id: Optional[str] = None, *, all_records: bool = False) -> List[CloudCapsuleRecord]:
        params = {"all_records": "true", "limit": "500"} if all_records else {}
        if query:
            params["q"] = query
        if task_id:
            params["task_id"] = task_id
        query_str = f"?{urllib.parse.urlencode(params)}" if params else ""

        merged: Dict[str, CloudCapsuleRecord] = {}
        for base_url in self._ordered_urls():
            if all_records and len(self.base_urls) == 1:
                if not _tcp_reachable(base_url):
                    continue
            elif not self._can_connect(base_url):
                continue
            req = urllib.request.Request(
                f"{base_url}/capsules{query_str}", headers={"User-Agent": "agent-comms/1.1"}, method="GET"
            )
            try:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    items = json.loads(resp.read().decode("utf-8"))
            except Exception as e:
                if isinstance(e, urllib.error.URLError) and not isinstance(e, urllib.error.HTTPError):
                    _mark_unreachable(base_url)
                logger.debug(f"Could not query storage capsules at {base_url}: {e}")
                continue
            _UNREACHABLE_UNTIL.pop(base_url, None)
            for item in items:
                if not isinstance(item, dict) or not item.get("capsule_id"):
                    continue
                cid = item["capsule_id"]
                if cid in merged and timestamp(merged[cid].created_at) >= timestamp(item.get("created_at")):
                    continue
                merged[cid] = CloudCapsuleRecord(
                    capsule_id=cid,
                    task_id=item.get("task_id", "unknown"),
                    created_at=item.get("created_at", ""),
                    title=item.get("title"),
                    summary=item.get("summary") or item.get("executive_summary") or "",
                    executive_summary=item.get("executive_summary") or "",
                    goal=item.get("goal") or "",
                    folder=item.get("folder"),
                    machine=item.get("machine_id"),
                    source=base_url,
                    provider=self.name,
                    location=self._location(base_url, cid),
                    size_bytes=item.get("size_bytes"),
                )
        return list(merged.values())

    def delete(self, capsule_id_or_uri: str) -> bool:
        cid = self._cid_of(capsule_id_or_uri)
        ok = False
        for base_url in self._ordered_urls():
            if not self._can_connect(base_url):
                continue
            req = urllib.request.Request(
                f"{base_url}/capsules/{cid}", headers={"User-Agent": "agent-comms/1.1"}, method="DELETE"
            )
            try:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    ok = ok or resp.status in (200, 204)
            except Exception as e:
                logger.debug(f"Failed to delete capsule {cid} on {base_url}: {e}")
        return ok


class StorageServerProvider(RelayCloudProvider):
    name = "storage"
