"""No model or docker invocation. Only genuinely absent attempts may be retried."""
import pytest

from environments.benchmarks.harness_product import official_dataclaw_recovery as recovery


def test_private_transfers_preserve_bytes_owner_and_mode(tmp_path, monkeypatch):
    import io
    import subprocess
    import tarfile

    from environments.benchmarks.harness_product.official_dataclaw_relay import OpenClawCommands

    body = b"synthetic\n\x00private"
    source = tmp_path / "probe"
    source.write_bytes(body)
    observed = []

    def capture(cmd, **opts):
        observed.append((cmd, opts))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", capture)
    transport = OpenClawCommands("private")
    for path in ("/root/.openclaw/openclaw.json", "/tmp/judge_prompt.txt"):
        result = transport.run(["docker", "cp", str(source), "private:" + path], capture_output=True, text=True)
        cmd, opts = observed.pop()
        folder, name = path.rsplit("/", 1)
        assert cmd == ["docker", "cp", "-", "private:" + folder + "/"] and result.stderr == ""
        with tarfile.open(fileobj=io.BytesIO(opts["input"])) as archive:
            entry, = archive.getmembers()
            assert (entry.name, entry.mode, entry.uid, entry.gid) == (name, 0o600, 0, 0)
            assert archive.extractfile(entry).read() == body
    ordinary = ["docker", "cp", str(source), "another:/tmp/judge_prompt.txt"]
    transport.run(ordinary)
    assert observed == [(ordinary, {})]


def test_failed_program_and_valid_negative_result_cannot_be_resubmitted():
    absent = dict(answer=None, verified=False, reply_status="failed", model_calls=[{"finish_reason": "length"}])
    assert recovery.missing(absent, {"submitted": False})
    for row, status in (
        (absent, {"submitted": False, "strict_match": False}),
        (absent, {"execution_error": "TypeError"}),
        (absent | {"answer": "program"}, {"submitted": False}),
        (absent | {"verified": True}, {"submitted": False}),
        (absent | {"model_calls": [{"finish_reason": "stop"}]}, {"submitted": False}),
    ):
        assert not recovery.missing(row, status)


def test_source_requires_dockerfile_and_image_identity(tmp_path, monkeypatch):
    (tmp_path / "image").mkdir()
    file = b"synthetic recipe"
    (tmp_path / "image/Dockerfile").write_bytes(file)
    (tmp_path / "build.log").write_text("in progress")
    monkeypatch.setattr(recovery, "DOCKERFILE", recovery.sha256(file).hexdigest())
    assert not recovery.attest(tmp_path, file, None, [], [])["ready"]
    with pytest.raises(ValueError, match="Dockerfile"):
        recovery.attest(tmp_path, b"changed recipe", None, [], [])
    image = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="not bound"):
        recovery.attest(tmp_path, file, image, [], [])
    (tmp_path / "build.log").write_text("exporting config " + image + "\nnaming to docker.io/library/"
                                        + recovery.SOURCE_TAG)
    monkeypatch.setattr(recovery.subprocess, "check_output", lambda *a, **k: b"22.04\nv22.1\nPython 3.10.1\n2026.3.23")
    with pytest.raises(ValueError, match="versions"):
        recovery.attest(tmp_path, file, image, [], [])
