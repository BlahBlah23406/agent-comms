"""Search compact capsule metadata across the local store and storage fleet."""
import re
import time
from typing import List, Optional

from agent_comms.capsule.cloud.relay import RelayCloudProvider
from agent_comms.capsule.search_metadata import timestamp
from agent_comms.capsule.store import CapsuleStore


def _basename(path):
    return re.split(r"[/\\]", path.rstrip("/\\"))[-1]


def _local_capsules(store):
    for path in store.base_dir.glob("*.json"):
        try:
            capsule = store.load_from_file(path)
            if "capsule_id" in capsule.model_fields_set:
                yield capsule
        except (OSError, ValueError):
            continue


def _records(store):
    for cap in _local_capsules(store):
        yield dict(capsule_id=cap.capsule_id, title=cap.title, summary=cap.summary,
                   created_at=cap.created_at, task_id=cap.task_id, folder=cap.workspace.repo_root,
                   machine=cap.generator.machine_id, source="local", goal=cap.task_graph.goal,
                   executive_summary=cap.executive_summary)
    for record in RelayCloudProvider().list_capsules(all_records=True):
        metadata = record.model_dump(exclude={"provider", "location", "size_bytes"})
        if record.summary == record.executive_summary:
            metadata["summary"] = ""
        yield metadata


def search_capsules(query: str, limit: int = 8, folder: Optional[str] = None,
                    store: Optional[CapsuleStore] = None) -> List[dict]:
    terms = set(re.findall(r"[^\W_]+", query.casefold())) - {
        "a", "an", "the", "of", "to", "in", "on", "and", "for", "is", "it",
    }
    newest = {}
    for record in _records(store or CapsuleStore()):
        cid = record["capsule_id"]
        date = timestamp(record["created_at"])
        if cid not in newest or date > newest[cid][0]:
            newest[cid] = (date, record)

    now = time.time()
    hits = []
    for date, record in newest.values():
        task = record["task_id"]
        name = _basename(record["folder"] or task.removeprefix("auto-"))
        if folder and name.casefold() != _basename(folder).casefold():
            continue
        record["folder"] = name
        body = record.pop("executive_summary")
        goal = record.pop("goal")
        title = record["title"] or task
        summary = record["summary"] or ""
        fields = [(title, 3), (summary, 2), (task + " " + name, 2), (goal + " " + body, 1)]
        score = sum(weight for field, weight in fields for term in terms if term in field.casefold())
        if terms and not score:
            continue
        record.update(title=title, summary=summary or body[:300],
                      score=score + 0.25 / (1 + max(0, now - date) / 86400))
        hits.append((record["score"], date, record))
    hits.sort(key=lambda hit: (hit[0], hit[1], hit[2]["capsule_id"]), reverse=True)
    return [record for _, _, record in hits[:max(0, limit)]]


def read_capsule(capsule_id, store):
    capsule = store.load_by_id(capsule_id, fetch_remote=False)
    if capsule and capsule.capsule_id == capsule_id:
        return capsule.to_briefing_markdown()
    for capsule in _local_capsules(store):
        if capsule.capsule_id == capsule_id:
            return capsule.to_briefing_markdown()
    return RelayCloudProvider().download_briefing(capsule_id)
