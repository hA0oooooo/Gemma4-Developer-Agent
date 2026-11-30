"""Prepare and grade reviewed standalone functional-repair examples."""
import argparse
import ast
import builtins
import json
import signal
import sys
import zipfile
from pathlib import Path

HE_TRAIN = (1, 6, 8, 9, 17, 18, 19, 20, 21, 22, 33, 37, 40, 46, 56, 62, 63, 70, 74,
            78, 92, 104, 109, 111, 112, 117, 119, 120, 125, 129, 136, 143, 145, 147, 156)
HE_HOLDOUT = (44, 47, 58, 84, 97, 114, 126, 132, 140, 149, 154, 158)
QUIX = {
    "bucketsort": "Sort nonnegative integers less than k into ascending order.",
    "find_first_in_sorted": "Find the first index of x in a sorted list, or -1 if absent.",
    "hanoi": "Return the ordered moves (source peg, destination peg) to transfer height disks.",
    "kth": "Return the element at zero-based position k in ascending order, including duplicates.",
    "lis": "Return the length of the longest strictly increasing subsequence.",
    "max_sublist_sum": "Return the maximum sum of a contiguous sublist, allowing an empty sublist.",
    "mergesort": "Return a list containing the input elements in ascending order.",
    "possible_change": "Count unordered ways of making total with unlimited coins of the given distinct positive denominations.",
    "pascal": "Return the first n rows of Pascal's triangle for positive n.",
    "shunting_yard": "Convert tokens of an arithmetic expression to postfix notation, respecting multiplication and division precedence and left associativity.",
    "sieve": "Return all prime numbers no greater than the given positive integer.",
    "subsequences": "Return increasing lists of k distinct integers chosen from the half-open range [a,b), in lexicographic order.",
    "wrap": "Wrap text into lines of at most cols characters; prefer breaking at whitespace, otherwise split a long line.",
}
QUIX_HOLDOUT = {"hanoi", "lis", "possible_change", "wrap"}
SAFE = {"abs","all","any","bool","dict","divmod","enumerate","float","int","isinstance","iter",
        "len","list","max","min","next","pow","range","reversed","round","set","sorted","str",
        "sum","tuple","type","zip","chr","ord","map","filter","bin","hex","format","frozenset","ValueError"}
METHODS = {"add","append","as_integer_ratio","capitalize","clear","copy","count","endswith",
           "extend","find","get","index","isalnum","isalpha","isascii","isdigit","islower","isupper",
           "isspace","items","join","keys","lower",
           "lstrip","pop","remove","replace","reverse","rfind","rstrip","setdefault","sort","split",
           "startswith","strip","update","upper","values","intersection","union"}
FORBIDDEN = (ast.Import, ast.ImportFrom, ast.ClassDef, ast.With, ast.AsyncWith, ast.Global,
             ast.Nonlocal, ast.AsyncFunctionDef, ast.Delete)

def checked(code, name, *, allow_splitlines=False):
    tree = ast.parse(code)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef) or tree.body[0].name != name:
        raise ValueError("Expected one named function")
    helpers = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    for n in ast.walk(tree):
        if isinstance(n, FORBIDDEN) or isinstance(n, ast.FunctionDef) and n.decorator_list:
            raise ValueError("Outside standalone function scope")
        if isinstance(n, ast.Name) and n.id.startswith("__") or isinstance(n, ast.Attribute) and n.attr.startswith("_"):
            raise ValueError("Special names and attributes are excluded")
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name) and f.id in SAFE | helpers:
                continue
            if isinstance(f, ast.Attribute) and (f.attr in METHODS or allow_splitlines and f.attr == "splitlines"):
                continue
            raise ValueError("Unsupported function call")
    return tree

def unannotated(code, name):
    tree = ast.parse(code)
    fn, = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
    for n in ast.walk(fn):
        if isinstance(n, ast.arg):
            n.annotation = None
        if isinstance(n, ast.FunctionDef):
            n.returns = None
    return ast.unparse(fn)

def code_text(text):
    text = text.strip()
    if text.startswith("```python\n") and text.endswith("```"):
        return text[10:-3].strip()
    return text

def normalized(v):
    if isinstance(v, (tuple,list)):
        return [normalized(x) for x in v]
    return v

def alarm(*_):
    raise TimeoutError("assertion deadline")

