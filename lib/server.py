#!/usr/bin/env python3
"""Pure-Python MCP stdio server & MCP App host for conversation-workbench."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Optional

# Ensure plugin root is importable
_PLUGIN_ROOT_DEFAULT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT_DEFAULT))

from lib.antigravity_api import (
    ConversationServiceClient,
    discover_local_transcripts,
    parse_transcript_outline,
    resolve_transcript_path,
)
from lib.graph_analyzer import (
    BRANCH_PALETTE,
    _next_branch_id,
    _pick_color,
    _sanitize_graph,
    analyze_conversation_graph,
    normalize_and_merge_graph,
)
from lib.store import WorkbenchStore

APP_URI = "ui://conversation-workbench/app.html"
APP_MIME = "text/html;profile=mcp-app"
SERVER_NAME = "conversation-workbench"
SERVER_VERSION = "0.1.0"

_EXPORT_BLOCK_RE = re.compile(r"export\s*\{([^}]+)\}\s*;?\s*$")


def _log(msg: str) -> None:
    print(f"[conversation-workbench] {msg}", file=sys.stderr, flush=True)


def _text_result(text: str, structured: Optional[dict[str, Any]] = None, is_error: bool = False) -> dict[str, Any]:
    res: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
    }
    if structured is not None:
        res["structuredContent"] = structured
    if is_error:
        res["isError"] = True
    return res


def _build_handoff_draft(
    store: WorkbenchStore,
    conversation_id: str,
    custom_title: str = "",
) -> dict[str, Any]:
    """Generate a structured Chinese handoff brief from a conversation's outline + memories."""
    outline = parse_transcript_outline(conversation_id)
    convs = store.list_merged_conversations(include_archived=True, scan_transcripts=True)
    conv_info = next((c for c in convs if c["id"] == conversation_id), None)

    title = custom_title.strip() or (
        f"交接：{(conv_info or {}).get('display_title') or conversation_id[:8]}"
    )
    workspace = (conv_info or {}).get("workspace_path") or ""
    ws_name = (conv_info or {}).get("workspace_name") or (Path(workspace).name if workspace else "")

    turns = outline.get("turns") or []
    recent = turns[-4:] if len(turns) > 4 else turns

    lines: list[str] = [
        f"# {title}",
        "",
        f"- 来源对话：`{conversation_id}`",
    ]
    if ws_name:
        lines.append(f"- 所属工作区：`{ws_name}` ({workspace})")
    lines.append(
        f"- 原对话体量：{outline.get('turn_count', 0)} 轮 / {outline.get('step_count', 0)} 步 / "
        f"约 {outline.get('latest_input_tokens', 0):,} input tokens（{outline.get('health', {}).get('label', '')}）"
    )
    lines.append("")
    lines.append("## 近期对话脉络（自动提取）")
    if recent:
        for t in recent:
            u = (t.get("user_preview") or "").strip()
            heads = t.get("headings") or []
            a = (t.get("assistant_preview") or "").strip()
            lines.append(f"### 第 {t['turn_index']} 轮：{u}")
            if heads:
                lines.append("- 要点：" + "；".join(heads[:5]))
            if a:
                snippet = a[:220] + ("…" if len(a) > 220 else "")
                lines.append(f"- 结论摘要：{snippet}")
            lines.append("")
    else:
        lines.append("- （暂无解析到对话内容，可在此补充目标与已完成事项）")
        lines.append("")

    related_mems = store.get_session_recall_memories(project_key=workspace, limit=3, max_chars=700)
    if related_mems:
        lines.append("## 关联跨会话记忆")
        for m in related_mems:
            snippet = " ".join(str(m.get("content") or "").split())[:140]
            lines.append(f"- [{m.get('category')}] **{m.get('title')}**：{snippet}")
        lines.append("")

    lines.extend(
        [
            "## 接手指令",
            "请基于以上交接摘要继续推进当前任务；先用 2~3 句话确认你已掌握上下文，并等待我的下一步指令。",
        ]
    )

    draft = "\n".join(lines).strip()
    return {
        "title": title,
        "content": draft,
        "conversation_id": conversation_id,
        "project_key": workspace,
        "workspace_name": ws_name,
        "project_id": (conv_info or {}).get("project_id") or "",
        "tags": (conv_info or {}).get("tags") or [],
        "health": outline.get("health"),
    }


def _build_inline_html(plugin_root: Path) -> str:
    """Read ui/app.html and inline ui/vendor/app-with-deps.js for zero-fetch CSP compliance."""
    html_path = plugin_root / "ui" / "app.html"
    vendor_path = plugin_root / "ui" / "vendor" / "app-with-deps.js"
    html = html_path.read_text(encoding="utf-8")
    vendor_js = vendor_path.read_text(encoding="utf-8")

    # Convert trailing ES module export{...} into window.__MCP_EXT_APPS__ assignment
    m = _EXPORT_BLOCK_RE.search(vendor_js)
    if m:
        export_body = m.group(1)
        pairs: list[str] = []
        for item in export_body.split(","):
            item = item.strip()
            if not item:
                continue
            if " as " in item:
                local_name, exported_name = [p.strip() for p in item.split(" as ", 1)]
            else:
                local_name = exported_name = item
            if exported_name in {
                "App",
                "applyDocumentTheme",
                "applyHostStyleVariables",
                "applyHostFonts",
                "getDocumentTheme",
            }:
                pairs.append(f"{exported_name}: {local_name}")
        replacement = "window.__MCP_EXT_APPS__ = { " + ", ".join(pairs) + " };\n"
        vendor_js = vendor_js[: m.start()] + replacement
    else:
        raise RuntimeError("Unexpected export format in ui/vendor/app-with-deps.js")

    # Escape accidental closing script tags inside bundled JS strings
    vendor_js_safe = vendor_js.replace("</script>", "<\\/script>").replace("</SCRIPT>", "<\\/SCRIPT>")

    placeholder = "/*__EXT_APPS_BUNDLE__*/"
    if placeholder not in html:
        raise RuntimeError("Placeholder /*__EXT_APPS_BUNDLE__*/ missing in ui/app.html")
    return html.replace(placeholder, vendor_js_safe, 1)


