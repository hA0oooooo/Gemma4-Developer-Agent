"""Calibrate and grade a repository-disjoint OOD-C subset in offline containers."""

import argparse
import gzip
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from uuid import uuid4

from grade import PYTEST_HOOK, PREFIX, apply_patch
from prepare_data import digest, download, write_jsonl
from nebula_entry import sha256
from prepare_repair import REPOSITORIES

LIMIT = 24
IMAGE = "gemma4-swegym:external-python312"
DEPENDENCY_CACHE = Path(__file__).resolve().parents[1] / "cache/repair-evaluation"
PERMISSIVE = {"MIT", "BSD-2-Clause", "BSD-3-Clause", "Apache-2.0", "MIT-0", "Unlicense"}
EXCLUDED = {repo.casefold() for repo in REPOSITORIES} | {
    "pydantic/pydantic", "facebookresearch/hydra", "modin-project/modin",
    "fastapi/fastapi", "encode/httpx", "psf/requests", "textualize/rich", "willmcgugan/rich",
}


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def source_archive(case, directory):
    key = case["instance_id"]
    path = directory / f"{key}.tar.gz"
    if not path.exists():
        repo, commit = case["repo"], case["base_commit"]
        url = f"https://codeload.github.com/{repo}/tar.gz/{commit}"
        data = download(url)
        path.write_bytes(data)
    return path


def source_changes(patch):
    files = re.findall(r"(?m)^diff --git a/(\S+) b/(\S+)$", patch)
    return files if len(files) == patch.count("diff --git ") else []


def implementation_paths(patch):
    pairs = source_changes(patch)
    if not pairs:
        return []
    paths = [path for _, path in pairs]
    for left, right in pairs:
        path = PurePosixPath(right)
        if left != right or path.is_absolute() or path.suffix != ".py" or any(
                value.startswith(("test", ".")) for value in path.parts) or path.name in {
                    "conftest.py", "sitecustomize.py", "usercustomize.py", "setup.py"}:
            return []
    return paths


def materialize_dependencies(names, target, work, wheel_cache=None):
    if target.exists():
        return
    pins = {}
    for name in names:
        project, version = name.split("-")[:2]
        project = project.removeprefix("oodb_")
        if project.lower() not in {"pytest", "pytest_timeout"}:
            cached = wheel_cache / name if wheel_cache else None
            pins[project.lower()] = str(cached) if cached and cached.is_file() else f"{project}=={version}"
    if pins:
        destination = work / "deps"
        command = ["uv", "pip", "install", "--target", str(destination), "--no-deps", "--only-binary", ":all:",
                   "--python-version", "3.12", "--python-platform", "x86_64-manylinux_2_36", *pins.values()]
        result = subprocess.run(command, capture_output=True, text=True, timeout=300)
        if result.returncode:
            raise ValueError("dependency install: " + result.stderr[-700:])
        destination.rename(target)
    else:
        target.mkdir()


def trial(row, archive, deps, image, patch, expected=None):
    start = time.monotonic()
    deps = deps.resolve()
    container = f"gemma4-external-{uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix=".gemma-grade-", dir=Path.home()) as temp:
        root = Path(temp)
        with tarfile.open(archive) as source:
            source.extractall(root, filter="data")
        workspace, = root.iterdir()
        if patch:
            applied = apply_patch(workspace, patch)
            if applied.returncode:
                return {"status": "patch_apply_failed", "detail": applied.stderr[-450:]}
        applied_tests = apply_patch(workspace, row["test_patch"])
        if applied_tests.returncode:
            return {"status": "test_patch_failed", "detail": applied_tests.stderr[-450:]}
        judge = root / "judge"
        judge.mkdir()
        (judge / "swe_cases.py").write_text(PYTEST_HOOK)
        repair = row["FAIL_TO_PASS"]
        selected = sorted({n.split("::", 1)[0] for n in repair}) if expected is None else sorted(
            set(repair) | set(expected))
        # pip --target directories are not site directories unless added explicitly.
        pytest_entry = ["python", "-m", "pytest"]
        if any(deps.glob("*.pth")):
            pytest_entry = ["python", "-c", "import site, sys; site.addsitedir('/case-deps'); "
                            "import pytest; raise SystemExit(pytest.main(sys.argv[1:]))"]
        pythonpath = "/judge:/workspace/src:/workspace:/case-deps"
        if (workspace / "Lib").is_dir():
            pythonpath = "/workspace/Lib:" + pythonpath
        command = ["docker", "run", "--rm", "--platform", "linux/amd64", "--name", container,
                   "--network", "none", "--read-only", "--pids-limit", "192", "--cpus", "1",
                   "--memory", "2g", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "--tmpfs", "/tmp:rw,size=128m", "-w", "/workspace",
                   "-e", f"PYTHONPATH={pythonpath}", "-e", "HOME=/tmp",
                   "-e", "PYTHONDONTWRITEBYTECODE=1",
                   "-v", f"{workspace}:/workspace:ro", "-v", f"{deps}:/case-deps:ro",
                   "-v", f"{judge}:/judge:ro", image,
                   *pytest_entry, "-o", "addopts=", "-p", "no:cacheprovider",
                   "-p", "swe_cases", "-q", "--tb=short", "--timeout=20", *selected]
        try:
            test = subprocess.run(command, text=True, capture_output=True, timeout=100)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)
            return {"status": "timeout", "seconds": time.monotonic()-start}
    markers = [x.split(PREFIX, 1)[1] for x in test.stdout.splitlines() if PREFIX in x]
    if len(markers) != 1:
        return {"status": "evaluator_error", "returncode": test.returncode,
                "detail": test.stdout[-1600:] + test.stderr[-650:],
                "seconds": time.monotonic()-start}
    events = json.loads(markers[0])
    passed = {name for name, values in events.items()
              if all(values.get(phase) == "passed" for phase in ("setup", "call", "teardown"))}
    failed = {name for name, values in events.items()
              if values.get("call") == "failed" and values.get("setup") == "passed"}
    repair_pass, repair_fail = sorted(set(repair) & passed), sorted(set(repair) & failed)
    status = "resolved" if set(repair + (expected or [])) <= passed and test.returncode in (0, 1) else "unresolved"
    return {"status": status, "repair_passed": repair_pass, "repair_failed": repair_fail,
            "passed": sorted(passed), "returncode": test.returncode,
            "detail": (test.stdout[-1600:] + test.stderr[-650:]) if not events else "",
            "seconds": time.monotonic()-start}


