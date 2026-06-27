import json
from typing import Any

from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext


def _normalize_text(text: str | None) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _shorten(text: str | None, limit: int = 72) -> str:
    raw = " ".join(str(text or "").strip().split())
    if len(raw) <= limit:
        return raw
    return raw[: limit - 3] + "..."


def _result_call_id(message_id: str | None) -> str | None:
    if not isinstance(message_id, str):
        return None
    if not message_id.startswith("tool:"):
        return None
    call_id = message_id[5:]
    return call_id or None


def _build_reduce_parameters() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "match": {
                "type": "string",
                "description": (
                    "A short prefix from the target tool args or tool result. "
                    "Use the first 5-12 characters and make it longer if ambiguous."
                ),
            },
            "kind": {
                "type": "string",
                "description": "Optional target kind: tool_call or tool_result.",
                "enum": ["tool_call", "tool_result"],
            },
            "tool_name": {
                "type": "string",
                "description": "Optional exact tool name filter.",
            },
        },
        "required": ["match"],
        "additionalProperties": False,
    }


def _build_compact_parameters() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "description": (
                    "lite = cleanup failed/error tool results only; "
                    "hard = historian summary compaction."
                ),
                "enum": ["lite", "hard"],
            },
            "force": {
                "type": "boolean",
                "description": (
                    "Optional. If true, bypass the protected-tail constraint "
                    "so even the most recent context can be compacted. "
                    "Use only when you are certain earlier context is no longer needed."
                ),
            },
        },
        "required": ["mode"],
        "additionalProperties": False,
    }


