"""Train a text-only native tool adapter on the decompressed competition checkpoint."""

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


def encode_tool_turn(tokenizer, row, max_length, single=True):
    messages = row["messages"]
    target = messages[-1]
    calls = target.get("tool_calls", [])
    if target["role"] != "assistant" or not calls or (single and len(calls) != 1) or target.get("content"):
        raise ValueError("expected a single assistant tool target")
    names = {tool["function"]["name"] for tool in row["tools"]}
    if any(call["function"]["name"] not in names or not isinstance(call["function"]["arguments"], dict) for call in calls):
        raise ValueError("native tool target requires structured arguments")
    fn = calls[0]["function"]
    options = dict(tools=row["tools"], enable_thinking=True, tokenize=False)
    prefix = tokenizer.apply_chat_template(messages[:-1], add_generation_prompt=True, **options)
    full = tokenizer.apply_chat_template(messages, add_generation_prompt=False, **options)
    if not full.startswith(prefix + f"<|tool_call>call:{fn['name']}{{"):
        raise ValueError("native generation prefix does not match the serialized assistant call")
    # Gemma ends generation at the tool-response opening token, before a tool result is supplied.
    if not full.endswith("<tool_call|><|tool_response>"):
        raise ValueError("could not locate the native edit turn terminator")
    ids = tokenizer.encode(full, add_special_tokens=False)
    prefix_ids = tokenizer.encode(prefix, add_special_tokens=False)
    start = len(prefix_ids)
    if not 0 < start < len(ids) or ids[:start] != prefix_ids:
        raise ValueError("assistant action does not start at a token boundary")
    if ids[-1] != tokenizer.convert_tokens_to_ids("<|tool_response>"):
        raise ValueError("edit action lost its generation terminator")
    if len(ids) > max_length:
        raise ValueError(f"{row['instance_id']} needs {len(ids)} tokens, limit is {max_length}")
    return ids, start


def encode_action(tokenizer, row, max_length):
    return encode_tool_turn(tokenizer, row, max_length)


def encode_example(tokenizer, row, max_length):
    if row.get("objective") == "opd":
        if hashlib.sha256(tokenizer.chat_template.encode()).hexdigest() != row["student_template_sha"]:
            raise ValueError("OPD student template differs")
        ids = row["input_ids"]
        positions = row["positions"]
        if (not positions or len(ids) > max_length or len({item["position"] for item in positions}) != len(positions) or any(
                not 0 < item["position"] < len(ids) or len(item["student_ids"]) < 2 or
                len(set(item["student_ids"])) != len(item["student_ids"]) or
                any(not math.isfinite(value) or value > 0 for value in item["teacher_logprobs"]) or
                len(item["student_ids"]) != len(item["teacher_logprobs"])
                for item in positions)):
            raise ValueError("Invalid OPD row")
        mode = row.get("opd_loss", "reverse_kl")
        if mode not in {"reverse_kl", "teacher_argmax"}:
            raise ValueError("Unknown OPD objective")
        positions = [{**item, "teacher_argmax": mode == "teacher_argmax"} for item in positions]
        return ids, [item["position"] for item in positions], positions
    if row.get("objective") == "sft_function":
        messages = row["messages"]
        roles = [message["role"] for message in messages]
        expected = ["user", "assistant", "user", "assistant"] if row.get("label_source") == "teacher-revision" else ["user", "assistant"]
        if (row.get("review") != "ordinary-functional" or roles != expected or row.get("tools") or
                any(set(message) != {"role", "content"} or not isinstance(message["content"], str)
                    for message in messages)):
            raise ValueError("Expected a reviewed standalone functional example")
        prompt = tokenizer.apply_chat_template(messages[:-1], tokenize=False,
                                               add_generation_prompt=True, enable_thinking=False)
        native_prefix = tokenizer.apply_chat_template(messages[:-1], tokenize=False,
                                                      add_generation_prompt=True, enable_thinking=True)
        native_full = tokenizer.apply_chat_template(messages, tokenize=False, enable_thinking=True)
        if not native_full.startswith(native_prefix):
            raise ValueError("Invalid native standalone response template")
        full = prompt + native_full[len(native_prefix):]
        ids = tokenizer.encode(full, add_special_tokens=False)
        prefix = tokenizer.encode(prompt, add_special_tokens=False)
        start = len(prefix)
        if not 0 < start < len(ids) <= max_length or ids[:start] != prefix:
            raise ValueError("Invalid standalone completion boundary")
        return ids, list(range(start, len(ids))), None
    ids, start = encode_tool_turn(tokenizer, row, max_length, single=row.get("target_kind") != "tool_group")
    positions = list(range(start, len(ids)))
    if row.get("target_kind") == "edit_file" and row.get("supervision") == "code":
        full = tokenizer.apply_chat_template(row["messages"], tools=row["tools"],
                                             enable_thinking=True, tokenize=False)
        value = row["messages"][-1]["tool_calls"][0]["function"]["arguments"]["new_string"]
        marker = 'new_string:<|"|>' + value + '<|"|>'
        generation = tokenizer.apply_chat_template(row["messages"][:-1], tools=row["tools"],
                                                   enable_thinking=True, tokenize=False,
                                                   add_generation_prompt=True)
        tail = full[len(generation):]
        if not value or tail.count(marker) != 1:
            raise ValueError("Could not locate an unambiguous replacement code span")
        begin = len(generation) + tail.index(marker) + len('new_string:<|"|>')
        end = begin + len(value)
        encoded = tokenizer(full, add_special_tokens=False, return_offsets_mapping=True)
        if encoded["input_ids"] != ids:
            raise ValueError("Offset encoding differs from the native token sequence")
        positions = [i for i, (left, right) in enumerate(encoded["offset_mapping"])
                     if i >= start and begin <= left < right <= end]
        if not positions:
            raise ValueError("No complete replacement code tokens")
    return ids, positions, None


