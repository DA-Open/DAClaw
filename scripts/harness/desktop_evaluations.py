"""One account and one local execution slot in the locked desktop runtime."""
import asyncio
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from uuid import uuid4

from harness.contracts import HarnessError, InvalidRequest, InvalidTransition, NotFound
from fastapi import FastAPI, Request, Response

from harness.evaluation_profile import FORMAL_EFFORT, FORMAL_MODEL, validate_solver
from harness.research_assessment import assessment_kind
from harness.research_evaluation_formal import FormalEvaluationRunner, _read, packaged_origin
from harness.research_scores import LIVE, SUITES, archive_name, describe, score_fields, verdict
from scripts.harness.desktop_evaluation_data import Directory, Selection, discover, locate
from scripts.harness.desktop_runtime_state import private_directory
from scripts.harness.evaluation_downloads import HOME, download, packages


def _now():
    return datetime.now(timezone.utc).isoformat()


def _save(path, data, trail=None):
    temp = path.with_name(uuid4().hex + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    with temp.open("xb") as file:
        file.write(payload)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temp, path)
    if trail is not None:
        trail.update(path.name.encode() + sha256(payload).digest())


def verify_receipts(state: Path) -> bool:
    """Compare exported receipts with the private ledger. This is not a signature."""
    entry = json.loads(_read(state, 16_384))
    path = Directory(Path(entry["output"]), tuple(entry["identity"])).checked()
    if not state.stem == entry["summary"]["id"] == path.name or not entry.get("receipt_sha256"):
        return False
    trail = sha256(state.stem.encode())
    cases = sorted((p for p in path.glob("case-*.json") if re.fullmatch(r"case-[0-9]+\.json", p.name)),
                   key=lambda p: int(p.stem[5:]))
    for file in (path / "manifest.json", *cases, path / "score.json"):
        if not file.exists():
            return False
        trail.update(file.name.encode() + sha256(_read(file, 64 << 20)).digest())
    return entry["receipt_sha256"] == trail.hexdigest()


def _identifier(name):
    if isinstance(name, str) and re.fullmatch(r"plan_[a-f0-9]{32}", name):
        return "batch_" + name[5:]
    raise InvalidRequest("评测计划无效。")


def _receipt(row):
    return {k: v for k, v in row.items() if k not in ("reason", "label", "source", "can_reveal")} | {
        "id": row["id"][6:]}


def _assessment(runner, suite, dependencies):
    if suite == "agenticdatabench" and runner._csv_grader() is None:
        return "pending"
    if suite == "sheet" and "DARA_EVAL_SOFFICE" not in dependencies:
        return "pending"
    return assessment_kind(suite, isolated_datasci="DARA_EVAL_DATASCI_RUNTIME" in dependencies,
                           replay=suite == "spider2")


def _known_pending(selection):
    suite = selection.suite
    if suite == "sheet" and os.name == "nt":
        from environments.benchmarks.harness_product.local_sheet import windows_selection_pending_count

        return windows_selection_pending_count(selection.folder.checked(), selection.ids)
    if suite in ("personamem-v3", "memoryagentbench", "longmemeval-v2"):
        from environments.benchmarks.harness_product.batch_memory_grade import pending_many

        return sum(pending_many(suite, selection.ids, selection.folder.checked()).values())
    return 0


def take_model(environ):
    """Consume credentials before launching any managed database or worker process."""
    chosen = environ.pop("DARA_EVAL_FORMAL_KEY_ENV", None)
    enabled = environ.pop("DARA_EVAL_LOCAL_ENABLED", None) == "1"
    keys = {name: environ.pop(name, "").strip() for name in ("OPENAI_API_KEY", "OPENAI_OFFICIAL_KEY")}
    return keys.get(chosen) if enabled else None


@dataclass(frozen=True)
class Prepared:
    public: dict
    inputs: Selection
    output: Directory
    dependencies: dict
    account_binding: str
    sheet_grader: Path | None = None
    known_pending: int | None = None


