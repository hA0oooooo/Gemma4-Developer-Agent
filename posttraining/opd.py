"""Shared sparse cross-tokenizer distillation math and token scoring contract."""

import argparse
import hashlib
import json
import math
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


def score_candidates(engine, prefix_ids, token_ids):
    """Score requested IDs by reading the actual appended prompt token logprob."""
    from vllm import SamplingParams

    requests = [{"prompt_token_ids": prefix_ids + [token]} for token in token_ids]
    replies = engine.generate(requests, SamplingParams(max_tokens=1, temperature=1.0, top_p=1.0, top_k=-1,
                                                        prompt_logprobs=0, detokenize=False), use_tqdm=False)
    result = []
    for token, reply in zip(token_ids, replies, strict=True):
        item = reply.prompt_logprobs[-1][token]
        value = float(item.logprob)
        if not math.isfinite(value) or value > 0:
            raise ValueError("Invalid teacher log probability")
        result.append(value)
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
    args = parser.parse_args()
    from transformers import AutoTokenizer
    student = AutoTokenizer.from_pretrained(args.student_tokenizer, local_files_only=True)
    teacher = AutoTokenizer.from_pretrained(args.teacher, local_files_only=True)
    rows = [json.loads(line) for line in args.input.read_text().splitlines() if line] if args.input else []
    if args.prepare_only:
        print(json.dumps({"rows": len(rows), "teacher_vocab": len(teacher), "student_vocab": len(student)}))
        return
    from vllm import LLM
    engine = LLM(model=str(args.teacher), tensor_parallel_size=args.tensor_parallel_size,
                 max_model_len=args.max_model_len, trust_remote_code=False,
                 distributed_executor_backend="mp", dtype="bfloat16", enforce_eager=True,
                 max_num_seqs=1, gpu_memory_utilization=args.gpu_memory_utilization,
                 enable_prefix_caching=False, logprobs_mode="raw_logprobs",
                 max_logprobs=1)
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
