"""Build the frozen SWE-Gym edit SFT pilot and a repository-disjoint agent panel."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import IncompleteRead
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

import pyarrow.parquet as pq


REVISION = "bb94ed9e39bbeb96a7fcbfb533b80f25a7fd59cb"
BASE_URL = f"https://huggingface.co/datasets/SWE-Gym/SWE-Gym/resolve/{REVISION}"
UPSTREAM_SHA = "60569cea74bb281f7a5579467436a2bc1932c6e0c5f2f7fa0d084392abd9ad97"
DEFAULT_DIR = Path(__file__).resolve().parents[1] / "dataset/swe-gym-edit"
# Fixed PR numbers, grouped by source repository. Evaluation never samples train repos.
TRAIN = {
    "pandas-dev/pandas": [47731, 49574, 50719, 51057, 51605, 52195, 55754],
    "bokeh/bokeh": [12867, 13298],
    "modin-project/modin": [6344, 6371, 6403, 6772, 6780, 6787, 6884, 7089, 7172],
    "dask/dask": [6626, 6682, 6893, 6978, 6980, 7092, 8597, 8925, 8945, 8954, 9378, 9531, 10212],
    "python/mypy": [10036, 10154, 10430, 10458, 10777, 11119, 11125, 11162, 11213, 11420,
                    11707, 12222, 15184, 15297, 16781, 16966, 17071],
}
EVAL = {
    "pydantic/pydantic": [5138, 5506, 5897, 6100, 6126, 8004, 8500, 8511, 8583, 8734, 8793, 8947],
    "facebookresearch/hydra": [734, 921, 1006, 1542, 1551, 1661, 1725, 1735, 1783, 1791, 1976, 2014],
}
LICENSES = {
    "pandas-dev/pandas": ("BSD-3-Clause", "LICENSE"),
    "modin-project/modin": ("Apache-2.0", "LICENSE"),
    "dask/dask": ("BSD-3-Clause", "LICENSE.txt"),
    "python/mypy": ("MIT", "LICENSE"),
    "bokeh/bokeh": ("BSD-3-Clause", "LICENSE.txt"),
    "pydantic/pydantic": ("MIT", "LICENSE"),
    "facebookresearch/hydra": ("MIT", "LICENSE"),
}
EDIT = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": "Replace a unique exact substring in a file.",
        "parameters": {
            "type": "object",
            "properties": {
                "filepath": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
                "allow_multiple": {"type": "boolean"},
            },
            "required": ["filepath", "old_string", "new_string"],
        },
    },
}


def digest(content):
    return hashlib.sha256(content).hexdigest()


def download(url):
    for attempt in range(3):
        try:
            with urlopen(url, timeout=45) as response:
                return response.read()
        except (TimeoutError, URLError, IncompleteRead) as error:
            if isinstance(error, HTTPError) and error.code not in (429, 502, 503, 504):
                raise
            if attempt == 2:
                raise


def fetch_source(row, path):
    url = f"https://raw.githubusercontent.com/{row['repo']}/{row['base_commit']}/{quote(path)}"
    return url, download(url)


def ids(groups):
    return [f"{repo.replace('/', '__')}-{pr}" for repo, prs in groups.items() for pr in prs]


def write_jsonl(path, records):
    with path.open("w", encoding="utf-8", newline="\n") as target:
        for record in records:
            target.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def get_edit(row):
    patch = row["patch"]
    changes = re.findall(r"^diff --git a/([^\s]+) b/([^\s]+)$", patch, re.M)
    hunks = list(re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@[^\n]*\n", patch, re.M))
    if len(changes) != 1 or changes[0][0] != changes[0][1] or len(hunks) != 1:
        raise ValueError("expected one hunk editing an existing source file")
    path = changes[0][0]
    if not path.endswith(".py") or not re.fullmatch(r"[\w./-]+", path) or ".." in Path(path).parts or Path(path).is_absolute():
        raise ValueError("expected a relative Python file path")
    if any(p in {"test", "tests", "testing"} or p.startswith("test_") for p in Path(path).parts):
        raise ValueError("expected a production file")
    hunk = hunks[0]
    lines = StringIO(patch[hunk.end():], newline="\n").readlines()
    if not all(line.startswith((" ", "+", "-")) for line in lines):
        raise ValueError("unsupported hunk encoding")
    old = "".join(line[1:] for line in lines if line[0] in " -")
    new = "".join(line[1:] for line in lines if line[0] in " +")
    if not old or new == old:
        raise ValueError("expected a nonempty replacement")
    return path, int(hunk[1]) - 1, old, new


def build_train(row):
    instance = row["instance_id"]
    path, start, old, new = get_edit(row)
    source_url, content = fetch_source(row, path)
    source = content.decode("utf-8")
    lines = StringIO(source, newline="\n").readlines()
    old_lines = old.count("\n")
    if source.count(old) != 1 or "".join(lines[start:start + old_lines]) != old:
        raise ValueError(f"{instance}: base file does not have exactly one target at the stated location")
    # Independently apply the complete upstream diff and compare every byte.
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder, path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        subprocess.run(["git", "apply", "--no-index", "--whitespace=nowarn", "-"], cwd=folder,
                       input=row["patch"].encode(), check=True, capture_output=True)
        if file.read_bytes() != source.replace(old, new, 1).encode("utf-8"):
            raise ValueError(f"{instance}: reconstructed call differs from upstream patch")

    lower = max(0, start - 22)
    upper = min(len(lines), start + old_lines + 22)
    window = "".join(lines[lower:upper])
    issue = row["problem_statement"].strip()
    if not (len(issue) <= 6000 and len(window) <= 12000 and len(old) + len(new) <= 6000):
        raise ValueError(f"{instance}: over pilot length limit")
    prompt = (f"{issue}\n\nRepository file: {path} (lines {lower + 1} through {upper})\n"
              f"\n{window}\nUse edit_file to make the change.")
    tool_call = {"type": "function", "function": {"name": "edit_file", "arguments": {
        "filepath": path, "old_string": old, "new_string": new}}}
    record = {k: row[k] for k in ("instance_id", "repo", "base_commit")}
    record.update(context_mode="oracle_localized", messages=[
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": "", "tool_calls": [tool_call]}], tools=[EDIT])
    provenance = {"source_file_url": source_url, "source_file_sha256": digest(content),
                  "gold_patch_sha256": digest(row["patch"].encode()),
                  "window_lines": [lower + 1, upper]}
    return record, provenance


def load_source(out):
    parquet = out / "upstream.parquet"
    if not parquet.exists():
        data = download(f"{BASE_URL}/data/train-00000-of-00001.parquet")
        if digest(data) != UPSTREAM_SHA:
            raise ValueError("upstream parquet checksum mismatch")
        parquet.write_bytes(data)
    if digest(parquet.read_bytes()) != UPSTREAM_SHA:
        raise ValueError(f"invalid upstream parquet: {parquet}")
    rows = pq.read_table(parquet).to_pylist()
    return {row["instance_id"]: row for row in rows}


def license_notice(row):
    spdx, path = LICENSES[row["repo"]]
    url, body = fetch_source(row, path)
    return {"source": url, "spdx": spdx, "sha256": digest(body), "text": body.decode("utf-8")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args()
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    rows = load_source(out)
    train = [rows[key] for key in ids(TRAIN)]
    evaluation = [rows[key] for key in ids(EVAL)]
    if set(TRAIN) & set(EVAL) or not train or not evaluation:
        raise ValueError("the pilot requires nonempty, repository-disjoint splits")

    selected = train + evaluation
    for key in ("instance_id", "problem_statement", "patch", "test_patch"):
        values = {" ".join(row[key].lower().split()) for row in selected}
        if len(values) != len(selected):
            raise ValueError(f"selected examples have duplicate {key}")
    if any(not row["FAIL_TO_PASS"] or not row["PASS_TO_PASS"] for row in selected):
        raise ValueError("selected examples require both repair and regression tests")

    with ThreadPoolExecutor(max_workers=8) as pool:
        examples = list(pool.map(build_train, train))
        notices = list(pool.map(license_notice, selected))
    solver_keys = ("instance_id", "repo", "base_commit", "problem_statement")
    grader_keys = (*solver_keys, "version", "patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS")
    manifest = []
    for i, (row, notice) in enumerate(zip(selected, notices)):
        manifest.append({"instance_id": row["instance_id"], "repo": row["repo"], "base_commit": row["base_commit"],
                         "source_dataset": "SWE-Gym/SWE-Gym", "dataset_revision": REVISION, "dataset_license": "MIT",
                         "split": "train" if i < len(train) else "eval", "license_url": notice["source"],
                         "license_sha256": notice["sha256"], "license_spdx": notice["spdx"],
                         **(examples[i][1] if i < len(train) else {})})
    # Keep the complete legal notices locally, with a source link for every row.
    distinct_notices = {n["sha256"]: n for n in notices}
    write_jsonl(out / "licenses.jsonl", distinct_notices.values())
    write_jsonl(out / "train.jsonl", (example for example, _ in examples))
    write_jsonl(out / "eval_solver.jsonl", ({k: row[k] for k in solver_keys} for row in evaluation))
    write_jsonl(out / "eval_grader.jsonl", (dict(hints_text="", **{k: row[k] for k in grader_keys}) for row in evaluation))
    write_jsonl(out / "provenance.jsonl", manifest)
    print(f"Built {len(train)} localized edits, {len(evaluation)} evaluation tasks in {out}")


if __name__ == "__main__":
    main()
