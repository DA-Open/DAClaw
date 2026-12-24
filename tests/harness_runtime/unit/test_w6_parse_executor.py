"""The parser service owns the file mapping, image and sandbox settings."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from harness.contracts import AuthorizedCall
from harness.tools import parse_client, parse_executor, sql_container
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
    ) as work:
        assert work.prepared["path"] == "/inputs/0/sales.csv"
        assert len(work.bindings) == 1
        saved = Path(work.bindings[0][0]).relative_to("/daemon/scratch")
        assert (staging / saved).read_bytes() == source.read_bytes()
        assert len(work.digests["/data/sales.csv"]) == 64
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


def test_only_one_executor_can_own_a_staging_root(tmp_path):
    staging = tmp_path / "scratch"
    staging.mkdir()
    with parse_executor.staging_lock(staging), pytest.raises(RuntimeError, match="another parser executor"):
        with parse_executor.staging_lock(staging):
            pytest.fail("a second executor took the staging root")
    with parse_executor.staging_lock(staging):
        pass
    alias = tmp_path / "alias"
    alias.symlink_to(staging, target_is_directory=True)
    with pytest.raises(OSError):
        with parse_executor.staging_lock(alias):
            pytest.fail("the staging root must be a directory, not a symlink")


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True], ids=["natural-exit", "deadline"])
async def test_recovery_keeps_active_and_unproven_staging(tmp_path, monkeypatch, expired):
    source = tmp_path / "sales.csv"
    source.write_text("amount\n3\n", encoding="utf-8")
    staging = tmp_path / "scratch"
    staging.mkdir()

    def copied():
        raw = "/data/sales.csv"
        with parse_executor.staged("profile", {"path": raw}, {raw: None}, {"/data": tmp_path},
                                   staging, staging) as work:
            work.retained = True
            return work.owner, staging / f"parse-{work.owner}"

    unlaunched, interrupted_copy = copied()
    stopped, orphan = copied()
    running, active = copied()
    unknown, unconfirmed = copied()
    relocated, different_root = copied()
    other = staging / f"parse-{'a' * 32}"
    other.mkdir()
    (other / "sentinel").write_text("unrelated", encoding="utf-8")
    symlink = staging / f"parse-{'b' * 32}"
    symlink.symlink_to(other, target_is_directory=True)
    (orphan / "outside").symlink_to(other, target_is_directory=True)
    marker = tmp_path / "unrelated-marker"
    marker.write_text("a" * 32, encoding="ascii")
    (other / parse_executor._STAGE_OWNER).symlink_to(marker)

    jobs = {stopped: ("exited-job", stopped), running: ("paused-job", running),
            unknown: ("other-job", "different-owner"), relocated: ("relocated-job", relocated)}
    mounts = {"exited-job": orphan, "paused-job": active, "relocated-job": tmp_path / "some-other-project"}
    states = {"exited-job": "exited", "paused-job": "paused", "relocated-job": "exited"}
    if expired:
        mounts["relocated-job"] = different_root
        states["relocated-job"] = "paused"
    removed = []

    async def docker(command, action, *args):
        if command == "rm":
            assert expired and action == "-f" and args == ("paused-job",)
            removed.append(jobs.pop(running)[0])
            return 0, "paused-job", ""
        assert command == "container"
        if action == "inspect":
            target = args[-1]
            if args[-2] == "{{.State.Status}}\n{{json .Mounts}}":
                binds = [{"Type": "bind", "Source": str(mounts[target] / "0/sales.csv")}]
                return 0, states[target] + "\n" + json.dumps(binds), ""
            key = target.removeprefix("daraos-sql-")
            assert key in {unlaunched, stopped, running, unknown, relocated} or target == "paused-job"
            job = jobs.get(key) or next((entry for entry in jobs.values() if entry[0] == target), None)
            return (0, " ".join(job), "") if job else (1, "", "No such container")
        assert action == "rm"
        container, = args
        assert states[container] == "exited"
        removed.append(jobs.pop(stopped if container == "exited-job" else running)[0])
        return 0, container, ""

    monkeypatch.setattr(sql_container, "_control", docker)
    monkeypatch.setattr(parse_executor, "_RECOVERY_INTERVAL", 0)
    with parse_executor.staging_lock(staging) as directory:
        waiting = await parse_executor.recover_staging(directory, staging)
        assert waiting == ({active.name, different_root.name} if expired else {active.name})
        assert removed == ["exited-job"]
        assert not interrupted_copy.exists() and not orphan.exists()
        assert (active / "0/sales.csv").read_bytes() == source.read_bytes()
        if expired:
            mounts["relocated-job"] = tmp_path / "some-other-project"
        else:
            states["paused-job"] = "exited"
        deadline = asyncio.get_running_loop().time() + (0 if expired else 1)
        await parse_executor._finish_recovery(directory, staging, waiting, deadline)
        assert not await parse_executor.recover_staging(directory, staging)
    assert removed == ["exited-job", "paused-job"]
    assert not active.exists()
    assert (unconfirmed / "0/sales.csv").read_bytes() == source.read_bytes()
    assert (different_root / "0/sales.csv").read_bytes() == source.read_bytes()
    assert symlink.is_symlink() and (other / "sentinel").read_text(encoding="utf-8") == "unrelated"
    assert marker.read_text(encoding="ascii") == "a" * 32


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
async def test_profile_checks_the_staged_revision_on_first_read_and_replay(tmp_path, monkeypatch):
    monkeypatch.setenv(parse_client.IMAGE_VARIABLE, "fixed-parser")
    reply = {"result": {"tables": []}, "source_sha256": "a" * 64}
    monkeypatch.setattr(parse_client, "_exchange", AsyncMock(return_value=reply))
    call = AuthorizedCall(scope_id="one", task_id="task", attempt_id="attempt", action_id="action",
                          tool="data.profile", logical_key="action", args={"path": str(tmp_path / "test.csv")},
                          expected_source_sha256="a" * 64)
    connector = DataProfileConnector(None)
    assert (await connector.execute(call)).data["profile"] == await connector.replay(call) == reply["result"]
    reply["source_sha256"] = "b" * 64
    denied = await connector.execute(call)
    assert denied.error.code == "forbidden" and not denied.data
    with pytest.raises(PermissionError):
        await connector.replay(call)


@pytest.mark.asyncio
async def test_startup_requires_expected_image(monkeypatch):
    monkeypatch.setenv(parse_client.IMAGE_VARIABLE, "fixed-parser")
    monkeypatch.setattr(parse_client, "_exchange", AsyncMock(return_value={"image": "previous"}))
    with pytest.raises(LocalProcessTerminated, match="configured image"):
        await parse_client.parser_ready()
