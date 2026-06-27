import copy
import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from astrbot.core.utils.astrbot_path import get_astrbot_system_tmp_path

from .injection import build_compartment_block


@dataclass
class StateBreakdown:
    system_tokens: int
    conversation_tokens: int
    tool_tokens: int
    tool_defs_tokens: int
    compact_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return (
            self.system_tokens
            + self.conversation_tokens
            + self.tool_tokens
            + self.tool_defs_tokens
            + self.compact_tokens
        )


def estimate_tokens_from_text(text: str) -> int:
    return max(0, int(len(text) * 0.5))


def stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type == "text":
                    parts.append(str(item.get("text", "")))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False, sort_keys=True))
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)


def estimate_tool_defs_tokens(tool_mgr) -> int:
    total = 0
    for tool in getattr(tool_mgr, "func_list", []) or []:
        if not bool(getattr(tool, "active", True)):
            continue
        payload = {
            "name": getattr(tool, "name", ""),
            "description": getattr(tool, "description", ""),
            "parameters": getattr(tool, "parameters", {}) or {},
        }
        total += estimate_tokens_from_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        )
    return total


def estimate_system_tokens(persona_prompt: str, cfg: dict | None) -> int:
    pieces = [persona_prompt]
    provider_settings = (
        cfg.get("provider_settings", {}) if isinstance(cfg, dict) else {}
    )
    prompt_prefix = str(provider_settings.get("prompt_prefix", "") or "").strip()
    router_prompt = str(provider_settings.get("router_system_prompt", "") or "").strip()
    if prompt_prefix:
        pieces.append(prompt_prefix)
    if router_prompt:
        pieces.append(router_prompt)
    return estimate_tokens_from_text("\n".join(piece for piece in pieces if piece))


def build_context_breakdown(
    history: list[dict], persona_prompt: str, tool_mgr, cfg: dict | None
) -> StateBreakdown:
    system_tokens = estimate_system_tokens(persona_prompt, cfg)
    conversation_tokens = 0
    tool_tokens = 0
    compact_tokens = 0

    for message in history:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", ""))
        content_text = stringify_content(message.get("content"))
        content_tokens = estimate_tokens_from_text(content_text)
        is_compact = bool(message.get("_magic_context"))

        if role == "system":
            system_tokens += content_tokens
        elif role == "tool":
            tool_tokens += content_tokens
        elif is_compact:
            compact_tokens += content_tokens
        else:
            conversation_tokens += content_tokens

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                tool_tokens += estimate_tokens_from_text(
                    json.dumps(
                        tool_call, ensure_ascii=False, sort_keys=True, default=str
                    )
                )

    return StateBreakdown(
        system_tokens=system_tokens,
        conversation_tokens=conversation_tokens,
        tool_tokens=tool_tokens,
        tool_defs_tokens=estimate_tool_defs_tokens(tool_mgr),
        compact_tokens=compact_tokens,
    )


def build_effective_request_history(
    history: list[dict],
    *,
    tags: list[dict],
    compartments: list[dict],
    facts: list[dict],
    session_id: str,
) -> list[dict]:
    """Approximate the next LLM request context after Magic Context cleanup/injection."""
    cleaned = _apply_dropped_tags_to_history(history, tags, session_id)
    if not compartments and not facts:
        return cleaned

    block = build_compartment_block(compartments, facts)
    if not block:
        return cleaned

    max_end = max(
        (int(comp.get("end_message", -1) or -1) for comp in compartments),
        default=-1,
    )
    system_contexts = [item for item in cleaned if item.get("role") == "system"]
    non_system_contexts = [item for item in cleaned if item.get("role") != "system"]
    recent_tail = (
        non_system_contexts[max_end + 1 :]
        if 0 <= max_end < len(non_system_contexts)
        else non_system_contexts
    )
    return [
        *system_contexts,
        {"role": "user", "content": block, "_magic_context": True},
        *recent_tail,
    ]


