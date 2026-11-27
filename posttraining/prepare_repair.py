"""Build replayed completion actions from audited multi-hunk SWE-Gym repairs."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import tempfile

from prepare_data import digest, EDIT, LICENSES, REVISION, fetch_source, write_jsonl
from train import encode_action

ROOT = Path(__file__).resolve().parents[1]
AUDIT = "faf31c3d3b9147909304983cee0392645ff90518"
HUNK = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@[^\n]*\n")
FILE = re.compile(r"(?m)^diff --git a/(\S+) b/\1\n")
REPOSITORIES = {
    **{name: LICENSES[name] for name in ("python/mypy", "dask/dask", "pandas-dev/pandas", "bokeh/bokeh")},
    "iterative/dvc": ("Apache-2.0", "LICENSE"),
    "Project-MONAI/MONAI": ("Apache-2.0", "LICENSE"),
}


def records(path):
    return (json.loads(line) for line in path.read_text().splitlines() if line)


def native_tools():
    def tool(name, description, required, **properties):
        return {"type": "function", "function": {
            "name": name, "description": description, "parameters": {
                "type": "object", "properties": {key: {"type": kind} for key, kind in properties.items()},
                "required": required,
            },
        }}

    return [
        tool("run_command", "Run a shell command in the repository workspace.", ["command"], command="string"),
        tool("read_file", "Read an inclusive 1-indexed line range.", ["filepath"],
             filepath="string", start_line="integer", end_line="integer"),
        EDIT,
        tool("write_file", "Create or overwrite a file.", ["filepath", "content"],
             filepath="string", content="string"),
        tool("get_status", "Report remaining budget and workspace status.", []),
        tool("submit_patch", "Submit the current implementation patch.", []),
    ]


def call(name, **arguments):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"type": "function", "function": {"name": name, "arguments": arguments}}]}


def reply(name, **observation):
    return {"role": "tool", "name": name, "content": json.dumps(observation, ensure_ascii=False)}


def patch_parts(patch):
    files = list(FILE.finditer(patch))
    if patch.count("diff --git ") != len(files) or not 1 <= len(files) <= 3:
        raise ValueError("require one to three existing source files")
    sections = {}
    for index, match in enumerate(files):
        path = match.group(1)
        parts = Path(path).parts
        if not path.endswith(".py") or not re.fullmatch(r"[\w./-]+", path) or path.startswith("/") or any(
                p in {"..", "test", "tests", "testing"} or p.startswith("test_") for p in parts):
            raise ValueError("require a production Python path")
        end = files[index + 1].start() if index + 1 < len(files) else len(patch)
        section = patch[match.start():end]
        hunks = list(HUNK.finditer(section))
        if not hunks or f"--- a/{path}\n+++ b/{path}\n" not in section[:hunks[0].start()]:
            raise ValueError("invalid source hunk")
        sections[path] = (section, hunks)
    return sections


def apply(root, patch):
    if patch:
        subprocess.run(["git", "apply", "--no-index", "--whitespace=nowarn", "-"], cwd=root,
                       input=patch, text=True, check=True, capture_output=True)


def prepare(row, source, tools, instruction):
    patch = row["patch"]
    if len(patch) > 5200 or len(row["problem_statement"]) > 4700:
        raise ValueError("outside pilot length limit")
    sections = patch_parts(patch)
    path = next(reversed(sections))
    section, hunks = sections[path]
    missing = section[hunks[-1].end():].splitlines(keepends=True)
    if not all(line.startswith((" ", "+", "-")) for line in missing):
        raise ValueError("unsupported hunk encoding")
    old = "".join(line[1:] for line in missing if line[0] in " -")
    new = "".join(line[1:] for line in missing if line[0] in " +")
    if not old or old == new:
        raise ValueError("require a unique semantic replacement")
    prior = patch[:len(patch) - (len(section) - hunks[-1].start())] if len(hunks) > 1 else patch[:-len(section)]
    if len(prior) > 2600:
        raise ValueError("partial patch exceeds the context budget")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source_hashes = {}
        initial = {}
        for filename in sections:
            url, data = fetch_source(row, filename)
            target = root / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            initial[filename] = data
            source_hashes[filename] = {"url": url, "sha256": digest(data)}
        apply(root, prior)
        before = {filename: (root / filename).read_bytes() for filename in sections}
        original = before[path].decode("utf-8")
        if original.count(old) != 1:
            raise ValueError("remaining edit does not uniquely apply to the partial state")
        (root / path).write_bytes(original.replace(old, new, 1).encode())
        after = {filename: (root / filename).read_bytes() for filename in sections}
        for name, body in initial.items():
            (root / name).write_bytes(body)
        apply(root, patch)
        if any((root / name).read_bytes() != code for name, code in after.items()):
            raise ValueError("last action differs from the full reference repair")
        for name, code in after.items():
            compile(code, name, "exec")

    begin = original[:original.index(old)].count("\n") + 1
    lines = original.splitlines()
    start, end = max(1, begin - 4), min(len(lines), begin + old.count("\n") + 4)
    messages = [dict(role="system", content=instruction), dict(role="user", content=row["problem_statement"])]
    if prior:
        messages.extend([
            call("run_command", command="git diff --no-ext-diff"),
            reply("run_command", status="ok", exit_code=0, stdout=prior, stderr=""),
        ])
    messages.extend([
        call("read_file", filepath=path, start_line=start, end_line=end),
        reply("read_file", status="ok", filepath=path, content="\n".join(lines[start - 1:end]),
              start_line=start, end_line=end, total_lines=len(lines), is_truncated=False),
        call("edit_file", filepath=path, old_string=old, new_string=new),
    ])
    record = {k: row[k] for k in ("instance_id", "repo", "base_commit")}
    mode = "complete_partial" if prior else "localized_edit"
    record.update(context_mode=mode, tools=tools, messages=messages)
    provenance = {
        **{k: record[k] for k in ("instance_id", "repo", "base_commit")},
        "mode": mode, "upstream_revision": REVISION, "audit_revision": AUDIT,
        "audit_verdict": source["fn_verdict"], "license_spdx": REPOSITORIES[row["repo"]][0],
        "source_files": source_hashes, "reference_sha256": digest(patch.encode()),
        "partial_sha256": digest(prior.encode()), "local_verification": "exact_reference_bytes_and_python_compile",
    }
    return record, provenance


def main():
    from transformers import AutoTokenizer

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=Path, required=True, nargs="+")
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    audit = {row["instance_id"]: row for row in records(args.audit)
             if row["in_clean"] and not row["statement_repaired"]}
    candidates = {}
    for path in args.tasks:
        for row in records(path):
            if row["repo"] not in REPOSITORIES or row["instance_id"] not in audit:
                continue
            source = audit[row["instance_id"]]
            if any(digest(row[key].encode()) != source["sha256"][key] for key in ("patch", "problem_statement")):
                continue
            if (row["base_commit"] != source["base_commit"] or
                    source["upstream_license"] != REPOSITORIES[row["repo"]][0]):
                continue
            candidates[row["instance_id"]] = (row, source)
    ordered = sorted(candidates.values(), key=lambda pair: digest(pair[0]["instance_id"].encode()))
    tokenizer = AutoTokenizer.from_pretrained(args.tokenizer, local_files_only=True)
    instruction = (ROOT / "submission/prompts/system.md").read_text().strip()
    tools = native_tools()

    def build(item):
        row, source = item
        try:
            result = prepare(row, source, tools, instruction)
            tokens, offset = encode_action(tokenizer, result[0], 2304)
            result[1].update(tokens=len(tokens), supervised_tokens=len(tokens) - offset)
            return result
        except (ValueError, OSError, SyntaxError, subprocess.CalledProcessError):
            return None

    limits = {"complete_partial": 32, "localized_edit": 16}
    counts = Counter()
    repo_counts = Counter()
    selected = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        for start in range(0, len(ordered), 36):
            for item in pool.map(build, ordered[start:start + 36]):
                if item is None:
                    continue
                row, provenance = item
                mode = row["context_mode"]
                if counts[mode] >= limits[mode] or repo_counts[row["repo"]] >= 24:
                    continue
                selected.append(item)
                counts[mode] += 1
                repo_counts[row["repo"]] += 1
            if counts == limits:
                break
    if counts != limits:
        raise ValueError(f"Only {dict(counts)} qualified in {len(ordered)} candidate tasks")
    notices = {}
    for row, row_provenance in selected:
        name = row["repo"]
        if name not in notices:
            url, body = fetch_source(row, REPOSITORIES[name][1])
            notices[name] = {"repo": name, "url": url, "sha256": digest(body), "text": body.decode("utf-8")}
        row_provenance["license_notice_sha256"] = notices[name]["sha256"]
    args.out.mkdir(parents=True, exist_ok=True)
    write_jsonl(args.out / "train.jsonl", (row for row, _ in selected))
    write_jsonl(args.out / "provenance.jsonl", (source for _, source in selected))
    write_jsonl(args.out / "licenses.jsonl", notices.values())
    print(json.dumps({"rows": len(selected), "modes": counts, "repositories": repo_counts}))


if __name__ == "__main__":
    main()
