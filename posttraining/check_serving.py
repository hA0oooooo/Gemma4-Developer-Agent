"""Verify that a saved adapter changes the competition CT model through vLLM."""

import argparse
import asyncio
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
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


MODEL_NAME = "gemma-4-31b-it-qat-w4a16-ct"
QUESTIONS = (
    "A rounding helper returns the wrong result for negative decimals. What would you inspect first?",
    "A table formatter drops empty columns. Which caller should we look at before editing?",
    "A parser test still fails after an edit. How would you check the expected behavior?",
)


def api(url, body=None, timeout=45):
    payload = None if body is None else json.dumps(body).encode()
    request = Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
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


def chat_responses(endpoint, request):
    results = {}
    for mode, options, timeout in (
        ("short", {"max_tokens": 128, "thinking_token_budget": 16}, 90),
        ("frozen_first_turn", {}, 420),
    ):
        rows = {}
        for name in (MODEL_NAME, "learned"):
            started = time.monotonic()
            try:
                response = api(endpoint + "/v1/chat/completions", dict(request, model=name, **options), timeout)
                choice = response["choices"][0]
                message = choice["message"]
                rows[name] = {"seconds": time.monotonic() - started, "model": response["model"],
                              "finish_reason": choice["finish_reason"], "usage": response.get("usage"),
                              "tool_calls": [call["function"]["name"] for call in message.get("tool_calls") or []],
                              "reasoning_chars": len(message.get("reasoning") or message.get("reasoning_content") or ""),
                              "content_chars": len(message.get("content") or "")}
            except HTTPError as error:
                rows[name] = {"seconds": time.monotonic() - started, "http_status": error.code,
                              "detail": error.read(400).decode(errors="replace")}
            except (TimeoutError, URLError) as error:
                rows[name] = {"seconds": time.monotonic() - started, "error": type(error).__name__}
        results[mode] = rows
        print(json.dumps({"chat_probe": {mode: rows}}), flush=True)
    return results


async def streamed_first_turn(client, endpoint, request, name, tokenizer, limit, raw_tokens=False):
    import httpx

    started = time.monotonic()
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in request["tools"]}
    fragments = {"reasoning": [], "content": []}
    calls = {}
    first = None
    finish = None
    usage = None
    token_ids = []
    done = False
    error = None
    try:
        async with asyncio.timeout(limit):
            payload = dict(request, model=name, stream=True, stream_options={"include_usage": True})
            if raw_tokens:
                payload["return_token_ids"] = True
            async with client.stream("POST", endpoint + "/v1/chat/completions", json=payload) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    item = line[6:]
                    if item == "[DONE]":
                        done = True
                        break
                    chunk = json.loads(item)
                    if chunk.get("error"):
                        error = chunk["error"].get("type", "stream_error")
                        break
                    if chunk.get("model") != name:
                        raise ValueError(f"Unexpected stream model for {name}: {chunk.get('model')}")
                    usage = chunk.get("usage") or usage
                    for choice in chunk["choices"]:
                        token_ids.extend(choice.get("token_ids") or [])
                        finish = choice.get("finish_reason") or finish
                        delta = choice["delta"]
                        reason = delta.get("reasoning") or delta.get("reasoning_content")
                        content = delta.get("content")
                        tools = delta.get("tool_calls") or []
                        if first is None and (reason or content or tools):
                            first = time.monotonic() - started
                        if reason:
                            fragments["reasoning"].append(reason)
                        if content:
                            fragments["content"].append(content)
                        for tool in tools:
                            call = calls.setdefault(tool["index"], {"name": "", "arguments": ""})
                            function = tool.get("function") or {}
                            call["name"] += function.get("name") or ""
                            call["arguments"] += function.get("arguments") or ""
    except TimeoutError:
        error = "deadline"
    except httpx.HTTPStatusError as failure:
        error = f"HTTP {failure.response.status_code}"
    except httpx.TransportError as failure:
        error = type(failure).__name__
    elapsed = time.monotonic() - started
    valid_tools = []
    types = {"string": str, "integer": int, "boolean": bool}
    if done and finish:
        for call in calls.values():
            schema = schemas.get(call["name"])
            if schema is None:
                continue
            try:
                args = json.loads(call["arguments"])
            except json.JSONDecodeError:
                continue
            if isinstance(args, dict) and set(schema.get("required", ())) <= args.keys() and all(
                field in schema["properties"] and type(value) is types[schema["properties"][field]["type"]]
                for field, value in args.items()
            ):
                valid_tools.append(call["name"])
    result = {"arm": name, "wall_seconds": elapsed, "first_delta_seconds": first,
            "completed": done and finish is not None, "finish_reason": finish,
            "valid_tools": valid_tools, "error": error, "usage": usage,
            "decoded_text_tokens_estimate": {
                field: len(tokenizer.encode("".join(values), add_special_tokens=False))
                for field, values in fragments.items()
            }}
    if raw_tokens:
        result["token_ids"] = token_ids
    return result


