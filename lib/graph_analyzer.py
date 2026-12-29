"""Trunk-first topic & branch graph analyzer with merge-back and lane recycling."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

BRANCH_PALETTE = [
    "#2563eb",  # trunk blue
    "#0891b2",  # cyan
    "#7c3aed",  # violet
    "#d97706",  # amber
    "#16a34a",  # green
    "#db2777",  # pink
    "#ea580c",  # orange
    "#4f46e5",  # indigo
]

VALID_RELATIONS = {"root", "follow_up", "branch_from", "new_topic", "merge_back", "pivot"}
VALID_STATUSES = {"exploring", "decided", "revisit", "deferred", "abandoned"}
VALID_BRANCH_STATUSES = {"active", "merged", "closed", "abandoned"}

RELATION_LABELS = {
    "root": "起点",
    "follow_up": "继续深入",
    "branch_from": "回溯分支",
    "new_topic": "分支探讨",
    "merge_back": "汇回主干",
    "pivot": "推翻转折",
    "related": "交叉关联",
}

_STOP_EN = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "have", "has", "had", "not", "but", "can", "could", "will", "would", "should",
    "what", "when", "where", "which", "how", "why", "you", "your", "our", "its",
    "is", "it", "in", "on", "at", "to", "of", "or", "by", "as", "an", "be", "do",
    "if", "no", "so", "up", "we", "me", "my", "ok", "hi", "hello", "yes", "also",
    "please", "help", "use", "using", "used", "want", "need", "like", "just",
    "about", "into", "more", "some", "any", "all", "one", "two", "new",
    "quote", "text", "block",
}

_STOP_CN_CHARS = set("的了是在我和你他她它们这那就都也还又很把被给对从到与及或并但而如果因为所以可以能不能要会想去来做一个些个么吧呢啊呀吗嘛哦嗯")

_SYNTHESIS_CUES = (
    "汇总", "总结", "整理成", "梳理一下前面", "梳理前面", "综合", "前面敲定",
    "已经敲定", "artifact", "归纳", "整合一下", "整体回顾", "打包总结",
)

_TRUNK_RETURN_CUES = (
    "回到主线", "回到主干", "接着主线", "继续主线", "下一步", "开始做",
    "落实", "方案定下来", "就按这个", "可以了", "我想要这个", "就这么办",
    "那就这样", "好了我们", "回归正题", "说回正题", "回到整体",
)

_BACKREF_CUES = (
    "回到前面", "前面说的", "刚才那个", "上一个问题", "顺便", "另外",
    "还有个问题", "换个方向", "关于之前", "之前提到", "回到第", "再看前面",
    "刚才问的", "前面第二个", "第二个问题", "下一个问题",
)

_TOPIC_SHIFT_CUES = (
    "换个话题", "另外问", "顺便问", "另一个问题", "再问一个", "新问题",
    "无关", "顺带",
)

_DECIDED_CUES = (
    "敲定", "决定", "搞定", "完成", "可以了", "没问题", "满意", "采用",
    "就这个", "已实现", "已创建", "已安装", "已修复", "已验证", "通过",
)

_PIVOT_CUES = (
    "推翻", "放弃这个", "不要这个方案", "这个不行", "方案不行", "行不通",
    "走不通", "重来", "换个方案", "重新设计", "换一种思路", "太乱了",
    "全挤在一起", "不好看", "作废", "撤回", "算了换", "别用这个",
    "改用别的", "不对，", "no, wrong", "scratch that", "abandon",
)

_EXPLICIT_TURN_REF_RE = re.compile(r"(?:#(\d+)|第\s*(\d+)\s*轮)")
_QUOTE_PLACEHOLDER_RE = re.compile(r"@\[Quote\]", re.IGNORECASE)
_CLEAN_PREFIX_RE = re.compile(r"^[\s“”\"'：:，,。.;；\-—]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _tokenize(text: str) -> set[str]:
    if not text:
        return set()
    cleaned = _QUOTE_PLACEHOLDER_RE.sub(" ", text).lower()
    tokens: set[str] = set()
    for w in re.findall(r"[a-z0-9][a-z0-9_\-]{1,}", cleaned):
        if w not in _STOP_EN and not w.isdigit():
            tokens.add(w)
    for seg in re.findall(r"[\u4e00-\u9fff]+", cleaned):
        if len(seg) == 1:
            if seg not in _STOP_CN_CHARS:
                tokens.add(seg)
        else:
            for i in range(len(seg) - 1):
                bg = seg[i : i + 2]
                if not (bg[0] in _STOP_CN_CHARS and bg[1] in _STOP_CN_CHARS):
                    tokens.add(bg)
    return tokens


def _similarity(query_tokens: set[str], target_tokens: set[str]) -> float:
    if not query_tokens or not target_tokens:
        return 0.0
    inter = len(query_tokens & target_tokens)
    if inter == 0:
        return 0.0
    dice = (2.0 * inter) / (len(query_tokens) + len(target_tokens))
    contain = inter / len(query_tokens)
    return 0.45 * dice + 0.55 * contain


def _make_short_label(turn: dict[str, Any], max_len: int = 26) -> str:
    raw = str(turn.get("user_text") or turn.get("user_preview") or "").strip()
    raw = _QUOTE_PLACEHOLDER_RE.sub("", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    raw = _CLEAN_PREFIX_RE.sub("", raw).strip()
    if not raw:
        raw = f"第 {turn.get('turn_index', '?')} 轮"
    parts = re.split(r"[。！？!?；;\n]", raw)
    candidate = parts[0].strip() if parts and len(parts[0].strip()) >= 6 else raw
    if len(candidate) > max_len:
        candidate = candidate[:max_len].rstrip("，,、 ") + "…"
    return candidate


def _infer_status(turn: dict[str, Any], is_last: bool) -> str:
    user_text = str(turn.get("user_text") or "").lower()
    assistant_preview = str(turn.get("assistant_preview") or "").lower()
    positive_action = any(
        k in user_text for k in ("我想要", "想要这个", "就这个", "可以", "开始", "帮我", "做出来", "采用", "就这样")
    )
    if (
        not positive_action
        and any(k in user_text for k in ("暂缓", "先不需要", "先不做", "后面再考虑", "以后再说"))
    ):
        return "deferred"
    if any(k in user_text for k in ("待确认", "待回溯", "回头再看", "还没定")):
        return "revisit"
    if any(k in user_text for k in _DECIDED_CUES) or any(k in assistant_preview for k in ("已敲定", "已实现", "已创建", "已安装", "已修复", "已验证", "全部通过")):
        return "decided"
    return "exploring" if is_last else "exploring"


def _match_quoted_turns(
    quoted_blocks: list[str],
    earlier_turns: list[dict[str, Any]],
) -> list[int]:
    matched: list[int] = []
    for qb in quoted_blocks:
        snippet = re.sub(r"\s+", " ", (qb or "")).strip()
        if len(snippet) < 6:
            continue
        probe = snippet[:30].lower()
        found_idx: Optional[int] = None
        for t in reversed(earlier_turns):
            hay = re.sub(
                r"\s+",
                " ",
                (str(t.get("assistant_full") or "") + " " + str(t.get("user_text") or "")),
            ).lower()
            if probe in hay:
                found_idx = int(t["turn_index"])
                break
        if found_idx is None:
            q_toks = _tokenize(snippet)
            best_score = 0.0
            for t in earlier_turns:
                t_toks = _tokenize(str(t.get("assistant_full") or "") + " " + str(t.get("user_text") or ""))
                sc = _similarity(q_toks, t_toks)
                if sc > best_score:
                    best_score = sc
                    found_idx = int(t["turn_index"])
            if best_score < 0.25:
                found_idx = None
        if found_idx is not None and found_idx not in matched:
            matched.append(found_idx)
    return matched


def _next_branch_id(branches: list[dict[str, Any]]) -> str:
    existing = {b["id"] for b in branches}
    idx = len(branches) + 1
    while f"br_{idx}" in existing:
        idx += 1
    return f"br_{idx}"


def _pick_color(index: int) -> str:
    return BRANCH_PALETTE[index % len(BRANCH_PALETTE)]


def _derive_edges(nodes: list[dict[str, Any]], trunk_id: str = "") -> list[dict[str, Any]]:
    """Deterministically build edge list from nodes' parent_turn, merged_from_turns, and related_turns."""
    edges: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str]] = set()
    node_map = {int(n["turn_index"]): n for n in nodes}
    valid_turns = set(node_map.keys())

    for n in sorted(nodes, key=lambda x: int(x["turn_index"])):
        ti = int(n["turn_index"])
        parent = n.get("parent_turn")
        rel = str(n.get("relation") or "follow_up")
        if parent is not None:
            try:
                p = int(parent)
            except (TypeError, ValueError):
                p = None
            if p is not None and p in valid_turns and p != ti:
                p_node = node_map.get(p)
                if trunk_id and n["branch_id"] == trunk_id and p_node and p_node["branch_id"] == trunk_id:
                    # Keep the main trunk spine strictly unbroken follow_up
                    etype = "follow_up"
                else:
                    etype = rel if rel != "root" else "follow_up"
                key = (p, ti, etype)
                if key not in seen:
                    seen.add(key)
                    edges.append(
                        {
                            "from": p,
                            "to": ti,
                            "type": etype,
                            "label": RELATION_LABELS.get(etype, etype),
                        }
                    )

        for m_raw in n.get("merged_from_turns") or []:
            try:
                m = int(m_raw)
            except (TypeError, ValueError):
                continue
            if m in valid_turns and m < ti:
                key = (m, ti, "merge_back")
                if key not in seen:
                    seen.add(key)
                    edges.append(
                        {
                            "from": m,
                            "to": ti,
                            "type": "merge_back",
                            "label": RELATION_LABELS["merge_back"],
                        }
                    )

        for r_raw in n.get("related_turns") or []:
            try:
                r = int(r_raw)
            except (TypeError, ValueError):
                continue
            if r in valid_turns and r != ti and r != parent:
                key = (r, ti, "related")
                if key not in seen:
                    seen.add(key)
                    edges.append(
                        {
                            "from": r,
                            "to": ti,
                            "type": "related",
                            "label": RELATION_LABELS["related"],
                        }
                    )
    return edges


