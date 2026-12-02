"""Reviewed APPS standalone algorithm contracts and independently checked logic defects."""
import argparse
import ast
from hashlib import sha256
import json
import re
from pathlib import Path

from functional_dataset import grade, load, records
from functional_repair import checked, code_text, prompt, unannotated, write_jsonl
from teacher_api import TeacherAPI

DATA = Path("dataset/apps-repair")
OUTPUT = Path("output/posttraining/apps-repair")
SOURCE = Path("cache/functional-repair/apps/train.jsonl")

# Fixed ordinary arithmetic, text formatting, arrays, and board-game problems.
TRAIN = (1610, 1613, 1616, 1618, 1619, 1620, 1622, 1625, 1626, 1628,
         1629, 1631, 1634, 1635, 1636, 1638, 1640, 1645, 1647,
         1648, 1650, 1656, 1657, 1659, 1663, 1664, 1665, 1666, 1667, 1668,
         2652, 2675, 2677, 2736, 3066, 3355, 3498, 3554, 4227, 4509)
HOLDOUT = (1614, 1615, 1633, 1643, 2730, 2892, 3377, 3414, 3505, 3821, 3926, 4143,
           4271, 4351, 4674)

# A mutation affects only arithmetic, comparison or selection expressions.
OPS = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Lt: ast.LtE, ast.LtE: ast.Lt,
       ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq}


def digest(value):
    return sha256(value.encode()).hexdigest()


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def row_for(case):
    return {"instance_id": case["entry_point"], "source_task": case["id"],
            "benchmark": case.get("benchmark", "APPS"), "source": "benchmark-functional-repair",
            "review": "ordinary-functional", "split": case["split"],
            "messages": [{"role": "user", "content": prompt(case)}]}


def original_tests(row):
    tests = json.loads(row["input_output"])
    return [[args, result[0]] for args, result in zip(tests["inputs"], tests["outputs"], strict=True)
            if isinstance(args, list) and isinstance(result, list) and len(result) == 1
            and len(repr([args, result])) <= 5000]


def references():
    output = []
    source_rows = {}
    for number, line in enumerate(SOURCE.open()):
        if number not in TRAIN + HOLDOUT:
            continue
        row = json.loads(line)
        tests = json.loads(row["input_output"])
        name = tests["fn_name"]
        cases = original_tests(row)
        cases = sorted(cases, key=lambda x: digest(repr(x)))[:20]
        if len(cases) < 3:
            continue
        codes = set()
        for code in json.loads(row["solutions"]):
            try:
                if len(ast.parse(code).body) != 1:
                    continue
                code = unannotated(code, name)
                checked(code, name)
            except (SyntaxError, ValueError, TypeError):
                continue
            if 100 <= len(code) <= 2400:
                codes.add(code)
        if not codes:
            continue
        task = {"id": f"APPS/{number}", "benchmark": "APPS", "entry_point": name,
                "split": "train" if number in TRAIN else "holdout",
                "contract": row["question"], "tests": cases,
                "source_url": row["url"]}
        source_rows[task["id"]] = sorted(codes, key=lambda s: (len(s), digest(s)))[:3]
        output.append(task)
    return output, source_rows


def batch_grade(panel, candidates):
    rows = []
    for i in range(0, len(panel), 6):
        part = panel[i:i + 6]
        ids = {c["id"] for c in part}
        rows.extend(grade(part, [c for c in candidates if c["id"] in ids]))
    return rows


def changes(code):
    tree = ast.parse(code)
    out = []
    for index, node in enumerate(ast.walk(tree)):
        if isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in OPS:
            out.append((index, "op", OPS[type(node.op)]))
        elif isinstance(node, ast.Compare):
            for j, op in enumerate(node.ops):
                if type(op) in OPS:
                    out.append((index, j, OPS[type(op)]))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"min", "max"}:
            out.append((index, "selection", "max" if node.func.id == "min" else "min"))
    return out


def changed(code, mutations):
    tree = ast.parse(code)
    nodes = list(ast.walk(tree))
    for index, part, value in mutations:
        node = nodes[index]
        if part == "op":
            node.op = value()
        elif part == "selection":
            node.func.id = value
        else:
            node.ops[part] = value()
    return ast.unparse(tree)


