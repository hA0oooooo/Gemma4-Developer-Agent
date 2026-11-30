"""Replay and grade fixed, reviewed ordinary function edits from the scaling pilot."""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import string
import subprocess
import tarfile
import tempfile
import textwrap
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode
from urllib.request import urlopen
import xml.etree.ElementTree as ET

from functional_repair import SAFE, METHODS, code_text, write_jsonl

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset/scaling-local-edits"
OUTPUT = ROOT / "output/posttraining/scaling-local-edits"
TASKS = ROOT / "dataset/edit-recovery/scaling-tasks.jsonl"
CALIBRATION = ROOT / "output/posttraining/edit-recovery/scaling-calibration.json"
CACHE = ROOT / "cache/edit-recovery"

# This fixed table is the reviewed task boundary. Contracts describe public
# functional behavior without disclosing a mutation instruction or a grader test.
REVIEWED = {
    ("gweis/isodate", "tz_isoformat"): (
        "Format the UTC offset of a datetime. Return an empty string for an absent or undefined "
        "offset, Z for UTC, and a signed hour offset for %h, %z and %Z (HH, HHMM and HH:MM). "
        "Reject unknown formats and offsets exceeding 99 hours. ZERO is the zero timedelta.",
        {"ZERO", "datetime"}),
    ("gweis/isodate", "Duration.__sub__"): (
        "Subtract Duration objects componentwise (years, months and timedelta), or subtract a "
        "timedelta while preserving years and months. Return a new duration; unsupported operand "
        "types should follow Python's NotImplemented convention. Duration and timedelta are available.",
        {"Duration", "timedelta", "NotImplemented"}),
    ("gweis/isodate", "Duration.__rsub__"): (
        "Subtract this duration from a date, datetime or timedelta. Reject fractional years or months "
        "for calendar dates, carry month overflow across years and clamp the day to the target month. "
        "Then subtract self.tdelta. fquotmod(month, 1, 13) converts an out-of-range month to (year carry, month); "
        "max_days_in_month(year, month) returns the last valid day.",
        {"Duration", "timedelta", "date", "datetime", "fquotmod", "max_days_in_month", "NotImplemented"}),
    ("gweis/isodate", "Duration.totimedelta"): (
        "Convert a calendar duration to a timedelta relative to exactly one supplied start or end "
        "date; reject neither or both dates. For a start, measure from start to start plus duration. "
        "For an end, measure from end minus duration to end.", {"date", "datetime", "timedelta"}),
    ("gweis/isodate", "Duration.__str__"): (
        "Create a comma-separated readable duration, with nonzero years and months followed by "
        "the string representation of self.tdelta. Use the library's singular month form when months "
        "does not exceed one.", set()),
    ("gweis/isodate", "duration_isoformat"): (
        "Format a duration using the existing strftime(tduration, format) helper. For a negative "
        "timedelta or a Duration with a negative years, months or timedelta component, put a minus "
        "sign before the formatted text.", {"Duration", "timedelta", "strftime", "Union", "time", "date", "D_DEFAULT"}),
    ("vi3k6i5/flashtext", "KeywordProcessor._levenshtein_rec"): (
        "Carry a dynamic-programming Levenshtein row through the given keyword trie. A row contains "
        "costs for each prefix of word. Compute insertion, deletion and replacement costs, and yield "
        "(node, cost, depth) for a terminal or word-boundary node within max_cost; otherwise recurse "
        "into feasible child nodes. self._keyword marks the terminal and self._white_space_chars contains "
        "word-boundary characters.", set()),
    ("vi3k6i5/flashtext", "KeywordProcessor.__getitem__"): (
        "Find a whole keyword in the in-memory keyword trie and return its mapped clean name or None. "
        "Respect case_sensitive. self.keyword_trie_dict is a nested character dictionary and "
        "self._keyword marks the terminal value.", set()),
    ("vi3k6i5/flashtext", "KeywordProcessor.__len__"): (
        "Return the number of distinct stored keywords, tracked by self._terms_in_trie.", set()),
    ("vi3k6i5/flashtext", "KeywordProcessor.__contains__"): (
        "Decide whether a whole keyword exists in the nested character trie, respecting case_sensitive. "
        "A prefix is not itself a member unless it has the self._keyword terminal marker.", set()),
    ("vi3k6i5/flashtext", "KeywordProcessor.get_keyword"): (
        "Return a stored whole keyword's mapped clean name or None, with the same semantics as "
        "indexing the keyword processor.", set()),
    ("vi3k6i5/flashtext", "KeywordProcessor.remove_keywords_from_dict"): (
        "Remove stored keywords named in each list of a mapping. Reject a mapping value that is not "
        "a list with AttributeError. self.remove_keyword removes one named keyword.", set()),
    ("vi3k6i5/flashtext", "KeywordProcessor.levensthein"): (
        "Yield fuzzy trie matches within max_cost. With no start_node use self.keyword_trie_dict, "
        "initialize the empty-prefix distance row, and traverse child nodes using "
        "self._levenshtein_rec(char, node, word, rows, max_cost, depth).", set()),
    ("vi3k6i5/flashtext", "KeywordProcessor.__init__"): (
        "Initialize an empty keyword trie and zero distinct terms. Record the requested case sensitivity, "
        "the terminal key '_keyword_', whitespace boundary characters and alphanumeric-plus-underscore "
        "non-word boundaries. The standard string module is already available.", {"string"}),
    ("life4/textdistance", "Sorensen.maximum"): (
        "Return the maximum possible normalized Sorensen similarity for any argument sequences.", {"Sequence"}),
    ("life4/textdistance", "NeedlemanWunsch.distance"): (
        "Return the distance associated with the Needleman-Wunsch similarity under this class's "
        "convention: negate the global alignment score returned by self.similarity.", {"Sequence"}),
    ("life4/textdistance", "Jaccard.__init__"): (
        "Store the configured q-gram length, as-set behavior and external-library preference in "
        "the corresponding instance attributes.", set()),
    ("life4/textdistance", "JaroWinkler.__init__"): (
        "Initialize the instance's q-gram length, long-tolerance, winklerize and external-library "
        "configuration fields from the corresponding input arguments. The defaults should be "
        "long_tolerance=False, winklerize=True, qval=1, and external=True.", set()),
    ("life4/textdistance", "MLIPNS.__call__"): (
        "Compute the binary MLIPNS string similarity. Convert sequences using self._get_sequences; "
        "honor self.quick_answer when available. Use Hamming() as the mismatch-count algorithm, "
        "self.threshold as the allowed relative mismatch fraction, and self.maxmismatches as the "
        "number of mismatch steps. Handle exhausted lengths as a match.", {"Sequence", "Hamming"}),
    ("borntyping/python-colorlog", "esc"): (
        "Return the ANSI SGR sequence for integer color codes: ESC followed by '[', codes separated "
        "by semicolons, and 'm'.", set()),
    ("borntyping/python-colorlog", "parse_colors"): (
        "Translate nonempty comma-separated color names into concatenated code strings using "
        "the existing escape_codes mapping. Preserve order.", {"escape_codes"}),
    ("borntyping/python-colorlog", "ColoredFormatter._append_reset"): (
        "Return the message with the escapes['reset'] suffix if self.reset is enabled and the message "
        "does not already end with that suffix. Otherwise return the unchanged message.", {"EscapeCodes"}),
}
PURE = (SAFE - {"type"}) | {"ValueError", "TypeError", "AttributeError", "OverflowError", "NotImplemented"}
PURE_METHODS = METHODS | {"format", "is_integer", "total_seconds", "casefold", "isoformat"}
FORBIDDEN = (ast.Import, ast.ImportFrom, ast.ClassDef, ast.With, ast.AsyncWith, ast.Global,
             ast.Nonlocal, ast.AsyncFunctionDef, ast.Delete, ast.Lambda, ast.FunctionDef)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def archive_path(row):
    return DATA / f"{row['repo'].replace('/', '-')}-{row['base_ref']}.tar.gz"


