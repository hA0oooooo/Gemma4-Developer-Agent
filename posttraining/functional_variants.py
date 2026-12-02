"""Fixed, independently specified variants of eight training-side benchmark contracts."""
import itertools
import json
import random
from pathlib import Path

RNG = random.Random(17)

def fixtures(fn, inputs):
    return [[list(args), fn(*args)] for args in inputs]

def group_depth_spans(text):
    stack = []
    groups = []
    depth = 0
    start = None
    for i, char in enumerate(text):
        if char == "(":
            if not stack:
                start, depth = i, 0
            stack.append(i)
            depth = max(depth, len(stack))
        elif char == ")":
            if not stack:
                return None
            stack.pop()
            if not stack:
                groups.append([start, i+1, depth])
        elif not char.isspace():
            return None
    return groups if not stack else None

def rolling_window_stats(nums,w):
    if w <= 0: return []
    result=[]
    for i in range(len(nums)):
        part=nums[max(0,i-w+1):i+1]
        m=max(part)
        result.append([m,max(0,i-w+1)+part.index(m),part.count(m)])
    return result

def alternating_extremes(nums):
    indexed=list(enumerate(nums))
    out=[]
    for turn in range(len(nums)):
        key=min(p[1] for p in indexed) if turn%2==0 else max(p[1] for p in indexed)
        idx,val=min(p for p in indexed if p[1]==key)
        indexed.remove((idx,val))
        out.append([idx,val])
    return out

def join_balanced_groups(parts):
    for perm in itertools.permutations(range(len(parts))):
        text="".join(parts[i] for i in perm)
        depth=0
        for c in text:
            depth+=1 if c=="(" else -1
            if depth<0: break
        else:
            if depth==0:return list(perm)
    return None

def group_frequency_summary(lines):
    tokens=[w.lower() for line in lines for w in line.split()]
    if not tokens:return []
    counts={w:tokens.count(w) for w in set(tokens)}
    best=max(counts.values())
    return [[w,best] for w in sorted(counts) if counts[w]==best]

def quantile_groups(nums, ranks):
    sorted_values=sorted(nums)
    output=[]
    for rank in ranks:
        if rank<0 or rank>=len(nums): output.append(None)
        else:
            value=sorted_values[rank]
            output.append([value,sum(x<value for x in nums),nums.count(value)])
    return output

def bounded_combinations(a,b,k,target):
    return [list(c) for c in itertools.combinations(range(a,b),k) if sum(c)==target] if k>=0 else []

def rotate_group_order(words, shift):
    if not words:return []
    grouped={}
    for word in words:
        grouped.setdefault(len(word),[]).append(word)
    out=[]
    for length in sorted(grouped):
        values=grouped[length]
        n=shift%len(values)
        out.extend(values[n:]+values[:n])
    return out

def case(name,parent,contract,bug,tests):
    return {"id":"variant/"+name,"benchmark":"benchmark-derived","parent_task":parent,
            "entry_point":name,"split":"train","contract":contract,"bug":bug,
            "tests":tests}

