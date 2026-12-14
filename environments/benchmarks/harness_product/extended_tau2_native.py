"""Offline native tau2 text fixture. This file runs only in the upstream venv."""
import argparse
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import socket
import sys


def _offline(connect):
    def local_only(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6} and not ip_address(address[0]).is_loopback:
            raise RuntimeError("offline tau2 text fixture blocks external network calls")
        return connect(sock, address)
    return local_only


def run(upstream: Path, approve: bool, handoff: str | None):
    socket.socket.connect = _offline(socket.socket.connect)
    socket.socket.connect_ex = _offline(socket.socket.connect_ex)
    os.environ["TAU2_DATA_DIR"] = str(upstream / "data")
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
    sys.path.insert(0, str(upstream / "src"))
    from tau2.agent.base_agent import HalfDuplexAgent
    from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
    from tau2.data_model.semantic_communication import CommunicateScoring
    from tau2.domains.retail.environment import get_environment, get_tasks
    from tau2.evaluator.evaluator import EvaluationType, evaluate_simulation
    from tau2.orchestrator.orchestrator import Orchestrator
    from tau2.user.user_simulator_base import HalfDuplexUser, STOP

    # This is the older canonical fixture underlying a released subset ID.
    # The native control is a deterministic customer / agent, not a model score.
    task = next(row for row in get_tasks(None) if row.id == "66")
    if task.initial_state is not None:
        raise ValueError("canonical fixture initial state changed")
    known = task.user_scenario.instructions.known_info
    if not isinstance(known, str):
        raise ValueError("fixture customer has no visible identity")
    identity = re.search(r"You are ([A-Za-z]+) ([A-Za-z]+)\b.*\b(\d{5})\.", known, re.DOTALL)
    if not identity:
        raise ValueError("canonical fixture identity format changed")
    opener = (f"My name is {identity[1]} {identity[2]}, ZIP {identity[3]}. "
              "Please exchange the luggage set for a coat, or return just the luggage if that is possible. "
              "If neither works, please ask before you cancel the order.")

    class Customer(HalfDuplexUser):
        def get_init_state(self, message_history=None):
            return 0

        def generate_next_message(self, message, state):
            prompt = (message.content or "").casefold()
            if state == 0:
                text = opener
            elif "please confirm" in prompt:
                text = "Yes, please cancel it, no longer needed." if approve else "No, please keep it."
            else:
                text = STOP
            return UserMessage.text(text), state + 1

    class Agent(HalfDuplexAgent):
        def __init__(self, env):
            super().__init__(env.get_tools(), env.get_policy())
            self.receipt = None
            self.tool_calls = 0

        def get_init_state(self, message_history=None):
            return {"phase": "identify"}

        def call(self, name, **args):
            self.tool_calls += 1
            return AssistantMessage.text("", tool_calls=[
                ToolCall(id=f"r2fixture-{self.tool_calls}", name=name, arguments=args),
            ])

        def generate_next_message(self, message, state):
            phase = state["phase"]
            text = message.content
            data = json.loads(text) if isinstance(message, ToolMessage) and phase != "user" else text
            if phase == "identify":
                info = re.search(r"My name is ([A-Za-z]+) ([A-Za-z]+), ZIP (\d{5})\.", text)
                if not info:
                    raise ValueError("scripted customer omitted identity")
                reply = self.call("find_user_id_by_name_zip", first_name=info[1], last_name=info[2], zip=info[3])
                state["phase"] = "user"
            elif phase == "user":
                reply = self.call("get_user_details", user_id=data)
                state["phase"] = "orders"
            elif phase in {"orders", "order"}:
                if phase == "orders":
                    state["orders"] = iter(data["orders"])
                if phase == "order" and data.get("status") == "pending" and any(
                        "luggage" in item["name"].casefold() for item in data["items"]):
                    state["order"] = data["order_id"]
                    state["phase"] = "consent"
                    reply = AssistantMessage.text("The luggage order is pending and cannot be partly returned. "
                                                  "Please confirm that you want to cancel the whole order.")
                else:
                    reply = self.call("get_order_details", order_id=next(state["orders"]))
                    state["phase"] = "order"
            elif phase == "consent":
                if text.startswith("Yes,"):
                    reply = self.call("cancel_pending_order", order_id=state["order"], reason="no longer needed")
                    state["phase"] = "receipt"
                else:
                    reply = AssistantMessage.text("The simulated order has not changed.")
                    state["phase"] = "done"
            elif phase == "receipt":
                self.receipt = {"order_id": data["order_id"], "status": data["status"]}
                reply = AssistantMessage.text(handoff or f"The simulated order {data['order_id']} is {data['status']}.")
                state["phase"] = "done"
            else:
                raise ValueError("fixture continued after the final answer")
            return reply, state

    env = get_environment()
    agent = Agent(env)
    simulation = Orchestrator(domain="retail", agent=agent, user=Customer(),
                               environment=env, task=task, max_steps=32, timeout=15).run()
    # Upstream evaluator creates a fresh copy and independently replays the
    # transcript with strict tool-response checking. Judge-paid NL and
    # semantic communication are outside this zero-model fixture.
    outcome = evaluate_simulation(simulation, task, EvaluationType.ENV, False, "retail",
                                  communicate_scoring=CommunicateScoring(scorer="substring"))
    return {"task_id": task.id, "score_kind": "official_environment_component_only",
            "native_reward": outcome.reward, "native_calls": agent.tool_calls,
            "native_receipt": agent.receipt, "injected_product_reply": handoff is not None,
            "simulation": simulation.model_dump(mode="json"),
            "official_evaluation": outcome.model_dump(mode="json")}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("upstream", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--decline", action="store_true")
    p.add_argument("--handoff", type=Path)
    args = p.parse_args()
    handoff = args.handoff.read_text(encoding="utf-8") if args.handoff else None
    result = run(args.upstream, not args.decline, handoff)
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
