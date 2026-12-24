"""Offline transport limits for the data analysis evaluation runner."""
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import product


@pytest.mark.asyncio
@pytest.mark.parametrize("output,seconds,expected", [(4096, 180, 60), (16384, 90, 90), (16384, 240, 120)])
async def test_limits_fail_before_transport_and_long_replies_respect_task(tmp_path, monkeypatch, output, seconds, expected):
    from contextlib import asynccontextmanager
    from harness.runtime.models import ModelConfig

    monkeypatch.setattr(product, "formal_config", lambda: ModelConfig(
        provider="openai", model="offline", timeout_sec=60, max_output_tokens=4096))
    case = SimpleNamespace(suite="offline", fingerprint=lambda: ("test", []))
    calls = []

    @asynccontextmanager
    async def fake(*args, config, **kwargs):
        calls.append(config.timeout_sec)
        raise RuntimeError("stop before transport")
        yield

    monkeypatch.setattr(product, "model_for", fake)
    monkeypatch.setattr(product, "LIMIT_TOOLS", 24)
    budget = tmp_path / "budget.json"
    options = dict(max_calls=3, retries=0, url=None, model_name="offline", formal_gpt=True,
                   max_output_tokens=output, time_budget=seconds)
    budget.write_text(json.dumps({"tools": 240}), encoding="utf-8")
    with pytest.raises(ValueError, match="mismatch.*tools"):
        await product.run_case(case, tmp_path / "drift", **options)
    assert calls == []
    with pytest.raises(RuntimeError, match="stop before transport"):
        await product.run_case(case, tmp_path / "explicit", tool_budget=240, **options)
    assert calls == [expected]
    budget.write_text(json.dumps({"request_timeout_sec": 150}), encoding="utf-8")
    with pytest.raises(ValueError, match="mismatch.*request_timeout_sec"):
        await product.run_case(case, tmp_path / "drift-time", **options)
    for i, invalid in enumerate((False, 0, seconds + 1, 1.5)):
        with pytest.raises(ValueError, match="request timeout"):
            await product.run_case(case, tmp_path / f"bad-{i}", request_timeout_sec=invalid, **options)
    assert calls == [expected]
    if seconds >= 150:
        with pytest.raises(RuntimeError, match="stop before transport"):
            await product.run_case(case, tmp_path / "pinned-time", request_timeout_sec=150, **options)
        assert calls == [expected, 150]
