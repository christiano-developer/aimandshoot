"""
context_store.py — Notes the models save and fetch back across turns and runs.

Every builder turn starts cold: the prompt is assembled fresh from the plan
store and the tool-use conversation is thrown away when the turn ends. That
keeps prompts small, but it also means a finding ("the API layer maps
KeyError to 404 in api/errors.py") is rediscovered by re-reading files every
turn. The context store is where such findings live between turns.

The builder reaches it through two tools (CONTEXT_TOOL_SCHEMAS):

    save_context(key, content, tags?, path?, delete?)
    fetch_context(key? | query?)        no arguments → the index

Storage is one JSON file, `.aimandshoot/context.json`, inside the directory
the model cannot write to — every change goes through these tools, so the
limits and the secret guard below cannot be bypassed with write_file.

Design points:
  - **Bounded.** MAX_ENTRIES, MAX_CONTENT_CHARS and MAX_TOTAL_CHARS cap what
    a run can accumulate. A save past a limit is refused (never silently
    evicted) and the refusal names the least-recently-used keys, so the
    model can decide what to drop.
  - **File-linked notes go stale on their own.** A note saved with `path`
    records the file's SHA-256; when the file later differs, fetch and the
    index mark the note stale rather than serve it as current.
  - **Saves follow the turn.** A turn that is rejected or rolled back loses
    its file writes; notes saved during it may describe exactly those
    writes, so `rollback_turn()` restores every entry the turn touched.
    `commit_turn()` makes them permanent when the turn is approved.
  - **Writes are atomic and locked** (tmp → os.replace under fcntl.LOCK_EX),
    matching the plan store's invariants for files under `.aimandshoot/`.
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

CONTEXT_FILE = Path(".aimandshoot") / "context.json"
_LOCK_FILE = Path(".aimandshoot") / "context.lock"

MAX_ENTRIES = 100
MAX_CONTENT_CHARS = 4_000
MAX_TOTAL_CHARS = 120_000
MAX_TAGS = 5
MAX_TAG_CHARS = 32
#: Longest fetch_context reply (chars) — a query never floods the turn.
MAX_FETCH_CHARS = 6_000
#: Entries returned for a query.
MAX_QUERY_HITS = 5

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/\-]{0,63}$")

# Content that looks like a credential is refused: a note outlives the turn
# and is replayed into later prompts, so it must never become a place where a
# secret the model happened to see is kept.
_SECRET_RES = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]

CONTEXT_TOOL_NAMES = ("save_context", "fetch_context")

# Kept short: tool declarations ride with every builder call.
CONTEXT_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "save_context",
        "description": (
            "Save a note for later turns and runs (findings, decisions, a "
            "file's purpose and key symbols). Saving an existing key replaces "
            "it. Give path to link a note to a file: it is marked stale when "
            "that file changes. delete=true removes the key."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "Short identifier, e.g. 'api/error-handling'.",
                },
                "content": {
                    "type": "string",
                    "description": f"The note, at most {MAX_CONTENT_CHARS} characters.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional labels to search by.",
                },
                "path": {
                    "type": "string",
                    "description": "Optional file this note describes.",
                },
                "delete": {
                    "type": "boolean",
                    "description": "Remove the key instead of saving.",
                },
            },
            "required": ["key"],
        },
    },
    {
        "name": "fetch_context",
        "description": (
            "Fetch saved notes: key returns one note in full, query searches "
            "keys, tags and text; with neither, lists every saved key."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Exact key to fetch."},
                "query": {"type": "string", "description": "Words to search for."},
            },
            "required": [],
        },
    },
]


class ContextStoreError(Exception):
    """A save or fetch the store refused; the message goes back to the model."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _looks_secret(text: str) -> bool:
    return any(r.search(text) for r in _SECRET_RES)


