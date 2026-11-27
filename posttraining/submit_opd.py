"""Prepare one bounded Qwen teacher-scoring job; submit only when requested."""

import argparse
import json
from pathlib import Path
import re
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
    job = {"stage": "opd", "name": args.name, "teacher": profile["teacher"],
           "student_tokenizer": MODEL, "runtime": profile["runtime"], "tp": profile["tp"],
           "max_length": 8192, "seconds": args.minutes * 60}
    if args.input:
        job.update(input=args.input, input_sha256=args.input_sha256)
    storage = {key: config[key] for key in ("mount", "oss_root")}
    with tempfile.TemporaryDirectory(prefix="gemma-opd-") as temp:
        stage = Path(temp) / "code"
        stage_job(stage, job, profile["cluster"], storage)
        print(json.dumps({"name": args.name, "profile": args.profile, "tp": job["tp"],
                          "minutes": args.minutes, "submit": args.submit}), flush=True)
        if args.submit:
            submit(stage, job, config, profile)


if __name__ == "__main__":
    main()
