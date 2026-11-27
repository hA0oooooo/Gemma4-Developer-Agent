"""Validate recorded tool turns, join a verified prefix and export supervised actions."""

import argparse
import hashlib
import json
from pathlib import Path


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def validate_arguments(schema, arguments):
    properties = schema["properties"]
    types = {"string": str, "integer": int, "boolean": bool}
    if not isinstance(arguments, dict) or not set(schema.get("required", ())) <= arguments.keys():
        raise ValueError("Invalid tool arguments")
    if any(key not in properties or type(value) is not types[properties[key]["type"]]
           for key, value in arguments.items()):
        raise ValueError("Invalid tool argument type")


def validate_call(call, tools):
    name, arguments = call["function"]["name"], call["function"]["arguments"]
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools}
    validate_arguments(schemas[name], arguments)


def validate(events, tools, initial_tree=None):
    seen = set()
    event_ids = set()
    tree = initial_tree
    for event in events:
        if event["event_id"] in event_ids or (tree is not None and tree != event["before"]):
            raise ValueError("Event identity or workspace continuity differs")
        event_ids.add(event["event_id"])
        tree = event["after"]
        calls = event["assistant"].get("tool_calls", [])
        results = event["results"]
        ids = [call["id"] for call in calls]
        if seen.intersection(ids) or len(set(ids)) != len(ids):
            raise ValueError("Repeated call ID")
        if ids != [result["tool_call_id"] for result in results]:
            raise ValueError("Missing or reordered tool result")
        for call in calls:
            validate_call(call, tools)
        seen.update(ids)


def splice(parent, cut, branch):
    if parent["instance_id"] != branch["instance_id"] or parent["tools"] != branch["tools"]:
        raise ValueError("Branch task or tool identity differs")
    if not 0 <= cut <= len(parent["events"]):
        raise ValueError("Invalid branch boundary")
    prefix = parent["events"][:cut]
    tree = prefix[-1]["after"] if prefix else parent["initial_tree"]
    if branch["parent_id"] != parent["rollout_id"] or branch["prefix_sha"] != digest(prefix):
        raise ValueError("Branch prefix differs")
    if branch["initial_tree"] != tree or branch["messages"] != parent["messages"]:
        raise ValueError("Branch starting state differs")
    merged = dict(branch, events=prefix + branch["events"], initial_tree=parent["initial_tree"])
    validate(merged["events"], merged["tools"], merged["initial_tree"])
    return merged


def training_rows(rollout, grade):
    if (grade["rollout_id"] != rollout["rollout_id"] or
            grade["patch_sha256"] != rollout["patch_sha256"]):
        raise ValueError("Grade identity differs")
    if grade["status"] != "passed":
        return []
    validate(rollout["events"], rollout["tools"], rollout["initial_tree"])
    prefix = list(rollout["messages"])
    rows = []
    approved = set(grade["approved_event_ids"])
    for event in rollout["events"]:
        action = event["assistant"]
        if (event["actor"] == "teacher" and event["event_id"] in approved
                and action.get("tool_calls")
                and all(json.loads(result["content"]).get("status") != "error"
                        for result in event["results"])):
            target = (action["tool_calls"][0]["function"]["name"]
                      if len(action["tool_calls"]) == 1 else "tool_group")
            rows.append({"instance_id": rollout["instance_id"], "split": "train",
                         "rollout_id": rollout["rollout_id"], "parent_id": rollout.get("parent_id"),
                         "event_id": event["event_id"],
                         "label_source": "teacher", "target_kind": target,
                         "tools": rollout["tools"], "messages": prefix + [dict(action, content="")],
                         "patch_sha256": rollout["patch_sha256"], "grade_id": grade["grade_id"]})
        prefix += [action, *event["results"]]
    return rows


def student_rows(rollout):
    validate(rollout["events"], rollout["tools"], rollout["initial_tree"])
    prefix = list(rollout["messages"])
    rows = []
    for event in rollout["events"]:
        action = event["assistant"]
        calls = action.get("tool_calls", [])
        sampling = event.get("usage", {}).get("sampling")
        if (event["actor"] == "student" and sampling and len(calls) == 1 and
                calls[0]["function"]["name"] == "edit_file"):
            rows.append({"instance_id": rollout["instance_id"], "split": "train",
                         "review": "ordinary-functional", "rollout_id": rollout["rollout_id"],
                         "event_id": event["event_id"], "messages": prefix+[action],
                         "tools": rollout["tools"], **sampling})
        prefix += [action, *event["results"]]
    return rows


def write_jsonl(path, rows):
    Path(path).write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                                  for row in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rollout", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--grade", type=Path)
    source.add_argument("--student", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--code-only", action="store_true")
    args = parser.parse_args()
    rollout = json.loads(args.rollout.read_text())
    patch = args.rollout.parent / "agent.patch"
    if hashlib.sha256(patch.read_bytes()).hexdigest() != rollout["patch_sha256"]:
        raise ValueError("Saved patch differs from rollout")
    rows = student_rows(rollout) if args.student else training_rows(rollout, json.loads(args.grade.read_text()))
    if args.code_only:
        rows = [dict(row, supervision="code") for row in rows if row["target_kind"] == "edit_file"]
    write_jsonl(args.output, rows)
    print(json.dumps({"rows": len(rows)}))


if __name__ == "__main__":
    main()
