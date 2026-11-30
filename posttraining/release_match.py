"""Construct two equal-size, provenance-matched ordinary-function SFT sets."""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from release_data import ROOT, sha
from nebula_entry import MODEL_METADATA
from train import encode_example

TOKENIZER = ROOT / "cache/teacher-tokenizers/gemma"


def jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def order_key(a, b):
    return (abs(a["supervised_tokens"] - b["supervised_tokens"]),
            sha((a["id"] + "\0" + b["id"]).encode()))


def pairing(rows, count=32, preservation=16):
    by_group = defaultdict(lambda: {"behavior_error": [], "correct": []})
    for row in rows:
        by_group[(row["repo"], row["family"])][row["status"]].append(row)
    pairs = []
    matched_correction, matched_control = set(), set()
    for group in sorted(by_group):
        cases = by_group[group]
        edges = sorted(((a, b) for a in cases["behavior_error"] for b in cases["correct"]),
                       key=lambda p: order_key(*p))
        for a, b in edges:
            if a["id"] not in matched_correction and b["id"] not in matched_control:
                pairs.append((a, b))
                matched_correction.add(a["id"])
                matched_control.add(b["id"])
    pairs.sort(key=lambda p: order_key(*p))
    first = {}
    for pair in pairs:
        first.setdefault(pair[0]["repo"], pair)
    selected = list(first.values())[:count]
    selected += [p for p in pairs if p not in selected][:max(0, count-len(selected))]
    used = {b["id"] for _, b in selected}
    leftovers = defaultdict(list)
    for row in rows:
        if row["status"] == "correct" and row["id"] not in used:
            leftovers[row["repo"]].append(row)
    for group in leftovers.values():
        group.sort(key=lambda r: sha(r["id"].encode()))
    shared = []
    while len(shared) < preservation and any(leftovers.values()):
        for repo in sorted(leftovers):
            if leftovers[repo] and len(shared) < preservation:
                shared.append(leftovers[repo].pop(0))
    return selected, shared, len(pairs)


def build(args):
    from transformers import AutoTokenizer
    for name, expected in MODEL_METADATA.items():
        if sha((TOKENIZER / name).read_bytes()) != expected:
            raise ValueError(f"Exact CT metadata differs: {name}")
    tokenizer = AutoTokenizer.from_pretrained(TOKENIZER, local_files_only=True)
    source_rows = [r for path in args.qualified for r in json.loads(path.read_text())]
    prompt_rows = [r for path in args.prompts for r in jsonl(path)]
    grade_rows = [r for path in args.grades for r in json.loads(path.read_text())]
    family_rows = [r for path in args.families for r in json.loads(path.read_text())]
    prompts = {r["source_task"]: r for r in prompt_rows}
    grades = {r["instance_id"]: r for r in grade_rows}
    families = {r["instance_id"]: r for r in family_rows}
    if (len(prompts) != len(prompt_rows) or len(grades) != len(grade_rows)
            or len(families) != len(family_rows)):
        raise ValueError("Duplicate prompt, grade or family identities")
    if (len({r["instance_id"] for r in source_rows}) != len(source_rows) or
            len({(r["repo"], r["path"], r["symbol"]) for r in source_rows}) != len(source_rows)):
        raise ValueError("Duplicate source parents or source function groups")
    if set(prompts) != set(grades) or set(prompts) != {r["instance_id"] for r in source_rows}:
        raise ValueError("Qualified parents, student prompts and grades differ")
    rows, rejected = [], []
    for row in source_rows:
        key = row["instance_id"]
        grade = grades[key]
        if grade["status"] not in {"correct", "behavior_error"}:
            continue
        family = families[key]
        if family["repo"] != row["repo"] or grade["repo"] != row["repo"]:
            raise ValueError("Family or grade source mismatch")
        if sha(json.dumps(prompts[key], sort_keys=True).encode()) != grade["input_sha256"]:
            raise ValueError("Student input differs")
        sample = {**prompts[key], "instance_id": key, "objective": "sft_function",
                  "label_source": "upstream-reference", "family": family["family"],
                  "student_failed": grade["status"] == "behavior_error",
                  "messages": [*prompts[key]["messages"], {"role": "assistant", "content": row["reference"]}]}
        try:
            ids, positions, _ = encode_example(tokenizer, sample, 4096)
        except ValueError as error:
            rejected.append({"id": key, "status": "encoding_rejected", "reason": str(error)})
            continue
        rows.append({"id": key, "repo": row["repo"], "family": family["family"], "status": grade["status"],
                     "sample": sample, "input_ids": ids, "supervised_positions": positions,
                     "supervised_tokens": len(positions), "reference_sha256": sha(row["reference"].encode())})
    selected, shared, available = pairing(rows)
    counts = Counter(r["status"] for r in rows)
    args.output.mkdir(parents=True, exist_ok=True)
    result = {"source": "same public upstream reference for all arms", "encoded": dict(counts),
              "available_pairs": available, "selected_pairs": len(selected), "shared": len(shared),
              "rejected": rejected, "tokenizer_sha256": MODEL_METADATA["tokenizer.json"],
              "input_hashes": {str(p): sha(p.read_bytes()) for p in
                               (*args.qualified, *args.prompts, *args.grades, *args.families)}}
    if len(selected) != 32 or len(shared) != 16:
        result["status"] = "insufficient_matched_parents"
    else:
        correction = [a for a, _ in selected] + shared
        control = [b for _, b in selected] + shared
        first, second = (sum(r["supervised_tokens"] for r in x) for x in (correction, control))
        difference = abs(first-second) / min(first, second)
        result.update(supervised_tokens={"correction": first, "control": second, "relative_difference": difference},
                      pairs=[{"correction": a["id"], "control": b["id"], "repo": a["repo"],
                              "family": a["family"], "tokens": [a["supervised_tokens"], b["supervised_tokens"]]}
                             for a, b in selected], shared_ids=[r["id"] for r in shared])
        if difference > .10:
            result["status"] = "token_mismatch"
        else:
            assert len({r["id"] for r in correction + control}) == 80
            result["status"] = "matched"
            for arm, data in (("correction", correction), ("control", control)):
                ordered = sorted(data, key=lambda r: sha(r["id"].encode()))
                path = args.output / f"{arm}.jsonl"
                path.write_text("".join(json.dumps(r["sample"], ensure_ascii=False) + "\n" for r in ordered))
                result[arm] = {"sha256": sha(path.read_bytes()), "records": len(ordered),
                               "encoding": [{k: r[k] for k in ("id", "input_ids", "supervised_positions",
                                                             "reference_sha256", "supervised_tokens")} for r in ordered],
                               "decoded_final_preview": tokenizer.decode(ordered[0]["input_ids"][
                                   ordered[0]["supervised_positions"][0]:])[:300]}
    (args.output / "match.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: result[k] for k in ("status", "encoded", "available_pairs", "selected_pairs", "shared")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("qualified", "prompts", "grades", "families"):
        parser.add_argument("--" + name, type=Path, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args())