def _apply_dropped_tags_to_history(
    history: list[dict], tags: list[dict], session_id: str
) -> list[dict]:
    messages = copy.deepcopy(history)
    dropped_tags = [
        tag
        for tag in tags
        if tag.get("status") == "dropped"
        and tag.get("type") in ("message", "text", "tool_call", "tool_result")
    ]
    if not dropped_tags:
        return messages

    removed_tool_call_ids: set[str] = set()
    for idx, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", "") or "")
        source_id = _dict_message_source_id(session_id, message, idx)

        if role == "assistant":
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                remaining = []
                for tool_call in tool_calls:
                    call_id = _dict_tool_call_id(tool_call)
                    if _has_dropped_tool_call(dropped_tags, call_id, source_id):
                        removed_tool_call_ids.add(call_id)
                    else:
                        remaining.append(tool_call)
                message["tool_calls"] = remaining or None
                if (
                    not remaining
                    and not stringify_content(message.get("content")).strip()
                ):
                    message["content"] = "[dropped]"

        if role == "tool":
            tool_call_id = str(message.get("tool_call_id", "") or "")
            if tool_call_id in removed_tool_call_ids:
                message["tool_call_id"] = None
                message["content"] = "[dropped]"
                continue
            tag = _find_dropped_tool_result(dropped_tags, tool_call_id)
            if tag:
                _apply_drop_mode(message, tag)
                continue

        tag = _find_dropped_content_tag(dropped_tags, source_id)
        if tag:
            _apply_drop_mode(message, tag)

    return [
        msg
        for msg in messages
        if str(msg.get("role", "") or "") == "system"
        or stringify_content(msg.get("content")).strip() != "[dropped]"
        or bool(msg.get("tool_calls"))
    ]


def _dict_message_source_id(session_id: str, message: dict, index: int) -> str:
    tool_call_id = message.get("tool_call_id")
    if tool_call_id:
        return f"tool-result:{tool_call_id}:{index}"
    explicit_id = message.get("id")
    if isinstance(explicit_id, str) and explicit_id:
        return f"msg:{explicit_id}"
    return f"ctx:{session_id}:idx:{index}:hash:{_content_hash(message.get('content'))}"


def _content_hash(content: Any) -> str:
    try:
        raw = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False, default=str)
        )
    except Exception:
        raw = str(content)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _dict_tool_call_id(tool_call: Any) -> str:
    if isinstance(tool_call, dict):
        return str(tool_call.get("id", "") or "")
    return str(getattr(tool_call, "id", "") or "")


def _has_dropped_tool_call(
    dropped_tags: list[dict], call_id: str, owner_id: str
) -> bool:
    if not call_id:
        return False
    for tag in dropped_tags:
        if tag.get("type") != "tool_call":
            continue
        if tag.get("message_id") != call_id:
            continue
        owner = tag.get("tool_owner_message_id")
        if owner is None or owner == owner_id:
            return True
    return False


def _find_dropped_tool_result(
    dropped_tags: list[dict], tool_call_id: str
) -> dict | None:
    if not tool_call_id:
        return None
    for tag in dropped_tags:
        tag_type = tag.get("type")
        message_id = tag.get("message_id")
        if tag_type == "tool_result" and message_id == f"tool:{tool_call_id}":
            return tag
        if tag_type == "tool_call" and message_id == tool_call_id:
            return tag
    return None


def _find_dropped_content_tag(dropped_tags: list[dict], source_id: str) -> dict | None:
    for tag in dropped_tags:
        message_id = tag.get("message_id", "")
        if not isinstance(message_id, str):
            continue
        if message_id == source_id or message_id.startswith(f"{source_id}:"):
            return tag
    return None


def _apply_drop_mode(message: dict, tag: dict) -> None:
    if (tag.get("drop_mode") or "full") == "truncated":
        content = stringify_content(message.get("content"))
        message["content"] = "[truncated] " + content[:800]
    else:
        message["content"] = "[dropped]"
        if message.get("role") == "tool":
            message["tool_call_id"] = None


