"""Collect teacher demonstrations for reviewed, ordinary functional Python repairs."""

import argparse
import difflib
import hashlib
import json
from pathlib import Path, PurePosixPath
from uuid import uuid4

from prepare_repair import native_tools
from teacher_api import TeacherAPI
from trajectory import digest, splice, validate_call


TOOLS = [tool for tool in native_tools() if tool["function"]["name"] in
         ("read_file", "edit_file", "get_status", "submit_patch")]


def snapshot(files):
    return digest(files)


def check_case(case):
    if case["split"] != "train" or case["review"] != "ordinary-functional":
        raise ValueError("Only reviewed functional training tasks are eligible")
    for name, text in case["files"].items():
        path = PurePosixPath(name)
        if (path.is_absolute() or ".." in path.parts or path.suffix != ".py" or
                any(part.startswith(("test", ".")) for part in path.parts) or
                not isinstance(text, str)):
            raise ValueError("Expected a reviewed production Python source file")


def patch(original, changed):
    result = []
    for name in sorted(original):
        if original[name] == changed[name]:
            continue
        result.append("diff --git a/" + name + " b/" + name + "\n")
        lines = difflib.unified_diff(original[name].splitlines(keepends=True),
                                     changed[name].splitlines(keepends=True),
                                     "a/" + name, "b/" + name)
        for line in lines:
            result.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(result)


def execute(call, files, remaining):
    validate_call(call, TOOLS)
    name, arguments = call["function"]["name"], call["function"]["arguments"]
    if name == "get_status":
        return {"remaining_tools": remaining, "files": sorted(files)}
    if name == "submit_patch":
        return {"status": "submitted"}
    path = arguments["filepath"]
    if path not in files:
        return {"status": "error", "error": "File is outside the reviewed source set"}
    if name == "read_file":
        lines = files[path].splitlines()
        start = arguments.get("start_line", 1)
        end = min(arguments.get("end_line", len(lines)), len(lines))
        if not 1 <= start <= end <= len(lines):
            return {"status": "error", "error": "Invalid line range"}
        return {"status": "ok", "filepath": path, "content": "\n".join(lines[start-1:end]),
                "start_line": start, "end_line": end, "total_lines": len(lines)}
    old = arguments["old_string"]
    if not old or files[path].count(old) != 1:
        return {"status": "error", "error": "Expected one matching source string"}
    files[path] = files[path].replace(old, arguments["new_string"], 1)
    return {"status": "ok", "filepath": path}


def api_messages(messages):
    result = []
    for message in messages:
        if message["role"] == "assistant" and "tool_calls" in message:
            message = dict(message, tool_calls=[
                dict(call, function=dict(call["function"], arguments=json.dumps(
                    call["function"]["arguments"], ensure_ascii=False)))
                for call in message["tool_calls"]])
        if message["role"] == "tool":
            message = {key: message[key] for key in ("role", "content", "tool_call_id")}
        result.append(message)
    return result


