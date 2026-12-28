"""OfficeQA runner: one question over a document corpus with DAClawAgentLoop.

The adapter follows the official OfficeQA protocol:
  * agent has read/search access to the parsed Treasury Bulletin corpus
  * final answer must be wrapped in <FINAL_ANSWER>...</FINAL_ANSWER>
  * scoring uses the vendored official reward.py (fuzzy numeric / text matching)

Any OpenAI-compatible chat endpoint can be used as the model under test.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import random
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from environments.benchmarks.officeqa import reward as official_reward

logger = logging.getLogger("officeqa")

DEFAULT_SYSTEM_PROMPT = """You are answering questions using a local corpus of parsed U.S. Treasury Bulletin documents.

The corpus is available in the `corpus/` directory inside your working directory. Use the terminal and file tools to search, read, and analyze the documents (for example search_files, read_file, or Python scripts through the terminal). If a web search tool is available, you may use it for external values such as historical exchange rates.

When you have determined the final answer, end your reply with:
<FINAL_ANSWER>your answer</FINAL_ANSWER>

Put only the single precise answer inside the tags (number, currency value, date, short text, or list as the question asks), with no explanation or extra text inside the tags."""

_DIR_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _x(path: str) -> str:
    return os.path.expanduser(str(path))


def load_config(path: str) -> Dict[str, Any]:
    """Load YAML config and expand user paths."""
    import yaml

    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    for section in ("data", "paths"):
        for key, value in (cfg.get(section) or {}).items():
            if isinstance(value, str):
                cfg[section][key] = _x(value)
    agent = cfg.setdefault("agent", {})
    agent.setdefault("enabled_toolsets", ["terminal", "file"])
    cfg.setdefault("scoring", {})
    cfg.setdefault("run", {})
    return cfg


def load_questions(path: str) -> List[Dict[str, Any]]:
    """Load officeqa_pro.csv / officeqa_full.csv / officeqa_pro_v2.csv (or JSONL)."""
    p = Path(_x(path))
    if not p.is_file():
        raise FileNotFoundError(
            f"OfficeQA questions not found: {p}. "
            "Run `python -m environments.benchmarks.officeqa.bench download` first "
            "(the Hugging Face dataset is gated; accept the terms and set HF_TOKEN)."
        )
    rows: List[Dict[str, Any]] = []
    if p.suffix.lower() == ".jsonl":
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    else:
        with open(p, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                rows.append(dict(row))
    cleaned: List[Dict[str, Any]] = []
    for i, row in enumerate(rows):
        uid = str(row.get("uid") or "").strip()
        question = str(row.get("question") or "").strip()
        answer = str(row.get("answer") or "").strip()
        if not uid or not question or not answer:
            raise ValueError(
                f"questions row {i + 1} is missing uid/question/answer: {sorted(row)}"
            )
        row["uid"] = uid
        row["question"] = question
        row["answer"] = answer
        row["difficulty"] = str(row.get("difficulty") or "").strip()
        row["source_files"] = str(row.get("source_files") or "").strip()
        row["source_docs"] = str(row.get("source_docs") or "").strip()
        cleaned.append(row)
    if not cleaned:
        raise ValueError(f"no questions found in {p}")
    return cleaned


def select_questions(
    rows: List[Dict[str, Any]],
    *,
    uids: Optional[List[str]] = None,
    difficulty: str = "",
    sample_size: int = 0,
    sample_seed: int = 20260309,
    limit: int = 0,
) -> List[Dict[str, Any]]:
    selected = list(rows)
    if uids:
        wanted = {u.strip() for u in uids if str(u).strip()}
        known = {r["uid"] for r in selected}
        missing = sorted(wanted - known)
        if missing:
            raise ValueError(f"unknown uid(s): {', '.join(missing[:10])}")
        selected = [r for r in selected if r["uid"] in wanted]
        # Keep the caller's uid order when explicit ids are given.
        order = {uid: i for i, uid in enumerate(uids)}
        selected.sort(key=lambda r: order.get(r["uid"], 0))
    if difficulty:
        want = difficulty.strip().lower()
        selected = [r for r in selected if r.get("difficulty", "").lower() == want]
    if sample_size and sample_size > 0 and sample_size < len(selected):
        idxs = sorted(random.Random(sample_seed).sample(range(len(selected)), sample_size))
        selected = [selected[i] for i in idxs]
    if limit and limit > 0:
        selected = selected[:limit]
    return selected


def resolve_api_key(cfg: Dict[str, Any]) -> str:
    agent = cfg.get("agent") or {}
    key_env = str(agent.get("api_key_env") or "OPENAI_API_KEY")
    if os.environ.get(key_env):
        return os.environ[key_env]
    env_file = Path(_x((cfg.get("paths") or {}).get("daclaw_env_file") or "~/.daclaw/.env"))
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(key_env + "="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value
    raise RuntimeError(
        f"{key_env} not found in the environment or {env_file}; "
        "set it or pass --api-key-env for the model endpoint"
    )


def _safe_dirname(uid: str) -> str:
    name = _DIR_SAFE_RE.sub("_", uid).strip("._")
    return name or "task"


class OfficeQAChatServer:
    """`server` object for DAClawAgentLoop around an OpenAI-compatible endpoint."""

    def __init__(self, client, model: str, max_retries: int = 3):
        self.client = client
        self.model = model
        self.max_retries = max(1, int(max_retries))
        self.usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "reasoning_tokens": 0,
            "cache_hit_tokens": 0,
        }
        self.llm_calls = 0
        self.api_seconds = 0.0
        self.api_error: Optional[str] = None

    async def chat_completion(self, messages: List[dict], **kwargs):
        kwargs.pop("n", None)
        last_err: Optional[Exception] = None
        resp = None
        for attempt in range(self.max_retries):
            t0 = time.monotonic()
            try:
                resp = await self.client.chat.completions.create(
                    model=self.model, messages=messages, **kwargs
                )
                self.api_seconds += time.monotonic() - t0
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                logger.warning(
                    "LLM call failed (attempt %d/%d): %s: %s",
                    attempt + 1, self.max_retries, type(exc).__name__, exc,
                )
                if attempt + 1 < self.max_retries:
                    await asyncio.sleep(min(5 * (attempt + 1), 20))
        else:
            self.api_error = f"{type(last_err).__name__}: {last_err}"[:500]
            assert last_err is not None
            raise last_err

        if not getattr(resp, "choices", None):
            self.api_error = "empty response (no choices)"
        self.llm_calls += 1
        usage = getattr(resp, "usage", None)
        if usage is not None:
            self.usage["prompt_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
            self.usage["completion_tokens"] += getattr(usage, "completion_tokens", 0) or 0
            details = getattr(usage, "completion_tokens_details", None)
            if details is not None:
                self.usage["reasoning_tokens"] += getattr(details, "reasoning_tokens", 0) or 0
            self.usage["cache_hit_tokens"] += getattr(usage, "prompt_cache_hit_tokens", 0) or 0
        return resp


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
            else:
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


def final_assistant_text(messages: List[Dict[str, Any]]) -> str:
    """Return the last non-empty plain assistant reply (ignores tool-call turns)."""
    for msg in reversed(messages):
        if msg.get("role") != "assistant" or msg.get("tool_calls"):
            continue
        text = _content_text(msg.get("content")).strip()
        if text:
            return text
    return ""


def score_prediction(
    ground_truth: str, final_text: str, tolerances: List[float]
) -> Dict[str, float]:
    scores: Dict[str, float] = {}
    for tol in tolerances:
        key = str(tol)
        try:
            scores[key] = float(official_reward.score_answer(ground_truth, final_text, tol))
        except Exception:  # noqa: BLE001 - official scorer treats bad text as wrong
            scores[key] = 0.0
    return scores


def _tolerances(cfg: Dict[str, Any]) -> List[float]:
    scoring = cfg.get("scoring") or {}
    primary = float(scoring.get("tolerance", 0.0))
    vals = [primary]
    for v in scoring.get("report_tolerances") or [0.0, 0.001, 0.01, 0.05]:
        f = float(v)
        if f not in vals:
            vals.append(f)
    return vals


def _clip(text: str, limit: int = 8000) -> str:
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


async def run_task(
    row: Dict[str, Any],
    cfg: Dict[str, Any],
    out_dir: Path,
    client,
) -> Dict[str, Any]:
    """Run one OfficeQA question, write result.json + messages.json, return record."""
    out_dir.mkdir(parents=True, exist_ok=True)
    uid = str(row["uid"])
    task_id = f"officeqa-{_safe_dirname(uid)}-{uuid.uuid4().hex[:8]}"
    started = time.time()
    agent_cfg = cfg.get("agent") or {}
    run_cfg = cfg.get("run") or {}
    data_cfg = cfg.get("data") or {}
    corpus_dir = Path(_x(str(data_cfg.get("corpus_dir") or "")))
    work_root = Path(_x(str((cfg.get("paths") or {}).get("bench_root") or "~/officeqa_bench"))) / "work"
    workspace = work_root / task_id

    record: Dict[str, Any] = {
        "uid": uid,
        "task_id": task_id,
        "status": "error",
        "passed": None,
        "score": None,
        "scores": None,
        "ground_truth": row["answer"],
        "predicted_answer": None,
        "final_response": None,
        "difficulty": row.get("difficulty", ""),
        "source_files": row.get("source_files", ""),
        "question": row["question"],
        "agent_model": agent_cfg.get("model", ""),
        "turns_used": 0,
        "finished_naturally": False,
        "llm_calls": 0,
        "tool_errors": [],
        "usage": {},
        "error": None,
        "elapsed_seconds": None,
        "workspace": None,
        "messages_path": None,
    }
    messages: List[Dict[str, Any]] = []
    server: Optional[OfficeQAChatServer] = None
    try:
        if not corpus_dir.is_dir():
            raise FileNotFoundError(
                f"corpus_dir not found: {corpus_dir}. "
                "Run the download command or point data.corpus_dir at the parsed corpus."
            )
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "corpus").symlink_to(corpus_dir.resolve(), target_is_directory=True)

        os.environ["TERMINAL_ENV"] = str(agent_cfg.get("terminal_backend") or "local")
        from model_tools import get_tool_definitions
        from tools.terminal_tool import (
            clear_task_env_overrides,
            cleanup_vm,
            register_task_env_overrides,
        )
        from environments.agent_loop import DAClawAgentLoop

        register_task_env_overrides(task_id, {"cwd": str(workspace)})
        tools = get_tool_definitions(
            enabled_toolsets=list(agent_cfg.get("enabled_toolsets") or ["terminal", "file"]),
            quiet_mode=True,
        )
        valid_names = {t["function"]["name"] for t in tools}
        system_prompt = str(agent_cfg.get("system_prompt") or DEFAULT_SYSTEM_PROMPT)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": row["question"]},
        ]
        server = OfficeQAChatServer(
            client,
            model=str(agent_cfg.get("model") or ""),
            max_retries=int(run_cfg.get("max_retries", 3)),
        )
        loop = DAClawAgentLoop(
            server=server,
            tool_schemas=tools,
            valid_tool_names=valid_names,
            max_turns=int(agent_cfg.get("max_agent_turns", 60)),
            task_id=task_id,
            temperature=float(agent_cfg.get("agent_temperature", 1.0)),
            max_tokens=agent_cfg.get("max_token_length"),
            extra_body=agent_cfg.get("extra_body"),
        )
        timeout = float(run_cfg.get("task_timeout", 1800))
        agent_result = await asyncio.wait_for(loop.run(messages), timeout=timeout)
        record["turns_used"] = agent_result.turns_used
        record["finished_naturally"] = agent_result.finished_naturally
        record["tool_errors"] = [
            {"turn": e.turn, "tool": e.tool_name, "error": str(e.error)[:300]}
            for e in (agent_result.tool_errors or [])
        ]
        messages = agent_result.messages
        if server.api_error:
            record["status"] = "error"
            record["error"] = f"api_error: {server.api_error}"
        else:
            record["status"] = "ok"
    except asyncio.TimeoutError:
        record["status"] = "timeout"
        record["error"] = "task_timeout"
        record["score"] = 0.0
        record["passed"] = False
        record["scores"] = {str(t): 0.0 for t in _tolerances(cfg)}
    except asyncio.CancelledError:
        record["status"] = "error"
        record["error"] = "cancelled"
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("OfficeQA task %s failed", uid)
        record["status"] = "error"
        record["error"] = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        try:
            from tools.terminal_tool import clear_task_env_overrides, cleanup_vm

            clear_task_env_overrides(task_id)
            cleanup_vm(task_id)
        except Exception:  # noqa: BLE001
            pass
        keep = bool(run_cfg.get("keep_workspaces", False))
        if not keep:
            shutil.rmtree(workspace, ignore_errors=True)
            record["workspace"] = None
        else:
            record["workspace"] = str(workspace)
        if server is not None:
            record["usage"] = dict(server.usage)
            record["llm_calls"] = server.llm_calls

    if record["status"] == "ok":
        final_text = final_assistant_text(messages)
        record["final_response"] = _clip(final_text)
        record["predicted_answer"] = _clip(official_reward.extract_final_answer(final_text), 500)
        tolerances = _tolerances(cfg)
        scores = score_prediction(str(row["answer"]), final_text, tolerances)
        record["scores"] = scores
        primary = str(float((cfg.get("scoring") or {}).get("tolerance", 0.0)))
        record["score"] = scores.get(primary, 0.0)
        record["passed"] = bool(record["score"] == 1.0)

    record["elapsed_seconds"] = round(time.time() - started, 1)
    messages_file = out_dir / "messages.json"
    messages_file.write_text(json.dumps(messages, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    record["messages_path"] = str(messages_file)
    (out_dir / "result.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
    )
    return record


def write_summary(run_dir: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Aggregate result.json files in run_dir into summary.json + summary.csv."""
    results: List[Dict[str, Any]] = []
    for path in sorted(run_dir.glob("*/result.json")):
        try:
            results.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    tolerances = _tolerances(cfg)
    primary = str(float((cfg.get("scoring") or {}).get("tolerance", 0.0)))
    scored = [r for r in results if r.get("score") is not None]
    errors = [r for r in results if r.get("status") == "error"]
    timeouts = [r for r in results if r.get("status") == "timeout"]

    def acc(rows: List[Dict[str, Any]], key: Optional[str] = None) -> Optional[float]:
        if not rows:
            return None
        wins = 0.0
        for r in rows:
            if key is None:
                value = r.get("score")
            else:
                value = (r.get("scores") or {}).get(key)
            if value is not None and float(value) == 1.0:
                wins += 1
        return round(100.0 * wins / len(rows), 2)

    by_difficulty: Dict[str, Any] = {}
    for diff in sorted({str(r.get("difficulty") or "") for r in scored}):
        rows = [r for r in scored if str(r.get("difficulty") or "") == diff]
        by_difficulty[diff or "unspecified"] = {
            "n": len(rows),
            "accuracy": acc(rows, primary),
        }

    summary: Dict[str, Any] = {
        "benchmark": "officeqa",
        "subset": (cfg.get("data") or {}).get("subset", ""),
        "n_total": len(results),
        "n_scored": len(scored),
        "n_passed": sum(1 for r in scored if float(r.get("score") or 0.0) == 1.0),
        "n_errors": len(errors),
        "n_timeout": len(timeouts),
        "tolerance": float((cfg.get("scoring") or {}).get("tolerance", 0.0)),
        "accuracy": acc(scored, primary),
        "accuracy_by_tolerance": {str(t): acc(scored, str(t)) for t in tolerances},
        "by_difficulty": by_difficulty,
        "agent": {
            "model": (cfg.get("agent") or {}).get("model", ""),
            "base_url": (cfg.get("agent") or {}).get("base_url", ""),
            "max_agent_turns": (cfg.get("agent") or {}).get("max_agent_turns"),
            "enabled_toolsets": (cfg.get("agent") or {}).get("enabled_toolsets"),
        },
        "reward_source": "databricks/officeqa reward.py @7b9a3c154ef9fb40215bb67934afc43e6799de16",
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if results:
        fields = [
            "uid", "status", "difficulty", "passed", "score", "turns_used",
            "finished_naturally", "llm_calls", "elapsed_seconds", "prompt_tokens",
            "completion_tokens", "error", "predicted_answer", "source_files",
            "scores",
        ]
        with open(run_dir / "summary.csv", "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            for r in results:
                usage = r.get("usage") or {}
                writer.writerow({
                    "uid": r.get("uid"),
                    "status": r.get("status"),
                    "difficulty": r.get("difficulty"),
                    "passed": r.get("passed"),
                    "score": r.get("score"),
                    "turns_used": r.get("turns_used"),
                    "finished_naturally": r.get("finished_naturally"),
                    "llm_calls": r.get("llm_calls"),
                    "elapsed_seconds": r.get("elapsed_seconds"),
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "error": r.get("error"),
                    "predicted_answer": r.get("predicted_answer"),
                    "source_files": r.get("source_files"),
                    "scores": json.dumps(r.get("scores") or {}, ensure_ascii=False),
                })
    return summary
