"""Local data production and evaluation for the standalone repair panel."""
import argparse
import ast
import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from functional_repair import code_text, prompt, write_jsonl
from teacher_api import TeacherAPI


DATA = Path("dataset/functional-repair")
OUTPUT = Path("output/posttraining/functional-repair")
GRADER = Path(__file__).with_name("functional_repair.py").resolve()


def load(path):
    return json.loads(path.read_text())


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def cases(extended=True):
    selected = load(DATA / ("extended.json" if extended else "qualified.json"))
    if (DATA / "variants.json").is_file():
        selected += load(DATA / "variants.json")
    return selected


def grade(panel, candidates):
    command = ["docker", "run", "--rm", "-i", "--network", "none", "--read-only",
               "--memory", "512m", "--cpus", "1", "--pids-limit", "32",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--user", "65534:65534", "-v", f"{GRADER}:/grader.py:ro",
               "gemma4-swegym:external-python312", "python", "-I", "/grader.py", "grade"]
    result = subprocess.run(command, input=json.dumps({"cases": panel, "candidates": candidates}),
                            capture_output=True, text=True, timeout=240, check=True)
    return json.loads(result.stdout)


def qualify():
    panel = load(DATA / "cases.json")
    candidates = [{"id": c["id"], "variant": k, "code": c[k]}
                  for c in panel for k in ("bug", "reference")]
    grades = grade(panel, candidates)
    (OUTPUT / "calibration.json").write_text(json.dumps(grades, indent=2) + "\n")
    by_key = {(r["id"], r["variant"]): r for r in grades}
    eligible = []
    for case in panel:
        bad = by_key[case["id"], "bug"]
        good = by_key[case["id"], "reference"]
        if "error" not in bad and bad["passed"] < bad["total"] and good["passed"] == good["total"] >= 3:
            eligible.append(case)
    (DATA / "qualified.json").write_text(json.dumps(eligible, indent=2) + "\n")
    for split in ("train", "holdout"):
        rows = [{"instance_id": c["entry_point"], "source_task": c["id"], "benchmark": c["benchmark"],
                 "source": "benchmark-functional-repair", "review": "ordinary-functional", "split": split,
                 "messages": [{"role": "user", "content": prompt(c)}]}
                for c in eligible if c["split"] == split]
        write_jsonl(DATA / f"{split}-prompts.jsonl", rows)
        print(split, len(rows))


def qualify_variants():
    path = DATA / "variants.json"
    panel = load(path)
    grades = grade(panel, [{"id": c["id"], "variant": key, "code": c[key]}
                           for c in panel for key in ("bug", "reference")])
    (OUTPUT / "variant-calibration.json").write_text(json.dumps(grades, indent=2) + "\n")
    by_key = {(r["id"], r["variant"]): r for r in grades}
    eligible = [c for c in panel if by_key[c["id"], "bug"]["passed"] < len(c["tests"])
                and by_key[c["id"], "reference"]["passed"] == len(c["tests"])]
    path.write_text(json.dumps(eligible, indent=2) + "\n")
    print("Qualified variants", len(eligible))


