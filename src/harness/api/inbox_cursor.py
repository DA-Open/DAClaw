"""A scope-bound Inbox checkpoint for the polling API."""
import base64
import binascii
import hmac
import os
import secrets

from ..contracts import InvalidRequest


class InboxCursor:
    def __init__(self):
        configured = os.environ.get("DARAOS_HARNESS_INBOX_CURSOR_SECRET")
        self._key = configured.encode("utf-8") if configured else secrets.token_bytes(32)

    def _signature(self, scope_id, sequence):
        return hmac.digest(self._key, f"inbox-v1\\0{scope_id}\\0{sequence}".encode("utf-8"), "sha256")

    def encode(self, scope_id, sequence):
        return base64.urlsafe_b64encode(f"{sequence}.".encode("ascii") + self._signature(scope_id, sequence)).decode("ascii")

    def decode(self, scope_id, token):
        try:
            number, signature = base64.b64decode(token, altchars=b"-_", validate=True).split(b".", 1)
            sequence = int(number)
            if not 0 <= sequence < (1 << 63) or not hmac.compare_digest(signature, self._signature(scope_id, sequence)):
                raise ValueError
        except (ValueError, binascii.Error) as exc:
            raise InvalidRequest("invalid Inbox cursor for this scope") from exc
        return sequence
