"""Build a checked read-only DuckDB copy of a pinned, oversized SQLite input."""
from contextlib import closing
from dataclasses import dataclass
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .inputs import Case, Unsupported

# LFS metadata at DAComp/dacomp-da 2cc22149cdfe16cec41851ccae791c2d2c873bb3.
# Never expand the attachment allowance on the strength of a local receipt alone.
LARGE_SOURCES = {
    "dacomp-001": (164876288, "12de40a594f5b891dd24f401ce1b66a42c33b26837336e038d2cd0eeec561869"),
    "dacomp-017": (28389376, "2c3235ddef33cce13f714a722d88d705a06f8923adbdf52ddb185520f84e3955"),
    "dacomp-018": (28389376, "2c3235ddef33cce13f714a722d88d705a06f8923adbdf52ddb185520f84e3955"),
    "dacomp-021": (46215168, "2821458c96e10c772e0647c4c87477ba754904240d4e4f2d3606d9cf0661dfa9"),
    "dacomp-022": (46215168, "2821458c96e10c772e0647c4c87477ba754904240d4e4f2d3606d9cf0661dfa9"),
    "dacomp-025": (135073792, "8ca7df170ddc4b69fb479314714e93f3fae0df7e39775968535023cef35d7728"),
    "dacomp-034": (349499392, "8c8f0ffa260a4f06ee20f7bfb9ce2b34504aba07795e0df07fb0f409feae41f3"),
    "dacomp-047": (135073792, "762d2d23755d4c7dd6aa96f67b2934a204cb4032abc8f57c9c828e4cbc6c1086"),
    "dacomp-048": (317820928, "221999d15fad2a6262a0c916a156b14699c86e558c70069855333ee7385e6222"),
    "dacomp-049": (317820928, "623f80dceb016cae991739b0785d089570c147af23d2a45f94b54f5b0baf5c9c"),
    "dacomp-050": (20639744, "7b2d0aa53a8a9e23e6be02f9908cfb53604584c6b9bb1a4993898ec64537794a"),
    "dacomp-054": (221306880, "268a21ba8bba78948362306cc32a6b9d46902bb21f4fb0fcfbec9f80cebbafa7"),
    "dacomp-055": (53346304, "873ce4e783a6cde5455d6791707c469f398c4baa637481f75c3c583a6d7aef66"),
    "dacomp-061": (3524939776, "f7211c83cfb9f6b960527593f24419f8feb3dbfd1eefe32431492d475758f20e"),
    "dacomp-065": (25169920, "37febb375fd6e8d3f49984598ca6d1f425586bb8628ebb06b347ada62d545a60"),
    "dacomp-067": (26923008, "b1f536d6b63ae5d1c8e558c355e29feb0438ad1e96de263edab0a8bf5bc81297"),
    "dacomp-078": (17858560, "a92acbe503633d8e953675d8a0e8e7e75f82a2043d03a5d4ceb5ad30159a7bef"),
    "dacomp-080": (38604800, "82ef973692d27176d46629c4488b85b2dfd1c23867e01dbe6849ee8db5fddb13"),
    "dacomp-081": (35479552, "137acccc8fd09ba5731366c554b59eaa3cbe41c24f0fa9a5a81c89810f26b287"),
    "dacomp-083": (91701248, "18c80d89c26969bce2fa15e55b94ebec6a638ec05c45065d0bcadc3498816c1f"),
    "dacomp-085": (92041216, "5ab94bf4bed60b897196fff4b69a35687f18a59411cf42e08782f47a65683ae2"),
    "dacomp-086": (33095680, "be17237819feca01542ee008569aa963ff449403d6117262a640fd63481113a1"),
    "dacomp-087": (55074816, "8f281141bfca8fb2bc3af0ca3b3a16d9496bb40729d255ee7f82c6d95f052722"),
    "dacomp-089": (18767872, "3f50d1b2e0b987efbc75cff53d736a83d092344afe4627f6dcbfd4f0e2833fac"),
    "dacomp-091": (20451328, "76701e4ba63ca7b6ea50a61c72fcfa92829f6a9322c03cc3bd5cc40624b6105b"),
    "dacomp-092": (29724672, "53dd8dc810a354d95b680553d8e493fdfd5cdee8ac90b5a206f47a8c915368bb"),
}


@dataclass(frozen=True)
class SnapshotCase(Case):
    source: Path | None = None
    size: int = 0
    sha: str = ""

    def fingerprint(self):
        return self._fingerprint([dict(name=self.source.name, bytes=self.size, sha256=self.sha,
                                       adapter="checked-sqlite-duckdb-v1")])


