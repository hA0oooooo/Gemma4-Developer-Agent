"""Grade one SWE-Gym patch with the original tests in a fresh, offline container.

Use --control clean and --control gold first to calibrate the pinned environment.
Only the evaluator receives the task record with the original test patch and IDs.
"""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import time
from uuid import uuid4


# Loaded by pytest inside the container. Use native node IDs even for parameterized tests.
PYTEST_HOOK = """
import json
import pytest
events = {}

def pytest_collection_finish(session):
    if session.config.option.collectonly:
        print('SWE_GYM_COLLECTED=' + json.dumps([item.nodeid for item in session.items]))

@pytest.hookimpl
def pytest_runtest_logreport(report):
    events.setdefault(report.nodeid, {})[report.when] = "skipped" if hasattr(report, "wasxfail") else report.outcome
@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    print('SWE_GYM_TEST_EVENTS=' + json.dumps(events))
"""
PREFIX = "SWE_GYM_TEST_EVENTS="


def apply_patch(work, patch):
    return subprocess.run(["git", "apply", "--no-index", "--whitespace=nowarn", "-"],
                          cwd=work, input=patch, capture_output=True, text=True)


def build_hydra_parsers(work):
    # The original git commits vendor ANTLR but omit their generated Python parsers.
    grammar = work / "hydra/grammar"
    generator = work / "build_helpers/bin/antlr-4.8-complete.jar"
    for name in ("OverrideLexer.g4", "OverrideParser.g4"):
        subprocess.run(["java", "-jar", str(generator), "-Dlanguage=Python3",
                        "-o", str(grammar / "gen"), "-Xexact-output-dir", "-visitor",
                        str(grammar / name)], cwd=work, check=True, timeout=60,
                       capture_output=True, text=True)