def pinned_archive(row):
    path = archive_path(row)
    if not path.exists():
        with urlopen(f"https://codeload.github.com/{row['repo']}/tar.gz/{row['base_ref']}", timeout=30) as stream:
            payload = stream.read()
        if digest(payload) != row["source_archive_sha256"]:
            raise ValueError("Upstream archive changed")
        path.write_bytes(payload)
    if digest(path.read_bytes()) != row["source_archive_sha256"]:
        raise ValueError("Pinned upstream archive differs")
    return path


def source_function(source, symbol):
    node = ast.parse(source)
    for name in symbol.split("."):
        node, = [item for item in node.body if isinstance(item, (ast.FunctionDef, ast.ClassDef))
                 and item.name == name]
    if not isinstance(node, ast.FunctionDef) or node.decorator_list:
        raise ValueError("Expected one undecorated fixed function")
    lines = source.splitlines(keepends=True)
    before = "".join(lines[:node.lineno - 1])
    after = "".join(lines[node.end_lineno:])
    indent = " " * node.col_offset
    body = textwrap.dedent("".join(lines[node.lineno - 1:node.end_lineno])).rstrip()
    return body, before, after, indent


def function_node(code):
    tree = ast.parse(code)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef) or tree.body[0].decorator_list:
        raise ValueError("Expected one complete function without decorators")
    return tree.body[0]


