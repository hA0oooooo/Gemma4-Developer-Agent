"""Prepare one bounded Qwen teacher-scoring job; submit only when requested."""

import argparse
import json
from pathlib import Path
import re
import shutil
import tempfile

from nebula_entry import MODEL
from submit_nebula import DEFAULT_CONFIG, relative_input, stage_job, submit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--input", type=relative_input)
    parser.add_argument("--input-sha256")
    parser.add_argument("--minutes", type=int, default=45)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fast", action="store_true", help="Use one Qwen27 MI308X causal forward scorer")
    mode.add_argument("--batched", action="store_true", help="Use one Qwen27 MI308X batched raw vLLM scorer")
    mode.add_argument("--serial", action="store_true", help="Use exact raw vLLM scoring on a qualified Qwen profile")
    parser.add_argument("--batch-size", type=int, choices=(2, 4, 8, 16, 32), default=16)
    parser.add_argument("--serial-wave-positions", type=int, choices=(64, 512, 576), default=512)
    parser.add_argument("--serial-parent-positions", type=int, choices=(32, 40), default=32)
    parser.add_argument("--validate-fast", action="store_true", help="Compare 64 matched positions against the slow scorer first")
    parser.add_argument("--reference", type=relative_input, help="Saved slow reference under the mounted project")
    parser.add_argument("--reference-sha256")
    parser.add_argument("--teacher-eval", type=relative_input, help="Fixed 1–16 standalone teacher evaluation prompts")
    parser.add_argument("--teacher-eval-sha256")
    parser.add_argument("--validated-receipt", type=relative_input, help="Passed batched numerical validation receipt")
    parser.add_argument("--validated-receipt-sha256")
    parser.add_argument("--submit", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.name):
        parser.error("Use a short unique job name")
    if (not 1 <= args.minutes <= 60 or bool(args.input) != bool(args.input_sha256) or
            (args.input and (not args.input.startswith("dataset/") or
                             not re.fullmatch(r"[0-9a-f]{64}", args.input_sha256)))):
        parser.error("Specify a bounded runtime and both input and its SHA-256")
    config = json.loads(args.config.read_text())
    profile = config["profiles"][args.profile]
    if profile["queue"] not in config["allowed_queues"].get(profile["project"], []):
        raise ValueError("Teacher profile outside the allowed resource list")
    scoped = args.fast or args.batched or args.serial
    flash_serial = args.serial and args.profile == "opdflash"
    one_card = scoped and not flash_serial
    if args.validate_fast and not (args.fast or args.batched):
        parser.error("--validate-fast requires --fast or --batched")
    if (bool(args.reference) != bool(args.reference_sha256) or args.reference and (
            not args.validate_fast or not args.reference.startswith(("dataset/", "output/posttraining/"))
            or not re.fullmatch(r"[0-9a-f]{64}", args.reference_sha256))):
        parser.error("A saved reference requires validation, a project-relative path and its SHA-256")
    if (bool(args.teacher_eval) != bool(args.teacher_eval_sha256) or args.teacher_eval and (
            not (args.serial or args.batched and (args.validate_fast or args.validated_receipt))
            or not args.teacher_eval.startswith("dataset/") or not re.fullmatch(r"[0-9a-f]{64}", args.teacher_eval_sha256))):
        parser.error("Teacher evaluation requires exact serial or qualified batched scoring and a frozen dataset input")
    if (bool(args.validated_receipt) != bool(args.validated_receipt_sha256) or args.validated_receipt and (
            not args.batched or not args.teacher_eval or args.validate_fast or not args.validated_receipt.startswith("output/posttraining/")
            or not re.fullmatch(r"[0-9a-f]{64}", args.validated_receipt_sha256))):
        parser.error("Provide a passed batched receipt and SHA instead of requesting a fresh validation")
    if flash_serial and (profile["tp"] != 4 or not args.input or not profile["queue"].endswith("308x")):
        parser.error("Flash-Next exact scoring requires the approved four-card MI308X profile and frozen input")
    if one_card:
        if args.profile != "opd27" or not args.input or not profile["queue"].endswith("308x"):
            parser.error("Fast scoring is available only for the approved opd27 MI308X profile and a frozen input")
        profile = {**profile, "tp": 1,
                   "cluster": {**profile["cluster"], "worker": {**profile["cluster"]["worker"], "gpu": 100}},
                   "runtime": {**profile["runtime"], "gpu_memory_utilization": 0.65}}
    job = {"stage": "opd", "name": args.name, "teacher": profile["teacher"],
           "student_tokenizer": MODEL, "runtime": profile["runtime"], "tp": profile["tp"],
           "max_length": 8192, "seconds": args.minutes * 60}
    if scoped:
        job.update(fast=args.fast, batched=args.batched, serial=args.serial, validate_fast=args.validate_fast)
        if args.serial:
            job["serial_wave_positions"] = args.serial_wave_positions
            job["serial_parent_positions"] = args.serial_parent_positions
    if args.batched:
        job["batch_size"] = args.batch_size
    if args.reference:
        job.update(reference=args.reference, reference_sha256=args.reference_sha256)
    if args.teacher_eval:
        job.update(teacher_eval=args.teacher_eval, teacher_eval_sha256=args.teacher_eval_sha256)
    if args.validated_receipt:
        job.update(validated_receipt=args.validated_receipt, validated_receipt_sha256=args.validated_receipt_sha256)
    if args.input:
        job.update(input=args.input, input_sha256=args.input_sha256)
    storage = {key: config[key] for key in ("mount", "oss_root")}
    with tempfile.TemporaryDirectory(prefix="gemma-opd-") as temp:
        stage = Path(temp) / "code"
        stage_job(stage, job, profile["cluster"], storage)
        if scoped:
            shutil.copyfile(Path(__file__).with_name("functional_repair.py"), stage / "posttraining/functional_repair.py")
        print(json.dumps({"name": args.name, "profile": args.profile, "project": profile["project"],
                          "queue": profile["queue"], "tp": job["tp"],
                          "minutes": args.minutes, "fast": args.fast, "batched": args.batched,
                          "serial": args.serial,
                          "batch_size": args.batch_size if args.batched else None, "validate_fast": args.validate_fast,
                          "teacher_eval": bool(args.teacher_eval), "submit": args.submit}), flush=True)
        if args.submit:
            submit(stage, job, config, profile)


if __name__ == "__main__":
    main()