def _build_tool_groups(tags: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active_tags = [tag for tag in tags if tag.get("status") == "active"]
    call_tags: dict[str, dict[str, Any]] = {}
    result_tags: dict[str, list[dict[str, Any]]] = {}

    for tag in active_tags:
        tag_type = tag.get("type")
        if tag_type == "tool_call":
            message_id = str(tag.get("message_id", "") or "")
            if message_id:
                call_tags[message_id] = tag
        elif tag_type == "tool_result":
            call_id = _result_call_id(tag.get("message_id"))
            if call_id:
                result_tags.setdefault(call_id, []).append(tag)

    groups: list[dict[str, Any]] = []
    for call_id in sorted(set(call_tags) | set(result_tags)):
        call_tag = call_tags.get(call_id)
        result_group = sorted(
            result_tags.get(call_id, []),
            key=lambda item: int(item.get("tag_number", 0) or 0),
        )
        tool_name = str(call_tag.get("tool_name", "") or "") if call_tag else ""
        call_text = str(call_tag.get("original_text", "") or "") if call_tag else ""
        result_texts = [
            str(tag.get("original_text", "") or "")
            for tag in result_group
            if str(tag.get("original_text", "") or "").strip()
        ]
        tag_numbers = []
        if call_tag:
            tag_numbers.append(int(call_tag.get("tag_number", 0) or 0))
        tag_numbers.extend(int(tag.get("tag_number", 0) or 0) for tag in result_group)
        tag_numbers = [value for value in tag_numbers if value > 0]
        if not tag_numbers:
            continue
        groups.append(
            {
                "call_id": call_id,
                "tool_name": tool_name,
                "call_tag": call_tag,
                "result_tags": result_group,
                "call_text": call_text,
                "result_texts": result_texts,
                "tag_numbers": sorted(set(tag_numbers)),
                "max_tag_number": max(tag_numbers),
                "sample": _shorten(result_texts[0] if result_texts else call_text),
            }
        )
    groups.sort(key=lambda item: item["max_tag_number"])
    return groups


def resolve_ctx_reduce_target(
    tags: list[dict[str, Any]],
    match: str,
    *,
    kind: str | None = None,
    tool_name: str | None = None,
    protected_tags: int = 20,
) -> dict[str, Any]:
    match_norm = _normalize_text(match)
    if not match_norm:
        return {"ok": False, "error": "Error: `match` is required."}

    if kind and kind not in {"tool_call", "tool_result"}:
        return {
            "ok": False,
            "error": "Error: `kind` must be `tool_call` or `tool_result`.",
        }

    active_tag_numbers = sorted(
        (
            int(tag.get("tag_number", 0) or 0)
            for tag in tags
            if tag.get("status") == "active"
        ),
        reverse=True,
    )
    protected_set = set(active_tag_numbers[: max(0, int(protected_tags))])
    groups = _build_tool_groups(tags)
    if tool_name:
        tool_name_norm = tool_name.strip().lower()
        groups = [
            group
            for group in groups
            if str(group.get("tool_name", "") or "").strip().lower() == tool_name_norm
        ]

    matched: list[dict[str, Any]] = []
    for group in groups:
        candidate_texts: list[str] = []
        if kind in (None, "tool_call"):
            if group["call_text"]:
                candidate_texts.append(group["call_text"])
            if group["tool_name"]:
                candidate_texts.append(group["tool_name"])
        if kind in (None, "tool_result"):
            candidate_texts.extend(group["result_texts"])

        normalized = [_normalize_text(text) for text in candidate_texts if text]
        if any(text.startswith(match_norm) for text in normalized):
            matched.append(group)

    if not matched:
        return {
            "ok": False,
            "error": (
                "Error: no active tool context matched that prefix. "
                "Use the first 5-12 characters from the target tool args or tool result, "
                "and add `tool_name` if needed."
            ),
        }

    if len(matched) > 1:
        previews = []
        for group in matched[:3]:
            label = group.get("tool_name") or "(unknown tool)"
            sample = group.get("sample") or "(empty)"
            previews.append(f"`{label}` -> `{sample}`")
        return {
            "ok": False,
            "error": (
                "Error: that prefix matched multiple tool contexts: "
                + "; ".join(previews)
                + ". Provide a longer prefix."
            ),
        }

    chosen = matched[0]
    if any(tag_number in protected_set for tag_number in chosen["tag_numbers"]):
        return {
            "ok": False,
            "error": (
                "Error: the matched tool context is still inside the protected recent window. "
                "Pick an older tool call/result."
            ),
        }

    return {"ok": True, "group": chosen}


def _messages_to_context_dicts(messages: list[Any]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for msg in messages:
        if hasattr(msg, "model_dump"):
            serialized.append(msg.model_dump())
        elif isinstance(msg, dict):
            serialized.append(dict(msg))
        else:
            serialized.append(
                {
                    "role": getattr(msg, "role", ""),
                    "content": getattr(msg, "content", None),
                    "tool_calls": getattr(msg, "tool_calls", None),
                    "tool_call_id": getattr(msg, "tool_call_id", None),
                }
            )
    return serialized


async def _load_conversation_context_dicts(
    plugin, session_id: str
) -> list[dict[str, Any]]:
    conv_mgr = plugin.context.conversation_manager
    conversation_id = await conv_mgr.get_curr_conversation_id(session_id)
    if not conversation_id:
        logger.debug("[MagicContext] hard compact: no current conversation id")
        return []
    conversation = await conv_mgr.get_conversation(session_id, conversation_id)
    raw_history = getattr(conversation, "history", None) if conversation else None
    if not raw_history:
        logger.debug(
            "[MagicContext] hard compact: conversation %s has no persisted history",
            conversation_id,
        )
        return []
    try:
        parsed = json.loads(raw_history)
    except Exception as exc:
        logger.warning(
            "[MagicContext] hard compact: failed to parse conversation %s history: %s",
            conversation_id,
            exc,
        )
        return []
    if not isinstance(parsed, list):
        logger.warning(
            "[MagicContext] hard compact: conversation %s history is %s, not list",
            conversation_id,
            type(parsed).__name__,
        )
        return []
    items = [dict(item) for item in parsed if isinstance(item, dict)]
    logger.info(
        "[MagicContext] hard compact: loaded conversation history cid=%s messages=%s",
        conversation_id,
        len(items),
    )
    return items


async def _resolve_hard_context_dicts(
    plugin,
    session_id: str,
    runtime_context_dicts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    persistent_context_dicts = await _load_conversation_context_dicts(
        plugin, session_id
    )
    runtime_tokens = plugin._estimate_context_tokens(runtime_context_dicts)
    if not persistent_context_dicts:
        logger.info(
            "[MagicContext] hard compact: using runtime context messages=%s tokens=%s",
            len(runtime_context_dicts),
            runtime_tokens,
        )
        return runtime_context_dicts, "runtime"

    persistent_tokens = plugin._estimate_context_tokens(persistent_context_dicts)
    logger.info(
        "[MagicContext] hard compact: source candidates runtime=%s/%s conversation=%s/%s",
        len(runtime_context_dicts),
        runtime_tokens,
        len(persistent_context_dicts),
        persistent_tokens,
    )
    if persistent_tokens > runtime_tokens or len(persistent_context_dicts) > len(
        runtime_context_dicts
    ):
        logger.info("[MagicContext] hard compact: selected source=conversation")
        return persistent_context_dicts, "conversation"
    logger.info("[MagicContext] hard compact: selected source=runtime")
    return runtime_context_dicts, "runtime"


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "") or ""))
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    if content is None:
        return ""
    return str(content)


def _resolve_explicit_hard_keep_recent(
    plugin, context_dicts: list[dict[str, Any]]
) -> int:
    configured = int(
        plugin.config.get(
            "historian_keep_recent_hard",
            plugin.config.get("historian_keep_recent", 10),
        )
    )
    user_count = sum(
        1
        for item in context_dicts
        if item.get("role") == "user" and _message_text(item).strip()
    )
    if user_count <= 1:
        return max(1, configured)
    # Explicit tool calls should be usable for testing and emergency cleanup:
    # keep the latest user turn, but do not protect the entire short session.
    return max(1, min(configured, user_count - 1))


