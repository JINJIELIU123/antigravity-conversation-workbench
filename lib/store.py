"""Local SQLite (WAL + FTS5 + CJK substring hybrid search) store for conversation-workbench."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:
    from .antigravity_api import compute_health, discover_local_transcripts
except ImportError:
    from antigravity_api import compute_health, discover_local_transcripts


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _build_fts_query(query: str) -> str:
    """Build a safe FTS5 MATCH query from arbitrary user text."""
    tokens = [t.strip() for t in re.split(r"[\s,;，；]+", query) if t.strip()]
    if not tokens:
        return ""
    escaped = []
    for tok in tokens[:8]:
        clean = tok.replace('"', '""')
        escaped.append(f'"{clean}"*')
    return " OR ".join(escaped)


class WorkbenchStore:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(os.path.expanduser(str(data_dir)))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "workbench.db"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS folders (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    parent_id TEXT REFERENCES folders(id) ON DELETE SET NULL,
                    color TEXT DEFAULT '',
                    sort_order INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversation_cache (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    project_id TEXT DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    pinned INTEGER DEFAULT 0,
                    starred INTEGER DEFAULT 0,
                    archived INTEGER DEFAULT 0,
                    run_state TEXT DEFAULT '',
                    group_id TEXT DEFAULT '',
                    create_time TEXT DEFAULT '',
                    update_time TEXT DEFAULT '',
                    synced_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversation_meta (
                    conversation_id TEXT PRIMARY KEY,
                    folder_id TEXT REFERENCES folders(id) ON DELETE SET NULL,
                    custom_note TEXT DEFAULT '',
                    workspace_path TEXT DEFAULT '',
                    workspace_name TEXT DEFAULT '',
                    transcript_path TEXT DEFAULT '',
                    turn_count INTEGER DEFAULT 0,
                    step_count INTEGER DEFAULT 0,
                    latest_input_tokens INTEGER DEFAULT 0,
                    last_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT DEFAULT '',
                    project_key TEXT DEFAULT '',
                    category TEXT DEFAULT 'note',
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags TEXT DEFAULT '',
                    files_json TEXT DEFAULT '[]',
                    pinned INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    title,
                    content,
                    tags,
                    project_key,
                    tokenize='unicode61'
                );

                CREATE TABLE IF NOT EXISTS conversation_graphs (
                    conversation_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL DEFAULT 'auto',
                    graph_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS workbench_kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Folders
    # ------------------------------------------------------------------
    def list_folders(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, parent_id, color, sort_order, created_at FROM folders ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def create_folder(
        self,
        name: str,
        parent_id: Optional[str] = None,
        color: str = "",
        sort_order: int = 0,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("文件夹名称不能为空")
        folder_id = f"fld_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()
        with self._connect() as conn:
            if parent_id:
                exists = conn.execute("SELECT 1 FROM folders WHERE id = ?", (parent_id,)).fetchone()
                if not exists:
                    raise ValueError("父文件夹不存在")
            conn.execute(
                "INSERT INTO folders (id, name, parent_id, color, sort_order, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (folder_id, clean_name, parent_id or None, color or "", int(sort_order), now),
            )
            conn.commit()
        return {
            "id": folder_id,
            "name": clean_name,
            "parent_id": parent_id or None,
            "color": color or "",
            "sort_order": int(sort_order),
            "created_at": now,
        }

    def ensure_folder_path(self, folder_path: str) -> str:
        """Create/resolve nested folder path such as '研究项目/核心设计'."""
        parts = [p.strip() for p in re.split(r"[/\\]+", folder_path or "") if p.strip()]
        if not parts:
            raise ValueError("文件夹路径不能为空")
        parent_id: Optional[str] = None
        with self._connect() as conn:
            for part in parts:
                if parent_id is None:
                    row = conn.execute(
                        "SELECT id FROM folders WHERE name = ? AND parent_id IS NULL LIMIT 1",
                        (part,),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT id FROM folders WHERE name = ? AND parent_id = ? LIMIT 1",
                        (part, parent_id),
                    ).fetchone()
                if row:
                    parent_id = row["id"]
                else:
                    new_id = f"fld_{uuid.uuid4().hex[:10]}"
                    conn.execute(
                        "INSERT INTO folders (id, name, parent_id, color, sort_order, created_at) VALUES (?, ?, ?, '', 0, ?)",
                        (new_id, part, parent_id, utc_now_iso()),
                    )
                    parent_id = new_id
            conn.commit()
        assert parent_id is not None
        return parent_id

    def rename_folder(self, folder_id: str, new_name: str) -> dict[str, Any]:
        clean = new_name.strip()
        if not clean:
            raise ValueError("新名称不能为空")
        with self._connect() as conn:
            cur = conn.execute("UPDATE folders SET name = ? WHERE id = ?", (clean, folder_id))
            if cur.rowcount == 0:
                raise ValueError("文件夹不存在")
            conn.commit()
            row = conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
            return dict(row)

    def move_folder(self, folder_id: str, new_parent_id: Optional[str]) -> dict[str, Any]:
        if new_parent_id == folder_id:
            raise ValueError("不能将文件夹移动到自身")
        with self._connect() as conn:
            # Prevent cycles
            curr = new_parent_id
            visited: set[str] = set()
            while curr:
                if curr == folder_id or curr in visited:
                    raise ValueError("不能将文件夹移动到其子文件夹下")
                visited.add(curr)
                row = conn.execute("SELECT parent_id FROM folders WHERE id = ?", (curr,)).fetchone()
                curr = row["parent_id"] if row else None
            cur = conn.execute(
                "UPDATE folders SET parent_id = ? WHERE id = ?",
                (new_parent_id or None, folder_id),
            )
            if cur.rowcount == 0:
                raise ValueError("文件夹不存在")
            conn.commit()
            row = conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
            return dict(row)

    def delete_folder(self, folder_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT parent_id FROM folders WHERE id = ?", (folder_id,)).fetchone()
            if not row:
                raise ValueError("文件夹不存在")
            parent_id = row["parent_id"]
            # Reparent children and unassign conversations cleanly
            conn.execute("UPDATE folders SET parent_id = ? WHERE parent_id = ?", (parent_id, folder_id))
            conn.execute("UPDATE conversation_meta SET folder_id = NULL WHERE folder_id = ?", (folder_id,))
            conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
            conn.commit()
        return {"deleted": folder_id, "reparented_children_to": parent_id}

    # ------------------------------------------------------------------
    # Conversation cache & metadata
    # ------------------------------------------------------------------
    def upsert_conversation_cache(self, conv_list: list[dict[str, Any]]) -> int:
        now = utc_now_iso()
        count = 0
        with self._connect() as conn:
            for c in conv_list:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or c.get("conversationId") or "").strip()
                if not cid:
                    continue
                meta = c.get("metadata") or {}
                ann = c.get("annotations") or {}
                state = c.get("state") or {}
                # Merge metadata.tags and annotations.tags without duplicates
                tags_set: list[str] = []
                for t in list(ann.get("tags") or []) + list(meta.get("tags") or []):
                    ts = str(t).strip()
                    if ts and ts not in tags_set:
                        tags_set.append(ts)
                conn.execute(
                    """
                    INSERT INTO conversation_cache (
                        conversation_id, title, summary, project_id, tags_json,
                        pinned, starred, archived, run_state, group_id,
                        create_time, update_time, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        title = excluded.title,
                        summary = excluded.summary,
                        project_id = excluded.project_id,
                        tags_json = excluded.tags_json,
                        pinned = excluded.pinned,
                        starred = excluded.starred,
                        archived = excluded.archived,
                        run_state = excluded.run_state,
                        group_id = excluded.group_id,
                        create_time = CASE WHEN excluded.create_time != '' THEN excluded.create_time ELSE conversation_cache.create_time END,
                        update_time = excluded.update_time,
                        synced_at = excluded.synced_at
                    """,
                    (
                        cid,
                        str(ann.get("title") or ""),
                        str(state.get("summary") or ""),
                        str(meta.get("projectId") or ""),
                        json.dumps(tags_set, ensure_ascii=False),
                        1 if ann.get("pinned") else 0,
                        1 if ann.get("starred") else 0,
                        1 if ann.get("archived") else 0,
                        str(state.get("runState") or ""),
                        str(ann.get("conversationGroupId") or ""),
                        str(meta.get("createTime") or ""),
                        str(state.get("updateTime") or ""),
                        now,
                    ),
                )
                count += 1
            conn.commit()
        return count

    def upsert_conversation_meta(
        self,
        conversation_id: str,
        *,
        folder_id: Any = ...,
        custom_note: Any = ...,
        workspace_path: Any = ...,
        workspace_name: Any = ...,
        transcript_path: Any = ...,
        turn_count: Any = ...,
        step_count: Any = ...,
        latest_input_tokens: Any = ...,
    ) -> None:
        if not conversation_id:
            return
        now = utc_now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM conversation_meta WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO conversation_meta (
                        conversation_id, folder_id, custom_note, workspace_path,
                        workspace_name, transcript_path, turn_count, step_count,
                        latest_input_tokens, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        conversation_id,
                        None if folder_id is ... else (folder_id or None),
                        "" if custom_note is ... else str(custom_note or ""),
                        "" if workspace_path is ... else str(workspace_path or ""),
                        "" if workspace_name is ... else str(workspace_name or ""),
                        "" if transcript_path is ... else str(transcript_path or ""),
                        0 if turn_count is ... else int(turn_count or 0),
                        0 if step_count is ... else int(step_count or 0),
                        0 if latest_input_tokens is ... else int(latest_input_tokens or 0),
                        now,
                    ),
                )
            else:
                updates: list[str] = ["last_seen_at = ?"]
                params: list[Any] = [now]
                mapping = {
                    "folder_id": (folder_id, lambda v: v or None),
                    "custom_note": (custom_note, lambda v: str(v or "")),
                    "workspace_path": (workspace_path, lambda v: str(v or "")),
                    "workspace_name": (workspace_name, lambda v: str(v or "")),
                    "transcript_path": (transcript_path, lambda v: str(v or "")),
                    "turn_count": (turn_count, lambda v: int(v or 0)),
                    "step_count": (step_count, lambda v: int(v or 0)),
                    "latest_input_tokens": (latest_input_tokens, lambda v: int(v or 0)),
                }
                for col, (val, fn) in mapping.items():
                    if val is not ...:
                        updates.append(f"{col} = ?")
                        params.append(fn(val))
                params.append(conversation_id)
                conn.execute(
                    f"UPDATE conversation_meta SET {', '.join(updates)} WHERE conversation_id = ?",
                    params,
                )
            conn.commit()

    def update_local_cache_annotations(
        self, conversation_id: str, annotations: dict[str, Any]
    ) -> None:
        """Optimistically reflect annotation updates in local cache."""
        now = utc_now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM conversation_cache WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if not existing:
                conn.execute(
                    "INSERT INTO conversation_cache (conversation_id, synced_at, update_time) VALUES (?, ?, ?)",
                    (conversation_id, now, now),
                )
            updates: list[str] = ["synced_at = ?"]
            params: list[Any] = [now]
            if "title" in annotations:
                updates.append("title = ?")
                params.append(str(annotations["title"] or ""))
            if "tags" in annotations:
                updates.append("tags_json = ?")
                params.append(json.dumps(list(annotations["tags"] or []), ensure_ascii=False))
            if "pinned" in annotations:
                updates.append("pinned = ?")
                params.append(1 if annotations["pinned"] else 0)
            if "starred" in annotations:
                updates.append("starred = ?")
                params.append(1 if annotations["starred"] else 0)
            if "archived" in annotations:
                updates.append("archived = ?")
                params.append(1 if annotations["archived"] else 0)
            params.append(conversation_id)
            conn.execute(
                f"UPDATE conversation_cache SET {', '.join(updates)} WHERE conversation_id = ?",
                params,
            )
            conn.commit()

    def list_merged_conversations(
        self,
        *,
        include_archived: bool = True,
        search: str = "",
        tag: str = "",
        folder_id: Optional[str] = None,
        scan_transcripts: bool = True,
        transcript_limit: int = 80,
    ) -> list[dict[str, Any]]:
        """Merge conversation_cache + conversation_meta + discovered local transcripts."""
        with self._connect() as conn:
            cache_rows = {
                r["conversation_id"]: dict(r)
                for r in conn.execute("SELECT * FROM conversation_cache").fetchall()
            }
            meta_rows = {
                r["conversation_id"]: dict(r)
                for r in conn.execute("SELECT * FROM conversation_meta").fetchall()
            }

        discovered: dict[str, dict[str, Any]] = {}
        if scan_transcripts:
            for item in discover_local_transcripts(limit=transcript_limit):
                discovered[item["conversation_id"]] = item

        all_ids = set(cache_rows.keys()) | set(meta_rows.keys()) | set(discovered.keys())
        merged: list[dict[str, Any]] = []
        q = search.strip().lower()
        t_filter = tag.strip().lower()

        for cid in all_ids:
            c = cache_rows.get(cid) or {}
            m = meta_rows.get(cid) or {}
            d = discovered.get(cid) or {}

            archived = bool(c.get("archived"))
            if not include_archived and archived:
                continue
            if folder_id is not None and m.get("folder_id") != folder_id:
                continue

            tags = _safe_json_loads(c.get("tags_json"), [])
            if t_filter and not any(t_filter == str(x).lower() for x in tags):
                continue

            title = str(c.get("title") or "").strip()
            summary = str(c.get("summary") or "").strip()
            first_prompt = str(d.get("first_prompt") or "").strip()
            display_title = title or summary[:60] or first_prompt[:60] or f"对话 {cid[:8]}"

            turn_count = max(int(d.get("turn_count") or 0), int(m.get("turn_count") or 0))
            step_count = max(int(d.get("step_count") or 0), int(m.get("step_count") or 0))
            latest_tokens = max(
                int(d.get("latest_input_tokens") or 0),
                int(m.get("latest_input_tokens") or 0),
            )
            update_time = str(c.get("update_time") or d.get("update_time") or m.get("last_seen_at") or "")
            workspace_path = str(m.get("workspace_path") or "")
            workspace_name = str(m.get("workspace_name") or (Path(workspace_path).name if workspace_path else ""))
            custom_note = str(m.get("custom_note") or "")

            if q:
                haystack = " ".join(
                    [display_title, title, summary, first_prompt, custom_note, workspace_name, " ".join(tags), cid]
                ).lower()
                if q not in haystack:
                    continue

            merged.append(
                {
                    "id": cid,
                    "title": title,
                    "display_title": display_title,
                    "summary": summary or first_prompt,
                    "project_id": str(c.get("project_id") or ""),
                    "tags": tags,
                    "pinned": bool(c.get("pinned")),
                    "starred": bool(c.get("starred")),
                    "archived": archived,
                    "run_state": str(c.get("run_state") or ""),
                    "folder_id": m.get("folder_id") or None,
                    "custom_note": custom_note,
                    "workspace_path": workspace_path,
                    "workspace_name": workspace_name,
                    "transcript_path": str(m.get("transcript_path") or d.get("transcript_path") or ""),
                    "has_transcript": bool(d or m.get("transcript_path")),
                    "turn_count": turn_count,
                    "step_count": step_count,
                    "latest_input_tokens": latest_tokens,
                    "file_size_bytes": int(d.get("file_size_bytes") or 0),
                    "health": compute_health(turn_count, latest_tokens),
                    "create_time": str(c.get("create_time") or ""),
                    "update_time": update_time,
                }
            )

        merged.sort(key=lambda x: (1 if x["pinned"] else 0, x["update_time"]), reverse=True)
        return merged

    # ------------------------------------------------------------------
    # Memories (FTS5 + CJK substring hybrid search)
    # ------------------------------------------------------------------
    def _sync_fts(self, conn: sqlite3.Connection, row_data: dict[str, Any]) -> None:
        conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (row_data["id"],))
        conn.execute(
            "INSERT INTO memories_fts (memory_id, title, content, tags, project_key) VALUES (?, ?, ?, ?, ?)",
            (
                row_data["id"],
                row_data["title"],
                row_data["content"],
                row_data["tags"],
                row_data["project_key"],
            ),
        )

    def _row_to_memory(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["pinned"] = bool(d.get("pinned"))
        d["files"] = _safe_json_loads(d.pop("files_json", "[]"), [])
        d["tags_list"] = [t.strip() for t in str(d.get("tags") or "").split(",") if t.strip()]
        return d

    def save_memory(
        self,
        *,
        title: str,
        content: str,
        category: str = "note",
        tags: str | list[str] = "",
        project_key: str = "",
        conversation_id: str = "",
        files_touched: Optional[list[str]] = None,
        pinned: bool = False,
        memory_id: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_title = title.strip()
        clean_content = content.strip()
        if not clean_title or not clean_content:
            raise ValueError("记忆标题和内容不能为空")
        valid_cats = {"handoff", "decision", "progress", "pitfall", "note"}
        cat = category.strip().lower() if category else "note"
        if cat not in valid_cats:
            cat = "note"
        if isinstance(tags, list):
            tags_str = ", ".join(str(t).strip() for t in tags if str(t).strip())
        else:
            tags_str = str(tags or "").strip()
        files_json = json.dumps(list(files_touched or []), ensure_ascii=False)
        now = utc_now_iso()

        with self._connect() as conn:
            if memory_id:
                existing = conn.execute("SELECT created_at FROM memories WHERE id = ?", (memory_id,)).fetchone()
            else:
                existing = None

            if existing:
                mid = memory_id
                created_at = existing["created_at"]
                conn.execute(
                    """
                    UPDATE memories
                    SET conversation_id = ?, project_key = ?, category = ?,
                        title = ?, content = ?, tags = ?, files_json = ?,
                        pinned = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        conversation_id or "",
                        project_key or "",
                        cat,
                        clean_title,
                        clean_content,
                        tags_str,
                        files_json,
                        1 if pinned else 0,
                        now,
                        mid,
                    ),
                )
            else:
                mid = memory_id or f"mem_{uuid.uuid4().hex[:10]}"
                created_at = now
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, conversation_id, project_key, category,
                        title, content, tags, files_json, pinned,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        conversation_id or "",
                        project_key or "",
                        cat,
                        clean_title,
                        clean_content,
                        tags_str,
                        files_json,
                        1 if pinned else 0,
                        created_at,
                        now,
                    ),
                )

            self._sync_fts(
                conn,
                {
                    "id": mid,
                    "title": clean_title,
                    "content": clean_content,
                    "tags": tags_str,
                    "project_key": project_key or "",
                },
            )
            conn.commit()
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
            return self._row_to_memory(row)

    def delete_memory(self, memory_id: str) -> bool:
        with self._connect() as conn:
            conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            conn.commit()
            return cur.rowcount > 0

    def toggle_pin_memory(self, memory_id: str, pinned: Optional[bool] = None) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT pinned FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if not row:
                raise ValueError("记忆不存在")
            new_val = (1 if pinned else 0) if pinned is not None else (0 if row["pinned"] else 1)
            conn.execute(
                "UPDATE memories SET pinned = ?, updated_at = ? WHERE id = ?",
                (new_val, utc_now_iso(), memory_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            return self._row_to_memory(updated)

    def search_memories(
        self,
        query: str = "",
        *,
        category: Optional[str] = None,
        project_key: Optional[str] = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Hybrid search combining FTS5 MATCH and SQL LIKE for full CJK substring support."""
        q = (query or "").strip()
        cat = (category or "").strip().lower()
        proj = (project_key or "").strip()
        limit = max(1, min(int(limit or 30), 200))

        with self._connect() as conn:
            if not q:
                clauses: list[str] = []
                params: list[Any] = []
                if cat and cat != "all":
                    clauses.append("category = ?")
                    params.append(cat)
                if proj:
                    clauses.append("project_key = ?")
                    params.append(proj)
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"SELECT * FROM memories {where} ORDER BY pinned DESC, updated_at DESC LIMIT ?",
                    params + [limit],
                ).fetchall()
                return [self._row_to_memory(r) for r in rows]

            matched_ids: set[str] = set()
            # 1) FTS5 match (fast prefix/token search)
            fts_q = _build_fts_query(q)
            if fts_q:
                try:
                    fts_rows = conn.execute(
                        "SELECT memory_id FROM memories_fts WHERE memories_fts MATCH ? LIMIT 200",
                        (fts_q,),
                    ).fetchall()
                    matched_ids.update(r["memory_id"] for r in fts_rows)
                except sqlite3.OperationalError:
                    pass

            # 2) SQL LIKE substring match (reliable for Chinese queries)
            like_pat = f"%{q}%"
            like_rows = conn.execute(
                """
                SELECT id FROM memories
                WHERE title LIKE ? OR content LIKE ? OR tags LIKE ? OR project_key LIKE ?
                LIMIT 200
                """,
                (like_pat, like_pat, like_pat, like_pat),
            ).fetchall()
            matched_ids.update(r["id"] for r in like_rows)

            if not matched_ids:
                return []

            placeholders = ",".join("?" for _ in matched_ids)
            clauses = [f"id IN ({placeholders})"]
            params = list(matched_ids)
            if cat and cat != "all":
                clauses.append("category = ?")
                params.append(cat)
            if proj:
                clauses.append("project_key = ?")
                params.append(proj)

            rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()

        q_lower = q.lower()
        items = [self._row_to_memory(r) for r in rows]
        items.sort(
            key=lambda m: (
                1 if m["pinned"] else 0,
                1 if q_lower in m["title"].lower() else 0,
                m["updated_at"],
            ),
            reverse=True,
        )
        return items[:limit]

    def get_session_recall_memories(
        self,
        project_key: str = "",
        *,
        limit: int = 5,
        max_chars: int = 1400,
    ) -> list[dict[str, Any]]:
        """Select compact, high-value memories for automatic SessionStart recall."""
        with self._connect() as conn:
            if project_key:
                rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE project_key = ? OR pinned = 1 OR category = 'handoff'
                    ORDER BY
                        CASE WHEN project_key = ? THEN 1 ELSE 0 END DESC,
                        pinned DESC,
                        CASE category WHEN 'handoff' THEN 3 WHEN 'decision' THEN 2 WHEN 'progress' THEN 1 ELSE 0 END DESC,
                        updated_at DESC
                    LIMIT ?
                    """,
                    (project_key, project_key, limit * 2),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE pinned = 1 OR category IN ('handoff', 'decision', 'progress', 'pitfall')
                    ORDER BY pinned DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (limit * 2,),
                ).fetchall()

        selected: list[dict[str, Any]] = []
        used = 0
        for r in rows:
            m = self._row_to_memory(r)
            est = len(m["title"]) + min(len(m["content"]), 260) + 40
            if selected and used + est > max_chars:
                break
            selected.append(m)
            used += est
            if len(selected) >= limit:
                break
        return selected

    # ------------------------------------------------------------------
    # Conversation Branch Graphs
    # ------------------------------------------------------------------
    def get_conversation_graph(self, conversation_id: str) -> Optional[dict[str, Any]]:
        if not conversation_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT conversation_id, source, graph_json, updated_at FROM conversation_graphs WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if not row:
                return None
            data = _safe_json_loads(row["graph_json"], None)
            if not isinstance(data, dict):
                return None
            data["conversation_id"] = row["conversation_id"]
            data["source"] = row["source"]
            data["updated_at"] = row["updated_at"]
            return data

    def save_conversation_graph(
        self,
        conversation_id: str,
        graph: dict[str, Any],
        source: str = "user",
    ) -> dict[str, Any]:
        if not conversation_id:
            raise ValueError("缺少 conversation_id")
        clean_source = source if source in ("auto", "ai", "user") else "user"
        now = utc_now_iso()
        payload = dict(graph)
        payload["conversation_id"] = conversation_id
        payload["source"] = clean_source
        payload["updated_at"] = now
        graph_json = json.dumps(payload, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO conversation_graphs (conversation_id, source, graph_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    source = excluded.source,
                    graph_json = excluded.graph_json,
                    updated_at = excluded.updated_at
                """,
                (conversation_id, clean_source, graph_json, now),
            )
            conn.commit()
        return payload

    def delete_conversation_graph(self, conversation_id: str) -> bool:
        if not conversation_id:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM conversation_graphs WHERE conversation_id = ?",
                (conversation_id,),
            )
            conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Lightweight key-value state (e.g. last_active_conversation_id)
    # ------------------------------------------------------------------
    def set_kv(self, key: str, value: str) -> None:
        if not key:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO workbench_kv (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value or ""), utc_now_iso()),
            )
            conn.commit()

    def get_kv(self, key: str) -> Optional[dict[str, str]]:
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value, updated_at FROM workbench_kv WHERE key = ?",
                (key,),
            ).fetchone()
            if not row:
                return None
            return {"value": str(row["value"]), "updated_at": str(row["updated_at"])}
