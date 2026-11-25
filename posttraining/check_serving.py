"""Verify that a saved adapter changes the competition CT model through vLLM."""

import argparse
import hashlib
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from importlib.metadata import version
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


MODEL_NAME = "gemma-4-31b-it-qat-w4a16-ct"
QUESTIONS = (
    "A rounding helper returns the wrong result for negative decimals. What would you inspect first?",
    "A table formatter drops empty columns. Which caller should we look at before editing?",
    "A parser test still fails after an edit. How would you check the expected behavior?",
)


def api(url, body=None):
    payload = None if body is None else json.dumps(body).encode()
    request = Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=45) as response:
        return json.load(response)


def fixed_scores(endpoint, name, prompts):
    scores = []
    for prompt in prompts:
        response = api(endpoint + "/v1/completions", {
            "model": name, "prompt": prompt, "max_tokens": 1, "temperature": 0,
            "logprobs": 8, "seed": 17,
        })
        if response["model"] != name:
            raise ValueError(f"Unexpected served identity for {name}: {response['model']}")
        scores.append(response["choices"][0]["logprobs"]["top_logprobs"][0])
    return scores


def score_delta(left, right):
    if len(left) != len(right) or not left:
        raise ValueError("Missing paired serving probes")
    deltas = []
    for before, after in zip(left, right):
        shared = before.keys() & after.keys()
        if not shared:
            raise ValueError("No common next-token scores on a fixed prompt")
        values = [abs(before[key] - after[key]) for key in shared]
        if not all(map(math.isfinite, values)):
            raise ValueError("Nonfinite next-token score")
        deltas.append(max(values))
    return deltas


def probe(model, adapter, work):
    import torch
    from safetensors.torch import load_file, save_file
    from transformers import AutoTokenizer

    if version("vllm") != "0.19.1":
        raise ValueError("This check uses the frozen harness vLLM 0.19.1")
    if torch.cuda.device_count() != 1 or "4090" not in torch.cuda.get_device_name(0):
        raise ValueError("The deployment probe requires one RTX 4090")
    cfg = json.loads((adapter / "adapter_config.json").read_text())
    weight_path = adapter / "adapter_model.safetensors"
    tensors = load_file(str(weight_path))
    if not any(t.count_nonzero().item() for k, t in tensors.items() if ".lora_B." in k):
        raise ValueError("Adapter has no nonzero LoRA B matrix")
    zero = work / "zero"
    zero.mkdir()
    (zero / "adapter_config.json").write_text(json.dumps(cfg))
    save_file({key: torch.zeros_like(t) for key, t in tensors.items()}, str(zero / weight_path.name))
    zero_twin = work / "zero_twin"
    shutil.copytree(zero, zero_twin)
    tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)
    prompts = [tokenizer.apply_chat_template([{"role": "user", "content": q}], tokenize=False,
               add_generation_prompt=True, enable_thinking=True) for q in QUESTIONS]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    command = [sys.executable, "-m", "vllm.entrypoints.openai.api_server", "--model", str(model),
               "--host", "127.0.0.1", "--port", str(port), "--served-model-name", MODEL_NAME,
               "--enable-lora", "--lora-modules", f"learned={adapter}", f"zero_a={zero}", f"zero_b={zero_twin}",
               "--max-loras", "3", "--max-lora-rank", str(cfg["r"]), "--tool-call-parser", "gemma4",
               "--reasoning-parser", "gemma4", "--enable-auto-tool-choice", "--max-model-len", "32768",
               "--max-num-seqs", "16", "--gpu-memory-utilization", "0.80", "--enforce-eager"]
    started = time.monotonic()
    # The cloud entry owns this whole process group, including vLLM, on timeout.
    with subprocess.Popen(command) as server:
        try:
            ready_by = started + 900
            while time.monotonic() < ready_by:
                if server.poll() is not None:
                    raise RuntimeError(f"vLLM exited during startup: {server.returncode}")
                try:
                    registered = {m["id"] for m in api(endpoint + "/v1/models")["data"]}
                    break
                except (URLError, TimeoutError):
                    time.sleep(2)
            else:
                raise TimeoutError("vLLM did not register models within 15 minutes")
            orders = (
                (MODEL_NAME, "zero_a", "learned", "zero_b"),
                ("zero_b", "learned", "zero_a", MODEL_NAME),
                ("learned", "zero_b", MODEL_NAME, "zero_a"),
            )
            if not set(orders[0]) <= registered:
                raise ValueError(f"Missing served aliases: {registered}")
            warmup = {name: fixed_scores(endpoint, name, prompts) for name in orders[0]}
            rounds = [{name: fixed_scores(endpoint, name, prompts) for name in order} for order in orders]
            first_pass_drift = {name: score_delta(warmup[name], rounds[0][name]) for name in orders[0]}
            first_pass_effect = score_delta(warmup["zero_a"], warmup["learned"])
            controls = [score_delta(row["zero_a"], row["zero_b"]) for row in rounds]
            repeats = [score_delta(rounds[0][key], row[key])
                       for row in rounds[1:] for key in ("zero_a", "zero_b", "learned")]
            differences = [score_delta(row[zero_name], row["learned"])
                           for row in rounds for zero_name in ("zero_a", "zero_b")]
            minimum_effect = [min(values) for values in zip(*differences)]
            base_zero = [score_delta(row[MODEL_NAME], row["zero_a"]) for row in rounds]
            noise = max(max(row) for row in controls + repeats)
            threshold = max(1e-4, 4 * noise)
            passed = sum(effect > threshold for effect in minimum_effect) >= 2
        finally:
            if server.poll() is None:
                server.send_signal(signal.SIGTERM)
                try:
                    server.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    server.kill()
    return {"model": MODEL_NAME, "vllm": version("vllm"), "gpu": torch.cuda.get_device_name(0),
            "adapter_sha256": hashlib.sha256(weight_path.read_bytes()).hexdigest(),
            "adapter_effect_verified": passed, "matched_noise": noise, "threshold": threshold,
            "measured_state": "all aliases warmed", "first_pass_drift": first_pass_drift,
            "first_pass_trained_vs_zero_a": first_pass_effect,
            "prompts": QUESTIONS, "orders": orders, "zero_controls": controls, "repeats": repeats,
            "trained_vs_zero": differences, "minimum_effect": minimum_effect, "base_vs_zero": base_zero,
            "seconds": time.monotonic() - started}



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("model", "adapter", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("--output must be a new file")
    os.environ.update(HF_HUB_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    with tempfile.TemporaryDirectory() as temp:
        result = probe(args.model.resolve(), args.adapter.resolve(), Path(temp))
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
