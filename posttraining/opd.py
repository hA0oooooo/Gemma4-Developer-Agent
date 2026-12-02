"""Shared sparse cross-tokenizer distillation math and token scoring contract."""

import argparse
import hashlib
import json
import math
import time
from pathlib import Path


def shared_candidates(student_tokenizer, teacher_tokenizer, student_prefix, teacher_prefix,
                      candidate_ids):
    """Use contextual decode increments, excluding specials and ambiguous mappings."""
    student_text = student_tokenizer.decode(student_prefix, clean_up_tokenization_spaces=False)
    teacher_text = teacher_tokenizer.decode(teacher_prefix, clean_up_tokenization_spaces=False)
    result = []
    specials = set(student_tokenizer.all_special_ids)
    teacher_specials = set(teacher_tokenizer.all_special_ids)
    seen = set()
    for sid in candidate_ids:
        if sid in specials:
            continue
        updated = student_tokenizer.decode(student_prefix + [sid], clean_up_tokenization_spaces=False)
        if not updated.startswith(student_text):
            continue
        suffix = updated[len(student_text):]
        if not suffix or "\ufffd" in suffix or suffix in seen:
            continue
        ids = teacher_tokenizer.encode(teacher_text + suffix, add_special_tokens=False)
        if not ids or ids[:-1] != teacher_prefix or ids[-1] in teacher_specials:
            continue
        if teacher_tokenizer.decode(ids, clean_up_tokenization_spaces=False) != teacher_text + suffix:
            continue
        seen.add(suffix)
        result.append((sid, ids[-1], suffix))
    return result


def conditional_reverse_kl(student_logits, teacher_logprobs):
    import torch

    p = torch.log_softmax(student_logits.float(), dim=-1)
    q = torch.log_softmax(teacher_logprobs.float(), dim=-1)
    return (p.exp() * (p - q)).sum(dim=-1).mean()


def retained_mass(logprobs):
    return sum(math.exp(value) for value in logprobs)


def score_candidates(engine, prefix_ids, token_ids, *, strict_prompt=False):
    """Score requested IDs by reading the actual appended prompt token logprob."""
    from vllm import SamplingParams

    requests = [{"prompt_token_ids": prefix_ids + [token]} for token in token_ids]
    replies = engine.generate(requests, SamplingParams(max_tokens=1, temperature=1.0, top_p=1.0, top_k=-1,
                                                        prompt_logprobs=0, detokenize=False), use_tqdm=False)
    result = []
    for token, reply in zip(token_ids, replies, strict=True):
        if strict_prompt and (list(reply.prompt_token_ids) != prefix_ids + [token]
                              or len(reply.prompt_logprobs) != len(prefix_ids) + 1):
            raise ValueError("Serial teacher reply differs from its exact appended prompt")
        item = reply.prompt_logprobs[-1][token]
        value = float(item.logprob)
        if not math.isfinite(value) or value > 0:
            raise ValueError("Invalid teacher log probability")
        result.append(value)
    return result


def score_batched_states(engine, states, max_length, batch_size):
    """Score exact appended tokens concurrently, keeping requests bounded."""
    from vllm import SamplingParams

    params = SamplingParams(max_tokens=1, temperature=1.0, top_p=1.0, top_k=-1,
                            prompt_logprobs=0, detokenize=False)
    result = [[] for _ in states]
    pending = []

    def flush():
        requests = [{"prompt_token_ids": ids} for _, ids in pending]
        replies = engine.generate(requests, params, use_tqdm=False)
        for (index, ids), reply in zip(pending, replies, strict=True):
            if list(reply.prompt_token_ids) != ids or len(reply.prompt_logprobs) != len(ids):
                raise ValueError("Batched teacher reply differs from its exact appended prompt")
            value = float(reply.prompt_logprobs[-1][ids[-1]].logprob)
            if not math.isfinite(value) or value > 0:
                raise ValueError("Invalid batched teacher log probability")
            result[index].append(value)
        pending.clear()

    for index, state in enumerate(states):
        prefix = state["teacher_prefix_ids"]
        if not prefix or len(prefix) + 2 > max_length:
            raise ValueError("Appended teacher prompt exceeds the scored model context")
        for token in state["teacher_ids"]:
            pending.append((index, prefix + [token]))
            if len(pending) == batch_size:
                flush()
    if pending:
        flush()
    return result


def code_span(tokenizer, row, opening, closing):
    options = dict(tools=row["tools"], enable_thinking=True, tokenize=False)
    full = tokenizer.apply_chat_template(row["messages"], **options)
    history = tokenizer.apply_chat_template(row["messages"][:-1], add_generation_prompt=True,
                                            **options)
    code = row["messages"][-1]["tool_calls"][0]["function"]["arguments"]["new_string"]
    marker = opening + code + closing
    if not full.startswith(history) or full[len(history):].count(marker) != 1:
        raise ValueError("Cannot locate exact native replacement code")
    begin = len(history) + full[len(history):].index(marker) + len(opening)
    encoded = tokenizer(full, add_special_tokens=False, return_offsets_mapping=True)
    return encoded["input_ids"], encoded["offset_mapping"], begin, code


