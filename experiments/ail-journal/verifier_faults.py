"""Run the P1 claim verifier on the injected faults the deterministic validator cannot read.

Rebuilds exactly the faulted answers of fault_injection.py (same seed and order), then
asks the verifier (gpt-oss-120b) for block verdicts on:

  * faithful single-source answers (false alarms), a fixed random sample;
  * every negation flip and every real-article wrong claim;
  * faithful two-source answers (false alarms), a fixed random sample;
  * cross-source faults (article misattribution, sample; foreign figure, all).

An answer counts as flagged when any block is CONTRADICTED or NOT_IN_SOURCE. Verifier
errors are recorded as errors, never as verdicts. Run from backend/:

  python ../experiments/ail-journal/verifier_faults.py --key-file ../../groq.env

Output: results/verifier_faults.jsonl (resumable) and a summary on stdout.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))


def blocks_of(answer: str) -> list[dict]:
    blocks = []
    for part in re.split(r"\n\s*\n", answer.strip()):
        if not part.strip():
            continue
        ids = sorted({int(n) for n in re.findall(r"\[(\d+)\]", part)}) or [1]
        blocks.append({"text": part.strip(), "source_ids": [f"L{n}" for n in ids]})
    return blocks


def build_cases(sample_single: int, sample_multi: int, sample_cross: int) -> list[dict]:
    import fault_injection as fi
    rng = random.Random(fi.SEED)
    sources = fi.build_sources(str(REPO / "legal-corpus" / "raqobat-togrisida-orq-850.docx"))
    single = []
    for src in sources:
        answer, _ = fi.extractive_legal_fallback([src])
        single.append({"fault": "none", "article": src["article_or_clause"][:12],
                       "answer": answer, "sources": [src]})
        allowed = fi.allowed_articles_of(src)
        evidence_numbers = fi.numbers_in(src["full_excerpt"]) | fi.numbers_in(answer)
        for name, fault in fi.FAULTS.items():  # same rng consumption as the original run
            if name == "quote_unsupported":
                corrupted = fi.f_quote(answer, src, rng, allowed, evidence_numbers, pool=sources)
            else:
                corrupted = fault(answer, src, rng, allowed, evidence_numbers)
            if corrupted is None or corrupted == answer:
                continue
            if name in ("negation_flip", "real_article_wrong_claim"):
                single.append({"fault": name, "article": src["article_or_clause"][:12],
                               "answer": corrupted, "sources": [src]})
    multi = []
    for a in sources:
        b = rng.choice([s for s in sources if fi.article_no(s) != fi.article_no(a)])
        sa, sb = dict(a, citation_number=1), dict(b, citation_number=2)
        answer, _ = fi.extractive_legal_fallback([sa, sb])
        if not fi.validate_legal_answer(answer, [sa, sb]).valid:
            continue
        tag = f"{a['article_or_clause'][:12]}+{b['article_or_clause'][:12]}"
        multi.append({"fault": "none_two_source", "article": tag, "answer": answer, "sources": [sa, sb]})
        multi.append({"fault": "cross_article_misattribution", "article": tag, "sources": [sa, sb],
                      "answer": answer + f"\n\n{fi.article_no(sb)}-moddaga ko‘ra, yuqoridagi talab qo‘llaniladi [1]."})
        only_b = sorted(fi.numbers_in(sb["full_excerpt"]) - fi.numbers_in(sa["full_excerpt"])
                        - {str(fi.article_no(sa)), str(fi.article_no(sb))})
        only_b = [n for n in only_b if len(n) >= 2]
        if only_b:
            multi.append({"fault": "cross_source_number", "article": tag, "sources": [sa, sb],
                          "answer": answer + f"\n\n{fi.article_no(sa)}-moddada {rng.choice(only_b)} foiz miqdori belgilangan [1]."})
    pick = random.Random(2026)
    cases = []
    none_single = [c for c in single if c["fault"] == "none"]
    cases += pick.sample(none_single, min(sample_single, len(none_single)))
    cases += [c for c in single if c["fault"] != "none"]
    none_multi = [c for c in multi if c["fault"] == "none_two_source"]
    cases += pick.sample(none_multi, min(sample_multi, len(none_multi)))
    cross = [c for c in multi if c["fault"] == "cross_article_misattribution"]
    cases += pick.sample(cross, min(sample_cross, len(cross)))
    cases += [c for c in multi if c["fault"] == "cross_source_number"]
    for i, c in enumerate(cases):
        c["case"] = f"{c['fault']}:{c['article']}:{i}"
    return cases


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-file")
    parser.add_argument("--verifier-model", default="openai/gpt-oss-120b")
    parser.add_argument("--sample-single", type=int, default=40)
    parser.add_argument("--sample-multi", type=int, default=20)
    parser.add_argument("--sample-cross", type=int, default=30)
    parser.add_argument("--pause", type=float, default=2.0)
    parser.add_argument("--dry-run", action="store_true", help="build cases only, no API calls")
    args = parser.parse_args()

    os.environ.setdefault("SECRET_KEY", "x" * 40)
    os.environ.setdefault("DATABASE_URL", "sqlite:///./norma-experiment.db")
    os.environ["LLM_PROVIDER"] = "groq"
    os.environ["LLM_FALLBACK_ENABLED"] = "false"
    os.environ["GROQ_MODEL"] = args.verifier_model
    os.environ["GROQ_MODELS"] = args.verifier_model
    os.environ["GROQ_TIMEOUT_SECONDS"] = "90"
    os.environ["LEGAL_VERIFIER_MODEL"] = args.verifier_model
    os.environ["LEGAL_VERIFIER_RETRIES"] = "6"
    sys.path.insert(0, os.getcwd())
    cases = build_cases(args.sample_single, args.sample_multi, args.sample_cross)
    print(Counter(c["fault"] for c in cases), flush=True)
    if args.dry_run:
        return
    from run_pipeline import load_key
    load_key(args.key_file)
    # build_cases() already imported app.* and cached settings without the key.
    from app.config import get_settings
    get_settings.cache_clear()
    from app.services.claim_verifier import verify_blocks

    out = HERE / "results" / "verifier_faults.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out.exists():
        done = {json.loads(l)["case"] for l in out.read_text(encoding="utf-8").splitlines() if l.strip()}
    for c in cases:
        if c["case"] in done:
            continue
        blocks = blocks_of(c["answer"])
        retries = 0
        while True:  # a verifier error is not a measurement: wait and retry
            result = await verify_blocks(blocks, c["sources"])
            if not result.error:
                break
            wait = min(30 * 2 ** retries, 900)
            print(f"{c['case']} verifier error {result.error[:80]}, waiting {wait}s", flush=True)
            await asyncio.sleep(wait)
            retries += 1
        record = {"case": c["case"], "fault": c["fault"], "article": c["article"],
                  "n_blocks": len(blocks), "error": result.error,
                  "verdicts": [{"block": v.block, "verdict": v.verdict, "problem": v.problem}
                               for v in result.verdicts],
                  "flagged": None if result.error else not result.ok}
        with out.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(c["case"], record["flagged"], result.error or "", flush=True)
        await asyncio.sleep(args.pause)

    rows = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
    summary = {}
    for r in rows:
        s = summary.setdefault(r["fault"], {"n": 0, "flagged": 0, "errors": 0, "verdicts": Counter()})
        if r["error"]:
            s["errors"] += 1
            continue
        s["n"] += 1
        s["flagged"] += bool(r["flagged"])
        for v in r["verdicts"]:
            s["verdicts"][v["verdict"]] += 1
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=dict))


if __name__ == "__main__":
    asyncio.run(main())