def make():
    lists=[[],[3],[2,2,1],[-2,-1,-2,0],[4,1,4,4,0]]
    lists += [[RNG.randint(-5,5) for _ in range(RNG.randrange(1,9))] for _ in range(12)]
    fragments=[["", "", ""],["(",")",""],["))","((",""],["(","(",")"],["()","(()",")"],[")(","(",")"]]
    fragments += [[RNG.choice(["","(",")","()","((","))",")("]) for _ in range(3)] for _ in range(24)]
    texts=["","  ","()","() ()"," (())  ()","(()())","( ( ) )","(()","())","a","() \t (())"]
    texts += ["".join(RNG.choice("() ") for _ in range(RNG.randrange(12))) for _ in range(30)]
    lines=[[],[""],["A a b","B"],["z x z","x a"],["BLUE blue","red"],[" a\tB   c "]]
    lines += [[" ".join(RNG.choice(["A","a","B","b","C","d"]) for _ in range(RNG.randrange(7))) for _ in range(3)] for _ in range(16)]
    words=[[],["a","a","b"],["long","xx","a","yy"],["dog","cat","a","bear","rat"]]
    words += [[RNG.choice(["a","b","aa","bb","ccc","ddd"]) for _ in range(RNG.randrange(8))] for _ in range(12)]
    yield case("group_depth_spans","Python/1","Scan ordinary parentheses and whitespace. Return one [start, end_exclusive, maximum_depth] per balanced top-level group, preserving original character indices. Ignore whitespace. For unmatched parentheses or any other character return None.", """def group_depth_spans(text):
    result = []
    start = 0
    depth = 0
    for i, c in enumerate(text):
        if c == '(':
            if depth == 0:
                start = i
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                result.append([start, i, 1])
        elif not c.isspace():
            return None
    return result
""",fixtures(group_depth_spans,[(s,) for s in texts]))
    yield case("rolling_window_stats","Python/9","For each index, examine the last w values ending there (truncated at the beginning). Return [maximum, earliest original index of that maximum in the window, number of occurrences] for each index. Return [] if w<=0. Do not reorder the input.", """def rolling_window_stats(nums, w):
    result = []
    for i in range(len(nums)):
        part = nums[max(0, i-w):i+1]
        m = max(part)
        result.append([m, part.index(m), 1])
    return result
""",fixtures(rolling_window_stats,[(v,w) for v in lists for w in (0,1,3,8)]))
    yield case("alternating_extremes","Python/70","Repeatedly take the smallest, then largest remaining value, alternating. For equal values choose earliest original index. Return [original_index, value] records.", """def alternating_extremes(nums):
    result = []
    pending = sorted(nums)
    while pending:
        value = pending.pop(0) if len(result) % 2 == 0 else pending.pop()
        result.append([nums.index(value), value])
    return result
""",fixtures(alternating_extremes,[(v,) for v in lists]))
    yield case("join_balanced_groups","Python/119","Given three strings containing only '(' and ')', return the lexicographically smallest permutation of their three original indices whose concatenation is balanced (no negative prefix depth, final depth zero), or None.", """def join_balanced_groups(parts):
    for order in [[0,1,2],[1,0,2],[2,1,0]]:
        s = ''.join(parts[i] for i in order)
        if s.count('(') == s.count(')'):
            return order
    return None
""",fixtures(join_balanced_groups,[(p,) for p in fragments]))
    yield case("group_frequency_summary","Python/111","Given lines of text, tokenize on arbitrary whitespace, lowercase each token, count all occurrences over all lines. Return [token, highest_count] for all ties at the maximum frequency, sorted lexicographically. Empty input or whitespace-only returns [].", """def group_frequency_summary(lines):
    counts = {}
    for line in lines:
        for word in line.split(' '):
            counts[word] = counts.get(word,0)+1
    if not counts:
        return []
    highest = max(counts.values())
    return [[word, highest] for word in counts if counts[word] == highest]
""",fixtures(group_frequency_summary,[(v,) for v in lines]))
    yield case("quantile_groups","QuixBugs/kth","For each zero-based rank in ranks, return [value_at_sorted_rank, number_strictly_smaller, total_occurrences_of_value] using the original integer list with duplicates. Invalid ranks give None. Preserve rank query order.", """def quantile_groups(nums, ranks):
    arr = sorted(set(nums))
    result = []
    for k in ranks:
        if 0 <= k < len(arr):
            result.append([arr[k], k, 1])
        else:
            result.append(None)
    return result
""",fixtures(quantile_groups,[(v,[-1,0,1,len(v)-1,len(v)]) for v in lists]))
    yield case("bounded_combinations","QuixBugs/subsequences","Return all strictly increasing lists of exactly k distinct integers drawn from the half-open interval [a,b) whose sum equals target, in lexicographic order. If k=0, return [[]] only for target=0. If k<0 return [].", """def bounded_combinations(a,b,k,target):
    if k == 0:
        return [[]]
    out = []
    for i in range(a,b+1):
        for rest in bounded_combinations(i+1,b,k-1,target-i):
            out.append([i]+rest)
    return out
""",fixtures(bounded_combinations,[(a,b,k,t) for a,b in ((-2,3),(0,5),(3,3),(2,6)) for k in (0,1,2,3) for t in (-1,0,4,9)]))
    yield case("rotate_group_order","Python/33","Group input strings by length, preserve original order within each group, cyclically left-rotate each group by shift (negative allowed), and concatenate groups in ascending length order.", """def rotate_group_order(words,shift):
    out = []
    for length in sorted(set(len(w) for w in words)):
        group = sorted(w for w in words if len(w) == length)
        n = shift
        out.extend(group[n:]+group[:n])
    return out
""",fixtures(rotate_group_order,[(v,s) for v in words for s in (-3,0,1,5)]))

if __name__=="__main__":
    import inspect
    cases=list(make())
    for c in cases:
        c["reference"]=inspect.getsource(globals()[c["entry_point"]])
    alternatives={
        "join_balanced_groups": """def join_balanced_groups(parts):
    for i in range(3):
        for j in range(3):
            if i == j:
                continue
            k = 3-i-j
            depth = 0
            for char in parts[i]+parts[j]+parts[k]:
                depth += 1 if char == '(' else -1
                if depth < 0:
                    break
            else:
                if depth == 0:
                    return [i,j,k]
    return None
""",
        "bounded_combinations": """def bounded_combinations(a,b,k,target):
    if k < 0:
        return []
    if k == 0:
        return [[]] if target == 0 else []
    return [[i]+rest for i in range(a,b) for rest in bounded_combinations(i+1,b,k-1,target-i)]
"""
    }
    for c in cases:
        if c["entry_point"] in alternatives:
            c["reference"]=alternatives[c["entry_point"]]
    Path("dataset/functional-repair/variants.json").write_text(json.dumps(cases,indent=2)+"\n")