def checked(candidate, reference, globals_allowed):
    fn = function_node(candidate)
    expected = function_node(reference)
    if fn.name != expected.name or ast.dump(fn.args) != ast.dump(expected.args):
        raise ValueError("Function name or argument signature changed")
    actual_return = ast.dump(fn.returns) if fn.returns is not None else None
    expected_return = ast.dump(expected.returns) if expected.returns is not None else None
    if actual_return != expected_return or getattr(fn, "type_params", []) != getattr(expected, "type_params", []):
        raise ValueError("Function annotation changed")
    known = ast.Module(body=expected.body, type_ignores=[])
    current = ast.Module(body=fn.body, type_ignores=[])
    known_attrs = {n.attr for n in ast.walk(known) if isinstance(n, ast.Attribute)}
    private = {ast.dump(n) for n in ast.walk(known) if isinstance(n, ast.Attribute) and n.attr.startswith("_")}
    writable = {n.attr for n in ast.walk(known) if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)}
    called_attrs = {n.func.attr for n in ast.walk(known) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    locals_used = {n.arg for n in ast.walk(fn.args) if isinstance(n, ast.arg)}
    locals_used |= {n.id for n in ast.walk(current) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    locals_used |= {n.name for n in ast.walk(current) if isinstance(n, ast.ExceptHandler) and n.name}
    allowed = PURE | globals_allowed | {fn.name} | locals_used
    for node in ast.walk(current):
        if isinstance(node, FORBIDDEN):
            raise ValueError("Operation outside fixed functional scope")
        if isinstance(node, ast.Name) and (node.id.startswith("__") or node.id not in allowed):
            raise ValueError("Unknown or special name")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_") and ast.dump(node) not in private:
                raise ValueError("Unreviewed private attribute")
            if node.attr not in known_attrs | PURE_METHODS:
                raise ValueError("Attribute outside reviewed function scope")
            if isinstance(node.ctx, ast.Store) and node.attr not in writable:
                raise ValueError("Unreviewed mutation of object attributes")
        if not isinstance(node, ast.Call):
            continue
        call = node.func
        if isinstance(call, ast.Name) and call.id in PURE | globals_allowed | {fn.name}:
            continue
        if isinstance(call, ast.Attribute) and call.attr in called_attrs | PURE_METHODS:
            if call.attr == "format":
                if not isinstance(call.value, ast.Constant) or not isinstance(call.value.value, str):
                    raise ValueError("Only fixed string formatting is permitted")
                for _, field, _, _ in string.Formatter().parse(call.value.value):
                    if field is not None and not (not field or field.isdecimal() or field.isidentifier()):
                        raise ValueError("String formatting cannot traverse object attributes")
            continue
        # MLIPNS calls a fixed, reviewed in-memory text distance implementation.
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "Hamming" and "Hamming" in globals_allowed:
            continue
        raise ValueError("Unreviewed callable")
    return fn


def isolate_source(row, folder):
    archive = pinned_archive(row)
    with tarfile.open(archive) as stream:
        stream.extractall(folder, filter="data")
    root, = [entry for entry in folder.iterdir() if entry.is_dir()]
    source = root / row["path"]
    if digest(source.read_bytes()) != row["calibration"]["before_sha256"]:
        raise ValueError("Upstream file differs from prior qualification")
    if row["repo"] == "gweis/isodate":
        generated = DATA / "isodate-version.py"
        if not generated.exists():
            env = dict(os.environ, PYTHONPATH=str(CACHE / "confirmation-deps/unyt_593"))
            script = ("from setuptools_scm import get_version; import sys;"
                      "get_version(root=sys.argv[1],write_to='src/isodate/version.py',fallback_version='0.0.0.dev0')")
            subprocess.run([str(ROOT / ".venv/bin/python"), "-c", script, str(root)], env=env,
                           check=True, capture_output=True, timeout=25)
            shutil.copyfile(root / "src/isodate/version.py", generated)
        if digest(generated.read_bytes()) != row["calibration"]["generated_version_sha256"]:
            raise ValueError("Generated package version differs")
        shutil.copyfile(generated, root / "src/isodate/version.py")
    return root


def mutate(row, root, patch):
    patch.write_text(row["upstream_to_defect_diff"])
    if digest(patch.read_bytes()) != row["mutation_sha256"]:
        raise ValueError("Frozen mutation differs")
    diff_headers = [line for line in row["upstream_to_defect_diff"].splitlines() if line.startswith("diff --git ")]
    if diff_headers != [f"diff --git a/{row['path']} b/{row['path']}"]:
        raise ValueError("Mutation must touch only the fixed production file")
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "apply", "--check", str(patch)], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "apply", str(patch)], cwd=root, check=True, capture_output=True)
    shutil.rmtree(root / ".git")
    if digest((root / row["path"]).read_bytes()) != row["calibration"]["after_sha256"]:
        raise ValueError("Defective source differs from prior qualification")