def _check(case):
    source = case.source
    if (source.is_symlink() or not source.is_file() or source.stat().st_size != case.size
            or not 0 < case.size <= 4 * 1024**3
            or any(Path(str(source) + ext).exists() for ext in ("-wal", "-journal"))):
        raise Unsupported("expected a standalone SQLite database")
    with source.open("rb") as data:
        if file_digest(data, "sha256").hexdigest() != case.sha:
            raise Unsupported("SQLite source changed")


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _copy(db, dest, table):
    import pyarrow as pa

    name = _quote(table)
    columns = db.execute(f"PRAGMA table_xinfo({name})").fetchall()
    types = {"INTEGER": (int, "BIGINT", pa.int64()), "REAL": (float, "DOUBLE", pa.float64()),
             **{k: (str, "VARCHAR", pa.string()) for k in ("TEXT", "TIMESTAMP", "TIME", "DATE")}}
    if any(c[-1] or c[2].upper() not in types for c in columns):
        raise Unsupported("unsupported SQLite type or generated column")
    labels = [c[1] for c in columns]
    kinds = [types[c[2].upper()] for c in columns]
    schema = ", ".join(f"{_quote(label)} {kind[1]}" for label, kind in zip(labels, kinds, strict=True))
    dest.execute(f"CREATE TABLE {name} ({schema})")
    scan = db.execute(f"SELECT * FROM {name}")
    count = 0
    while rows := scan.fetchmany(4096):
        arrays = []
        for values, (kind, _, arrow) in zip(zip(*rows), kinds, strict=True):
            if any(v is not None and type(v) is not kind for v in values):
                raise Unsupported("mixed or unexpected SQLite storage class")
            arrays.append(pa.array(values, type=arrow))
        batch = pa.Table.from_arrays(arrays, names=labels)
        dest.register("_snapshot_rows", batch)
        dest.execute(f"INSERT INTO main.{name} SELECT * FROM _snapshot_rows")
        dest.unregister("_snapshot_rows")
        count += len(rows)
    return dict(columns=labels, types=[kind[1] for kind in kinds], rows=count, cells=count*len(labels))


def _compare(db, dest, schema):
    for table, meta in schema.items():
        name = _quote(table)
        original = db.execute(f"SELECT * FROM {name}")
        copy = dest.execute(f"SELECT * FROM {name}")
        if ([col[0] for col in copy.description] != meta["columns"]
                or [str(col[1]) for col in copy.description] != meta["types"]):
            raise Unsupported("snapshot column mismatch")
        count = 0
        while rows := original.fetchmany(4096):
            if copy.fetchmany(len(rows)) != rows:
                raise Unsupported("snapshot value mismatch")
            count += len(rows)
        if copy.fetchone() is not None or count != meta["rows"]:
            raise Unsupported("snapshot row mismatch")


def convert(case):
    """Keep original fingerprints stable across DuckDB builds. Recheck every persisted value."""
    import duckdb

    _check(case)
    with TemporaryDirectory() as tmp, closing(sqlite3.connect(
            case.source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024**2)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
        tables = db.execute("SELECT name, type FROM pragma_table_list WHERE schema='main' "
                            "AND name NOT GLOB 'sqlite_*' ORDER BY name LIMIT 33").fetchall()
        if not 1 <= len(tables) <= 32 or any(kind != 'table' or t.lower() == "_snapshot_rows" for t, kind in tables):
            raise Unsupported("expected ordinary SQLite tables")
        path = Path(tmp) / "snapshot.duckdb"
        config = {"threads": "1", "memory_limit": "512MB"}
        with duckdb.connect(str(path), config=config) as dest:
            schema = {t: _copy(db, dest, t) for t, _ in tables}
        with duckdb.connect(str(path), config=config, read_only=True) as verified:
            _compare(db, verified, schema)
        _check(case)
        if path.stat().st_size > 500 * 1024**2:
            raise Unsupported("checked snapshot exceeds read-only connector limit")
        body = path.read_bytes()
        return body, dict(source=case.fingerprint()[1][0], tables=schema, all_values_equal=True,
                          bytes=len(body), sha256=sha256(body).hexdigest())


def connected_snapshot(data, receipt):
    """Tie conversion evidence to the bytes actually opened by data.connect."""
    if (data.get("kind") != "duckdb" or data.get("sha256") != receipt["sha256"]
            or data.get("size_bytes") != receipt["bytes"]
            or set(data.get("tables", {})) != set(receipt["tables"])):
        raise ValueError("connected database differs from snapshot")
    return {"sha256": data["sha256"], "bytes": data["size_bytes"], "tables": sorted(data["tables"])}


async def upload_snapshot(case, api, pid, out):
    from harness.dialogue_attachments import project_snapshot
    from .product import upload_sources

    data, receipt = convert(case)
    name = case.source.with_suffix(".duckdb").name
    with project_snapshot(pid, name, len(data), receipt["sha256"]):
        sources = await upload_sources(api, pid, [(name, data)])
    with (out / "snapshot.json").open("x", encoding="utf8") as file:
        json.dump(receipt, file, ensure_ascii=False, indent=2)
    return sources
