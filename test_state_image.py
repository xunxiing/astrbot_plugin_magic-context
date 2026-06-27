from types import SimpleNamespace

from hooks.state_image import (
    StateBreakdown,
    build_context_breakdown,
    build_effective_request_history,
    estimate_tool_defs_tokens,
    render_state_image,
)


def test_estimate_tool_defs_tokens_counts_active_tools_only():
    tool_mgr = SimpleNamespace(
        func_list=[
            SimpleNamespace(
                name="active_tool",
                description="hello",
                parameters={"type": "object", "properties": {"q": {"type": "string"}}},
                active=True,
            ),
            SimpleNamespace(
                name="inactive_tool",
                description="skip",
                parameters={"type": "object", "properties": {}},
                active=False,
            ),
        ]
    )

    assert estimate_tool_defs_tokens(tool_mgr) > 0


def test_build_context_breakdown_separates_conversation_and_tool_tokens():
    history = [
        {"role": "user", "content": "hello user"},
        {
            "role": "assistant",
            "content": "need tool",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "web_search", "arguments": '{"q":"astrbot"}'},
                }
            ],
        },
        {"role": "tool", "content": "tool result text"},
    ]
    tool_mgr = SimpleNamespace(
        func_list=[
            SimpleNamespace(
                name="web_search",
                description="search",
                parameters={"type": "object", "properties": {"q": {"type": "string"}}},
                active=True,
            )
        ]
    )

    breakdown = build_context_breakdown(
        history,
        "persona prompt",
        tool_mgr,
        {"provider_settings": {"prompt_prefix": "prefix"}},
    )

    assert breakdown.system_tokens > 0
    assert breakdown.conversation_tokens > 0
    assert breakdown.tool_tokens > 0
    assert breakdown.tool_defs_tokens > 0
    assert breakdown.total_tokens >= (
        breakdown.system_tokens
        + breakdown.conversation_tokens
        + breakdown.tool_tokens
        + breakdown.tool_defs_tokens
    )


def test_render_state_image_writes_png():
    snapshot = {
        "session_id": "test-session",
        "current_tokens": 1200,
        "context_limit": 10000,
        "ratio": 0.12,
        "breakdown": StateBreakdown(
            system_tokens=100,
            conversation_tokens=300,
            tool_tokens=200,
            tool_defs_tokens=600,
        ),
        "compartments": 1,
        "facts": 2,
        "pending_ops": 3,
        "queue_status": "idle",
        "last_compaction_mode": "lite",
        "total_tokens_used": 5600,
        "total_messages_processed": 18,
        "raw_history_messages": 20,
        "effective_context_messages": 8,
        "active_tags": 12,
        "dropped_tags": 4,
        "recent_samples": [
            {"ratio": 0.05},
            {"ratio": 0.12},
        ],
    }

    output = render_state_image(snapshot)

    assert output.exists()
    assert output.suffix == ".png"


def test_effective_history_applies_hard_compartment_tail():
    history = [
        {"role": "user", "content": "old user " * 100},
        {"role": "assistant", "content": "old assistant " * 100},
        {"role": "user", "content": "fresh question"},
    ]
    effective = build_effective_request_history(
        history,
        tags=[],
        compartments=[
            {
                "start_message": 0,
                "end_message": 1,
                "title": "旧内容",
                "content": "旧内容摘要",
            }
        ],
        facts=[],
        session_id="session-1",
    )

    assert len(effective) == 2
    assert "旧内容摘要" in effective[0]["content"]
    assert effective[1]["content"] == "fresh question"


def test_effective_history_applies_dropped_tool_result():
    history = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "search", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "large result"},
        {"role": "user", "content": "next"},
    ]
    effective = build_effective_request_history(
        history,
        tags=[
            {
                "status": "dropped",
                "type": "tool_call",
                "message_id": "call-1",
                "drop_mode": "full",
            },
            {
                "status": "dropped",
                "type": "tool_result",
                "message_id": "tool:call-1",
                "drop_mode": "full",
            },
        ],
        compartments=[],
        facts=[],
        session_id="session-1",
    )

    assert effective == [{"role": "user", "content": "next"}]