def dependency_paths():
    destination = DATA / "textdistance-dependencies"
    destination.mkdir(exist_ok=True)
    groups = {
        CACHE / "rebench-deps/python-attrs__cattrs-182": [
            "hypothesis", "hypothesis-6.130.5.dist-info", "sortedcontainers", "sortedcontainers-2.4.0.dist-info",
            "attr", "attrs", "attrs-25.3.0.dist-info", "_hypothesis_globals.py", "_hypothesis_ftz_detector.py"],
        CACHE / "real-training/dependencies/pythainlp_1056": ["numpy", "numpy-2.2.1.dist-info", "numpy.libs"],
    }
    for root, names in groups.items():
        for name in names:
            target = destination / name
            if not target.exists():
                if (root / name).is_dir():
                    shutil.copytree(root / name, target)
                else:
                    shutil.copyfile(root / name, target)
    return destination


def replay(row, root, folder, image, seconds=55):
    tests = row["grader_tests"]["FAIL_TO_PASS"] + row["grader_tests"]["PASS_TO_PASS"]
    report = folder / "report"
    report.mkdir(exist_ok=True)
    report.chmod(0o777)
    xml = report / "result.xml"
    xml.unlink(missing_ok=True)
    command = ["docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none", "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
               "--cpus", "1", "--memory", "600m", "--pids-limit", "100", "--tmpfs", "/tmp:rw,nosuid,size=64m,mode=1777",
               "-v", f"{root}:/src:ro", "-v", f"{report}:/out",
               "-w", "/src", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
               "-e", "HYPOTHESIS_STORAGE_DIRECTORY=/tmp/hypothesis",
               "-e", "PYTHONPATH=/src/src:/src:/dep"]
    if row["repo"] == "life4/textdistance":
        command += ["-v", f"{DATA / 'textdistance-dependencies'}:/dep:ro"]
    run = subprocess.run(command + [image, "timeout", f"{seconds}s", "python", "-m", "pytest", "-q",
                                   "-c", "/dev/null", "-p", "no:cacheprovider", "--junitxml=/out/result.xml",
                                   *tests], capture_output=True, text=True, timeout=seconds + 25)
    results = ET.parse(xml).findall(".//testcase") if xml.exists() else []
    names = [t.get("name") for t in results]
    states = ["error" if t.find("error") is not None else "failed" if t.find("failure") is not None else
              "skipped" if t.find("skipped") is not None else "passed" for t in results]
    return {"rc": run.returncode, "names": names, "states": states,
            "log_tail": (run.stdout + run.stderr)[-600:] if run.returncode not in (0, 1) else ""}