def calibrate(row, wheels, output, image, dependency_cache, wheel_cache):
    case = row["instance_id"]
    dependencies = dependency_cache / case
    with tempfile.TemporaryDirectory(dir=dependency_cache) as temp:
        try:
            materialize_dependencies(wheels, dependencies, Path(temp), wheel_cache)
            archive = source_archive(row, output / "sources")
            clean = trial(row, archive, dependencies, image, "")
            gold = trial(row, archive, dependencies, image, row["patch"])
            stable = sorted((set(clean.get("passed", [])) & set(gold.get("passed", []))) - set(row["FAIL_TO_PASS"]))
            regression = sorted(stable, key=lambda name: digest(name.encode()))[:12]
            eligible = bool(regression and set(clean.get("repair_failed", [])) == set(row["FAIL_TO_PASS"])
                            and gold["status"] == "resolved")
            return {"instance_id": case, "eligible": eligible, "clean": clean, "gold": gold,
                    "regression": regression, "source_sha256": digest(archive.read_bytes())}
        except (ValueError, OSError, subprocess.TimeoutExpired) as error:
            return {"instance_id": case, "eligible": False, "error": str(error)}


def fit_panel(args):
    rows = read_rows(args.ood / "tasks.jsonl")
    qualified = set((args.ood / "gradable.txt").read_text().splitlines())
    qualified.update(row["instance_id"] for row in rows if row.get("final_gold_cp313") is True)
    wheels = json.loads((args.ood / "wheels.json").read_text())
    chosen = []
    seen = set()
    for row in sorted(rows, key=lambda r: (len(wheels.get(r["repo"].split("/")[-1], [])),
                                           digest(r["instance_id"].encode()))):
        repo = row["repo"]
        if (row["instance_id"] not in qualified or repo.casefold() in EXCLUDED | seen or
                row["license"] not in PERMISSIVE or set(row.get("env_overlay", [])) - {"plugin:pytest-asyncio"} or
                not row["test_patch"] or not row["FAIL_TO_PASS"] or not implementation_paths(row["patch"])):
            continue
        if repo.split("/")[-1] not in wheels:
            continue
        seen.add(repo.casefold())
        chosen.append(row)

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "sources").mkdir(exist_ok=True)
    args.dependency_cache.mkdir(parents=True, exist_ok=True)
    image = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}}", args.image], text=True).strip()
    with ThreadPoolExecutor(max_workers=4) as pool:
        wheel_cache = args.ood.resolve() / "wheels"
        checked = list(pool.map(
            lambda row: calibrate(row, wheels[row["repo"].split("/")[-1]], args.out, image,
                                  args.dependency_cache, wheel_cache), chosen))
    write_jsonl(args.out / "calibration.jsonl", checked)
    qualified = [result for result in checked if result["eligible"]][:LIMIT]
    by_id = {r["instance_id"]: r for r in chosen}
    grader = [{**by_id[result["instance_id"]], "PASS_TO_PASS": result["regression"],
               "source_sha256": result["source_sha256"], "image_id": image} for result in qualified]
    keys = ("instance_id", "repo", "base_commit", "problem_statement")
    write_jsonl(args.out / "grader.jsonl", grader)
    write_jsonl(args.out / "solver.jsonl", ({k: row[k] for k in keys} for row in grader))
    print(json.dumps({"available": len(chosen), "calibrated": len(grader), "image_id": image}))


