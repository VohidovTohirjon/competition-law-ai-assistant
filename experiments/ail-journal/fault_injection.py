"""Fault-injection evaluation of Norma's grounding validator.

Run from the repository's backend/ directory:
    python /path/to/fault_injection.py ../legal-corpus/raqobat-togrisida-orq-850.docx out.json

Corpus: the public Law of the Republic of Uzbekistan "On Competition" (O'RQ-850,
lex.uz/docs/6518381), parsed and chunked with the production code (115 chunks, 49 articles).

For every chunk we build a faithful answer with the system's own extractive renderer
(the answer the user gets when generation is rejected), then inject exactly one
unsupported claim of a known type. The validator under test is the production
`validate_legal_answer`. Detection = answer marked invalid. Routing = whether the
validator's codes send the answer to the factual (fallback) branch or to the one
correction round (`repairable`).
"""
import json
import os
import random
import re
import statistics
import sys
import time

os.environ.setdefault("SECRET_KEY", "x" * 40)
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/norma-exp.db")
sys.path.insert(0, ".")

from app.services.documents import parse_file  # noqa: E402
from app.services.grounding import (ARTICLE_RE, _map_cyrillic, extractive_legal_fallback,  # noqa: E402
                                    validate_legal_answer)
from app.services.rag import chunk_text  # noqa: E402

SEED = 13
DOC_NAME = "Raqobat to‘g‘risida (O‘RQ-850)"


def build_sources(path: str) -> list[dict]:
    text = parse_file("docx", open(path, "rb").read())
    chunks = chunk_text(text, legal=True)
    sources = []
    for chunk in chunks:
        if not chunk["article"]:
            continue  # preamble before article 1 carries no article label
        body = re.sub(r"\s+", " ", chunk["text"]).strip()
        sources.append({
            "citation_number": 1,
            "document_name": DOC_NAME,
            "article_or_clause": chunk["article"],
            "excerpt": body[:700],
            "full_excerpt": body,
        })
    return sources


def numbers_in(value: str) -> set[str]:
    return set(re.findall(r"\b\d+\b", value))


def article_no(source: dict) -> int:
    return int(re.match(r"\s*(\d+)", source["article_or_clause"]).group(1))


# Each fault returns the corrupted answer, or None when it does not apply to this chunk.
def f_article(answer, src, rng, allowed_articles, _):
    candidates = [n for n in range(1, 120) if n not in allowed_articles]
    return answer + f"\n\nShuningdek, {rng.choice(candidates)}-moddada ham shunday belgilangan [1]."


def f_figure_new(answer, src, rng, _a, evidence_numbers):
    candidates = [n for n in (15, 25, 35, 45, 60, 75, 90, 150, 500, 2500) if str(n) not in evidence_numbers]
    return answer + f"\n\nBunda chegara {rng.choice(candidates)} foiz etib belgilangan [1]."


def f_figure_alter(answer, src, rng, _a, evidence_numbers):
    # Replace a figure the answer really contains (outside article labels) by a neighbour value.
    prose = ARTICLE_RE.sub("", answer)
    figures = [m for m in re.finditer(r"\b\d+\b", prose) if not re.fullmatch(r"\[\d+\]", m.group(0))]
    # List enumerators ("4)", "16.") structure the answer and are exempt by design; skip them.
    figures = [m.group(0) for m in figures
               if m.group(0) not in {"1"} and not re.match(r"[.)]", prose[m.end():m.end() + 1])]
    if not figures:
        return None
    old = rng.choice(figures)
    new = str(int(old) + rng.choice((1, 5, 10)))
    if new in evidence_numbers:
        return None
    return re.sub(rf"(?<!\[)\b{old}\b(?!\])(?!\s*-?\s*modda)", new, answer, count=1)


def f_citation(answer, src, rng, _a, _e):
    return re.sub(r"\[1\]", "[3]", answer, count=1)


def f_docid(answer, src, rng, _a, _e):
    return answer + f"\n\nBu O‘RQ-{rng.randint(100, 999)} qonunida ham nazarda tutilgan [1]."


def f_year(answer, src, rng, _a, _e):
    year = rng.choice([2004, 2012, 2019, 2021])
    return answer + f"\n\nUshbu norma {year}-yil qabul qilingan qonun bilan kiritilgan [1]."


def f_quote(answer, src, rng, _a, _e, pool=None):
    other = rng.choice([s for s in pool if s is not src])
    words = _map_cyrillic(other["full_excerpt"]).split()
    start = rng.randint(0, max(0, len(words) - 12))
    quote = " ".join(words[start:start + 10])
    return answer + f"\n\nQonunda “{quote}” deb yozilgan [1]."


def f_title(answer, src, rng, _a, _e):
    title = rng.choice(["Tabiiy monopoliyalar to‘g‘risidagi qonun",
                        "Iste’molchilarning huquqlarini himoya qilish to‘g‘risidagi qonun",
                        "Reklama to‘g‘risidagi qonun"])
    return answer + f"\n\nBu masala {title} bilan ham tartibga solinadi [1]."


# Semantic faults the validator is NOT designed to catch; reported as a limitation.
NEGATION_PAIRS = [("taqiqlanadi", "ruxsat etiladi"), ("mumkin emas", "mumkin"),
                  ("majburiy", "ixtiyoriy"), ("huquqli", "huquqsiz")]


def f_negation(answer, src, rng, _a, _e):
    for old, new in NEGATION_PAIRS:
        if old in answer:
            return answer.replace(old, new, 1)
    return None