def example_loss(model, example, device):
    import torch
    from opd import conditional_reverse_kl

    ids, positions, soft = example
    tokens = torch.tensor([ids], device=device)
    predict = torch.tensor([position - 1 for position in positions], device=device)
    logits = model(input_ids=tokens[:, :-1], use_cache=False, logits_to_keep=predict).logits[0]
    if soft is None:
        targets = tokens[0, torch.tensor(positions, device=device)]
        return torch.nn.functional.cross_entropy(logits.float(), targets)
    losses = []
    for logit, item in zip(logits, soft, strict=True):
        selected = logit[torch.tensor(item["student_ids"], device=device)]
        teacher = torch.tensor(item["teacher_logprobs"], device=device)
        if item.get("teacher_argmax"):
            losses.append(-torch.log_softmax(selected.float(), dim=-1)[teacher.argmax()])
        else:
            losses.append(conditional_reverse_kl(selected, teacher))
    return torch.stack(losses).mean()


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


def standalone_answers(model, tokenizer, rows, device):
    import torch

    model.eval()
    model.gradient_checkpointing_disable()
    results = []
    for row in rows:
        prompt = tokenizer.apply_chat_template(row["messages"], tokenize=False,
                                               add_generation_prompt=True, enable_thinking=False)
        ids = tokenizer.encode(prompt, add_special_tokens=False)
        inputs = torch.tensor([ids], device=device)
        started = time.monotonic()
        with torch.inference_mode():
            output = model.generate(input_ids=inputs, attention_mask=torch.ones_like(inputs),
                                    do_sample=False, max_new_tokens=1024, use_cache=True)
        generated = output[0, len(ids):].tolist()
        results.append({"instance_id": row["instance_id"], "text": tokenizer.decode(
            generated, skip_special_tokens=True, clean_up_tokenization_spaces=False),
            "generated_tokens": len(generated), "seconds": time.monotonic() - started})
    return results