def collect(case, client, output, parent=None, cut=0, max_tools=8, actor="teacher"):
    check_case(case)
    if actor not in ("student", "teacher") or (actor == "student" and parent):
        raise ValueError("Unsupported collection role")
    files = dict(case["files"])
    messages = case["messages"]
    parent_id = None
    prefix = []
    if parent is not None:
        if (parent["instance_id"] != case["instance_id"] or parent["tools"] != TOOLS
                or parent["messages"] != messages or parent["initial_tree"] != snapshot(files)
                or not 0 <= cut <= len(parent["events"])):
            raise ValueError("Parent belongs to another task")
        prefix = parent["events"][:cut]
        parent_id = parent["rollout_id"]
        for event in prefix:
            if snapshot(files) != event["before"]:
                raise ValueError("Cannot reproduce parent workspace")
            for call, result in zip(event["assistant"].get("tool_calls", []), event["results"], strict=True):
                max_tools -= 1
                actual = execute(call, files, max_tools)
                if json.loads(result["content"]) != actual:
                    raise ValueError("Parent tool observation differs from replay")
            if snapshot(files) != event["after"]:
                raise ValueError("Parent state differs from replay")
    if not 0 < max_tools <= 24:
        raise ValueError("No remaining bounded tool budget")
    output.mkdir(parents=True, exist_ok=False)
    rollout = {"rollout_id": uuid4().hex, "instance_id": case["instance_id"],
               "parent_id": parent_id, "prefix_sha": digest(prefix), "tools": TOOLS,
               "messages": messages, "initial_tree": snapshot(files), "events": [],
               "model": client.model, "role": actor, "tool_budget": max_tools}
    history = api_messages(messages)
    if prefix:
        # Start a teacher session with the student's complete visible history.
        # The wrapped history is never substituted for the native SFT prefix.
        history += [{"role": "user", "content": "Continue this earlier visible work.\n" +
                     json.dumps(prefix, ensure_ascii=False)}]
    remaining = max_tools
    for turn in range(max_tools):
        action, private_history, meta = client.complete(history, TOOLS)
        calls = action.get("tool_calls", [])
        if not calls or len(calls) > remaining:
            rollout["terminal"] = {"assistant": action, "usage": meta,
                                   "reason": "no_tool_call" if not calls else "tool_budget"}
            break
        before = snapshot(files)
        results = []
        for call in calls:
            remaining -= 1
            observation = execute(call, files, remaining)
            results.append({"role": "tool", "name": call["function"]["name"],
                            "tool_call_id": call["id"],
                            "content": json.dumps(observation, ensure_ascii=False)})
        event = {"actor": actor, "event_id": f'{rollout["rollout_id"]}:{turn}',
                 "assistant": action, "results": results, "before": before,
                 "after": snapshot(files), "usage": meta}
        rollout["events"].append(event)
        (output / "events.json").write_text(json.dumps(rollout, ensure_ascii=False))
        history.extend([private_history, *api_messages(results)])
        if any(call["function"]["name"] == "submit_patch" for call in calls) or remaining == 0:
            break
    diff = patch(case["files"], files)
    rollout["patch_sha256"] = hashlib.sha256(diff.encode()).hexdigest()
    if parent is not None:
        rollout = splice(parent, cut, rollout)
    (output / "agent.patch").write_text(diff)
    (output / "rollout.json").write_text(json.dumps(rollout, ensure_ascii=False))
    (output / "events.json").unlink(missing_ok=True)
    return rollout


def choose_cut(parent, grade, budget):
    if (grade["rollout_id"] != parent["rollout_id"] or
            grade["patch_sha256"] != parent["patch_sha256"] or grade["status"] != "failed"):
        raise ValueError("Expected independent failure receipt for this parent")
    used = 0
    last_read = 0
    for index, event in enumerate(parent["events"]):
        names = [call["function"]["name"] for call in event["assistant"].get("tool_calls", [])]
        if used < budget and "edit_file" in names:
            return index
        used += len(names)
        if used < budget and "read_file" in names:
            last_read = index + 1
    return last_read


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api", type=Path, default=Path(".venv/teacher-api.json"))
    parser.add_argument("--parent", type=Path)
    parser.add_argument("--cut", type=int)
    parser.add_argument("--parent-grade", type=Path)
    parser.add_argument("--actor", choices=("student", "teacher"), default="teacher")
    parser.add_argument("--max-tools", type=int, default=8)
    args = parser.parse_args()
    parent = json.loads(args.parent.read_text()) if args.parent else None
    cut = args.cut
    if parent is not None and cut is None:
        if not args.parent_grade:
            parser.error("Automatic continuation requires an independent failure receipt")
        cut = choose_cut(parent, json.loads(args.parent_grade.read_text()), args.max_tools)
    rollout = collect(json.loads(args.case.read_text()), TeacherAPI(args.api), args.output,
                      parent, cut or 0, args.max_tools, args.actor)
    print(json.dumps({"rollout_id": rollout["rollout_id"], "events": len(rollout["events"]),
                      "patch_sha256": rollout["patch_sha256"]}))


if __name__ == "__main__":
    main()