async def build_state_snapshot(plugin, event) -> dict:
    session_id = event.unified_msg_origin
    meta = await plugin.db.get_or_create_session_meta(session_id)
    compartments = await plugin.db.get_compartments(session_id)
    facts = await plugin.db.get_session_facts(session_id)
    pending_ops = await plugin.db.get_pending_ops(session_id)
    tags = await plugin.db.get_tags_by_session(session_id)

    curr_cid = await plugin.context.conversation_manager.get_curr_conversation_id(
        session_id
    )
    conversation = None
    history: list[dict] = []
    if curr_cid:
        conversation = await plugin.context.conversation_manager.get_conversation(
            session_id, curr_cid
        )
    if conversation and getattr(conversation, "history", None):
        try:
            history = json.loads(conversation.history)
        except Exception:
            history = []

    cfg = plugin.context.get_config(umo=session_id)
    provider_settings = (
        cfg.get("provider_settings", {}) if isinstance(cfg, dict) else {}
    )
    platform_name = event.get_platform_name() or ""
    (
        persona_id,
        persona,
        _,
        use_webchat_special_default,
    ) = await plugin.context.persona_manager.resolve_selected_persona(
        umo=session_id,
        conversation_persona_id=getattr(conversation, "persona_id", None),
        platform_name=platform_name,
        provider_settings=provider_settings,
    )
    persona_prompt = ""
    if persona and isinstance(persona, dict):
        persona_prompt = str(persona.get("prompt", "") or "")
    elif use_webchat_special_default:
        persona_prompt = ""
    else:
        default_persona = await plugin.context.persona_manager.get_default_persona_v3(
            session_id
        )
        persona_prompt = str(default_persona.get("prompt", "") or "")
        if not persona_id:
            persona_id = str(default_persona.get("name", "") or "")

    tool_mgr = plugin.context.get_llm_tool_manager()
    effective_history = build_effective_request_history(
        history,
        tags=tags,
        compartments=compartments,
        facts=facts,
        session_id=session_id,
    )
    breakdown = build_context_breakdown(
        effective_history, persona_prompt, tool_mgr, cfg
    )
    context_limit = plugin._resolve_request_context_limit(event)
    current_tokens = breakdown.total_tokens or int(
        meta.get("last_request_input_tokens", 0) or 0
    )
    ratio = current_tokens / max(context_limit, 1)

    session_samples = await plugin.db.get_recent_context_samples(session_id, limit=48)
    current_sample = {
        "input_tokens": current_tokens,
        "context_limit": context_limit,
        "ratio": ratio,
        "created_at": int(time.time() * 1000),
    }
    session_samples = (
        [*session_samples, current_sample] if session_samples else [current_sample]
    )

    return {
        "session_id": session_id,
        "conversation_id": curr_cid or "",
        "persona_id": persona_id or "",
        "raw_history_messages": len(history),
        "effective_context_messages": len(effective_history),
        "breakdown": breakdown,
        "context_limit": context_limit,
        "current_tokens": current_tokens,
        "ratio": ratio,
        "compartments": len(compartments),
        "facts": len(facts),
        "pending_ops": len(pending_ops),
        "active_tags": sum(1 for tag in tags if tag.get("status") == "active"),
        "dropped_tags": sum(1 for tag in tags if tag.get("status") == "dropped"),
        "queue_status": "busy"
        if int(meta.get("compartment_in_progress", 0) or 0)
        else "idle",
        "last_compaction_mode": str(meta.get("last_compaction_mode", "") or "none"),
        "last_compaction_at": int(meta.get("last_compaction_at", 0) or 0),
        "total_tokens_used": int(meta.get("total_tokens_used", 0) or 0),
        "total_messages_processed": int(meta.get("total_messages_processed", 0) or 0),
        "recent_samples": session_samples[-24:],
    }


