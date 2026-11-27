"""Select native actions from audited public Rich repair traces."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

from prepare_data import fetch_source, write_jsonl
from train import encode_action
from trajectory import validate_arguments


TASKS = ("rich_2725", "rich_2943", "rich_3006", "rich_3043")


def changes(patch):
    return tuple(line for line in patch.splitlines() if line.startswith(("+", "-")))


def equivalent(row, candidate):
    path, = re.findall(r"^--- a/(rich/[^\s]+\.py)$", row["patch"], re.M)
    if changes(row["patch"]) != changes(candidate):
        return False
    _, original = fetch_source(row, path)
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / path
        target.parent.mkdir(parents=True)
        results = []
        for patch in (row["patch"], candidate):
            target.write_bytes(original)
            run = subprocess.run(["git", "apply", "--no-index", "--whitespace=nowarn", "-"],
                                 cwd=folder, input=patch.rstrip("\n") + "\n", text=True, capture_output=True)
            if run.returncode:
                return False
            results.append(target.read_bytes())
        return results[0] == results[1]


def native(step, schemas):
    calls = step.get("tool_calls", [])
    if len(calls) != 1:
        return None
    call = calls[0]
    name, arguments = call["function_name"], call["arguments"]
    schema = schemas.get(name)
    if not schema or not isinstance(arguments, dict):
        return None
    try:
        validate_arguments(schema, arguments)
    except ValueError:
        return None
    return {"role": "assistant", "content": "", "tool_calls": [{"type": "function",
             "function": {"name": name, "arguments": arguments}}]}


def extract(trace, row, fixture, tokenizer):
    tools = fixture["tools"]
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools}
    heading = trace["steps"][1]["message"].split("## Workspace Layout", 1)[0].replace(
        f"<TASK_TEXT:{row['instance_id']}>", row["problem_statement"])
    prefix = [fixture["messages"][0], {"role": "user", "content": heading}]
    records = []
    for step in trace["steps"][2:]:
        action = native(step, schemas)
        if action is None:
            break
        name = action["tool_calls"][0]["function"]["name"]
        if name in ("read_file", "edit_file", "submit_patch"):
            record = {"instance_id": row["instance_id"], "tools": tools, "messages": prefix + [action]}
            try:
                encode_action(tokenizer, record, 2304)
            except ValueError:
                pass
            else:
                records.append((name, record, step["step_id"]))
        content = (step.get("observation") or {}).get("content")
        if not isinstance(content, str):
            break
        prefix += [action, {"role": "tool", "name": name, "content": content}]
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--tasks", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--repair-data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(args.tokenizer, local_files_only=True)
    tasks = {row["instance_id"]: row for row in map(json.loads, args.tasks.read_text().splitlines())}
    fixture = json.loads(args.fixture.read_text())["cases"][0]["request"]
    source = []
    audit = []
    with ZipFile(args.archive) as archive:
        summaries = [dict(json.loads(line), arena=name.split("/")[0]) for name in archive.namelist()
                     if name.endswith("_summary.jsonl") for line in archive.read(name).decode().splitlines()]
        for key in TASKS:
            candidates = sorted((r for r in summaries if r["instance_id"] == key and r["resolved"] and not r["scratch_leak"]),
                                key=lambda r: (r["tool_calls"], r["arena"], r["bundle"]))
            selected = set()
            counts = {"read_file": 0, "edit_file": 0, "submit_patch": 0}
            for r in candidates:
                patch = archive.read(f"{r['arena']}/patches/{r['bundle']}__{key}.patch").decode()
                if not equivalent(tasks[key], patch):
                    continue
                name = f"{r['arena']}/results_{r['bundle']}/traces/trace_{key}.json"
                raw = archive.read(name)
                trace = json.loads(raw)
                for action, record, step in extract(trace, tasks[key], fixture, tokenizer):
                    identity = json.dumps(record["messages"][-1], sort_keys=True)
                    if identity in selected or counts[action] >= (2 if action == "read_file" else 1):
                        continue
                    selected.add(identity)
                    counts[action] += 1
                    source.append(record)
                    audit.append({"instance_id": key, "trace": name, "trace_sha256": hashlib.sha256(raw).hexdigest(),
                                  "step": step, "action": action, "reference_equivalent": True})
                if sum(counts.values()) == 4:
                    break
            print(key, counts, flush=True)
    repaired = list(map(json.loads, args.repair_data.read_text().splitlines()))
    # Retain the existing ordinary patch examples; reserve a fraction of updates for observed decisions.
    ordinary = [r for r in repaired if not re.search(r"\b(?:CVE|vulnerabilit\w*|exploit\w*|credential\w*|authenticat\w*|security)\b",
                " ".join(str(m.get("content", "")) for m in r["messages"] if m["role"] == "user"), re.I)]
    if len(source) < 4:
        raise ValueError("not enough audited observed action examples")
    rows = ordinary[:min(24, 48-len(source))] + source
    args.output.mkdir(parents=True, exist_ok=True)
    write_jsonl(args.output / "train.jsonl", rows)
    write_jsonl(args.output / "provenance.jsonl", audit)
    print(json.dumps({"samples": len(rows), "observed": len(source), "existing": len(rows)-len(source),
                      "max_tokens": max(len(encode_action(tokenizer, row, 2304)[0]) for row in rows)}))


if __name__ == "__main__":
    main()
