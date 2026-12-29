#!/usr/bin/env python3
"""Antigravity lifecycle hook handler for conversation-workbench (SessionStart / Stop)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


def _format_recall_block(memories: list[dict]) -> str:
    cat_labels = {
        "handoff": "交接",
        "decision": "决策",
        "progress": "进度",
        "pitfall": "踩坑",
        "note": "笔记",
    }
    lines = ["[对话工作台 · 跨会话记忆自动召回]"]
    for m in memories:
        cat = cat_labels.get(str(m.get("category") or "note"), "笔记")
        pin = "★" if m.get("pinned") else ""
        title = str(m.get("title") or "").strip()
        body = " ".join(str(m.get("content") or "").split())
        if len(body) > 220:
            body = body[:220] + "…"
        lines.append(f"- {pin}[{cat}] {title}: {body}")
    lines.append("（如需更多历史细节，可调用 workbench 的 search_memory 或 open_workbench 工具。）")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("event", nargs="?", default="")
    parser.add_argument("--data-dir", default="")
    parser.add_argument("--plugin-root", default="")
    args = parser.parse_args()

    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            _emit({})
            return 0

        event = args.event or str(payload.get("hookEventName") or "")
        plugin_root = Path(args.plugin_root) if args.plugin_root else Path(__file__).resolve().parent.parent
        sys.path.insert(0, str(plugin_root))

        from lib.antigravity_api import ConversationServiceClient, parse_transcript_outline
        from lib.store import WorkbenchStore

        data_dir = args.data_dir or os.environ.get("PLUGIN_DATA") or str(
            Path.home() / ".gemini" / "antigravity" / "plugin_data" / "conversation-workbench"
        )
        store = WorkbenchStore(data_dir)

        conv_id = str(payload.get("conversationId") or "").strip()
        ws_paths = payload.get("workspacePaths") or []
        workspace_path = str(ws_paths[0]) if isinstance(ws_paths, list) and ws_paths else str(payload.get("cwd") or "")
        workspace_name = Path(workspace_path).name if workspace_path else ""
        transcript_path = str(payload.get("transcriptPath") or "")

        if event == "PreInvocation":
            # Fast path: only update active conversation on the first model call of a user turn
            if int(payload.get("invocationNum") or 0) == 0 and conv_id:
                store.set_kv("last_active_conversation_id", conv_id)
                store.upsert_conversation_meta(
                    conv_id,
                    workspace_path=workspace_path if workspace_path else ...,
                    workspace_name=workspace_name if workspace_name else ...,
                    transcript_path=transcript_path if transcript_path else ...,
                )
            _emit({})
            return 0

        if event == "SessionStart":
            if conv_id:
                store.set_kv("last_active_conversation_id", conv_id)
                store.upsert_conversation_meta(
                    conv_id,
                    workspace_path=workspace_path,
                    workspace_name=workspace_name,
                    transcript_path=transcript_path,
                )
            client = ConversationServiceClient(timeout=2.5)
            if client.is_available():
                ok, convs = client.list_conversations(page_size=100, include_archived=True, max_pages=2, timeout=2.5)
                if ok and isinstance(convs, list):
                    store.upsert_conversation_cache(convs)

            memories = store.get_session_recall_memories(project_key=workspace_path, limit=5, max_chars=1400)
            if memories:
                msg = _format_recall_block(memories)
                _emit({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]})
            else:
                _emit({})
            return 0

        if event == "Stop":
            reason = str(payload.get("terminationReason") or "")
            if reason == "USER_CANCELED":
                _emit({})
                return 0
            if conv_id:
                store.set_kv("last_active_conversation_id", conv_id)
                outline = parse_transcript_outline(conv_id, transcript_path or None)
                store.upsert_conversation_meta(
                    conv_id,
                    workspace_path=workspace_path if workspace_path else ...,
                    workspace_name=workspace_name if workspace_name else ...,
                    transcript_path=outline.get("transcript_path") or transcript_path,
                    turn_count=outline.get("turn_count", 0),
                    step_count=outline.get("step_count", 0),
                    latest_input_tokens=outline.get("latest_input_tokens", 0),
                )
            client = ConversationServiceClient(timeout=2.0)
            if client.is_available():
                ok, convs = client.list_conversations(page_size=100, include_archived=True, max_pages=1, timeout=2.0)
                if ok and isinstance(convs, list):
                    store.upsert_conversation_cache(convs)
            _emit({})
            return 0

        _emit({})
        return 0
    except Exception as exc:
        print(f"[conversation-workbench hook] {exc}", file=sys.stderr)
        _emit({})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
