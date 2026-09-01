"""Regression coverage for TIL-703's post-compression Qwen boundary."""

from types import SimpleNamespace

from agent.conversation_loop import (
    _anchor_user_query_after_aborted_ollama_compression,
)


def _agent(*, aborted: bool = True, base_url: str = "http://127.0.0.1:11434/v1"):
    return SimpleNamespace(
        base_url=base_url,
        context_compressor=SimpleNamespace(_last_compress_aborted=aborted),
        session_id="cron_b1192ba484ee_20260831_130051",
    )


def test_aborted_ollama_compression_anchors_query_after_long_tool_tail():
    """Ollama may truncate the original head before Qwen renders messages."""
    original_query = "Execute the bounded Reef competitor-watch routine exactly."
    messages = [
        {"role": "system", "content": "Luke system prompt"},
        {"role": "user", "content": original_query},
    ]
    for index in range(40):
        messages.extend([
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call-{index}",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": f"call-{index}",
                "content": "x" * 4_000,
            },
        ])

    stored_shape = list(messages)
    anchored = _anchor_user_query_after_aborted_ollama_compression(
        _agent(), messages, original_query
    )

    assert anchored is True
    assert messages[:-1] == stored_shape
    assert messages[-1]["role"] == "user"
    assert original_query in messages[-1]["content"]
    assert "continue from the existing tool results" in messages[-1]["content"]


def test_aborted_ollama_compression_does_not_duplicate_tail_user():
    messages = [{"role": "user", "content": "live task"}]

    anchored = _anchor_user_query_after_aborted_ollama_compression(
        _agent(), messages, "live task"
    )

    assert anchored is False
    assert messages == [{"role": "user", "content": "live task"}]


def test_recovery_anchor_is_scoped_to_aborted_local_ollama_requests():
    messages = [{"role": "assistant", "content": "working"}]

    assert (
        _anchor_user_query_after_aborted_ollama_compression(
            _agent(aborted=False), messages, "task"
        )
        is False
    )
    assert (
        _anchor_user_query_after_aborted_ollama_compression(
            _agent(base_url="https://api.openai.com/v1"), messages, "task"
        )
        is False
    )
    assert messages == [{"role": "assistant", "content": "working"}]