def prepare_positions(row, student, teacher):
    """Map native student sample positions onto teacher-forced code prefixes.

    The sample's actual input IDs and raw pre-update probabilities are supplied
    by the collector. Retokenized or edited student output is rejected.
    """
    if row.get("kind") == "plain_function":
        return prepare_function_positions(row, student, teacher)
    actual = row["input_ids"]
    prompt_length = row["prompt_length"]
    prompt = student.apply_chat_template(row["messages"][:-1], tools=row["tools"],
                                         enable_thinking=True, add_generation_prompt=True, tokenize=False)
    if student.encode(prompt, add_special_tokens=False) != actual[:prompt_length]:
        raise ValueError("Recorded student prompt differs from the visible native history")
    completion = student.decode(actual[prompt_length:], clean_up_tokenization_spaces=False)
    code = row["messages"][-1]["tool_calls"][0]["function"]["arguments"]["new_string"]
    marker = 'new_string:<|"|>' + code + '<|"|>'
    if completion.count(marker) != 1:
        raise ValueError("Recorded completion does not contain an unambiguous code span")
    sbegin = completion.index(marker) + len('new_string:<|"|>')
    tid, toffsets, tbegin, tcode = code_span(teacher, row, "<parameter=new_string>\n",
                                            "\n</parameter>")
    if code != tcode:
        raise ValueError("Student and teacher code spans differ")
    teacher_starts = {left-tbegin: i for i, (left, right) in enumerate(toffsets)
                      if tbegin <= left < right <= tbegin+len(code)}
    positions = []
    for entry in row["student_top_logprobs"]:
        index = entry["position"]
        if not prompt_length <= index < len(actual):
            raise ValueError("Student logprob position is outside the recorded sequence")
        before = student.decode(actual[prompt_length:index], clean_up_tokenization_spaces=False)
        after = student.decode(actual[prompt_length:index+1], clean_up_tokenization_spaces=False)
        if not completion.startswith(after) or not after.startswith(before):
            continue
        offset, end = len(before)-sbegin, len(after)-sbegin
        tindex = teacher_starts.get(offset)
        if (not 0 < offset < end <= len(code) or tindex is None or
                toffsets[tindex][1]-tbegin != end):
            continue
        shared = code[:offset]
        if not student.decode(actual[:index], clean_up_tokenization_spaces=False).endswith(shared):
            continue
        if not teacher.decode(tid[:tindex], clean_up_tokenization_spaces=False).endswith(shared):
            continue
        positions.append({"position": index, "teacher_prefix_ids": tid[:tindex],
                          "code_prefix": shared, "student_candidate_ids": entry["token_ids"],
                          "student_logprobs": entry["logprobs"]})
    return {**row, "positions": positions,
            "student_template_sha": hashlib.sha256(student.chat_template.encode()).hexdigest()}


def prepare_function_positions(row, student, teacher):
    messages = row["messages"]
    if len(messages) != 1 or messages[0]["role"] != "user" or set(messages[0]) != {"role", "content"}:
        raise ValueError("A standalone sample has one plain user message")
    actual, start = row["input_ids"], row["prompt_length"]
    options = dict(tokenize=False, add_generation_prompt=True, enable_thinking=False)
    prompt = student.apply_chat_template(messages, **options)
    if student.encode(prompt, add_special_tokens=False) != actual[:start]:
        raise ValueError("Recorded standalone prompt differs")
    completion = student.decode(actual[start:], clean_up_tokenization_spaces=False)
    code = row["code"]
    if not code or completion.count(code) != 1:
        raise ValueError("Standalone code must occur exactly once in the sample")
    begin = completion.index(code)
    teacher_prompt = teacher.apply_chat_template(messages, **options)
    encoded = teacher(teacher_prompt + completion, add_special_tokens=False, return_offsets_mapping=True)
    tid, offsets = encoded["input_ids"], encoded["offset_mapping"]
    tbegin = len(teacher_prompt) + begin
    teacher_starts = {left - tbegin: i for i, (left, right) in enumerate(offsets)
                      if tbegin <= left < right <= tbegin + len(code)}
    positions = []
    for entry in row["student_top_logprobs"]:
        index = entry["position"]
        if not start <= index < len(actual):
            raise ValueError("Standalone sample logprob outside completion")
        before = student.decode(actual[start:index], clean_up_tokenization_spaces=False)
        after = student.decode(actual[start:index+1], clean_up_tokenization_spaces=False)
        offset, end = len(before) - begin, len(after) - begin
        tindex = teacher_starts.get(offset)
        if (not completion.startswith(after) or not after.startswith(before) or
                not 0 < offset < end <= len(code) or tindex is None or offsets[tindex][1] - tbegin != end):
            continue
        shared = code[:offset]
        if (not student.decode(actual[:index], clean_up_tokenization_spaces=False).endswith(shared) or
                not teacher.decode(tid[:tindex], clean_up_tokenization_spaces=False).endswith(shared)):
            continue
        positions.append({"position": index, "teacher_prefix_ids": tid[:tindex], "code_prefix": shared,
                          "student_candidate_ids": entry["token_ids"], "student_logprobs": entry["logprobs"]})
    return {**row, "positions": positions}


