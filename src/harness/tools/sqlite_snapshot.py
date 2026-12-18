"""Import only ordinary tables from a bounded, standalone SQLite snapshot."""
from contextlib import closing
from pathlib import Path
import sqlite3

import pyarrow as pa


def read_tables(path: Path) -> dict[str, pa.Table]:
    if not 0 < path.stat().st_size <= 16 * 1024 * 1024:
        raise ValueError("SQLite snapshot exceeds the upload limit")
    if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("export a checkpointed SQLite snapshot")
    result = {}
    remaining = 2_000_000
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_048_576)
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
            names = db.execute(
                "SELECT name, type FROM pragma_table_list WHERE schema='main' "
                "AND name NOT GLOB 'sqlite_*' ORDER BY name LIMIT 33"
            ).fetchall()
            if not 1 <= len(names) <= 32 or any(kind != "table" for _, kind in names):
                raise ValueError("expected 1–32 ordinary SQLite tables without views")
            for name, _ in names:
                quoted = '"' + name.replace('"', '""') + '"'
                if any(info[-1] for info in db.execute(f"PRAGMA table_xinfo({quoted})")):
                    raise ValueError("generated or hidden SQLite columns are unsupported")
                cursor = db.execute(f"SELECT * FROM {quoted}")
                fields = [col[0] for col in cursor.description]
                rows = cursor.fetchmany(remaining // len(fields) + 1)
                remaining -= len(rows) * len(fields)
                if remaining < 0:
                    raise ValueError("SQLite snapshot exceeds the cell limit")
                columns = []
                for i in range(len(fields)):
                    values = [row[i] for row in rows]
                    kinds = {type(v) for v in values if v is not None}
                    if bytes in kinds or (len(kinds) > 1 and kinds != {int, float}):
                        raise ValueError("unsupported binary or mixed SQLite column")
                    if len(kinds) > 1 and any(isinstance(v, int) and abs(v) > 2**53 for v in values):
                        raise ValueError("mixing large integers and floating point would lose precision")
                    columns.append(pa.array(values, type=pa.float64() if float in kinds else None))
                result[name] = pa.Table.from_arrays(columns, names=fields)
    except (sqlite3.Error, pa.ArrowException, UnicodeError) as exc:
        raise ValueError("invalid SQLite snapshot") from exc
    return result
