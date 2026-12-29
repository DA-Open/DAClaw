"""Check role identity before forwarding a reply to a simulator or scorer."""
import re


class ModelMismatch(ValueError):
    def __init__(self, receipt):
        super().__init__("unconfirmed role model")
        self.receipt = receipt


def checked_model(requested, payload, *, release=None):
    def identifier(value):
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", value) else None

    expected = release or requested
    reported = identifier(payload.get("model"))
    resolved = identifier(payload.get("resolved_model"))
    matched = reported in (requested, expected)
    if "resolved_model" in payload:
        matched = matched and resolved == expected
    receipt = dict(requested=requested, expected=expected, reported=reported, resolved=resolved, matched=matched,
                   version_verified=bool(release and matched and expected in (reported, resolved)))
    if not matched:
        raise ModelMismatch(receipt)
    # An echoed rolling alias identifies the route but does not attest to a release.
    return receipt
