"""Run a bounded teacher scoring job using a pinned, locally available inference backend."""

import json
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from importlib.metadata import distributions
import re
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tarfile
import tempfile
import time

from nebula_entry import sha256
from opd import require_batched_validation


def protected(name):
    name = re.sub(r"[-_.]+", "-", name).lower()
    return name in {"torch", "torchvision", "torchaudio", "functorch", "torchgen",
                    "numpy", "triton", "cuda", "nvidia"} or name.startswith(
                        ("nvidia-", "cuda-", "pytorch-triton"))


def install_overlay(work, requirements, env):
    # Resolve the complete Python dependency closure against the image.
    constraints = work / "abi.txt"
    constraints.write_text("\n".join(f"{d.metadata['Name']}=={d.version}" for d in distributions()
                                     if d.metadata.get("Name") and protected(d.metadata["Name"])))
    report = work / "resolve.json"
    common = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir"]
    install_env = dict(env, PIP_DRAGONFLY_ENABLED="0")
    install_env.pop("PYTHONPATH", None)
    subprocess.run(common + ["--dry-run", "--report", str(report), "-c", str(constraints),
                             *requirements], env=install_env, check=True, timeout=300)
    pins = []
    for item in json.loads(report.read_text())["install"]:
        name = item["metadata"]["name"]
        if protected(name):
            continue
        artifact = item["download_info"]
        sha = artifact["archive_info"]["hashes"]["sha256"]
        pins.append(name + " @ " + artifact["url"].split("#")[0] + "#sha256=" + sha)
    overlay = work / "deps"
    if pins:
        subprocess.run(common + ["--no-deps", "--target", str(overlay), *pins],
                       env=install_env, check=True, timeout=300)
    return overlay


def stage_teacher(source, work):
    destination = work / "model"
    destination.mkdir()
    expected = set(json.loads((source / "model.safetensors.index.json").read_text())["weight_map"].values())
    paths = [path for path in source.iterdir() if path.is_file() and not path.name.startswith(".")]
    if expected != {path.name for path in paths if path.suffix == ".safetensors"}:
        raise ValueError("Teacher weight inventory differs from its index")
    total = sum(path.stat().st_size for path in paths)
    if shutil.disk_usage(work).free < total + 2*1024**3:
        raise ValueError("Insufficient temporary disk space for the teacher model")

    def copy(source_file):
        target = destination / source_file.name
        digest = hashlib.sha256()
        with source_file.open("rb") as src, target.open("wb") as dst:
            for block in iter(lambda: src.read(8*1024**2), b""):
                digest.update(block)
                dst.write(block)
        if target.stat().st_size != source_file.stat().st_size:
            raise ValueError("Teacher weight copy size differs")
        return source_file.name, digest.hexdigest()

    hashes = {}
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(copy, path) for path in paths]
        for future in as_completed(futures):
            name, value = future.result()
            hashes[name] = value
            if len(hashes) % 16 == 0:
                print(json.dumps({"model_files_staged": len(hashes), "total": len(paths)}), flush=True)
    return destination, hashes


