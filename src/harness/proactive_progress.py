"""Small rules shared by proactive admission and isolated execution evidence."""
from hashlib import sha256
import json

from .contracts import TaskStatus


def observation_key(scope, observation):
    """Bind a repeat decision to its whole observation and isolation scope."""
    value = json.dumps([scope, observation], ensure_ascii=False, sort_keys=True, allow_nan=False)
    return sha256(value.encode()).hexdigest()


def terminal_state(required, evidence, *, rejected=False):
    """A goal closes only when every required check has a receipt."""
    missing = sorted(name for name in required if not evidence.get(name))
    return {"state": "failed" if rejected else "pending" if missing else "complete", "missing": missing}


def verified_terminal_task(task):
    return task.status == TaskStatus.SUCCEEDED and bool(task.result_ref)