def grade(args, row):
    image_id = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", args.image], text=True).strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise ValueError("expected local Docker image ID")
    code = row["patch"] if args.control == "gold" else ""
    if args.patch:
        code = args.patch.read_text()
    start = time.monotonic()
    result = {"instance_id": row["instance_id"], "base_commit": row["base_commit"],
              "image": image_id, "archive_sha256": args.archive_sha256,
              "control": args.control, "patch_sha256": sha256(code.encode()).hexdigest(),
              "test_patch_sha256": sha256(row["test_patch"].encode()).hexdigest()}
    f2p, p2p = row["FAIL_TO_PASS"], row["PASS_TO_PASS"]
    required = list(dict.fromkeys(f2p + p2p))
    if not f2p or not p2p or set(f2p) & set(p2p):
        raise ValueError("invalid test identity sets")
    if sha256(args.archive.read_bytes()).hexdigest() != args.archive_sha256:
        raise ValueError("source archive hash mismatch")
    # Home is shared with the local Docker VM on macOS. OS-level temp may be outside it.
    with tempfile.TemporaryDirectory(prefix=".swegym-grade-", dir=Path.home()) as tmp:
        root = Path(tmp)
        with tarfile.open(args.archive) as tar:
            tar.extractall(root, filter="data")
        dirs = list(root.iterdir())
        if len(dirs) != 1 or dirs[0].name != f"{row['repo'].split('/')[-1]}-{row['base_commit']}":
            raise ValueError("unexpected archive root for pinned commit")
        work = dirs[0]
        if row["repo"] == "facebookresearch/hydra":
            build_hydra_parsers(work)
        if code:
            # Candidate edits are confined to the package under test on this pilot panel.
            package = {"pydantic/pydantic": "pydantic", "facebookresearch/hydra": "hydra"}[row["repo"]]
            names = subprocess.run(["git", "apply", "--numstat", "-z", "-"], cwd=work,
                                   input=code, text=True, capture_output=True)
            paths = [line.split("\t", 2)[-1] for line in names.stdout.split("\0") if line]
            if names.returncode or not paths or any(not p.startswith(package + "/") or
                    not p.endswith(".py") or "test" in Path(p).parts or "tests" in Path(p).parts or
                    Path(p).name in {"conftest.py", "sitecustomize.py", "usercustomize.py"} for p in paths):
                return dict(result, status="patch_scope_review", seconds=time.monotonic()-start)
            applied = apply_patch(work, code)
            if applied.returncode:
                return dict(result, status="patch_apply_failed", detail=applied.stderr[-700:], seconds=time.monotonic()-start)
        test_patch = apply_patch(work, row["test_patch"])
        if test_patch.returncode:
            return dict(result, status="test_patch_failed", detail=test_patch.stderr[-700:], seconds=time.monotonic()-start)

        plugin = root / "judge"
        plugin.mkdir()
        (plugin / "swe_cases.py").write_text(PYTEST_HOOK)
        name = f"swe-gym-grade-{uuid4().hex[:12]}"
        command = ["docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256",
                   "--memory", "2g", "--cpus", "2", "--tmpfs", "/tmp:rw,size=256m",
                   "-v", f"{work}:/workspace:ro", "-v", f"{plugin}:/judge:ro", "-w", "/workspace",
                   "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTHONPATH=/judge:/workspace",
                   image_id, "python", "-m", "pytest", "-o", "addopts=", "-p", "no:cacheprovider",
                   "-p", "swe_cases", "-q", "--tb=short"]
        if row["repo"] == "facebookresearch/hydra":
            command += ["-p", "hydra.extra.pytest_plugin"]
        aliases = {}
        truncated = [node for node in required if "[" in node and not node.endswith("]")]
        if args.patch and truncated:
            if args.calibration is None:
                raise ValueError("A gold-control receipt is required to freeze truncated test IDs")
            gold = json.loads(args.calibration.read_text())
            bound = ("instance_id", "base_commit", "image", "archive_sha256", "test_patch_sha256")
            if gold["status"] != "resolved" or gold["control"] != "gold" or any(
                    gold[key] != result[key] for key in bound):
                raise ValueError("The gold-control receipt does not match this grading environment")
            aliases = gold["upstream_test_id_aliases"]

        try:
            if truncated and not args.patch:
                paths = sorted({node.split("::", 1)[0] for node in required})
                collection = subprocess.run(command + ["--collect-only", *paths],
                                            capture_output=True, text=True, timeout=args.timeout)
                marker = "SWE_GYM_COLLECTED="
                node_lists = [json.loads(line.split(marker, 1)[1]) for line in collection.stdout.splitlines()
                              if marker in line]
                if collection.returncode or len(node_lists) != 1:
                    return dict(result, status="incomplete_collection",
                                detail=collection.stdout[:1600] + collection.stderr[-1400:])
                for node in truncated:
                    matches = [candidate for candidate in node_lists[0] if candidate.startswith(node + " ")]
                    if not matches or (node in f2p and len(matches) != 1):
                        return dict(result, status="ambiguous_test_id", test_id=node, matches=matches)
                    # For truncated regression IDs, require every matching parameterization to pass.
                    aliases[node] = matches
            selected_f2p = {name for node in f2p for name in aliases.get(node, [node])}
            selected_p2p = {name for node in p2p for name in aliases.get(node, [node])}
            if selected_f2p & selected_p2p:
                return dict(result, status="ambiguous_test_id", aliases=aliases)
            selected = sorted(selected_f2p | selected_p2p)
            run = subprocess.run(command + selected, capture_output=True, text=True, timeout=args.timeout)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            return dict(result, status="timeout", seconds=time.monotonic()-start)
        if aliases:
            result["upstream_test_id_aliases"] = aliases
        # Pytest progress dots can precede the hook marker on the same line.
        reports = [line.split(PREFIX, 1)[1] for line in run.stdout.splitlines() if PREFIX in line]
        events = json.loads(reports[0]) if len(reports) == 1 else {}
        outcomes = defaultdict(list)
        for node in required:
            phases = [events.get(name, {}) for name in aliases.get(node, [node])]
            if any("failed" in p.values() and p.get("call") != "failed" for p in phases):
                status = "error"
            elif any(p.get("call") == "failed" for p in phases):
                status = "failed"
            elif any("skipped" in p.values() for p in phases):
                status = "skipped"
            elif all(all(p.get(k) == "passed" for k in ("setup", "call", "teardown")) for p in phases):
                status = "passed"
            else:
                status = "missing"
            outcomes[status].append(node)
        passed = set(outcomes["passed"])
        if run.returncode == 0 and passed == set(required):
            status = "resolved"
        elif run.returncode == 1 and len(outcomes["failed"]) + len(passed) == len(required):
            status = "tests_failed"
        else:
            status = "incomplete_verification"
        result.update(status=status, exit_code=run.returncode, f2p_passed=len(set(f2p) & passed),
                      f2p_total=len(f2p), p2p_passed=len(set(p2p) & passed), p2p_total=len(p2p),
                      outcomes=dict(outcomes), seconds=round(time.monotonic()-start, 3))
        if status == "incomplete_verification":
            human_output = "\n".join(line for line in run.stdout.splitlines() if PREFIX not in line)
            result["detail"] = human_output[:2200] + "\n" + run.stderr[-1400:]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grader", type=Path, required=True)
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--image", required=True, help="Locally prepared Python + pytest + dependencies image")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--calibration", type=Path, help="Gold-control receipt for truncated pytest IDs")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--control", choices=["clean", "gold"])
    group.add_argument("--patch", type=Path)
    args = parser.parse_args()
    rows = [json.loads(s) for s in args.grader.read_text().splitlines()]
    selected = [r for r in rows if r["instance_id"] == args.instance_id]
    if len(selected) != 1:
        parser.error("expected exactly one requested grading record")
    print(json.dumps(grade(args, selected[0]), ensure_ascii=False))


if __name__ == "__main__":
    main()
