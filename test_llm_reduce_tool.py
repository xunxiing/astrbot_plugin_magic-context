from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hooks.llm_reduce_tool import _resolve_hard_context_dicts, apply_ctx_compact


@pytest.mark.asyncio
async def test_hard_context_prefers_longer_conversation_history():
    persistent_history = [
        {"role": "user", "content": "older context " * 100},
        {"role": "assistant", "content": "older answer " * 100},
        {"role": "user", "content": "newer context"},
    ]
    conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="cid-1"),
        get_conversation=AsyncMock(
            return_value=SimpleNamespace(
                history=__import__("json").dumps(persistent_history)
            )
        ),
    )
    plugin = SimpleNamespace(
        context=SimpleNamespace(conversation_manager=conversation_manager),
        _estimate_context_tokens=lambda items: sum(
            len(str(item.get("content", ""))) for item in items
        ),
    )

    selected, source = await _resolve_hard_context_dicts(
        plugin,
        "session-1",
        [{"role": "user", "content": "short runtime"}],
    )

    assert source == "conversation"
    assert selected == persistent_history


@pytest.mark.asyncio
async def test_hard_compact_binds_session_llm_before_historian_run():
    bind_historian_llm = Mock()

    async def run_compartment_agent(_session_id, _messages):
        assert historian.config["historian_timeout_ms"] == 52000
        assert historian.config["max_historian_retries"] == 0
        assert historian.config["historian_fallback_enabled"] is False
        return {
            "compartments": [{"end_message": 0}],
            "facts": [],
            "meta": {},
        }

    historian = SimpleNamespace(
        config={
            "historian_keep_recent": 1,
            "historian_timeout_ms": 30000,
            "max_historian_retries": 2,
            "historian_fallback_enabled": True,
        },
        _get_protected_tail_start=lambda messages: 1,
        run_compartment_agent=AsyncMock(side_effect=run_compartment_agent),
    )
    db = SimpleNamespace(
        get_compartments=AsyncMock(return_value=[]),
        get_or_create_session_meta=AsyncMock(return_value={}),
        update_session_meta=AsyncMock(),
        record_compaction_event=AsyncMock(),
    )
    plugin = SimpleNamespace(
        context=SimpleNamespace(
            conversation_manager=SimpleNamespace(
                get_curr_conversation_id=AsyncMock(return_value=None)
            )
        ),
        historian=historian,
        db=db,
        config={"historian_keep_recent_hard": 1},
        _bind_historian_llm=bind_historian_llm,
        _estimate_context_tokens=lambda items: 100,
        _resolve_request_context_limit=lambda event: 1000,
        _now_ms=lambda: 123,
    )
    event = SimpleNamespace(unified_msg_origin="napcat:GroupMessage:1030223077")
    run_context = SimpleNamespace(
        tool_call_timeout=60,
        messages=[
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "latest"},
        ],
    )

    result = await apply_ctx_compact(plugin, event, run_context, mode="hard")

    bind_historian_llm.assert_called_once_with(event.unified_msg_origin)
    historian.run_compartment_agent.assert_awaited_once()
    assert historian.config["historian_timeout_ms"] == 30000
    assert historian.config["max_historian_retries"] == 2
    assert historian.config["historian_fallback_enabled"] is True
    assert "Hard compaction stored" in result
