"""Offline protocol dispatch keeps datasets and results separate."""
from types import SimpleNamespace

import pytest

from environments.benchmarks.harness_product import extended_cli


@pytest.mark.asyncio
@pytest.mark.parametrize(("dataset", "module_name"), [
    ("longmemeval-v2", ".extended_m1"),
    ("tau2", ".extended_tau2"),
    ("bird-interact", ".extended_data"),
])
async def test_dedicated_offline_dispatch(dataset, module_name, tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    out = tmp_path / "evidence"

    def load(name, package):
        assert name == module_name and package.endswith(".harness_product")

        async def run(actual, source, target, *, action, limit):
            assert (actual, source, target, action, limit) == (dataset, data, out, "smoke", 2)
            assert not list(target.iterdir())
            return {"status": "inspected", "official_score": None}

        return SimpleNamespace(run=run)

    monkeypatch.setattr(extended_cli, "import_module", load)
    response = await extended_cli.execute(dataset, "smoke", data, out, limit=2)
    assert response["mode"] == "offline" and (out / "extended-run.json").is_file()
    with pytest.raises(FileExistsError):
        await extended_cli.execute(dataset, "smoke", data, out, limit=2)
    with pytest.raises(ValueError, match="outside"):
        await extended_cli.execute(dataset, "smoke", data, data / "result", limit=2)
