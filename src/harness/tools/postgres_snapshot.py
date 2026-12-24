"""Read the single-table text COPY subset of pg_dump 17. Never execute the dump."""
from io import BytesIO
import math
from pathlib import Path
import re

import pyarrow as pa


_MAX_FILE = 16 * 1024 * 1024
_MAX_FIELD = 1024 * 1024
_MAX_CELLS = 2_000_000
_IDENT = r"[a-z_][a-z_0-9]{0,62}"
_VERSION = r"17\.[0-9]+(?: \([A-Za-z0-9_ .:+~-]+\))?"
_TYPES = {"text": pa.string(), "bigint": pa.int64(), "double precision": pa.float64()}
_COLUMN = re.compile(rf'[ \t]+({_IDENT}|"(?ai:{_IDENT})") (text|bigint|double precision)(,?)')
_INTEGER = re.compile(r"-?[0-9]{1,19}")
_FLOAT = re.compile(r"-?([0-9]+(?:\.[0-9]+)?)(?:[eE][+-]?[0-9]+)?")
_ESCAPE = re.compile(r"\\(.|$)")
_ESCAPES = {"\\": "\\", "t": "\t", "n": "\n", "r": "\r", "b": "\b", "v": "\v", "f": "\f"}
_PREAMBLE = (
    "-- PostgreSQL database dump",
    rf"-- Dumped from database version {_VERSION}",
    rf"-- Dumped by pg_dump version {_VERSION}",
    "SET statement_timeout = 0;",
    "SET lock_timeout = 0;",
    "SET idle_in_transaction_session_timeout = 0;",
    "SET transaction_timeout = 0;",
    "SET client_encoding = 'UTF8';",
    "SET standard_conforming_strings = on;",
    r"SELECT pg_catalog\.set_config\('search_path', '', false\);",
    "SET check_function_bodies = false;",
    "SET xmloption = content;",
    "SET client_min_messages = warning;",
    "SET row_security = off;",
    "SET default_tablespace = '';",
    "SET default_table_access_method = heap;",
)


def _lines(raw):
    ending = b"\r\n" if b"\r\n" in raw else b"\n"
    for line in BytesIO(raw):
        if not line.endswith(ending) or b"\r" in line[:-len(ending)]:
            raise ValueError("expected consistent LF or CRLF in PostgreSQL snapshot")
        yield line[:-len(ending)].decode("utf-8")


def _header(lines):
    # Only blank lines and pg_dump's empty comment dividers are insignificant outside COPY.
    statements = (line for line in lines if line not in ("", "--"))
    for pattern in _PREAMBLE:
        if not re.fullmatch(pattern, next(statements)):
            raise ValueError("unsupported PostgreSQL snapshot preamble")
    match = re.fullmatch(rf"-- Name: ({_IDENT}); Type: TABLE; Schema: public; Owner: ({_IDENT})", next(statements))
    if not match:
        raise ValueError("expected a single ordinary public table")
    name, owner = match.groups()
    if next(statements) != f"CREATE TABLE public.{name} (":
        raise ValueError("PostgreSQL table declaration mismatch")
    fields = {}
    while True:
        column = _COLUMN.fullmatch(next(lines))
        if not column or column[1] in fields or len(fields) >= 256:
            raise ValueError("unsupported, duplicate or excessive PostgreSQL columns")
        fields[column[1]] = _TYPES[column[2]]
        if not column[3]:
            break
    if (next(lines) != ");"
            or next(statements) != f"ALTER TABLE public.{name} OWNER TO {owner};"
            or next(statements) != f"-- Data for Name: {name}; Type: TABLE DATA; Schema: public; Owner: {owner}"
            or next(statements) != f"COPY public.{name} ({', '.join(fields)}) FROM stdin;"):
        raise ValueError("PostgreSQL table, owner or COPY columns do not match")
    # Keep syntax quotes for the exact COPY check above, but not in Arrow names.
    schema = [(token.strip('"'), kind) for token, kind in fields.items()]
    if len({label.casefold() for label, _ in schema}) != len(schema):
        raise ValueError("ambiguous PostgreSQL column names")
    return name, pa.schema(schema), statements


def _value(text, kind):
    if text == r"\N":
        return None
    if len(text) > _MAX_FIELD or len(text.encode("utf-8")) > _MAX_FIELD:
        raise ValueError("PostgreSQL snapshot exceeds the field limit")
    if kind == _TYPES["text"]:
        return _ESCAPE.sub(lambda m: _ESCAPES[m[1]], text) if "\\" in text else text
    if kind == _TYPES["bigint"]:
        if _INTEGER.fullmatch(text) and -(2**63) <= (value := int(text)) < 2**63:
            return value
    elif match := _FLOAT.fullmatch(text):
        value = float(text)
        if math.isfinite(value) and (value != 0 or not match[1].strip("-0.")):
            return value
    raise ValueError("invalid or out-of-range PostgreSQL number")


def read_snapshot(raw: bytes) -> dict[str, pa.Table]:
    if not 0 < len(raw) <= _MAX_FILE or b"\0" in raw:
        raise ValueError("invalid PostgreSQL snapshot size or NUL byte")
    try:
        lines = _lines(raw)
        name, schema, footer = _header(lines)
        types = schema.types
        width = len(types)
        columns = [[] for _ in types]
        batches = []
        remaining = _MAX_CELLS
        for line in lines:
            if line == r"\.":
                break
            remaining -= width
            if remaining < 0:
                raise ValueError("PostgreSQL snapshot exceeds the cell limit")
            fields = line.split("\t", width)
            if len(fields) != width:
                raise ValueError("wrong PostgreSQL COPY row width")
            for column, kind, field in zip(columns, types, fields, strict=True):
                column.append(_value(field, kind))
            # Bound temporary Python objects even for millions of short fields.
            if len(columns[0]) * width >= 65536:
                batches.append(pa.record_batch(columns, schema=schema))
                columns = [[] for _ in types]
        else:
            raise ValueError("unterminated PostgreSQL COPY")
        if next(footer) != "-- PostgreSQL database dump complete" or next(footer, None) is not None:
            raise ValueError("invalid PostgreSQL snapshot footer or extra content")
        if columns[0]:
            batches.append(pa.record_batch(columns, schema=schema))
        return {name: pa.Table.from_batches(batches, schema=schema)}
    except (StopIteration, UnicodeError, KeyError, pa.ArrowException):
        raise ValueError("incomplete or invalid PostgreSQL text snapshot") from None


def read_tables(path: Path) -> dict[str, pa.Table]:
    if path.suffix.lower() != ".pgdump" or not path.is_file():
        raise ValueError("expected a .pgdump file")
    with path.open("rb") as source:
        return read_snapshot(source.read(_MAX_FILE + 1))
