"""Train a text-only edit_file adapter on the decompressed competition checkpoint."""

import argparse
import hashlib
import json
import math
import random
import tempfile
import time
from importlib.metadata import version
from pathlib import Path


TARGET = r"model\.language_model\.layers\.\d+\.self_attn\.(q_proj|o_proj)"


def encode_edit(tokenizer, row, max_length):
    messages = row["messages"]
    target = messages[-1]
    calls = target.get("tool_calls", [])
    if target["role"] != "assistant" or len(calls) != 1 or target.get("content"):
        raise ValueError("expected a single assistant edit_file target")
    fn = calls[0]["function"]
    if fn["name"] != "edit_file" or not isinstance(fn["arguments"], dict):
        raise ValueError("edit_file requires structured arguments")
    options = dict(tools=row["tools"], enable_thinking=True, tokenize=False)
    prefix = tokenizer.apply_chat_template(messages[:-1], add_generation_prompt=True, **options)
    full = tokenizer.apply_chat_template(messages, add_generation_prompt=False, **options)
    if not full.startswith(prefix + "<|tool_call>call:edit_file{"):
        raise ValueError("native generation prefix does not match the serialized assistant call")
    # The template opens the tool-response turn after the call. Only the call is a model action.
    if full.endswith("<|tool_response>"):
        full = full.removesuffix("<|tool_response>")
    if not full.endswith("<tool_call|>"):
        raise ValueError("could not locate the end of the edit action")
    ids = tokenizer.encode(full, add_special_tokens=False)
    prefix_ids = tokenizer.encode(prefix, add_special_tokens=False)
    start = len(prefix_ids)
    if not 0 < start < len(ids) or ids[:start] != prefix_ids:
        raise ValueError("assistant action does not start at a token boundary")
    if len(ids) > max_length:
        raise ValueError(f"{row['instance_id']} needs {len(ids)} tokens, limit is {max_length}")
    return ids, start


def load_base(path):
    import torch
    from transformers import CompressedTensorsConfig, Gemma4ForConditionalGeneration

    raw = json.loads((path / "config.json").read_text())
    quant = raw["quantization_config"]
    scheme = quant["config_groups"]["group_0"]["weights"]
    if (raw["text_config"]["num_hidden_layers"], raw["text_config"]["hidden_size"],
        quant["quant_method"], quant["format"], scheme["num_bits"], scheme["group_size"]) != (
            60, 5376, "compressed-tensors", "pack-quantized", 4, 32):
        raise ValueError("expected the 31B W4A16 compressed-tensors checkpoint")
    model, info = Gemma4ForConditionalGeneration.from_pretrained(
        path, local_files_only=True, dtype=torch.bfloat16, device_map={"": 0},
        quantization_config=CompressedTensorsConfig(dequantize=True), output_loading_info=True,
    )
    if any(info.get(key) for key in ("missing_keys", "unexpected_keys", "mismatched_keys", "error_msgs")):
        raise ValueError(f"incomplete competition checkpoint load: {info}")
    # Export a portable identifier instead of the ephemeral Nebula mount path.
    model.name_or_path = "google/gemma-4-31B-it-qat-w4a16-ct"
    model.requires_grad_(False)
    model.config.use_cache = False
    model.config.text_config.use_cache = False
    for layer in model.model.language_model.layers:
        for projection in (layer.self_attn.q_proj, layer.self_attn.o_proj):
            if projection.weight.dtype != torch.bfloat16 or hasattr(projection, "weight_packed"):
                raise ValueError("quantized attention weights did not decompress to BF16")
    return model


