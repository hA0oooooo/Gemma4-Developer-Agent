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
        subprocess.run(command, env=env, check=True, timeout=job["seconds"])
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
        (output / "result.json").write_text(json.dumps(receipt)+"\n")


if __name__ == "__main__":
    main()
