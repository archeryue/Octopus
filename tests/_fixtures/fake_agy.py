#!/usr/bin/env python3
"""A scripted stand-in for `agy acp`: the agent end of ACP over stdio.

The scenario is a JSON file named by argv[1]; every message the client sends
is appended, one JSON object per line, to the file named by argv[2], so a
test can assert what the engine actually said.

Scenario keys (all optional):

  "initialize": {"error": {...}}            answer initialize with an error
  "new":   {"result": {...}} | {"error": {...}}
  "load":  {"replay": [update, ...], "result": {...}} | {"error": {...}}
  "fork":  {"result": {...}} | {"error": {...}}
  "set_model": {"error": {...}}             default: {} (accepted)
  "prompts": [[step, ...], ...]             one script per session/prompt, in order
  "on_stdin_eof": "exit" | "hang"           default exit (agy exits in 0.06 s)

A step is one of:

  {"update": {...}}          a session/update with this `update`
  {"permission": toolCall,   ask session/request_permission; the answer is
   "options": [...]}         logged, and {"if_allowed": [steps],
                             "if_denied": [steps]} on the step run after it.
                             "hold_for_a_prompt": true keeps it open until a
                             prompt has been refused for it (below)

While a permission is open, a session/prompt is refused as agy refuses it
(-32603, "…waiting for a permission or question answer…") and not counted.
  {"request": method}        any other request to the client (answer logged)
  {"await_prompt": true}     wait until the next session/prompt has arrived
  {"await_cancel": true}     wait for session/cancel; then answer `cancelled`
  {"end": "end_turn"}        answer this prompt with that stopReason
  {"error": {...}}           answer this prompt with this error
  {"stderr": "text"}         write a line to stderr
  {"exit": code}             exit at once, owing whatever it owes
  {"sleep": seconds}
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

SCENARIO = json.load(open(sys.argv[1]))
LOG = open(sys.argv[2], "a", buffering=1)
OPTIONS = [
    {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Always allow", "kind": "allow_always"},
    {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
]

_write_lock = threading.Lock()
_answers: dict[str, dict] = {}
_answered = threading.Condition()
_prompts_seen = 0
_prompts_cond = threading.Condition()
_cancelled = threading.Event()
_next_request = 0
_session = {"id": None}
_asking = {"open": 0, "refused": 0}
_asking_cond = threading.Condition()
BUSY = (
    "Can't add this prompt to session {sid}: the running prompt is waiting for a "
    "permission or question answer; answer it or send session/cancel, then send "
    "this prompt again"
)
_prompt_scripts = list(SCENARIO.get("prompts") or [])


def send(msg: dict) -> None:
    with _write_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def respond(rid, result=None, error=None) -> None:
    msg = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result if result is not None else {}
    send(msg)


def update(body: dict) -> None:
    send(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": _session["id"], "update": body},
        }
    )


def ask(method: str, params: dict) -> dict:
    """Send a request to the client and wait for its answer."""
    global _next_request
    with _write_lock:
        _next_request += 1
        rid = f"jetski-acp-front:{_next_request}"
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    with _answered:
        while rid not in _answers:
            _answered.wait()
        return _answers.pop(rid)


def run_steps(rid, steps: list, index: int) -> bool:
    """Run a prompt's steps; True once the prompt has been answered."""
    for step in steps:
        if "update" in step:
            update(step["update"])
        elif "permission" in step:
            with _asking_cond:
                _asking["open"] += 1
                refused_before = _asking["refused"]
            try:
                answer = ask(
                    "session/request_permission",
                    {
                        "sessionId": _session["id"],
                        "toolCall": step["permission"],
                        "options": step.get("options", OPTIONS),
                    },
                )
                if step.get("hold_for_a_prompt"):
                    with _asking_cond:
                        while _asking["refused"] == refused_before:
                            _asking_cond.wait()
            finally:
                with _asking_cond:
                    _asking["open"] -= 1
            outcome = (answer.get("result") or {}).get("outcome") or {}
            allowed = outcome.get("optionId") in ("allow", "allow_always")
            branch = step.get("if_allowed" if allowed else "if_denied") or []
            if run_steps(rid, branch, index):
                return True
        elif "request" in step:
            ask(step["request"], step.get("params") or {})
        elif "await_prompt" in step:
            # The prompt after this one: a steer folded into this turn.
            with _prompts_cond:
                while _prompts_seen <= index + 1:
                    _prompts_cond.wait()
        elif "await_cancel" in step:
            _cancelled.wait()
            respond(rid, {"stopReason": "cancelled"})
            return True
        elif "end" in step:
            respond(rid, {"stopReason": step["end"], "usage": step.get("usage", {})})
            return True
        elif "error" in step:
            respond(rid, error=step["error"])
            return True
        elif "stderr" in step:
            sys.stderr.write(step["stderr"] + "\n")
            sys.stderr.flush()
        elif "exit" in step:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(int(step["exit"]))
        elif "sleep" in step:
            time.sleep(float(step["sleep"]))
    return False


def on_prompt(rid) -> None:
    global _prompts_seen
    with _prompts_cond:
        index = _prompts_seen
        _prompts_seen += 1
        _prompts_cond.notify_all()
    steps = _prompt_scripts[index] if index < len(_prompt_scripts) else [{"end": "end_turn"}]
    if not run_steps(rid, steps, index):
        respond(rid, {"stopReason": "end_turn"})


def answer_or(rid, spec: dict | None, default: dict) -> bool:
    spec = spec or {}
    if "error" in spec:
        respond(rid, error=spec["error"])
        return False
    respond(rid, spec.get("result", default))
    return True


def main() -> int:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        LOG.write(json.dumps(msg) + "\n")
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if method is None:
            with _answered:
                _answers[rid] = msg
                _answered.notify_all()
        elif method == "initialize":
            answer_or(
                rid,
                SCENARIO.get("initialize"),
                {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": True},
                    "authMethods": [{"id": "antigravity", "name": "Sign in with Google"}],
                },
            )
        elif method == "session/new":
            default = {
                "sessionId": "agy-session-1",
                "models": {"currentModelId": "gemini-4-neon-high", "availableModels": []},
            }
            spec = SCENARIO.get("new") or {}
            if "error" not in spec:
                _session["id"] = (spec.get("result") or default).get("sessionId")
            answer_or(rid, spec, default)
        elif method == "session/load":
            spec = SCENARIO.get("load") or {}
            if "error" in spec:
                respond(rid, error=spec["error"])
                continue
            _session["id"] = params.get("sessionId")
            for body in spec.get("replay") or []:
                update(body)
            respond(
                rid,
                spec.get("result", {"models": {"currentModelId": "gemini-4-neon-high"}}),
            )
        elif method == "session/fork":
            answer_or(rid, SCENARIO.get("fork"), {"sessionId": "agy-fork-1"})
        elif method == "session/set_model":
            answer_or(rid, SCENARIO.get("set_model"), {})
        elif method == "session/prompt":
            with _asking_cond:
                busy = _asking["open"] > 0
                if busy:
                    _asking["refused"] += 1
                    _asking_cond.notify_all()
            if busy:
                respond(rid, error={"code": -32603, "message": BUSY.format(sid=_session["id"])})
            else:
                threading.Thread(target=on_prompt, args=(rid,), daemon=True).start()
        elif method == "session/cancel":
            _cancelled.set()
        elif rid is not None:
            respond(rid, error={"code": -32601, "message": f"Method not found: {method}"})
    if SCENARIO.get("on_stdin_eof") == "hang":
        time.sleep(3600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
