"""Source-only intake for the fixed ordinary-function release panel.

The intake never executes a dataset patch or imports its source. A separate
human-reviewed contract and red/green/compatibility replay is required before
a prompt becomes eligible.
"""
import argparse
import ast
import hashlib
import json
import io
import shutil
import textwrap
import tokenize
import subprocess
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from scaling_local_edits import checked, source_function, prompt
from grade import PYTEST_HOOK, PREFIX

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset/release"
CACHE = ROOT / "cache/release"
OUTPUT = ROOT / "output/posttraining/release"
LICENSES = {
    "arrow-py/arrow": "Apache-2.0",
    "gweis/isodate": "BSD-3-Clause",
    "life4/textdistance": "MIT",
    "marshmallow-code/marshmallow": "MIT",
    "prettytable/prettytable": "BSD-3-Clause",
    "borntyping/python-colorlog": "MIT",
    "luozhouyang/python-string-similarity": "MIT",
    "mahmoud/boltons": "BSD-3-Clause",
    "mozillazg/python-pinyin": "MIT",
    "pydata/patsy": "BSD-2-Clause (bundled components include PSF license)",
    "termcolor/termcolor": "MIT",
    "un33k/python-slugify": "MIT",
    "vi3k6i5/flashtext": "MIT",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def archive(row):
    name = row["repo"].replace("/", "-") + "-" + row["base_ref"] + ".tar.gz"
    existing = [ROOT / "cache/semantic-repair" / name, ROOT / "dataset/scaling-local-edits" / name]
    cached = CACHE / name
    for path in (*existing, cached):
        if path.is_file():
            return path
    CACHE.mkdir(parents=True, exist_ok=True)
    with urlopen(f"https://codeload.github.com/{row['repo']}/tar.gz/{row['base_ref']}", timeout=45) as response:
        content = response.read()
    cached.write_bytes(content)
    return cached


def intake(row, repo_archive, revision):
    result = {**row, "status": "rejected"}
    try:
        query = urlencode({"dataset": "SWE-bench/SWE-smith", "config": "default", "split": "train",
                           "where": f"\"instance_id\"='{row['instance_id']}'", "length": 1})
        with urlopen("https://datasets-server.huggingface.co/filter?" + query, timeout=35) as response:
            if response.headers.get("x-revision") != revision:
                raise ValueError("dataset revision differs")
            entry, = json.load(response)["rows"]
        source = entry["row"]
        if (entry["truncated_cells"] or source["instance_id"] != row["instance_id"]
                or sha(source["patch"].encode()) != row["mutation_sha256"]
                or sha(source["problem_statement"].encode()) != row["issue_sha256"]):
            raise ValueError("source identity differs")
        if [line for line in source["patch"].splitlines() if line.startswith("diff --git ")] != [
                f"diff --git a/{row['path']} b/{row['path']}"]:
            raise ValueError("not a one-file mutation")
        with tarfile.open(repo_archive) as stream:
            member, = [m for m in stream.getmembers() if m.isfile() and
                       m.name.split("/", 1)[-1] == row["path"]]
            raw = stream.extractfile(member).read()
            license_file, = [m for m in stream.getmembers() if m.isfile() and
                             len(m.name.split("/")) == 2 and Path(m.name).name.upper().startswith(("LICENSE", "COPYING"))]
            license_text = stream.extractfile(license_file).read()
        reference, before, after, indent = source_function(raw.decode(), row["symbol"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / row["path"]
            path.parent.mkdir(parents=True)
            path.write_bytes(raw)
            patch = root / "source.diff"
            patch.write_text(source["patch"])
            subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "apply", "--check", str(patch)], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "apply", str(patch)], cwd=root, check=True, capture_output=True)
            defect, b, a, i = source_function(path.read_text(), row["symbol"])
        if (before, after, indent) != (b, a, i) or defect == reference:
            raise ValueError("edit is outside function or empty")
        return {**row, "status": "source-fixed-needs-review",
                "license_declared": LICENSES[row["repo"]], "license_text_sha256": sha(license_text),
                "source_archive": str(repo_archive.relative_to(ROOT)), "source_archive_sha256": sha(repo_archive.read_bytes()),
                "source_file_sha256": sha(raw), "reference": reference, "bug": defect,
                "tests": {"FAIL_TO_PASS": source["FAIL_TO_PASS"], "PASS_TO_PASS": source["PASS_TO_PASS"]}}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        result["reason"] = f"{type(error).__name__}: {str(error)[:180]}"
    return result


