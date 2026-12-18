"""Independent, evaluator-only process. The solver never imports this module."""
from decimal import Decimal, InvalidOperation
from hashlib import file_digest
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile
from io import BytesIO


DAB_SOURCE_SHA = "7402f4b72ce46f370ab28db35351a53428bcb98e6403f1d0757cd5ceed6d4c5f"


def _decimal(value):
    text = value.strip()
    if not re.fullmatch(r"\$?[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?%?", text):
        return None
    try:
        return Decimal(text.replace(",", "").removeprefix("$").removesuffix("%"))
    except InvalidOperation:
        return None


def _dsbench_match(expected, answer, question):
    answer = answer.strip()
    if isinstance(expected, str) and re.fullmatch(r"[A-Z]", expected.strip(), re.IGNORECASE):
        options = {letter.upper(): body.strip() for letter, body in re.findall(
            r"(?is)(?:^|\s)([a-z])\.\s+(.+?)(?=(?:\s+[a-z]\.\s+)|\Z)", question)}
        option = options.get(expected.strip().upper())
        if option is None:
            return None
        if answer.upper().rstrip(".") == expected.strip().upper() or answer.casefold() == option.casefold():
            return True
        number = _decimal(option)
        return (number is not None and _decimal(answer) == number and
                sum(_decimal(value) == number for value in options.values()) == 1)
    if type(expected) in {int, float} or (isinstance(expected, str) and _decimal(expected) is not None):
        number = _decimal(str(expected))
        return None if number is None else _decimal(answer) == number
    return None


def _dsbench(root, case_id, answer, source_pin=None):
    challenge, question = case_id.split("/", 1)
    if not re.fullmatch(r"\d+/question\d+", case_id):
        raise ValueError("invalid DSBench analysis case ID")
    release = root / "data_analysis/data.zip"
    with (root / "source.zip").open("rb") as stream:
        if source_pin is not None:
            if release.is_file() or file_digest(stream, "sha256").hexdigest() != source_pin:
                raise ValueError("reviewed DSBench grading requires the pinned original source")
            stream.seek(0)
        with ZipFile(stream) as source:
            prefix = source.namelist()[0].split("/")[0] + "/"
            rows = [json.loads(line) for line in source.read(prefix + "data_analysis/data.json").splitlines()
                    if line.strip()]
            row, = [row for row in rows if row["id"] == challenge]
            expected = row["answers"][row["questions"].index(question)]
            payload = release if source_pin is None and release.is_file() else BytesIO(
                source.read(prefix + "data_analysis/data_old.zip"))
    with ZipFile(payload) as data:
        text = data.read(f"data/{challenge}/{question}.txt").decode("utf-8-sig")
    return _dsbench_match(expected, answer, text)


def _dataagentbench(root, case_id, answer):
    if not re.fullmatch(r"query_[A-Za-z0-9_]+/query\d+", case_id):
        raise ValueError("invalid DataAgentBench case ID")
    source = root / "source.zip"
    with source.open("rb") as handle:
        if file_digest(handle, "sha256").hexdigest() != DAB_SOURCE_SHA:
            raise ValueError("upstream validator execution requires the pinned DataAgentBench source archive")
    with ZipFile(source) as package, TemporaryDirectory(prefix="dab-evaluator-") as temporary:
        prefix = package.namelist()[0].split("/")[0] + "/"
        workspace = Path(temporary)
        helper = "common_scaffold/validate/levenshtein.py"
        relay = "common_scaffold/validate/validate.py"
        for member in (helper, relay, case_id + "/validate.py", case_id + "/ground_truth.csv"):
            target = workspace / member
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(package.read(prefix + member))
        sys.path.insert(0, str(workspace))
        try:
            from common_scaffold.validate.validate import validate

            result = validate(workspace / case_id, answer)
        finally:
            sys.path.pop(0)
    passed = result["is_valid"]
    if type(passed) is not bool:
        raise ValueError("upstream validator did not return a boolean")
    return passed


def main():
    dataset, root, candidate, target, *pins = sys.argv[1:]
    record = json.loads(Path(candidate).read_bytes())
    if record.keys() != {"id", "answer"} or not isinstance(record["answer"], str):
        raise ValueError("expected one candidate ID and a text answer")
    scorer = {"dsbench": _dsbench, "dataagentbench": _dataagentbench}[dataset]
    result = scorer(Path(root), record["id"], record["answer"], *pins)
    with Path(target).open("x", encoding="utf-8") as output:
        json.dump({"id": record["id"], "scored": result is not None, "passed": result,
                   "upstream_validator": dataset == "dataagentbench", "benchmark_aggregate": False}, output)


if __name__ == "__main__":
    main()
