"""Build metadata-only nominations for repository-disjoint ordinary function screening."""
import argparse
import ast
import hashlib
import json
import re
import tarfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode
from urllib.request import urlopen

from release_data import DATA, archive

REVISION = "ea6d7173829c7ec8fa16c22055699ff2e9188091"
REPOS = {
    ("mahmoud/boltons", "3bfcfdd0", 737): {
        "boltons/iterutils.py": "split split_iter lstrip lstrip_iter rstrip rstrip_iter strip strip_iter chunked chunked_iter chunk_ranges pairwise pairwise_iter windowed windowed_iter xfrange frange bucketize partition unique unique_iter redundant one first flatten_iter flatten same soft_sorted untyped_sorted",
        "boltons/strutils.py": "camel2under under2camel split_punct_ws unit_len ordinalize cardinalize singularize pluralize _match_case find_hashtags a10n strip_ansi asciify is_ascii bytes2human iter_splitlines indent parse_int_list format_int_list complement_int_list int_ranges_from_int_list multi_replace unwrap_text",
        "boltons/mathutils.py": "clamp ceil floor",
        "boltons/listutils.py": "BarrelList._cur_size_limit BarrelList._translate_index BarrelList._balance_list BarrelList.insert BarrelList.append BarrelList.extend BarrelList.pop BarrelList.iter_slice BarrelList.del_slice BarrelList.__len__ BarrelList.__contains__ BarrelList.__getitem__ BarrelList.__setitem__ BarrelList.reverse BarrelList.count BarrelList.index SplayList.shift SplayList.swap",
        "boltons/setutils.py": "IndexedSet._dead_index_count IndexedSet._compact IndexedSet._cull IndexedSet._get_real_index IndexedSet._get_apparent_index IndexedSet.__len__ IndexedSet.__contains__ IndexedSet.__eq__ IndexedSet.add IndexedSet.remove IndexedSet.discard IndexedSet.isdisjoint IndexedSet.issubset IndexedSet.issuperset IndexedSet.union IndexedSet.intersection IndexedSet.difference IndexedSet.symmetric_difference IndexedSet.update IndexedSet.__getitem__ IndexedSet.pop IndexedSet.count IndexedSet.index",
    },
    ("mozillazg/python-pinyin", "e42dede5", 321): {
        "pypinyin/style/_tone_convert.py": "to_normal to_tone to_tone2 to_tone3 to_initials to_finals to_finals_tone to_finals_tone2 to_finals_tone3 tone_to_normal tone_to_tone2 tone_to_tone3 tone2_to_normal tone2_to_tone tone2_to_tone3 tone3_to_normal tone3_to_tone tone3_to_tone2 _improve_tone3 _get_number_from_pinyin _v_to_u _fix_v_u",
        "pypinyin/style/tone.py": "ToneConverter.to_tone ToneConverter.to_tone2 ToneConverter.to_tone3",
        "pypinyin/utils.py": "_replace_tone2_style_dict_to_default _remove_dup_items _remove_dup_and_empty",
        "pypinyin/core.py": "to_fixed handle_nopinyin single_pinyin phrase_pinyin pinyin slug lazy_pinyin Pinyin.pinyin Pinyin.lazy_pinyin Pinyin.seg",
        "pypinyin/converter.py": "DefaultConverter.convert DefaultConverter.convert_style DefaultConverter._phrase_pinyin DefaultConverter.convert_styles DefaultConverter._single_pinyin DefaultConverter._convert_style UltimateConverter.post_convert_style",
    },
}

