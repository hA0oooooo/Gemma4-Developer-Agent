"""Run one bounded Gemma training or serving check inside Nebula."""

import base64
import csv
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid


HERE = Path(__file__).resolve().parent
MODEL = "model/gemma-4-31b-it-qat-w4a16-ct-v2"
MODEL_BYTES = 23_265_352_448
MODEL_SHA256 = "1b9b1d622a93f02c0d33f98e502f233b5d707443af6ddc464ed0bf5498506c20"
MODEL_METADATA = {
    "config.json": "b100d85e571c25b688e82919d819253063a1defb0e6cee3b9b1c1fbad99bd0c2",
    "chat_template.jinja": "94899c0f917d93f6fe81c95744d1e8ddab2d21d39228d2e4aec1fb2a25bff413",
    "tokenizer.json": "cc8d3a0ce36466ccc1278bf987df5f71db1719b9ca6b4118264f45cb627bfe0f",
    "tokenizer_config.json": "a284d1243b62be31faa9c13e1c28cece940c4abaa7bd9ad87b94f61b40687200",
}
VLLM_WHEEL_SHA256 = "73c69bafca24fbdad44690c44d6c6446514351e6f3cc9a6057cba05e66051310"
VLLM_RECORD_SHA256 = "8bf8c7d1bd2481944a13829243c81bc4e93cf522bea4f9fc002f20a0ebe67cfc"
DEADLINE_SECONDS = {"train": 50 * 60, "serve": 30 * 60}


def deadline_seconds(job):
    if job["stage"] == "opd":
        return job["seconds"]
    if job["stage"] == "train" and job.get("standalone_scaling") and job.get("steps", 0) > 128:
        return 90 * 60
    if job["stage"] == "serve" and job.get("function_sample_max_tokens"):
        return 45 * 60
    if job["stage"] == "serve" and job.get("function_benchmark_minutes"):
        return job["function_benchmark_minutes"] * 60
    if job.get("scaling_panel"):
        return 60 * 60
    if job.get("first_turn_panel"):
        return 80 * 60
    return job.get("pair_minutes", 300) * 60 if job.get("panel") else DEADLINE_SECONDS[job["stage"]]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def run_bounded(command, seconds):
    # pip, the trainer, and their children all share the worker process group.
    with subprocess.Popen(command, start_new_session=True) as worker:
        try:
            return worker.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(worker.pid, signal.SIGKILL)
            worker.wait()
            print("Gemma worker deadline exceeded", file=sys.stderr, flush=True)
            return 124


def bootstrap(request, scratch, mount):
    import torch

    if not torch.version.hip or not torch.cuda.is_available():
        raise RuntimeError("The training entry requires a working ROCm PyTorch image")
    devices = [torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())]
    if len(devices) != 1 or "MI308X" not in devices[0].upper():
        raise RuntimeError(f"Expected one visible MI308X, got {devices}")

    env_dir = scratch / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(env_dir)], check=True)
    python = str(env_dir / "bin/python")
    # A local ROCm build must never be resolved to a CUDA/CPU PyPI torch wheel.
    constraints = scratch / "keep-rocm.txt"
    constraints.write_text(f"torch=={version('torch')}\n")
    command = [python, "-m", "pip", "install", "--disable-pip-version-check",
               "--no-cache-dir", "-c", str(constraints), "-r", str(HERE / "requirements.txt")]
    if request.get("wheelhouse"):
        command += ["--no-index", "--find-links", str(mount / request["wheelhouse"])]
    subprocess.run(command, check=True)
    os.execv(python, [python, "-u", str(Path(__file__).resolve()), "train", str(scratch)])