def assess(case, code):
    env = {"__builtins__": {s: getattr(builtins,s) for s in SAFE}}
    try:
        tree = checked(code_text(code), case["entry_point"], allow_splitlines=case.get("benchmark") == "TACO")
        exec(compile(tree, "<function>", "exec"), env)
    except Exception as error:
        return {"total": len(case["tests"]), "passed": 0, "error": type(error).__name__ + ": " + str(error)[:100]}
    passed = 0
    failures = []
    for i,test in enumerate(case["tests"]):
        try:
            signal.alarm(1)
            if isinstance(test, str):
                tree = ast.parse(test)
                for n in ast.walk(tree):
                    if isinstance(n, FORBIDDEN) or isinstance(n, ast.Attribute) or isinstance(n, ast.Name) and n.id.startswith("__"):
                        raise ValueError("Unsupported test")
                    if isinstance(n, ast.Call) and (not isinstance(n.func,ast.Name) or n.func.id not in SAFE | {case["entry_point"]}):
                        raise ValueError("Unsupported test call")
                exec(compile(tree, "<benchmark-test>", "exec"), env.copy())
            else:
                import copy
                got = normalized(env[case["entry_point"]](*copy.deepcopy(test[0])))
                if case.get("result_comparison") == "whitespace_tokens":
                    assert isinstance(got, str) and isinstance(test[1], str)
                    assert got.split() == test[1].split()
                else:
                    assert got == test[1]
            passed += 1
        except Exception as error:
            failures.append({"index": i, "reason":type(error).__name__})
        finally:
            signal.alarm(0)
    return {"total": len(case["tests"]), "passed": passed, "failures": failures}

def prepare(cache, destination):
    import pyarrow.parquet as pq
    rows = pq.read_table(cache/"humanevalfix.parquet").to_pylist()
    selected = []
    for i in HE_TRAIN + HE_HOLDOUT:
        row = rows[i]
        name = row["entry_point"]
        test = ast.parse(row["test"]).body[0]
        selected.append({"id": row["task_id"], "benchmark":"HumanEvalFix", "entry_point":name,
                         "split":"train" if i in HE_TRAIN else "holdout", "contract":row["docstring"],
                         "bug":unannotated(row["declaration"]+row["buggy_solution"],name),
                         "reference":unannotated(row["declaration"]+row["canonical_solution"],name),
                         "tests":[ast.unparse(n) for n in test.body if isinstance(n,(ast.Assert,ast.For))]})
    with zipfile.ZipFile(cache/"quixbugs.zip") as z:
        prefix = "QuixBugs-master/"
        for name,contract in QUIX.items():
            def read(path): return z.read(prefix+path).decode()
            selected.append({"id":"QuixBugs/"+name,"benchmark":"QuixBugs","entry_point":name,
                             "split":"holdout" if name in QUIX_HOLDOUT else "train","contract":contract,
                             "bug":unannotated(read("python_programs/"+name+".py"),name),
                             "reference":unannotated(read("correct_python_programs/"+name+".py"),name),
                             "tests":[json.loads(x) for x in read("json_testcases/"+name+".json").splitlines() if x.strip()]})
    destination.mkdir(parents=True, exist_ok=True)
    (destination/"cases.json").write_text(json.dumps(selected,indent=2,ensure_ascii=False)+"\n")
    print(json.dumps({"candidates":len(selected)}))

def prompt(case):
    return ("Correct this ordinary standalone Python function according to its contract. Return only the complete corrected function, retaining its name and arguments. "
            "Use built-in arithmetic, strings, collections and control flow; no imports or external access.\n\nContract:\n"
            +case["contract"]+"\n\nDefective implementation:\n"+case["bug"])

def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row,ensure_ascii=False)+"\n" for row in rows))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="mode",required=True)
    p=sub.add_parser("prepare");p.add_argument("--cache",type=Path,required=True);p.add_argument("--out",type=Path,required=True)
    sub.add_parser("grade")
    args=parser.parse_args()
    if args.mode=="prepare":
        prepare(args.cache,args.out)
    else:
        signal.signal(signal.SIGALRM,alarm)
        payload=json.load(sys.stdin)
        cases={c["id"]:c for c in payload["cases"]}
        results=[]
        for candidate in payload["candidates"]:
            result=assess(cases[candidate["id"]],candidate["code"])
            results.append({**result,"id":candidate["id"],"variant":candidate["variant"]})
        print(json.dumps(results,ensure_ascii=False))

if __name__=="__main__":
    main()
