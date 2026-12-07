"""A scope-bound Inbox checkpoint for the polling API."""
import base64
import binascii
import hmac
import os
import secrets
from functools import cached_property
from tempfile import NamedTemporaryFile

from ..contracts import InvalidRequest


def _cursor_key(artifact_root):
    configured = os.environ.get("DARAOS_HARNESS_INBOX_CURSOR_SECRET")
    if configured is not None:
        key = configured.encode("utf-8")
        if len(key) < 32:
            raise ValueError("Inbox cursor secret must provide at least 32 bytes")
        return key

    key_file = artifact_root / ".inbox-cursor-key"
    if not key_file.exists():
        # The private file is made visible only after the random bytes are
        # complete. If another API starts concurrently, use its winner.
        temporary = NamedTemporaryFile(dir=artifact_root, delete=False)
        try:
            with temporary:
                temporary.write(secrets.token_bytes(32))
                temporary.flush()
                os.fsync(temporary.fileno())
            try:
                os.link(temporary.name, key_file)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary.name)

    key = key_file.read_bytes()
    if len(key) != 32:
        raise ValueError("invalid persisted Inbox cursor key")
    return key


class InboxCursor:
    def __init__(self, artifact_root):
        self._artifact_root = artifact_root

    @cached_property
    def _key(self):
        return _cursor_key(self._artifact_root)

    def _signature(self, scope_id, sequence):
        return hmac.digest(self._key, f"inbox-v1\0{scope_id}\0{sequence}".encode("utf-8"), "sha256")

    def encode(self, scope_id, sequence):
        return base64.urlsafe_b64encode(f"{sequence}.".encode("ascii") + self._signature(scope_id, sequence)).decode("ascii")

    def decode(self, scope_id, token):
        try:
            number, signature = base64.b64decode(token, altchars=b"-_", validate=True).split(b".", 1)
            sequence = int(number)
            if not 0 <= sequence < (1 << 63) or not hmac.compare_digest(signature, self._signature(scope_id, sequence)):
                raise ValueError
        except (ValueError, binascii.Error) as exc:
            raise InvalidRequest("invalid Inbox cursor for this scope; get a new snapshot") from exc
        return sequence