def render_state_image(
    snapshot: dict, font_paths: list[str | Path] | None = None
) -> Path:
    output_dir = Path(get_astrbot_system_tmp_path()) / "magic-context" / "state"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"state-{abs(hash(snapshot['session_id']))}.png"

    width = 1000
    height = 950
    image = Image.new("RGB", (width, height), "#141414")
    draw = ImageDraw.Draw(image)

    font_large = _load_font(36, bold=True, font_paths=font_paths)
    font_value = _load_font(25, bold=True, font_paths=font_paths)
    font_body = _load_font(18, font_paths=font_paths)
    font_small = _load_font(13, font_paths=font_paths)
    font_chart_title = _load_font(20, bold=True, font_paths=font_paths)

    ink = "#E6E6E6"
    dim = "#8A8A8A"
    purple = "#AE7EFF"
    red = "#FF706C"
    orange = "#FF9A42"
    pink = "#F46DC5"
    yellow = "#FFC45E"

    left = 36
    right = width - 36
    chart_left = 585
    chart_right = right
    draw.text((left, 26), "上下文状态", fill=ink, font=font_large)

    current_tokens = int(snapshot["current_tokens"])
    context_limit = int(snapshot["context_limit"])
    ratio = float(snapshot["ratio"])
    draw.text(
        (left, 78),
        f"{ratio * 100:.1f}% / 100%",
        fill=purple,
        font=font_value,
    )
    total_text = f"{_fmt_tokens(current_tokens)} / {_fmt_tokens(context_limit)}"
    draw.text(
        (right - draw.textlength(total_text, font=font_value), 78),
        total_text,
        fill=purple,
        font=font_value,
    )

    bar_left = left
    bar_top = 126
    bar_width = right - left
    bar_height = 34
    draw.rounded_rectangle(
        (bar_left, bar_top, bar_left + bar_width, bar_top + bar_height),
        radius=0,
        fill="#262626",
    )

    breakdown: StateBreakdown = snapshot["breakdown"]
    segments = [
        ("系统", breakdown.system_tokens, purple),
        ("摘要", breakdown.compact_tokens, yellow),
        ("对话", breakdown.conversation_tokens, red),
        ("工具调用", breakdown.tool_tokens, orange),
        ("工具定义", breakdown.tool_defs_tokens, pink),
    ]
    _draw_stacked_bar(
        draw, bar_left, bar_top, bar_width, bar_height, current_tokens, segments
    )

    row_y = 178
    for name, value, color in segments:
        pct = 0 if current_tokens <= 0 else (value / current_tokens) * 100
        draw.text((left, row_y), name, fill=color, font=font_value)
        value_text = f"{_fmt_tokens(value)} ({pct:.0f}%)"
        tw = draw.textlength(value_text, font=font_value)
        draw.text((right - tw, row_y), value_text, fill=dim, font=font_value)
        row_y += 38

    left_col_right = 520
    section_top = 410
    queue_text = _translate_status(str(snapshot["queue_status"]))
    draw.text((left, section_top), "历史摘要", fill=ink, font=font_value)
    draw.text(
        (
            left_col_right - draw.textlength(queue_text, font=font_value),
            section_top,
        ),
        queue_text,
        fill=dim,
        font=font_value,
    )
    _draw_kv(
        draw,
        left_col_right,
        left,
        section_top + 48,
        "摘要块",
        str(snapshot["compartments"]),
        font_body,
        dim,
        ink,
    )
    _draw_kv(
        draw,
        left_col_right,
        left,
        section_top + 84,
        "事实",
        str(snapshot["facts"]),
        font_body,
        dim,
        ink,
    )

    draw.text((left, section_top + 144), "状态", fill=ink, font=font_value)
    _draw_kv(
        draw,
        left_col_right,
        left,
        section_top + 190,
        "队列",
        f"{snapshot['pending_ops']} 个待处理",
        font_body,
        dim,
        yellow,
    )
    _draw_kv(
        draw,
        left_col_right,
        left,
        section_top + 226,
        "上次压缩",
        _translate_mode(str(snapshot["last_compaction_mode"])),
        font_body,
        dim,
        ink,
    )

    chart_top = 410
    chart_width = chart_right - chart_left
    chart_height = 248
    _draw_curve(
        draw,
        chart_left,
        chart_top,
        chart_width,
        chart_height,
        snapshot["recent_samples"],
        pink,
        dim,
        font_small,
        font_chart_title,
    )

    stats_top = 705
    draw.text((left, stats_top), "统计", fill=ink, font=font_value)
    _draw_kv(
        draw,
        left_col_right,
        left,
        stats_top + 46,
        "累计 Token",
        _fmt_tokens(snapshot["total_tokens_used"] or current_tokens),
        font_body,
        dim,
        ink,
    )
    _draw_kv(
        draw,
        left_col_right,
        left,
        stats_top + 82,
        "上下文消息",
        f"{snapshot['effective_context_messages']} / {snapshot['raw_history_messages']}",
        font_body,
        dim,
        ink,
    )

    _draw_kv(
        draw,
        right,
        chart_left,
        stats_top + 46,
        "活跃标签",
        str(snapshot["active_tags"]),
        font_body,
        dim,
        ink,
    )
    _draw_kv(
        draw,
        right,
        chart_left,
        stats_top + 82,
        "已丢弃标签",
        str(snapshot["dropped_tags"]),
        font_body,
        dim,
        ink,
    )

    footer = (
        f"会话 {snapshot['session_id'][-18:]}" if snapshot["session_id"] else "会话"
    )
    draw.text((left, height - 28), footer, fill="#666666", font=font_small)

    image.save(output_path)
    return output_path


