"""Compare the frozen Harness with a candidate adapter or Harness."""

import argparse
import asyncio
import hashlib
import json
import os
import posixpath
import random
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from check_serving import api
from nebula_entry import MODEL_SHA256


ROOT = Path(__file__).resolve().parents[1]
FROZEN = {
    "agent.yaml": "24dca8e255dc52fed7e62555456c77931b675c70254bde4976c76b5bb0cc54d3",
    "eval_config.yaml": "d5d51c6b2597f9a5a256bb7b1fd52b3608a731d76734048872f1ac4fd32b8972",
    "prompts/system.md": "d8e022e9df86ede0d69d1fdf843a18bbd77be33651c722250d5128dc62170bfc",
    "configs/sampling.yaml": "ad0efa7e8a10afa00cd037d3e808eac4bfea3b8eb5d185a4a88081d6b4d69ba9",
}


def digest(path):
    with path.open("rb") as stream:
        hasher = hashlib.sha256()
        for block in iter(lambda: stream.read(1 << 20), b""):
            hasher.update(block)
        return hasher.hexdigest()


def solver_snapshot(archive, row, output):
    # The solver receives only the base checkout. Strip the codeload wrapping directory.
    root = None
    commit_suffix = "-" + row["base_commit"]
    with tarfile.open(archive, "r:gz") as src, tarfile.open(output, "w:gz") as dst:
        for member in src:
            path = PurePosixPath(member.name)
            if path.is_absolute() or not path.parts or ".." in path.parts:
                raise ValueError("Unexpected path in pinned source archive")
            if root is None:
                root = path.parts[0]
                if not root.endswith(commit_suffix):
                    raise ValueError("Source archive root has a different base commit")
            if path.parts[0] != root:
                raise ValueError("Source archive contains more than one root")
            if len(path.parts) == 1:
                continue
            if ".git" in path.parts:
                raise ValueError("Source archive contains Git history")
            member.name = "/".join(path.parts[1:])
            if member.issym():
                link = posixpath.normpath(posixpath.join(posixpath.dirname(member.name), member.linkname))
                if link == ".." or link.startswith(("/", "../")):
                    raise ValueError("Symlink leaves the solver checkout")
            elif not (member.isdir() or member.isfile()):
                raise ValueError("Unsupported source archive member")
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)


def configs(output, adapter, harness=None):
    base = ROOT / "submission"
    hashes = {str(p.relative_to(base)): digest(p) for p in base.rglob("*") if p.is_file()}
    if hashes != FROZEN:
        raise ValueError("Restore the scored 0.17 configuration before making this comparison")
    if harness is not None:
        return {"base": base, "adapter": harness}
    candidate = output / "candidate"
    shutil.copytree(base, candidate)
    dest = candidate / "adapters/repair"
    dest.mkdir(parents=True)
    for name in ("adapter_config.json", "adapter_model.safetensors"):
        shutil.copyfile(adapter / name, dest / name)
    with (candidate / "agent.yaml").open("a") as stream:
        stream.write("\nadapter: repair\n")
    return {"base": base, "adapter": candidate}


