"""Sample plain, reviewed standalone functions; no tools or repository access."""

import argparse
import ast
import hashlib
import json
import time
from pathlib import Path


def visible_function(text, name):
    code = text.strip()
    if code.startswith("```python\n") and code.endswith("```"):
        code = code[10:-3].strip()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    if (len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef) or
            tree.body[0].name != name or tree.body[0].decorator_list or
            any(isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.With, ast.AsyncWith,
                                  ast.Global, ast.Nonlocal)) for node in ast.walk(tree))):
        return None
    return code


def evaluate(args, rows, tokenizer, prompts):
    from vllm import LLM, SamplingParams

    if any(row.get("source") != "benchmark-functional-repair" for row in rows):
        raise ValueError("Expected fixed standalone benchmark repair prompts")
    options = {"enable_lora": True, "max_lora_rank": 8} if args.adapter else {}
    engine = LLM(model=str(args.model), max_model_len=4096, max_num_seqs=1,
                 enforce_eager=True, gpu_memory_utilization=0.80,
                 trust_remote_code=False, enable_prefix_caching=False, **options)
    if args.adapter:
        from vllm.lora.request import LoRARequest
        adapter = LoRARequest("functional-repair", 1, str(args.adapter))
    params = SamplingParams(temperature=0.0, max_tokens=768, seed=17)
    with args.output.open("w") as output:
        for i, (row, prompt) in enumerate(zip(rows, prompts, strict=True)):
            arms = [("base", None)]
            if args.adapter:
                arms += [("adapter", adapter)]
                if i % 2:
                    arms.reverse()
            for arm, request in arms:
                started = time.monotonic()
                response, = engine.generate([{"prompt_token_ids": prompt}], params,
                                            lora_request=request, use_tqdm=False)
                sample = response.outputs[0]
                entry_point = row.get("entry_point", row["instance_id"])
                code = visible_function(sample.text, entry_point)
                output.write(json.dumps({"instance_id": entry_point,
                                         "source_task": row["source_task"], "arm": arm,
                                         "text": sample.text, "code": code,
                                         "finish_reason": sample.finish_reason,
                                         "tokens": len(sample.token_ids),
                                         "seconds": time.monotonic() - started}) + "\n")
                output.flush()
    print(json.dumps({"evaluated": len(rows), "arms": 2 if args.adapter else 1}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--policy-sha", required=True)
    parser.add_argument("--evaluate", action="store_true")
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--sample-max-tokens", type=int, choices=(1536,))
    args = parser.parse_args()
    from transformers import AutoTokenizer
    from vllm import LLM, SamplingParams

    rows = [json.loads(line) for line in args.input.read_text().splitlines() if line]
    if not 1 <= len(rows) <= (48 if args.evaluate else 32) or any(
            row.get("source") not in {"synthetic-api", "benchmark-inspired-api", "benchmark-functional-repair"}
            or row.get("review") != "ordinary-functional"
            or row.get("split") not in {"train", "holdout"} or len(row["messages"]) != 1 or
            row["messages"][0]["role"] != "user" or set(row["messages"][0]) != {"role", "content"}
            for row in rows):
        raise ValueError("Expected reviewed, standalone text prompts")
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    template_sha = hashlib.sha256(tokenizer.chat_template.encode()).hexdigest()
    prompts = [tokenizer.encode(tokenizer.apply_chat_template(row["messages"], tokenize=False,
               add_generation_prompt=True, enable_thinking=False), add_special_tokens=False) for row in rows]
    if args.evaluate:
        if args.sample_max_tokens:
            raise ValueError("Deterministic evaluation keeps the fixed generation budget")
        evaluate(args, rows, tokenizer, prompts)
        return
    if any(row["split"] != "train" for row in rows):
        raise ValueError("Policy sampling requires training prompts")
    source_ids = [row.get("source_task", row["instance_id"]) for row in rows]
    if len(set(source_ids)) != len(rows):
        raise ValueError("Policy sampling requires distinct source tasks")
    max_tokens = 192
    if any(row["source"] == "benchmark-functional-repair" for row in rows):
        max_tokens = 768
    if any(row["source"] == "benchmark-inspired-api" for row in rows):
        max_tokens = 1024
    if args.sample_max_tokens:
        if any(row.get("benchmark") != "TACO" for row in rows) or any(len(p) + args.sample_max_tokens > 4096 for p in prompts):
            raise ValueError("Long sampling is limited to fitting, reviewed TACO functions")
        max_tokens = args.sample_max_tokens
    adapter = None
    options = {}
    if args.adapter:
        from vllm.lora.request import LoRARequest

        with (args.adapter / "adapter_model.safetensors").open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != args.policy_sha:
                raise ValueError("Requested policy digest differs from adapter weights")
        adapter = LoRARequest("functional-repair", 1, str(args.adapter))
        options = {"enable_lora": True, "max_lora_rank": 8}
    engine = LLM(model=str(args.model), max_model_len=4096, max_num_seqs=1, enforce_eager=True,
                 gpu_memory_utilization=0.80, logprobs_mode="raw_logprobs", max_logprobs=20,
                 trust_remote_code=False, enable_prefix_caching=False, **options)
    responses = engine.generate([{"prompt_token_ids": prompt} for prompt in prompts],
                                SamplingParams(temperature=1.0, top_p=1.0, top_k=-1,
                                               max_tokens=max_tokens, logprobs=20, seed=17),
                                lora_request=adapter, use_tqdm=False)
    with args.output.open("w") as output:
        for row, prompt, response in zip(rows, prompts, responses, strict=True):
            if list(response.prompt_token_ids) != prompt:
                raise ValueError("Actual prompt IDs differ")
            sample = response.outputs[0]
            tokens = list(sample.token_ids)
            scores = sample.logprobs
            if len(scores) != len(tokens):
                raise ValueError("Missing sampled probability positions")
            special = set(tokenizer.all_special_ids)
            end = next((i for i, token in enumerate(tokens) if token in special), len(tokens))
            entry_point = row.get("entry_point", row["instance_id"])
            code = visible_function(tokenizer.decode(tokens[:end], clean_up_tokenization_spaces=False), entry_point)
            positions = []
            for i, (token, score) in enumerate(zip(tokens[:end], scores[:end], strict=True)):
                if token not in score:
                    raise ValueError("Missing sampled token probability")
                positions.append({"position": len(prompt) + i, "token_ids": list(score),
                                  "logprobs": [float(value.logprob) for value in score.values()]})
            source_task = row.get("source_task", row["instance_id"])
            record = {**row, "instance_id": source_task, "source_task": source_task, "entry_point": entry_point,
                      "kind": "plain_function", "code": code, "input_ids": prompt + tokens[:end],
                      "prompt_length": len(prompt), "student_template_sha": template_sha,
                      "policy_sha": args.policy_sha, "student_top_logprobs": positions,
                      "finish_reason": sample.finish_reason, "raw_completion_ids": tokens}
            output.write(json.dumps(record, allow_nan=False) + "\n")
            output.flush()
    print(json.dumps({"sampled": len(rows)}), flush=True)


if __name__ == "__main__":
    main()