EXTRA_REPOS = {
    ("luozhouyang/python-string-similarity", "115acaac", 59): {
        "strsimpy/cosine.py": "Cosine.distance Cosine.similarity Cosine.similarity_profiles Cosine._dot_product Cosine._norm",
        "strsimpy/damerau.py": "Damerau.distance",
        "strsimpy/jaccard.py": "Jaccard.distance Jaccard.similarity",
        "strsimpy/jaro_winkler.py": "JaroWinkler.get_threshold JaroWinkler.similarity JaroWinkler.distance JaroWinkler.matches",
        "strsimpy/levenshtein.py": "Levenshtein.distance",
        "strsimpy/longest_common_subsequence.py": "LongestCommonSubsequence.distance LongestCommonSubsequence.length",
        "strsimpy/metric_lcs.py": "MetricLCS.distance",
        "strsimpy/ngram.py": "NGram.distance",
        "strsimpy/normalized_levenshtein.py": "NormalizedLevenshtein.distance NormalizedLevenshtein.similarity",
        "strsimpy/optimal_string_alignment.py": "OptimalStringAlignment.distance",
        "strsimpy/overlap_coefficient.py": "OverlapCoefficient.distance OverlapCoefficient.similarity",
        "strsimpy/qgram.py": "QGram.distance QGram.distance_profile",
        "strsimpy/shingle_based.py": "ShingleBased.get_k ShingleBased.get_profile",
        "strsimpy/sorensen_dice.py": "SorensenDice.distance SorensenDice.similarity",
        "strsimpy/weighted_levenshtein.py": "default_insertion_cost default_deletion_cost default_substitution_cost WeightedLevenshtein.distance",
    },
    ("un33k/python-slugify", "872b3750", 18): {
        "slugify/slugify.py": "smart_truncate slugify",
        "slugify/special.py": "add_uppercase_char",
    },
    ("pydata/patsy", "a5d16484", 814): {
        "patsy/contrasts.py": "_obj_to_readable_str _name_levels _dummy_code _get_level code_contrast_matrix Treatment.code_with_intercept Treatment.code_without_intercept Poly._code_either Poly.code_with_intercept Poly.code_without_intercept Sum._omit_i Sum._sum_contrast Sum.code_with_intercept Sum.code_without_intercept Helmert._helmert_contrast Helmert.code_with_intercept Helmert.code_without_intercept Diff._diff_contrast",
        "patsy/splines.py": "_eval_bspline_basis _R_compat_quantile BS.memorize_chunk BS.memorize_finish BS.transform",
        "patsy/state.py": "Center.memorize_chunk Center.memorize_finish Center.transform Standardize.memorize_chunk Standardize.memorize_finish Standardize.transform",
        "patsy/categorical.py": "guess_categorical _categorical_shape_fix categorical_to_int CategoricalSniffer.levels_contrast CategoricalSniffer.sniff",
        "patsy/design_info.py": "_format_float_column DesignInfo.column_names DesignInfo.term_names DesignInfo.slice DesignInfo.describe DesignInfo.subset DesignInfo.from_array DesignMatrix._repr_pretty_",
        "patsy/origin.py": "Origin.combine Origin.relevant_code Origin.__eq__ Origin.__ne__ Origin.__hash__ Origin.caretize Origin.__repr__",
        "patsy/util.py": "asarray_or_pandas atleast_2d_column_default pandas_friendly_reshape uniqueify_list wide_dtype_for widen safe_scalar_isnan iterable safe_is_pandas_categorical_dtype safe_is_pandas_categorical safe_issubdtype safe_string_eq",
    },
}



def sha(data):
    return hashlib.sha256(data).hexdigest()


def locations(repo, base, paths):
    path = archive({"repo": repo, "base_ref": base})
    result = {}
    with tarfile.open(path) as bundle:
        for member in bundle.getmembers():
            file = member.name.split("/", 1)[-1]
            if not member.isfile() or file not in paths:
                continue
            tree = ast.parse(bundle.extractfile(member).read().decode())
            nodes = {}
            for top in tree.body:
                if isinstance(top, ast.FunctionDef) and not top.decorator_list:
                    nodes[top.name] = (top.lineno, top.end_lineno)
                elif isinstance(top, ast.ClassDef):
                    for node in top.body:
                        if isinstance(node, ast.FunctionDef) and not node.decorator_list:
                            nodes[f"{top.name}.{node.name}"] = (node.lineno, node.end_lineno)
            result[file] = {name: span for name, span in nodes.items() if name in paths[file].split()}
    return result