async def run_one(args, row, snapshot, directory, models, agent_dir, manifest):
    from google.adk.agents.context_cache_config import ContextCacheConfig
    from google.adk.apps._configs import EventsCompactionConfig
    from run_baseline import baseline_runtime, execution_seed_constraints
    from swegemma.config import EvalConfig
    from swegemma.harness.agent_runner import run_agent_sandbox
    from swegemma.models import Task
    from swegemma.sandbox import ContainerConfig, ContainerManager

    config = EvalConfig(tasks_path=args.solver, snapshots_dir=snapshot.parent, results_dir=directory,
        submission_dir=agent_dir, models=models, adapter_manifest=manifest, display_mode="quiet",
        sandbox="subprocess" if args.dependencies else "docker", image=args.image,
        generation_constraints=execution_seed_constraints(args.seed),
        context_cache_config=ContextCacheConfig(min_tokens=2048, ttl_seconds=1800, cache_intervals=10),
        events_compaction_config=EventsCompactionConfig(compaction_interval=15, overlap_size=2,
            token_threshold=14336, event_retention_size=5), **baseline_runtime(agent_dir))
    if args.launcher:
        from isolated_workspace import IsolatedWorkspace

        docker = IsolatedWorkspace(args.launcher, Path(args.image), directory,
                                   config.harness.command_timeout_seconds, args.dependencies)
    else:
        docker = ContainerManager(ContainerConfig(image=args.image, network_mode="none",
            timeout_seconds=config.harness.command_timeout_seconds))
    started = time.monotonic()
    try:
        patch, error, trace = await run_agent_sandbox(docker, config, Task(**row), snapshot)
        trace_path = directory / "trace.json"
        trace.save(trace_path)
        (directory / "agent.patch").write_text(patch)
        trace_json = json.loads(trace_path.read_text())
        steps = trace_json["steps"]
        return {"agent_error": error, "patch_bytes": len(patch.encode()),
                "tool_calls": sum(len(s.get("tool_calls", [])) for s in steps),
                "tool_parameter_error_steps": sum(any(marker in str(s.get("observation", ""))
                                                    for marker in ("mandatory input parameters", "INVALID_ARGUMENTS"))
                                                  for s in steps),
                "tokens": trace_json.get("final_metrics"), "wall_seconds": time.monotonic() - started}
    finally:
        docker.cleanup_all()


def prepare_cases(args, parser):
    records = [json.loads(line) for line in args.solver.read_text().splitlines()]
    by_id = {r["instance_id"]: r for r in records}
    single = (args.instance_id, args.archive, args.archive_sha256, args.image)
    if args.plan:
        if any(single):
            parser.error("--plan replaces the per-case arguments")
        entries = json.loads(args.plan.read_text())
    else:
        if not all(single):
            parser.error("provide --plan or all of --instance-id, --archive, --archive-sha256, --image")
        entries = [{"instance_id": args.instance_id, "archive": str(args.archive),
                    "archive_sha256": args.archive_sha256, "image": args.image}]
    if not entries or len({e["instance_id"] for e in entries}) != len(entries):
        parser.error("a plan needs distinct task IDs")
    for entry in entries:
        if set(entry) - {"dependencies"} != {"instance_id", "archive", "archive_sha256", "image"}:
            raise ValueError("Plan entries must contain only a task ID, the archive and hash, and an image")
        row = by_id[entry["instance_id"]]
        if row.keys() != {"instance_id", "repo", "base_commit", "problem_statement"}:
            raise ValueError("Expected the solver-only release")
        archive = Path(entry["archive"])
        if digest(archive) != entry["archive_sha256"]:
            raise ValueError(f"Source archive checksum mismatch: {row['instance_id']}")
        image = entry["image"] if args.launcher else subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}}", entry["image"]], text=True).strip()
        directory = args.output / row["instance_id"] if args.plan else args.output
        directory.mkdir(parents=True, exist_ok=not args.plan)
        snapshot = directory / "source.tgz"
        solver_snapshot(archive, row, snapshot)
        yield row, snapshot, directory, image, entry["archive_sha256"], entry.get("dependencies")