def extend(path):
    source = {r["task_id"].replace("HumanEval/", "Python/"): r for r in records(path)}
    panel = load(DATA / "qualified.json")
    original = {c["id"]: list(c["tests"]) for c in panel}
    log = []
    for case in panel:
        if case["benchmark"] != "HumanEvalFix":
            continue
        row = source[case["id"]]
        fn, = [n for n in ast.parse(row["test"]).body if isinstance(n, ast.FunctionDef) and n.name == "check"]
        try:
            values = {n.targets[0].id: ast.literal_eval(n.value) for n in fn.body if isinstance(n, ast.Assign)}
            if len(values["inputs"]) != len(values["results"]):
                raise ValueError("Input/result lengths differ")
        except (ValueError, KeyError, SyntaxError) as error:
            log.append({"id": case["id"], "status": "unavailable", "reason": type(error).__name__})
            continue
        pairs = sorted(((x, y) for x, y in zip(values["inputs"], values["results"])
                        if len(repr(x)) + len(repr(y)) <= 4096),
                       key=lambda pair: hashlib.sha256(repr(pair[0]).encode()).hexdigest())
        seen = set()
        name = case["entry_point"]
        for args, expected in pairs:
            if repr(args) in seen:
                continue
            seen.add(repr(args))
            call = f"{name}(*{args!r})"
            if isinstance(expected, float):
                test = f"assert abs({call} - {expected!r}) <= 1e-6"
            elif isinstance(expected, (list, tuple)) and expected and all(isinstance(x, float) for x in expected):
                test = f"assert len({call}) == {len(expected)} and all(abs(a - b) <= 1e-6 for a,b in zip({call}, {expected!r}))"
            else:
                test = f"assert {call} == {expected!r}"
            case["tests"].append(test)
            if len(seen) == 32:
                break
        case["original_test_count"] = len(original[case["id"]])
        log.append({"id": case["id"], "status": "extended", "tests": len(seen)})
    grades = grade(panel, [{"id": c["id"], "variant": "reference", "code": c["reference"]} for c in panel])
    (OUTPUT / "reference-extended-grades.json").write_text(json.dumps(grades, indent=2) + "\n")
    rejected = {r["id"] for r in grades if r["passed"] != r["total"]}
    for case in panel:
        if case["id"] in rejected:
            case["tests"] = original[case["id"]]
            case.pop("original_test_count", None)
    (DATA / "extended.json").write_text(json.dumps(panel, indent=2, ensure_ascii=False) + "\n")
    (OUTPUT / "extended-inputs.json").write_text(json.dumps(log, indent=2) + "\n")
    print("Extended", len([c for c in panel if "original_test_count" in c]), "rejected", len(rejected))


def run_teacher(stage, ids):
    source = DATA / ("variants.json" if stage == "variants" else "qualified.json")
    ledger = OUTPUT / "teacher.jsonl"
    previous = records(ledger) if ledger.exists() else []
    seen = {row["id"] for row in previous}
    selected = [c for c in load(source) if c["split"] == "train"
                and c["id"] not in seen and (not ids or c["id"] in ids)]
    if stage == "pilot":
        selected = selected[:10]
    if not selected:
        print("No new teacher requests")
        return
    max_tokens = 1536

    def reserve(case):
        return ((len(prompt(case).encode()) * 2 + 2048) * 2 + max_tokens * 8) / 1e6

    upper = sum(reserve(c) for c in selected) + sum(r["billed_upper_cny"] for r in previous)
    if upper > (10 if stage == "pilot" else 65):
        raise ValueError("Stage API spending cap")

    def request(case):
        try:
            assistant, _, meta = TeacherAPI(".venv/teacher-api.json").complete(
                [{"role": "user", "content": prompt(case)}], [], max_tokens=max_tokens, timeout=120)
            usage = meta["usage"]
            hit = usage.get("prompt_cache_hit_tokens", 0)
            missed = usage.get("prompt_cache_miss_tokens", usage.get("prompt_tokens", 0) - hit)
            output = usage.get("completion_tokens", max_tokens)
            upper = (hit * 0.04 + missed * 2 + output * 8) / 1e6 if usage else reserve(case)
            return {"id": case["id"], "code": code_text(assistant["content"]), "usage": usage,
                    "response_id": meta["response_id"], "model": meta["model"],
                    "finish_reason": meta["finish_reason"], "billed_upper_cny": upper, "stage": stage}
        except Exception as error:
            return {"id": case["id"], "error": type(error).__name__,
                    "billed_upper_cny": reserve(case), "stage": stage}

    with ThreadPoolExecutor(max_workers=3) as pool, ledger.open("a") as out:
        for row in pool.map(request, selected):
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()
            print(row["id"], row.get("finish_reason", row.get("error")), flush=True)


def grade_artifact(source, original):
    panel = cases(not original)
    if source == "teacher":
        candidates = [{"id": r["id"], "variant": "teacher", "code": r.get("code") or ""}
                      for r in records(OUTPUT / "teacher.jsonl")]
    elif source == "reference":
        candidates = [{"id": c["id"], "variant": "reference", "code": c["reference"]} for c in panel]
    else:
        candidates = [{"id": r["source_task"], "variant": r["arm"], "code": r.get("code") or ""}
                      for r in records(OUTPUT / f"{source}.jsonl")]
    results = grade(panel, candidates)
    path = OUTPUT / f"{source}{'' if original else '-extended'}-grades.json"
    path.write_text(json.dumps(results, indent=2) + "\n")
    for arm in sorted({r["variant"] for r in results}):
        rows = [r for r in results if r["variant"] == arm]
        print(arm, sum(r["passed"] == r["total"] for r in rows), "/", len(rows),
              "assertions", sum(r["passed"] for r in rows), "/", sum(r["total"] for r in rows))