def _resolve_hard_tool_timeout_ms(plugin, run_context) -> int:
    tool_timeout = getattr(run_context, "tool_call_timeout", None)
    configured_ms = int(plugin.config.get("historian_timeout_ms", 30000) or 30000)
    if not tool_timeout:
        return configured_ms
    try:
        tool_timeout_s = float(tool_timeout)
    except (TypeError, ValueError):
        return configured_ms
    # Leave enough time for cleanup, DB writes, and the tool result to return.
    budget_ms = max(5000, int((tool_timeout_s - 8) * 1000))
    return budget_ms


def _restore_config_value(config: dict, key: str, old_value: Any) -> None:
    if old_value is None:
        config.pop(key, None)
    else:
        config[key] = old_value


async def apply_ctx_reduce(
    plugin,
    event: AstrMessageEvent,
    run_context: ContextWrapper[AstrAgentContext],
    *,
    match: str,
    kind: str | None = None,
    tool_name: str | None = None,
) -> str:
    session_id = event.unified_msg_origin
    tags = await plugin.db.get_tags_by_session(session_id)
    resolved = resolve_ctx_reduce_target(
        tags,
        match,
        kind=kind,
        tool_name=tool_name,
        protected_tags=int(plugin.config.get("protected_tags", 20)),
    )
    if not resolved.get("ok"):
        return str(resolved.get("error", "Error: ctx_reduce failed."))

    group = resolved["group"]
    dropped = 0
    for tag_number in group["tag_numbers"]:
        await plugin.db.update_tag_drop_mode(session_id, tag_number, "full")
        await plugin.db.update_tag_status(session_id, tag_number, "dropped")
        dropped += 1

    await plugin.heuristic.cleanup_phase(event, run_context)
    tool_label = group.get("tool_name") or "tool context"
    sample = group.get("sample") or _shorten(match)
    return (
        f"Dropped {dropped} context item(s) for `{tool_label}`. "
        f"Matched prefix: `{sample}`."
    )


