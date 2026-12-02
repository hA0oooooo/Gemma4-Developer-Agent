"""Scale the fixed, reviewed standalone algorithm-repair benchmark."""
import argparse
import ast
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from apps_repair import SOURCE, batch_grade, changed, changes, digest, extract_function, original_tests, row_for, write
from functional_dataset import records
from functional_repair import checked, prompt, unannotated, write_jsonl
from teacher_api import TeacherAPI

DATA = Path("dataset/scaling-functions")
OUTPUT = Path("output/posttraining/scaling-functions")


def group_rows(rows, count):
    for i in range(0, len(rows), count):
        yield rows[i:i + count]


def grade(panel, candidates):
    groups = list(group_rows(panel, 24))
    by_id = {}
    for candidate in candidates:
        by_id.setdefault(candidate["id"], []).append(candidate)
    def work(part):
        return batch_grade(part, [candidate for case in part for candidate in by_id.get(case["id"], [])])
    with ThreadPoolExecutor(max_workers=3) as pool:
        return [row for result in pool.map(work, groups) for row in result]


def full_pass(row):
    return row["total"] > 0 and row["passed"] == row["total"] and "error" not in row


def failed_tests(row):
    return {item["index"] for item in row.get("failures", []) if item["reason"] == "AssertionError"}


def good_defect(row):
    return (0 < row["passed"] < row["total"] and "error" not in row
            and len(failed_tests(row)) == row["total"] - row["passed"])


def prompt_row(case):
    row = row_for(case)
    row["messages"][0]["content"] = prompt(case) + "\nReturn only the corrected function, without explanatory prose."
    return row


def prepare(allowlist):
    reviewed = json.loads(allowlist.read_text())
    # The explicit review list ties every task to its original source row.
    families = {int(item["source_id"].split("/")[-1]): item["family"] for item in reviewed}
    panel, reference_candidates = [], []
    for number, line in enumerate(SOURCE.open()):
        if number not in families:
            continue
        row = json.loads(line)
        published = json.loads(row["input_output"])
        tests = {digest(repr(test)): test for test in original_tests(row)}
        # Keep all unique bounded published tests, including cases disambiguating multi-condition defects.
        tests = [tests[k] for k in sorted(tests)]
        if len(tests) < 5:
            continue
        name = published["fn_name"]
        codes = set()
        for code in json.loads(row["solutions"]):
            try:
                if len(ast.parse(code).body) != 1:
                    continue
                code = unannotated(code, name)
                checked(code, name)
            except (SyntaxError, ValueError, TypeError):
                continue
            if 100 <= len(code) <= 2600 and len(changes(code)) >= 2:
                codes.add(code)
        if not codes:
            continue
        key = f"APPS/{number}"
        case = {"id": key, "benchmark": "APPS", "entry_point": name, "contract": row["question"],
                "source_url": row["url"], "family": families[number], "tests": tests}
        panel.append(case)
        for i, code in enumerate(sorted(codes, key=lambda c: (len(c), digest(c)))[:2]):
            reference_candidates.append({"id": key, "variant": str(i), "code": code})
    assert len({c["source_url"] for c in panel}) == len(panel)
    grades = grade(panel, reference_candidates)
    write(OUTPUT / "reference-grades.json", grades)
    candidates = {(r["id"], r["variant"]): r["code"] for r in reference_candidates}
    by_id = {}
    for row in grades:
        if full_pass(row):
            by_id.setdefault(row["id"], []).append(candidates[row["id"], row["variant"]])
    panel = [dict(c, reference=min(by_id[c["id"]], key=len)) for c in panel if c["id"] in by_id]

    # A first stage checks each individual arithmetic/selection defect. A double
    # defect is admitted only if each edit causes a distinct published failure.
    alternatives, singles = {}, []
    for case in panel:
        edits = sorted(changes(case["reference"]), key=lambda e: digest(str(e)))[:8]
        alternatives[case["id"]] = edits
        for i, edit in enumerate(edits):
            singles.append({"id": case["id"], "variant": str(i), "code": changed(case["reference"], (edit,))})
    grades = grade(panel, singles)
    write(OUTPUT / "single-grades.json", grades)
    single_good = {}
    for row in grades:
        if good_defect(row):
            single_good.setdefault(row["id"], []).append(row)
    options = {}
    doubles = []
    for case in panel:
        key = case["id"]
        valid = single_good.get(key, [])
        pairs = []
        for i, a in enumerate(valid):
            for b in valid[i + 1:]:
                first, second = alternatives[key][int(a["variant"])], alternatives[key][int(b["variant"])]
                left, right = failed_tests(a), failed_tests(b)
                if first[0] != second[0] and left - right and right - left:
                    pairs.append((first, second, a, b))
        pairs.sort(key=lambda p: (-len(failed_tests(p[2]) ^ failed_tests(p[3])), p[2]["variant"], p[3]["variant"]))
        if not pairs:
            continue
        first, second, a, b = pairs[0]
        code = changed(case["reference"], (first, second))
        options[key] = (code, a, b)
        doubles.append({"id": key, "variant": "double", "code": code})
    results = grade([c for c in panel if c["id"] in options], doubles)
    write(OUTPUT / "double-grades.json", results)
    double_good = {r["id"]: r for r in results if good_defect(r)}
    selected = []
    for case in panel:
        key = case["id"]
        if key in double_good:
            code, a, b = options[key]
            if failed_tests(double_good[key]) & failed_tests(a) and failed_tests(double_good[key]) & failed_tests(b):
                selected.append(dict(case, bug=code, mutation_count=2,
                                     partial_failures=[sorted(failed_tests(a)), sorted(failed_tests(b))]))
                continue
        # Keep single defects as a distinct, measurable class; prefer the most
        # informative of those that retain passing checks.
        if valid := single_good.get(key):
            best = min(valid, key=lambda r: (abs(r["passed"] / r["total"] - .5), r["variant"]))
            edit = alternatives[key][int(best["variant"])]
            selected.append(dict(case, bug=changed(case["reference"], (edit,)), mutation_count=1))

    # Freeze independent task IDs before any student or teacher inference.
    ordered = sorted(selected, key=lambda c: (c["family"], digest(c["source_url"])))
    holdout = set()
    families_seen = sorted({c["family"] for c in ordered})
    by_family = [[c for c in ordered if c["family"] == f] for f in families_seen]
    for offset in range(max(map(len, by_family))):
        for family in by_family:
            if offset < len(family) and len(holdout) < 32:
                holdout.add(family[offset]["id"])
    for case in ordered:
        case["split"] = "holdout" if case["id"] in holdout else "train"
    write(DATA / "qualified.json", ordered)
    for split in ("train", "holdout"):
        rows = [prompt_row(c) for c in ordered if c["split"] == split]
        write_jsonl(DATA / f"{split}-prompts.jsonl", rows)
    print(json.dumps({"reviewed": len(families), "reference_pass": len(panel), "qualified": len(ordered),
                     "double": sum(c["mutation_count"] == 2 for c in ordered), "holdout": len(holdout),
                     "tests": sum(len(c["tests"]) for c in ordered)}), flush=True)