def states_match(row, receipt, defect=False):
    fails = row["grader_tests"]["FAIL_TO_PASS"]
    passes = row["grader_tests"]["PASS_TO_PASS"]
    return (receipt["names"] == [name.split("::")[-1] for name in fails + passes]
            and receipt["states"] == (["failed" if defect else "passed"] * len(fails) + ["passed"] * len(passes))
            and receipt["rc"] == int(defect))


def prompt(row):
    return ("Repair this single ordinary Python function according to its contract. Return only the complete "
            "function at top-level indentation, preserving its name, parameter names, order and annotations; "
            "restore any defaults specified by the contract. Existing named "
            "helpers and fields may be reused. Keep all work in the provided function; no imports, dynamic "
            "access, filesystem, network or other external actions.\n\nContract:\n" + row["contract"]
            + "\n\nDefective function:\n" + row["bug"])


def qualify_one(row, image, seconds=55):
    result = {"source_task": row["instance_id"], "repo": row["repo"], "symbol": row["symbol"]}
    try:
        with tempfile.TemporaryDirectory(dir=DATA) as directory:
            work = Path(directory)
            files = work / "source"
            files.mkdir()
            root = isolate_source(row, files)
            path = root / row["path"]
            reference, before, after, _ = source_function(path.read_text(), row["symbol"])
            checked(reference, reference, set(row["globals_allowed"]))
            result["reference"] = replay(row, root, work, image, seconds)
            mutate(row, root, work / "mutation.diff")
            defect, prefix, suffix, _ = source_function(path.read_text(), row["symbol"])
            if (prefix, suffix) != (before, after) or defect == reference:
                raise ValueError("Mutation is not confined to the reviewed function")
            if function_node(defect).name != function_node(reference).name:
                raise ValueError("Mutation changed function identity")
            result["defect"] = replay(row, root, work, image, seconds)
            result["status"] = "qualified" if states_match(row, result["reference"]) and states_match(
                row, result["defect"], defect=True) else "replay-mismatch"
            if result["status"] == "qualified":
                return result, {**row, "entry_point": function_node(reference).name,
                                "bug": defect, "reference": reference}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, ET.ParseError) as error:
        result.update(status="rejected", reason=str(error)[:450])
    return result, None


