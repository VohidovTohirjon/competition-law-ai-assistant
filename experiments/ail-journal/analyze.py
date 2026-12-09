"""Summarise pipeline runs and judge verdicts for the journal paper.

  python analyze.py results/ --judge qwen3.8-27b --out results/summary

Reads every results/{set}_{pipeline}_{model}_{retrieval}.jsonl that has a matching
.judged.<judge>.jsonl file and writes <out>.json and <out>.md with, per configuration:
delivery outcomes (generated, pruned, extractive fallback), judge labels, error rates,
key-fact recall, hedging, decline accuracy, cost, and paired exact McNemar tests
between pipelines that share set, generator and retrieval. Only standard library.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
PIPELINES = ("P0", "P1a", "P1")


def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value from the discordant counts b and c."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def outcome(row: dict) -> str:
    """generated_first, generated_corrected, pruned, truncated or fallback."""
    if row.get("result_kind") == "ok":
        if row.get("failure_reason") == "pruned":
            return "pruned"
        attempts = sum(1 for t in row.get("trace") or [] if t.get("stage") == "generate")
        return "generated_corrected" if attempts > 1 else "generated_first"
    if row.get("failure_reason") == "truncated":
        return "truncated"
    return "fallback"


def p90(values: list[float]) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, math.ceil(0.9 * len(values)) - 1)]


def answer_flags(row: dict, verdict: dict, question: dict) -> dict:
    facts = verdict.get("key_facts") or []
    score = {"present": 1.0, "partial": 0.5}
    contradicted = bool(verdict.get("contradicted_claims")) or any(
        f.get("status") == "contradicted" for f in facts)
    unsupported = bool(verdict.get("unsupported_claims"))
    answerable = question.get("answerable", True)
    return {
        "overall": verdict.get("overall", "missing"),
        "contradicted": contradicted,
        "unsupported": unsupported,
        "any_error": contradicted or unsupported,
        "hedging": bool(verdict.get("hedging")),
        "answers": verdict.get("answers_question"),
        "recall": (sum(score.get(f.get("status"), 0.0) for f in facts) / len(facts)) if facts else None,
        "declines": verdict.get("declines_correctly") if not answerable else None,
        "type": question.get("type", "dev"),
        "answerable": answerable,
        "outcome": outcome(row),
        "failure_reason": row.get("failure_reason"),
    }


def cost(row: dict) -> dict:
    usage = row.get("usage") or []
    return {"calls": len(usage),
            "prompt": sum(u.get("prompt_tokens") or 0 for u in usage),
            "completion": sum(u.get("completion_tokens") or 0 for u in usage),
            "verifier_calls": sum(1 for u in usage if "verif" in str(u.get("request_type", ""))),
            "seconds": row.get("seconds")}


def rate(items: list[dict], key: str) -> dict:
    vals = [bool(i[key]) for i in items if i.get(key) is not None]
    k, n = sum(vals), len(vals)
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "p": k / n if n else None, "ci": [lo, hi]}


def summarise(items: list[dict], costs: list[dict]) -> dict:
    labels = Counter(i["overall"] for i in items)
    n = len(items)
    recalls = [i["recall"] for i in items if i["recall"] is not None and i["answerable"]]
    out = {
        "n": n,
        "outcomes": dict(Counter(i["outcome"] for i in items)),
        "fallback_reasons": dict(Counter(i["failure_reason"] for i in items if i["outcome"] in ("fallback", "truncated"))),
        "labels": dict(labels),
        "correct": rate([{"x": i["overall"] == "correct"} for i in items], "x"),
        "incorrect": rate([{"x": i["overall"] == "incorrect"} for i in items], "x"),
        "any_error": rate(items, "any_error"),
        "contradicted": rate(items, "contradicted"),
        "unsupported": rate(items, "unsupported"),
        "hedging": rate(items, "hedging"),
        "answers_yes": rate([{"x": i["answers"] == "yes"} for i in items], "x"),
        "key_fact_recall": statistics.mean(recalls) if recalls else None,
        "declines_correctly": rate([i for i in items if not i["answerable"]], "declines"),
        "calls_mean": statistics.mean(c["calls"] for c in costs) if costs else None,
        "tokens_mean": statistics.mean(c["prompt"] + c["completion"] for c in costs) if costs else None,
        "seconds_median": statistics.median(c["seconds"] for c in costs if c["seconds"] is not None) if costs else None,
        "calls_median": statistics.median(c["calls"] for c in costs) if costs else None,
        "tokens_median": statistics.median(c["prompt"] + c["completion"] for c in costs) if costs else None,
        "calls_p90": p90([c["calls"] for c in costs]),
        "tokens_p90": p90([c["prompt"] + c["completion"] for c in costs]),
        "seconds_p90": p90([c["seconds"] for c in costs]),
        "at_least_partial": rate([{"x": i["overall"] in ("correct", "partially_correct")} for i in items], "x"),
    }
    by_type = defaultdict(list)
    for i in items:
        by_type[i["type"]].append(i)
    out["by_type"] = {t: {"n": len(v), "correct": sum(x["overall"] == "correct" for x in v),
                          "incorrect": sum(x["overall"] == "incorrect" for x in v),
                          "any_error": sum(x["any_error"] for x in v)} for t, v in sorted(by_type.items())}
    return out


def paired(a: dict[str, dict], b: dict[str, dict], key) -> dict:
    ids = sorted(set(a) & set(b))
    both = only_a = only_b = neither = 0
    for i in ids:
        x, y = key(a[i]), key(b[i])
        if x and y:
            both += 1
        elif x:
            only_a += 1
        elif y:
            only_b += 1
        else:
            neither += 1
    return {"n": len(ids), "both": both, "only_first": only_a, "only_second": only_b,
            "neither": neither, "p_exact": mcnemar_exact(only_a, only_b)}


def pct(r: dict) -> str:
    if not r or r.get("p") is None:
        return "–"
    return f"{100 * r['p']:.0f} ({100 * r['ci'][0]:.0f}–{100 * r['ci'][1]:.0f})"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("results_dir")
    parser.add_argument("--judge", required=True, help="judge suffix, e.g. qwen3.8-27b")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    rdir = Path(args.results_dir)
    questions = {}
    for name in ("dev", "test"):
        for q in json.loads((HERE / "data" / f"{name}_questions.json").read_text(encoding="utf-8")):
            questions[(name, q["id"])] = q
    configs, per_item = {}, {}
    for path in sorted(rdir.glob("*.jsonl")):
        if ".judged." in path.name:
            continue
        judged = path.with_suffix(f".judged.{args.judge}.jsonl")
        if not judged.exists():
            continue
        rows = {r["id"]: r for r in load_jsonl(path)}
        verdicts = {v["id"]: v["verdict"] for v in load_jsonl(judged)}
        ids = [i for i in rows if i in verdicts]
        if not ids:
            continue
        first = rows[ids[0]]
        cfg = (first["set"], first["pipeline"], first["model"].split("/")[-1], first["retrieval"])
        items = {i: answer_flags(rows[i], verdicts[i], questions[(first["set"], i)]) for i in ids}
        per_item[cfg] = items
        configs[cfg] = summarise(list(items.values()), [cost(rows[i]) for i in ids])
        configs[cfg]["missing_verdicts"] = len(rows) - len(ids)
    tests = []
    groups = defaultdict(dict)
    for cfg in per_item:
        groups[(cfg[0], cfg[2], cfg[3])][cfg[1]] = per_item[cfg]
    metrics = {"correct": lambda i: i["overall"] == "correct",
               "incorrect": lambda i: i["overall"] == "incorrect",
               "any_error": lambda i: i["any_error"],
               "contradicted": lambda i: i["contradicted"]}
    for (s, m, r), pipes in sorted(groups.items()):
        for a_name, b_name in (("P0", "P1"), ("P0", "P1a"), ("P1a", "P1")):
            if a_name in pipes and b_name in pipes:
                for metric, fn in metrics.items():
                    tests.append({"set": s, "model": m, "retrieval": r, "first": a_name,
                                  "second": b_name, "metric": metric,
                                  **paired(pipes[a_name], pipes[b_name], fn)})
    out = Path(args.out) if args.out else rdir / f"summary.{args.judge}"
    payload = {"judge": args.judge,
               "configs": [{"set": c[0], "pipeline": c[1], "model": c[2], "retrieval": c[3], **v}
                           for c, v in sorted(configs.items())],
               "paired_tests": tests}
    out.with_suffix(".json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = [f"# Summary (judge {args.judge})", "",
             "| set | pipe | model | retr | n | first/corr/pruned/fb/trunc | correct % | >=partial % | incorrect % | any error % | contradicted % | hedging % | KF recall | declines | calls med/p90 | tokens med/p90 | s med/p90 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for c, v in sorted(configs.items()):
        o = v["outcomes"]
        lines.append(
            f"| {c[0]} | {c[1]} | {c[2]} | {c[3]} | {v['n']} | {o.get('generated_first', 0)}/{o.get('generated_corrected', 0)}/{o.get('pruned', 0)}/{o.get('fallback', 0)}/{o.get('truncated', 0)} | "
            f"{pct(v['correct'])} | {pct(v['at_least_partial'])} | {pct(v['incorrect'])} | {pct(v['any_error'])} | {pct(v['contradicted'])} | "
            f"{pct(v['hedging'])} | {v['key_fact_recall'] if v['key_fact_recall'] is None else round(v['key_fact_recall'], 3)} | "
            f"{v['declines_correctly']['k']}/{v['declines_correctly']['n']} | "
            f"{v['calls_median']}/{v['calls_p90']} | {v['tokens_median']}/{v['tokens_p90']} | {v['seconds_median']}/{v['seconds_p90']} |")
    lines += ["", "## Paired exact McNemar tests", "",
              "| set | model | retr | A vs B | metric | n | A only | B only | p |", "|---|---|---|---|---|---|---|---|---|"]
    for t in tests:
        lines.append(f"| {t['set']} | {t['model']} | {t['retrieval']} | {t['first']} vs {t['second']} | {t['metric']} | "
                     f"{t['n']} | {t['only_first']} | {t['only_second']} | {t['p_exact']:.3g} |")
    lines += ["", "## By question type (correct / incorrect / any error of n)", ""]
    for c, v in sorted(configs.items()):
        cells = "; ".join(f"{t}: {d['correct']}/{d['incorrect']}/{d['any_error']} of {d['n']}" for t, d in v["by_type"].items())
        lines.append(f"- {'/'.join(c)}: {cells}")
    out.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
