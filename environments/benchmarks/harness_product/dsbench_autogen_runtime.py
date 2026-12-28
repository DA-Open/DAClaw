"""DSBench workbook setup and fixed read probe inside the network-isolated container."""
import hashlib
from importlib.metadata import requires, version
import json
import os
from pathlib import Path
import platform
import shutil
import socket
from unittest.mock import patch


# This trusted, fixed probe only reads the public workbook and reports metadata.
# No prompt material, generated Python or model output is executed.
CHECK = """import hashlib,json,os
from pathlib import Path
import pandas as pd
book, = Path('data/00000034').glob('*.xlsx')
assert Path.cwd().name == 'coding'
assert not Path('../data.json').exists()
assert not Path('/var/run/docker.sock').exists()
frame = pd.read_excel(book)
print(json.dumps(dict(workbook_sha256=hashlib.sha256(book.read_bytes()).hexdigest(),
                      shape=list(frame.shape),uid=os.geteuid())))
"""


def main(dialogue=None):
    if os.geteuid() != 65534 or Path.cwd() != Path("/tmp"):
        raise RuntimeError("Requires the pinned non-root container")
    if any(k.endswith(("_KEY", "_TOKEN")) for k in os.environ):
        raise RuntimeError("Unexpected credentials")
    import autogen
    from autogen.coding import LocalCommandLineCodeExecutor
    from autogen.coding.base import CodeBlock
    import numpy
    import openai
    import pandas as pd
    from packaging.requirements import Requirement
    import official

    dependencies = {}
    for dependency in map(Requirement, requires("pyautogen")):
        if dependency.marker and not dependency.marker.evaluate():
            continue
        installed = version(dependency.name)
        if not dependency.specifier.contains(installed):
            raise RuntimeError(f"AutoGen dependency mismatch: {dependency.name}")
        dependencies[dependency.name] = installed

    official.autogen = autogen
    official.LocalCommandLineCodeExecutor = LocalCommandLineCodeExecutor
    official.os = os
    official.pd = pd
    # Mirror the same workbook for the reference notebook's relative path,
    # without staging any private challenge metadata in either directory.
    shutil.copytree("/source/data", "data")
    root = "./data/00000034"
    excel, = official.find_excel_files(root)
    path = os.path.join(root, excel)
    qfile, = Path(root).glob("question*.txt")
    question = official.read_txt(str(qfile))
    intro = official.read_txt(os.path.join(root, "introduction.txt"))
    message = (f"The introduction is detailed as follows. \n {intro}"
               f"\n \n The worksheet can be obtained in the path:  {path}"
               f"The question is detailed as follows. \n {question} \nPlease answer the question. ")
    mirror = Path("coding") / path
    if mirror.exists():
        raise ValueError("Expected a clean coding directory")
    mirror.parent.mkdir(parents=True)
    shutil.copyfile(path, mirror)
    if dialogue is not None:
        if (sorted(name for _, name in socket.if_nameindex()) != ["lo"]
                or not os.statvfs("/").f_flag & os.ST_RDONLY or Path("/var/run/docker.sock").exists()):
            raise RuntimeError("Unisolated DSBench executor")
        return dialogue(official, message, mirror)
    findings = {}

    def inspect(proxy, assistant, *, message, summary_method):
        executor = proxy.code_executor
        if (not isinstance(executor, LocalCommandLineCodeExecutor) or executor.work_dir != Path("coding")
                or proxy.max_consecutive_auto_reply() != 10 or proxy.human_input_mode != "NEVER"
                or summary_method != "reflection_with_llm" or assistant.llm_config["cache_seed"] != 41
                or assistant.llm_config["temperature"] != 0):
            raise ValueError("Unexpected AutoGen configuration")
        check = executor.execute_code_blocks([CodeBlock(language="python", code=CHECK)])
        if check.exit_code or not Path(check.code_file).resolve().is_relative_to(mirror.parents[2].resolve()):
            raise ValueError("Isolated Excel check failed: " + check.output[:600])
        findings.update(json.loads(check.output))
        findings.update(executor=type(executor).__name__, timeout_sec=executor.timeout,
                        cwd=str(executor.work_dir), max_consecutive_auto_reply=10,
                        cache_seed=41, temperature=0, summary_method=summary_method,
                        prompt_sha256=hashlib.sha256(message.encode()).hexdigest())

    with patch.object(autogen.UserProxyAgent, "initiate_chat", inspect):
        official.get_response(message, [{"model": "gpt-4-turbo-2024-04-09", "api_key": "offline-disabled"}])
    findings.update(question=int(qfile.stem.removeprefix("question")),
                    notebook_workbook_sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                    network_interfaces=sorted(name for _, name in socket.if_nameindex()),
                    read_only_root=bool(os.statvfs("/").f_flag & os.ST_RDONLY),
                    versions=dict(autogen=autogen.__version__, python=platform.python_version(),
                                  openai=openai.__version__, pandas=pd.__version__, numpy=numpy.__version__),
                    core_autogen_dependencies=dependencies, model_requests=0, generated_programs=0,
                    fixed_probe_sha256=hashlib.sha256(CHECK.encode()).hexdigest())
    print("DSBENCH_PROBE:" + json.dumps(findings))


if __name__ == "__main__":
    main()