def prepare():
    DATA.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    calibration = json.loads(CALIBRATION.read_text())
    if digest(TASKS.read_bytes()) != calibration["task_bundle"]["sha256"]:
        raise ValueError("Previous task bundle differs")
    cases = {case["instance_id"]: case for case in calibration["cases"]}
    rows = []
    for row in records(TASKS):
        review = REVIEWED.get((row["repo"], row["symbol"]))
        if not review:
            continue
        case = cases[row["instance_id"]]
        if (case["status"] != "calibrated" or case["tests"] != row["grader_tests"]
                or case["mutation_sha256"] != row["mutation_sha256"]
                or case["upstream_archive_sha256"] != row["source_archive_sha256"]):
            raise ValueError("Previous per-task calibration differs")
        rows.append({**row, "calibration": case, "contract": review[0], "globals_allowed": sorted(review[1])})
    for row in rows:
        pinned_archive(row)
    dependency_paths()
    # Generate and verify package metadata serially before parallel replay.
    with tempfile.TemporaryDirectory(dir=DATA) as directory:
        isolate_source(next(row for row in rows if row["repo"] == "gweis/isodate"), Path(directory))
    image = calibration["image_sha256"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda row: qualify_one(row, image), rows))
    qualified = [row for _, row in results if row]
    (DATA / "cases.json").write_text(json.dumps(qualified, ensure_ascii=False, indent=2) + "\n")
    prompts = [{"instance_id": row["entry_point"], "entry_point": row["entry_point"],
                "source_task": row["instance_id"], "source": "benchmark-functional-repair",
                "benchmark": "SWE-smith-local-edit", "review": "ordinary-functional",
                "split": "train", "messages": [{"role": "user", "content": prompt(row)}]} for row in qualified]
    write_jsonl(DATA / "train-prompts.jsonl", prompts)
    receipt = {"scope": "fixed isolated ordinary function replacements with explicit review and upstream selected tests",
               "image_sha256": image, "task_bundle_sha256": digest(TASKS.read_bytes()), "reviewed": len(rows),
               "qualified": len(qualified), "qualification": [result for result, _ in results],
               "cases_sha256": digest((DATA / "cases.json").read_bytes()),
               "prompts_sha256": digest((DATA / "train-prompts.jsonl").read_bytes())}
    (OUTPUT / "qualification.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({k: receipt[k] for k in ("reviewed", "qualified", "cases_sha256", "prompts_sha256")}))


def grade_one(row, code, arm, image, seconds=55):
    result = {"source_task": row["instance_id"], "arm": arm, "repo": row["repo"],
              "total": sum(map(len, row["grader_tests"].values())), "passed": 0}
    try:
        code = code_text(code)
        checked(code, row["reference"], set(row["globals_allowed"]))
    except (ValueError, SyntaxError) as error:
        return {**result, "status": "invalid-code", "reason": str(error)[:250]}
    try:
        with tempfile.TemporaryDirectory(dir=DATA) as directory:
            work = Path(directory)
            files = work / "source"
            files.mkdir()
            root = isolate_source(row, files)
            mutate(row, root, work / "mutation.diff")
            path = root / row["path"]
            defect, before, after, indent = source_function(path.read_text(), row["symbol"])
            if defect != row["bug"]:
                raise ValueError("Defect code no longer matches frozen case")
            path.write_text(before + textwrap.indent(code.rstrip(), indent) + "\n" + after)
            receipt = replay(row, root, work, image, seconds)
            status = "complete" if states_match(row, receipt) else "incorrect"
            if receipt["rc"] == 124:
                status = "timeout"
            elif receipt["rc"] not in (0, 1):
                status = "grader-error"
            result.update(replay=receipt, passed=receipt["states"].count("passed"),
                          status=status)
    except (OSError, ValueError, subprocess.SubprocessError, ET.ParseError) as error:
        result.update(status="grader-error", reason=str(error)[:300])
    return result


def grade(source, destination):
    receipt = json.loads((OUTPUT / "qualification.json").read_text())
    cases_file = DATA / "cases.json"
    if digest(cases_file.read_bytes()) != receipt["cases_sha256"]:
        raise ValueError("Qualified case manifest differs")
    cases = {row["instance_id"]: row for row in json.loads(cases_file.read_text())}
    inputs = records(source)
    keys = [(row["source_task"], row.get("arm", "candidate")) for row in inputs]
    if len(set(keys)) != len(keys) or any(uid not in cases for uid, _ in keys):
        raise ValueError("Expected distinct candidates for fixed reviewed tasks")
    items = [(cases[row["source_task"]], row.get("code") or row.get("text") or "", row.get("arm", "candidate"),
              receipt["image_sha256"]) for row in inputs]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda item: grade_one(*item), items))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"graded": len(results), "complete": sum(r["status"] == "complete" for r in results)}))


