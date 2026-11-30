"""Prepare one MI308X training or RTX 4090 serving check. Add --submit to run."""

import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile

from nebula_entry import MODEL, deadline_seconds


HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE.parent / ".venv/nebula.json"
# nebula-cli 0.1.3 constructs its OSS SDK without HTTPS enabled.
HTTPS_UPLOAD = """
const Module = require("node:module");
const load = Module._load;
Module._load = function(name, ...rest) {
  const lib = load.call(this, name, ...rest);
  if (name !== "ali-oss" || typeof lib !== "function") return lib;
  return new Proxy(lib, {
    construct(target, [options, ...args], derived) {
      return Reflect.construct(target, [{...options, secure: true}, ...args], derived);
    }
  });
};
"""


def relative_input(value):
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts or ":" in value:
        raise argparse.ArgumentTypeError("Use a path relative to the project's OSS directory")
    return str(path)


def stage_job(stage, job, cluster, storage, harness=None):
    package = stage / "posttraining"
    package.mkdir(parents=True)
    files = {"train": ("requirements.txt", "train.py", "opd.py"),
             "serve": ("check_serving.py",),
             "opd": ("opd.py", "opd_worker.py")}[job["stage"]]
    for name in ("nebula_entry.py", *files):
        shutil.copyfile(HERE / name, package / name)
    if job.get("function_sample"):
        shutil.copyfile(HERE / "sample_functions.py", package / "sample_functions.py")
    if job.get("pair"):
        for name in ("solve_pair.py", "isolated_workspace.py"):
            shutil.copyfile(HERE / name, package / name)
        shutil.copytree(HERE.parent / "submission", stage / "submission")
        if harness:
            shutil.copytree(harness, stage / "candidate")
        (stage / "src").mkdir()
        for name in ("run_baseline.py", "local_sandbox.py"):
            shutil.copyfile(HERE.parent / "src" / name, stage / "src" / name)
    (package / "job.json").write_text(json.dumps(job, indent=2))
    (package / "storage.json").write_text(json.dumps(storage, indent=2))
    (stage / "cluster.json").write_text(json.dumps(cluster))


