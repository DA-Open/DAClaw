"""Read the public figure strictly through the DV-Evolution action interface."""
from base64 import b64decode
from hashlib import sha256
import json


PREFIX = "IMAGE_DATA_URI:data:image/png;base64,"
TRUNCATED = "\n[Observation too long, truncated; Try other commands to get the left part.]"
PAGE = 54000


def read_figure(step, load, python, *, filename="fig.png", available=58, allow_incomplete=False):
    # The upstream prompt requires load_image as the first action. Retain the
    # actual observed prefix and fetch only the missing suffix via public Python.
    if available < 1:
        raise ValueError("Insufficient DV step budget")
    observed, done = step(load(file_path=filename))
    if done or not observed.startswith(PREFIX):
        raise ValueError("Missing native load_image observation")
    first = observed.removesuffix(TRUNCATED)
    truncated = first != observed
    encoded = first[len(PREFIX):]
    if not encoded or len(first) > 60000 or (truncated and len(first) != 60000):
        raise ValueError("Unexpected image observation length")
    history = [{"tool": "load_image", "length": len(first),
                "observed_sha256": sha256(observed.encode()).hexdigest()}]
    if truncated:
        total = None
        while total is None or len(encoded) < total:
            # Keep a finish step. The one-shot route also reserves header and rendering steps.
            # A page receipt reveals the total length. Do not spend further actions
            # on a preview that cannot fit. Never substitute bytes from the host.
            remaining = None if total is None else (total - len(encoded) + PAGE - 1) // PAGE
            if len(history) + (remaining or 1) >= available:
                if allow_incomplete:
                    return dict(observations=history, truncated_by_generic_step=True, remaining_pages=remaining)
                raise ValueError("Insufficient DV step budget")
            start = len(encoded)
            code = ("import base64,json\n"
                    f"with open({filename!r},'rb') as f: data=base64.b64encode(f.read()).decode('ascii')\n"
                    f"print(json.dumps([{start},len(data),data[{start}:{start + PAGE}]]))")
            page, done = step(python(filepath="inspect_figure.py", code=code))
            if done or len(page) > 60000:
                raise ValueError("Invalid DV Python observation")
            offset, size, tail = json.loads(page)
            if (type(size) is not int or offset != start or size <= start or not isinstance(tail, str)
                    or (total is not None and size != total) or len(tail) != min(PAGE, size - start)):
                raise ValueError("Inconsistent public figure page")
            history.append({"tool": "python", "start": start, "end": start + len(tail), "length": len(page),
                            "observed_sha256": sha256(page.encode()).hexdigest()})
            total = size
            encoded += tail
    if not b64decode(encoded, validate=True).startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid observed PNG")
    return dict(image=encoded, observations=history, truncated_by_generic_step=truncated)
