"""Synthetic, local-only PostgreSQL text snapshots. No database or SQL execution."""
import math

import pyarrow as pa
import pytest

from harness.tools.postgres_snapshot import read_snapshot, read_tables


def snapshot(rows="", fields="n bigint, value double precision, note text"):
    columns = fields.split(", ")
    names = ", ".join(c.split()[0] for c in columns)
    definitions = ",\n    ".join(columns)
    return f"""--
-- PostgreSQL database dump
--

-- Dumped from database version 17.3
-- Dumped by pg_dump version 17.4 (Debian 17.4-1.pgdg120+1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: bins; Type: TABLE; Schema: public; Owner: loader
--

CREATE TABLE public.bins (
    {definitions}
);


ALTER TABLE public.bins OWNER TO loader;

--
-- Data for Name: bins; Type: TABLE DATA; Schema: public; Owner: loader
--

COPY public.bins ({names}) FROM stdin;
{rows}\\.


--
-- PostgreSQL database dump complete
--

""".encode()


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_snapshot_and_path_preserve_values_and_types(tmp_path, ending):
    raw = snapshot("-9223372036854775808\t-0\t\n9223372036854775807\t1.5e-10\t\\\\N\n"
                   "\\N\t\\N\t\\N\n42\t3\t  路径\\\\文件  \n").replace(b"\n", ending)
    path = tmp_path / "bins.pgdump"
    path.write_bytes(raw)
    by_path = read_tables(path)
    assert list(by_path) == ["bins"]
    table = read_snapshot(raw)["bins"]
    assert table.equals(by_path["bins"])
    assert table.column_names == ["n", "value", "note"]
    assert table.schema.types == [pa.int64(), pa.float64(), pa.string()]
    assert table.to_pydict() == {"n": [-2**63, 2**63-1, None, 42], "value": [-0., 1.5e-10, None, 3.],
                                "note": ["", "\\N", None, "  路径\\文件  "]}
    assert math.copysign(1, table["value"][0].as_py()) == -1
    assert path.read_bytes() == raw


def test_quoted_column_spelling_survives_both_readers(tmp_path):
    longest = "A" + "b" * 62
    raw = snapshot('7\t1.25\t"KeepMe"\t8\n', f'id bigint, "Rate_2" double precision, "_Note" text, "{longest}" bigint')
    path = tmp_path / "quoted.pgdump"
    path.write_bytes(raw)
    table = read_snapshot(raw)["bins"]
    assert table.column_names == ["id", "Rate_2", "_Note", longest]
    assert table.to_pydict() == {"id": [7], "Rate_2": [1.25], "_Note": ['"KeepMe"'], longest: [8]}
    assert table.equals(read_tables(path)["bins"])


@pytest.mark.parametrize("fields", [
    'name text, "Name" bigint', '"X" text, "x" text', '"same" text, same text', '"A" text, "A" text',
    '"" text', '"1x" text', '"bad-id" text', '"bad id" text', '"a""b" text', '"未" text', '"K" text',
    '"x text', 'x" text', 'Rate text', '"' + 'A' * 64 + '" text',
])
def test_reject_ambiguous_or_unsupported_column_identifiers(fields):
    with pytest.raises(ValueError):
        read_snapshot(snapshot(fields=fields))


@pytest.mark.parametrize("copy", ['"rate", "note", id', '"Rate", note, id', '"Rate", "note", "id"',
                                  '"note", "Rate", id'])
def test_copy_must_keep_exact_column_tokens(copy):
    raw = snapshot(fields='"Rate" text, "note" text, id bigint')
    with pytest.raises(ValueError):
        read_snapshot(raw.replace(b'("Rate", "note", id)', f'({copy})'.encode()))


@pytest.mark.parametrize("token", [b"bins", b"loader"])
def test_table_and_owner_still_must_be_unquoted(token):
    with pytest.raises(ValueError):
        read_snapshot(snapshot(fields='"Rate" text').replace(token, b'"' + token + b'"'))


def test_copy_data_is_never_parsed_as_sql_or_comments():
    raw = snapshot("\n--\nSELECT 1;\n\\\\.\n01\\t02\\n03\n", "label text")
    assert read_snapshot(raw)["bins"]["label"].to_pylist() == ["", "--", "SELECT 1;", "\\.", "01\t02\n03"]
    assert read_snapshot(snapshot())["bins"].schema.types == [pa.int64(), pa.float64(), pa.string()]
    assert read_snapshot(snapshot("\\N\t\\N\t\\N\n"))["bins"].schema.types == [pa.int64(), pa.float64(), pa.string()]