def _tool_definitions() -> list[dict[str, Any]]:
    app_only = {"ui": {"visibility": ["app"]}}
    pane_meta = {
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "对话工作台", "hideFloatingComposer": True},
                {"type": "global", "title": "对话工作台"},
            ]
        },
    }

    return [
        # ---------------- Model-visible tools (6) ----------------
        {
            "name": "open_workbench",
            "title": "对话工作台",
            "description": "打开 Antigravity 对话工作台（树状对话管理、长对话大纲目录、本地跨会话记忆与一键交接）。所有参数均可选。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tab": {
                        "type": "string",
                        "enum": ["tree", "outline", "memory"],
                        "description": "默认打开的标签页：tree（树状对话）、outline（对话大纲）、memory（跨会话记忆）。",
                    },
                    "conversation_id": {
                        "type": "string",
                        "description": "可选：指定要查看大纲的对话 ID。",
                    },
                },
            },
            "_meta": pane_meta,
        },
        {
            "name": "save_memory",
            "title": "保存跨会话记忆",
            "description": "将重要决策、进度、踩坑、笔记或交接摘要保存到本地 SQLite 跨会话记忆库，新开对话时可自动召回。",
            "inputSchema": {
                "type": "object",
                "required": ["title", "content"],
                "properties": {
                    "title": {"type": "string", "description": "记忆标题（简明扼要）。"},
                    "content": {"type": "string", "description": "记忆正文内容。"},
                    "category": {
                        "type": "string",
                        "enum": ["handoff", "decision", "progress", "pitfall", "note"],
                        "description": "分类：handoff(交接) / decision(决策) / progress(进度) / pitfall(踩坑) / note(笔记)。",
                    },
                    "tags": {"type": "string", "description": "逗号分隔的标签。"},
                    "project_key": {"type": "string", "description": "关联项目/工作区路径。"},
                    "conversation_id": {"type": "string", "description": "来源对话 ID。"},
                    "files_touched": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "关联修改的文件路径列表。",
                    },
                    "pinned": {"type": "boolean", "description": "是否置顶（置顶记忆会在新对话开始时优先召回）。"},
                    "export_markdown_path": {"type": "string", "description": "可选：同时导出为 Markdown 文件的绝对路径。"},
                },
            },
        },
        {
            "name": "search_memory",
            "title": "搜索跨会话记忆",
            "description": "使用本地 FTS5 + 中文子串混合检索历史保存的跨会话记忆（支持中英文关键词、分类与项目过滤）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词（留空则返回最近记忆）。"},
                    "category": {
                        "type": "string",
                        "enum": ["all", "handoff", "decision", "progress", "pitfall", "note"],
                    },
                    "project_key": {"type": "string", "description": "按工作区路径过滤。"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 15。"},
                },
            },
        },
        {
            "name": "get_conversation_outline",
            "title": "获取对话大纲",
            "description": "解析指定对话（默认当前或最近活跃对话）的 transcript.jsonl，返回每轮提问、核心要点、工具调用次数与上下文健康度。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "对话 ID，省略则使用当前或最近更新的对话。"},
                },
            },
        },
        {
            "name": "create_handoff",
            "title": "生成并保存交接摘要",
            "description": "将当前长对话浓缩为置顶交接记忆（可选导出 Markdown 文件），返回可直接用于新对话启动的交接提示词。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "来源对话 ID。"},
                    "title": {"type": "string", "description": "交接标题（可选）。"},
                    "content": {"type": "string", "description": "自定义交接正文（省略则自动从对话大纲提取）。"},
                    "project_key": {"type": "string", "description": "所属工作区路径。"},
                    "export_markdown_path": {"type": "string", "description": "可选：同时写入该 Markdown 文件路径。"},
                },
            },
        },
        {
            "name": "organize_conversation",
            "title": "整理对话归类",
            "description": "将对话归入指定多级文件夹（自动创建不存在的目录，如 '研究项目/核心设计'），记录备注，并在可用时同步重命名/标签/置顶/星标/归档到 Antigravity。",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id"],
                "properties": {
                    "conversation_id": {"type": "string"},
                    "folder_path": {"type": "string", "description": "多级文件夹路径，例如 '研究项目/核心设计'。"},
                    "custom_note": {"type": "string", "description": "本地自定义备注。"},
                    "title": {"type": "string", "description": "可选：重命名对话标题。"},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "可选：替换标签列表。"},
                    "pinned": {"type": "boolean"},
                    "starred": {"type": "boolean"},
                    "archived": {"type": "boolean"},
                },
            },
        },
        {
            "name": "save_outline_graph",
            "title": "保存对话分支大纲图",
            "description": "将语义梳理后的对话话题分支结构（分支列表 + 每轮节点的所属分支、父节点、关系类型、短标签、状态和交叉关联）持久化保存，用于「分支网图」交互视图。",
            "inputSchema": {
                "type": "object",
                "required": ["branches", "nodes"],
                "properties": {
                    "conversation_id": {"type": "string", "description": "目标对话 ID，省略则使用当前或最近更新的对话。"},
                    "branches": {
                        "type": "array",
                        "description": "话题分支列表（有且仅有一个 is_trunk=true 的主干分支）。",
                        "items": {
                            "type": "object",
                            "required": ["id", "name"],
                            "properties": {
                                "id": {"type": "string"},
                                "name": {"type": "string"},
                                "color": {"type": "string"},
                                "description": {"type": "string"},
                                "is_trunk": {"type": "boolean"},
                                "status": {"type": "string", "enum": ["active", "merged", "closed", "abandoned"]},
                            },
                        },
                    },
                    "nodes": {
                        "type": "array",
                        "description": "每一轮（#1, #2...）的分支节点定义。",
                        "items": {
                            "type": "object",
                            "required": ["turn_index", "branch_id", "relation", "short_label"],
                            "properties": {
                                "turn_index": {"type": "integer"},
                                "branch_id": {"type": "string"},
                                "parent_turn": {"type": ["integer", "null"]},
                                "relation": {"type": "string", "enum": ["root", "follow_up", "branch_from", "new_topic", "merge_back", "pivot"]},
                                "short_label": {"type": "string"},
                                "status": {"type": "string", "enum": ["exploring", "decided", "revisit", "deferred", "abandoned"]},
                                "merged_from_turns": {"type": "array", "items": {"type": "integer"}},
                                "related_turns": {"type": "array", "items": {"type": "integer"}},
                                "note": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
        # ---------------- App-only tools (UI <-> Server) ----------------
        {
            "name": "app_get_state",
            "title": "获取工作台状态",
            "description": "App-only: sync ConversationService and return folders, conversations, memories, and capabilities.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sync": {"type": "boolean"},
                    "include_archived": {"type": "boolean"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_get_outline",
            "title": "获取对话大纲详情",
            "description": "App-only: return full outline for a conversation.",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id"],
                "properties": {"conversation_id": {"type": "string"}},
            },
            "_meta": app_only,
        },
        {
            "name": "app_manage_folder",
            "title": "管理文件夹",
            "description": "App-only: create, rename, move, or delete custom tree folders.",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["create", "rename", "move", "delete"]},
                    "folder_id": {"type": "string"},
                    "name": {"type": "string"},
                    "parent_id": {"type": ["string", "null"]},
                    "color": {"type": "string"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_update_conversation",
            "title": "更新对话属性",
            "description": "App-only: update folder, note, title, tags, pinned, starred, or archived.",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id"],
                "properties": {
                    "conversation_id": {"type": "string"},
                    "folder_id": {"type": ["string", "null"]},
                    "custom_note": {"type": "string"},
                    "title": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "pinned": {"type": "boolean"},
                    "starred": {"type": "boolean"},
                    "archived": {"type": "boolean"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_search_memories",
            "title": "检索记忆",
            "description": "App-only: hybrid search memories.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "category": {"type": "string"},
                    "project_key": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_save_memory",
            "title": "保存记忆",
            "description": "App-only: save or edit a memory.",
            "inputSchema": {
                "type": "object",
                "required": ["title", "content"],
                "properties": {
                    "memory_id": {"type": "string"},
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "category": {"type": "string"},
                    "tags": {"type": "string"},
                    "project_key": {"type": "string"},
                    "conversation_id": {"type": "string"},
                    "pinned": {"type": "boolean"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_delete_memory",
            "title": "删除记忆",
            "description": "App-only: delete a memory by ID.",
            "inputSchema": {
                "type": "object",
                "required": ["memory_id"],
                "properties": {"memory_id": {"type": "string"}},
            },
            "_meta": app_only,
        },
        {
            "name": "app_toggle_pin_memory",
            "title": "置顶记忆",
            "description": "App-only: toggle pinned flag on a memory.",
            "inputSchema": {
                "type": "object",
                "required": ["memory_id"],
                "properties": {
                    "memory_id": {"type": "string"},
                    "pinned": {"type": "boolean"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_prepare_handoff",
            "title": "准备交接换新对话",
            "description": "App-only: generate handoff draft, optionally save memory and launch a new conversation via ConversationService.",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id"],
                "properties": {
                    "conversation_id": {"type": "string"},
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "save_memory": {"type": "boolean"},
                    "launch_via_api": {"type": "boolean"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_save_graph_node",
            "title": "更新分支节点",
            "description": "App-only: update a single turn node in a conversation's branch graph and persist.",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id", "turn_index"],
                "properties": {
                    "conversation_id": {"type": "string"},
                    "turn_index": {"type": "integer"},
                    "branch_id": {"type": "string"},
                    "parent_turn": {"type": ["integer", "null"]},
                    "relation": {"type": "string"},
                    "short_label": {"type": "string"},
                    "status": {"type": "string"},
                    "merged_from_turns": {"type": "array", "items": {"type": "integer"}},
                    "related_turns": {"type": "array", "items": {"type": "integer"}},
                    "note": {"type": "string"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_manage_graph_branch",
            "title": "管理话题分支",
            "description": "App-only: create, rename, recolor, set_status, merge_to_trunk, or delete a branch.",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id", "action"],
                "properties": {
                    "conversation_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["create", "rename", "recolor", "set_status", "merge_to_trunk", "delete"]},
                    "branch_id": {"type": "string"},
                    "name": {"type": "string"},
                    "color": {"type": "string"},
                    "status": {"type": "string", "enum": ["active", "merged", "closed", "abandoned"]},
                    "target_turn": {"type": "integer"},
                    "description": {"type": "string"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_reset_graph",
            "title": "重置分支图",
            "description": "App-only: delete saved graph and recompute automatically.",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id"],
                "properties": {"conversation_id": {"type": "string"}},
            },
            "_meta": app_only,
        },
        {
            "name": "app_poll_active",
            "title": "检测当前主窗口对话",
            "description": "App-only: fast read-only check returning the freshest active conversation ID and transcript stats.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "host_conversation_id": {"type": "string"},
                },
            },
            "_meta": app_only,
        },
        {
            "name": "app_save_branch_memory",
            "title": "保存整条分支为记忆",
            "description": "App-only: compile a topic branch's turns into a structured progress/handoff memory.",
            "inputSchema": {
                "type": "object",
                "required": ["conversation_id", "branch_id"],
                "properties": {
                    "conversation_id": {"type": "string"},
                    "branch_id": {"type": "string"},
                    "category": {"type": "string"},
                    "pinned": {"type": "boolean"},
                },
            },
            "_meta": app_only,
        },
    ]


class WorkbenchServer:
    def __init__(self, plugin_root: Path, data_dir: Path) -> None:
        self.plugin_root = plugin_root
        self.store = WorkbenchStore(data_dir)
        self.client = ConversationServiceClient(timeout=4.0)
        self.active_conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or ""

    def _sync_live(self) -> tuple[bool, str]:
        if not self.client.is_available():
            return False, "未检测到 ANTIGRAVITY_LS_ADDRESS，当前使用本地缓存与 transcript 扫描模式"
        ok, data = self.client.list_conversations(page_size=100, include_archived=True, max_pages=3)
        if ok and isinstance(data, list):
            self.store.upsert_conversation_cache(data)
            return True, f"已同步 {len(data)} 条会话"
        return False, f"实时同步失败：{data}"

    def _detect_active_conversation(self, host_conv_id: str = "") -> dict[str, Any]:
        """Fast local detection of the active main-window conversation."""
        def _stats_for(cid: str) -> tuple[int, int, int]:
            p = resolve_transcript_path(cid)
            if p is None:
                return 0, 0, 0
            try:
                st = p.stat()
                return st.st_mtime_ns, 0, 0
            except OSError:
                return 0, 0, 0

        if host_conv_id and host_conv_id.strip():
            cid = host_conv_id.strip()
            mtime_ns, _, _ = _stats_for(cid)
            return {"conversation_id": cid, "mtime_ns": mtime_ns, "source": "host"}

        kv = self.store.get_kv("last_active_conversation_id")
        kv_cid = (kv or {}).get("value") or ""
        kv_ts = (kv or {}).get("updated_at") or ""

        top_list = discover_local_transcripts(limit=3)
        top_tr = top_list[0] if top_list else None
        top_cid = str((top_tr or {}).get("conversation_id") or "")
        top_ts = str((top_tr or {}).get("update_time") or "")

        chosen_cid = ""
        source = "env"
        if kv_cid and top_cid:
            # Prefer hook-recorded active conversation when its timestamp is >= freshest transcript
            if kv_ts >= top_ts:
                chosen_cid, source = kv_cid, "hook"
            else:
                chosen_cid, source = top_cid, "transcript"
        elif kv_cid:
            chosen_cid, source = kv_cid, "hook"
        elif top_cid:
            chosen_cid, source = top_cid, "transcript"
        elif self.active_conv_id:
            chosen_cid, source = self.active_conv_id, "env"

        mtime_ns = 0
        turn_count = 0
        step_count = 0
        if chosen_cid:
            matched_tr = next((x for x in top_list if x["conversation_id"] == chosen_cid), None)
            p = resolve_transcript_path(chosen_cid)
            if p is not None:
                try:
                    mtime_ns = p.stat().st_mtime_ns
                except OSError:
                    pass
            if matched_tr:
                turn_count = int(matched_tr.get("turn_count") or 0)
                step_count = int(matched_tr.get("step_count") or 0)

        return {
            "conversation_id": chosen_cid,
            "mtime_ns": mtime_ns,
            "turn_count": turn_count,
            "step_count": step_count,
            "source": source,
        }

    def _get_snapshot(
        self,
        *,
        sync: bool = True,
        include_archived: bool = True,
        tab: str = "tree",
        conversation_id: str = "",
    ) -> dict[str, Any]:
        synced, sync_note = self._sync_live() if sync else (self.client.is_available(), "使用本地缓存")
        convs = self.store.list_merged_conversations(
            include_archived=include_archived,
            scan_transcripts=True,
            transcript_limit=80,
        )
        folders = self.store.list_folders()
        memories = self.store.search_memories("", limit=60)

        detected = self._detect_active_conversation()
        target_conv = conversation_id or detected["conversation_id"]
        if not target_conv and convs:
            target_conv = convs[0]["id"]

        workspaces = sorted(
            {
                c["workspace_name"]
                for c in convs
                if c.get("workspace_name")
            }
        )
        all_tags = sorted(
            {
                str(t)
                for c in convs
                for t in (c.get("tags") or [])
                if str(t).strip()
            }
        )

        return {
            "tab": tab or "tree",
            "active_conversation_id": target_conv,
            "current_env_conversation_id": self.active_conv_id,
            "can_live_sync": synced,
            "sync_note": sync_note,
            "folders": folders,
            "conversations": convs[:120],
            "memories": memories,
            "workspaces": workspaces,
            "tags": all_tags,
            "stats": {
                "total_conversations": len(convs),
                "archived_conversations": sum(1 for c in convs if c.get("archived")),
                "total_folders": len(folders),
                "total_memories": len(memories),
                "pinned_memories": sum(1 for m in memories if m.get("pinned")),
            },
        }

    def _resolve_default_conv_id(self, requested: str) -> str:
        if requested and requested.strip():
            return requested.strip()
        detected = self._detect_active_conversation()
        if detected["conversation_id"]:
            return detected["conversation_id"]
        convs = self.store.list_merged_conversations(include_archived=True, scan_transcripts=True, transcript_limit=5)
        return convs[0]["id"] if convs else ""

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        args = args or {}
        try:
            # --- Model-visible tools ---
            if name == "open_workbench":
                tab = str(args.get("tab") or "tree")
                conv_id = str(args.get("conversation_id") or "")
                snap = self._get_snapshot(sync=True, include_archived=True, tab=tab, conversation_id=conv_id)
                st = snap["stats"]
                summary = (
                    f"已打开对话工作台：共 {st['total_conversations']} 条对话（{st['total_folders']} 个自定义文件夹）、"
                    f"{st['total_memories']} 条跨会话记忆（{st['pinned_memories']} 条置顶）。"
                )
                return _text_result(summary, snap)

            if name == "save_memory":
                mem = self.store.save_memory(
                    title=str(args.get("title") or ""),
                    content=str(args.get("content") or ""),
                    category=str(args.get("category") or "note"),
                    tags=args.get("tags") or "",
                    project_key=str(args.get("project_key") or os.environ.get("ANTIGRAVITY_PROJECT_ID") or ""),
                    conversation_id=str(args.get("conversation_id") or self.active_conv_id or ""),
                    files_touched=args.get("files_touched") or [],
                    pinned=bool(args.get("pinned", False)),
                )
                export_path = str(args.get("export_markdown_path") or "").strip()
                exported_to = ""
                if export_path:
                    p = Path(os.path.expanduser(export_path))
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(f"# {mem['title']}\n\n{mem['content']}\n", encoding="utf-8")
                    exported_to = str(p)
                msg = f"已保存记忆 `{mem['id']}`：[{mem['category']}] {mem['title']}"
                if exported_to:
                    msg += f"（并导出到 {exported_to}）"
                return _text_result(msg, {"memory": mem, "exported_to": exported_to})

            if name == "search_memory":
                items = self.store.search_memories(
                    str(args.get("query") or ""),
                    category=args.get("category"),
                    project_key=args.get("project_key"),
                    limit=int(args.get("limit") or 15),
                )
                if not items:
                    return _text_result("未检索到匹配的跨会话记忆。", {"memories": []})
                lines = [f"检索到 {len(items)} 条相关记忆："]
                for m in items:
                    pin = "★" if m["pinned"] else ""
                    preview = " ".join(m["content"].split())[:160]
                    lines.append(f"- {pin}[{m['category']}] **{m['title']}** (`{m['id']}`)：{preview}")
                return _text_result("\n".join(lines), {"memories": items})

            if name == "get_conversation_outline":
                cid = self._resolve_default_conv_id(str(args.get("conversation_id") or ""))
                outline = parse_transcript_outline(cid)
                if not outline["exists"]:
                    return _text_result(f"未找到对话 `{cid}` 的 transcript.jsonl。", outline, is_error=True)
                saved_graph = self.store.get_conversation_graph(cid)
                graph = normalize_and_merge_graph(saved_graph, outline)
                outline["graph"] = graph
                h = outline["health"]
                lines = [
                    f"对话 `{cid}` 大纲（{outline['turn_count']} 轮 / {outline['step_count']} 步 / "
                    f"{outline['latest_input_tokens']:,} input tokens · 健康度：{h['label']} · 分支数：{len(graph['branches'])} · 来源：{graph['source']}）",
                    f"建议：{h['hint']}",
                    "",
                    "话题分支：",
                ]
                for b in graph["branches"]:
                    bt = [str(n["turn_index"]) for n in graph["nodes"] if n["branch_id"] == b["id"]]
                    lines.append(f"- {b['name']}（`{b['id']}`）：轮次 {', '.join('#' + x for x in bt) if bt else '无'}")
                lines.append("")
                for t in outline["turns"]:
                    lines.append(f"{t['turn_index']}. **{t['user_preview']}**（工具 {t['tool_calls']} 次）")
                    if t["headings"]:
                        lines.append("   - 要点：" + "；".join(t["headings"][:4]))
                return _text_result("\n".join(lines), outline)

            if name == "save_outline_graph":
                cid = self._resolve_default_conv_id(str(args.get("conversation_id") or ""))
                outline = parse_transcript_outline(cid)
                if not outline["exists"]:
                    return _text_result(f"未找到对话 `{cid}` 的 transcript.jsonl。", is_error=True)
                raw_branches = args.get("branches") or []
                raw_nodes = args.get("nodes") or []
                # Normalize AI graph and merge any turns omitted by the caller
                candidate = {"branches": raw_branches, "nodes": raw_nodes, "source": "ai"}
                merged = normalize_and_merge_graph(candidate, outline, force_source="ai")
                saved = self.store.save_conversation_graph(cid, merged, source="ai")
                return _text_result(
                    f"已保存对话 `{cid}` 的分支大纲图（{len(saved['branches'])} 个分支，{len(saved['nodes'])} 个节点，{len(saved['edges'])} 条关系边）。",
                    {"graph": saved},
                )

            if name == "create_handoff":
                cid = self._resolve_default_conv_id(str(args.get("conversation_id") or ""))
                draft = _build_handoff_draft(self.store, cid, str(args.get("title") or ""))
                final_title = str(args.get("title") or draft["title"]).strip()
                final_content = str(args.get("content") or draft["content"]).strip()
                project_key = str(args.get("project_key") or draft["project_key"] or "")
                mem = self.store.save_memory(
                    title=final_title,
                    content=final_content,
                    category="handoff",
                    tags="handoff,交接",
                    project_key=project_key,
                    conversation_id=cid,
                    pinned=True,
                )
                export_path = str(args.get("export_markdown_path") or "").strip()
                exported_to = ""
                if export_path:
                    p = Path(os.path.expanduser(export_path))
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(final_content + "\n", encoding="utf-8")
                    exported_to = str(p)
                msg = (
                    f"已保存置顶交接记忆 `{mem['id']}`：{final_title}"
                    + (f"\n已导出文件：{exported_to}" if exported_to else "")
                    + "\n\n---\n"
                    + final_content
                )
                return _text_result(msg, {"memory": mem, "handoff_prompt": final_content, "exported_to": exported_to})

            if name == "organize_conversation":
                cid = str(args.get("conversation_id") or "").strip()
                if not cid:
                    return _text_result("缺少 conversation_id", is_error=True)
                folder_id: Any = ...
                if args.get("folder_path"):
                    folder_id = self.store.ensure_folder_path(str(args["folder_path"]))
                custom_note: Any = args["custom_note"] if "custom_note" in args else ...
                self.store.upsert_conversation_meta(cid, folder_id=folder_id, custom_note=custom_note)

                ann: dict[str, Any] = {}
                for k in ("title", "tags", "pinned", "starred", "archived"):
                    if k in args and args[k] is not None:
                        ann[k] = args[k]
                api_synced = False
                api_note = ""
                if ann:
                    self.store.update_local_cache_annotations(cid, ann)
                    if self.client.is_available():
                        ok, resp = self.client.update_conversation(cid, ann)
                        api_synced = ok
                        api_note = "已同步到 Antigravity" if ok else f"本地已更新，但同步失败：{resp}"
                    else:
                        api_note = "本地已更新（当前无实时 API 连接）"
                return _text_result(
                    f"已整理对话 `{cid}`。" + (f" {api_note}" if api_note else ""),
                    {"conversation_id": cid, "folder_id": None if folder_id is ... else folder_id, "api_synced": api_synced, "note": api_note},
                )

            # --- App-only tools ---
            if name == "app_get_state":
                snap = self._get_snapshot(
                    sync=bool(args.get("sync", True)),
                    include_archived=bool(args.get("include_archived", True)),
                )
                return _text_result(snap["sync_note"], snap)

            if name == "app_get_outline":
                cid = str(args.get("conversation_id") or "")
                outline = parse_transcript_outline(cid)
                if outline["exists"]:
                    saved_graph = self.store.get_conversation_graph(cid)
                    outline["graph"] = normalize_and_merge_graph(saved_graph, outline)
                else:
                    outline["graph"] = {"conversation_id": cid, "source": "auto", "branches": [], "nodes": [], "edges": []}
                return _text_result(f"大纲：{outline['turn_count']} 轮", outline)

            if name == "app_manage_folder":
                action = str(args.get("action") or "")
                if action == "create":
                    fld = self.store.create_folder(
                        str(args.get("name") or ""),
                        parent_id=args.get("parent_id") or None,
                        color=str(args.get("color") or ""),
                    )
                    return _text_result(f"已创建文件夹 {fld['name']}", {"folder": fld, "folders": self.store.list_folders()})
                if action == "rename":
                    fld = self.store.rename_folder(str(args.get("folder_id") or ""), str(args.get("name") or ""))
                    return _text_result(f"已重命名为 {fld['name']}", {"folder": fld, "folders": self.store.list_folders()})
                if action == "move":
                    fld = self.store.move_folder(str(args.get("folder_id") or ""), args.get("parent_id") or None)
                    return _text_result("已移动文件夹", {"folder": fld, "folders": self.store.list_folders()})
                if action == "delete":
                    info = self.store.delete_folder(str(args.get("folder_id") or ""))
                    return _text_result("已删除文件夹", {"deleted": info, "folders": self.store.list_folders()})
                return _text_result(f"未知操作：{action}", is_error=True)

            if name == "app_update_conversation":
                cid = str(args.get("conversation_id") or "").strip()
                if not cid:
                    return _text_result("缺少 conversation_id", is_error=True)
                folder_id = args["folder_id"] if "folder_id" in args else ...
                custom_note = args["custom_note"] if "custom_note" in args else ...
                if folder_id is not ... or custom_note is not ...:
                    self.store.upsert_conversation_meta(cid, folder_id=folder_id, custom_note=custom_note)
                ann = {k: args[k] for k in ("title", "tags", "pinned", "starred", "archived") if k in args and args[k] is not None}
                api_synced = False
                api_error = ""
                if ann:
                    self.store.update_local_cache_annotations(cid, ann)
                    if self.client.is_available():
                        ok, resp = self.client.update_conversation(cid, ann)
                        api_synced = ok
                        if not ok:
                            api_error = str(resp)
                return _text_result("已更新对话属性", {"conversation_id": cid, "api_synced": api_synced, "api_error": api_error})

            if name == "app_search_memories":
                items = self.store.search_memories(
                    str(args.get("query") or ""),
                    category=args.get("category"),
                    project_key=args.get("project_key"),
                    limit=int(args.get("limit") or 60),
                )
                return _text_result(f"{len(items)} 条记忆", {"memories": items})

            if name == "app_save_memory":
                mem = self.store.save_memory(
                    memory_id=args.get("memory_id") or None,
                    title=str(args.get("title") or ""),
                    content=str(args.get("content") or ""),
                    category=str(args.get("category") or "note"),
                    tags=str(args.get("tags") or ""),
                    project_key=str(args.get("project_key") or ""),
                    conversation_id=str(args.get("conversation_id") or ""),
                    pinned=bool(args.get("pinned", False)),
                )
                return _text_result("已保存记忆", {"memory": mem})

            if name == "app_delete_memory":
                deleted = self.store.delete_memory(str(args.get("memory_id") or ""))
                return _text_result("已删除记忆" if deleted else "记忆不存在", {"deleted": deleted})

            if name == "app_toggle_pin_memory":
                mem = self.store.toggle_pin_memory(
                    str(args.get("memory_id") or ""),
                    pinned=args["pinned"] if "pinned" in args else None,
                )
                return _text_result("已更新置顶状态", {"memory": mem})

            if name == "app_prepare_handoff":
                cid = str(args.get("conversation_id") or "").strip()
                draft = _build_handoff_draft(self.store, cid, str(args.get("title") or ""))
                if args.get("title"):
                    draft["title"] = str(args["title"]).strip()
                if args.get("content"):
                    draft["content"] = str(args["content"]).strip()
                saved_mem = None
                if args.get("save_memory"):
                    saved_mem = self.store.save_memory(
                        title=draft["title"],
                        content=draft["content"],
                        category="handoff",
                        tags="handoff,交接",
                        project_key=draft.get("project_key") or "",
                        conversation_id=cid,
                        pinned=True,
                    )
                launched = False
                new_conv_id = ""
                launch_error = ""
                if args.get("launch_via_api"):
                    if self.client.is_available():
                        ok, resp = self.client.create_conversation(
                            title=draft["title"],
                            prompt_text=draft["content"],
                            project_id=draft.get("project_id") or None,
                            tags=list(draft.get("tags") or []) or None,
                        )
                        if ok and isinstance(resp, dict):
                            launched = True
                            new_conv_id = str((resp.get("conversation") or {}).get("id") or "")
                        else:
                            launch_error = str(resp)
                    else:
                        launch_error = "当前环境无 ConversationService 连接，请复制提示词后手动开启新对话"
                draft["saved_memory"] = saved_mem
                draft["launched"] = launched
                draft["new_conversation_id"] = new_conv_id
                draft["launch_error"] = launch_error
                return _text_result(draft["title"], draft)

            if name == "app_save_graph_node":
                cid = str(args.get("conversation_id") or "").strip()
                ti = int(args.get("turn_index") or 0)
                if not cid or ti <= 0:
                    return _text_result("缺少 conversation_id 或 turn_index", is_error=True)
                outline = parse_transcript_outline(cid)
                current = normalize_and_merge_graph(self.store.get_conversation_graph(cid), outline)
                nodes = [dict(n) for n in current["nodes"]]
                target = next((n for n in nodes if int(n["turn_index"]) == ti), None)
                if target is None:
                    return _text_result(f"未找到节点 #{ti}", is_error=True)
                for field in ("branch_id", "parent_turn", "relation", "short_label", "status", "merged_from_turns", "related_turns", "note"):
                    if field in args:
                        target[field] = args[field]
                sanitized = _sanitize_graph(cid, current["branches"], nodes, source="user")
                saved = self.store.save_conversation_graph(cid, sanitized, source="user")
                return _text_result(f"已更新节点 #{ti}", {"graph": saved})

            if name == "app_manage_graph_branch":
                cid = str(args.get("conversation_id") or "").strip()
                action = str(args.get("action") or "").strip()
                if not cid or not action:
                    return _text_result("缺少 conversation_id 或 action", is_error=True)
                outline = parse_transcript_outline(cid)
                current = normalize_and_merge_graph(self.store.get_conversation_graph(cid), outline)
                branches = [dict(b) for b in current["branches"]]
                nodes = [dict(n) for n in current["nodes"]]

                if action == "create":
                    bname = str(args.get("name") or "").strip()
                    if not bname:
                        return _text_result("分支名称不能为空", is_error=True)
                    bid = _next_branch_id(branches)
                    color = str(args.get("color") or _pick_color(len(branches)))
                    branches.append({"id": bid, "name": bname, "color": color, "description": str(args.get("description") or "")})
                    sanitized = _sanitize_graph(cid, branches, nodes, source="user")
                    saved = self.store.save_conversation_graph(cid, sanitized, source="user")
                    return _text_result(f"已新建分支 {bname}", {"graph": saved, "branch_id": bid})

                bid = str(args.get("branch_id") or "").strip()
                target_b = next((b for b in branches if b["id"] == bid), None)
                if target_b is None:
                    return _text_result("分支不存在", is_error=True)

                if action == "rename":
                    new_name = str(args.get("name") or "").strip()
                    if not new_name:
                        return _text_result("新名称不能为空", is_error=True)
                    target_b["name"] = new_name[:40]
                    if "description" in args:
                        target_b["description"] = str(args.get("description") or "")[:160]
                elif action == "recolor":
                    color = str(args.get("color") or "").strip()
                    if color:
                        target_b["color"] = color
                elif action == "set_status":
                    if target_b.get("is_trunk"):
                        return _text_result("主干分支始终保持活跃状态", is_error=True)
                    st = str(args.get("status") or "").strip()
                    if st not in ("active", "merged", "closed", "abandoned"):
                        return _text_result(f"无效分支状态：{st}", is_error=True)
                    target_b["status"] = st
                elif action == "merge_to_trunk":
                    if target_b.get("is_trunk"):
                        return _text_result("主干分支无需汇回自身", is_error=True)
                    trunk_id = next((b["id"] for b in branches if b.get("is_trunk")), branches[0]["id"])
                    b_nodes = [n for n in nodes if n["branch_id"] == bid]
                    if not b_nodes:
                        target_b["status"] = "closed"
                    else:
                        leaf_ti = int(b_nodes[-1]["turn_index"])
                        trunk_candidates = [n for n in nodes if n["branch_id"] == trunk_id and int(n["turn_index"]) > leaf_ti]
                        req_target = args.get("target_turn")
                        target_node = None
                        if req_target is not None:
                            target_node = next((n for n in nodes if int(n["turn_index"]) == int(req_target) and int(n["turn_index"]) > leaf_ti), None)
                        if target_node is None and trunk_candidates:
                            target_node = trunk_candidates[0]
                        target_b["status"] = "merged"
                        if target_node is not None:
                            mf = list(target_node.get("merged_from_turns") or [])
                            if leaf_ti not in mf:
                                mf.append(leaf_ti)
                            target_node["merged_from_turns"] = mf
                            if target_node.get("relation") == "follow_up":
                                target_node["relation"] = "merge_back"
                elif action == "delete":
                    if target_b.get("is_trunk"):
                        return _text_result("主干分支不可删除", is_error=True)
                    if len(branches) <= 1:
                        return _text_result("至少需要保留一个分支", is_error=True)
                    branches = [b for b in branches if b["id"] != bid]
                    fallback_id = next((b["id"] for b in branches if b.get("is_trunk")), branches[0]["id"])
                    for n in nodes:
                        if n.get("branch_id") == bid:
                            n["branch_id"] = fallback_id
                else:
                    return _text_result(f"未知操作：{action}", is_error=True)

                sanitized = _sanitize_graph(cid, branches, nodes, source="user")
                saved = self.store.save_conversation_graph(cid, sanitized, source="user")
                return _text_result("已更新分支", {"graph": saved})

            if name == "app_reset_graph":
                cid = str(args.get("conversation_id") or "").strip()
                if not cid:
                    return _text_result("缺少 conversation_id", is_error=True)
                self.store.delete_conversation_graph(cid)
                outline = parse_transcript_outline(cid)
                fresh = analyze_conversation_graph(outline)
                return _text_result("已重置为自动分析分支图", {"graph": fresh})

            if name == "app_poll_active":
                info = self._detect_active_conversation(str(args.get("host_conversation_id") or ""))
                return _text_result(info["conversation_id"] or "", info)

            if name == "app_save_branch_memory":
                cid = str(args.get("conversation_id") or "").strip()
                bid = str(args.get("branch_id") or "").strip()
                outline = parse_transcript_outline(cid)
                graph = normalize_and_merge_graph(self.store.get_conversation_graph(cid), outline)
                branch = next((b for b in graph["branches"] if b["id"] == bid), None)
                if not branch:
                    return _text_result("分支不存在", is_error=True)
                turn_map = {int(t["turn_index"]): t for t in outline.get("turns") or []}
                branch_nodes = [n for n in graph["nodes"] if n["branch_id"] == bid]
                lines = [
                    f"# 分支记忆：{branch['name']}",
                    f"- 来源对话：`{cid}`",
                    f"- 包含轮次：{', '.join('#' + str(n['turn_index']) for n in branch_nodes) or '无'}",
                    "",
                ]
                for n in branch_nodes:
                    t = turn_map.get(int(n["turn_index"])) or {}
                    lines.append(f"## #{n['turn_index']} {n['short_label']}（{n['status']}）")
                    if t.get("user_preview"):
                        lines.append(f"- 提问：{t['user_preview']}")
                    if t.get("headings"):
                        lines.append("- 要点：" + "；".join(t["headings"][:4]))
                    if t.get("assistant_preview"):
                        lines.append(f"- 摘要：{t['assistant_preview'][:260]}")
                    if n.get("note"):
                        lines.append(f"- 备注：{n['note']}")
                    lines.append("")
                convs = self.store.list_merged_conversations(include_archived=True, scan_transcripts=False)
                cinfo = next((c for c in convs if c["id"] == cid), None)
                mem = self.store.save_memory(
                    title=f"分支：{branch['name']}",
                    content="\n".join(lines).strip(),
                    category=str(args.get("category") or "progress"),
                    tags=f"分支记忆,{branch['name']}",
                    project_key=(cinfo or {}).get("workspace_path") or "",
                    conversation_id=cid,
                    pinned=bool(args.get("pinned", False)),
                )
                return _text_result("已保存整条分支为记忆", {"memory": mem})

            return _text_result(f"未知工具：{name}", is_error=True)
        except Exception as exc:
            _log(f"Tool error ({name}): {exc}\n{traceback.format_exc()}")
            return _text_result(f"执行失败：{exc}", {"error": str(exc)}, is_error=True)

    def handle_request(self, req: dict[str, Any]) -> Optional[dict[str, Any]]:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no id and expect no response
        if req_id is None:
            return None

        def ok_resp(result: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        def err_resp(code: int, message: str) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

        if method == "initialize":
            proto = str(params.get("protocolVersion") or "2025-03-26")
            return ok_resp(
                {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {},
                        "resources": {},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                }
            )

        if method == "ping":
            return ok_resp({})

        if method == "tools/list":
            return ok_resp({"tools": _tool_definitions()})

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            return ok_resp(self.call_tool(tool_name, tool_args))

        if method == "resources/list":
            return ok_resp(
                {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "对话工作台",
                            "description": "Antigravity 树状对话管理、长对话大纲与本地跨会话记忆界面",
                            "mimeType": APP_MIME,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                }
            )

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri != APP_URI:
                return err_resp(-32002, f"Resource not found: {uri}")
            try:
                html = _build_inline_html(self.plugin_root)
            except Exception as exc:
                _log(f"Failed to build app HTML: {exc}")
                return err_resp(-32603, f"Failed to load UI resource: {exc}")
            return ok_resp(
                {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": APP_MIME,
                            "text": html,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                }
            )

        return err_resp(-32601, f"Method not found: {method}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin-root", default=str(_PLUGIN_ROOT_DEFAULT))
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("PLUGIN_DATA")
        or str(Path.home() / ".gemini" / "antigravity" / "plugin_data" / "conversation-workbench"),
    )
    args = parser.parse_args()

    server = WorkbenchServer(Path(args.plugin_root), Path(args.data_dir))
    _log(f"Started server (data_dir={args.data_dir}, live_api={server.client.is_available()})")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _log(f"Invalid JSON input: {exc}")
            continue
        if not isinstance(req, dict):
            continue
        resp = server.handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