def fit(base, examples, order, args, device, preservation=(), function_eval=None):
    import torch
    from peft import LoraConfig, PeftModel, get_peft_model

    if args.init_adapter:
        model = PeftModel.from_pretrained(base, args.init_adapter, is_trainable=True, local_files_only=True)
    else:
        model = get_peft_model(base, LoraConfig(
            r=8, lora_alpha=args.alpha, lora_dropout=0.0, target_modules=TARGET, bias="none", task_type="CAUSAL_LM",
        ))
    trainable = [(name, p) for name, p in model.named_parameters() if p.requires_grad]
    if len(trainable) != 4 * len(base.model.language_model.layers) or any(".lora_" not in n for n, _ in trainable):
        raise ValueError("expected two LoRA factors on each language q_proj/o_proj and no other trainable weights")
    weights = [p for _, p in trainable]
    optimizer = torch.optim.AdamW(weights, lr=args.lr, weight_decay=0.0)
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    first_ids, first_positions, _ = examples[order[0]]
    probe = torch.tensor([first_ids[:first_positions[0]]], device=device)

    @torch.inference_mode()
    def probe_logits():
        model.eval()
        return model(input_ids=probe, use_cache=False, logits_to_keep=1).logits[0, -1].float().cpu()

    with model.disable_adapter():
        base_logits = probe_logits()
    initial_logits = probe_logits()
    initial_delta = (initial_logits - base_logits).abs().max().item()
    if not args.init_adapter and initial_delta != 0:
        raise ValueError(f"zero-initialized LoRA changed base logits by {initial_delta}")
    model.train()
    losses, gradients, token_count = [], [], 0
    midpoint = None
    batches = [order] if examples[order[0]][2] is not None else [[index] for index in order]
    for step, batch in enumerate(batches):
        values = []
        for index in batch:
            example = examples[index]
            loss = example_loss(model, example, device)
            if not math.isfinite(loss.item()):
                raise ValueError("Nonfinite training loss")
            (loss / len(batch)).backward()
            values.append(loss.item())
            token_count += len(example[1])
        if preservation:
            ids, selected, _ = preservation[step % len(preservation)]
            count = min(8, len(selected))
            positions = [selected[i * len(selected)//count] for i in range(count)]
            input_ids = torch.tensor([ids], device=device)[:, :-1]
            predict = torch.tensor([p-1 for p in positions], device=device)
            with torch.no_grad(), model.disable_adapter():
                reference = model(input_ids=input_ids, use_cache=False, logits_to_keep=predict).logits[0].float()
                reference = torch.softmax(reference, dim=-1)
            current = model(input_ids=input_ids, use_cache=False, logits_to_keep=predict).logits[0].float()
            penalty = 0.1 * torch.nn.functional.kl_div(torch.log_softmax(current, dim=-1), reference, reduction="batchmean")
            penalty.backward()
        grad = torch.nn.utils.clip_grad_norm_(weights, max_norm=1.0, error_if_nonfinite=True).item()
        if grad == 0:
            raise ValueError("LoRA update has empty gradients")
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)
        losses.append(sum(values)/len(values))
        gradients.append(grad)
        if args.checkpoint_step == step + 1:
            middle = args.output.with_name(f"adapter-step-{args.checkpoint_step}")
            model.save_pretrained(middle, safe_serialization=True, save_embedding_layers=False)
            (middle / "README.md").unlink(missing_ok=True)
            middle_delta = (probe_logits() - initial_logits).abs().max().item()
            midpoint = {"steps": step + 1, "supervised_tokens": token_count,
                        "trained_logit_delta": middle_delta,
                        "loss": list(losses), "grad_norm": list(gradients)}
            model.train()

    trained = probe_logits()
    with model.disable_adapter():
        torch.testing.assert_close(probe_logits(), base_logits, rtol=0, atol=0)
    delta = (trained - initial_logits).abs().max().item()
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
    metrics = {"loss": losses, "grad_norm": gradients, "supervised_tokens": token_count,
               "trainable_parameters": sum(p.numel() for p in weights), "initial_logit_delta": initial_delta,
               "trained_logit_delta": delta, "reload_logit_delta": (reloaded - trained).abs().max().item()}
    if midpoint is not None:
        metrics["mid_checkpoint"] = midpoint
    if function_eval:
        tokenizer, rows = function_eval
        started = time.monotonic()
        with model.disable_adapter():
            baseline = standalone_answers(model, tokenizer, rows, device)
        learned = standalone_answers(model, tokenizer, rows, device)
        metrics["standalone_eval"] = {"mode": "decompressed_bf16", "base": baseline, "adapter": learned,
                                      "seconds": time.monotonic() - started}
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--steps", type=int, default=2)
    parser.add_argument("--max-length", type=int, default=2304)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--alpha", type=int, default=16)
    parser.add_argument("--preserve", type=Path)
    parser.add_argument("--function-eval", type=Path)
    parser.add_argument("--init-adapter", type=Path)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--ordered-standalone", action="store_true")
    parser.add_argument("--checkpoint-step", type=int)
    args = parser.parse_args()
    if not args.prepare_only and (not args.output or args.output.exists()):
        parser.error("training requires --output with a new directory name")
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    data = args.train.read_bytes()
    rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    examples = [encode_example(tokenizer, row, args.max_length) for row in rows]
    function_eval = None
    if args.function_eval:
        held = [json.loads(line) for line in args.function_eval.read_text().splitlines() if line]
        if (not 1 <= len(held) <= 4 or {r["instance_id"] for r in held} & {r["instance_id"] for r in rows} or
                any(r.get("source") != "benchmark-inspired-api" or r.get("review") != "ordinary-functional"
                    or r.get("split") != "holdout" or len(r["messages"]) != 1
                    or set(r["messages"][0]) != {"role", "content"} or r["messages"][0]["role"] != "user"
                    for r in held)):
            raise ValueError("Expected disjoint standalone functional holdout prompts")
        function_eval = (tokenizer, held)
    preservation = []
    if args.preserve:
        preserve_rows = [json.loads(line) for line in args.preserve.read_text().splitlines() if line]
        preservation = [encode_example(tokenizer, row, args.max_length) for row in preserve_rows]
        if not preservation or any(item[2] is not None for item in preservation):
            raise ValueError("Expected nonempty hard-target preservation rows")
    if not examples:
        raise ValueError("training data is empty")
    soft = [row for row in rows if row.get("objective") == "opd"]
    if args.ordered_standalone and (soft or any(row.get("objective") != "sft_function" for row in rows)
                                    or len({row["instance_id"] for row in rows}) != len(rows)):
        raise ValueError("An ordered standalone epoch requires distinct hard-target functions")
    if args.checkpoint_step is not None and (not args.ordered_standalone or not 1 <= args.checkpoint_step < args.steps):
        raise ValueError("An intermediate checkpoint requires an ordered standalone epoch")
    if soft and (len(soft) != len(rows) or len({row["policy_sha"] for row in soft}) != 1
                 or len({row.get("opd_loss", "reverse_kl") for row in soft}) != 1 or args.steps != 1):
        raise ValueError("OPD needs one frozen policy batch and one aggregate update")
    metrics = {"records": len(rows), "train_sha256": hashlib.sha256(data).hexdigest(),
               "template_sha256": hashlib.sha256(tokenizer.chat_template.encode()).hexdigest(),
               "tokenizer_sha256": hashlib.sha256((args.model / "tokenizer.json").read_bytes()).hexdigest(),
               "model_config_sha256": hashlib.sha256((args.model / "config.json").read_bytes()).hexdigest(),
               "max_tokens": max(len(ids) for ids, _, _ in examples),
               "max_supervised_tokens": max(len(positions) for _, positions, _ in examples)}
    if soft:
        metrics["opd_loss"] = soft[0].get("opd_loss", "reverse_kl")
    if not args.prepare_only:
        import torch

        if not 1 <= args.steps <= len(rows):
            parser.error("--steps must select between one example and one epoch")
        if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
            raise RuntimeError("training requires a BF16-capable GPU")
        torch.manual_seed(args.seed)
        rng = random.Random(args.seed)
        if soft:
            import re
            policy_sha, = {row["policy_sha"] for row in soft}
            if not re.fullmatch(r"[0-9a-f]{64}", policy_sha):
                raise ValueError("Expected a policy weight digest")
            policy = args.init_adapter / "adapter_model.safetensors" if args.init_adapter else args.model / "model.safetensors"
            actual = hashlib.sha256()
            with policy.open("rb") as stream:
                for block in iter(lambda: stream.read(8*1024**2), b""):
                    actual.update(block)
            if actual.hexdigest() != policy_sha:
                raise ValueError("OPD rollouts belong to another policy")
        if args.ordered_standalone:
            order = list(range(args.steps))
        elif soft or any(row.get("split") == "train" for row in rows):
            groups = {}
            for i, row in enumerate(rows):
                groups.setdefault(row["instance_id"], []).append(i)
            count = len(groups) if soft else args.steps
            if count > len(groups):
                parser.error("One update per distinct issue in a teacher-data epoch")
            order = [rng.choice(groups[key]) for key in rng.sample(list(groups), count)]
        else:
            order = rng.sample(range(len(rows)), args.steps)
        started = time.monotonic()
        model = load_base(args.model)
        metrics.update(fit(model, examples, order, args, torch.device("cuda", 0), preservation, function_eval))
        torch.cuda.synchronize()
        metrics.update({"steps": args.steps, "seed": args.seed, "lr": args.lr,
                        "trained_ids": [rows[i]["instance_id"] for i in order],
                        "seconds": time.monotonic() - started, "gpu": torch.cuda.get_device_name(0),
                        "peak_gpu_bytes": torch.cuda.max_memory_allocated(),
                        "versions": {p: version(p) for p in ("torch", "transformers", "peft", "compressed-tensors", "accelerate")}})
    print(json.dumps(metrics, allow_nan=False))


if __name__ == "__main__":
    main()