def fetch():
    manifest = DATA / "training-first64.json"
    nomination = json.loads(manifest.read_text())
    rows = nomination["cases"]
    if len(rows) != 64 or len({(r["repo"], r["path"], r["symbol"]) for r in rows}) != 64:
        raise ValueError("fixed intake must contain 64 unique parents")
    archives = {key: archive(next(row for row in rows if (row["repo"], row["base_ref"]) == key))
                for key in sorted({(r["repo"], r["base_ref"]) for r in rows})}
    with ThreadPoolExecutor(max_workers=6) as pool:
        result = list(pool.map(lambda row: intake(row, archives[(row["repo"], row["base_ref"])],
                                                  nomination["revision"]), rows))
    (DATA / "training-first64-source.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"nominated": len(rows), "source_fixed": sum(r["status"] == "source-fixed-needs-review" for r in result)}))


IMAGE = "sha256:85bfff9841250908fde3ef9c8e5df887fd90d2343768adb7294e8bec230f57e0"
DEPS = {
    "arrow-py/arrow": "cache/edit-recovery/training-deps/arrow-py__arrow-1077",
    "marshmallow-code/marshmallow": "cache/edit-recovery/training-deps/marshmallow-code__marshmallow-1238",
    "life4/textdistance": "dataset/scaling-local-edits/textdistance-dependencies",
    "gweis/isodate": "cache/edit-recovery/training-deps/arrow-py__arrow-1077",
    "prettytable/prettytable": "cache/edit-recovery/real-training/dependencies/mpmath_992",
    "borntyping/python-colorlog": "cache/release/empty-deps",
    "luozhouyang/python-string-similarity": "cache/release/empty-deps",
    "mahmoud/boltons": "cache/release/empty-deps",
    "mozillazg/python-pinyin": "cache/release/empty-deps",
    "pydata/patsy": "cache/edit-recovery/real-training/dependencies/pyfar_776",
    "termcolor/termcolor": "cache/release/empty-deps",
    "un33k/python-slugify": "cache/release/slugify-deps",
    "vi3k6i5/flashtext": "cache/release/empty-deps",
}


def select_tests(row):
    fails = sorted(set(row["tests"]["FAIL_TO_PASS"]), key=lambda x: sha(x.encode()))
    passes = sorted(set(row["tests"]["PASS_TO_PASS"]), key=lambda x: sha(x.encode()))
    if not fails or not passes or set(fails) & set(passes) or len(fails) > 80:
        raise ValueError("incomplete or unbounded native test set")
    # Separate one held-out native behavior from the visible defect contract.
    # When only one target test exists, use a related already-passing check.
    same_module = [n for n in passes if n.split("::")[0] == fails[0].split("::")[0]]
    if len(fails) > 1:
        boundary = fails[-1]
        defect_boundary = "failed"
        repair = fails[:-1]
    elif same_module:
        boundary = same_module[0]
        defect_boundary = "passed"
        repair = fails
    else:
        raise ValueError("no related native boundary")
    return {"target": repair, "compatibility": [n for n in passes if n != boundary][:12],
            "boundary": [boundary], "defect_boundary": defect_boundary}


def replay(row, code, failure_types=False):
    with tempfile.TemporaryDirectory(prefix=".gemma-release-", dir=Path.home()) as directory:
        tmp = Path(directory)
        src, judge = tmp / "source", tmp / "judge"
        src.mkdir()
        judge.mkdir()
        archive_path = ROOT / row["source_archive"]
        if sha(archive_path.read_bytes()) != row["source_archive_sha256"]:
            raise ValueError("source archive identity differs")
        with tarfile.open(archive_path) as bundle:
            bundle.extractall(src, filter="data")
        root, = src.iterdir()
        file = root / row["path"]
        if sha(file.read_bytes()) != row["source_file_sha256"]:
            raise ValueError("source file identity differs")
        reference, before, after, indent = source_function(file.read_text(), row["symbol"])
        if reference != row["reference"]:
            raise ValueError("reference identity differs")
        file.write_text(before + textwrap.indent(code.rstrip(), indent) + "\n" + after)
        if row["repo"] == "gweis/isodate":
            shutil.copyfile(ROOT / "dataset/scaling-local-edits/isodate-version.py", root / "src/isodate/version.py")
        hook = PYTEST_HOOK
        if failure_types:
            hook += """
@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.failed and call.excinfo is not None:
        events.setdefault(item.nodeid, {})["failure_type"] = call.excinfo.type.__name__
"""
        (judge / "release_cases.py").write_text(hook)
        deps = ROOT / DEPS[row["repo"]]
        selected = row["grader_tests"]
        tests = selected["target"] + selected["compatibility"] + selected["boundary"]
        command = ["docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none",
                   "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "--user", "65534:65534", "--cpus", "1", "--memory", "1g", "--pids-limit", "100",
                   "--tmpfs", "/tmp:rw,nosuid,size=64m,mode=1777", "-v", f"{root}:/src:ro",
                   "-v", f"{judge}:/judge:ro", "-v", f"{deps}:/dep:ro", "-w", "/src",
                   "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
                   "-e", "HYPOTHESIS_STORAGE_DIRECTORY=/tmp/hypothesis", "-e", "HOME=/tmp",
                   "-e", "PYTHONPATH=/judge:/src/src:/src:/dep", IMAGE, "timeout", "100s",
                   "python", "-m", "pytest", "-q", "-c", "/dev/null", "--rootdir=/src", "-p", "no:cacheprovider",
                   "-p", "release_cases", *tests]
        run = subprocess.run(command, capture_output=True, text=True, timeout=135)
        markers = [line.split(PREFIX, 1)[1] for line in run.stdout.splitlines() if PREFIX in line]
        events = json.loads(markers[0]) if len(markers) == 1 else {}
        states = {}
        for name, result in events.items():
            if all(result.get(phase) == "passed" for phase in ("setup", "call", "teardown")):
                states[name] = "passed"
            elif result.get("setup") == "passed" and result.get("call") == "failed":
                states[name] = "failed"
            else:
                states[name] = "other"
        receipt = {"rc": run.returncode, "states": states,
                   "diagnostic": (run.stdout + run.stderr)[-800:] if not states or run.returncode not in (0, 1) else ""}
        if failure_types:
            receipt["failure_types"] = {name: events[name].get("failure_type")
                                        for name, state in states.items() if state == "failed"}
        return receipt


def exact(row, receipt, defect=False):
    groups = row["grader_tests"]
    expected = {n: "failed" if defect else "passed" for n in groups["target"]}
    expected.update({n: "passed" for n in groups["compatibility"]})
    expected.update({n: groups["defect_boundary"] if defect else "passed" for n in groups["boundary"]})
    return receipt["states"] == expected and receipt["rc"] == int(defect)


def qualify_one(row, review):
    result = {"instance_id": row["instance_id"], "repo": row["repo"], "symbol": row["symbol"]}
    if row["status"] != "source-fixed-needs-review" or review is None:
        return {**result, "status": "rejected", "reason": row.get("reason", "not in explicit ordinary-function review")}, None
    try:
        row = {**row, **review, "grader_tests": select_tests(row)}
        fn = checked(row["reference"], row["reference"], set(row["globals_allowed"]))
        row["entry_point"] = fn.name
        ref = replay(row, row["reference"])
        bad = replay(row, row["bug"])
        result.update(reference=ref, defect=bad, grader_tests=row["grader_tests"])
        if not exact(row, ref) or not exact(row, bad, defect=True):
            return {**result, "status": "replay-mismatch"}, None
        result["status"] = "qualified"
        return result, row
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as error:
        return {**result, "status": "rejected", "reason": f"{type(error).__name__}: {str(error)[:160]}"}, None


def qualify():
    rows = json.loads((DATA / "training-first64-source.json").read_text())
    reviews = {r["instance_id"]: r for r in json.loads((DATA / "training-first64-reviewed.json").read_text())}
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda row: qualify_one(row, reviews.get(row["instance_id"])), rows))
    ok = [row for _, row in results if row]
    (OUTPUT / "first64-calibration.json").write_text(json.dumps([r for r, _ in results], indent=2) + "\n")
    (DATA / "training-first64-qualified.json").write_text(json.dumps(ok, ensure_ascii=False, indent=2) + "\n")
    prompts = []
    for row in ok:
        # Remove generated mutation comments while preserving the code and original signature.
        tokens = tokenize.generate_tokens(io.StringIO(row["bug"]).readline)
        visible = tokenize.untokenize([t for t in tokens if t.type != tokenize.COMMENT])
        item = {"instance_id": row["entry_point"], "entry_point": row["entry_point"],
                "source_task": row["instance_id"], "source": "benchmark-functional-repair",
                "benchmark": "SWE-smith-local-edit", "review": "ordinary-functional", "split": "train",
                "messages": [{"role": "user", "content": prompt({**row, "bug": visible})}]}
        prompts.append(item)
    (DATA / "first64-prompts.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in prompts))
    print(json.dumps({"nominated": len(rows), "qualified": len(ok), "prompt_count": len(prompts)}))



def visible_caller(row):
    """Return an unambiguous direct call in the fixed production source, if present."""
    with tarfile.open(ROOT / row["source_archive"]) as bundle:
        member, = [m for m in bundle.getmembers() if m.isfile()
                   and m.name.split("/", 1)[-1] == row["path"]]
        raw = bundle.extractfile(member).read()
    if sha(raw) != row["source_file_sha256"]:
        raise ValueError("caller source identity differs")
    source = raw.decode()
    tree = ast.parse(source)
    parts = row["symbol"].split(".")
    owner = parts[0] if len(parts) == 2 else None
    target = parts[-1]
    functions = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            functions.append((None, node))
        elif isinstance(node, ast.ClassDef):
            functions.extend((node.name, child) for child in node.body if isinstance(child, ast.FunctionDef))
    calls = []
    for cls, function in functions:
        if cls == owner and function.name == target:
            continue
        for call in ast.walk(function):
            if not isinstance(call, ast.Call):
                continue
            direct = (owner is None and isinstance(call.func, ast.Name) and call.func.id == target)
            method = (owner is not None and cls == owner and isinstance(call.func, ast.Attribute)
                      and call.func.attr == target and isinstance(call.func.value, ast.Name)
                      and call.func.value.id in {"self", "cls"})
            constructor = (target == "__init__" and owner is not None and isinstance(call.func, ast.Name)
                           and call.func.id == owner)
            if direct or method or constructor:
                expression = ast.get_source_segment(source, call)
                if expression and len(expression) <= 300:
                    calls.append((call.lineno, call.col_offset, f"{cls}.{function.name}" if cls else function.name,
                                  expression))
    if not calls:
        return None
    _, _, caller, expression = min(calls)
    return {"path": row["path"], "caller": caller, "call": expression}


def render_hard_prompt(row):
    tokens = tokenize.generate_tokens(io.StringIO(row["bug"]).readline)
    visible = tokenize.untokenize([t for t in tokens if t.type != tokenize.COMMENT])
    context = visible_caller(row)
    content = prompt({**row, "bug": visible})
    if context:
        content = ("Existing production caller context (for orientation only):\n"
                   + context["path"] + " / " + context["caller" ] + "\n"
                   + context["call" ] + "\n\n" + content)
    item = {"instance_id": row["entry_point"], "entry_point": row["entry_point"],
            "source_task": row["instance_id"], "source": "benchmark-functional-repair",
            "benchmark": "SWE-smith-local-edit", "review": "ordinary-functional", "split": "train",
            "messages": [{"role": "user", "content": content}]}
    return item, context


def classify(row, receipt):
    groups = row["grader_tests"]
    expected = set(groups["target"] + groups["compatibility"] + groups["boundary"])
    states = receipt["states"]
    if set(states) != expected or not set(states.values()) <= {"passed", "failed"}:
        return "incomplete_replay"
    if receipt["rc"] == 0 and exact(row, receipt):
        return "correct"
    failed = {name for name, state in states.items() if state == "failed"}
    failure_types = receipt.get("failure_types", {})
    if (receipt["rc"] == 1 and failed and set(failure_types) == failed
            and set(failure_types.values()) <= {"AssertionError", "Failed"}):
        return "behavior_error"
    if receipt["rc"] == 1 and failed:
        return "runtime_error"
    return "incomplete_replay"


def grade_first_answers(args):
    rows = json.loads(args.qualified.read_text())
    prompts = [json.loads(line) for line in args.prompts.read_text().splitlines()]
    answers = [json.loads(line) for line in args.answers.read_text().splitlines()]
    cases = {r["instance_id"]: r for r in rows}
    inputs = {r["source_task"]: r for r in prompts}
    chosen = [r for r in answers if r["arm"] == args.arm]
    observed = {r["source_task"]: r for r in chosen}
    if (len(cases) != len(rows) or len(inputs) != len(prompts)
            or len(observed) != len(chosen) or set(cases) != set(inputs)
            or set(observed) != set(cases)):
        raise ValueError("reply, prompt and qualified identities must match exactly")
    def grade(key):
        row, reply = cases[key], observed[key]
        result = {"instance_id": key, "repo": row["repo"], "symbol": row["symbol"],
                  "arm": args.arm, "finish_reason": reply.get("finish_reason"),
                  "seconds": reply.get("seconds"), "tokens": reply.get("tokens"),
                  "input_sha256": sha(json.dumps(inputs[key], sort_keys=True).encode())}
        code = reply.get("code")
        if not isinstance(code, str) or not code:
            return {**result, "status": "extraction_failure"}
        result["code_sha256"] = sha(code.encode())
        try:
            checked(code, row["reference"], set(row["globals_allowed"]))
        except (ValueError, SyntaxError) as error:
            return {**result, "status": "scope_or_syntax_failure", "reason": str(error)[:160]}
        try:
            receipt = replay(row, code, failure_types=True)
            return {**result, "status": classify(row, receipt), "replay": receipt}
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return {**result, "status": "incomplete_replay", "reason": str(error)[:160]}
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(grade, inputs))
    args.destination.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    from collections import Counter
    print(json.dumps({"total": len(results), "classification": dict(Counter(r["status"] for r in results))}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["fetch", "qualify", "grade"])
    parser.add_argument("--qualified", type=Path)
    parser.add_argument("--prompts", type=Path)
    parser.add_argument("--answers", type=Path)
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--arm", choices=["base", "adapter"], default="base")
    args = parser.parse_args()
    if args.stage == "grade":
        if not all((args.qualified, args.prompts, args.answers, args.destination)):
            parser.error("grade requires --qualified, --prompts, --answers and --destination")
        grade_first_answers(args)
    else:
        {"fetch": fetch, "qualify": qualify}[args.stage]()