def fit(base, examples, order, args, device):
    import torch
    from peft import LoraConfig, get_peft_model

    model = get_peft_model(base, LoraConfig(
        r=8, lora_alpha=16, lora_dropout=0.0, target_modules=TARGET, bias="none", task_type="CAUSAL_LM",
    ))
    trainable = [(name, p) for name, p in model.named_parameters() if p.requires_grad]
    if len(trainable) != 4 * len(base.model.language_model.layers) or any(".lora_" not in n for n, _ in trainable):
        raise ValueError("expected two LoRA factors on each language q_proj/o_proj and no other trainable weights")
    weights = [p for _, p in trainable]
    optimizer = torch.optim.AdamW(weights, lr=args.lr, weight_decay=0.0)
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    first_ids, first_start = examples[order[0]]
    probe = torch.tensor([first_ids[:first_start]], device=device)

    @torch.inference_mode()
    def probe_logits():
        model.eval()
        return model(input_ids=probe, use_cache=False, logits_to_keep=1).logits[0, -1].float().cpu()

    with model.disable_adapter():
        base_logits = probe_logits()
    initial_delta = (probe_logits() - base_logits).abs().max().item()
    if initial_delta != 0:
        raise ValueError(f"zero-initialized LoRA changed base logits by {initial_delta}")
    model.train()
    losses, gradients, token_count = [], [], 0
    for index in order:
        ids, start = examples[index]
        tokens = torch.tensor([ids], device=device)
        # Logit at i-1 predicts token i. No loss or vocabulary-sized head output for the prefix.
        positions = torch.arange(start - 1, len(ids) - 1, device=device)
        logits = model(input_ids=tokens[:, :-1], use_cache=False, logits_to_keep=positions).logits
        loss = torch.nn.functional.cross_entropy(logits[0].float(), tokens[0, start:])
        loss.backward()
        grad = torch.nn.utils.clip_grad_norm_(weights, max_norm=1.0, error_if_nonfinite=True).item()
        if grad == 0 or not math.isfinite(loss.item()):
            raise ValueError("LoRA update has empty gradients or nonfinite loss")
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)
        losses.append(loss.item())
        gradients.append(grad)
        token_count += len(ids) - start
        del logits, loss

    trained = probe_logits()
    with model.disable_adapter():
        torch.testing.assert_close(probe_logits(), base_logits, rtol=0, atol=0)
    delta = (trained - base_logits).abs().max().item()
    if not math.isfinite(delta) or delta <= 0:
        raise ValueError("trained adapter did not change finite logits on the fixed prompt")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as scratch:
        directory = Path(scratch) / "adapter"
        model.save_pretrained(directory, safe_serialization=True, save_embedding_layers=False)
        model.load_adapter(directory, adapter_name="roundtrip", is_trainable=False, local_files_only=True)
        model.set_adapter("roundtrip")
        reloaded = probe_logits()
        torch.testing.assert_close(reloaded, trained, rtol=0, atol=0)
        (directory / "README.md").unlink(missing_ok=True)
        directory.rename(args.output)
    return {"loss": losses, "grad_norm": gradients, "supervised_tokens": token_count,
            "trainable_parameters": sum(p.numel() for p in weights), "initial_logit_delta": initial_delta,
            "trained_logit_delta": delta, "reload_logit_delta": (reloaded - trained).abs().max().item()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--steps", type=int, default=2)
    parser.add_argument("--max-length", type=int, default=2304)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--seed", type=int, default=17)
    args = parser.parse_args()
    if not args.prepare_only and (not args.output or args.output.exists()):
        parser.error("training requires --output with a new directory name")
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    data = args.train.read_bytes()
    rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    examples = [encode_edit(tokenizer, row, args.max_length) for row in rows]
    if not examples:
        raise ValueError("training data is empty")
    metrics = {"records": len(rows), "train_sha256": hashlib.sha256(data).hexdigest(),
               "template_sha256": hashlib.sha256(tokenizer.chat_template.encode()).hexdigest(),
               "tokenizer_sha256": hashlib.sha256((args.model / "tokenizer.json").read_bytes()).hexdigest(),
               "model_config_sha256": hashlib.sha256((args.model / "config.json").read_bytes()).hexdigest(),
               "max_tokens": max(len(ids) for ids, _ in examples),
               "max_supervised_tokens": max(len(ids) - start for ids, start in examples)}
    if not args.prepare_only:
        import torch

        if not 1 <= args.steps <= len(rows):
            parser.error("--steps must select between one example and one epoch")
        if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
            raise RuntimeError("training requires a BF16-capable GPU")
        torch.manual_seed(args.seed)
        order = random.Random(args.seed).sample(range(len(rows)), args.steps)
        started = time.monotonic()
        model = load_base(args.model)
        metrics.update(fit(model, examples, order, args, torch.device("cuda", 0)))
        torch.cuda.synchronize()
        metrics.update({"steps": args.steps, "seed": args.seed, "lr": args.lr,
                        "trained_ids": [rows[i]["instance_id"] for i in order],
                        "seconds": time.monotonic() - started, "gpu": torch.cuda.get_device_name(0),
                        "peak_gpu_bytes": torch.cuda.max_memory_allocated(),
                        "versions": {p: version(p) for p in ("torch", "transformers", "peft", "compressed-tensors", "accelerate")}})
    print(json.dumps(metrics, allow_nan=False))


if __name__ == "__main__":
    main()