def submit(stage, job, config, profile):
    if "allowed_queues" in config and profile["queue"] not in config["allowed_queues"].get(profile["project"], []):
        raise ValueError("Selected queue is outside the local allowed resource list")
    # Pass mount credentials to Nebula through a private file outside the source tree.
    credentials_file = configparser.ConfigParser(interpolation=None)
    credentials_file.read(Path.home() / ".ossutilconfig")
    credentials = credentials_file["default"] if credentials_file.has_section("default") else {}
    key_id = os.environ.get("OSS_ACCESS_ID") or credentials.get("accesskeyid")
    secret = os.environ.get("OSS_ACCESS_KEY") or credentials.get("accesskeysecret")
    if not key_id or not secret:
        raise ValueError("OSS_ACCESS_ID and OSS_ACCESS_KEY, or an authenticated ossutil profile, are required")
    https = stage.parent / "https.cjs"
    https.write_text(HTTPS_UPLOAD)
    cli = Path(shutil.which("nebula-cli") or "nebula-cli").resolve(strict=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=stage.parent) as properties:
        properties.write(f"oss_access_id={key_id}\noss_access_key={secret}\n")
        properties.flush()
        command = ["node", "--require", str(https), str(cli), "run", "mdl",
                   f"--nebula_project={profile['project']}", f"--queue={profile['queue']}",
                   "--nebula_work_dir=" + str(stage),
                   "--entry=" + profile.get("entry", f"{config['python']} -u posttraining/nebula_entry.py"),
                   f"--algo_name={profile.get('algo_name', 'pytorch280')}", "--job_name=" + job["name"], "--worker_count=1",
                   "--file.cluster_file=cluster.json", "--max_failover_times=0", "--enable_oss_cache=false",
                   "--ignore=xdl_config_*.json",
                   f"--oss_bucket={config['oss_bucket']}",
                   f"--oss_endpoint={config['oss_endpoint']}", "--property_file=" + properties.name]
        if profile.get("image"):
            command.append("--custom_docker_image=" + profile["image"])
        result = subprocess.run(command, cwd=stage, capture_output=True, text=True, timeout=240)
    found = re.search(r"Instance started:\s*([a-f\d]{32})\b", result.stdout, re.I)
    if result.returncode or not found:
        raise RuntimeError(f"No confirmed task ID. Check Nebula job {job['name']} before retrying")
    print(json.dumps({"job": job["name"], "task_id": found.group(1)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--train", type=relative_input, help="dataset/<release>/train.jsonl")
    target.add_argument("--adapter", type=relative_input, help="Sealed adapter directory under model/adapters/")
    target.add_argument("--harness", type=Path, help="Local candidate Harness for a paired check")
    target.add_argument("--function-sample", type=relative_input, help="Reviewed standalone function prompts")
    parser.add_argument("--function-sample-sha256")
    parser.add_argument("--function-sample-max-tokens", type=int, choices=(1536,))
    parser.add_argument("--function-benchmark-minutes", type=int, choices=(60,))
    parser.add_argument("--function-benchmark", action="store_true", help="Deterministic standalone evaluation")
    parser.add_argument("--function-adapter", type=relative_input)
    parser.add_argument("--train-sha256")
    parser.add_argument("--checkpoint-step", type=int)
    parser.add_argument("--steps", type=int, help="Training updates (default 2)")
    parser.add_argument("--standalone-scaling", action="store_true",
                        help="Permit up to 512 updates on reviewed standalone function SFT")
    parser.add_argument("--lr", type=float, help="Training learning rate")
    parser.add_argument("--alpha", type=int)
    parser.add_argument("--max-length", type=int)
    parser.add_argument("--preserve", type=relative_input)
    parser.add_argument("--preserve-sha256")
    parser.add_argument("--function-eval", type=relative_input)
    parser.add_argument("--function-eval-sha256")
    parser.add_argument("--init-adapter", type=relative_input)
    parser.add_argument("--serving-env", type=relative_input, help="Linux conda-pack archive with Kaggle serving dependencies")
    parser.add_argument("--serving-env-sha256")
    parser.add_argument("--pair", type=relative_input, help="Frozen offline paired evaluation manifest")
    parser.add_argument("--pair-sha256")
    parser.add_argument("--chat-probe", type=relative_input, help="Pinned first-turn diagnostic request")
    parser.add_argument("--chat-probe-sha256")
    probes = parser.add_mutually_exclusive_group()
    probes.add_argument("--first-turn-panel", action="store_true",
                        help="Allow four pinned chat requests, three aliases each, with one hour of request budget")
    probes.add_argument("--scaling-panel", action="store_true", help="Compare fixed LoRA scaling in one hour")
    parser.add_argument("--panel", action="store_true", help="Run the full paired panel within a five hour worker limit")
    parser.add_argument("--pair-minutes", type=int, help="Lower the paired panel worker limit in minutes")
    parser.add_argument("--wheelhouse", type=relative_input, help="Optional offline Python wheels, relative to OSS root")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="Local deployment settings (defaults to .venv/nebula.json)")
    parser.add_argument("--discard-output", action="store_true",
                        help="Keep successful verification artifacts only for the duration of the job")
    parser.add_argument("--submit", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.name):
        parser.error("Use a short, unique alphanumeric job name")
    if (args.function_benchmark or args.function_adapter) and not args.function_sample:
        parser.error("Function benchmark requires --function-sample")
    if args.function_sample_max_tokens and (not args.function_sample or args.function_benchmark):
        parser.error("Long sampling requires standalone training prompts, not evaluation")
    if args.function_benchmark_minutes and not (args.function_sample and args.function_benchmark):
        parser.error("Extended worker time requires a fixed standalone evaluation")
    if args.function_adapter and not args.function_adapter.startswith("model/adapters/"):
        parser.error("Function adapter requires a sealed adapter")
    if args.chat_probe and (args.pair or args.train or not args.chat_probe.startswith("dataset/") or
                            not re.fullmatch(r"[0-9a-f]{64}", args.chat_probe_sha256 or "")):
        parser.error("Chat diagnostics require a standalone serving check and a pinned dataset/ request")
    if (args.chat_probe_sha256 or args.first_turn_panel or args.scaling_panel) and not args.chat_probe:
        parser.error("Use --chat-probe with the request SHA-256")
    if args.pair and (not args.pair.startswith("dataset/") or
                      not re.fullmatch(r"[0-9a-f]{64}", args.pair_sha256 or "") or args.discard_output):
        parser.error("A pair requires a dataset/ manifest and its SHA-256 with output retained")
    if not args.pair and (args.pair_sha256 or args.panel):
        parser.error("Provide --pair for paired options")
    if args.pair_minutes is not None and (not args.panel or not 1 <= args.pair_minutes <= 300):
        parser.error("--pair-minutes requires --panel and a limit of 1 to 300 minutes")
    if args.harness and not args.pair:
        parser.error("A Harness candidate requires a paired check")
    if args.checkpoint_step is not None and not args.train:
        parser.error("Checkpoint requires training")
    if not args.train and (args.standalone_scaling or any(value is not None for value in
            (args.alpha, args.max_length, args.preserve, args.preserve_sha256, args.init_adapter))):
        parser.error("Training-only options require --train")
    if args.train:
        if not args.train.startswith("dataset/") or not re.fullmatch(r"[0-9a-f]{64}", args.train_sha256 or ""):
            parser.error("Training requires a dataset/ input and its lowercase SHA-256")
        steps = 2 if args.steps is None else args.steps
        limit = 512 if args.standalone_scaling else 48
        if not 1 <= steps <= limit or (args.lr is not None and not 0 < args.lr <= 1e-4):
            parser.error(f"Training accepts between 1 and {limit} updates")
        if args.serving_env or args.serving_env_sha256 or args.pair:
            parser.error("A CUDA serving environment is used only for the 4090 check")
        job = {"stage": "train", "name": args.name, "train": args.train, "train_sha256": args.train_sha256, "steps": steps,
               "wheelhouse": args.wheelhouse}
        if args.standalone_scaling:
            job["standalone_scaling"] = True
        if args.checkpoint_step is not None:
            if not args.standalone_scaling or not 1 <= args.checkpoint_step < steps:
                parser.error("Checkpoint requires standalone scaling and an interior update")
            job["checkpoint_step"] = args.checkpoint_step
        if args.lr is not None:
            job["lr"] = args.lr
        if args.alpha is not None:
            job["alpha"] = args.alpha
        if args.max_length is not None:
            if not 1 <= args.max_length <= 8192:
                parser.error("Training context must be between 1 and 8192")
            job["max_length"] = args.max_length
        if args.preserve or args.preserve_sha256:
            if not args.preserve or not args.preserve.startswith("dataset/") or not re.fullmatch(r"[0-9a-f]{64}", args.preserve_sha256 or ""):
                parser.error("Preservation requires a dataset path and SHA-256")
            job.update(preserve=args.preserve, preserve_sha256=args.preserve_sha256)
        if args.init_adapter:
            if not args.init_adapter.startswith("model/adapters/"):
                parser.error("Initial adapter must be a sealed model release")
            job["init_adapter"] = args.init_adapter
        if args.function_eval or args.function_eval_sha256:
            if not args.function_eval or not args.function_eval.startswith("dataset/") or not re.fullmatch(r"[0-9a-f]{64}", args.function_eval_sha256 or ""):
                parser.error("Standalone holdout requires a pinned dataset path")
            job["function_eval"] = {"path": args.function_eval, "sha256": args.function_eval_sha256}
    else:
        if args.function_eval or args.function_eval_sha256:
            parser.error("Standalone holdout runs during BF16 training verification")
        if (args.adapter and not args.adapter.startswith("model/adapters/")) or not args.serving_env:
            parser.error("Serving requires a model/adapters/ release and a pinned CUDA runtime archive")
        if not re.fullmatch(r"[0-9a-f]{64}", args.serving_env_sha256 or "") or args.wheelhouse or args.train_sha256 or args.steps is not None or args.lr is not None:
            parser.error("Serving expects --serving-env-sha256 and uses only the packed CUDA environment")
        job = {"stage": "serve", "name": args.name, "serving_env": args.serving_env,
               "serving_env_sha256": args.serving_env_sha256}
        if args.function_sample:
            if (not args.function_sample.startswith("dataset/") or
                    not re.fullmatch(r"[0-9a-f]{64}", args.function_sample_sha256 or "") or
                    args.pair or args.chat_probe):
                parser.error("Standalone sampling requires a pinned dataset and no tool or repository panel")
            job["function_sample"] = {"path": args.function_sample, "sha256": args.function_sample_sha256}
            if args.function_sample_max_tokens:
                job["function_sample_max_tokens"] = args.function_sample_max_tokens
            if args.function_benchmark:
                job["function_benchmark"] = True
            if args.function_benchmark_minutes:
                job["function_benchmark_minutes"] = args.function_benchmark_minutes
            if args.function_adapter:
                job["function_adapter"] = args.function_adapter
        elif args.harness:
            hashes = {str(path.relative_to(args.harness)): hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in args.harness.rglob("*") if path.is_file()}
            if set(hashes) != {"agent.yaml", "eval_config.yaml", "prompts/system.md", "configs/sampling.yaml"}:
                parser.error("The Harness candidate requires exactly four declarative files")
            job["harness"] = hashes
        else:
            job["adapter"] = args.adapter
    if args.chat_probe:
        job["chat_probe"] = {"path": args.chat_probe, "sha256": args.chat_probe_sha256}
        if args.first_turn_panel:
            job["first_turn_panel"] = True
        if args.scaling_panel:
            job["scaling_panel"] = True
    if args.pair:
        job.update(pair={"path": args.pair, "sha256": args.pair_sha256}, panel=args.panel)
        if args.pair_minutes is not None:
            job["pair_minutes"] = args.pair_minutes
    if args.discard_output:
        job["discard_output"] = True
    config = json.loads(args.config.read_text())
    profile = config["profiles"][job["stage"]]
    storage = {key: config[key] for key in ("mount", "oss_root")}
    with tempfile.TemporaryDirectory(prefix="gemma-nebula-") as folder:
        stage = Path(folder) / "code"
        stage_job(stage, job, profile["cluster"], storage, args.harness)
        print(json.dumps({"submit": args.submit, "cluster": profile["cluster"], "model": MODEL, "job": job,
                          "entry_deadline_seconds": deadline_seconds(job)}, ensure_ascii=False), flush=True)
        if args.submit:
            submit(stage, job, config, profile)


if __name__ == "__main__":
    main()
