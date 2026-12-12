"""Inspect, add, edit and delete Jarvis's long-term memories.

Works on the same JSONL file the automatic memory extractor writes
(~/.openjarvis/memory_facts.jsonl), under the store's own locks, so facts the
user states explicitly ("remember that...") and auto-extracted ones live in
one searchable place. Each fact may carry a category: preference, project,
task, decision, app, workflow, person, other.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict
from typing import List, Optional

from openjarvis.memory.store import (
    TRUST_TRUSTED,
    Fact,
    LocalFactStore,
    _cross_process_lock,
)

CATEGORIES = ("preference", "project", "task", "decision", "app", "workflow", "person", "other")


def _store() -> LocalFactStore:
    return LocalFactStore()


def _category(f: Fact) -> str:
    m = re.match(r"^\[(\w+)\]\s*", f.source or "")
    return m.group(1) if m else "auto"


def list_facts() -> List[dict]:
    return [
        {"id": i, "text": f.text, "category": _category(f), "created_at": f.created_at,
         "trust": f.trust or "legacy"}
        for i, f in enumerate(_store().list())
    ]


def add_fact(text: str, category: str = "other") -> dict:
    text = " ".join(text.split()).strip()
    if not text:
        raise ValueError("Empty memory.")
    if len(text) > 500:
        raise ValueError("Memories are capped at 500 characters.")
    cat = category if category in CATEGORIES else "other"
    st = _store()
    st.add_with_trust(text, source=f"[{cat}] stated by user", trust=TRUST_TRUSTED)
    return {"text": text, "category": cat}


def _rewrite(mutate) -> bool:
    st = _store()
    with st._lock, _cross_process_lock(st._lock_path()):
        st._sync_from_disk_locked()
        changed = mutate(st._facts)
        if changed:
            st._flush()
    return bool(changed)


def delete_fact(fact_id: int, expected_text: Optional[str] = None) -> bool:
    def m(facts: List[Fact]) -> bool:
        if not 0 <= fact_id < len(facts):
            return False
        if expected_text is not None and facts[fact_id].text != expected_text:
            return False  # list changed underneath the caller
        del facts[fact_id]
        return True
    return _rewrite(m)


def edit_fact(fact_id: int, new_text: str, expected_text: Optional[str] = None) -> bool:
    new_text = " ".join(new_text.split()).strip()
    if not new_text:
        return False

    def m(facts: List[Fact]) -> bool:
        if not 0 <= fact_id < len(facts):
            return False
        if expected_text is not None and facts[fact_id].text != expected_text:
            return False
        f = facts[fact_id]
        facts[fact_id] = Fact(text=new_text, source=f.source, created_at=time.time(), trust=TRUST_TRUSTED)
        return True
    return _rewrite(m)


def search(query: str, limit: int = 8) -> List[dict]:
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2]
    scored = []
    for f in list_facts():
        t = f["text"].lower()
        s = sum(1 for w in words if w in t)
        if s or not words:
            scored.append((s, f))
    scored.sort(key=lambda x: (-x[0], -x[1]["created_at"]))
    return [f for _, f in scored[:limit]]


# --- voice tools ---------------------------------------------------------------

def remember(fact: str, category: str = "other") -> str:
    add_fact(fact, category)
    return f"Remembered: {fact}"


def recall(query: str = "") -> str:
    hits = search(query) if query else list_facts()[-10:]
    if not hits:
        return "I have no memories about that."
    return "Memories: " + " | ".join(h["text"] for h in hits)


def forget(query: str) -> str:
    """Delete the memory that best matches; reports what was removed."""
    hits = search(query, limit=1)
    if not hits or not query.strip():
        return "I couldn't find a memory matching that."
    h = hits[0]
    if delete_fact(h["id"], expected_text=h["text"]):
        return f"Forgot: {h['text']}"
    return "That memory changed while I was looking; nothing deleted."


def as_dict(f: Fact) -> dict:
    return asdict(f)