def calibrate():
    DATA.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    panel, sources = references()
    reference_grades = batch_grade(panel, [{"id": case["id"], "variant": str(i), "code": code}
                                            for case in panel for i, code in enumerate(sources[case["id"]])])
    write(OUTPUT / "reference-grades.json", reference_grades)
    passed = {(r["id"], int(r["variant"])) for r in reference_grades if r["passed"] == r["total"]}
    candidates = []
    mutation_rows = []
    for case in panel:
        valid = [code for i, code in enumerate(sources[case["id"]]) if (case["id"], i) in passed]
        if not valid:
            continue
        reference = valid[-1]
        case["reference"] = reference
        mutations = sorted(changes(reference), key=lambda x: digest(str(x)))[:8]
        # Fixed paired alternatives, each calibrated using published assertions.
        options = [(m,) for m in mutations]
        options += [(a, b) for a, b in zip(mutations[::2], mutations[1::2]) if a[0] != b[0]]
        by_index = {}
        for index, pair in enumerate(options):
            bug = changed(reference, pair)
            by_index[str(index)] = {"code": bug, "mutations": len(pair)}
            mutation_rows.append({"id": case["id"], "variant": str(index), "code": bug})
        case["options"] = by_index
        candidates.append(case)
    results = batch_grade(candidates, mutation_rows)
    write(OUTPUT / "mutation-grades.json", results)
    selected = []
    for case in candidates:
        eligible = [r for r in results if r["id"] == case["id"] and "error" not in r
                    and 0 < r["passed"] < r["total"]
                    and not any(f["reason"] in {"TimeoutError", "RecursionError", "MemoryError"}
                                for f in r.get("failures", []))]
        if not eligible:
            continue
        choice = min(eligible, key=lambda r: (-case["options"][r["variant"]]["mutations"],
                                               abs(r["passed"] / r["total"] - 0.5), r["variant"]))
        case["bug"] = case["options"][choice["variant"]]["code"]
        case["mutation_count"] = case.pop("options")[choice["variant"]]["mutations"]
        selected.append(case)
    write(DATA / "qualified.json", selected)
    for split in ("train", "holdout"):
        write_jsonl(DATA / f"{split}-prompts.jsonl", [row_for(c) for c in selected if c["split"] == split])
    print("qualified", {split: sum(c["split"] == split for c in selected) for split in ("train", "holdout")}, flush=True)


def expanded_panel():
    return load(DATA / "expanded.json" if (DATA / "expanded.json").is_file() else DATA / "qualified.json")


def expand_tests():
    panel = load(DATA / "qualified.json")
    cases = {int(c["id"].split("/")[1]): c for c in panel}
    original = {c["id"]: c["tests"] for c in panel}
    for i, line in enumerate(SOURCE.open()):
        if i in cases:
            cases[i]["tests"] = original_tests(json.loads(line))
    grades = batch_grade(panel, [{"id": c["id"], "variant": "reference", "code": c["reference"]} for c in panel])
    valid = {r["id"] for r in grades if r["passed"] == r["total"]}
    for c in panel:
        if c["id"] not in valid:
            c["tests"] = original[c["id"]]
    write(OUTPUT / "expanded-reference-grades.json", grades)
    write(DATA / "expanded.json", panel)
    print("expanded assertions", sum(len(c["tests"]) for c in panel), "fully calibrated",len(valid))


def extract_function(text, name, *, allow_splitlines=False):
    blocks = [code_text(text), *re.findall(r"```(?:python)?\s*\n(.*?)```", text, re.S)]
    valid = set()
    for block in blocks:
        try:
            checked(block.strip(), name, allow_splitlines=allow_splitlines)
        except (SyntaxError, ValueError, TypeError):
            continue
        valid.add(block.strip())
    return valid.pop() if len(valid) == 1 else ""


def evaluate(file):
    rows = records(file)
    panel = expanded_panel()
    ids = {r["source_task"] for r in rows}
    panel = [c for c in panel if c["id"] in ids]
    out = batch_grade(panel, [{"id": row["source_task"], "variant": row["arm"],
                               "code": extract_function(row.get("code") or row.get("text") or "", row["instance_id"])} for row in rows])
    write(file.with_suffix(".grades.json"), out)
    return out


def semantic_failure(grade):
    return (grade["passed"] < grade["total"] and "error" not in grade
            and any(item["reason"] == "AssertionError" for item in grade.get("failures", [])))


def produce(pilot=False, completion=False):
    panel = [c for c in expanded_panel() if c["split"] == "train"]
    if pilot:
        failures = sorted(panel, key=lambda c: (-len(c["reference"]), c["id"]))[:8]
    else:
        base = {r["id"]: r for r in load(OUTPUT / "student.grades.json")}
        failures = [c for c in panel if (base[c["id"]]["passed"] < base[c["id"]]["total"]
                    if completion else semantic_failure(base[c["id"]]))]
    ledger = OUTPUT / "teacher.jsonl"
    prior = records(ledger) if ledger.exists() else []
    seen = {r["id"] for r in prior}
    spent = sum(r["cost_upper_cny"] for r in prior)
    api = TeacherAPI(".venv/teacher-api.json")
    # Fixed, screened algorithm questions only; no test answers or tool access.
    with ledger.open("a") as stream:
        for case in failures[:32]:
            if case["id"] in seen:
                continue
            maximum = (len(prompt(case).encode()) * 4 + 2048 * 8 + 4096) / 1e6
            if spent + maximum > 10:
                break
            try:
                messages = row_for(case)["messages"]
                if completion:
                    messages[0]["content"] += "\nReturn concise working code without comments or prose."
                value, _, meta = api.complete(messages, [], max_tokens=2048, timeout=90)
                usage = meta["usage"]
                hit = usage.get("prompt_cache_hit_tokens", 0)
                missed = usage.get("prompt_cache_miss_tokens", usage.get("prompt_tokens", 0) - hit)
                cost = (hit * .04 + missed * 2 + usage.get("completion_tokens", 2048) * 8) / 1e6 if usage else maximum
                row = {"id": case["id"], "code": code_text(value["content"]), "usage": usage,
                       "response_id": meta["response_id"], "cost_upper_cny": cost}
            except Exception as e:
                row = {"id": case["id"], "error": type(e).__name__, "cost_upper_cny": maximum}
            spent += row["cost_upper_cny"]
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
            print(case["id"], "teacher", round(spent, 4), flush=True)