def changed_lines(patch):
    changed = []
    line = None
    for text in patch.splitlines():
        hunk = re.match(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", text)
        if hunk:
            line = int(hunk[1])
        elif line is not None:
            if text.startswith("-"):
                changed.append(line)
                line += 1
            elif text.startswith("+"):
                changed.append(line)
            elif text.startswith(" "):
                line += 1
    return changed


def page(job):
    key, spans, offset = job
    repo, base, total = key
    alias = "swesmith/" + repo.replace("/", "__") + "." + base
    query = urlencode({"dataset": "SWE-bench/SWE-smith", "config": "default", "split": "train",
                       "where": f"\"repo\"='{alias}'", "offset": offset, "length": min(50, total-offset)})
    try:
        with urlopen("https://datasets-server.huggingface.co/filter?" + query, timeout=60) as response:
            if response.headers.get("x-revision") != REVISION:
                raise ValueError("dataset revision differs")
            data = json.load(response)
        records = []
        for entry in data["rows"]:
            row = entry["row"]
            if entry["truncated_cells"]:
                continue
            patch = row["patch"]
            headers = re.findall(r"^diff --git a/([^\n]+?) b/([^\n]+)$", patch, re.M)
            if len(headers) != 1 or headers[0][0] != headers[0][1]:
                continue
            path = headers[0][0]
            if path not in spans:
                continue
            lines = changed_lines(patch)
            symbols = [name for name, (start, end) in spans[path].items()
                       if lines and all(start < line <= end for line in lines)]
            if len(symbols) != 1 or not row["FAIL_TO_PASS"] or not row["PASS_TO_PASS"]:
                continue
            records.append({"repo": repo, "base_ref": base, "path": path, "symbol": symbols[0],
                            "instance_id": row["instance_id"], "issue_sha256": sha(row["problem_statement"].encode()),
                            "mutation_sha256": sha(patch.encode()), "listed_fail_to_pass": len(row["FAIL_TO_PASS"]),
                            "listed_pass_to_pass": len(row["PASS_TO_PASS"])})
        return {"repo": repo, "offset": offset, "rows": len(data["rows"]), "nominations": records}
    except (OSError, ValueError, KeyError) as error:
        return {"repo": repo, "offset": offset, "error": f"{type(error).__name__}: {str(error)[:120]}", "nominations": []}


def inventory(repos, destination):
    spans = {key: locations(key[0], key[1], paths) for key, paths in repos.items()}
    jobs = [(key, spans[key], offset) for key in repos for offset in range(0, key[2], 50)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        pages = list(pool.map(page, jobs))
    grouped = {}
    for p in pages:
        for r in p["nominations"]:
            group = (r["repo"], r["path"], r["symbol"])
            grouped.setdefault(group, []).append(r)
    choices = [min(rows, key=lambda r: sha(r["instance_id"].encode())) for rows in grouped.values()]
    choices.sort(key=lambda r: (r["repo"], sha(r["instance_id"].encode())))
    receipt = {"source": "SWE-bench/SWE-smith", "revision": REVISION,
               "scope": "explicit ordinary containers, arithmetic, formatting, text and numeric transformations; metadata only; no row executed",
               "allowed": {key[0]: paths for key, paths in repos.items()},
               "pages": [{k: v for k, v in p.items() if k != "nominations"} for p in pages],
               "candidates": choices}
    destination.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"matched_groups": len(choices), "pages": len(pages),
                      "page_errors": sum("error" in p for p in pages)}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extra", action="store_true")
    args = parser.parse_args()
    inventory(EXTRA_REPOS if args.extra else REPOS,
              DATA / ("function-screen-supplement.json" if args.extra else "function-screen-inventory.json"))
