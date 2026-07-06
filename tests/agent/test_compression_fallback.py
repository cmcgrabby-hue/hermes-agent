"""Regression tests for the secondary-provider compression fallback
(auxiliary.compression.fallback) added 2026-07-06.

Pins the invariants that matter for shared, all-agent context-compression code:
  1. A retryable PRIMARY failure (401/timeout/…) retries the summary on the configured
     fallback provider, BEFORE the main-model fallback.
  2. The fallback call bypasses task config and carries NO task extra_body / main_runtime
     (so the primary's Nous reasoning_effort:none can't leak into Anthropic).
  3. An agent WITHOUT the config key never touches the fallback (byte-for-byte legacy path).
  4. primary-fail + fallback-fail terminates (bounded) and returns None (transcript preserved).
  5. Fallback state does not leak across compressions — the next compression always tries the
     cheap primary first.
  6. A model-only fallback config (no provider/base_url) is refused (would route back to primary).
"""

from unittest.mock import MagicMock, patch

from agent.context_compressor import ContextCompressor


def _compressor(fallback=None):
    with patch("agent.context_compressor.get_model_context_length", return_value=1_000_000):
        c = ContextCompressor(
            model="deepseek/deepseek-v4-flash",
            provider="openai",
            base_url="https://inference-api.nousresearch.com/v1",
            threshold_percent=0.85,
            protect_first_n=1,
            protect_last_n=1,
            quiet_mode=True,
        )
    # Inject the fallback config directly, bypassing load_config().
    c._compression_fallback = fallback
    c._compression_fallback_loaded = True
    return c


def _resp(content):
    r = MagicMock()
    r.choices = [MagicMock()]
    r.choices[0].message.content = content
    return r


def _auth_error():
    e = Exception("Error code: 401 - {'message': 'invalid, blocked or out of funds'}")
    e.status_code = 401
    return e


_FALLBACK = {"provider": "anthropic", "model": "anthropic/claude-haiku-4-5", "timeout": 120}

# Enough turns that compress(force=True) actually summarizes a middle window.
_MSGS = [
    {"role": "user", "content": "ship order " * 20},
    {"role": "assistant", "content": "shipped ok " * 20},
] * 12


def _router(anthropic_ok=True):
    """call_llm side_effect: primary (no explicit provider) raises 401; anthropic succeeds/fails."""
    seq = []

    def _side_effect(**kw):
        is_anthropic = kw.get("provider") == "anthropic"
        seq.append("anthropic" if is_anthropic else "primary")
        if is_anthropic and anthropic_ok:
            return _resp("FALLBACK SUMMARY: order shipped via USPS, no issues.")
        raise _auth_error()

    return seq, _side_effect


def test_fallback_fires_on_primary_auth_error():
    seq, side = _router(anthropic_ok=True)
    c = _compressor(_FALLBACK)
    with patch("agent.context_compressor.call_llm", side_effect=side):
        c.compress(_MSGS, force=True)
    assert seq == ["primary", "anthropic"], seq


def test_fallback_call_kwargs_are_isolated():
    """The fallback call must carry extra_body={} and NO task=/main_runtime= (no leak)."""
    captured = {}

    def _side_effect(**kw):
        if kw.get("provider") == "anthropic":
            captured.update(kw)
            return _resp("ok")
        raise _auth_error()

    c = _compressor(_FALLBACK)
    with patch("agent.context_compressor.call_llm", side_effect=_side_effect):
        c.compress(_MSGS, force=True)
    assert captured.get("provider") == "anthropic"
    assert captured.get("extra_body") == {}
    assert "task" not in captured
    assert "main_runtime" not in captured


def test_no_config_agent_never_uses_fallback():
    seq, side = _router(anthropic_ok=True)
    c = _compressor(fallback=None)  # unconfigured
    with patch("agent.context_compressor.call_llm", side_effect=side):
        c.compress(_MSGS, force=True)
    assert seq == ["primary"], seq
    assert "anthropic" not in seq


def test_both_fail_terminates_and_preserves():
    seq, side = _router(anthropic_ok=False)
    c = _compressor(_FALLBACK)
    with patch("agent.context_compressor.call_llm", side_effect=side):
        out = c.compress(_MSGS, force=True)
    # Bounded: primary + one fallback attempt (main-model retry is skipped when summary_model == model).
    assert seq == ["primary", "anthropic"], seq
    # Transcript preserved (compression aborted, not replaced with a placeholder).
    assert out == _MSGS


def test_flags_reset_across_compressions():
    """After a fallback, the NEXT compression tries the cheap primary first (no state leak)."""
    seq1, side1 = _router(anthropic_ok=True)
    c = _compressor(_FALLBACK)
    with patch("agent.context_compressor.call_llm", side_effect=side1):
        c.compress(_MSGS, force=True)
    assert seq1 == ["primary", "anthropic"]
    assert c._use_compression_fallback is False
    assert c._compression_fallback_used is False

    seq2, side2 = _router(anthropic_ok=True)
    with patch("agent.context_compressor.call_llm", side_effect=side2):
        c.compress(_MSGS, force=True)
    assert seq2 == ["primary", "anthropic"], seq2  # primary retried first, not skipped


def test_auth_flag_cleared_on_fallback_success():
    seq, side = _router(anthropic_ok=True)
    c = _compressor(_FALLBACK)
    with patch("agent.context_compressor.call_llm", side_effect=side):
        c.compress(_MSGS, force=True)
    assert c._last_summary_auth_failure is False


def test_model_only_fallback_config_is_refused():
    """A fallback with a model but no provider/base_url would route back to the primary — refuse it."""
    c = _compressor(fallback=None)
    c._compression_fallback_loaded = False  # force a real load
    cfg = {"auxiliary": {"compression": {"fallback": {"model": "claude-haiku-4-5"}}}}
    with patch("hermes_cli.config.load_config", return_value=cfg):
        assert c._load_compression_fallback() is None


def test_provider_only_fallback_config_is_accepted():
    c = _compressor(fallback=None)
    c._compression_fallback_loaded = False
    cfg = {"auxiliary": {"compression": {"fallback": {"provider": "anthropic", "model": "anthropic/claude-haiku-4-5"}}}}
    with patch("hermes_cli.config.load_config", return_value=cfg):
        fb = c._load_compression_fallback()
    assert fb and fb.get("provider") == "anthropic"