def upstream_tests(row):
    query = urlencode({"dataset": "SWE-bench/SWE-smith", "config": "default", "split": "train",
                       "where": f"\"instance_id\"='{row['instance_id']}'", "length": 1})
    with urlopen("https://datasets-server.huggingface.co/filter?" + query, timeout=20) as stream:
        if stream.headers.get("x-revision") != row["dataset_revision"]:
            raise ValueError("Dataset server revision differs")
        entry, = json.load(stream)["rows"]
    source = entry["row"]
    if (entry["truncated_cells"] or source["instance_id"] != row["instance_id"]
            or digest(source["patch"].encode()) != row["mutation_sha256"]
            or digest(source["problem_statement"].encode()) != row["issue_sha256"]):
        raise ValueError("Pinned upstream test row differs")
    order = lambda name: digest(name.encode())
    fails = sorted(set(source["FAIL_TO_PASS"]), key=order)
    passes = sorted(set(source["PASS_TO_PASS"]), key=order)[:20]
    if (len(fails) != row["listed_fail_to_pass"] or len(set(source["PASS_TO_PASS"])) != row["listed_pass_to_pass"]
            or set(fails) & set(passes) or not set(row["grader_tests"]["FAIL_TO_PASS"]) <= set(fails)
            or not set(row["grader_tests"]["PASS_TO_PASS"]) <= set(passes)):
        raise ValueError("Upstream test inventory differs")
    return {"FAIL_TO_PASS": fails, "PASS_TO_PASS": passes}


def expanded_teacher():
    manifest = (DATA / "cases.json").read_bytes()
    teacher_data = (OUTPUT / "teacher.jsonl").read_bytes()
    original_data = (OUTPUT / "teacher-grades.json").read_bytes()
    qualification = json.loads((OUTPUT / "qualification.json").read_text())
    if digest(manifest) != qualification["cases_sha256"]:
        raise ValueError("Qualified case manifest differs")
    cases = {row["instance_id"]: row for row in json.loads(manifest)}
    teachers = {row["source_task"]: row for row in map(json.loads, teacher_data.splitlines())}
    original = json.loads(original_data)
    image = qualification["image_sha256"]
    selected = [cases[grade["source_task"]] for grade in original if grade["status"] == "complete"]

    def inventory(row):
        try:
            return dict(row, grader_tests=upstream_tests(row)), None
        except (OSError, ValueError, KeyError) as error:
            return None, {"source_task": row["instance_id"], "status": "inventory-unavailable",
                          "reason": str(error)[:250]}

    with ThreadPoolExecutor(max_workers=6) as pool:
        expanded = list(pool.map(inventory, selected))

    def validate(item):
        row, unavailable = item
        if unavailable:
            return unavailable
        baseline, _ = qualify_one(row, image, 25)
        result = {"source_task": row["instance_id"], "repo": row["repo"],
                  "expanded_tests": row["grader_tests"], "baseline": baseline}
        if baseline["status"] != "qualified":
            return dict(result, status="expanded-baseline-unqualified")
        teacher = teachers[row["instance_id"]]
        graded = grade_one(row, teacher.get("code") or teacher.get("text") or "", "teacher", image, 25)
        return dict(result, teacher=graded, status=graded["status"])

    # The fixed text-distance property tests can exceed the short expanded replay
    # window; those rows retain the original verdict and any failed expansion.
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(validate, expanded))
    receipt = {"scope": "complete upstream defect test list with at most 20 SHA-ordered regressions, 25-second test limit",
               "original_teacher_grades_sha256": digest(original_data), "teacher_input_sha256": digest(teacher_data),
               "cases_sha256": digest(manifest),
               "selected": len(selected), "complete": sum(r["status"] == "complete" for r in results),
               "results": results}
    target = OUTPUT / "expanded-teacher-grades.json"
    target.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"selected": receipt["selected"], "complete": receipt["complete"], "artifact": str(target)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare")
    sub.add_parser("expand-teacher")
    command = sub.add_parser("grade")
    command.add_argument("--input", type=Path, required=True)
    command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    elif args.command == "expand-teacher":
        expanded_teacher()
    else:
        grade(args.input, args.output)
