"""Pinned local Gaia2-CLI source and dataset identifiers."""

from hashlib import file_digest
import json
from pathlib import Path
from zipfile import ZipFile

MAX_DIAGNOSTIC_CALLS = 48
SOURCE_COMMIT = "e51adc1c22a5fd3a1f047292fe13b4024f28dfbe"
DATA_REVISION = "240ac47bfc62b24c934f95d014ffa5a3cab8b04c"
_SOURCE_SHA = "0ad6554fb4d7ae255927d534fc7bf293c2c9d78491561243ff5e710f1f356921"
CLOCK_SHA = "8dd8d5be9678516a8260d2778b8513b10629cfa173486b3e647b42774c0a6c27"
PARTITIONS = {
    "adaptability": "dd1fe8ca41464f8e11853b60782e777a16830a1886b09c93b92d7fe63e19414e",
    "ambiguity": "c76c0e5c5b944674b52aa451a72bd54f4866f5be337c2e22aca542288fa8bbfb",
    "execution": "a004f1a6bf7718e5be4d92b30e02ae9b7f7717ecc4723dc85ef1cd3786431c2d",
    "search": "c8413e9225205ae63a16f179b9c3dd1a02f7b158a1ab92d2a66b0c6ab2b127de",
    "time": "977b9068aeb65ac803ecc58b8fb5bfbb6ae443e6c88b0e0e43095636a0d66fe5",
}
_CODE = ("cli/gaia2_cli/", "core/gaia2_core/")


def verify_hash(path, expected):
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"unexpected SHA256 for {path.name}")


def dataset_path(root, partition):
    if partition not in PARTITIONS:
        raise ValueError("unknown Gaia2-CLI partition")
    path = Path(root) / "official" / "gaia2-cli" / "hf" / "data" / f"{partition}-test-00000-of-00001.parquet"
    verify_hash(path, PARTITIONS[partition])
    return path


def source_path(root):
    stem = f"meta-agents-research-environments-{SOURCE_COMMIT}"
    root = Path(root).resolve()
    source = root / "gaia2" / stem / "gaia2-cli"
    if source.resolve() != source:
        raise ValueError("unexpected Gaia2-CLI source directory")
    archive = root / "gaia2.zip"
    verify_hash(archive, _SOURCE_SHA)
    prefix = stem + "/gaia2-cli/"
    with ZipFile(archive) as bundle:
        expected = {name.removeprefix(prefix): name for name in bundle.namelist()
                    if name.startswith(prefix) and name.removeprefix(prefix).startswith(_CODE)
                    and name.endswith(".py")}
        local = {path.relative_to(source).as_posix(): path for package in _CODE
                 for path in (source / package).rglob("*.py")}
        if not expected or local.keys() != expected.keys() or any(
            path.resolve() != path or path.read_bytes().replace(b"\r\n", b"\n") != bundle.read(expected[name])
            for name, path in local.items()
        ):
            raise ValueError("source files differ from the pinned Gaia2-CLI archive")
    return source


def public_ids(path):
    import pyarrow.parquet as parquet

    return parquet.read_table(path, columns=["scenario_id"]).column("scenario_id").to_pylist()


def read_scenario(path, scenario_id):
    import pyarrow.parquet as parquet

    file = parquet.ParquetFile(path)
    ids = file.read(columns=["scenario_id"]).column("scenario_id").to_pylist()
    if ids.count(scenario_id) != 1:
        raise ValueError("scenario ID does not identify exactly one row")
    group_index = ids.index(scenario_id)
    for group in range(file.num_row_groups):
        size = file.metadata.row_group(group).num_rows
        if group_index < size:
            for batch in file.iter_batches(row_groups=[group], columns=["scenario"], batch_size=4):
                if group_index < batch.num_rows:
                    row = batch.column(0)[group_index].as_py()
                    if not isinstance(row, str) or not isinstance(json.loads(row), dict):
                        raise ValueError("invalid Gaia2-CLI scenario row")
                    return row
                group_index -= batch.num_rows
            break
        group_index -= size
    raise ValueError("scenario JSON is missing")
