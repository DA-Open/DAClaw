"""Serialize one explicit Dara decision in ARE's native Action syntax."""
import ast
import json
import re

_TAG = "｜｜DSML｜｜"
_CALL = re.compile(
    rf'<{_TAG} calls>\s*<{_TAG} invoke name="([A-Za-z]\w*__[A-Za-z]\w*)">'
    rf'(.*?)</{_TAG} invoke>\s*</{_TAG} calls>', re.S | re.ASCII)
_PARAM = re.compile(
    rf'\s*<{_TAG} parameter name="([A-Za-z]\w*)" string="(true|false)">'
    rf'([^<]*)</{_TAG} parameter>', re.ASCII)


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("ambiguous object")
    return dict(pairs)


def as_native_action(text, role, messages):
    """Only a complete, catalogued assistant read or direct user update may change notation."""
    if role not in ("observe", "execute") or not isinstance(text, str) or len(text) > 16000:
        return text
    match = _CALL.fullmatch(text.strip())
    if not match or not messages or messages[0].get("role") != "system":
        return text
    name, params = match.groups()
    operation = name.split("__", 1)[1]
    if not (operation.startswith(("get_", "list_", "read_", "search_", "find_", "show_"))
            or name == "PAREAgentUserInterface__send_message_to_user" and role == "execute"):
        return text
    catalog = messages[0]["content"].partition("AVAILABLE TOOLS:")[2]
    entries = [e for e in catalog.split("\n- ") if e.startswith(name + ": ")]
    if len(entries) != 1:
        return text
    declaration = re.search(r"(?m)^\s*Takes inputs: (\{[^\n]+\})\s*$", entries[0])
    if not declaration or len(declaration[1]) > 8000:
        return text
    inputs = {}
    pos = 0
    try:
        schema = ast.literal_eval(declaration[1])
        while pos < len(params.rstrip()):
            field = _PARAM.match(params, pos)
            if not field or field[1] in inputs:
                return text
            key, literal, raw = field.groups()
            inputs[key] = raw if literal == "true" else json.loads(raw, object_pairs_hook=_unique)
            pos = field.end()
    except (SyntaxError, ValueError, RecursionError):
        return text
    if not isinstance(schema, dict):
        return text
    if set(inputs) == {"action_input"} and "action_input" not in schema:
        inputs = inputs["action_input"]
    if (not isinstance(inputs, dict) or not inputs
            or not inputs.keys() <= schema.keys() or not all(isinstance(v, dict) for v in schema.values())
            or any(k not in inputs and "default" not in v for k,v in schema.items())):
        return text
    for key, value in inputs.items():
        if (not isinstance(value, str) or schema[key].get("type") != "string"
                or any(t in value for t in (_TAG, "<end_action>", "Observation:", "Action:", "Thought:", "\x60\x60\x60"))):
            return text
    return "Action: " + json.dumps({"action":name, "action_input":inputs}, ensure_ascii=False)