def run_pair(args, case, directories, manifests, models, protocol):
    row, snapshot, output, image, archive_hash, dependencies = case
    order = sorted(directories)
    random.Random(f"{row['instance_id']}/{args.seed}").shuffle(order)
    report = dict(protocol, instance_id=row["instance_id"], image=image, order=order,
                  archive_sha256=archive_hash, arms={})
    receipt = output / "pair.json"
    receipt.write_text(json.dumps(report, indent=2))
    options = SimpleNamespace(solver=args.solver, seed=args.seed, image=image, launcher=args.launcher,
                              dependencies=dependencies)
    for arm in order:
        directory = output / arm
        directory.mkdir()
        started = time.monotonic()
        try:
            report["arms"][arm] = asyncio.run(run_one(options, row, snapshot, directory, models,
                                                       directories[arm], manifests[arm]))
        except Exception as error:
            report["arms"][arm] = {"execution_error": str(error), "wall_seconds": time.monotonic() - started}
        receipt.write_text(json.dumps(report, indent=2))
    return all("execution_error" not in arm for arm in report["arms"].values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("solver", "model", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    candidate = parser.add_mutually_exclusive_group(required=True)
    candidate.add_argument("--adapter", type=Path)
    candidate.add_argument("--harness", type=Path)
    parser.add_argument("--plan", type=Path, help="JSON list of task IDs with archive, archive_sha256 and image")
    parser.add_argument("--instance-id")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--archive-sha256")
    parser.add_argument("--image", help="Frozen dependency-only Docker image without task history or answers")
    parser.add_argument("--launcher", type=Path, help="Use offline rootfs directories and this namespace launcher")
    parser.add_argument("--checkpoint-dir", type=Path, help="Retain completed cases on mounted storage")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--seed", type=int, default=17)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "src"))
    from run_baseline import MODEL_NAMES, create_server, discover_adapters, validate_directory

    if digest(args.model / "model.safetensors") != MODEL_SHA256:
        raise ValueError("Model is not the frozen competition checkpoint")
    args.output.mkdir(parents=True, exist_ok=False)
    directories = configs(args.output, args.adapter, args.harness)
    cases = list(prepare_cases(args, parser))
    manifests = {}
    for label, directory in directories.items():
        validate_directory(directory)
        manifests[label] = discover_adapters(directory, adapter_extensions={".safetensors"})
    server = create_server(SimpleNamespace(model=args.model, tensor_parallel_size=1, port=args.port,
                           data=ROOT / "dataset/competition"), MODEL_NAMES[0], manifests["adapter"])
    protocol = {"seed": args.seed, "model": str(args.model), "model_sha256": MODEL_SHA256,
                "solver_sha256": digest(args.solver), "harness": FROZEN,
                "sandbox": "namespace" if args.launcher else "docker"}
    if args.adapter:
        protocol["adapter_sha256"] = {name: digest(args.adapter / name)
                                      for name in ("adapter_config.json", "adapter_model.safetensors")}
    else:
        protocol["candidate_harness"] = {str(path.relative_to(args.harness)): digest(path)
                                         for path in args.harness.rglob("*") if path.is_file()}
    try:
        start = time.monotonic()
        server.start()
        protocol["server_startup_seconds"] = time.monotonic() - start
        for name in (MODEL_NAMES[0], "repair") if args.adapter else (MODEL_NAMES[0],):
            reply = api(server.base_url.rstrip("/") + "/chat/completions", {
                "model": name, "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 64, "temperature": 0, "seed": args.seed, "thinking_token_budget": 16,
                "chat_template_kwargs": {"enable_thinking": True},
            })
            if reply["model"] != name or not reply["usage"]["completion_tokens"]:
                raise ValueError(f"No completion from native serving alias {name}")
        if args.checkpoint_dir:
            (args.checkpoint_dir / "progress.json").write_text(json.dumps(
                {"phase": "evaluating", "completed_cases": 0, "total_cases": len(cases)}))
        models = server.create_model_registry(aliases={MODEL_NAMES[0]: MODEL_NAMES[0]}, model_prefix="openai/",
                                               api_key=os.environ.get("LOCAL_API_KEY", "EMPTY"))
        if args.adapter and "repair" not in models:
            raise ValueError("Competition SDK did not register the candidate alias")
        complete = []
        for case in cases:
            complete.append(run_pair(args, case, directories, manifests, models, protocol))
            if args.checkpoint_dir:
                directory = case[2]
                checkpoint = args.checkpoint_dir / case[0]["instance_id"]
                names = ("pair.json", "base/agent.patch", "base/trace.json",
                         "adapter/agent.patch", "adapter/trace.json",
                         *(f"{side}/logs/{case[0]['instance_id']}.log" for side in ("base", "adapter")))
                for name in names:
                    source = directory / name
                    if source.is_file():
                        target = checkpoint / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, target)
                (args.checkpoint_dir / "progress.json").write_text(json.dumps(
                    {"phase": "evaluating", "completed_cases": len(complete), "total_cases": len(cases)}))
    finally:
        if args.checkpoint_dir and Path(server.log_path).is_file():
            shutil.copyfile(server.log_path, args.checkpoint_dir / "server.log")
        server.stop()
    if not all(complete):
        raise RuntimeError(f"Incomplete pair, see {args.output}")


if __name__ == "__main__":
    main()