def export_panel(args):
    rows = read_rows(args.out / "grader.jsonl")
    if not 1 <= len(rows) <= LIMIT:
        raise ValueError("expected a nonempty calibrated panel")
    if any(not (args.dependency_cache / row["instance_id"]).is_dir() for row in rows):
        raise ValueError("Prepare dependency cache with --ood before exporting a new panel")
    image_ids = {row["image_id"] for row in rows}
    image, = image_ids
    rootfs = args.out / "rootfs.tar.gz"
    container = subprocess.check_output(["docker", "create", "--platform", "linux/amd64", image], text=True).strip()
    try:
        with subprocess.Popen(["docker", "export", container], stdout=subprocess.PIPE) as process:
            with gzip.open(rootfs, "wb", compresslevel=2) as stream:
                shutil.copyfileobj(process.stdout, stream)
            if process.wait():
                raise RuntimeError("Docker rootfs export failed")
    finally:
        subprocess.run(["docker", "rm", container], check=True, capture_output=True)

    prefix = "dataset/repair-evaluation/"

    def artifact(relative):
        return {"path": prefix + relative, "sha256": sha256(args.out / relative)}

    assets = args.out / "assets"
    assets.mkdir(exist_ok=True)
    cases = []
    for row in rows:
        key = row["instance_id"]
        deps = f"assets/{key}.tar.gz"
        with tarfile.open(args.out / deps, "w:gz", compresslevel=2) as out:
            out.add(args.dependency_cache / key, arcname=".")
        source = artifact(f"sources/{key}.tar.gz")
        if source["sha256"] != row["source_sha256"]:
            raise ValueError(f"source identity changed: {key}")
        cases.append({"instance_id": key, "source": source, "rootfs": "python312",
                      "dependencies": artifact(deps)})
    launcher = dict(path="dataset/repair-completion/namespace-launcher.tar.gz", sha256=sha256(args.export))
    manifest = {"launcher": launcher, "rootfs": {"python312": artifact("rootfs.tar.gz")},
                "solver": artifact("solver.jsonl"), "cases": cases,
                "host_wheels": [{"path": f"model/runtime/compat/{wheel.name}", "sha256": sha256(wheel)}
                                for wheel in args.host_wheel]}
    (args.out / "panel.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"cases": len(cases), "manifest_sha256": sha256(args.out / "panel.json")}))


def grade_panel(args):
    panel = json.loads((args.out / "panel.json").read_text())
    by_id = {case["instance_id"]: case["dependencies"] for case in panel["cases"]}
    rows = read_rows(args.out / "grader.jsonl")
    if len(rows) != len(by_id) or {row["instance_id"] for row in rows} != set(by_id):
        raise ValueError("Grader cases differ from the frozen panel")
    # A stopped Docker daemon must never be counted as a model failure.
    for image in sorted({row["image_id"] for row in rows}):
        subprocess.run(["docker", "image", "inspect", image], check=True, stdout=subprocess.DEVNULL)
    receipts = []
    for row in rows:
        key = row["instance_id"]
        archive = args.out / "sources" / f"{key}.tar.gz"
        if digest(archive.read_bytes()) != row["source_sha256"]:
            raise ValueError(f"source identity changed: {key}")
        receipt = {"instance_id": key, "arms": {}}
        for side in ("base", "adapter"):
            path = args.patches / key / side / "agent.patch"
            patch = path.read_text() if path.exists() else ""
            verdict = {"status": "missing_patch" if not path.exists() else "empty_patch"}
            if patch:
                verdict = {"status": "patch_scope_review"}
                if implementation_paths(patch):
                    dependencies = args.out / "assets" / f"{key}.tar.gz"
                    if sha256(dependencies) != by_id[key]["sha256"]:
                        raise ValueError(f"dependency bundle changed: {key}")
                    with tempfile.TemporaryDirectory(prefix=".gemma-deps-", dir=Path.home()) as temp:
                        with tarfile.open(dependencies) as bundle:
                            bundle.extractall(temp, filter="data")
                        verdict = trial(row, archive, Path(temp), row["image_id"], patch, row["PASS_TO_PASS"])
            receipt["arms"][side] = verdict
        receipts.append(receipt)
    write_jsonl(args.out / "grades.jsonl", receipts)
    totals = {}
    for side in ("base", "adapter"):
        attempts = []
        for receipt in receipts:
            path = args.patches / receipt["instance_id"] / "pair.json"
            arms = json.loads(path.read_text())["arms"] if path.exists() else {}
            attempts.append(arms.get(side, {}))
        totals[side] = {
            "resolved": sum(r["arms"][side]["status"] == "resolved" for r in receipts),
            "execution_failures": sum(not run or "execution_error" in run for run in attempts),
            "evaluator_failures": sum(r["arms"][side]["status"] == "evaluator_error" for r in receipts),
            "empty_patches": sum(run.get("patch_bytes") == 0 for run in attempts),
            "tool_parameter_error_steps": sum(run.get("tool_parameter_error_steps", 0) for run in attempts),
            "wall_seconds": sum(run.get("wall_seconds", 0) for run in attempts),
        }
    wins = {}
    for side, other in (("adapter", "base"), ("base", "adapter")):
        wins[side] = [r["instance_id"] for r in receipts if r["arms"][side]["status"] == "resolved"
                      and r["arms"][other]["status"] != "resolved"]
    reliable = not any(v["evaluator_failures"] or v["execution_failures"] for v in totals.values()) and not any(
        arm["status"] == "missing_patch" for receipt in receipts for arm in receipt["arms"].values())
    report = {"cases": len(receipts), "arms": totals, "exclusive_repairs": wins, "evaluation_complete": reliable}
    (args.out / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    if not reliable:
        raise RuntimeError("Independent grading did not complete; inspect evaluator errors before using scores")


def grade_teacher(args):
    """Independently grade a teacher patch on a previously calibrated training task."""
    rollout = json.loads(args.teacher_rollout.read_text())
    key = rollout["instance_id"]
    row, = [entry for entry in read_rows(args.grader_rows) if entry["instance_id"] == key]
    calibration, = [entry for entry in read_rows(args.calibration) if entry["instance_id"] == key]
    if not calibration["eligible"]:
        raise ValueError("Task has no calibrated verifier")
    archive = args.source_dir / f"{key}.tar.gz"
    if sha256(archive) != calibration["source_sha256"]:
        raise ValueError("Calibration source differs")
    patch = (args.teacher_rollout.parent / "agent.patch").read_text()
    if digest(patch.encode()) != rollout["patch_sha256"]:
        raise ValueError("Saved teacher patch differs")
    if not patch:
        verdict = {"status": "empty_patch"}
    elif not implementation_paths(patch):
        verdict = {"status": "patch_scope_review"}
    else:
        verdict = trial(row, archive, args.dependency_cache / key, args.image, patch,
                        calibration["regression"])
    approved = []
    if verdict["status"] == "resolved":
        final = rollout["events"][-1]["after"]
        for event in reversed(rollout["events"]):
            calls = event["assistant"].get("tool_calls", [])
            if event["before"] != event["after"]:
                if (event["actor"] == "teacher" and event["after"] == final and len(calls) == 1
                        and calls[0]["function"]["name"] == "edit_file"):
                    approved.append(event["event_id"])
                break
    grade = {"rollout_id": rollout["rollout_id"], "patch_sha256": rollout["patch_sha256"],
             "grade_id": digest(json.dumps(verdict, sort_keys=True).encode()),
             "status": "passed" if verdict["status"] == "resolved" else
                       ("failed" if verdict["status"] in ("unresolved", "empty_patch", "patch_scope_review") else "unverified"),
             "approved_event_ids": approved, "verdict": verdict}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "grade.json").write_text(json.dumps(grade, ensure_ascii=False, indent=2)+"\n")
    print(json.dumps({"status": grade["status"], "approved_events": len(approved)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--image", default=IMAGE)
    parser.add_argument("--dependency-cache", type=Path, default=DEPENDENCY_CACHE)
    mode = parser.add_mutually_exclusive_group(required=True)
    parser.add_argument("--host-wheel", type=Path, action="append", default=[])
    mode.add_argument("--ood", type=Path)
    mode.add_argument("--export", type=Path, help="Export with the named namespace launcher archive")
    mode.add_argument("--patches", type=Path)
    mode.add_argument("--teacher-rollout", type=Path)
    parser.add_argument("--grader-rows", type=Path)
    parser.add_argument("--calibration", type=Path)
    parser.add_argument("--source-dir", type=Path)
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.dependency_cache = args.dependency_cache.resolve()
    if args.ood:
        fit_panel(args)
    elif args.export:
        export_panel(args)
    elif args.teacher_rollout:
        if not all((args.grader_rows, args.calibration, args.source_dir)):
            parser.error("Teacher grading requires calibrated task rows and source archives")
        grade_teacher(args)
    else:
        grade_panel(args)


if __name__ == "__main__":
    main()
