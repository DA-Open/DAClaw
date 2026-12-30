"""No network, credentials or model calls. Exercise boundaries at the actual transport layer."""
from base64 import b64encode
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import official_dataclaw_native as claw
from environments.benchmarks.harness_product import official_dataclaw_relay as relay
from environments.benchmarks.harness_product import official_dv_sample as dv


def _png(body):
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64encode(body).decode()}}


def test_only_public_reference_and_ordered_visual_judge_pair():
    public, gold, candidate = (sha256(x).hexdigest() for x in (b"ref", b"gold", b"output"))
    body = dict(model=dv.ds.MODEL, max_tokens=16384, temperature=0, top_p=1,
                messages=[{"role": "user", "content": [_png(b"ref")]}])
    assert dv.verify_request(body, [public], solver=True)["image_sha256"] == [public]
    body["messages"][0]["content"].append(_png(b"gold"))
    with pytest.raises(ValueError, match="mismatch"):
        dv.verify_request(body, [public], solver=True)
    body["max_tokens"] = 18096
    body["messages"][0]["content"] = [_png(b"gold"), _png(b"output")]
    assert dv.verify_request(body, [gold, candidate], solver=False)["max_tokens"] == 18096
    with pytest.raises(ValueError, match="mismatch"):
        dv.verify_request(body, [candidate, gold], solver=False)


def test_solver_process_receives_only_stdin_and_readonly_public_files(tmp_path, monkeypatch):
    code = b"print(123)"
    monkeypatch.setenv("DEEPSEEK_KEY", "sentinel-not-a-real-secret")

    def fake(args, **kwargs):
        assert kwargs["input"] == code
        assert "--network=none" in args and "--read-only" in args and "--cap-drop=ALL" in args
        assert args.count("--mount") == 1 and args[args.index("--mount") + 1].endswith("dst=/source,readonly")
        assert "--user=65534:65534" in args
        assert "sentinel-not-a-real-secret" not in str(args) and code.decode() not in str(args)
        return SimpleNamespace(returncode=0, stdout=b"EXIT 0\n123\n")

    monkeypatch.setattr(claw.subprocess, "run", fake)
    assert claw.sandbox(tmp_path, code, 30, image="local-image").startswith("EXIT 0")


def test_relay_blocks_provider_drift_and_duplicate_requests_even_after_failure(tmp_path):
    received = []

    def failing(payload):
        received.append(payload)
        raise TimeoutError

    budget = relay.Budget(tmp_path, failing)
    body = dict(model=relay.ds.MODEL, messages=[{"role": "user", "content": "probe"}], max_tokens=16384)
    raw = json.dumps(body).encode()
    with pytest.raises(ValueError):
        budget.respond(raw)
    budget.phase = "outcome"
    for extra in (dict(model="other"), dict(n=2), dict(max_tokens=65536)):
        with pytest.raises(ValueError):
            budget.respond(json.dumps(body | extra).encode())
    with pytest.raises(TimeoutError):
        budget.respond(raw)
    with pytest.raises(FileExistsError):
        budget.respond(raw)
    budget.phase = "process"
    with pytest.raises(TimeoutError):
        budget.respond(raw)
    assert received == [raw, raw]
