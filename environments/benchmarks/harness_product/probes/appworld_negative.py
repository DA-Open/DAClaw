"""AppWorld train environment health check, no model, no answer or solution data."""
from importlib.metadata import version
import json
from pathlib import Path
from uuid import uuid4
from appworld import AppWorld, load_task_ids

task = "82e2fac_1"
if task not in load_task_ids("train"):
    raise RuntimeError("task no longer in train")
name = "dara-smoke-" + uuid4().hex[:10]
with AppWorld(task_id=task, experiment_name=name) as world:
    def execute(code):
        result = world.execute(code)
        if result.strip() != "True":
            raise RuntimeError("simulator state check failed")
    execute("print(any(a['name']=='spotify' for a in apis.api_docs.show_app_descriptions()))")
    execute("print(len(apis.api_docs.show_api_descriptions(app_name='spotify'))>0)")
    execute("print(apis.supervisor.show_active_task()['status'] is None)")
    execute("apis.supervisor.complete_task(status='fail', answer='');print(True)")
    execute("print(apis.supervisor.show_active_task()['status'] == 'fail')")
    judged = world.evaluate()
    if not judged.num_tests:
        raise RuntimeError("no evaluation criteria")
    score = bool(judged.success)
    if score:
        raise RuntimeError("negative control was accepted")
with AppWorld(task_id=task, experiment_name=name+"-reset") as world:
    execute("print(apis.supervisor.show_active_task()['status'] is None)")
receipt = dict(package=version('appworld'), task=task, experiment=name, model_calls=0,
               criteria=judged.num_tests, judge_accepted_negative_control=score, reset=True, purpose="environment test only")
Path("smoke.json").write_text(json.dumps(receipt, indent=2))
print(receipt)