def score_row(row, student, teacher, engine):
    """Attach teacher scores to supplied student rollout positions with matching code prefixes."""
    if row["split"] != "train" or row["review"] != "ordinary-functional":
        raise ValueError("OPD requires a reviewed training example")
    ids = row["input_ids"]
    if hashlib.sha256(student.chat_template.encode()).hexdigest() != row["student_template_sha"]:
        raise ValueError("Student template differs")
    row = prepare_positions(row, student, teacher)
    positions = []
    for state in row["positions"]:
        index = state["position"]
        if not 0 < index < len(ids):
            raise ValueError("Prediction position out of bounds")
        student_prefix = ids[:index]
        teacher_prefix = state["teacher_prefix_ids"]
        st = student.decode(student_prefix, clean_up_tokenization_spaces=False)
        tt = teacher.decode(teacher_prefix, clean_up_tokenization_spaces=False)
        code_prefix = state["code_prefix"]
        if not code_prefix or not st.endswith(code_prefix) or not tt.endswith(code_prefix):
            continue
        selected = shared_candidates(student, teacher, student_prefix, teacher_prefix,
                                     state["student_candidate_ids"])
        # Strict position: the actually sampled token must have a one-to-one mapping.
        if len(selected) < 2 or ids[index] not in {item[0] for item in selected}:
            continue
        student_logprobs = dict(zip(state["student_candidate_ids"], state["student_logprobs"], strict=True))
        if any(not math.isfinite(v) or v > 0 for v in student_logprobs.values()):
            raise ValueError("Expected raw student log probabilities")
        candidates = sorted(selected, key=lambda item: student_logprobs[item[0]], reverse=True)[:16]
        teacher_ids = [item[1] for item in candidates]
        logits = score_candidates(engine, teacher_prefix, teacher_ids)
        positions.append({"position": index, "student_ids": [item[0] for item in candidates],
                          "teacher_ids": teacher_ids, "teacher_logprobs": logits,
                          "student_mass": retained_mass([student_logprobs[item[0]] for item in candidates]),
                          "teacher_mass": retained_mass(logits)})
    return {**{key: row[key] for key in ("instance_id", "input_ids", "student_template_sha",
                                       "policy_sha", "split")}, "objective": "opd", "positions": positions,
            "teacher_template_sha": hashlib.sha256(teacher.chat_template.encode()).hexdigest(),
            "requested_positions": len(row["positions"])}


