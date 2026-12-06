"""The parser service owns the file mapping, image and sandbox settings."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from harness.contracts import AuthorizedCall
from harness.tools import parse_client, parse_executor
from harness.tools.connectors.data_profile import DataProfileConnector
from harness.tools.local_process import LocalProcessTerminated


def test_staging_copies_only_the_authorized_version(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    source = data / "sales.csv"
    source.write_text("amount\n3\n", encoding="utf-8")
    (data / "neighbor.txt").write_text("private fixture", encoding="utf-8")
    staging = tmp_path / "scratch"
    staging.mkdir()
    args = {"path": "/data/sales.csv"}
    with parse_executor.staged(
        "profile", args, {"/data/sales.csv": None}, {"/data": data},
        staging, Path("/daemon/scratch"),
    ) as (request, bindings, digests):
        assert request["path"] == "/inputs/0/sales.csv"
        assert len(bindings) == 1
        saved = Path(bindings[0][0]).relative_to("/daemon/scratch")
        assert (staging / saved).read_bytes() == source.read_bytes()
        assert len(digests["/data/sales.csv"]) == 64
        assert not list(staging.rglob("neighbor.txt"))
    assert not list(staging.iterdir())


def test_staging_refuses_unregistered_or_changed_files(tmp_path):
    source = tmp_path / "sales.csv"
    source.write_text("amount\n3\n", encoding="utf-8")
    staging = tmp_path / "scratch"
    staging.mkdir()
    with pytest.raises(ValueError, match="registered"):
        with parse_executor.staged("profile", {"path": "/data/sales.csv"}, {}, {"/data": tmp_path},
                                   staging, Path("/daemon/scratch")):
            pytest.fail("opened an unregistered file")
    with pytest.raises(ValueError, match="version"):
        with parse_executor.staged("profile", {"path": "/data/sales.csv"}, {"/data/sales.csv": "0" * 64},
                                   {"/data": tmp_path}, staging, Path("/daemon/scratch")):
            pytest.fail("opened bytes other than the registered version")


def test_worker_image_cannot_control_daemon_socket():
    manifest = yaml.safe_load(Path("docker-compose.harness.yml").read_text(encoding="utf-8"))
    services = manifest["services"]
    for lane in ("foreground", "background"):
        assert all("/var/run/docker.sock" not in volume for volume in services[lane]["volumes"])
        assert "/run/harness-parser/parse.sock" == services[lane]["environment"]["DARAOS_HARNESS_PARSER_SOCKET"]
    assert any("/var/run/docker.sock" in volume for volume in services["parser"]["volumes"])

@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "code"), [
    ({"container_oom": "isolated parser container was OOM-killed"}, "parser_oom"),
    ({"timeout": "isolated parser exceeded its time limit"}, "deadline_exceeded"),
    ({"memory_limit": "profile engine exhausted its memory allowance"}, "limits_exceeded"),
    ({"stopped": "isolated parser exited (143)"}, "tool_error"),
])
async def test_profile_keeps_parser_failure_codes(tmp_path, monkeypatch, reply, code):
    monkeypatch.setenv(parse_client.IMAGE_VARIABLE, "fixed-parser")
    monkeypatch.setattr(parse_client, "_exchange", AsyncMock(return_value=reply))
    call = AuthorizedCall(scope_id="one", task_id="task", attempt_id="attempt", action_id="action",
                          tool="data.profile", logical_key="action", args={"path": str(tmp_path / "test.csv")})
    result = await DataProfileConnector(None).execute(call)
    assert result.error.code == code, result


@pytest.mark.asyncio
async def test_startup_requires_expected_image(monkeypatch):
    monkeypatch.setenv(parse_client.IMAGE_VARIABLE, "fixed-parser")
    monkeypatch.setattr(parse_client, "_exchange", AsyncMock(return_value={"image": "previous"}))
    with pytest.raises(LocalProcessTerminated, match="configured image"):
        await parse_client.parser_ready()