def export():
    panel = {c["id"]: c for c in cases()}
    teachers = {r["id"]: r for r in records(OUTPUT / "teacher.jsonl")}
    valid = {r["id"] for r in load(OUTPUT / "teacher-extended-grades.json") if r["passed"] == r["total"]}
    revisions = OUTPUT / "teacher-revision.jsonl"
    if revisions.is_file():
        revision_valid = {r["id"] for r in load(OUTPUT / "teacher-revision-grades.json")
                          if r["passed"] == r["total"]}
        teachers.update({r["id"]: r for r in records(revisions) if r["id"] in revision_valid})
        valid.update(revision_valid)
    teacher_valid_count = len(valid)
    original = records(OUTPUT / "student.jsonl")
    base_grades = {r["id"]: r for r in load(OUTPUT / "student-extended-grades.json")}
    variant_sample = OUTPUT / "variant-student.jsonl"
    if variant_sample.is_file():
        original += records(variant_sample)
        base_grades.update({r["id"]: r for r in load(OUTPUT / "variant-student-extended-grades.json")})
    failed = {key for key, r in base_grades.items() if r["passed"] != r["total"]}
    reference_only = {key for key in failed - valid if not key.startswith("variant/")}
    for key in reference_only:
        teachers[key] = {"code": panel[key]["reference"], "stage": "public-reference"}
    valid.update(reference_only)
    repaired = failed & valid
    variants = {key for key in valid if key.startswith("variant/")}

    def supervised(case, code, label):
        return {"instance_id": case["entry_point"], "source_task": case["id"],
                "parent_task": case.get("parent_task", case["id"]), "source": "benchmark-functional-repair",
                "objective": "sft_function", "review": "ordinary-functional", "split": "train",
                "label_source": label,
                "messages": [{"role": "user", "content": prompt(case)}, {"role": "assistant", "content": code}]}

    # All failure corrections and new multi-condition variants precede ordinary
    # teacher answers; use at most 44 updates, leaving the fixed holdout unopened.
    remaining = valid - repaired - variants
    order = sorted(repaired) + sorted(variants) + sorted(remaining,
        key=lambda key: (-len(panel[key]["bug"]), key))
    chosen = order[:44]
    train = [supervised(panel[key], teachers[key]["code"],
                        "public-reference" if key in reference_only else "teacher-tested") for key in chosen]
    preserve = [supervised(panel[row["source_task"]], row["text"], "student-tested")
                for row in original if row["source_task"] not in failed and row.get("code")][:12]
    if len(train) < 12 or not preserve:
        raise ValueError("Insufficient verified teacher or preservation data")
    write_jsonl(DATA / "train.jsonl", train)
    write_jsonl(DATA / "preserve.jsonl", preserve)
    receipt = {"train": len(train), "teacher_valid": teacher_valid_count, "student_failed": len(failed),
               "public_reference_labels": len(reference_only),
               "student_failure_corrections": len(repaired),
               "teacher_failure_corrections": len(repaired - reference_only), "variants_selected": len(variants.intersection(chosen)),
               "preserve": len(preserve), "chosen": chosen,
               "distinct_parents": len({r["parent_task"] for r in train}),
               "sha256": {name: hashlib.sha256((DATA / name).read_bytes()).hexdigest()
                          for name in ("train.jsonl", "preserve.jsonl")}}
    (OUTPUT / "dataset-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    teacher = sub.add_parser("teacher")
    teacher.add_argument("stage", choices=("pilot", "production", "variants"))
    teacher.add_argument("ids", nargs="*")
    scoring = sub.add_parser("grade")
    scoring.add_argument("source", choices=("teacher", "reference", "student", "variant-student", "pair"))
    scoring.add_argument("--original", action="store_true")
    sub.add_parser("export")
    sub.add_parser("qualify")
    sub.add_parser("qualify-variants")
    extension = sub.add_parser("extend")
    extension.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if args.mode == "teacher":
        run_teacher(args.stage, set(args.ids))
    elif args.mode == "grade":
        grade_artifact(args.source, args.original)
    elif args.mode == "qualify":
        qualify()
    elif args.mode == "qualify-variants":
        qualify_variants()
    elif args.mode == "extend":
        extend(args.input)
    else:
        export()


if __name__ == "__main__":
    main()