def main():
    started = time.monotonic()
    here = Path(__file__).resolve().parent
    job = json.loads((here / "job.json").read_text())
    storage = json.loads((here / "storage.json").read_text())
    input_root = Path(storage["mount"])
    output = input_root / "output/posttraining" / job["name"]
    output.mkdir(parents=True, exist_ok=False)
    runtime = job["runtime"]
    fast = job.get("fast", False)
    batched = job.get("batched", False)
    serial = job.get("serial", False)
    scoped = fast or batched or serial
    teacher_name = Path(job["teacher"]).name
    flash_serial = serial and teacher_name == "Qwen3.8-Flash-Next" and job["tp"] == 4
    qwen27 = teacher_name == "Qwen3.8-27B" and job["tp"] == 1
    validate_fast = job.get("validate_fast", False)
    if sum((fast, batched, serial)) > 1 or scoped and (not job.get("input") or not (qwen27 or flash_serial)):
        raise ValueError("Scoped OPD requires a frozen standalone input and the qualified teacher profile")
    if validate_fast and not (fast or batched):
        raise ValueError("Fast validation requires fast scoring")
    archive = Path(runtime["archive"])
    if sha256(archive) != runtime["archive_sha256"]:
        raise ValueError("Inference backend archive differs")
    with tempfile.TemporaryDirectory(prefix="gemma-teacher-") as temp:
        work = Path(temp)
        with tarfile.open(archive) as stream:
            for member in stream:
                if not (member.isfile() or member.isdir()):
                    continue
                relative = Path(member.name)
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("Unexpected backend archive member")
                stream.extract(member, work)
        backend = work / runtime["archive_root"]
        if not (backend / "vllm/__init__.py").is_file():
            raise ValueError("Inference backend package is missing")
        env = os.environ.copy()
        env.update(runtime["env"])
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in (backend / "_poddeps", backend)
                                          if p.exists())
        # The overlay contains Python dependencies only. Keep the image's GPU ABI.
        if runtime.get("requirements"):
            overlay = install_overlay(work, runtime["requirements"], env)
            env["PYTHONPATH"] += os.pathsep + str(overlay)
        model = Path(job["teacher"])
        staged_hashes = {}
        if runtime.get("stage_local"):
            model, staged_hashes = stage_teacher(model, work)
        student = input_root / job["student_tokenizer"]
        for path in (model, student):
            if not (path / "tokenizer.json").is_file():
                raise ValueError("Tokenizer metadata is unavailable")
        command = [sys.executable, "-u", str(here / "opd.py"),
                   "--student-tokenizer", str(student), "--teacher", str(model),
                   "--tensor-parallel-size", str(job["tp"]), "--max-model-len", str(job["max_length"]),
                   "--gpu-memory-utilization", str(runtime.get("gpu_memory_utilization", 0.65)),
                   "--output", str(output / "scores.jsonl")]
        if job.get("input"):
            source = input_root / job["input"]
            if sha256(source) != job["input_sha256"]:
                raise ValueError("Frozen student inputs changed")
            command += ["--input", str(source)]
        else:
            command.append("--probe")
        def run(command):
            seconds = job["seconds"] - (time.monotonic() - started)
            if seconds <= 0:
                raise TimeoutError("Teacher worker deadline exceeded during setup")
            # Separate processes release device allocations before switching scorers.
            subprocess.run(command, env=env, check=True, timeout=seconds)

        teacher_flags = []
        if job.get("teacher_eval"):
            if not (serial or batched and (validate_fast or job.get("validated_receipt"))):
                raise ValueError("Teacher evaluation requires exact serial or numerically qualified batched scoring")
            prompts = input_root / job["teacher_eval"]
            if sha256(prompts) != job["teacher_eval_sha256"]:
                raise ValueError("Frozen teacher evaluation prompts changed")
            if job.get("validated_receipt"):
                prior_path = input_root / job["validated_receipt"]
                if sha256(prior_path) != job["validated_receipt_sha256"]:
                    raise ValueError("Frozen validation receipt changed")
                prior = json.loads(prior_path.read_text())
                require_batched_validation(prior, job["batch_size"])
                if (prior.get("runtime_sha256") != runtime["archive_sha256"]
                        or not staged_hashes or prior.get("staged_sha256") != staged_hashes):
                    raise ValueError("Prior receipt does not qualify this inference backend and teacher weights")
                teacher_flags += ["--validated-receipt", str(prior_path)]
            teacher_flags += ["--teacher-eval", str(prompts), "--teacher-eval-output", str(output / "teacher-eval.jsonl")]
        if validate_fast:
            reference = output / "validation-reference.json"
            if job.get("reference"):
                saved_reference = input_root / job["reference"]
                if sha256(saved_reference) != job["reference_sha256"]:
                    raise ValueError("Saved probability reference changed")
                shutil.copyfile(saved_reference, reference)
            else:
                slow = list(command)
                slow[slow.index("--output") + 1] = str(reference)
                run(slow + ["--slow-validation"])
            command += ["--compare-reference", str(reference),
                        "--validation-output", str(output / "validation.json")]
        if fast:
            command.append("--fast")
        if batched:
            command += ["--batched", "--batch-size", str(job["batch_size"])]
        if serial:
            command += ["--serial", "--serial-wave-positions", str(job.get("serial_wave_positions", 512)),
                        "--serial-parent-positions", str(job.get("serial_parent_positions", 32))]
        command += teacher_flags
        run(command)
        metadata = {name: sha256(model / name) for name in
                    ("config.json", "tokenizer.json", "chat_template.jinja", "model.safetensors.index.json")
                    if (model / name).is_file()}
        weights = {path.name: path.stat().st_size for path in model.glob("*.safetensors")}
        receipt = {"status": "passed", "teacher": Path(job["teacher"]).name, "tp": job["tp"],
                   "staged_sha256": staged_hashes,
                   "metadata_sha256": metadata, "weight_inventory_bytes": weights,
                   "seconds": time.monotonic() - started,
                   "scores_sha256": sha256(output / "scores.jsonl"),
                   "runtime_sha256": runtime["archive_sha256"]}
        if scoped:
            receipt.update(scorer="vllm-serial" if serial else ("vllm-batched" if batched else "hf-fast-causal"),
                           scoring=json.loads((output / "scoring.json").read_text()))
        if flash_serial:
            validation_path = output / "serial-validation.json"
            receipt["serial_validation"] = json.loads(validation_path.read_text())
            receipt["serial_validation_sha256"] = sha256(validation_path)
            if receipt["serial_validation"]["status"] != "passed":
                raise ValueError("Flash-Next score qualification failed")
        if batched:
            receipt["batch_size"] = job["batch_size"]
        if validate_fast:
            validation = json.loads((output / "validation.json").read_text())
            validation.pop("fast_positions")
            receipt.update(validation=validation, validation_sha256=sha256(output / "validation.json"),
                           reference_sha256=sha256(reference))
        if job.get("validated_receipt"):
            receipt["validated_receipt_sha256"] = job["validated_receipt_sha256"]
        if job.get("teacher_eval"):
            teacher_path = output / "teacher-eval.jsonl"
            teacher_rows = [json.loads(line) for line in teacher_path.read_text().splitlines() if line]
            receipt["teacher_eval"] = {"rows": len(teacher_rows),
                                       "admissible": sum(bool(r["code"]) for r in teacher_rows),
                                       "generation_seconds": sum(r["seconds"] for r in teacher_rows),
                                       "temperature": 0.0, "seed": 17, "max_tokens": 768, "thinking": False,
                                       "input_sha256": job["teacher_eval_sha256"],
                                       "sha256": sha256(teacher_path)}
        (output / "result.json").write_text(json.dumps(receipt)+"\n")


if __name__ == "__main__":
    main()