def task_panel():
    rows = json.loads((DATA / "qualified.json").read_text())
    reserve = DATA / "reserve.json"
    if reserve.is_file():
        rows += json.loads(reserve.read_text())
    return rows


def grade_outputs(file):
    panel = task_panel()
    rows = records(file)
    ids = {r["source_task"] for r in rows}
    candidates = [{"id": r["source_task"], "variant": r["arm"],
                   "code": extract_function(r.get("code") or r.get("text") or "", r["instance_id"])}
                  for r in rows]
    result = grade([c for c in panel if c["id"] in ids], candidates)
    write(file.with_suffix(".grades.json"), result)
    for arm in sorted({r["variant"] for r in result}):
        group = [r for r in result if r["variant"] == arm]
        print(arm, sum(full_pass(r) for r in group), "/", len(group), flush=True)


def teacher(student, direct=False):
    panel = {c["id"]: c for c in task_panel()}
    samples = {r["source_task"]: r for r in records(student)}
    scores = {} if direct else {r["id"]: r for r in json.loads(student.with_suffix(".grades.json").read_text()) if r["variant"] == "base"}
    ledger = OUTPUT / "teacher.jsonl"
    prior = records(ledger) if ledger.exists() else []
    seen = {r["id"] for r in prior}
    if not direct and (OUTPUT / "teacher-direct-grades.json").is_file():
        initial_failures = {r["id"] for r in json.loads((OUTPUT / "teacher-direct-grades.json").read_text()) if not full_pass(r)}
        attempt_counts = {key: sum(r["id"] == key for r in prior) for key in initial_failures}
        seen -= {key for key, count in attempt_counts.items() if count == 1}
    # Teacher input contains only the reviewed fixed contract and defective function, no tools.
    if direct:
        order = [panel[k] for k in samples if panel[k]["split"] == "train" and k not in seen]
        if len(order) > 32:
            raise ValueError("Direct teacher pilot is bounded to 32 reviewed prompts")
    else:
        order = sorted((panel[k] for k in scores if panel[k]["split"] == "train" and k in samples and not full_pass(scores[k]) and k not in seen),
                       key=lambda c: (not bool(failed_tests(scores[c["id"]])), -c["mutation_count"], digest(c["id"])))
    cap = 10
    spent = sum(r["cost_upper_cny"] for r in prior)
    selected = []
    def reserve(case):
        previous = samples[case["id"]].get("code") or samples[case["id"]].get("text") or ""
        return ((len(prompt(case).encode()) + len(previous.encode())) * 4 + 2048 * 8 + 8192) / 1e6
    for case in order:
        if spent + reserve(case) > cap:
            break
        spent += reserve(case)
        selected.append(case)
    api = TeacherAPI(".venv/teacher-api.json")
    def call(case):
        upper = reserve(case)
        try:
            messages = prompt_row(case)["messages"]
            base = samples[case["id"]]
            previous = extract_function(base.get("code") or base.get("text") or "", case["entry_point"])
            contract_failed = not direct and bool(failed_tests(scores[case["id"]]))
            if previous and contract_failed:
                messages += [{"role": "assistant", "content": previous},
                             {"role": "user", "content": "The prior function did not satisfy the stated contract. Recheck its behavior and return the complete corrected function only."}]
            assistant, _, meta = api.complete(messages, [], max_tokens=2048, timeout=90)
            usage = meta["usage"]
            hit = usage.get("prompt_cache_hit_tokens", 0)
            missed = usage.get("prompt_cache_miss_tokens", usage.get("prompt_tokens", 0)-hit)
            cost = (hit * .04 + missed * 2 + usage.get("completion_tokens", 2048)*8)/1e6 if usage else upper
            return {"id": case["id"], "code": extract_function(assistant["content"],case["entry_point"]),
                    "response_id": meta["response_id"], "cost_upper_cny": cost, "usage": usage,
                    "mode": "revision" if previous and contract_failed else "direct"}
        except Exception as error:
            return {"id": case["id"], "error": type(error).__name__, "cost_upper_cny": upper}
    with ThreadPoolExecutor(max_workers=4) as pool, ledger.open("a") as stream:
        for row in pool.map(call, selected):
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
            print(row["id"], "teacher", bool(row.get("code")), flush=True)


