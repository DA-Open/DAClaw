"""Run the formula workbook operations in the existing bounded child process."""
import base64
from hashlib import sha256
import json
from pathlib import Path
import stat
import sys

from .formula_workbook import MAX_PROMPT_CHARS, MAX_WORKBOOK_BYTES, formula_copy, open_formula_workbook, sheet_prompt
from .local_process import read_local_request


def _execute(request):
    if sys.platform == "linux":
        from .connectors.data_sql import disable_network, limit_address_space

        limit_address_space()
        disable_network()
    path = Path(request["path"])
    if not stat.S_ISREG(path.lstat().st_mode) or path.resolve(strict=True) != path:
        raise ValueError("工作簿版本不可用。")
    with path.open("rb") as stream:
        raw = stream.read(MAX_WORKBOOK_BYTES + 1)
    if sha256(raw).hexdigest() != request["sha256"]:
        raise ValueError("工作簿字节与登记的版本不一致。")
    book = open_formula_workbook(raw)
    try:
        if request["operation"] == "prompt":
            prompt = sheet_prompt(book.active, request["text"])
            if len(prompt) > MAX_PROMPT_CHARS:
                raise ValueError("工作表及任务无法完整放入本次请求。")
            return {"prompt": prompt}
        if request["operation"] == "copy":
            content = formula_copy(book, request["text"])
            if len(content) > MAX_WORKBOOK_BYTES:
                raise ValueError("公式副本超过 2 MiB。")
            return {"xlsx": base64.b64encode(content).decode("ascii")}
        raise ValueError("未知的工作簿操作。")
    finally:
        book.close()


if __name__ == "__main__":
    request = read_local_request()
    try:
        response = _execute(request)
    except ValueError as exc:
        response = {"invalid": str(exc)}
    except (OSError, MemoryError):
        response = {"unavailable": True}
    print(json.dumps(response, ensure_ascii=False))
