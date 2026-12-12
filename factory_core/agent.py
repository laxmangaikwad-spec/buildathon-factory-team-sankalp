"""The agent loop: model <-> tools, until a valid JSON answer comes back."""
import json
import os
import re
import tempfile
import time

from .llm import LLMError, ToolsUnsupported
from .util import extract_json, now_iso, run_shell, tail, validate

TEXT_PROTOCOL = """

TOOL PROTOCOL (text mode)
To use a tool, reply with ONE fenced block and nothing else, exactly like this:
```tool
{"tool": "read_file", "args": {"path": "src/app.py"}}
```
You will receive the result in the next message. Use as many tools as you need, one block per reply.
When you are finished, reply with ONLY the final JSON object (no tool block).

Available tools:
%s
"""

REPAIR = ("Your last reply was not accepted. Problem: %s\n"
          "Reply again with ONLY the JSON object in the required format. No explanations, no markdown.")


def parse_text_tools(content):
    calls = []
    for m in re.finditer(r"```tool\s*(\{.*?\})\s*```", content or "", re.S):
        try:
            o = json.loads(m.group(1))
            calls.append({"id": "t%d" % len(calls), "name": o.get("tool") or o.get("name", ""),
                          "arguments": o.get("args") or o.get("arguments") or {}})
        except Exception:
            calls.append({"id": "t%d" % len(calls), "name": "", "arguments": {"_raw": m.group(1)}})
    if not calls:
        o = extract_json(content or "")
        if o and isinstance(o.get("tool"), str):
            calls.append({"id": "t0", "name": o["tool"], "arguments": o.get("args") or {}})
    return calls[:5]


class Transcript:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def add(self, kind, payload):
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": now_iso(), "kind": kind, "data": payload}, ensure_ascii=False) + "\n")
        except Exception:
            pass


WRITE_TOOLS = ("write_file", "replace_in_file")
REPEAT_NUDGE = ("NOT RUN: you already made this exact call (same tool, same arguments) and no file has changed "
                "since, so the result would be identical; it is shown earlier in this conversation. Do not repeat it. "
                "Next: change files with write_file or replace_in_file, run a different command, or, if the task is "
                "complete, reply with the final JSON.")


def guarded_call(toolbox, call, seen, info):
    """Run one tool call, refusing exact repeats while nothing has changed (some models loop on
    re-reading the same file). Any file write clears the memory, so 'edit, re-run tests' still works."""
    name, args = call["name"], call["arguments"]
    if name in WRITE_TOOLS:
        seen.clear()
        return toolbox.call(name, args)
    try:
        sig = name + "\x00" + json.dumps(args, sort_keys=True)
    except Exception:
        sig = name + "\x00" + repr(args)
    if sig in seen:
        info["repeats_blocked"] = info.get("repeats_blocked", 0) + 1
        return REPEAT_NUDGE
    seen.add(sig)
    return toolbox.call(name, args)


