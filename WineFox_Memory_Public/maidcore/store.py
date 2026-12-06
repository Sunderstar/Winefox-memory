"""Human-editable persona and memory documents + structured, appendable event logs.
Only the Python standard library is used. The .maid archive itself is never modified.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import math
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .nbt import read_maid_file


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _stable_id(prefix: str, value: Any) -> str:
    return prefix + "_" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:24]


def _atomic_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=".tmp_", delete=False, newline="\n"
    ) as tmp:
        temp_path = Path(tmp.name)
        tmp.write(text)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    result = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"Invalid JSON in {path.name}, line {line_no}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"Expected object in {path.name}, line {line_no}")
        result.append(obj)
    return result


def _write_jsonl(path: Path, items: list[dict]):
    _atomic_text(path, "".join(json.dumps(x, ensure_ascii=False, sort_keys=True) + "\n" for x in items))


def _load_settings_from_yml(yml: str) -> str:
    """Only extract 'setting: |' from the bundled prompt; not a general YAML parser."""
    lines = yml.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "setting: |":
            body = []
            for rest in lines[i + 1:]:
                if rest and not rest.startswith("  "):
                    break
                body.append(rest[2:] if rest.startswith("  ") else "")
            return "\n".join(body).strip() + "\n"
    raise ValueError("No 'setting: |' text block found in this .yml")


def _text_for_display(value: str, *, is_assistant: bool = False) -> str:
    # In the game, assistant outputs often store 'chat text---TTS text'.
    # Keep the raw record untouched; only display the chat half in API context.
    # Do not blindly split user messages, where '---' might be intentional text.
    if "---" in value:
        a, b = value.split("---", 1)
        if a.strip() == b.strip() or (is_assistant and a.strip()):
            return a.strip()
    return value


class MaidCore:
    """One identity shared by multiple future platforms, backed by local files."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.persona_file = self.root / "persona.md"
        self.memory_document_file = self.root / "memory.md"
        self.memories_file = self.root / "memories.jsonl"
        self.chat_file = self.root / "chat_history.jsonl"
        self.autonomous_file = self.root / "autonomous_history.jsonl"
        self.info_file = self.root / "profile.json"
        self.raw_persona_file = self.root / "persona_source.yml"
        for file, initial in [
            (self.persona_file, "# 人格设定\n\n在这里编辑角色的核心性格。\n"),
            (self.memory_document_file, "# 长期记忆\n\n在这里编辑已确认的重要经历和稳定事实。\n"),
            (self.memories_file, ""),
            (self.chat_file, ""),
            (self.autonomous_file, ""),
            (self.info_file, "{}\n"),
        ]:
            if not file.exists():
                _atomic_text(file, initial)

    def read_persona(self) -> str:
        return self.persona_file.read_text(encoding="utf-8")

    def write_persona(self, text: str) -> None:
        if not text.strip():
            raise ValueError("Persona cannot be empty")
        _atomic_text(self.persona_file, text)

    def read_memory_document(self) -> str:
        return self.memory_document_file.read_text(encoding="utf-8")

    def write_memory_document(self, text: str) -> None:
        _atomic_text(self.memory_document_file, text)

    def list_memories(self, category: str | None = None) -> list[dict]:
        rows = _read_jsonl(self.memories_file)
        return [m for m in rows if category is None or m.get("category") == category]

    def remember(self, content: str, *, category: str = "fact", source: str = "manual", tags: list[str] | None = None) -> dict:
        if not content.strip():
            raise ValueError("Memory text cannot be empty")
        if category not in {"fact", "preference", "event", "plan", "relationship", "other"}:
            raise ValueError("Unknown memory category")
        entry = {
            "id": "mem_" + uuid.uuid4().hex[:16],
            "content": content.strip(),
            "category": category,
            "source": source,
            "tags": tags or [],
            "created_at": _timestamp(),
            "updated_at": _timestamp(),
        }
        _write_jsonl(self.memories_file, self.list_memories() + [entry])
        return entry

    def update_memory(self, memory_id: str, content: str) -> dict:
        if not content.strip():
            raise ValueError("Memory text cannot be empty")
        items = self.list_memories()
        for row in items:
            if row["id"] == memory_id:
                row["content"] = content.strip()
                row["updated_at"] = _timestamp()
                _write_jsonl(self.memories_file, items)
                return row
        raise KeyError(f"No memory found with ID {memory_id}")

    def forget(self, memory_id: str) -> None:
        items = self.list_memories()
        kept = [row for row in items if row["id"] != memory_id]
        if len(kept) == len(items):
            raise KeyError(f"No memory found with ID {memory_id}")
        _write_jsonl(self.memories_file, kept)

    def append_chat(self, role: str, content: str, *, platform: str = "terminal", game_time: int | None = None, **extra) -> dict:
        if role not in {"user", "assistant", "tool", "system"}:
            raise ValueError("Invalid role")
        if not content.strip():
            raise ValueError("Chat content cannot be empty")
        row = {
            "id": "chat_" + uuid.uuid4().hex,
            "role": role,
            "content": content,
            "platform": platform,
            "source": "manual_chat",
            "created_at": _timestamp(),
            "game_time": game_time,
            **extra,
        }
        _write_jsonl(self.chat_file, _read_jsonl(self.chat_file) + [row])
        return row

    def append_exchange(self, user_text: str, assistant_text: str, *, platform: str = "terminal", model: str = "",
                        user_created_at: str | None = None) -> list[dict]:
        """Atomically save a complete API turn, never a dangling half-conversation."""
        if not user_text.strip() or not assistant_text.strip():
            raise ValueError("Question and answer cannot be empty")
        # WineFox CLI time v0.4.1: user time is input submission, not API completion.
        stamp = _timestamp()
        if user_created_at is None:
            question_stamp = stamp  # backward-compatible with all other callers
        else:
            instant = datetime.fromisoformat(user_created_at)
            if instant.tzinfo is None or instant.utcoffset() is None:
                raise ValueError("user_created_at 必须包含时区")
            question_stamp = instant.astimezone(timezone.utc).isoformat(timespec="seconds")
        common = {"platform": platform, "source": "api_chat", "created_at": stamp, "game_time": None}
        rows = [
            {**common, "id": "chat_" + uuid.uuid4().hex, "role": "user", "content": user_text.strip(),
             "created_at": question_stamp},
            {**common, "id": "chat_" + uuid.uuid4().hex, "role": "assistant", "content": assistant_text.strip(), "model": model},
        ]
        _write_jsonl(self.chat_file, _read_jsonl(self.chat_file) + rows)
        return rows

    def append_autonomous(self, content: str, *, platform: str = "terminal", kind: str = "self_talk") -> dict:
        if not content.strip():
            raise ValueError("Autonomous text cannot be empty")
        row = {
            "id": "auto_" + uuid.uuid4().hex,
            "content": content,
            "platform": platform,
            "kind": kind,
            "created_at": _timestamp(),
            "source": "manual_autonomous",
        }
        _write_jsonl(self.autonomous_file, _read_jsonl(self.autonomous_file) + [row])
        return row

    def chat_history(self, limit: int | None = None) -> list[dict]:
        items = _read_jsonl(self.chat_file)
        return items[-limit:] if limit is not None and limit > 0 else items

    def autonomous_history(self, limit: int | None = None) -> list[dict]:
        items = _read_jsonl(self.autonomous_file)
        return items[-limit:] if limit is not None and limit > 0 else items

    def search(self, keyword: str, limit: int = 20) -> list[dict]:
        """Simple substring search, not vector/semantic search."""
        if not keyword.strip():
            return []
        term = keyword.casefold().strip()
        hits = []
        for group, rows in [
            ("memory", self.list_memories()),
            ("chat", self.chat_history()),
            ("autonomous", self.autonomous_history()),
        ]:
            for row in rows:
                if term in str(row.get("content", "")).casefold():
                    hits.append({"group": group, **row})
        for group, document in [("persona_document", self.read_persona()), ("memory_document", self.read_memory_document())]:
            if term in document.casefold():
                hits.append({"group": group, "content": document})
        return hits[:max(0, limit)]

    def stats(self) -> dict:
        profile = json.loads(self.info_file.read_text(encoding="utf-8"))
        return {
            "persona_characters": len(self.read_persona()),
            "memory_document_characters": len(self.read_memory_document()),
            "structured_memories": len(self.list_memories()),
            "chat_messages": len(self.chat_history()),
            "autonomous_messages": len(self.autonomous_history()),
            "profile": profile,
        }

    def import_maid(self, archive: str | Path, *, default_persona_yml: str | Path | None = None) -> dict:
        """Read a .maid snapshot; merge without deleting locally added data.

        Re-imports deduplicate by source record identity. All imported chats are
        reconstructed oldest->newest based on the actual NBT queue order, NOT
        sorted by game_time (game time can reset on world migration).
        """
        root = read_maid_file(archive)
        entity = root["data"]
        chat_raw = entity.get("MaidHistoryChat", [])
        autonomous = entity.get("maid_self_talk:autonomous_history", {})
        auto_raw = autonomous.get("Archive", []) if isinstance(autonomous, dict) else []
        if not isinstance(chat_raw, list) or not isinstance(auto_raw, list):
            raise ValueError("Malformed chat fields in .maid archive")
        chat = _read_jsonl(self.chat_file)
        ids = {row["id"] for row in chat}
        n_chat = 0
        # TLM's CappedQueue is serialized newest first in the supplied 1.5.3 file.
        for entry in reversed(chat_raw):
            if not isinstance(entry, dict):
                continue
            source = {"raw": entry, "maid_id": root.get("source_maid_uuid", "")}
            mid = _stable_id("tlm", source)
            if mid in ids:
                continue
            row = {
                "id": mid,
                "platform": "minecraft",
                "source": "tlm_history",
                "role": entry.get("role", "unknown"),
                "content": str(entry.get("message", "")),
                "game_time": entry.get("game_time"),
                "raw": entry,
            }
            chat.append(row)
            ids.add(mid)
            n_chat += 1
        _write_jsonl(self.chat_file, chat)

        self_talk = _read_jsonl(self.autonomous_file)
        auto_ids = {row["id"] for row in self_talk}
        n_auto = 0
        for entry in auto_raw:
            if not isinstance(entry, dict):
                continue
            source = {"raw_id": entry.get("Id"), "raw": entry, "maid_id": root.get("source_maid_uuid", "")}
            mid = _stable_id("auto", source)
            if mid in auto_ids:
                continue
            self_talk.append({
                "id": mid,
                "platform": "minecraft",
                "source": "tlm_self_talk_archive",
                "kind": entry.get("Source", "self_talk"),
                "content": str(entry.get("Message", "")),
                "speaker_name": entry.get("SpeakerName", ""),
                "game_time": entry.get("GameTime"),
                "sequence": entry.get("Seq"),
                "raw": entry,
            })
            auto_ids.add(mid)
            n_auto += 1
        _write_jsonl(self.autonomous_file, self_talk)

        summary = entity.get("MaidHistorySummary", "")
        if isinstance(summary, str) and summary.strip():
            # Only initialize this document on the first import; user edits win.
            existing = self.read_memory_document()
            if existing.strip() == "# 长期记忆\n\n在这里编辑已确认的重要经历和稳定事实。":
                self.write_memory_document(
                    "# 酒狐的长期记忆（来自 Minecraft 历史摘要）\n\n"
                    "以下是模组生成的旧摘要，可能省略细节或存在错误，可人工修改。\n\n"
                    + summary.strip() + "\n"
                )

        setting = entity.get("MaidAIChat", {}).get("CustomSetting", "")
        persona_origin = "custom" if setting else "default_model_candidate"
        if isinstance(setting, str) and setting.strip():
            current = self.read_persona()
            if current.strip() == "# 人格设定\n\n在这里编辑角色的核心性格。":
                self.write_persona(setting)
        elif default_persona_yml:
            source_yml = Path(default_persona_yml).read_text(encoding="utf-8")
            if not self.raw_persona_file.exists():
                _atomic_text(self.raw_persona_file, source_yml)
            current = self.read_persona()
            if current.strip() == "# 人格设定\n\n在这里编辑角色的核心性格。":
                self.write_persona(_load_settings_from_yml(source_yml))

        profile = json.loads(self.info_file.read_text(encoding="utf-8"))
        profile.update({
            "display_name": root.get("display_name", ""),
            "model_id": root.get("model_id", ""),
            "mc_version": root.get("source_mc_version", ""),
            "tlm_version": root.get("source_tlm_version", ""),
            "llm_model_name_from_archive": entity.get("MaidAIChat", {}).get("LLMModel", ""),
            "persona_origin": persona_origin,
            "persona_note": "Default model persona is an approximation; the addon may apply additional runtime rules.",
            "imported_from": Path(archive).name,
        })
        _atomic_text(self.info_file, json.dumps(profile, ensure_ascii=False, indent=2) + "\n")
        return {"new_chat_messages": n_chat, "new_autonomous_messages": n_auto, **self.stats()}

    def import_export_zip(self, archive: str | Path) -> dict:
        """Fallback for previous assistant's 7-file extraction ZIP.
        The original .maid importer is preferred for first import.
        """
        with zipfile.ZipFile(archive) as z:
            names = set(z.namelist())
            required = {"chat_history_original_order.json", "self_talk_history.json"}
            if not required.issubset(names):
                raise ValueError("Not a supported extracted archive")
            chat_raw = json.loads(z.read("chat_history_original_order.json"))["entries"]
            auto_raw = json.loads(z.read("self_talk_history.json"))["entries"]
            summary = z.read("history_summary.txt").decode("utf-8") if "history_summary.txt" in names else ""
            yml = z.read("winefox_default_persona.yml").decode("utf-8") if "winefox_default_persona.yml" in names else ""
        if self.read_persona().strip() == "# 人格设定\n\n在这里编辑角色的核心性格。" and yml:
            self.write_persona(_load_settings_from_yml(yml))
            if not self.raw_persona_file.exists():
                _atomic_text(self.raw_persona_file, yml)
        if self.read_memory_document().strip() == "# 长期记忆\n\n在这里编辑已确认的重要经历和稳定事实。" and summary.strip():
            self.write_memory_document("# 酒狐的长期记忆（原始摘要）\n\n" + summary)
        chats = _read_jsonl(self.chat_file)
        chat_ids = {x["id"] for x in chats}
        new_chat = 0
        for entry in reversed(chat_raw):
            eid = _stable_id("tlm", {"raw": entry, "maid_id": ""})
            if eid not in chat_ids:
                chats.append({"id": eid, "platform": "minecraft", "source": "tlm_export_zip", "role": entry.get("role", ""), "content": entry.get("message", ""), "game_time": entry.get("game_time"), "raw": entry})
                chat_ids.add(eid)
                new_chat += 1
        _write_jsonl(self.chat_file, chats)
        autos = _read_jsonl(self.autonomous_file)
        auto_ids = {x["id"] for x in autos}
        new_auto = 0
        for entry in auto_raw:
            eid = _stable_id("auto", {"raw_id": entry.get("Id"), "raw": entry, "maid_id": ""})
            if eid not in auto_ids:
                autos.append({"id": eid, "platform": "minecraft", "source": "tlm_export_zip", "kind": entry.get("Source"), "content": entry.get("Message", ""), "game_time": entry.get("GameTime"), "raw": entry})
                auto_ids.add(eid)
                new_auto += 1
        _write_jsonl(self.autonomous_file, autos)
        return {"new_chat_messages": new_chat, "new_autonomous_messages": new_auto, **self.stats()}