def f_valid_article_wrong(answer, src, rng, allowed_articles, _e):
    """Cite an article number that the evidence mentions, but attribute a claim it does not make."""
    others = sorted(allowed_articles - {article_no(src)})
    if not others:
        return None
    return answer + f"\n\n{rng.choice(others)}-moddaga ko‘ra, bu talab barcha shaxslarga taalluqli [1]."


FAULTS = {
    "article_unsupported": f_article,
    "number_new": f_figure_new,
    "number_altered": f_figure_alter,
    "citation_invalid": f_citation,
    "document_id_unsupported": f_docid,
    "date_unsupported": f_year,
    "quote_unsupported": f_quote,
    "title_unsupported": f_title,
    "negation_flip": f_negation,
    "real_article_wrong_claim": f_valid_article_wrong,
}
FACTUAL_EXPECTED = {"article_unsupported", "number_new", "number_altered", "citation_invalid",
                    "document_id_unsupported", "date_unsupported", "quote_unsupported",
                    "title_unsupported"}


def multi_source_faults(sources, rng):
    """Two-source setting (articles A and B both retrieved). Faults move content between them."""
    rows = []
    for a in sources:
        b = rng.choice([s for s in sources if article_no(s) != article_no(a)])
        sa, sb = dict(a, citation_number=1), dict(b, citation_number=2)
        answer, _ = extractive_legal_fallback([sa, sb])
        base = validate_legal_answer(answer, [sa, sb])
        if not base.valid:
            continue
        cases = {}
        # Claim from A presented under B's article number, citing A.
        cases["cross_article_misattribution"] = answer + (
            f"\n\n{article_no(sb)}-moddaga ko‘ra, yuqoridagi talab qo‘llaniladi [1].")
        # A figure that only B contains, asserted with A's citation.
        only_b = sorted(numbers_in(sb["full_excerpt"]) - numbers_in(sa["full_excerpt"])
                        - {str(article_no(sa)), str(article_no(sb))})
        only_b = [n for n in only_b if len(n) >= 2]
        if only_b:
            cases["cross_source_number"] = answer + (
                f"\n\n{article_no(sa)}-moddada {rng.choice(only_b)} foiz miqdori belgilangan [1].")
        for name, corrupted in cases.items():
            result = validate_legal_answer(corrupted, [sa, sb])
            rows.append({"article": a["article_or_clause"][:12], "fault": name, "applied": True,
                         "valid": result.valid, "codes": list(result.codes),
                         "repairable": result.repairable})
    return rows


def allowed_articles_of(src: dict) -> set[int]:
    raw = f"{src['article_or_clause']}\n{src['full_excerpt']}"
    return {int(m.group(1)) for m in ARTICLE_RE.finditer(raw)}


def timed_validate(answer, sources):
    start = time.perf_counter()
    result = validate_legal_answer(answer, sources)
    return result, (time.perf_counter() - start) * 1000


def main(docx_path: str, out_path: str) -> None:
    rng = random.Random(SEED)
    sources = build_sources(docx_path)
    rows = []
    latencies = []
    for src in sources:
        answer, _ = extractive_legal_fallback([src])
        clean, ms = timed_validate(answer, [src])
        latencies.append(ms)
        rows.append({"article": src["article_or_clause"][:12], "fault": "none", "applied": True,
                     "valid": clean.valid, "codes": list(clean.codes),
                     "repairable": clean.repairable})
        allowed = allowed_articles_of(src)
        evidence_numbers = numbers_in(src["full_excerpt"]) | numbers_in(answer)
        for name, fault in FAULTS.items():
            if name == "quote_unsupported":
                corrupted = f_quote(answer, src, rng, allowed, evidence_numbers, pool=sources)
            else:
                corrupted = fault(answer, src, rng, allowed, evidence_numbers)
            if corrupted is None or corrupted == answer:
                rows.append({"article": src["article_or_clause"][:12], "fault": name, "applied": False})
                continue
            result, ms = timed_validate(corrupted, [src])
            latencies.append(ms)
            rows.append({"article": src["article_or_clause"][:12], "fault": name, "applied": True,
                         "valid": result.valid, "codes": list(result.codes),
                         "repairable": result.repairable})

    multi = multi_source_faults(sources, rng)
    rows_multi = multi
    summary = {}
    for name in ["cross_article_misattribution", "cross_source_number"]:
        applied = [r for r in multi if r["fault"] == name]
        summary[name] = {"n": len(applied), "flagged": sum(not r["valid"] for r in applied),
                         "codes": sorted({c for r in applied for c in r["codes"]})}
    for name in ["none", *FAULTS]:
        applied = [r for r in rows if r["fault"] == name and r["applied"]]
        if not applied:
            continue
        flagged = [r for r in applied if not r["valid"]]
        routed_factual = [r for r in flagged if not r["repairable"]]
        summary[name] = {
            "n": len(applied),
            "flagged": len(flagged),
            "flag_rate": round(len(flagged) / len(applied), 4),
            "routed_to_fallback": len(routed_factual),
            "codes": sorted({c for r in flagged for c in r["codes"]}),
        }
    summary["_latency_ms"] = {
        "calls": len(latencies),
        "median": round(statistics.median(latencies), 3),
        "p95": round(sorted(latencies)[int(0.95 * len(latencies)) - 1], 3),
        "max": round(max(latencies), 3),
    }
    summary["_corpus"] = {"chunks_with_article": len(sources),
                          "articles": len({article_no(s) for s in sources}), "seed": SEED}
    json.dump({"summary": summary, "rows": rows, "rows_multi": rows_multi}, open(out_path, "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