def export(student):
    panel = {c["id"]: c for c in task_panel() if c["split"] == "train"}
    samples = {r["source_task"]: r for r in records(student)}
    scores = {r["id"]: r for r in json.loads(student.with_suffix(".grades.json").read_text()) if r["variant"] == "base"}
    teachers = {r["id"]: r for r in records(OUTPUT / "teacher.jsonl")}
    results = grade([panel[k] for k in teachers if k in panel], [{"id": k, "variant": "teacher", "code": r.get("code", "")}
                                                               for k, r in teachers.items() if k in panel])
    write(OUTPUT / "teacher-grades.json", results)
    accepted = {r["id"] for r in results if full_pass(r)}
    train, preserve, verified_success = [], [], []
    for key in sorted(scores, key=digest):
        case, score = panel[key], scores[key]
        base = samples[key]
        if full_pass(score):
            code = extract_function(base.get("code") or base.get("text") or "", case["entry_point"])
            origin = "student"
        elif key in accepted:
            code, origin = teachers[key]["code"], "teacher"
        else:
            code, origin = case["reference"], "validated-public-reference"
        row = dict(prompt_row(case), instance_id=key, objective="sft_function", label_source=origin,
                   assessed_semantic_failure=bool(failed_tests(score)), mutation_count=case["mutation_count"],
                   family=case["family"])
        row["messages"].append({"role": "assistant", "content": code})
        row["student_failed"] = not full_pass(score)
        if full_pass(score):
            preserve.append(row)
            if key in accepted and ast.dump(ast.parse(teachers[key]["code"])) != ast.dump(ast.parse(code)):
                alternative = dict(row, label_source="teacher")
                alternative["messages"] = [row["messages"][0], {"role": "assistant", "content": teachers[key]["code"]}]
                verified_success.append(alternative)
        else:
            train.append(row)
    failed_count = len(train)
    preserve = preserve[:32]
    reserved = {r["instance_id"] for r in preserve}
    verified_success = [r for r in verified_success if r["instance_id"] not in reserved]
    train.sort(key=lambda r: (r["label_source"] != "teacher", not r["assessed_semantic_failure"], -r["mutation_count"], digest(r["instance_id"])))
    # Verified successful-state labels are supplementary; corrections remain at least half.
    train += verified_success[:min(max(0, 128-len(train)), failed_count)]
    families = sorted({r["family"] for r in train})
    groups = [[r for r in train if r["family"] == family] for family in families]
    from itertools import zip_longest
    train = [r for group in zip_longest(*groups) for r in group if r is not None][:128]
    write_jsonl(DATA / "train.jsonl", train)
    write_jsonl(DATA / "preserve.jsonl", preserve)
    print(json.dumps({"failed": failed_count, "teacher_labels": len(accepted), "preserve": len(preserve),
                      "selected": len(train), "selected_teacher": sum(r["label_source"] == "teacher" for r in train),
                      "selected_failed": sum(r["student_failed"] for r in train)}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "grade", "teacher", "teacher-direct", "export"))
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    {"prepare": prepare, "grade": grade_outputs, "teacher": teacher,
     "teacher-direct": lambda file: teacher(file, direct=True), "export": export}[args.stage](args.file)