def export(completion=False):
    panel = [c for c in expanded_panel() if c["split"] == "train"]
    students = {r["source_task"]: r for r in records(OUTPUT / "student.jsonl")}
    grades = {r["id"]: r for r in load(OUTPUT / "student.grades.json")}
    teachers = {r["id"]: r for r in records(OUTPUT / "teacher.jsonl")}
    results = batch_grade(panel, [{"id": c["id"], "variant": "teacher",
                                  "code": extract_function(teachers[c["id"]].get("code", ""), c["entry_point"])}
                                  for c in panel if c["id"] in teachers])
    write(OUTPUT / "teacher-grades.json", results)
    valid = {r["id"] for r in results if r["passed"] == r["total"]}
    alternatives = {}
    if completion:
        _, sources = references()
        candidates = []
        for c in panel:
            if grades[c["id"]]["passed"] == grades[c["id"]]["total"]:
                continue
            versions = [("reference", c["reference"])]
            versions += [("reference", code) for code in sources.get(c["id"], [])]
            if c["id"] in valid:
                versions.append(("teacher", extract_function(teachers[c["id"]]["code"], c["entry_point"])))
            unique = {}
            for origin, code in versions:
                tree = ast.parse(code)
                for node in ast.walk(tree):
                    if (isinstance(node, ast.FunctionDef) and node.body
                            and isinstance(node.body[0], ast.Expr)
                            and isinstance(node.body[0].value, ast.Constant)
                            and isinstance(node.body[0].value.value, str)):
                        node.body.pop(0)
                compact = ast.unparse(tree)
                if compact in unique:
                    continue
                unique[compact] = origin
            options = sorted(unique, key=lambda x:(len(x), digest(x)))
            for i, code in enumerate(options):
                candidates.append({"id": c["id"], "variant": str(i), "code": code})
                alternatives[c["id"], str(i)] = (unique[code], code)
        checks = batch_grade(panel, candidates)
        write(OUTPUT / "compact-label-grades.json", checks)
        chosen = {}
        for r in checks:
            if r["passed"] == r["total"]:
                label = alternatives[r["id"], r["variant"]]
                if r["id"] not in chosen or len(label[1]) < len(chosen[r["id"]][1]):
                    chosen[r["id"]] = label
    train, preserve = [], []
    for case in panel:
        uid = case["id"]
        complete = grades[uid]["passed"] == grades[uid]["total"]
        if not complete and not completion and not semantic_failure(grades[uid]):
            continue
        if not complete and completion and uid not in chosen:
            continue
        code = (extract_function(students[uid].get("code") or students[uid].get("text") or "", case["entry_point"])
                if complete else extract_function(teachers[uid].get("code", ""), case["entry_point"])
                if uid in valid else case["reference"])
        source = "student" if complete else "teacher" if uid in valid else "validated-public-reference"
        if not complete and completion:
            source, code = chosen[uid]
        record = {**row_for(case), "instance_id": uid, "objective": "sft_function", "label_source": source}
        record["messages"] = [*record["messages"], {"role": "assistant", "content": code}]
        (preserve if complete else train).append(record)
    write_jsonl(DATA / "train.jsonl", train[:32])
    write_jsonl(DATA / "preserve.jsonl", preserve[:12])
    print("selected corrections", len(train), "teacher valid", len(valid), "preserve", len(preserve))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("calibrate", "expand", "grade", "teacher-pilot", "teacher", "export"))
    parser.add_argument("--file", type=Path)
    parser.add_argument("--completion", action="store_true")
    args = parser.parse_args()
    if args.stage == "calibrate":
        calibrate()
    elif args.stage == "expand":
        expand_tests()
    elif args.stage == "grade":
        evaluate(args.file)
    elif args.stage in {"teacher", "teacher-pilot"}:
        produce(pilot=args.stage == "teacher-pilot", completion=args.completion)
    else:
        export(completion=args.completion)