def publish(adapter, request, metrics, mount, oss_root):
    # A killed or interrupted transfer has no completion record.
    relative = Path("model/adapters") / request["name"] / uuid.uuid4().hex
    destination = mount / relative
    destination.mkdir(parents=True, exist_ok=False)
    hashes = {}
    for name in ("adapter_config.json", "adapter_model.safetensors"):
        source, target = adapter / name, destination / name
        if source.stat().st_size == 0:
            raise ValueError(f"Empty adapter file: {name}")
        hashes[name] = sha256(source)
        shutil.copyfile(source, target)
        if sha256(target) != hashes[name]:
            raise IOError(f"Mounted OSS readback differs: {name}")
    receipt = {"model": MODEL, "model_sha256": MODEL_SHA256, "job": request, "metrics": metrics, "sha256": hashes}
    serialized = json.dumps(receipt, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    ready = destination / "READY.json"
    ready.write_text(serialized)
    if ready.read_text() != serialized:
        raise IOError("Mounted OSS completion record readback differs")
    print(json.dumps({"adapter": oss_root + relative.as_posix(), "sha256": hashes}), flush=True)


def stage_model(scratch, mount):
    model = scratch / "model"
    shutil.copytree(mount / MODEL, model)
    for name, expected in MODEL_METADATA.items():
        if sha256(model / name) != expected:
            raise ValueError(f"Kaggle compressed-tensors v2 metadata differs: {name}")
    weights = model / "model.safetensors"
    if weights.stat().st_size != MODEL_BYTES or sha256(weights) != MODEL_SHA256:
        raise ValueError("Kaggle compressed-tensors v2 checkpoint content differs")
    print(json.dumps({"event": "model_verified", "weights_sha256": MODEL_SHA256}), flush=True)
    return model


def stage_adapter(release, adapter):
    record = json.loads((release / "READY.json").read_text())
    if record.get("deployment_model_sha256", record.get("model_sha256")) != MODEL_SHA256:
        raise ValueError("Adapter release does not pin the competition deployment base")
    adapter.mkdir()
    for name in ("adapter_config.json", "adapter_model.safetensors"):
        target = adapter / name
        shutil.copyfile(release / name, target)
        if sha256(target) != record["sha256"][name]:
            raise ValueError(f"Training release differs: {name}")
    return adapter, record


def train(request, scratch, mount, oss_root):
    training_data = scratch / "train.jsonl"
    shutil.copyfile(mount / request["train"], training_data)
    if sha256(training_data) != request["train_sha256"]:
        raise ValueError("Frozen training data SHA-256 differs")
    if request.get("standalone_scaling"):
        validate_standalone_sft(training_data, request["steps"])
    model = stage_model(scratch, mount)
    adapter = scratch / "adapter"
    command = [sys.executable, "-u", str(HERE / "train.py"), "--model", str(model),
               "--train", str(training_data), "--output", str(adapter), "--steps", str(request["steps"]),
               "--max-length", str(request.get("max_length", 2304)), "--alpha", str(request.get("alpha", 16))]
    if request.get("standalone_scaling"):
        command.append("--ordered-standalone")
    if request.get("checkpoint_step") is not None:
        command += ["--checkpoint-step", str(request["checkpoint_step"])]
    if request.get("lr") is not None:
        command += ["--lr", str(request["lr"])]
    if request.get("preserve"):
        preservation = mount / request["preserve"]
        if sha256(preservation) != request["preserve_sha256"]:
            raise ValueError("Preservation data differs")
        if request.get("standalone_scaling"):
            validate_standalone_sft(preservation, 1)
        command += ["--preserve", str(preservation)]
    if request.get("init_adapter"):
        initial, _ = stage_adapter(mount / request["init_adapter"], scratch / "initial-adapter")
        command += ["--init-adapter", str(initial)]
    if request.get("function_eval"):
        evaluation = fetch_verified(mount, request["function_eval"], scratch / "function-eval.jsonl")
        command += ["--function-eval", str(evaluation)]
    os.environ.update(HF_HUB_OFFLINE="1", HF_DATASETS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        last = ""
        for line in process.stdout:
            print(line, end="", flush=True)
            if line.strip():
                last = line
        if process.wait():
            raise RuntimeError(f"Adapter acceptance failed with exit {process.returncode}")
    if not request.get("discard_output"):
        metrics = json.loads(last)
        if request.get("checkpoint_step") is not None:
            step = request["checkpoint_step"]
            middle = dict(metrics["mid_checkpoint"], trained_ids=metrics["trained_ids"][:step],
                          train_sha256=metrics["train_sha256"], model_config_sha256=metrics["model_config_sha256"],
                          template_sha256=metrics["template_sha256"], tokenizer_sha256=metrics["tokenizer_sha256"])
            publish(adapter.with_name(f"adapter-step-{step}"),
                    dict(request, name=request["name"] + f"-step-{step}", steps=step), middle, mount, oss_root)
        publish(adapter, request, metrics, mount, oss_root)


def validate_standalone_sft(path, steps):
    rows = [json.loads(line) for line in path.read_text().splitlines() if line]
    if not 1 <= steps <= len(rows) <= 512 or any(
            row.get("objective") != "sft_function" or row.get("review") != "ordinary-functional"
            or row.get("source") != "benchmark-functional-repair" or row.get("split") != "train"
            or row.get("tools")
            or [message.get("role") for message in row.get("messages", [])] != (
                ["user", "assistant", "user", "assistant"] if row.get("label_source") == "teacher-revision"
                else ["user", "assistant"])
            or any(set(message) != {"role", "content"} or not isinstance(message["content"], str)
                   for message in row["messages"])
            for row in rows):
        raise ValueError("Scaling requires reviewed standalone function SFT rows")
    if len({row["instance_id"] for row in rows}) != len(rows):
        raise ValueError("Scaling requires distinct training tasks")


def check_serving_runtime(environment):
    from importlib.metadata import distribution
    import torch

    expected = {"vllm": "0.19.1", "transformers": "5.13.1", "tokenizers": "0.22.2"}
    versions = {name: version(name) for name in expected}
    if versions != expected or torch.__version__ != "2.10.0+cu128":
        raise RuntimeError(f"CUDA runtime differs from the Kaggle environment: {versions}, torch={torch.__version__}")
    if torch.cuda.device_count() != 1 or "4090" not in torch.cuda.get_device_name(0):
        raise RuntimeError("The serving check needs one RTX 4090")
    if torch.cuda.get_device_properties(0).total_memory < 44 * 2**30:
        raise RuntimeError("The serving check needs the 48GB 4090 variant")
    record = environment / "vllm-kaggle-v31.RECORD"
    if sha256(record) != VLLM_RECORD_SHA256:
        raise ValueError("Kaggle v31 patched vLLM wheel RECORD differs")
    installed = distribution("vllm")
    with record.open(newline="") as stream:
        for name, checksum, size in csv.reader(stream):
            if not checksum:
                continue
            path = installed.locate_file(name)
            digest = base64.urlsafe_b64encode(bytes.fromhex(sha256(path))).decode().rstrip("=")
            if path.stat().st_size != int(size) or checksum != "sha256=" + digest:
                raise ValueError(f"Installed Kaggle-patched vLLM file differs: {name}")


def local_docker():
    path = "/var/run/docker.sock"
    deadline = time.monotonic() + 3
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(path)
            client.sendall(b"GET /_ping HTTP/1.0\r\nHost: localhost\r\n\r\n")
            response = b""
            while len(response) < 8192:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                client.settimeout(remaining)
                chunk = client.recv(4096)
                if not chunk:
                    break
                response += chunk
        first, _, body = response.partition(b"\r\n\r\n")
        return {"socket": path, "reachable": b" 200 " in first.splitlines()[0] and body.strip() == b"OK"}
    except (OSError, IndexError) as error:
        return {"socket": path, "reachable": False, "error": type(error).__name__}


def user_namespaces():
    if shutil.which("unshare") is None:
        return {"available": False, "reason": "unshare not installed"}
    try:
        result = subprocess.run(["unshare", "--user", "--map-root-user", "--mount", "--pid",
                                 "--fork", "--net", "true"], capture_output=True, text=True, timeout=3)
    except subprocess.TimeoutExpired:
        return {"available": False, "reason": "timed out"}
    return {"available": result.returncode == 0, "reason": result.stderr.strip()}


def fetch_verified(mount, artifact, local):
    source = mount / artifact["path"]
    shutil.copyfile(source, local)
    if sha256(local) != artifact["sha256"]:
        raise ValueError(f"Checksum mismatch: {artifact['path']}")
    return local


def unpack_root(mount, artifact, path):
    archive = fetch_verified(mount, artifact, path.with_suffix(".tar.gz"))
    path.mkdir()
    subprocess.run(["tar", "-xzf", str(archive), "--no-same-owner", "-C", str(path)], check=True)
    archive.unlink()
    return path


def paired_inputs(request, manifest, scratch, mount):
    cases = manifest["cases"]
    limit = 24 if request.get("panel") else 1
    if not 1 <= len(cases) <= limit:
        raise ValueError("Unexpected number of cases in frozen manifest")
    launcher = unpack_root(mount, manifest["launcher"], scratch / "launcher")
    rootfs = {name: unpack_root(mount, archive, scratch / f"root-{i}")
              for i, (name, archive) in enumerate(manifest["rootfs"].items())}
    for root in rootfs.values():
        for directory in ("workspace", "tmp", "var/tmp", "deps", "case-deps", "root", "run", "dev"):
            (root / directory).mkdir(parents=True, exist_ok=True)
    solver = fetch_verified(mount, manifest["solver"], scratch / "solver.jsonl")
    entries = []
    for i, case in enumerate(cases):
        local = fetch_verified(mount, case["source"], scratch / f"source-{i}.tar.gz")
        entries.append({"instance_id": case["instance_id"], "archive": str(local),
                        "archive_sha256": case["source"]["sha256"], "image": str(rootfs[case["rootfs"]])})
        if case.get("dependencies"):
            entries[-1]["dependencies"] = str(unpack_root(mount, case["dependencies"], scratch / f"deps-{i}"))
    plan = scratch / "pairs.json"
    plan.write_text(json.dumps(entries))
    wheels = scratch / "compat-wheels"
    wheels.mkdir()
    for wheel in manifest.get("host_wheels", []):
        fetch_verified(mount, wheel, wheels / Path(wheel["path"]).name)
    return launcher, rootfs[cases[0]["rootfs"]], solver, plan, sorted(wheels.glob("*.whl"))


def paired_run(request, inputs, scratch, destination, os_uri, python, model, adapter, env):
    launcher, _, solver, plan, _ = inputs
    output = scratch / "evaluation"
    command = [python, "-u", str(HERE / "solve_pair.py"), "--model", str(model),
               "--launcher", str(launcher), "--solver", str(solver), "--plan", str(plan),
               "--output", str(output), "--checkpoint-dir", str(destination)]
    if request.get("harness"):
        command += ["--harness", str(HERE.parent / "candidate")]
    else:
        command += ["--adapter", str(adapter)]
    completed = subprocess.run(command, env=env)
    hashes = {}
    for name in ("pair.json", "agent.patch", "trace.json", "serving.json", "*.log"):
        sources = list(output.rglob(name)) if name != "serving.json" else [scratch / name]
        for source in sources:
            path = source.relative_to(output) if name != "serving.json" else Path(name)
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            hashes[str(path)] = sha256(source)
            if not target.is_file():
                shutil.copyfile(source, target)
            if sha256(target) != hashes[str(path)]:
                raise IOError(f"Readback differs: {path}")
    if (destination / "server.log").is_file():
        hashes["server.log"] = sha256(destination / "server.log")
    receipt = {"job": request, "returncode": completed.returncode, "sha256": hashes}
    (destination / "result.json").write_text(json.dumps(receipt))
    print(json.dumps({"paired_evaluation": os_uri, "returncode": completed.returncode}),
          flush=True)
    completed.check_returncode()


def serve(request, scratch, mount, oss_root):
    manifest = None
    if request.get("pair"):
        manifest = json.loads(fetch_verified(mount, request["pair"], scratch / "panel.json").read_text())
        relative_result = Path("output/posttraining") / request["name"] / uuid.uuid4().hex
        destination = mount / relative_result
        destination.mkdir(parents=True, exist_ok=False)
        (destination / "progress.json").write_text(json.dumps({"phase": "runtime"}))
    docker = local_docker()
    namespaces = user_namespaces()
    print(json.dumps({"local_docker": docker, "user_namespaces": namespaces}), flush=True)
    adapter = None
    if request.get("harness"):
        candidate = HERE.parent / "candidate"
        hashes = {str(path.relative_to(candidate)): sha256(path) for path in candidate.rglob("*") if path.is_file()}
        if hashes != request["harness"]:
            raise ValueError("Candidate Harness differs from the frozen files")
    elif request.get("function_adapter"):
        adapter, record = stage_adapter(mount / request["function_adapter"], scratch / "adapter")
    elif not request.get("function_sample"):
        adapter, record = stage_adapter(mount / request["adapter"], scratch / "adapter")
    archive = mount / request["serving_env"]
    if sha256(archive) != request["serving_env_sha256"]:
        raise ValueError("CUDA serving runtime archive SHA-256 differs")
    environment = scratch / "venv"
    environment.mkdir()
    subprocess.run(["tar", "-xzf", str(archive), "-C", str(environment)], check=True)
    python = str(environment / "bin/python")
    subprocess.run([python, str(environment / "bin/conda-unpack")], check=True)
    env = dict(os.environ, PATH=str(environment / "bin") + ":" + os.environ["PATH"],
               HF_HUB_OFFLINE="1", LITELLM_LOCAL_MODEL_COST_MAP="True")
    subprocess.run([python, str(Path(__file__).resolve()), "check-runtime", str(environment)], check=True, env=env)
    if manifest:
        (destination / "progress.json").write_text(json.dumps({"phase": "staging_model"}))
    model = stage_model(scratch, mount)
    if request.get("function_sample"):
        sample = request["function_sample"]
        prompts = fetch_verified(mount, sample, scratch / "functions.jsonl")
        if request.get("function_benchmark_minutes") and (not request.get("function_benchmark") or any(
                json.loads(line).get("benchmark") != "TACO" for line in prompts.read_text().splitlines() if line)):
            raise ValueError("Extended evaluation time is limited to fixed TACO functions")
        output = scratch / "student.jsonl"
        policy_sha = MODEL_SHA256
        if adapter and not request.get("function_benchmark"):
            policy_sha = sha256(adapter / "adapter_model.safetensors")
            if policy_sha != record["sha256"]["adapter_model.safetensors"]:
                raise ValueError("Staged policy differs from sealed adapter")
        command = [python, "-u", str(HERE / "sample_functions.py"), "--model", str(model),
                   "--input", str(prompts), "--output", str(output), "--policy-sha", policy_sha]
        if request.get("function_benchmark"):
            command.append("--evaluate")
        if request.get("function_sample_max_tokens"):
            command += ["--sample-max-tokens", str(request["function_sample_max_tokens"])]
        if adapter:
            command += ["--adapter", str(adapter)]
        subprocess.run(command, check=True, env=env)
        sampled = [json.loads(line) for line in output.read_text().splitlines() if line]
        if not request.get("function_benchmark") and any(row["policy_sha"] != policy_sha for row in sampled):
            raise ValueError("Sampled rows differ from verified policy")
        relative = Path("output/posttraining") / request["name"] / uuid.uuid4().hex
        destination = mount / relative
        destination.mkdir(parents=True, exist_ok=False)
        shutil.copyfile(output, destination / output.name)
        digest = sha256(output)
        if sha256(destination / output.name) != digest:
            raise IOError("Standalone sample readback differs")
        receipt = {"status": "passed", "job": request, "policy_sha": policy_sha,
                   "student_sha256": digest, "requests": len(sampled)}
        if adapter:
            receipt["adapter_sha256"] = record["sha256"]
        (destination / "result.json").write_text(json.dumps(receipt) + "\n")
        print(json.dumps({"standalone_samples": oss_root + relative.as_posix()}), flush=True)
        return
    inputs = paired_inputs(request, manifest, scratch, mount) if manifest else None
    if inputs:
        _, _, _, _, wheels = inputs
        if wheels:
            compat = scratch / "compatible-wheels"
            subprocess.run([python, "-m", "pip", "install", "--disable-pip-version-check", "--no-index",
                            "--no-deps", "--target", str(compat), *map(str, wheels)], check=True, env=env)
            env["PYTHONPATH"] = str(compat)
    output = scratch / "serving.json"
    if request.get("harness"):
        output.write_text(json.dumps({"model_sha256": MODEL_SHA256, "vllm_wheel_sha256": VLLM_WHEEL_SHA256,
                                      "candidate_harness": request["harness"], "adapter": None}))
        (destination / "progress.json").write_text(json.dumps({"phase": "evaluating"}))
        paired_run(request, inputs, scratch, destination, oss_root + relative_result.as_posix(),
                   python, model, adapter, env)
        (destination / "progress.json").write_text(json.dumps({"phase": "finished"}))
        return
    if manifest and manifest.get("serving_evidence"):
        proof = json.loads(fetch_verified(mount, manifest["serving_evidence"],
                                           scratch / "serving-evidence.json").read_text())
        if (proof["model_sha256"] != MODEL_SHA256 or proof["adapter_sha256"] != record["sha256"] or
                proof["vllm_wheel_sha256"] != VLLM_WHEEL_SHA256 or not proof["serving"]["adapter_effect_verified"]):
            raise ValueError("Existing deployment proof does not match the request")
        output.write_text(json.dumps(proof["serving"], allow_nan=False))
    else:
        command = [python, "-u", str(HERE / "check_serving.py"), "--model", str(model),
                   "--adapter", str(adapter), "--output", str(output)]
        if request.get("chat_probe"):
            chat = fetch_verified(mount, request["chat_probe"], scratch / "chat.json")
            fixture = json.loads(chat.read_text())
            if bool(request.get("first_turn_panel") or request.get("scaling_panel")) != ("cases" in fixture):
                raise ValueError("Chat request does not match the selected probe budget")
            if bool(request.get("scaling_panel")) != ("alphas" in fixture):
                raise ValueError("Chat request does not match the scaling probe")
            command += ["--chat-probe", str(chat)]
        subprocess.run(command, check=True, env=env)
    evidence = {"job": request, "model_sha256": MODEL_SHA256, "adapter_sha256": record["sha256"],
                "vllm_wheel_sha256": VLLM_WHEEL_SHA256, "local_docker": docker,
                "user_namespaces": namespaces, "serving": json.loads(output.read_text())}
    if request.get("discard_output") and evidence["serving"]["adapter_effect_verified"]:
        return
    relative = Path("model/serving_checks") / request["name"] / (uuid.uuid4().hex + ".json")
    target = mount / relative
    target.parent.mkdir(exist_ok=True, parents=True)
    serialized = json.dumps(evidence, allow_nan=False, indent=2) + "\n"
    target.write_text(serialized)
    if target.read_text() != serialized:
        raise IOError("Mounted OSS serving-check readback differs")
    print(json.dumps({"serving_check": oss_root + relative.as_posix()}), flush=True)
    if not evidence["serving"]["adapter_effect_verified"]:
        raise RuntimeError("Serving effect was inconclusive. Diagnostics are saved in the receipt.")
    if inputs:
        (destination / "progress.json").write_text(json.dumps({"phase": "evaluating"}))
        paired_run(request, inputs, scratch, destination, oss_root + relative_result.as_posix(),
                   python, model, adapter, env)
        (destination / "progress.json").write_text(json.dumps({"phase": "finished"}))


if __name__ == "__main__":
    job = json.loads((HERE / "job.json").read_text())
    storage = json.loads((HERE / "storage.json").read_text())
    mount = Path(storage["mount"])
    oss_root = storage["oss_root"].rstrip("/") + "/"
    if sys.argv[1:2] == ["bootstrap"]:
        bootstrap(job, Path(sys.argv[2]), mount)
    elif sys.argv[1:2] == ["train"]:
        train(job, Path(sys.argv[2]), mount, oss_root)
    elif sys.argv[1:2] == ["serve"]:
        serve(job, Path(sys.argv[2]), mount, oss_root)
    elif sys.argv[1:2] == ["opd"]:
        subprocess.run([sys.executable, "-u", str(HERE / "opd_worker.py")], check=True)
    elif sys.argv[1:2] == ["check-runtime"]:
        check_serving_runtime(Path(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory(prefix="gemma-job-") as work:
            stage = "bootstrap" if job["stage"] == "train" else job["stage"]
            exit_code = run_bounded([sys.executable, "-u", str(Path(__file__).resolve()), stage, work],
                                    deadline_seconds(job))
            sys.exit(exit_code)