class ContextStore:
    """Read/write the project's saved-context notes."""

    def __init__(self, root: Path, path_guard=None) -> None:
        """
        Args:
            root:        Project root.
            path_guard:  Optional callable(Path) -> Optional[str] that returns
                         a refusal reason for a path a note may not link to
                         (the orchestrator passes the read tool's root_check,
                         so a note can never fingerprint a secret file).
        """
        self.root = Path(root)
        self._path_guard = path_guard
        # key -> entry-before-this-turn (None = did not exist). Filled by
        # the first change to a key after begin_turn().
        self._journal: dict[str, Optional[dict]] = {}

    # -- turn journal ----------------------------------------------------

    def begin_turn(self) -> None:
        self._journal = {}

    def commit_turn(self) -> None:
        self._journal = {}

    def rollback_turn(self) -> list[str]:
        """Undo every save/delete made since begin_turn(). Returns the keys."""
        if not self._journal:
            return []
        keys = list(self._journal)
        with self._locked():
            data = self._load()
            for key, before in self._journal.items():
                if before is None:
                    data["entries"].pop(key, None)
                else:
                    data["entries"][key] = before
            self._save(data)
        self._journal = {}
        return keys

    # -- public API ------------------------------------------------------

    def save(
        self,
        key: str,
        content: str,
        turn: int = 0,
        tags: Optional[list] = None,
        path: Optional[str] = None,
    ) -> str:
        """Create or replace a note. Returns a one-line confirmation."""
        key = (key or "").strip()
        content = content or ""
        if not _KEY_RE.match(key):
            raise ContextStoreError(
                "Invalid key: use 1-64 characters of letters, digits and _ . : / - "
                "starting with a letter or digit."
            )
        if not content.strip():
            raise ContextStoreError(
                "content is empty — pass delete=true to remove a key."
            )
        if len(content) > MAX_CONTENT_CHARS:
            raise ContextStoreError(
                f"content is {len(content)} characters; the limit is "
                f"{MAX_CONTENT_CHARS}. Summarise it, or split it across keys."
            )
        if _looks_secret(content):
            raise ContextStoreError(
                "content looks like it contains a credential — notes are kept "
                "and replayed into later prompts, so secrets are never saved."
            )
        clean_tags = []
        for t in tags or []:
            t = str(t).strip()[:MAX_TAG_CHARS]
            if t and t not in clean_tags:
                clean_tags.append(t)
        clean_tags = clean_tags[:MAX_TAGS]

        path_rel, path_sha = None, None
        if path:
            path_rel, path_sha = self._fingerprint(str(path))

        with self._locked():
            data = self._load()
            entries = data["entries"]
            existing = entries.get(key)
            if existing is None and len(entries) >= MAX_ENTRIES:
                raise ContextStoreError(
                    f"The store is full ({MAX_ENTRIES} notes). Overwrite or delete "
                    f"one first; least recently used: {self._lru_keys(entries)}."
                )
            total = sum(len(e.get("content", "")) for k, e in entries.items() if k != key)
            if total + len(content) > MAX_TOTAL_CHARS:
                raise ContextStoreError(
                    f"Saving this would exceed the {MAX_TOTAL_CHARS}-character store "
                    f"limit. Delete or shorten notes first; least recently used: "
                    f"{self._lru_keys(entries)}."
                )
            self._remember(key, existing)
            entry = {
                "content": content,
                "tags": clean_tags,
                "path": path_rel,
                "path_sha": path_sha,
                "created_turn": existing.get("created_turn", turn) if existing else turn,
                "updated_turn": turn,
                "updated_at": _now(),
                "last_used_turn": turn,
                "fetches": existing.get("fetches", 0) if existing else 0,
            }
            entries[key] = entry
            self._save(data)
        verb = "Replaced" if existing else "Saved"
        link = f", linked to {path_rel}" if path_rel else ""
        return f"{verb} '{key}' ({len(content)} chars{link})."

    def delete(self, key: str) -> str:
        key = (key or "").strip()
        with self._locked():
            data = self._load()
            existing = data["entries"].get(key)
            if existing is None:
                raise ContextStoreError(f"No saved context under '{key}'.")
            self._remember(key, existing)
            del data["entries"][key]
            self._save(data)
        return f"Deleted '{key}'."

    def fetch(self, key: Optional[str] = None, query: Optional[str] = None,
              turn: int = 0) -> str:
        """Return one note, the best matches for a query, or the index."""
        key = (key or "").strip()
        query = (query or "").strip()
        if key:
            with self._locked():
                data = self._load()
                entry = data["entries"].get(key)
                if entry is None:
                    near = self._near_keys(data["entries"], key)
                    hint = f" Similar keys: {near}." if near else ""
                    raise ContextStoreError(f"No saved context under '{key}'.{hint}")
                # Usage bookkeeping drives LRU eviction hints; it is not
                # journalled — a fetch changes no content.
                entry["last_used_turn"] = turn
                entry["fetches"] = entry.get("fetches", 0) + 1
                self._save(data)
            return self._render_entry(key, entry)[:MAX_FETCH_CHARS]
        entries = self.entries()
        if query:
            hits = self._search(entries, query)
            if not hits:
                return f"No saved context matches '{query}'.\n\n" + self.index_text(
                    limit=30
                )
            parts, used = [], 0
            for k in hits[:MAX_QUERY_HITS]:
                block = self._render_entry(k, entries[k])
                if used + len(block) > MAX_FETCH_CHARS:
                    block = block[: max(0, MAX_FETCH_CHARS - used)] + "\n[... truncated ...]"
                parts.append(block)
                used += len(block)
                if used >= MAX_FETCH_CHARS:
                    break
            return "\n\n".join(parts)
        return self.index_text(limit=MAX_ENTRIES) or "No context saved yet."

    def entries(self) -> dict:
        return self._load()["entries"]

    def index_lines(self, limit: int = 15, width: int = 80) -> list[str]:
        """One line per note, most recently updated first."""
        entries = self.entries()
        order = sorted(
            entries,
            key=lambda k: (entries[k].get("updated_turn", 0), entries[k].get("updated_at", "")),
            reverse=True,
        )
        lines = []
        for k in order[:limit]:
            e = entries[k]
            first = (e.get("content", "").strip().splitlines() or [""])[0]
            if len(first) > width:
                first = first[: width - 1] + "…"
            tags = f" [{', '.join(e['tags'])}]" if e.get("tags") else ""
            stale = " (stale: file changed)" if self._is_stale(e) else ""
            lines.append(f"- {k}{tags}{stale} — {first}")
        if len(order) > limit:
            lines.append(f"- … and {len(order) - limit} more (fetch_context lists all)")
        return lines

    def index_text(self, limit: int = 15) -> str:
        return "\n".join(self.index_lines(limit=limit))

    # -- internals -------------------------------------------------------

    def _remember(self, key: str, before: Optional[dict]) -> None:
        if key not in self._journal:
            self._journal[key] = copy.deepcopy(before)

    def _fingerprint(self, path_str: str) -> tuple:
        p = Path(path_str)
        full = (p if p.is_absolute() else self.root / p).resolve()
        if self._path_guard is not None:
            reason = self._path_guard(full)
            if reason:
                raise ContextStoreError(reason)
        try:
            rel = full.relative_to(self.root.resolve())
        except ValueError:
            raise ContextStoreError(f"'{path_str}' is outside the project root.")
        if not full.is_file():
            raise ContextStoreError(f"'{path_str}' is not a file in the project.")
        try:
            text = full.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise ContextStoreError(f"Could not read '{path_str}': {e}")
        return str(rel), _sha(text)

    def _is_stale(self, entry: dict) -> bool:
        if not entry.get("path") or not entry.get("path_sha"):
            return False
        full = self.root / entry["path"]
        try:
            return _sha(full.read_text(encoding="utf-8")) != entry["path_sha"]
        except (OSError, UnicodeDecodeError):
            return True  # deleted or unreadable counts as changed

    def _render_entry(self, key: str, entry: dict) -> str:
        head = f"## {key}"
        meta = []
        if entry.get("tags"):
            meta.append("tags: " + ", ".join(entry["tags"]))
        if entry.get("path"):
            meta.append("file: " + entry["path"])
        meta.append(f"saved turn {entry.get('updated_turn', 0)}")
        if self._is_stale(entry):
            meta.append(
                "STALE — the file changed since this was saved; re-check before relying on it"
            )
        return f"{head}\n({'; '.join(meta)})\n{entry.get('content', '')}"

    @staticmethod
    def _search(entries: dict, query: str) -> list[str]:
        words = [w for w in re.split(r"\W+", query.lower()) if w]
        if not words:
            return []
        scored = []
        for k, e in entries.items():
            hay_key = (k + " " + " ".join(e.get("tags", [])) + " " + (e.get("path") or "")).lower()
            hay_body = e.get("content", "").lower()
            score = sum(3 * hay_key.count(w) + hay_body.count(w) for w in words)
            if score:
                scored.append((score, e.get("updated_turn", 0), k))
        scored.sort(reverse=True)
        return [k for _, _, k in scored]

    @staticmethod
    def _lru_keys(entries: dict, n: int = 5) -> str:
        order = sorted(
            entries,
            key=lambda k: (entries[k].get("last_used_turn", 0), entries[k].get("updated_at", "")),
        )
        return ", ".join(order[:n]) or "(none)"

    @staticmethod
    def _near_keys(entries: dict, key: str, n: int = 3) -> str:
        stem = key.lower().split("/")[-1].split(".")[0]
        near = [k for k in entries if stem and stem in k.lower()]
        return ", ".join(near[:n])

    @contextmanager
    def _locked(self):
        lock = self.root / _LOCK_FILE
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def _load(self) -> dict:
        path = self.root / CONTEXT_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "entries": {}}
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return {"version": 1, "entries": {}}
        return data

    def _save(self, data: dict) -> None:
        path = self.root / CONTEXT_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