def run_agent(run, role, system, user, toolbox, schema, tag):
    """Run one agent to completion. Returns (result_dict_or_None, info)."""
    cfg = run.cfg
    info = {"steps": 0, "error": "", "tool_calls": 0}
    if cfg["provider"] == "cli":
        return _run_cli(run, role, system, user, schema, tag, info)
    tr = Transcript(os.path.join(run.dir, "transcripts", "%s.jsonl" % tag))
    max_steps = cfg["limits"]["steps"].get(role, 20)
    llm = run.llm

    def start(mode):
        sys_text = system + (TEXT_PROTOCOL % toolbox.describe() if mode == "text" else "")
        return [{"role": "system", "content": sys_text}, {"role": "user", "content": user}]

    mode = llm.tool_mode
    messages = start(mode)
    tr.add("start", {"role": role, "mode": mode, "user": user[:4000]})
    repairs = 0
    seen = set()          # tool calls made since the last file change (loop guard)
    step = 0
    switched = False
    while step < max_steps:
        if run.out_of_time():
            info["error"] = "run time budget reached"
            break
        step += 1
        info["steps"] = step
        try:
            resp = llm.chat(role, messages, toolbox.specs() if mode == "native" else None)
        except ToolsUnsupported as e:
            if switched:
                info["error"] = "model server rejects tool calling: %s" % e
                break
            run.status.event("model server rejected native tool calling; switching to text mode")
            llm.tool_mode = mode = "text"
            switched = True
            messages = start(mode)
            step = 0
            continue
        except LLMError as e:
            info["error"] = str(e)
            run.status.error("model error: %s" % e)
            break
        content = resp.get("content") or ""
        calls = resp.get("tool_calls") or []
        if mode == "text" and not calls:
            calls = parse_text_tools(content)
        tr.add("assistant", {"content": content[:3000], "tool_calls": calls})

        if calls:
            if mode == "native":
                messages.append({"role": "assistant", "content": content, "tool_calls": [
                    {"id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}} for c in calls]})
                for c in calls:
                    res = guarded_call(toolbox, c, seen, info)
                    info["tool_calls"] += 1
                    tr.add("tool", {"name": c["name"], "args": c["arguments"], "result": tail(res, 1500)})
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": res})
            else:
                messages.append({"role": "assistant", "content": content})
                results = []
                for c in calls:
                    res = guarded_call(toolbox, c, seen, info)
                    info["tool_calls"] += 1
                    tr.add("tool", {"name": c["name"], "args": c["arguments"], "result": tail(res, 1500)})
                    results.append("TOOL RESULT for %s:\n%s" % (c["name"], res))
                messages.append({"role": "user", "content": "\n\n".join(results)})
            continue

        obj = extract_json(content)
        errs = ["no JSON object found in your reply"] if obj is None else validate(obj, schema)
        if not errs:
            tr.add("final", obj)
            return obj, info
        repairs += 1
        tr.add("repair", errs)
        if repairs > cfg["limits"]["repair_tries"]:
            info["error"] = "invalid answer after repairs: %s" % "; ".join(errs)[:300]
            break
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": REPAIR % "; ".join(errs)[:600]})

    # step limit reached (no other error): one last try to get the final JSON without tools
    if not info["error"] and not run.out_of_time():
        try:
            messages.append({"role": "user", "content":
                             "Step limit reached. Stop using tools. Reply NOW with ONLY the final JSON object."})
            resp = llm.chat(role, messages, None)
            obj = extract_json(resp.get("content") or "")
            if obj is not None and not validate(obj, schema):
                tr.add("final", obj)
                return obj, info
        except Exception as e:
            info["error"] = str(e)
    if not info["error"]:
        info["error"] = "no valid answer within %d steps" % max_steps
    tr.add("failed", info["error"])
    return None, info


def _run_cli(run, role, system, user, schema, tag, info):
    """provider=cli: hand the whole prompt to an external agent CLI and read the JSON at the end."""
    cmd_t = run.cfg.get("cli_command", "")
    if "{prompt_file}" not in cmd_t:
        info["error"] = "cli_command must contain {prompt_file}"
        return None, info
    prompt = system + "\n\n" + user + "\n\nWhen finished, print ONLY the final JSON object."
    fd, path = tempfile.mkstemp(suffix=".md", prefix="factory_prompt_")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(prompt)
    t0 = time.time()
    # the model's own CLI may need the API keys that run_shell hides from repo commands
    keys = {k: v for k, v in os.environ.items() if k in ("FACTORY_API_KEY", "OPENAI_API_KEY")}
    code, out, _ = run_shell(cmd_t.replace("{prompt_file}", path), run.repo,
                             timeout=run.cfg["limits"]["test_timeout_s"], env=keys)
    run.usage.add(role, len(prompt) // 4, len(out) // 4, time.time() - t0)
    Transcript(os.path.join(run.dir, "transcripts", "%s.jsonl" % tag)).add("cli", tail(out, 6000))
    obj = extract_json(out)
    if obj is not None and not validate(obj, schema):
        return obj, info
    info["error"] = "cli agent gave no valid JSON (exit %d)" % code
    return None, info
