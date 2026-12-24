"""P0 connectors: read a file, read an artifact, write an artifact.

All three are local and side-effect free from the outside world's point of
view (``artifacts.write`` only writes into this task's own artifact area), so
none of them needs approval or reconciliation (spec 7 step 3: only services
that can be asked reliably implement ``reconcile``).

Path checks for ``files.read`` live in the gateway's policy step, not here:
by the time a connector runs the call is already authorised (``AuthorizedCall``).
The connector still refuses anything that is not a regular file, as a second
line of defence.
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ...contracts import (
    ActionRef,
    Actor,
    ArtifactContent,
    ArtifactInput,
    AuthorizedCall,
    ErrorCode,
    HarnessError,
    NotFound,
    ReconcileResult,
    TaskError,
    ToolResult,
    ToolSpec,
    ToolStatus,
    canonical_json,
)
from ...interfaces import ArtifactStore

# Longest text returned inline to the model. Longer content is stored as an
# artifact and the model gets a preview plus the artifact ID to page through.
INLINE_CHARS = 6000
MAX_READ_BYTES = 5 * 1024 * 1024
MAX_WRITE_BYTES = 5 * 1024 * 1024
MAX_BYTE_PAGE = 4096
_MAX_CURSOR_BYTES = 2048
_MAX_CURSOR_CHARS = (4 * _MAX_CURSOR_BYTES + 2) // 3
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _failed(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(status=ToolStatus.FAILED, error=TaskError(code=code, message=message))


def _page(text: str, offset: int, limit: int) -> tuple[str, bool]:
    lines = text.splitlines()
    chunk = lines[offset - 1 : offset - 1 + limit]
    return "\n".join(chunk), offset - 1 + limit < len(lines)


def _int_arg(args: dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(args.get(name, default))
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    return max(low, min(value, high))


# A cursor records position only. The gateway authorizes each read independently.
def _encode_cursor(ref: str, sha256: str, offset: int) -> str:
    payload = canonical_json({"ref": ref, "sha256": sha256, "offset": offset}).encode("utf-8")
    return "b1:" + base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")


def _byte_request(args: dict[str, Any]) -> tuple[dict[str, Any] | None, int]:
    if "byte_cursor" not in args or "offset" in args or "limit" in args:
        raise ValueError("byte mode requires byte_cursor without line offset or limit")
    size = args.get("byte_limit", MAX_BYTE_PAGE)
    if type(size) is not int or not 4 <= size <= MAX_BYTE_PAGE:
        raise ValueError("byte_limit must be an integer from 4 to 4096")
    cursor = args["byte_cursor"]
    if cursor == "start":
        return None, size
    try:
        if not isinstance(cursor, str) or not cursor.startswith("b1:"):
            raise ValueError
        token = cursor[3:]
        if len(token) > _MAX_CURSOR_CHARS or not _BASE64URL.fullmatch(token):
            raise ValueError
        payload = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        if len(payload) > _MAX_CURSOR_BYTES:
            raise ValueError
        value = json.loads(payload)
        if (not isinstance(value, dict) or value.keys() != {"ref", "sha256", "offset"}
                or not isinstance(value["ref"], str) or not value["ref"]
                or not isinstance(value["sha256"], str) or not _SHA256.fullmatch(value["sha256"])
                or type(value["offset"]) is not int or value["offset"] < 0
                or _encode_cursor(value["ref"], value["sha256"], value["offset"]) != cursor):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("invalid byte_cursor") from None
    return value, size


def utf8_page(data: bytes, start: int, size: int) -> tuple[str, int]:
    """Slice an already validated UTF-8 artifact or workspace snapshot."""
    if start < len(data) and data[start] & 0xC0 == 0x80:
        raise ValueError("byte_cursor must point to a UTF-8 character boundary")
    try:
        # MiniMax takeUtf8Start keeps the longest prefix of whole code points.
        # On stored bytes, a non-final strict decode leaves only a partial
        # trailing code point unconsumed (at most three bytes).
        text, used = codecs.utf_8_decode(data[start:start + size], "strict", False)
    except UnicodeDecodeError:
        raise ValueError("artifact content is not valid UTF-8") from None
    return text, start + used


def _byte_page(content: ArtifactContent, cursor: dict[str, Any] | None, size: int,
               valid_utf8: dict[tuple[str, str], None]) -> ToolResult:
    ref, data = content.ref, content.content
    digest = ref.content_hash.removeprefix("sha256:")
    start = cursor["offset"] if cursor is not None else 0
    if cursor is not None and (cursor["ref"] != ref.id or cursor["sha256"] != digest or start > len(data)):
        raise ValueError("byte_cursor does not match this artifact or byte range")
    # The store verifies the hash on every read. Keep only validation
    # markers so even a bad byte beyond the first page fails immediately.
    key = (ref.id, digest)
    if key not in valid_utf8:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("artifact content is not valid UTF-8") from None
        if len(valid_utf8) >= 128:
            del valid_utf8[next(iter(valid_utf8))]
        valid_utf8[key] = None
    text, end = utf8_page(data, start, size)
    eof = end == len(data)
    header = {
        "start_byte": start,
        "end_byte": end,
        "total_bytes": len(data),
        "content_sha256": digest,
        "next_cursor": None if eof else _encode_cursor(ref.id, digest, end),
        "eof": eof,
    }
    # Keep raw text outside the JSON header so escaping cannot expand a page
    # beyond the Runner's character budget or discard its continuation cursor.
    return ToolResult(status=ToolStatus.SUCCEEDED, summary=canonical_json(header) + "\n" + text,
                      data={**header, "text": text})


FILES_READ = ToolSpec(
    name="files.read",
    description=(
        "Read a text file the user allowed or the task named as input. "
        "Use offset and limit (lines) to page through long files."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path of the file to read."},
            "offset": {"type": "integer", "minimum": 1, "description": "First line, 1-based (default 1)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Lines to return (default 400)."},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    read_only=True,
    side_effects=False,
    idempotent=True,
)

ARTIFACTS_READ = ToolSpec(
    name="artifacts.read",
    description=(
        "Read an artifact by ID. Use offset and limit for lines, or byte_cursor='start' for exact UTF-8 bytes. "
        "Byte pages have a JSON header followed by the text. Continue with next_cursor until eof."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "artifact_id": {"type": "string"},
            "offset": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
            "byte_cursor": {"type": "string", "description": "Use start or the previous next_cursor. Do not mix with lines."},
            "byte_limit": {"type": "integer", "minimum": 4, "maximum": MAX_BYTE_PAGE,
                           "description": "Maximum UTF-8 bytes for this page (default 4096)."},
        },
        "required": ["artifact_id"],
        "additionalProperties": False,
    },
    read_only=True,
    side_effects=False,
    idempotent=True,
)

ARTIFACTS_WRITE = ToolSpec(
    name="artifacts.write",
    description=(
        "Write a named artifact for this task (for example the draft). Returns its ID; "
        "list the IDs in submit_result."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 120},
            "content": {"type": "string"},
            "media_type": {"type": "string", "description": "Default text/markdown."},
        },
        "required": ["name", "content"],
        "additionalProperties": False,
    },
    read_only=False,
    # Writes only into the task's own artifact area: nothing outside changes.
    side_effects=False,
    idempotent=True,
)


class _Base:
    spec: ToolSpec

    async def reconcile(self, action: ActionRef) -> ReconcileResult:
        # Local and synchronous: a call either finished or raised. There is no
        # remote side to ask.
        return ReconcileResult(status="unsupported", detail=f"{self.spec.name} has no remote state")


class FilesReadConnector(_Base):
    spec = FILES_READ

    def __init__(self, artifacts: ArtifactStore) -> None:
        self._artifacts = artifacts

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        try:
            offset = _int_arg(call.args, "offset", 1, 1, 10**9)
            limit = _int_arg(call.args, "limit", 400, 1, 2000)
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        path = Path(str(call.args.get("path", ""))).expanduser().resolve()
        if not path.is_file():
            return _failed(ErrorCode.NOT_FOUND, f"no such file: {call.args.get('path')}")
        size = path.stat().st_size
        if size > MAX_READ_BYTES:
            return _failed(ErrorCode.INVALID_REQUEST, f"file is {size} bytes, over the {MAX_READ_BYTES} byte limit")
        raw = path.read_bytes()
        if call.expected_source_sha256 and hashlib.sha256(raw).hexdigest() != call.expected_source_sha256:
            return _failed(ErrorCode.FORBIDDEN, "the selected snapshot has changed")
        if b"\x00" in raw[:8192]:
            return _failed(ErrorCode.INVALID_REQUEST, "file looks binary; only text files can be read")
        text = raw.decode("utf-8", errors="replace")
        chunk, more = _page(text, offset, limit)
        total = len(text.splitlines())
        head = f"{path.name}: lines {offset}-{min(offset + limit - 1, total)} of {total}"
        if more:
            head += f" (more: call again with offset={offset + limit})"
        if len(chunk) <= INLINE_CHARS:
            return ToolResult(status=ToolStatus.SUCCEEDED, summary=f"{head}\n{chunk}", data={"lines": total})
        ref = await self._artifacts.put(
            ArtifactInput(
                scope_id=call.scope_id,
                task_id=call.task_id,
                name=f"read:{path.name}:{offset}",
                media_type="text/plain",
                content=chunk.encode("utf-8"),
                source_refs=[f"file:{path}", f"action:{call.action_id}"],
            )
        )
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            summary=(
                f"{head}\nThis page is long ({len(chunk)} chars); stored as artifact {ref.id}. "
                f"Read it with artifacts.read. Preview:\n{chunk[:INLINE_CHARS]}"
            ),
            artifact_refs=[ref.id],
            data={"lines": total},
        )


class ArtifactsReadConnector(_Base):
    spec = ARTIFACTS_READ

    def __init__(self, artifacts: ArtifactStore) -> None:
        self._artifacts = artifacts
        self._valid_utf8: dict[tuple[str, str], None] = {}

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        byte_mode = "byte_cursor" in call.args or "byte_limit" in call.args
        try:
            if byte_mode:
                cursor, byte_limit = _byte_request(call.args)
            else:
                offset = _int_arg(call.args, "offset", 1, 1, 10**9)
                limit = _int_arg(call.args, "limit", 400, 1, 2000)
        except ValueError as exc:
            return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        artifact_id = str(call.args.get("artifact_id", ""))
        # The store checks the scope; the actor ID is not used for P0 checks.
        actor = Actor(actor_id="harness", scope_id=call.scope_id)
        try:
            content = await self._artifacts.read(artifact_id, actor)
        except NotFound:
            return _failed(ErrorCode.NOT_FOUND, f"no such artifact: {artifact_id}")
        if not content.ref.media_type.startswith(("text/", "application/json")):
            return _failed(ErrorCode.INVALID_REQUEST, f"artifact is {content.ref.media_type}, not text")
        if byte_mode:
            try:
                return _byte_page(content, cursor, byte_limit, self._valid_utf8)
            except ValueError as exc:
                return _failed(ErrorCode.INVALID_REQUEST, str(exc))
        text = content.content.decode("utf-8", errors="replace")
        chunk, more = _page(text, offset, limit)
        total = len(text.splitlines())
        head = f"{content.ref.name or artifact_id}: lines {offset}-{min(offset + limit - 1, total)} of {total}"
        if more:
            head += f" (more: call again with offset={offset + limit})"
        if len(chunk) > INLINE_CHARS:
            chunk = chunk[:INLINE_CHARS] + "\n[page truncated; use a smaller limit]"
        return ToolResult(status=ToolStatus.SUCCEEDED, summary=f"{head}\n{chunk}", data={"lines": total})


class ArtifactsWriteConnector(_Base):
    spec = ARTIFACTS_WRITE

    def __init__(self, artifacts: ArtifactStore) -> None:
        self._artifacts = artifacts

    async def execute(self, call: AuthorizedCall) -> ToolResult:
        name = str(call.args.get("name", "")).strip()
        content = call.args.get("content")
        if not name or not isinstance(content, str):
            return _failed(ErrorCode.INVALID_REQUEST, "name and content (a string) are required")
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            return _failed(ErrorCode.INVALID_REQUEST, f"content is {len(data)} bytes, over the {MAX_WRITE_BYTES} byte limit")
        media_type = str(call.args.get("media_type") or "text/markdown")
        try:
            ref = await self._artifacts.put(
                ArtifactInput(
                    scope_id=call.scope_id,
                    task_id=call.task_id,
                    name=name,
                    media_type=media_type,
                    content=data,
                    source_refs=[f"action:{call.action_id}"],
                )
            )
        except HarnessError as exc:
            return _failed(exc.code, exc.message)
        return ToolResult(
            status=ToolStatus.SUCCEEDED,
            summary=f"wrote artifact {name!r} as {ref.id} ({ref.size_bytes} bytes)",
            artifact_refs=[ref.id],
            receipt_ref=ref.id,
        )


def p0_connectors(artifacts: ArtifactStore) -> list:
    return [FilesReadConnector(artifacts), ArtifactsReadConnector(artifacts), ArtifactsWriteConnector(artifacts)]