@dataclass
class Record:
    row: dict
    output: Directory

    def public(self, desktop):
        if not desktop:
            return dict(self.row)
        try:
            self.output.checked()
            reveal = True
        except (OSError, ValueError, RuntimeError):
            reveal = False
        return dict(self.row, can_reveal=reveal)


class DesktopEvaluations:
    def __init__(self, owner, state, models, *, features, environment_key=None):
        self.owner, self.models, self.features = owner, models, features
        self._key = environment_key
        self.runner = FormalEvaluationRunner()
        self.state = state / archive_name(owner)[:-5]
        self.outputs = self.state / "results"
        for directory in (state, self.state, self.outputs):
            private_directory(directory)
        self.records = {}
        self._tickets = {}
        self._inspection = None
        self._listing = asyncio.Lock()
        self._cards, self._refresh = None, 0
        self._start_lock = asyncio.Lock()
        self._io = asyncio.Lock()
        self._task = self._child = self.active = None
        self._closing = False
        self._stop = Event()
        self._restore()

    def owns(self, actor):
        return (self.owner.scope_id, self.owner.actor_id) == (actor.scope_id, actor.actor_id)

    def _restore(self):
        for path in self.state.glob("batch_*.json"):
            try:
                item = json.loads(_read(path, 16_384))
                row = item["summary"]
                if (not re.fullmatch(r"batch_[a-f0-9]{32}", path.stem) or path.stem != row["id"]
                        or row["suite"] not in SUITES or Path(item["output"]).name != path.stem):
                    continue
                interrupted = row["status"] in LIVE
                if interrupted:
                    row.update(status="interrupted", calls=None)
                public = score_fields(_receipt(row))
                public.update(id=path.stem, label=describe(row["suite"])[0], source="local")
                record = Record(public, Directory(Path(item["output"]), tuple(item["identity"])))
                if interrupted:
                    record.row["reason"] = "上次运行中断，未自动重试。"
                    self._persist(record)
                self.records[path.stem] = record
            except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                continue

    def _persist(self, record, final_trail=None):
        row = record.row
        row["updated_at"] = _now()
        if final_trail is not None:
            _save(record.output.checked() / "score.json", _receipt(row), final_trail)
        _save(self.state / (row["id"] + ".json"),
              dict(summary=row, output=str(record.output.path), identity=record.output.identity,
                   receipt_sha256=final_trail.hexdigest() if final_trail else None))

    def _issue(self, purpose, item, seconds=900):
        if self._closing:
            raise InvalidTransition("正在退出应用。")
        now = monotonic()
        self._tickets = {k: v for k, v in self._tickets.items() if v[0] > now}
        if len(self._tickets) >= 48:
            self._tickets.pop(next(iter(self._tickets)))
        key = ("plan_" if purpose == "plan" else "dir_") + uuid4().hex
        self._tickets[key] = (now + seconds, purpose, item)
        return key

    def _get(self, purpose, ref):
        expires, kind, item = self._tickets.get(ref, (0, None, None))
        if purpose != kind or expires <= monotonic():
            raise InvalidRequest("选择已失效，请重新选择。")
        return item

    def grant(self, purpose, path):
        if purpose not in ("dataset", "output", "download") or self._closing:
            raise InvalidRequest("请选择评测目录。")
        folder = Directory.open(path)
        if folder.path.is_relative_to(self.state.parent):
            raise InvalidRequest("请选择应用私有目录之外的位置。")
        return dict(ref=self._issue(purpose, folder), label=folder.path.name)

    async def _credential(self):
        if self._key:
            return "environment", self._key
        profile = await self.models.get(self.owner) if self.models and not hasattr(self.models, "profiles") else None
        if (profile and profile.get("base_url", "").rstrip("/") == "https://api.openai.com/v1"
                and profile.get("model") == FORMAL_MODEL and profile.get("api_key", "").strip()):
            return "account", profile["api_key"].strip()
        return None, None

    async def _choices(self):
        rows, active = [], None
        if hasattr(self.models, "profiles"):
            profiles = await self.models.profiles(self.owner)
            active = profiles.get("active_id")
            for item in profiles["items"]:
                try:
                    validate_solver(item["model"], FORMAL_EFFORT)
                except ValueError:
                    continue
                rows.append(dict(id=item["id"], name=item["name"], model=item["model"], source="account"))
        source, _ = await self._credential()
        if source:
            rows.append(dict(id=source, name="", model=FORMAL_MODEL, source=source))
        default = next((r for r in rows if r["id"] == active), None)
        if default is None and source:
            default = rows[-1]
        return rows, default

    async def _authorized(self, plan):
        if profile_id := plan.public.get("profile_id"):
            await self.models.evaluation(self.owner, profile_id, revision=plan.account_binding)
            return None
        source, key = await self._credential()
        if (not key or source != plan.public["model_source"]
                or sha256(key.encode()).hexdigest() != plan.account_binding):
            raise InvalidTransition("评测模型已变更，请重新确认。")
        return key

    @asynccontextmanager
    async def _case_model(self, plan):
        """One temporary, capped chat endpoint per case. The grader never receives its token."""
        from scripts.harness.desktop_local_runtime import _listener, _origin, _server

        info = plan.public
        deps = dict(plan.dependencies)
        if (info["model"], info["effort"]) != (FORMAL_MODEL, FORMAL_EFFORT):
            deps.update(DARA_EVAL_DESKTOP_MODEL=info["model"], DARA_EVAL_DESKTOP_EFFORT=info["effort"])
        if not info.get("profile_id"):
            yield deps, lambda: self._authorized(plan)
            return
        token = secrets.token_urlsafe(32)
        remaining = describe(info["suite"])[2]
        api = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

        @api.post("/v1/chat/completions")
        async def complete(request: Request):
            nonlocal remaining
            if (not secrets.compare_digest(request.headers.get("authorization", ""), "Bearer " + token)
                    or "origin" in request.headers or "cookie" in request.headers):
                return Response(status_code=403)
            if remaining <= 0 or self._stop.is_set():
                return Response(status_code=429)
            remaining -= 1
            try:
                payload = await request.json()
                if not isinstance(payload, dict) or payload.get("model") != info["model"]:
                    return Response(status_code=400)
                return await self.models.evaluation(self.owner, info["profile_id"], revision=plan.account_binding,
                                                    effort=info["effort"], payload=payload)
            except (HarnessError, ValueError):
                return Response(status_code=502)

        async def dispatch():
            await self._authorized(plan)
            return token

        with _listener() as sock:
            server = _server(api)
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if serving.done():
                            raise InvalidTransition("本机评测模型服务未就绪。")
                        await asyncio.sleep(.02)
                deps["DARA_EVAL_DESKTOP_RELAY"] = _origin(sock) + "/v1"
                yield deps, dispatch
            finally:
                server.should_exit = True
                await asyncio.gather(serving, return_exceptions=True)

    async def _case(self, plan, task, root, output):
        async with self._case_model(plan) as (deps, dispatch):
            return await self.runner.run_selected(plan.inputs.suite, task, root, output, deps, dispatch,
                                                  features=self.features)

    def _dependencies(self, suite):
        deps, reason = self.runner.selected_dependencies(self.state, suite)
        if suite == "gaia2-cli" and not reason and not self.runner.environ.get("DARA_EVAL_GAIA2_ARCHIVE"):
            reason = "请配置 Gaia2 运行包。"
        if reason:
            return {}, reason.replace("服务端", "本机")
        return deps, None

    def _catalog(self):
        downloads = packages()
        cards = []
        for suite in SUITES:
            label, group, calls = describe(suite)
            deps, reason = self._dependencies(suite)
            card = dict(suite=suite, label=label, group=group, calls_per_case=calls,
                        kind=_assessment(self.runner, suite, deps), homepage=HOME[suite])
            if reason:
                card["reason"] = reason
            if suite in downloads:
                card["download"] = downloads[suite]
            cards.append(card)
        return cards

    async def board(self, *, desktop):
        board = dict(mode="desktop" if desktop else "viewer")
        if desktop:
            choices, default = await self._choices()
            async with self._listing:
                if self._cards is None or monotonic() >= self._refresh:
                    self._cards = await asyncio.to_thread(self._catalog)
                    self._refresh = monotonic() + 30
            active = self.active if self.active and self.active.row["status"] in LIVE else None
            board.update(active=active.public(True) if active else None,
                         model=default["model"] if default else FORMAL_MODEL,
                         effort=FORMAL_EFFORT, model_source=default and default["source"],
                         models=choices, default_profile=default and default["id"], benchmarks=self._cards)
        finished = (r for r in self.records.values() if r.row["status"] not in LIVE)
        rows = sorted(finished, key=lambda r: r.row["updated_at"], reverse=True)
        board["results"] = [item.public(desktop) for item in rows]
        return board

    def _index(self, suite, ref, partition=None):
        if suite not in SUITES:
            raise InvalidRequest("请选择已登记的评测。")
        folder = locate(self._get("dataset", ref), suite)
        key = suite, ref, folder, partition
        if self._inspection and self._inspection[0] == key:
            return folder, self._inspection[1]
        path = folder.checked()
        if partition is None:
            index = discover(suite, path)
        else:
            index = discover(suite, path, partition=partition)
        folder.checked()
        self._inspection = (key, index) if index.ids else None
        return folder, index

    def _inspect(self, suite, ref, partition=None):
        folder, index = self._index(suite, ref, partition)
        _, _, calls = describe(suite)
        deps, reason = self._dependencies(suite) if index.ids else ({}, index.reason)
        summary = dict(suite=suite, dataset_ref=ref, label=folder.path.name, split=index.split,
                       available=len(index.ids), total=index.total, kind=_assessment(self.runner, suite, deps),
                       calls_per_case=calls)
        if reason:
            summary["reason"] = reason
        return summary

    def _prepare(self, suite, dataset_ref, output_ref, offset, count, source, binding, partition=None):
        folder, index = self._index(suite, dataset_ref, partition)
        deps, reason = self._dependencies(suite)
        if not index.ids or reason:
            raise InvalidRequest(reason or index.reason or "未找到可运行的题目。")
        if not source:
            raise InvalidRequest("请选择可用的评测模型。")
        output = self._get("output", output_ref) if output_ref else Directory.open(self.outputs)
        output.checked()
        selection = Selection.select(suite, folder, index, offset, count)
        kind = _assessment(self.runner, suite, deps)
        pending = _known_pending(selection) if kind != "pending" else count
        if pending == count:
            kind = "pending"
        sheet_grader = None
        if suite == "sheet":
            if kind == "pending":
                deps = {}
            else:
                sheet_grader = Path(self.runner.environ.get("DARA_EVAL_SHEET_GRADER", ""))
                if not sheet_grader.is_absolute():
                    raise ValueError("the confirmed sheet grader source is unavailable")
        public = dict(suite=suite, split=index.split, kind=kind, offset=offset, planned=count, total=index.total,
                      max_calls=count * describe(suite)[2], model=FORMAL_MODEL, effort=FORMAL_EFFORT,
                      model_source=source, output_label=output.path.name if output_ref else "默认目录")
        return Prepared(public, selection, output, deps, binding, sheet_grader=sheet_grader,
                        known_pending=pending if 0 < pending < count else None)

    async def command(self, action, **args):
        if self._closing:
            raise InvalidTransition("正在退出应用。")
        try:
            if action == "start":
                if args.get("confirm_paid") is not True:
                    raise InvalidRequest("请确认本次评测用量。")
                async with self._start_lock:
                    return await self._start(args["plan_id"])
            if action in ("reveal", "cancel"):
                record = self.records.get(args["id"])
                if not record:
                    raise NotFound("未找到这项本机评测。")
                if action == "reveal":
                    await asyncio.to_thread(_open, record.output.checked())
                    return {"opened": True}
                if record is self.active:
                    self._cancel()
                return record.public(True)
            async with self._io:
                suite = args["suite"]
                if action == "download":
                    if args.get("confirm_download") is not True or suite not in packages():
                        raise InvalidRequest("请核对下载来源。")
                    target = self._get("download", args["destination_ref"])
                    path = await asyncio.to_thread(download, suite, target.checked())
                    if path.parent != target.checked():
                        raise ValueError("unexpected dataset location")
                    ref = self.grant("dataset", str(path))["ref"]
                    return await asyncio.to_thread(self._inspect, suite, ref)
                if action == "inspect":
                    return await asyncio.to_thread(self._inspect, suite, args["dataset_ref"], args.get("partition"))
                if action == "prepare":
                    choices, default = await self._choices()
                    pick = args.get("profile_id")
                    selected = next((r for r in choices if r["id"] == pick), None) if pick else default
                    if not selected:
                        raise InvalidRequest("请选择可用的评测模型。")
                    source = selected["source"]
                    effort = args.get("effort", FORMAL_EFFORT)
                    validate_solver(selected["model"], effort)
                    account = source == "account" and hasattr(self.models, "profiles")
                    if account:
                        pinned = await self.models.evaluation(self.owner, selected["id"])
                        if selected["model"] != pinned["model"]:
                            raise InvalidTransition("评测模型已变更，请重新确认。")
                        binding = pinned["revision"]
                    else:
                        _, key = await self._credential()
                        binding = sha256(key.encode()).hexdigest() if key else ""
                    plan = await asyncio.to_thread(self._prepare, suite, args["dataset_ref"], args.get("output_ref"),
                                                   args["offset"], args["count"], source, binding, args.get("partition"))
                    # The pinned profile is authoritative. Both direct routes use the fixed OpenAI endpoint.
                    plan.public.update(model=selected["model"], effort=effort,
                                       recipient=pinned["recipient"] if account else "api.openai.com")
                    if account:
                        plan.public["profile_id"] = selected["id"]
                    response = dict(plan.public, plan_id=self._issue("plan", plan, seconds=300))
                    if plan.known_pending is not None:
                        response["known_pending"] = plan.known_pending
                    return response
                raise InvalidRequest("未知评测操作。")
        except HarnessError:
            raise
        except (OSError, ValueError, RuntimeError, ImportError, KeyError, TypeError) as exc:
            if action == "download":
                raise InvalidRequest("下载未完成，请检查网络或从官网获取数据。") from exc
            if action == "reveal":
                raise InvalidRequest("结果目录已移动或无法打开。") from exc
            raise InvalidRequest("目录或材料已变更，请检查后重新选择。") from exc

    async def _start(self, token):
        name = _identifier(token)
        if name in self.records:
            return self.records[name].public(True)
        if self.active or self._closing:
            raise InvalidTransition("本机已有评测在运行。")
        plan = self._get("plan", token)
        await asyncio.to_thread(plan.inputs.check)
        await self._authorized(plan)
        if self._closing or self._get("plan", token) is not plan:
            raise InvalidTransition("请重新确认评测。")
        info = plan.public
        label = describe(info["suite"])[0]
        row = {k: info[k] for k in ("suite", "split", "planned", "total", "kind", "model", "effort", "max_calls")}
        row.update(id=name, source="local", label=label, status="running", created_at=_now(),
                   submitted=0, graded=0, passed=0, finished=0, errors=0, calls=0)
        record = Record(row, plan.output.child(name))
        self._persist(record)
        self.records[name] = self.active = record
        self._tickets.pop(token, None)
        self._stop.clear()
        self._task = asyncio.create_task(self._execute(plan, record))
        return record.public(True)

    def _cancel(self):
        if self.active.row["status"] not in LIVE:
            return
        self._stop.set()
        self.active.row["status"] = "cancelling"
        if self._child:
            self._child.cancel()

    async def wait(self):
        if self._task:
            await asyncio.shield(self._task)

    async def close(self):
        self._closing = True
        async with self._start_lock:
            if self.active:
                self._cancel()
        await self.wait()
        self._tickets.clear()
        self._inspection = None
        self._key = None

    async def _execute(self, plan, record):
        row, selected = record.row, plan.inputs
        trail = sha256(row["id"].encode())
        scratch = None
        try:
            scratch = TemporaryDirectory(prefix=".snapshot-", dir=self.state, ignore_cleanup_errors=True)
            root = Path(scratch.name)
            hashes = await asyncio.to_thread(selected.snapshot, root, self._stop, sheet_grader=plan.sheet_grader)
            if hashes is None or self._stop.is_set():
                row.update(status="cancelled")
                return
            if plan.sheet_grader is not None:
                from environments.benchmarks.harness_product.sheet_batch_grader import runtime_status

                if not runtime_status(plan.dependencies)["ready"]:
                    raise ValueError("the confirmed sheet grading runtime is unavailable")
            manifest = dict(schema="dara.run.v1", plan=plan.public, tasks=selected.ids, inputs=hashes,
                            profile=self.features.model_dump(mode="json") if self.features else None)
            if origin := packaged_origin(self.runner.repo_root):
                manifest["origin"] = origin
            await asyncio.to_thread(_save, record.output.checked() / "manifest.json", manifest, trail)
            for i, task in enumerate(selected.ids, 1):
                if self._stop.is_set():
                    break
                output = record.output.checked() / f"case-{i:06}"
                self._child = asyncio.create_task(self._case(plan, task, root, output))
                try:
                    status, problem, result = await self._child
                except asyncio.CancelledError:
                    state = "cancelled" if self._stop.is_set() else "interrupted"
                    row["calls"] = None
                    _save(record.output.checked() / f"case-{i:06}.json",
                          dict(status=state, task=task, result=dict(task=task, model_calls=None)), trail)
                    raise
                finally:
                    self._child = None
                if result.get("task") != task:
                    raise ValueError("unexpected task receipt")
                _save(record.output.checked() / f"case-{i:06}.json",
                      dict(status=status, task=task, result=result, problem=problem), trail)
                _accumulate(row, status, result)
                self._persist(record)
                if status != "completed":
                    row.update(status="failed", reason="本题执行中断，已停止后续任务。")
                    return
            row.update(status="cancelled" if self._stop.is_set() else "completed")
        except asyncio.CancelledError:
            row.update(status="cancelled" if self._stop.is_set() else "interrupted", calls=None)
        except Exception as exc:
            try:
                _save(record.output.checked() / "failure.json",
                      {"type": type(exc).__name__, "finished": row["finished"],
                       "errno": getattr(exc, "errno", None)})
            except (ValueError, OSError, RuntimeError):
                pass
            row.update(status="failed", reason="请检查评测材料、模型和本机环境。")
            if isinstance(exc, InvalidTransition):
                row["reason"] = "模型配置已变更，请重新确认。"
        finally:
            try:
                if scratch:
                    await asyncio.to_thread(scratch.cleanup)
                self._persist(record, trail)
            except (OSError, ValueError, RuntimeError):
                row.update(status="failed", reason="无法保存成绩，请检查结果目录。")
                self._persist(record)
            finally:
                self.active = None


def _accumulate(row, status, result) -> None:
    row["finished"] += 1
    calls = result.get("model_calls")
    row["calls"] = row["calls"] + calls if type(calls) is int and row["calls"] is not None else None
    if build := result.get("build"):
        row["revision"] = build["revision"]
    if result.get("submission_sha256"):
        row["submitted"] += 1
        kind, passed = verdict(row["suite"], result)
        if (row["suite"] == "spider2" and row["kind"] == "task" and status == "completed"
                and kind == "component" and passed is False):
            row["sql_compile_failed"] = row.get("sql_compile_failed", 0) + 1
        if passed is not None and status == "completed" and kind == row["kind"]:
            row["graded"] += 1
            row["passed"] += int(passed)
            metric = (result.get("assessment") or {}).get("metric")
            if row["suite"] == "memoryagentbench" and metric:
                group = row.setdefault("metrics", {}).setdefault(metric, dict(graded=0, passed=0))
                group["graded"] += 1
                group["passed"] += int(passed)
    if status != "completed":
        row["errors"] += 1


def _open(path):
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.run(["/usr/bin/open", str(path)], check=True, timeout=5)
    else:
        raise ValueError("no native reveal")