async def first_turn_panel(endpoint, panel, tokenizer, arms=(MODEL_NAME, "zero_a", "learned"), limit=300, raw_tokens=False):
    import httpx

    cases = panel["cases"]
    if len(cases) != 4 or len({case["case"] for case in cases}) != 4:
        raise ValueError("The first-turn panel requires four distinct fixture cases")
    results = []
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=None, trust_env=False) as client:
        for i, case in enumerate(cases):
            order = arms[i % len(arms):] + arms[:i % len(arms)]
            for arm in order:
                row = await streamed_first_turn(client, endpoint, case["request"], arm, tokenizer, limit, raw_tokens)
                row.update(case=case["case"], prior_trace_sha256=case["trace_sha256"])
                results.append(row)
                print(json.dumps({"first_turn": {key: value for key, value in row.items() if key != "token_ids"},
                                  "raw_tokens": len(row.get("token_ids", ()))}, allow_nan=False), flush=True)
    return {"mode": "first_turn_panel", "seconds": time.monotonic() - started, "observations": results}


def probe(model, adapter, work, chat=None):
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
    aliases = {"learned": adapter, "zero_a": zero, "zero_b": zero_twin}
    scales = {}
    if chat and chat.get("alphas"):
        if chat["alphas"] != [2, 4, 8] or cfg["r"] != 8 or cfg["lora_alpha"] != 16 or cfg.get("use_rslora"):
            raise ValueError("Scaling panel expects rank 8, alpha 16, and ordinary LoRA")
        if cfg.get("alpha_pattern") or cfg.get("rank_pattern"):
            raise ValueError("Scaling panel expects uniform adapter scaling")
        for alpha in chat["alphas"]:
            name = f"alpha_{alpha}"
            path = work / name
            path.mkdir()
            (path / "adapter_config.json").write_text(json.dumps(dict(cfg, lora_alpha=alpha)))
            shutil.copyfile(weight_path, path / weight_path.name)
            scales[name] = {"alpha": alpha, "config_sha256": hashlib.sha256((path / "adapter_config.json").read_bytes()).hexdigest()}
            aliases[name] = path
    tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)
    prompts = [tokenizer.apply_chat_template([{"role": "user", "content": q}], tokenize=False,
               add_generation_prompt=True, enable_thinking=True) for q in QUESTIONS]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    command = [sys.executable, "-m", "vllm.entrypoints.openai.api_server", "--model", str(model),
               "--host", "127.0.0.1", "--port", str(port), "--served-model-name", MODEL_NAME,
               "--enable-lora", "--lora-modules", *(f"{name}={path}" for name, path in aliases.items()),
               "--max-loras", "3", "--max-lora-rank", str(cfg["r"]), "--tool-call-parser", "gemma4",
               "--reasoning-parser", "gemma4", "--reasoning-config",
               json.dumps({"reasoning_start_str": "<|channel>", "reasoning_end_str": "<channel|>"}),
               "--enable-auto-tool-choice", "--max-model-len", "32768",
               "--max-num-seqs", "16", "--gpu-memory-utilization", "0.80", "--enforce-eager"]
    if scales:
        command += ["--max-cpu-loras", str(len(aliases))]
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
            if scales:
                orders = tuple(order + tuple(scales) for order in orders)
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
            for name, scale in scales.items():
                candidate_noise = max(max(score_delta(rounds[0][name], row[name])) for row in rounds[1:])
                scale["threshold"] = max(threshold, 4 * candidate_noise)
                deltas = [score_delta(row[zero_name], row[name]) for row in rounds for zero_name in ("zero_a", "zero_b")]
                scale["minimum_effect"] = [min(values) for values in zip(*deltas)]
                scale["effect_verified"] = sum(value > scale["threshold"] for value in scale["minimum_effect"]) >= 2
            diagnostic = None
            if chat:
                if scales:
                    diagnostic = asyncio.run(first_turn_panel(endpoint, chat, tokenizer,
                        (MODEL_NAME, "zero_a", "learned", *scales), 60, True))
                elif "cases" in chat:
                    diagnostic = asyncio.run(first_turn_panel(endpoint, chat, tokenizer))
                else:
                    diagnostic = chat_responses(endpoint, chat)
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
            "scales": scales, "chat_diagnostic": diagnostic, "seconds": time.monotonic() - started}



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("model", "adapter", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--chat-probe", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("--output must be a new file")
    os.environ.update(HF_HUB_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    with tempfile.TemporaryDirectory() as temp:
        chat = json.loads(args.chat_probe.read_text()) if args.chat_probe else None
        result = probe(args.model.resolve(), args.adapter.resolve(), Path(temp), chat)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    if result["scales"]:
        print(json.dumps({"scales": result["scales"], "seconds": result["seconds"]}, allow_nan=False))
    else:
        print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