def assign_compact_lanes(
    branches: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assign greedy recycled visual lanes: Trunk = Lane 0; sequential side branches reuse Lane 1+."""
    if not branches:
        return {"max_lane": 0, "branch_lanes": {}, "branch_spans": {}}

    trunk_id = next((b["id"] for b in branches if b.get("is_trunk")), branches[0]["id"])
    row_by_turn = {int(n["turn_index"]): idx for idx, n in enumerate(nodes)}
    node_by_turn = {int(n["turn_index"]): n for n in nodes}

    branch_lanes: dict[str, int] = {trunk_id: 0}
    branch_spans: dict[str, dict[str, Any]] = {}

    # Compute trunk span
    trunk_rows = [row_by_turn[int(n["turn_index"])] for n in nodes if n["branch_id"] == trunk_id]
    branch_spans[trunk_id] = {
        "start_row": min(trunk_rows) if trunk_rows else 0,
        "end_row": max(trunk_rows) if trunk_rows else 0,
        "merge_target_row": None,
        "merge_target_turn": None,
    }

    # Build merge target lookup: source_turn -> earliest trunk target turn
    merge_target_for_turn: dict[int, int] = {}
    for n in nodes:
        ti = int(n["turn_index"])
        for m in n.get("merged_from_turns") or []:
            if m not in merge_target_for_turn:
                merge_target_for_turn[int(m)] = ti
        if n["branch_id"] == trunk_id and n.get("relation") == "merge_back" and n.get("parent_turn") is not None:
            p = int(n["parent_turn"])
            p_node = node_by_turn.get(p)
            if p_node and p_node["branch_id"] != trunk_id and p not in merge_target_for_turn:
                merge_target_for_turn[p] = ti

    # Compute vertical intervals for side branches
    intervals: list[tuple[int, int, str]] = []
    for b in branches:
        bid = b["id"]
        if bid == trunk_id:
            continue
        b_nodes = [n for n in nodes if n["branch_id"] == bid]
        if not b_nodes:
            branch_spans[bid] = {"start_row": 0, "end_row": 0, "merge_target_row": None, "merge_target_turn": None}
            intervals.append((0, 0, bid))
            continue

        b_rows = [row_by_turn[int(n["turn_index"])] for n in b_nodes]
        first_node = b_nodes[0]
        last_node = b_nodes[-1]
        first_row = min(b_rows)
        end_row = max(b_rows)

        # Non-crossing reservation: if a branch forks from an earlier row across intermediate turns,
        # reserve its shoulder lane starting at parent_row + 1 so its vertical line never passes through intermediate dots.
        occ_start = first_row
        p_turn = first_node.get("parent_turn")
        if p_turn is not None:
            p_row = row_by_turn.get(int(p_turn))
            if p_row is not None and p_row < first_row - 1:
                occ_start = p_row + 1

        mt_turn = merge_target_for_turn.get(int(last_node["turn_index"]))
        if mt_turn is None:
            for bn in reversed(b_nodes):
                if int(bn["turn_index"]) in merge_target_for_turn:
                    mt_turn = merge_target_for_turn[int(bn["turn_index"])]
                    break
        mt_row = row_by_turn.get(mt_turn) if mt_turn is not None else None

        branch_spans[bid] = {
            "start_row": first_row,
            "end_row": end_row,
            "occ_start": occ_start,
            "merge_target_row": mt_row,
            "merge_target_turn": mt_turn,
        }
        intervals.append((occ_start, end_row, bid))

    # Greedy interval packing on Lanes 1..M
    intervals.sort(key=lambda x: (x[0], x[1], x[2]))
    lane_end_rows: list[int] = []  # index 0 corresponds to visual Lane 1
    for start_r, end_r, bid in intervals:
        assigned = None
        for idx, last_end in enumerate(lane_end_rows):
            if last_end < start_r:
                assigned = idx
                lane_end_rows[idx] = end_r
                break
        if assigned is None:
            assigned = len(lane_end_rows)
            lane_end_rows.append(end_r)
        branch_lanes[bid] = assigned + 1

    max_lane = max(branch_lanes.values()) if branch_lanes else 0
    return {
        "max_lane": max_lane,
        "branch_lanes": branch_lanes,
        "branch_spans": branch_spans,
    }


def _analyze_turn_against_history(
    turn: dict[str, Any],
    turn_idx: int,
    prev_turns: list[dict[str, Any]],
    prev_nodes: list[dict[str, Any]],
    branches: list[dict[str, Any]],
    is_last: bool,
) -> dict[str, Any]:
    """Classify one turn with trunk-first & branch-merge semantics."""
    node_by_turn = {int(n["turn_index"]): n for n in prev_nodes}
    user_text = str(turn.get("user_text") or "")
    user_lower = user_text.lower()
    quoted_blocks = [str(q) for q in (turn.get("quoted_blocks") or []) if str(q).strip()]
    short_label = _make_short_label(turn)
    status = _infer_status(turn, is_last)

    # Ensure trunk branch exists at index 0
    if not branches:
        branches.append(
            {
                "id": "br_1",
                "name": f"主干：{short_label[:16]}",
                "color": _pick_color(0),
                "description": "核心推进主干",
                "is_trunk": True,
                "status": "active",
            }
        )
    trunk_id = next((b["id"] for b in branches if b.get("is_trunk")), branches[0]["id"])
    branch_by_id = {b["id"]: b for b in branches}

    if not prev_turns or not prev_nodes:
        return {
            "turn_index": turn_idx,
            "branch_id": trunk_id,
            "parent_turn": None,
            "relation": "root",
            "short_label": short_label,
            "status": status,
            "merged_from_turns": [],
            "related_turns": [],
            "note": "",
        }

    prev_turn = prev_turns[-1]
    prev_idx = int(prev_turn["turn_index"])
    prev_node = node_by_turn[prev_idx]
    prev_branch_id = prev_node["branch_id"]
    trunk_nodes = [n for n in prev_nodes if n["branch_id"] == trunk_id]
    last_trunk_turn = int(trunk_nodes[-1]["turn_index"]) if trunk_nodes else prev_idx

    def spawn_side_branch(prefix: str = "") -> str:
        bid = _next_branch_id(branches)
        name_core = short_label[:15]
        label = f"{prefix}{name_core}" if prefix else f"分支 {len(branches)}：{name_core}"
        b = {
            "id": bid,
            "name": label,
            "color": _pick_color(len(branches)),
            "description": "",
            "is_trunk": False,
            "status": "active",
        }
        branches.append(b)
        branch_by_id[bid] = b
        return bid

    def close_prev_side_branch_if_open(target_status: str = "closed") -> None:
        if prev_branch_id != trunk_id:
            pb = branch_by_id.get(prev_branch_id)
            if pb and pb.get("status", "active") == "active":
                pb["status"] = target_status

    has_synthesis = any(cue in user_lower for cue in _SYNTHESIS_CUES)
    has_trunk_return = any(cue in user_lower for cue in _TRUNK_RETURN_CUES)
    has_backref_cue = any(cue in user_lower for cue in _BACKREF_CUES)
    has_shift_cue = any(cue in user_lower for cue in _TOPIC_SHIFT_CUES)
    has_pivot = any(cue in user_lower for cue in _PIVOT_CUES) and not (
        "转折点识别" in user_text and "github" in user_lower
    )

    # 0. Pivot / rejected-approach detection -> mark prior attempt abandoned and fork/continue as pivot!
    if has_pivot:
        if prev_branch_id != trunk_id:
            pb = branch_by_id.get(prev_branch_id)
            if pb:
                pb["status"] = "abandoned"
            if prev_node.get("status") == "exploring":
                prev_node["status"] = "abandoned"
            if has_trunk_return:
                return {
                    "turn_index": turn_idx,
                    "branch_id": trunk_id,
                    "parent_turn": last_trunk_turn,
                    "relation": "pivot",
                    "short_label": short_label,
                    "status": status,
                    "merged_from_turns": [],
                    "related_turns": [prev_idx],
                    "note": "",
                }
            fork_parent = prev_node.get("parent_turn")
            if fork_parent is None:
                fork_parent = last_trunk_turn
            br_id = spawn_side_branch()
            return {
                "turn_index": turn_idx,
                "branch_id": br_id,
                "parent_turn": int(fork_parent),
                "relation": "pivot",
                "short_label": short_label,
                "status": status,
                "merged_from_turns": [],
                "related_turns": [prev_idx] if prev_idx != int(fork_parent) else [],
                "note": "",
            }
        else:
            if prev_node.get("status") == "exploring":
                prev_node["status"] = "abandoned"
            return {
                "turn_index": turn_idx,
                "branch_id": trunk_id,
                "parent_turn": prev_idx,
                "relation": "pivot",
                "short_label": short_label,
                "status": status,
                "merged_from_turns": [],
                "related_turns": [],
                "note": "",
            }

    # 1. Synthesis / summary OR explicit trunk-return -> advance Main Trunk & merge ONLY active side branches!
    if has_synthesis or (has_trunk_return and prev_branch_id != trunk_id):
        last_by_branch: dict[str, int] = {}
        for n in prev_nodes:
            if n["branch_id"] != trunk_id:
                last_by_branch[n["branch_id"]] = int(n["turn_index"])
        merged_from: list[int] = []
        for bid, leaf_ti in last_by_branch.items():
            br = branch_by_id.get(bid)
            if br and br.get("status", "active") == "active":
                merged_from.append(leaf_ti)
                br["status"] = "merged"
        if prev_branch_id != trunk_id:
            pb = branch_by_id.get(prev_branch_id)
            if pb and pb.get("status", "active") == "active" and prev_idx not in merged_from:
                merged_from.append(prev_idx)
                pb["status"] = "merged"

        related = [ti for ti in merged_from if ti != prev_idx][:4] if has_synthesis else []
        return {
            "turn_index": turn_idx,
            "branch_id": trunk_id,
            "parent_turn": last_trunk_turn,
            "relation": "merge_back" if merged_from else "follow_up",
            "short_label": short_label,
            "status": "decided" if has_synthesis else status,
            "merged_from_turns": sorted(set(merged_from))[:4],
            "related_turns": related,
            "note": "",
        }

    # 2. Deterministic quote matching
    if quoted_blocks:
        q_matches = _match_quoted_turns(quoted_blocks, prev_turns)
        if q_matches:
            earlier_non_prev = [m for m in q_matches if m < prev_idx]
            if earlier_non_prev:
                parent_turn = earlier_non_prev[0]
                related = [m for m in q_matches if m != parent_turn][:4]
                close_prev_side_branch_if_open("closed")
                br_id = spawn_side_branch()
                return {
                    "turn_index": turn_idx,
                    "branch_id": br_id,
                    "parent_turn": parent_turn,
                    "relation": "branch_from",
                    "short_label": short_label,
                    "status": status,
                    "merged_from_turns": [],
                    "related_turns": related,
                    "note": "",
                }
            else:
                return {
                    "turn_index": turn_idx,
                    "branch_id": prev_branch_id,
                    "parent_turn": prev_idx,
                    "relation": "follow_up",
                    "short_label": short_label,
                    "status": status,
                    "merged_from_turns": [],
                    "related_turns": [m for m in q_matches if m != prev_idx][:4],
                    "note": "",
                }

    # 3. Side branch concluded naturally (decided / deferred) & user moves on -> return to Main Trunk!
    if (
        prev_branch_id != trunk_id
        and prev_node.get("status") in ("decided", "deferred")
        and not has_backref_cue
    ):
        u_tokens = _tokenize(user_text)
        prev_text = str(prev_turn.get("user_text") or "") + " " + str(prev_turn.get("assistant_full") or "")[:1000]
        prev_sim = _similarity(u_tokens, _tokenize(prev_text))
        if has_shift_cue or prev_sim < 0.16:
            close_prev_side_branch_if_open("merged")
            return {
                "turn_index": turn_idx,
                "branch_id": trunk_id,
                "parent_turn": last_trunk_turn,
                "relation": "merge_back",
                "short_label": short_label,
                "status": status,
                "merged_from_turns": [prev_idx],
                "related_turns": [],
                "note": "",
            }

    # 4. Explicit back-reference like "#2" or "第2轮"
    explicit_refs: list[int] = []
    for m in _EXPLICIT_TURN_REF_RE.finditer(user_text):
        val = m.group(1) or m.group(2)
        if val:
            ref_i = int(val)
            if ref_i in node_by_turn and ref_i < turn_idx and ref_i not in explicit_refs:
                explicit_refs.append(ref_i)
    if explicit_refs:
        primary = explicit_refs[0]
        if primary < prev_idx:
            close_prev_side_branch_if_open("closed")
            br_id = spawn_side_branch()
            rel = "branch_from"
        else:
            br_id = prev_branch_id
            rel = "follow_up"
        return {
            "turn_index": turn_idx,
            "branch_id": br_id,
            "parent_turn": primary,
            "relation": rel,
            "short_label": short_label,
            "status": status,
            "merged_from_turns": [],
            "related_turns": explicit_refs[1:5],
            "note": "",
        }

    # 5. Similarity scoring (user_text vs earlier turns)
    u_tokens = _tokenize(user_text)
    scores: dict[int, float] = {}
    for t in prev_turns:
        ti = int(t["turn_index"])
        t_text = " ".join(
            [
                str(t.get("user_text") or ""),
                " ".join(t.get("headings") or []),
                str(t.get("assistant_full") or "")[:1200],
            ]
        )
        scores[ti] = _similarity(u_tokens, _tokenize(t_text))

    prev_score = scores.get(prev_idx, 0.0)
    earlier_candidates = [(ti, sc) for ti, sc in scores.items() if ti < prev_idx]
    best_earlier_idx, best_earlier_score = (
        max(earlier_candidates, key=lambda x: x[1]) if earlier_candidates else (None, 0.0)
    )

    if best_earlier_idx is not None:
        jump_threshold = 0.10 if has_backref_cue else 0.16
        margin = 1.15 if has_backref_cue else 1.25
        if best_earlier_score >= jump_threshold and best_earlier_score > prev_score * margin:
            close_prev_side_branch_if_open("closed")
            br_id = spawn_side_branch()
            return {
                "turn_index": turn_idx,
                "branch_id": br_id,
                "parent_turn": best_earlier_idx,
                "relation": "branch_from",
                "short_label": short_label,
                "status": status,
                "merged_from_turns": [],
                "related_turns": [],
                "note": "",
            }

    if not has_shift_cue and (prev_score >= 0.06 or len(user_text.strip()) <= 28):
        return {
            "turn_index": turn_idx,
            "branch_id": prev_branch_id,
            "parent_turn": prev_idx,
            "relation": "follow_up",
            "short_label": short_label,
            "status": status,
            "merged_from_turns": [],
            "related_turns": [],
            "note": "",
        }

    # New distinct sub-discussion: fork cleanly off the Main Trunk (keeps graph trunk-centered!)
    close_prev_side_branch_if_open("closed")
    br_id = spawn_side_branch()
    return {
        "turn_index": turn_idx,
        "branch_id": br_id,
        "parent_turn": last_trunk_turn,
        "relation": "new_topic",
        "short_label": short_label,
        "status": status,
        "merged_from_turns": [],
        "related_turns": [],
        "note": "",
    }


def _sanitize_graph(
    conversation_id: str,
    branches: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    source: str,
) -> dict[str, Any]:
    """Validate trunk invariant, acyclic DAG, branch lifecycle statuses, edges, and compact lanes."""
    clean_branches: list[dict[str, Any]] = []
    seen_br: set[str] = set()
    for i, b in enumerate(branches or []):
        if not isinstance(b, dict):
            continue
        bid = str(b.get("id") or f"br_{i + 1}").strip()
        if not bid or bid in seen_br:
            continue
        seen_br.add(bid)
        b_status = str(b.get("status") or "active").strip().lower()
        if b_status not in VALID_BRANCH_STATUSES:
            b_status = "active"
        clean_branches.append(
            {
                "id": bid,
                "name": str(b.get("name") or f"分支 {i + 1}").strip()[:40],
                "color": str(b.get("color") or _pick_color(len(clean_branches))).strip(),
                "description": str(b.get("description") or "").strip()[:160],
                "is_trunk": bool(b.get("is_trunk", False)),
                "status": b_status,
            }
        )

    if not clean_branches:
        clean_branches.append(
            {
                "id": "br_1",
                "name": "主干",
                "color": _pick_color(0),
                "description": "核心推进主干",
                "is_trunk": True,
                "status": "active",
            }
        )

    # Guarantee exactly ONE trunk branch, placed at index 0
    trunk_idx = next((i for i, b in enumerate(clean_branches) if b["is_trunk"]), 0)
    trunk_branch = clean_branches.pop(trunk_idx)
    trunk_branch["is_trunk"] = True
    trunk_branch["status"] = "active"
    for b in clean_branches:
        b["is_trunk"] = False
    clean_branches.insert(0, trunk_branch)
    trunk_id = trunk_branch["id"]

    valid_br_ids = {b["id"] for b in clean_branches}
    sorted_nodes = sorted(
        [n for n in (nodes or []) if isinstance(n, dict) and n.get("turn_index") is not None],
        key=lambda x: int(x["turn_index"]),
    )
    valid_turns = {int(n["turn_index"]) for n in sorted_nodes}

    clean_nodes: list[dict[str, Any]] = []
    seen_turns: set[int] = set()
    for n in sorted_nodes:
        ti = int(n["turn_index"])
        if ti in seen_turns:
            continue
        seen_turns.add(ti)
        bid = str(n.get("branch_id") or trunk_id)
        if bid not in valid_br_ids:
            bid = trunk_id

        parent_raw = n.get("parent_turn")
        parent: Optional[int] = None
        if parent_raw is not None and parent_raw != "":
            try:
                p_val = int(parent_raw)
                if p_val in valid_turns and p_val < ti:
                    parent = p_val
            except (TypeError, ValueError):
                parent = None

        rel = str(n.get("relation") or ("root" if parent is None else "follow_up")).strip()
        if rel not in VALID_RELATIONS:
            rel = "root" if parent is None else "follow_up"
        if parent is None:
            rel = "root"
        elif rel == "root":
            rel = "follow_up"

        status = str(n.get("status") or "exploring").strip()
        if status not in VALID_STATUSES:
            status = "exploring"

        merged_from: list[int] = []
        for m_raw in n.get("merged_from_turns") or []:
            try:
                m_val = int(m_raw)
            except (TypeError, ValueError):
                continue
            if m_val in valid_turns and m_val < ti and m_val not in merged_from:
                merged_from.append(m_val)

        related: list[int] = []
        for r_raw in n.get("related_turns") or []:
            try:
                r_val = int(r_raw)
            except (TypeError, ValueError):
                continue
            if r_val in valid_turns and r_val != ti and r_val != parent and r_val not in related:
                related.append(r_val)

        clean_nodes.append(
            {
                "turn_index": ti,
                "branch_id": bid,
                "parent_turn": parent,
                "relation": rel,
                "short_label": str(n.get("short_label") or f"第 {ti} 轮").strip()[:40],
                "status": status,
                "merged_from_turns": merged_from[:6],
                "related_turns": related[:8],
                "note": str(n.get("note") or "").strip()[:300],
            }
        )

    # Enforce single-merge invariant: each side-branch turn may merge back into the trunk AT MOST ONCE
    already_merged_turns: set[int] = set()
    for n in clean_nodes:
        if n["branch_id"] == trunk_id and n["merged_from_turns"]:
            dedup: list[int] = []
            for m in n["merged_from_turns"]:
                if m not in already_merged_turns:
                    already_merged_turns.add(m)
                    dedup.append(m)
            n["merged_from_turns"] = dedup

    # Branch lifecycle consistency pass (only upgrade 'active' branches to 'merged')
    merged_turn_refs: set[int] = set(already_merged_turns)
    for n in clean_nodes:
        if n["branch_id"] == trunk_id:
            if n["relation"] == "merge_back" and n["parent_turn"] is not None:
                merged_turn_refs.add(int(n["parent_turn"]))

    for b in clean_branches:
        if b["is_trunk"]:
            continue
        b_turns = [int(n["turn_index"]) for n in clean_nodes if n["branch_id"] == b["id"]]
        if b["status"] == "active" and b_turns and any(t in merged_turn_refs for t in b_turns):
            b["status"] = "merged"

    edges = _derive_edges(clean_nodes, trunk_id)
    layout = assign_compact_lanes(clean_branches, clean_nodes)
    return {
        "conversation_id": conversation_id,
        "source": source if source in ("auto", "ai", "user") else "auto",
        "updated_at": _utc_now_iso(),
        "branches": clean_branches,
        "nodes": clean_nodes,
        "edges": edges,
        "layout": layout,
    }


def analyze_conversation_graph(outline: dict[str, Any]) -> dict[str, Any]:
    """Build a complete trunk-first topic-branch DAG from a parsed conversation outline."""
    conv_id = str(outline.get("conversation_id") or "")
    turns = list(outline.get("turns") or [])
    if not turns:
        return _sanitize_graph(conv_id, [], [], source="auto")

    branches: list[dict[str, Any]] = []
    nodes: list[dict[str, Any]] = []
    for idx, t in enumerate(turns):
        ti = int(t.get("turn_index") or (idx + 1))
        node = _analyze_turn_against_history(
            turn=t,
            turn_idx=ti,
            prev_turns=turns[:idx],
            prev_nodes=nodes,
            branches=branches,
            is_last=(idx == len(turns) - 1),
        )
        nodes.append(node)

    return _sanitize_graph(conv_id, branches, nodes, source="auto")


def normalize_and_merge_graph(
    saved_graph: Optional[dict[str, Any]],
    outline: dict[str, Any],
    *,
    force_source: Optional[str] = None,
) -> dict[str, Any]:
    """Preserve saved graph nodes/branches and incrementally append any newly added turns."""
    conv_id = str(outline.get("conversation_id") or "")
    turns = list(outline.get("turns") or [])
    if not saved_graph or not isinstance(saved_graph, dict) or not (saved_graph.get("nodes")):
        return analyze_conversation_graph(outline)

    branches = [dict(b) for b in (saved_graph.get("branches") or []) if isinstance(b, dict)]
    saved_node_map: dict[int, dict[str, Any]] = {}
    for n in saved_graph.get("nodes") or []:
        if isinstance(n, dict) and n.get("turn_index") is not None:
            saved_node_map[int(n["turn_index"])] = dict(n)

    merged_nodes: list[dict[str, Any]] = []
    for idx, t in enumerate(turns):
        ti = int(t.get("turn_index") or (idx + 1))
        if ti in saved_node_map:
            n = saved_node_map[ti]
            if not n.get("short_label"):
                n["short_label"] = _make_short_label(t)
            merged_nodes.append(n)
        else:
            new_node = _analyze_turn_against_history(
                turn=t,
                turn_idx=ti,
                prev_turns=turns[:idx],
                prev_nodes=merged_nodes,
                branches=branches,
                is_last=(idx == len(turns) - 1),
            )
            merged_nodes.append(new_node)

    src = force_source or str(saved_graph.get("source") or "auto")
    return _sanitize_graph(conv_id, branches, merged_nodes, source=src)
