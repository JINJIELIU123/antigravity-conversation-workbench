"""Documented Antigravity ConversationService client and transcript.jsonl parser."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Tuple

BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_STRIP_BLOCKS_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.DOTALL,
)
_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,4}\s+(.+?)\s*$", re.MULTILINE)
_QUOTE_BLOCK_RE = re.compile(
    r"@\[Quote\]\s+is\s+a\s+\[Text Block\]:\s*\n(.*?)(?=\n@\[|\n</ADDITIONAL_METADATA>|\Z)",
    re.DOTALL,
)


def extract_quoted_blocks(raw_content: str, max_items: int = 5) -> list[str]:
    """Extract @[Quote] text blocks from Antigravity's ADDITIONAL_METADATA section."""
    if not raw_content:
        return []
    blocks: list[str] = []
    for m in _QUOTE_BLOCK_RE.finditer(raw_content):
        txt = m.group(1).strip()
        if txt:
            blocks.append(txt[:500])
        if len(blocks) >= max_items:
            break
    return blocks


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def extract_clean_user_text(raw_content: str) -> str:
    """Extract clean user request text without Antigravity XML wrappers."""
    if not raw_content:
        return ""
    match = _USER_REQUEST_RE.search(raw_content)
    if match:
        text = match.group(1)
    else:
        text = _STRIP_BLOCKS_RE.sub("", raw_content)
    # Collapse excessive blank lines while preserving user formatting
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def extract_headings(text: str, max_items: int = 6) -> list[str]:
    """Extract markdown headings from an assistant response as concise takeaways."""
    if not text:
        return []
    headings: list[str] = []
    seen: set[str] = set()
    for m in _MD_HEADING_RE.finditer(text):
        h = m.group(1).strip().strip("*`# ")
        if h and h not in seen:
            seen.add(h)
            headings.append(h[:80])
        if len(headings) >= max_items:
            break
    return headings


def resolve_transcript_path(
    conversation_id: str, transcript_path: Optional[str] = None
) -> Optional[Path]:
    if transcript_path:
        p = Path(os.path.expanduser(transcript_path))
        if p.is_file():
            return p
    if not conversation_id:
        return None
    candidate = BRAIN_DIR / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    if candidate.is_file():
        return candidate
    return None


def compute_health(turn_count: int, latest_input_tokens: int) -> dict[str, Any]:
    """Classify conversation context health into good / warning / critical."""
    if turn_count >= 25 or latest_input_tokens >= 150000:
        return {
            "level": "critical",
            "label": "较重",
            "color": "red",
            "hint": "对话已很长，强烈建议一键交接并开新对话以防卡顿",
        }
    if turn_count >= 12 or latest_input_tokens >= 80000:
        return {
            "level": "warning",
            "label": "偏长",
            "color": "amber",
            "hint": "对话偏长，建议适时 /compact 或整理交接摘要",
        }
    return {
        "level": "good",
        "label": "良好",
        "color": "green",
        "hint": "状态良好，可继续流畅对话",
    }