async def apply_ctx_compact(
    plugin,
    event: AstrMessageEvent,
    run_context: ContextWrapper[AstrAgentContext],
    *,
    mode: str,
    force: bool = False,
) -> str:
    session_id = event.unified_msg_origin
    mode = str(mode or "").strip().lower()
    if mode not in {"lite", "hard"}:
        return "Error: `mode` must be `lite` or `hard`."

    context_dicts = _messages_to_context_dicts(list(run_context.messages))
    input_tokens = plugin._estimate_context_tokens(context_dicts)
    context_limit = plugin._resolve_request_context_limit(event)
    ratio = input_tokens / max(context_limit, 1)

    if mode == "lite":
        (
            dropped_count,
            saved_tokens,
        ) = await plugin.idle_compaction._apply_lite_tool_compaction(session_id)
        if dropped_count <= 0:
            return "No eligible old tool context was found for lite compaction."
        await plugin.heuristic.cleanup_phase(event, run_context)
        await plugin.db.update_session_meta(
            session_id,
            last_compaction_at=plugin._now_ms(),
            last_compaction_mode="lite",
            last_compaction_input_tokens=input_tokens,
            last_compaction_ratio=ratio,
            last_compaction_context_limit=context_limit,
        )
        await plugin.db.record_compaction_event(
            session_id,
            mode="lite",
            source="llm_tool",
            input_tokens=input_tokens,
            saved_tokens=saved_tokens,
            context_limit=context_limit,
            ratio=ratio,
        )
        return (
            f"Lite compaction dropped {dropped_count} old tool context item(s) "
            f"and saved about {saved_tokens} input tokens."
        )

    context_dicts, context_source = await _resolve_hard_context_dicts(
        plugin, session_id, context_dicts
    )
    input_tokens = plugin._estimate_context_tokens(context_dicts)
    ratio = input_tokens / max(context_limit, 1)
    bind_historian_llm = getattr(plugin, "_bind_historian_llm", None)
    if callable(bind_historian_llm):
        bind_historian_llm(session_id)
    elif getattr(plugin.historian, "_llm_fn", None) is None:
        return (
            "Hard compaction cannot run because the historian LLM backend is not bound."
        )

    old_keep_recent = plugin.historian.config.get("historian_keep_recent")
    old_timeout_ms = plugin.historian.config.get("historian_timeout_ms")
    old_max_retries = plugin.historian.config.get("max_historian_retries")
    old_fallback_enabled = plugin.historian.config.get("historian_fallback_enabled")
    keep_recent = (
        0 if force else _resolve_explicit_hard_keep_recent(plugin, context_dicts)
    )
    tool_timeout_ms = _resolve_hard_tool_timeout_ms(plugin, run_context)
    user_count = sum(
        1
        for item in context_dicts
        if item.get("role") == "user" and _message_text(item).strip()
    )
    try:
        plugin.historian.config["historian_keep_recent"] = keep_recent
        plugin.historian.config["historian_timeout_ms"] = tool_timeout_ms
        plugin.historian.config["max_historian_retries"] = 0
        plugin.historian.config["historian_fallback_enabled"] = False
        protected_tail_start = plugin.historian._get_protected_tail_start(context_dicts)
        prior_compartments = await plugin.db.get_compartments(session_id)
        offset = (
            int(prior_compartments[-1].get("end_message", -1) or -1) + 1
            if prior_compartments
            else 0
        )
        logger.info(
            "[MagicContext] hard compact: session=%s source=%s messages=%s users=%s "
            "tokens=%s/%s keep_recent=%s historian_timeout_ms=%s prior_compartments=%s offset=%s protected_tail_start=%s",
            session_id,
            context_source,
            len(context_dicts),
            user_count,
            input_tokens,
            context_limit,
            keep_recent,
            tool_timeout_ms,
            len(prior_compartments),
            offset,
            protected_tail_start,
        )
        result = await plugin.historian.run_compartment_agent(session_id, context_dicts)
    finally:
        _restore_config_value(
            plugin.historian.config, "historian_keep_recent", old_keep_recent
        )
        _restore_config_value(
            plugin.historian.config, "historian_timeout_ms", old_timeout_ms
        )
        _restore_config_value(
            plugin.historian.config, "max_historian_retries", old_max_retries
        )
        _restore_config_value(
            plugin.historian.config,
            "historian_fallback_enabled",
            old_fallback_enabled,
        )

    if not result or not result.get("compartments"):
        meta = await plugin.db.get_or_create_session_meta(session_id)
        last_error = str(meta.get("historian_last_error", "") or "").strip()
        logger.warning(
            "[MagicContext] hard compact failed: source=%s messages=%s users=%s "
            "offset=%s protected_tail_start=%s last_error=%s",
            context_source,
            len(context_dicts),
            user_count,
            offset,
            protected_tail_start,
            last_error or "(none)",
        )
        detail = f" Source: {context_source}."
        if last_error:
            detail += f" Historian error: {last_error}"
        return (
            "Hard compaction did not find any new older context to summarize." + detail
        )

    last_end = max(comp["end_message"] for comp in result["compartments"])
    await plugin.db.update_session_meta(
        session_id,
        last_compaction_at=plugin._now_ms(),
        last_compaction_mode="hard",
        last_compaction_input_tokens=input_tokens,
        last_compaction_ratio=ratio,
        last_compaction_source_end_message=last_end,
        last_compaction_context_limit=context_limit,
    )
    await plugin.db.record_compaction_event(
        session_id,
        mode="hard",
        source="llm_tool",
        input_tokens=input_tokens,
        saved_tokens=0,
        context_limit=context_limit,
        ratio=ratio,
    )
    return (
        f"Hard compaction stored {len(result['compartments'])} summary compartment(s). "
        f"Source: {context_source}. They will be injected on the next model step."
    )


@dataclass
class CtxReduceTool(FunctionTool[AstrAgentContext]):
    name: str = "ctx_reduce"
    description: str = (
        "Deterministically remove old tool calls/results by matching a short text prefix. "
        "Best for stale tool outputs you already used."
    )
    parameters: dict = Field(default_factory=_build_reduce_parameters)
    plugin: Any = None

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs,
    ) -> ToolExecResult:
        if self.plugin is None:
            return "Error: ctx_reduce tool is not initialized."
        return await apply_ctx_reduce(
            self.plugin,
            context.context.event,
            context,
            match=str(kwargs.get("match", "") or ""),
            kind=kwargs.get("kind"),
            tool_name=kwargs.get("tool_name"),
        )


@dataclass
class CtxCompactTool(FunctionTool[AstrAgentContext]):
    name: str = "ctx_compact"
    description: str = (
        "Compact the current session. "
        "`lite` cleans up failed/error tool results only; "
        "`hard` stores historian summaries for older context. "
        "Set force=true to bypass the protected-tail constraint."
    )
    parameters: dict = Field(default_factory=_build_compact_parameters)
    plugin: Any = None

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        **kwargs,
    ) -> ToolExecResult:
        if self.plugin is None:
            return "Error: ctx_compact tool is not initialized."
        force_value = kwargs.get("force")
        force = bool(force_value) if force_value is not None else False
        return await apply_ctx_compact(
            self.plugin,
            context.context.event,
            context,
            mode=str(kwargs.get("mode", "") or ""),
            force=force,
        )