def evenly_spaced(states, limit=64):
    if limit <= 1:
        return states[:limit]
    if len(states) <= limit:
        return states
    return [states[i * (len(states) - 1) // (limit - 1)] for i in range(limit)]


def fast_rows(rows, student, teacher, *, position_limit=64, wave_limit=None):
    """Prepare the same bounded, plain-function prefixes for both scorers."""
    from functional_repair import checked

    student_sha = hashlib.sha256(student.chat_template.encode()).hexdigest()
    teacher_sha = hashlib.sha256(teacher.chat_template.encode()).hexdigest()
    prepared, parents, sources = [], set(), set()
    for original in rows:
        if (original.get("kind") != "plain_function" or original.get("review") != "ordinary-functional"
                or original.get("split") != "train" or original.get("source") not in {
                    "benchmark-functional-repair", "benchmark-inspired-api", "synthetic-api"}
                or original.get("tools")):
            raise ValueError("Fast OPD accepts only reviewed standalone training functions")
        if original["student_template_sha"] != student_sha:
            raise ValueError("Student template differs")
        source = original["source_task"]
        parent = original.get("parent_task", source)
        if not source or source in sources or not parent or parent in parents:
            raise ValueError("Fast OPD requires distinct source and parent tasks")
        parents.add(parent)
        sources.add(source)
        metadata = {key: original[key] for key in ("input_ids", "student_template_sha", "policy_sha", "split")}
        metadata.update(instance_id=source, source_task=source, parent_task=parent,
                        entry_point=original.get("entry_point", original["instance_id"]),
                        kind="plain_function", source=original["source"], review=original["review"],
                        objective="opd", teacher_template_sha=teacher_sha,
                        raw_positions=len(original["student_top_logprobs"]), requested_positions=0,
                        student_mass_positions=0, selected_positions=0)
        try:
            checked(original.get("code") or "", metadata["entry_point"],
                    allow_splitlines=original.get("benchmark") == "TACO")
        except (SyntaxError, ValueError, TypeError):
            metadata["skipped"] = "no_admissible_function"
            prepared.append((metadata, []))
            continue
        row = prepare_function_positions(original, student, teacher)
        metadata["requested_positions"] = len(row["positions"])
        ids = row["input_ids"]
        states = []
        for state in row["positions"]:
            index = state["position"]
            student_prefix, teacher_prefix = ids[:index], state["teacher_prefix_ids"]
            raw = dict(zip(state["student_candidate_ids"], state["student_logprobs"], strict=True))
            if len(raw) != len(state["student_candidate_ids"]) or any(not math.isfinite(v) or v > 0 for v in raw.values()):
                raise ValueError("Expected distinct candidates and raw student log probabilities")
            selected = shared_candidates(student, teacher, student_prefix, teacher_prefix,
                                         state["student_candidate_ids"])
            sampled = next((item for item in selected if item[0] == ids[index]), None)
            if len(selected) < 2 or sampled is None:
                continue
            candidates = sorted(selected, key=lambda item: raw[item[0]], reverse=True)[:16]
            if sampled not in candidates:
                candidates[-1] = sampled
            mass = retained_mass([raw[item[0]] for item in candidates])
            if not 0 <= mass <= 1.00001:
                raise ValueError("Invalid raw student probability mass")
            if mass < 0.8:
                continue
            states.append({"position": index, "teacher_prefix_ids": teacher_prefix,
                           "student_ids": [item[0] for item in candidates],
                           "teacher_ids": [item[1] for item in candidates], "student_mass": mass})
        metadata["student_mass_positions"] = len(states)
        states = evenly_spaced(sorted(states, key=lambda s: s["position"]), position_limit)
        if len({s["position"] for s in states}) != len(states):
            raise ValueError("Repeated student position")
        metadata["selected_positions"] = len(states)
        prepared.append((metadata, states))
    if wave_limit and sum(len(states) for _, states in prepared) > wave_limit:
        # Allocate the total limit in rounds so each distinct parent has a share.
        quotas = [0] * len(prepared)
        remaining = wave_limit
        while remaining:
            for i, (_, states) in enumerate(prepared):
                if remaining and quotas[i] < len(states):
                    quotas[i] += 1
                    remaining -= 1
        prepared = [({**row, "selected_positions": quota}, evenly_spaced(states, quota))
                    for (row, states), quota in zip(prepared, quotas, strict=True)]
    return prepared


def causal_scores(model, states, device, max_length):
    """Read next-token probabilities for all prefixes from one causal forward."""
    import torch

    if not states:
        return []
    longest = max((state["teacher_prefix_ids"] for state in states), key=len)
    prefixes = [state["teacher_prefix_ids"] for state in states]
    lengths = [len(prefix) for prefix in prefixes]
    if (len(longest) > max_length or min(lengths) < 1 or len(lengths) != len(set(lengths))
            or any(prefix != longest[:len(prefix)] for prefix in prefixes)):
        raise ValueError("Teacher states are not distinct causal prefixes of one bounded sequence")
    ids = torch.tensor([longest], device=device, dtype=torch.long)
    predict = torch.tensor([length - 1 for length in lengths], device=device, dtype=torch.long)
    with torch.inference_mode():
        logits = model(input_ids=ids, use_cache=False, logits_to_keep=predict).logits[0].float()
        if logits.ndim != 2 or logits.shape[0] != len(states):
            raise ValueError("Model must return only the selected prediction positions")
        denominator = torch.logsumexp(logits, dim=-1)
        return [(logits[i, state["teacher_ids"]] - denominator[i]).tolist()
                for i, state in enumerate(states)]


def scored_position(state, values):
    if (len(values) != len(state["teacher_ids"]) or len(set(state["teacher_ids"])) != len(values)
            or any(not math.isfinite(value) or value > 0 for value in values)):
        raise ValueError("Invalid teacher log probabilities")
    mass = retained_mass(values)
    if mass > 1.00001:
        raise ValueError("Invalid raw teacher probability mass")
    return {**{key: value for key, value in state.items() if key != "teacher_prefix_ids"},
            "teacher_logprobs": values, "teacher_mass": mass}


def validation_keys(prepared):
    keys = [(row["instance_id"], state["position"]) for row, states in prepared for state in states]
    if len(keys) < 64:
        raise ValueError("Fast scorer validation requires at least 64 matched positions")
    return set(sorted(keys, key=lambda key: hashlib.sha256(f"{key[0]}:{key[1]}".encode()).digest())[:64])


def reference_check(reference, actual, expected, fast_versions):
    def index(rows):
        result = {(r["instance_id"], r["position"]): r for r in rows}
        if len(result) != len(rows) or set(result) != expected:
            raise ValueError("Fast and slow scorers did not use the same validation positions")
        return result

    slow, fast = index(reference["positions"]), index(actual)
    differences, mass_differences, rank_disagreements = [], [], 0
    for key, old in slow.items():
        new = fast[key]
        for field in ("student_ids", "teacher_ids", "student_mass"):
            if old[field] != new[field]:
                raise ValueError("Validation candidate sets or input probabilities differ")
        pairs = list(zip(old["teacher_logprobs"], new["teacher_logprobs"], strict=True))
        differences.extend(abs(a - b) for a, b in pairs)
        mass_differences.append(abs(old["teacher_mass"] - new["teacher_mass"]))
        old_order = sorted(range(len(pairs)), key=lambda i: pairs[i][0], reverse=True)
        new_order = sorted(range(len(pairs)), key=lambda i: pairs[i][1], reverse=True)
        first, second = old_order[:2]
        distinct_first = pairs[first][0] - pairs[second][0] > 0.03
        distinct_second = len(pairs) > 2 and pairs[second][0] - pairs[old_order[2]][0] > 0.03
        if ((distinct_first and (new_order[0] != first or pairs[first][1] <= pairs[second][1]))
                or (distinct_first and distinct_second and new_order[1] != second)):
            rank_disagreements += 1
    max_delta, max_mass = max(differences), max(mass_differences)
    passed = max_delta <= 0.03 and max_mass <= 0.01 and not rank_disagreements
    return {"status": "passed" if passed else "failed", "positions": len(expected),
            "candidate_probabilities": len(differences), "max_logprob_delta": max_delta,
            "max_mass_delta": max_mass, "rank_disagreements": rank_disagreements,
            "slow_versions": reference["versions"], "fast_versions": fast_versions,
            "slow_score_seconds": reference["score_seconds"], "fast_positions": actual}


def one_rocm_device():
    return rocm_devices(1)


def rocm_devices(count):
    import torch

    if (not torch.version.hip or torch.cuda.device_count() != count
            or any("MI308X" not in torch.cuda.get_device_name(i).upper() for i in range(count))):
        raise RuntimeError(f"Expected {count} visible MI308X devices")
    return torch


def qwen_fast_model(path):
    from transformers import Qwen3_5ForConditionalGeneration

    config = json.loads((path / "config.json").read_text())
    if (config.get("architectures") != ["Qwen3_5ForConditionalGeneration"]
            or config.get("quantization_config") or config["text_config"]["hidden_size"] != 5120
            or config["text_config"]["num_hidden_layers"] != 64):
        raise ValueError("Fast scorer expects the pinned dense Qwen27 checkpoint")
    torch = one_rocm_device()
    model = Qwen3_5ForConditionalGeneration.from_pretrained(path, local_files_only=True,
                        dtype=torch.bfloat16, attn_implementation="sdpa").to("cuda:0").eval()
    return model, torch


def run_fast(args, prepared):
    from importlib.metadata import version

    model, torch = qwen_fast_model(args.teacher)
    versions = {package: version(package) for package in ("transformers", "torch")}
    expected = validation_keys(prepared) if args.compare_reference else set()
    scored, validation = [], []
    started = time.monotonic()
    for row, states in prepared:
        values = causal_scores(model, states, "cuda:0", args.max_model_len)
        positions = [scored_position(state, value) for state, value in zip(states, values, strict=True)]
        for position in positions:
            if (row["instance_id"], position["position"]) in expected:
                validation.append({"instance_id": row["instance_id"], **position})
        scored.append({**row, "positions": [s for s in positions if s["teacher_mass"] >= 0.8]})
    score_seconds = time.monotonic() - started
    if expected:
        reference = json.loads(args.compare_reference.read_text())
        check = reference_check(reference, validation, expected, versions)
        args.validation_output.write_text(json.dumps(check, allow_nan=False) + "\n")
        if check["status"] != "passed":
            raise ValueError("Fast scorer differs from the slow probability reference")
    write_scored(args, prepared, scored, versions, score_seconds, torch.cuda.max_memory_allocated())


def write_scored(args, prepared, scored, versions, score_seconds, peak_gpu_bytes, *,
                 allow_empty=False, invalid_teacher_mass=0):
    if not allow_empty and not any(row["positions"] for row in scored):
        raise ValueError("No positions pass the dual probability mass gate")
    args.output.write_text("".join(json.dumps(row, allow_nan=False) + "\n"
                                  for row in scored if row["positions"]))
    summary = {"rows": len(scored), "rows_scored": sum(bool(r["positions"]) for r in scored),
               "raw_positions": sum(r["raw_positions"] for r in scored),
               "requested_positions": sum(r["requested_positions"] for r in scored),
               "student_mass_positions": sum(r["student_mass_positions"] for r in scored),
               "selected_positions": sum(r["selected_positions"] for r in scored),
               "scored_positions": sum(len(r["positions"]) for r in scored),
               "scored_candidates": sum(len(s["teacher_ids"]) for _, states in prepared for s in states),
               "retained_candidates": sum(len(s["teacher_ids"]) for r in scored for s in r["positions"]),
               "rows_skipped": sum("skipped" in r for r in scored),
               "invalid_teacher_mass_positions": invalid_teacher_mass,
               "score_seconds": score_seconds, "peak_gpu_bytes": peak_gpu_bytes,
               "versions": versions}
    args.output.with_name("scoring.json").write_text(json.dumps(summary, allow_nan=False) + "\n")
    print(json.dumps(summary), flush=True)


def teacher_evaluate(args, teacher, engine):
    """Generate the teacher's standalone answers without changing scorer inputs."""
    from functional_repair import checked, code_text
    from vllm import SamplingParams

    rows = [json.loads(line) for line in args.teacher_eval.read_text().splitlines() if line]
    if not 1 <= len(rows) <= 16:
        raise ValueError("Teacher evaluation accepts 1–16 reviewed standalone prompts")
    sources, inputs = set(), []
    for row in rows:
        messages = row["messages"]
        source = row["source_task"]
        name = row.get("entry_point", row["instance_id"])
        if (not source or source in sources or not name.isidentifier() or name.startswith("__")
                or row.get("review") != "ordinary-functional" or row.get("split") != "train"
                or row.get("source") not in {"benchmark-functional-repair", "benchmark-inspired-api", "synthetic-api"}
                or row.get("tools") or len(messages) != 1 or messages[0].get("role") != "user"
                or set(messages[0]) != {"role", "content"} or not isinstance(messages[0]["content"], str)):
            raise ValueError("Teacher evaluation requires distinct reviewed standalone training prompts")
        sources.add(source)
        prompt = teacher.apply_chat_template(messages, tokenize=False, add_generation_prompt=True, enable_thinking=False)
        ids = teacher.encode(prompt, add_special_tokens=False)
        if len(ids) + 768 > args.max_model_len:
            raise ValueError("Teacher evaluation prompt exceeds bounded generation context")
        inputs.append((source, name, ids))
    params = SamplingParams(max_tokens=768, temperature=0.0, top_p=1.0, top_k=-1, seed=17)
    with args.teacher_eval_output.open("w") as stream:
        for source, name, ids in inputs:
            started = time.monotonic()
            reply, = engine.generate([{"prompt_token_ids": ids}], params, use_tqdm=False)
            seconds = time.monotonic() - started
            if list(reply.prompt_token_ids) != ids:
                raise ValueError("Teacher evaluation did not receive the frozen native prompt tokens")
            generated, = reply.outputs
            code = code_text(generated.text)
            try:
                checked(code, name)
            except (SyntaxError, ValueError, TypeError):
                code = None
            stream.write(json.dumps({"source_task": source, "instance_id": name, "entry_point": name,
                                     "arm": "teacher", "text": generated.text, "code": code,
                                     "finish_reason": generated.finish_reason, "tokens": len(generated.token_ids),
                                     "seconds": seconds}, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()


def require_batched_validation(prior, batch_size):
    gate = prior.get("validation", {})
    if (prior.get("status") != "passed" or prior.get("teacher") != "Qwen3.8-27B"
            or prior.get("tp") != 1 or prior.get("scorer") != "vllm-batched"
            or prior.get("batch_size") != batch_size or gate.get("status") != "passed"
            or gate.get("positions") != 64 or not 0 <= gate.get("max_logprob_delta", float("inf")) <= 0.03
            or not 0 <= gate.get("max_mass_delta", float("inf")) <= 0.01 or gate.get("rank_disagreements") != 0):
        raise ValueError("Prior receipt does not qualify this Qwen27 batch size")


def run_batched(args, prepared, engine, teacher=None):
    from importlib.metadata import version
    from vllm import __version__ as vllm_version

    versions = {"vllm": vllm_version, "torch": version("torch"), "transformers": version("transformers")}
    if args.validated_receipt:
        prior = json.loads(args.validated_receipt.read_text())
        require_batched_validation(prior, args.batch_size)
        if prior["scoring"]["versions"] != versions:
            raise ValueError("Teacher evaluation backend differs from its passed numerical receipt")
    expected = validation_keys(prepared) if args.compare_reference else set()
    cached = {}
    started = time.monotonic()
    if expected:
        reference = json.loads(args.compare_reference.read_text())
        if reference["versions"] != versions:
            raise ValueError("Batched vLLM backend differs from the saved slow reference")
        selected = [(row["instance_id"], state) for row, states in prepared for state in states
                    if (row["instance_id"], state["position"]) in expected]
        values = score_batched_states(engine, [state for _, state in selected], args.max_model_len, args.batch_size)
        actual = [{"instance_id": key, **scored_position(state, value)}
                  for (key, state), value in zip(selected, values, strict=True)]
        check = reference_check(reference, actual, expected, versions)
        check.update(batch_size=args.batch_size, batched_validation_seconds=time.monotonic() - started)
        args.validation_output.write_text(json.dumps(check, allow_nan=False) + "\n")
        if check["status"] != "passed":
            raise ValueError("Batched scorer differs from the slow probability reference")
        cached = {(row["instance_id"], row["position"]): row for row in actual}
    teacher_seconds = 0.0
    if args.teacher_eval:
        probe_started = time.monotonic()
        teacher_evaluate(args, teacher, engine)
        teacher_seconds = time.monotonic() - probe_started
    scored = []
    for row, states in prepared:
        source = row["instance_id"]
        pending = [state for state in states if (source, state["position"]) not in cached]
        values = score_batched_states(engine, pending, args.max_model_len, args.batch_size)
        positions = {state["position"]: scored_position(state, value)
                     for state, value in zip(pending, values, strict=True)}
        for state in states:
            key = (source, state["position"])
            if key in cached:
                positions[state["position"]] = {k: v for k, v in cached[key].items() if k != "instance_id"}
        scored.append({**row, "positions": [positions[s["position"]] for s in states
                                             if positions[s["position"]]["teacher_mass"] >= 0.8]})
    # vLLM runs in a worker process. The driver allocator peak is not its GPU usage.
    write_scored(args, prepared, scored, versions, time.monotonic() - started - teacher_seconds, None)


def run_serial(args, prepared, engine, teacher):
    from importlib.metadata import version
    from vllm import __version__ as vllm_version

    versions = {"vllm": vllm_version, "torch": version("torch"), "transformers": version("transformers")}
    if args.teacher_eval:
        teacher_evaluate(args, teacher, engine)
    scored, invalid_mass = [], 0
    started = time.monotonic()
    validation = None
    if args.tensor_parallel_size == 4:
        expected = validation_keys(prepared)
        actual, reference = [], []
        for row, states in prepared:
            for state in states:
                if (row["instance_id"], state["position"]) not in expected:
                    continue
                prefix = state["teacher_prefix_ids"]
                candidates = state["teacher_ids"]
                batch = score_candidates(engine, prefix, candidates, strict_prompt=True)
                single = [score_candidates(engine, prefix, [token], strict_prompt=True)[0] for token in candidates]
                key = row["instance_id"]
                actual.append({"instance_id": key, **scored_position(state, batch)})
                reference.append({"instance_id": key, **scored_position(state, single)})
        validation = reference_check({"positions": reference, "versions": versions, "score_seconds": time.monotonic() - started}, actual, expected, versions)
        validation.pop("fast_positions")
        args.output.with_name("serial-validation.json").write_text(json.dumps(validation, allow_nan=False) + "\n")
        if validation["status"] != "passed":
            raise ValueError("Flash-Next serial score differs from individual exact requests")
    for row, states in prepared:
        positions = []
        for state in states:
            prefix = state["teacher_prefix_ids"]
            if not prefix or len(prefix) + 2 > args.max_model_len:
                raise ValueError("Appended serial teacher prompt exceeds model context")
            values = score_candidates(engine, prefix, state["teacher_ids"], strict_prompt=True)
            if retained_mass(values) > 1.00001:
                invalid_mass += 1
                continue
            position = scored_position(state, values)
            if position["teacher_mass"] >= 0.8:
                positions.append(position)
        scored.append({**row, "positions": positions})
    write_scored(args, prepared, scored, versions, time.monotonic() - started, None,
                 allow_empty=True, invalid_teacher_mass=invalid_mass)


def run_slow_validation(args, prepared, engine):
    from importlib.metadata import version
    from vllm import __version__ as vllm_version

    expected = validation_keys(prepared)
    positions = []
    started = time.monotonic()
    for row, states in prepared:
        for state in states:
            if (row["instance_id"], state["position"]) in expected:
                values = score_candidates(engine, state["teacher_prefix_ids"], state["teacher_ids"])
                positions.append({"instance_id": row["instance_id"], **scored_position(state, values)})
    args.output.write_text(json.dumps({"positions": positions, "score_seconds": time.monotonic() - started,
                          "versions": {"vllm": vllm_version, "torch": version("torch"),
                                       "transformers": version("transformers")}}, allow_nan=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--student-tokenizer", type=Path, required=True)
    parser.add_argument("--teacher", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path)
    source.add_argument("--probe", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tensor-parallel-size", type=int, default=4)
    parser.add_argument("--max-model-len", type=int, default=8192)
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.65)
    parser.add_argument("--prepare-only", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fast", action="store_true")
    mode.add_argument("--batched", action="store_true", help="Concurrent raw vLLM appended-token scoring")
    mode.add_argument("--serial", action="store_true", help="Exact single-sequence raw vLLM scoring")
    mode.add_argument("--slow-validation", action="store_true")
    parser.add_argument("--batch-size", type=int, choices=(2, 4, 8, 16, 32), default=16)
    parser.add_argument("--serial-wave-positions", type=int, choices=(64, 512, 576), default=512)
    parser.add_argument("--serial-parent-positions", type=int, choices=(32, 40), default=32)
    parser.add_argument("--compare-reference", type=Path)
    parser.add_argument("--validation-output", type=Path)
    parser.add_argument("--validated-receipt", type=Path)
    parser.add_argument("--teacher-eval", type=Path)
    parser.add_argument("--teacher-eval-output", type=Path)
    args = parser.parse_args()
    flash_serial = args.serial and args.tensor_parallel_size == 4
    if ((args.fast or args.batched or args.serial or args.slow_validation) and (args.probe or args.tensor_parallel_size != 1 and not flash_serial)
            or bool(args.compare_reference) != bool(args.validation_output)
            or args.compare_reference and not (args.fast or args.batched)):
        parser.error("Scoped scoring requires a supported tensor-parallel size, explicit input and paired reference/output paths")
    if (bool(args.teacher_eval) != bool(args.teacher_eval_output)
            or args.teacher_eval and not (args.serial or args.batched and (args.compare_reference or args.validated_receipt))
            or args.validated_receipt and (not args.batched or not args.teacher_eval or args.compare_reference)):
        parser.error("Teacher evaluation requires exact serial scoring or a numerically qualified batched scorer")
    from transformers import AutoTokenizer
    student = AutoTokenizer.from_pretrained(args.student_tokenizer, local_files_only=True)
    teacher = AutoTokenizer.from_pretrained(args.teacher, local_files_only=True)
    rows = [json.loads(line) for line in args.input.read_text().splitlines() if line] if args.input else []
    if args.fast or args.batched or args.serial or args.slow_validation:
        if not 1 <= len(rows) <= 32:
            raise ValueError("Fast scoring accepts one bounded batch of 1–32 source tasks")
        prepared = fast_rows(rows, student, teacher, position_limit=args.serial_parent_positions, wave_limit=args.serial_wave_positions) if args.serial else fast_rows(rows, student, teacher)
        if args.prepare_only:
            print(json.dumps({"rows": len(rows), "selected_positions": sum(len(states) for _, states in prepared)}))
            return
        if args.fast:
            run_fast(args, prepared)
            return
        rocm_devices(args.tensor_parallel_size)
    if args.prepare_only:
        print(json.dumps({"rows": len(rows), "teacher_vocab": len(teacher), "student_vocab": len(student)}))
        return
    from vllm import LLM
    engine = LLM(model=str(args.teacher), tensor_parallel_size=args.tensor_parallel_size,
                 max_model_len=args.max_model_len, trust_remote_code=False,
                 distributed_executor_backend="mp", dtype="bfloat16", enforce_eager=True,
                 max_num_seqs=args.batch_size if args.batched else 1, gpu_memory_utilization=args.gpu_memory_utilization,
                 enable_prefix_caching=False, logprobs_mode="raw_logprobs",
                 max_logprobs=1)
    if args.slow_validation:
        run_slow_validation(args, prepared, engine)
        return
    if args.batched:
        run_batched(args, prepared, engine, teacher)
        return
    if args.serial:
        run_serial(args, prepared, engine, teacher)
        return
    if args.probe:
        ids = teacher.encode("def format_label(value):\n    return", add_special_tokens=False)
        candidates = []
        for suffix in (" value", " str", " None", " True"):
            full = teacher.encode("def format_label(value):\n    return" + suffix, add_special_tokens=False)
            if full[:-1] == ids:
                candidates.append(full[-1])
        if len(set(candidates)) < 2:
            raise ValueError("Expected distinct appended code tokens")
        batched = score_candidates(engine, ids, candidates)
        singleton = [score_candidates(engine, ids, [candidate])[0] for candidate in candidates]
        delta = max(abs(x-y) for x,y in zip(batched, singleton, strict=True))
        result = {"status": "passed" if delta <= 0.03 else "failed",
                  "candidate_ids": candidates, "raw_logprobs": batched,
                  "singleton_logprobs": singleton, "probability_mass": retained_mass(batched),
                  "batch_max_delta": delta, "max_num_seqs": 1}
        args.output.write_text(json.dumps(result, allow_nan=False)+"\n")
        print(json.dumps(result), flush=True)
        if delta > 0.03:
            raise ValueError(f"Candidate scoring differs across fixed-shape requests: {delta}")
        return
    scored = [score_row(row, student, teacher, engine) for row in rows]
    if not any(row["positions"] for row in scored):
        raise ValueError("No eligible aligned student positions")
    args.output.write_text("".join(json.dumps(row, allow_nan=False) + "\n"
                                  for row in scored if row["positions"]))
    print(json.dumps({"rows": len(scored), "scored_positions": sum(len(row["positions"]) for row in scored),
                      "requested_positions": sum(row["requested_positions"] for row in scored)}))


if __name__ == "__main__":
    main()