@pytest.mark.parametrize("old,new", [
    (b"version 17.4", b"version 16.4"),
    (b"SET transaction_timeout = 0;\n", b""),
    (b"SET statement_timeout = 0;", b"SET statement_timeout = 0;\nSET statement_timeout = 0;"),
    (b"'UTF8'", b"'WIN1252'"), (b"strings = on", b"strings = off"),
    (b"'search_path', ''", b"'search_path', 'public'"),
    (b"CREATE TABLE public.", b"CREATE TABLE internal."),
    (b"CREATE TABLE public.bins", b'CREATE TABLE public."bins"'),
    (b"CREATE TABLE public.bins", b"CREATE TABLE public.Bins"),
    (b"n bigint,", b"n bigint DEFAULT 1,"), (b"n bigint,", b"n bigint"),
    (b"note text", b"note varchar(10)"), (b"note text", b"note text,"),
    (b"ALTER TABLE public.bins", b"ALTER TABLE public.other"),
    (b"OWNER TO loader;", b"OWNER TO someone;"),
    (b"Name: bins;", b"Name: different;"),
    (b"DATA; Schema: public", b"DATA; Schema: other"),
    (b"COPY public.bins", b"COPY public.other"),
    (b"(n, value, note)", b"(value, n, note)"),
    (b"(n, value, note)", b"(n, value, value)"),
    (b"FROM stdin", b"FROM 'elsewhere'"),
    (b"CREATE TABLE", b"SELECT 1;\nCREATE TABLE"),
    (b"ALTER TABLE", b"CREATE TABLE public.bins (\n    n bigint\n);\nALTER TABLE"),
    (b"\\.\n", b"\\.\nCOPY public.bins (n, value, note) FROM stdin;\n\\.\n"),
    (b"\\.\n", b"\\.\nSELECT 1;\n"), (b"\\.\n", b""),
    (b"dump complete", b"other dump"), (b"dump\n", b"dump\r\n"),
    (b"dump\n", b"dump\r"), (b"dump\n", b"dump\x00\n"),
])
def test_only_complete_unambiguous_dump(old, new):
    raw = snapshot()
    assert old in raw
    with pytest.raises(ValueError):
        read_snapshot(raw.replace(old, new, 1))


@pytest.mark.parametrize("row", [
    b"1\t2", b"1\t2\t3\t4", b"1.1\t2\t", b"9223372036854775808\t2\t", b"-9223372036854775809\t2\t",
    b"\t1\t", b"1\t\t", b"1\tNaN\t", b"1\t-Infinity\t", b"1\t1e309\t", b"1\t1e-450\t",
    b"1\t3_0\t", b"1\t2\t\\q", b"1\t2\t\\", b"1\t2\t\\Nextra", b"1\t2\t\xff", b"1\t2\t\x00",
])
def test_reject_bad_data_without_echoing_rows(row):
    raw = snapshot().replace(b"\\.\n", row + b"\n\\.\n")
    with pytest.raises(ValueError) as error:
        read_snapshot(raw)
    assert repr(row)[2:-1] not in str(error.value)


@pytest.mark.parametrize("bad", [b"private-amount\t1\tprivate-label", b"1\t2\tprivate-\\q", b"1\t2\tprivate-\xff"])
def test_failure_does_not_include_data(bad):
    payload = snapshot().replace(b"FROM stdin;\n", b"FROM stdin;\n" + bad + b"\n")
    with pytest.raises(ValueError) as error:
        read_snapshot(payload)
    assert "private" not in str(error.value)


def test_snapshot_limits_and_trailing_content(tmp_path):
    for raw in (b"", snapshot().split(b"-- PostgreSQL database dump complete")[0], snapshot() * 2,
                snapshot() + b"SELECT 1;\n", snapshot("secret", "x text"),
                snapshot(fields="dup bigint, dup text"), snapshot(fields="x"*64 + " text"),
                snapshot(fields=", ".join(f"x{i} text" for i in range(257)))):
        with pytest.raises(ValueError) as error:
            read_snapshot(raw)
        assert "secret" not in str(error.value)
    path = tmp_path / "wrong.sql"
    path.write_bytes(snapshot())
    with pytest.raises(ValueError):
        read_tables(path)
    path = tmp_path / "oversized.pgdump"
    with path.open("wb") as f:
        f.truncate(16 * 1024 * 1024 + 1)
    with pytest.raises(ValueError):
        read_tables(path)
    with pytest.raises(ValueError):
        read_snapshot(b"x" * (16 * 1024 * 1024 + 1))
    exact = "é" * (1024 * 512)
    assert read_snapshot(snapshot(exact + "\n", "s text"))["bins"][0][0].as_py() == exact
    with pytest.raises(ValueError):
        read_snapshot(snapshot(exact + "a\n", "s text"))


def test_cell_budget_includes_nulls_and_empty_strings():
    fields = ", ".join(f"x{i} text" for i in range(256))
    row = "\\N\t" * 255 + "\n"
    assert read_snapshot(snapshot(row, fields))["bins"].num_columns == 256
    with pytest.raises(ValueError, match="cell"):
        read_snapshot(snapshot(row * (2_000_000 // 256 + 1), fields))


def test_exact_file_limit_includes_framing():
    framing = len(snapshot(fields="x text"))
    rows = ("a" * 2**20 + "\n") * 15
    last = "b" * (16 * 2**20 - framing - len(rows) - 1)
    raw = snapshot(rows + last + "\n", "x text")
    assert len(raw) == 16 * 2**20
    assert read_snapshot(raw)["bins"][0][-1].as_py() == last
    with pytest.raises(ValueError):
        read_snapshot(raw + b"\n")


def test_exact_cell_limit_preserves_batch_order():
    fields = ", ".join(f"x{i} text" for i in range(250))
    prefix = "\\N\t" * 249
    rows = "".join(f"{prefix}{i}\n" for i in range(8000))
    table = read_snapshot(snapshot(rows, fields))["bins"]
    assert table.num_columns * table.num_rows == 2_000_000
    assert table[0].null_count == 8000
    assert table["x249"].to_pylist() == list(map(str, range(8000)))