def parse_transcript_outline(
    conversation_id: str, transcript_path: Optional[str] = None
) -> dict[str, Any]:
    """Parse transcript.jsonl into a turn-by-turn outline with context health metrics."""
    path = resolve_transcript_path(conversation_id, transcript_path)
    if path is None:
        return {
            "conversation_id": conversation_id,
            "transcript_path": transcript_path or "",
            "exists": False,
            "turn_count": 0,
            "step_count": 0,
            "latest_input_tokens": 0,
            "total_output_tokens": 0,
            "file_size_bytes": 0,
            "model": "",
            "updated_at": "",
            "health": compute_health(0, 0),
            "turns": [],
        }

    st = path.stat()
    turns: list[dict[str, Any]] = []
    current_turn: Optional[dict[str, Any]] = None
    step_count = 0
    latest_input_tokens = 0
    total_output_tokens = 0
    last_model = ""
    last_ts = ""

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            step_count += 1
            step_type = str(obj.get("type") or "")
            created_at = str(obj.get("created_at") or "")
            if created_at:
                last_ts = created_at

            if obj.get("model"):
                last_model = str(obj["model"])
            in_tok = obj.get("input_tokens")
            if isinstance(in_tok, int) and in_tok > 0:
                latest_input_tokens = in_tok
            out_tok = obj.get("output_tokens")
            if isinstance(out_tok, int) and out_tok > 0:
                total_output_tokens += out_tok

            if step_type == "USER_INPUT":
                if current_turn is not None:
                    turns.append(_finalize_turn(current_turn))
                raw = str(obj.get("content") or "")
                clean = extract_clean_user_text(raw)
                current_turn = {
                    "turn_index": len(turns) + 1,
                    "step_index": obj.get("step_index", step_count - 1),
                    "created_at": created_at,
                    "user_text": clean,
                    "quoted_blocks": extract_quoted_blocks(raw),
                    "tool_call_count": 0,
                    "generic_step_count": 0,
                    "max_input_tokens": 0,
                    "model": "",
                    "assistant_reply": "",
                }
            elif current_turn is not None:
                if isinstance(in_tok, int) and in_tok > current_turn["max_input_tokens"]:
                    current_turn["max_input_tokens"] = in_tok
                if obj.get("model"):
                    current_turn["model"] = str(obj["model"])
                if step_type == "PLANNER_RESPONSE":
                    tcs = obj.get("tool_calls")
                    if isinstance(tcs, list):
                        current_turn["tool_call_count"] += len(tcs)
                    content = obj.get("content")
                    if isinstance(content, str) and content.strip():
                        current_turn["assistant_reply"] = content.strip()
                elif step_type == "GENERIC":
                    current_turn["generic_step_count"] += 1

    if current_turn is not None:
        turns.append(_finalize_turn(current_turn))

    if not last_ts:
        last_ts = (
            datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    return {
        "conversation_id": conversation_id,
        "transcript_path": str(path),
        "exists": True,
        "turn_count": len(turns),
        "step_count": step_count,
        "latest_input_tokens": latest_input_tokens,
        "total_output_tokens": total_output_tokens,
        "file_size_bytes": st.st_size,
        "model": last_model,
        "updated_at": last_ts,
        "health": compute_health(len(turns), latest_input_tokens),
        "turns": turns,
    }


def _finalize_turn(turn: dict[str, Any]) -> dict[str, Any]:
    reply = turn.pop("assistant_reply", "")
    user_text = turn.get("user_text") or ""
    headings = extract_headings(reply, max_items=6)
    preview = re.sub(r"\s+", " ", reply).strip()
    if len(preview) > 360:
        preview = preview[:360] + "…"
    full_capped = reply[:2500] + ("…" if len(reply) > 2500 else "")
    title = re.sub(r"\s+", " ", user_text).strip()
    if len(title) > 90:
        title = title[:90] + "…"
    turn["user_preview"] = title
    turn["user_text"] = user_text[:1800] + ("…" if len(user_text) > 1800 else "")
    turn["assistant_preview"] = preview
    turn["assistant_full"] = full_capped
    turn["headings"] = headings
    turn["tool_calls"] = max(turn.pop("tool_call_count", 0), turn.pop("generic_step_count", 0))
    return turn


def discover_local_transcripts(limit: int = 80) -> list[dict[str, Any]]:
    """Scan local brain directories for transcript.jsonl files (sorted by mtime desc)."""
    if not BRAIN_DIR.is_dir():
        return []
    found: list[tuple[float, str, Path, int]] = []
    try:
        for entry in BRAIN_DIR.iterdir():
            if not entry.is_dir():
                continue
            p = entry / ".system_generated" / "logs" / "transcript.jsonl"
            if p.is_file():
                try:
                    st = p.stat()
                    found.append((st.st_mtime, entry.name, p, st.st_size))
                except OSError:
                    continue
    except OSError:
        return []

    found.sort(key=lambda x: x[0], reverse=True)
    items: list[dict[str, Any]] = []
    for mtime, conv_id, path, size in found[:limit]:
        first_prompt = ""
        turn_count = 0
        step_count = 0
        latest_tokens = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    step_count += 1
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("type") == "USER_INPUT":
                        turn_count += 1
                        if not first_prompt:
                            clean = extract_clean_user_text(str(obj.get("content") or ""))
                            first_prompt = re.sub(r"\s+", " ", clean).strip()[:100]
                    in_tok = obj.get("input_tokens")
                    if isinstance(in_tok, int) and in_tok > 0:
                        latest_tokens = in_tok
        except OSError:
            pass

        items.append(
            {
                "conversation_id": conv_id,
                "transcript_path": str(path),
                "file_size_bytes": size,
                "first_prompt": first_prompt,
                "turn_count": turn_count,
                "step_count": step_count,
                "latest_input_tokens": latest_tokens,
                "update_time": (
                    datetime.fromtimestamp(mtime, tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                ),
            }
        )
    return items


class ConversationServiceClient:
    """Thin HTTP+JSON client for Antigravity's documented ConversationService."""

    def __init__(
        self,
        address: Optional[str] = None,
        csrf_token: Optional[str] = None,
        timeout: float = 4.0,
    ) -> None:
        self.address = (address or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        self.csrf_token = (csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        self.timeout = timeout

    def is_available(self) -> bool:
        return bool(self.address and self.csrf_token)

    def _call(self, method: str, payload: dict[str, Any], timeout: Optional[float] = None) -> Tuple[bool, Any]:
        if not self.is_available():
            return False, "ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN unavailable"
        url = f"http://{self.address}/product.v1.ConversationService/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return True, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            return False, f"HTTP {e.code}: {detail}"
        except Exception as e:
            return False, str(e)

    def list_conversations(
        self,
        page_size: int = 100,
        include_archived: bool = True,
        max_pages: int = 3,
        timeout: Optional[float] = None,
    ) -> Tuple[bool, Any]:
        all_convs: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(max_pages):
            payload: dict[str, Any] = {
                "pageSize": min(max(page_size, 1), 100),
                "includeArchived": include_archived,
            }
            if page_token:
                payload["pageToken"] = page_token
            ok, data = self._call("ListConversations", payload, timeout=timeout)
            if not ok:
                if all_convs:
                    return True, all_convs
                return False, data
            batch = data.get("conversations") or []
            if isinstance(batch, list):
                all_convs.extend(batch)
            page_token = str(data.get("nextPageToken") or "")
            if not page_token or not batch:
                break
        return True, all_convs

    def get_conversation(self, conversation_id: str) -> Tuple[bool, Any]:
        return self._call("GetConversation", {"conversationId": conversation_id})

    def update_conversation(
        self, conversation_id: str, annotations: dict[str, Any]
    ) -> Tuple[bool, Any]:
        allowed = {"title", "tags", "archived", "pinned", "starred", "conversationGroupId"}
        clean = {k: v for k, v in annotations.items() if k in allowed}
        if not clean:
            return True, {}
        return self._call(
            "UpdateConversation",
            {"conversationId": conversation_id, "annotations": clean},
        )

    def create_conversation(
        self,
        title: str,
        prompt_text: str,
        project_id: Optional[str] = None,
        tags: Optional[list[str]] = None,
        model: Optional[str] = None,
    ) -> Tuple[bool, Any]:
        payload: dict[str, Any] = {}
        if title:
            payload["title"] = title
        if project_id:
            payload["projectId"] = project_id
        if tags:
            payload["tags"] = tags
        if model:
            payload["model"] = model
        if prompt_text:
            payload["prompt"] = [{"text": prompt_text}]
        return self._call("CreateConversation", payload, timeout=10.0)
