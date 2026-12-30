"""The selected submitted image must be present before all reference images in every visual message."""
import base64
from hashlib import sha256
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product.dacomp_judge import connect, visual_inputs


def test_visual_inputs_bind_candidate_bytes_and_complete_reference_set(tmp_path):
    candidate, reference = tmp_path / "chart.png", tmp_path / "other.png"
    candidate.write_bytes(b"selected")
    reference.write_bytes(b"unrelated")
    attachments = [candidate, reference]
    keys = [f"ref-{n}" for n in range(5)]

    def prompts(template, include_images):
        assert template == "visual template" and include_images
        for key in keys:
            segments = [dict(type="text", text="The answer")]
            for path in attachments:
                data = base64.b64encode(path.read_bytes()).decode()
                segments.append(dict(type="image_url", image_url={"url": "data:image/png;base64," + data}))
            yield key, [{"content": segments}]

    task = SimpleNamespace(need_gsb_vis=True, gsb_prompts=prompts, answer="The answer",
                           answer_images=[candidate], reference_images={key: [reference] for key in keys})
    check = visual_inputs(task, "visual template")
    assert check["candidate_sha256"] == [sha256(candidate.read_bytes()).hexdigest()]
    assert set(check["messages_sha256"]) == set(keys)
    attachments.reverse()
    with pytest.raises(ValueError, match="substituted"):
        visual_inputs(task, "visual template")
    attachments.reverse()
    keys.pop()
    with pytest.raises(ValueError, match="missing visual comparison"):
        visual_inputs(task, "visual template")


def test_judge_effort_preserves_native_generation_settings(tmp_path, monkeypatch):
    import sys

    import requests

    native = {"temperature": 0, "max_tokens": 16384}
    config = {"gemini-2.5-flash": {"generate_kwargs": native.copy()}}
    monkeypatch.setitem(sys.modules, "core.config", SimpleNamespace(
        model_config=config, VISION_CAPABLE_MODEL_CONFIGS=set()))
    monkeypatch.setenv("DEEPSEEK_KEY", "offline")
    monkeypatch.setattr(requests, "post", None)
    connect("deepseek-flash", "https://judge.invalid", "release", tmp_path)
    assert config["deepseek-flash"]["generate_kwargs"] == dict(native, reasoning_effort="low")
    assert config["gemini-2.5-flash"]["generate_kwargs"] == native


@pytest.mark.parametrize("missing", [False, True])
def test_native_judge_channels_share_one_outstanding_request(tmp_path, monkeypatch, missing):
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import requests

    config = {"gemini-2.5-flash": {"generate_kwargs": {"temperature": 0, "max_tokens": 16384}}}
    monkeypatch.setitem(sys.modules, "core.config", SimpleNamespace(
        model_config=config, VISION_CAPABLE_MODEL_CONFIGS=set()))
    monkeypatch.setenv("DEEPSEEK_KEY", "offline")
    monkeypatch.setattr(requests, "post", None)
    entered, release, second = Event(), Event(), Event()

    def send(self, url, **kwargs):
        if entered.is_set():
            second.set()
        entered.set()
        assert release.wait(3)
        return SimpleNamespace(status_code=200, json=lambda: {
            "model": "local", "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
            "usage": None if missing else {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}})

    monkeypatch.setattr(requests.Session, "post", send)
    calls = connect("local", "https://judge.invalid", "release", tmp_path)
    assert config["local"]["generate_kwargs"] == {"temperature": 0, "max_tokens": 16384}

    def issue():
        return requests.post("https://judge.invalid/chat/completions", headers={}, timeout=5, json={
            "model": "local", "messages": [{"content": "offline"}], "temperature": 0, "max_tokens": 16384})

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(issue)
        assert entered.wait(2)
        other = pool.submit(issue)
        try:
            assert not second.wait(0.15)
        finally:
            release.set()
        for pending in (first, other):
            if missing:
                with pytest.raises(SystemExit):
                    pending.result()
            else:
                assert pending.result().status_code == 200
    assert len(calls) == (1 if missing else 2)
    assert second.is_set() is not missing