def _draw_kv(
    draw,
    width: int,
    left: int,
    y: int,
    key: str,
    value: str,
    font,
    key_fill: str,
    value_fill: str,
) -> None:
    draw.text((left, y), key, fill=key_fill, font=font)
    tw = draw.textlength(value, font=font)
    draw.text((width - 36 - tw, y), value, fill=value_fill, font=font)


def _draw_stacked_bar(
    draw,
    left: int,
    top: int,
    width: int,
    height: int,
    total: int,
    segments: list[tuple[str, int, str]],
) -> None:
    if total <= 0:
        return
    cursor = left
    for _, value, color in segments:
        if value <= 0:
            continue
        seg_width = max(4, round(width * (value / total)))
        draw.rectangle(
            (cursor, top, min(cursor + seg_width, left + width), top + height),
            fill=color,
        )
        cursor += seg_width
        if cursor >= left + width:
            break


def _draw_curve(
    draw,
    left: int,
    top: int,
    width: int,
    height: int,
    samples: list[dict],
    line_color: str,
    grid_color: str,
    font,
    title_font,
) -> None:
    draw.text((left, top), "上下文曲线", fill="#E6E6E6", font=title_font)
    box_top = top + 34
    draw.rectangle(
        (left, box_top, left + width, box_top + height), outline="#2E2E2E", width=1
    )
    for ratio in (0.25, 0.5, 0.75, 1.0):
        y = box_top + height - int(height * ratio)
        draw.line((left, y, left + width, y), fill="#262626", width=1)
    if not samples:
        draw.text((left + 14, box_top + 16), "暂无样本", fill=grid_color, font=font)
        return

    points: list[tuple[int, int]] = []
    last_index = max(1, len(samples) - 1)
    for index, sample in enumerate(samples):
        ratio = max(0.0, min(1.2, float(sample.get("ratio", 0) or 0)))
        x = left + int((width * index) / last_index)
        y = box_top + height - int(height * min(ratio, 1.0))
        points.append((x, y))
    if len(points) >= 2:
        draw.line(points, fill=line_color, width=3)
    for x, y in points[-8:]:
        draw.ellipse(
            (x - 3, y - 3, x + 3, y + 3), fill="#141414", outline=line_color, width=2
        )
    latest_ratio = float(samples[-1].get("ratio", 0) or 0) * 100
    draw.text(
        (left, box_top + height + 10),
        f"最新 {latest_ratio:.1f}%",
        fill=grid_color,
        font=font,
    )


def _fmt_tokens(value: int) -> str:
    if value >= 1000:
        return f"{round(value / 1000)}K"
    return str(int(value))


def _translate_status(value: str) -> str:
    mapping = {
        "idle": "空闲",
        "busy": "处理中",
    }
    return mapping.get(value, value or "未知")


def _translate_mode(value: str) -> str:
    mapping = {
        "none": "无",
        "lite": "Lite",
        "hard": "Hard",
    }
    return mapping.get(value, value or "无")


def _load_font(
    size: int,
    *,
    bold: bool = False,
    font_paths: list[str | Path] | None = None,
):
    candidates = []
    candidates.extend(Path(path) for path in font_paths or [])
    if bold:
        candidates.extend(
            [
                Path("C:/Windows/Fonts/msyhbd.ttc"),
                Path("C:/Windows/Fonts/simhei.ttf"),
                Path("C:/Windows/Fonts/consolab.ttf"),
            ]
        )
    candidates.extend(
        [
            Path("C:/Windows/Fonts/msyh.ttc"),
            Path("C:/Windows/Fonts/simsun.ttc"),
            Path("C:/Windows/Fonts/consola.ttf"),
        ]
    )
    for path in candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size)
            except Exception:
                continue
    return ImageFont.load_default()
