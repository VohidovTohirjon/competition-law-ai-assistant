"""Run one pipeline configuration over a question set and log every stage.

Pipelines (all use Norma's own code from backend/; only settings and prompt differ):

  P0   the deployed system: production prompt (v1), validator v1, 1024-token budget,
       correction only for presentation errors, else extractive fallback.
  P1a  hardened prompt (v2) + validator v4 (claim checks), 2048-token budget,
       original correction policy, no model verifier.
  P1   P1a + model claim verifier + correction for every failure (quoting the
       previous answer and the problems) + pruning to verified blocks + fallback.

Retrieval:
  oracle  the gold articles of each question (unanswerable items: the closest
          articles listed in the question file) -- isolates generation;
  dense   top-k articles by BGE-M3 cosine similarity (end-to-end).

Run from backend/ of this branch (Windows PowerShell example in README.md):

  python ../experiments/ail-journal/run_pipeline.py --set test --pipeline P1 \
      --model openai/gpt-oss-20b --key-file ../../groq.env

The output is a JSONL file (one row per question) and is resumable: rows already in
the file are skipped. Provider errors (rate limit, outage) are retried with backoff
and are never recorded as model answers; a length cut-off is a real outcome.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
DOCX = REPO / "legal-corpus" / "raqobat-togrisida-orq-850.docx"
DOC_NAME = "Raqobat to‘g‘risida (O‘RQ-850)"
PROVIDER_FAILURES = {"rate_limited", "timeout", "provider_unavailable"}
SHORT_COOLDOWN = 120  # seconds; a 429 asking for at most this long is a per-minute limit
_COOLDOWN = {"until": 0.0}


def track_cooldowns() -> None:
    """Remember the latest provider-requested cooldown (Groq retry-after) so the retry loop
    can wait exactly that long after a short per-minute 429 instead of backing off for minutes.
    Only waiting changes; requests, prompts and recorded rows are untouched."""
    from app.services import llm
    if getattr(llm.OpenAICompatibleProvider._cool_down, "_tracked", False):
        return
    original = llm.OpenAICompatibleProvider._cool_down

    def cool_down(self, model, seconds):
        _COOLDOWN["until"] = max(_COOLDOWN["until"], time.monotonic() + max(seconds, 1))
        return original(self, model, seconds)

    cool_down._tracked = True
    llm.OpenAICompatibleProvider._cool_down = cool_down


def load_key(path: str | None) -> None:
    """Read GROQ_API_KEY from a one-line KEY=VALUE file into the environment.
    The value is never printed or written anywhere."""
    if os.environ.get("GROQ_API_KEY") or not path:
        return
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("GROQ_API_KEY="):
            os.environ["GROQ_API_KEY"] = line.split("=", 1)[1].strip().strip('"').strip("'")
            return
    raise SystemExit("GROQ_API_KEY line not found in key file")


def configure(pipeline: str, model: str, verifier_model: str) -> None:
    os.environ.setdefault("SECRET_KEY", "x" * 40)
    os.environ.setdefault("DATABASE_URL", "sqlite:///./norma-experiment.db")
    os.environ["LLM_PROVIDER"] = "groq"
    os.environ["LLM_FALLBACK_ENABLED"] = "false"
    # One model only: the router must not silently switch to another model.
    os.environ["GROQ_MODEL"] = model
    os.environ["GROQ_MODELS"] = model
    os.environ["GROQ_TIMEOUT_SECONDS"] = "90"
    os.environ["ANSWER_CACHE_ENABLED"] = "false"
    os.environ["LEGAL_VERIFIER_MODEL"] = verifier_model
    os.environ["LEGAL_VERIFIER_RETRIES"] = "6"
    if pipeline == "P0":
        os.environ["LLM_MAX_TOKENS_LEGAL"] = "1024"
        os.environ["LEGAL_CLAIM_VERIFIER"] = "false"
    elif pipeline == "P1a":
        os.environ["LLM_MAX_TOKENS_LEGAL"] = "2048"
        os.environ["LEGAL_CLAIM_VERIFIER"] = "false"
    elif pipeline == "P1":
        os.environ["LLM_MAX_TOKENS_LEGAL"] = "2048"
        os.environ["LEGAL_CLAIM_VERIFIER"] = "true"
    else:
        raise SystemExit(f"unknown pipeline {pipeline}")


def configure_local_generator(base_url: str, local_model: str) -> None:
    """Generator on a self-hosted OpenAI-compatible server (e.g. Ollama); verifier stays on Groq."""
    os.environ["LLM_PROVIDER"] = "local"
    os.environ["LOCAL_LLM_BASE_URL"] = base_url
    os.environ["LOCAL_LLM_MODEL"] = local_model
    os.environ["LOCAL_LLM_MODELS"] = local_model
    os.environ["LOCAL_LLM_TIMEOUT_SECONDS"] = "600"
    os.environ["LOCAL_LLM_STRICT_SCHEMA"] = "true"
    # Same reasoning effort the Groq generator uses (the code default).
    os.environ["LOCAL_LLM_REASONING_EFFORT"] = os.environ.get("GROQ_REASONING_EFFORT", "low")


def pin_verifier_to_groq(verifier_model: str) -> None:
    """The claim verifier normally reuses the primary profile; with a local generator it
    must still call Groq, so give it its own Groq profile with only the verifier model."""
    from dataclasses import replace
    from app.config import get_settings
    from app.services import claim_verifier, llm
    profile = replace(llm._groq_profile(get_settings()), models=(verifier_model,))
    provider = llm.OpenAICompatibleProvider(profile)
    claim_verifier._verifier_provider = lambda: provider


def article_sources() -> dict[int, dict]:
    """One source per article, chunks merged as the production expansion does."""
    from app.services.documents import parse_file
    from app.services.rag import chunk_text
    chunks = chunk_text(parse_file("docx", DOCX.read_bytes()), legal=True)
    by_article: dict[int, dict] = {}
    for chunk in chunks:
        if not chunk["article"]:
            continue
        number = int(re.match(r"\s*(\d+)", chunk["article"]).group(1))
        piece = re.sub(r"\s+", " ", chunk["text"]).strip()
        entry = by_article.setdefault(number, {"article_or_clause": chunk["article"], "full": ""})
        full = entry["full"]
        overlap = 0
        for size in range(min(len(full), len(piece)), 39, -1):
            if full[-size:] == piece[:size]:
                overlap = size
                break
        entry["full"] = f"{full} {piece[overlap:]}".strip()
    return {n: {"document_name": DOC_NAME, "document_id": "orq-850", "nhh_id": "orq-850",
                "article_or_clause": e["article_or_clause"], "display_label": f"{n}-modda",
                "excerpt": e["full"][:700], "full_excerpt": e["full"], "evidence_type": "nhh",
                "url": "https://lex.uz/docs/6518381"} for n, e in by_article.items()}


class DenseRetriever:
    """BGE-M3 over whole articles (Latin script as the corpus is stored)."""

    def __init__(self, articles: dict[int, dict]):
        from sentence_transformers import SentenceTransformer
        from app.services.grounding import _map_cyrillic  # the statute is stored in Cyrillic
        self.model = SentenceTransformer("BAAI/bge-m3", device=os.environ.get("EMBED_DEVICE", "cpu"))
        self.numbers = sorted(articles)
        texts = [_map_cyrillic(f"{articles[n]['article_or_clause']}\n{articles[n]['full_excerpt']}")
                 for n in self.numbers]
        self.matrix = self.model.encode(texts, normalize_embeddings=True, batch_size=4,
                                        show_progress_bar=False)

    def top(self, question: str, k: int) -> list[int]:
        vector = self.model.encode([question], normalize_embeddings=True, show_progress_bar=False)[0]
        scores = self.matrix @ vector
        order = sorted(range(len(self.numbers)), key=lambda i: -float(scores[i]))
        return [self.numbers[i] for i in order[:k]]


def build_prompt(question: str, sources: list[dict]) -> str:
    """Exactly the production legal prompt (ai_agent.legal_answer)."""
    from app.services.ai_agent import _enumeration_is_on_topic, grounded_source_context
    from app.services.legal_facts import source_enumeration
    list_hint = ""
    for source in sources:
        enumerated = source_enumeration(source)
        if enumerated and _enumeration_is_on_topic(question, source, enumerated[0]):
            lead, items = enumerated
            list_hint += (f"\nESLATMA: [MANBA {source['citation_number']}] da {len(items)} bandlik "
                          f"rasmiy ro‘yxat bor («{lead[:80]}»); javobda barcha bandlarni qamrab oling.")
    return (f"SAVOL:\n{question}\n\nTEKSHIRILGAN MANBALAR:\n{grounded_source_context(sources)}"
            + list_hint)


async def run_one(q: dict, sources: list[dict], pipeline: str) -> dict:
    from app.services import ai_agent, llm as llm_module
    system = ai_agent.LEGAL_SYSTEM_PROMPT_V1 if pipeline == "P0" else ai_agent.LEGAL_SYSTEM_PROMPT
    trace: list = []
    llm_module.USAGE_LOG = []
    started = time.perf_counter()
    result = await ai_agent.generate_grounded_legal(
        system, build_prompt(q["question"], sources), sources, question=q["question"], trace=trace)
    return {"seconds": round(time.perf_counter() - started, 2), "answer": result.answer,
            "result_kind": result.result_kind, "failure_reason": result.failure_reason,
            "warning": result.warning, "used_sources": [s["citation_number"] for s in result.sources],
            "trace": trace, "usage": llm_module.USAGE_LOG}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--set", choices=["dev", "test"], required=True)
    parser.add_argument("--pipeline", choices=["P0", "P1a", "P1"], required=True)
    parser.add_argument("--model", default="openai/gpt-oss-20b")
    parser.add_argument("--verifier-model", default="openai/gpt-oss-120b")
    parser.add_argument("--retrieval", choices=["oracle", "dense"], default="oracle")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--key-file")
    parser.add_argument("--out")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--pause", type=float, default=1.0, help="seconds between questions")
    parser.add_argument("--generator-base-url", default="",
                        help="self-hosted OpenAI-compatible endpoint for the generator, "
                             "e.g. http://localhost:11434/v1 (Ollama); verifier stays on Groq")
    parser.add_argument("--generator-local-model", default="gpt-oss:20b",
                        help="model name on the self-hosted server")
    args = parser.parse_args()

    load_key(args.key_file)
    configure(args.pipeline, args.model, args.verifier_model)
    host = "local-ollama" if args.generator_base_url else "groq"
    if args.generator_base_url:
        configure_local_generator(args.generator_base_url, args.generator_local_model)
    sys.path.insert(0, os.getcwd())
    from app.services import ai_agent
    track_cooldowns()
    if args.generator_base_url:
        pin_verifier_to_groq(args.verifier_model)
    if args.pipeline == "P0":
        # The deployed validator (main before the journal study), as the system ran.
        sys.path.insert(0, str(HERE))
        import grounding_v1
        ai_agent.validate_legal_answer = lambda answer, sources, extra="": \
            grounding_v1.validate_legal_answer(answer, sources, "")

    questions = json.loads((HERE / "data" / f"{args.set}_questions.json").read_text(encoding="utf-8"))
    if args.limit:
        questions = questions[:args.limit]
    articles = article_sources()
    retriever = DenseRetriever(articles) if args.retrieval == "dense" else None
    slug = args.model.split("/")[-1]
    suffix = "_local" if args.generator_base_url else ""  # never mix hosts within a file
    out = Path(args.out or HERE / "results" / f"{args.set}_{args.pipeline}_{slug}_{args.retrieval}{suffix}.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out.exists():
        done = {json.loads(line)["id"] for line in out.read_text(encoding="utf-8").splitlines() if line.strip()}

    for q in questions:
        if q["id"] in done:
            continue
        numbers = retriever.top(q["question"], args.k) if retriever else list(q["articles"])
        sources = [dict(articles[n], citation_number=i) for i, n in enumerate(numbers, 1)]
        retries, backoff, row = 0, 0, None
        # Retry until a real measurement: a provider failure, or (P1) a verifier error
        # that made the pipeline fail open, is never recorded. Waits cover the daily cap.
        while True:
            _COOLDOWN["until"] = 0.0
            row = await run_one(q, sources, args.pipeline)
            verifier_error = args.pipeline == "P1" and any(
                (t.get("verifier") or {}).get("error") for t in row["trace"] or [])
            if row["failure_reason"] not in PROVIDER_FAILURES and not verifier_error:
                break
            asked = _COOLDOWN["until"] - time.monotonic()
            if 0 < asked <= SHORT_COOLDOWN:
                wait = round(asked) + 5  # short per-minute 429: wait what the provider asked
            else:
                wait = min(30 * 2 ** backoff, 900)  # provider errors and long daily-limit waits
                backoff += 1
            reason = "verifier_error" if verifier_error else row["failure_reason"]
            print(f"{q['id']} provider {reason}, waiting {wait}s", flush=True)
            await asyncio.sleep(wait)
            retries += 1
        row["verifier_error"] = False
        row["generator_host"] = host
        record = {"id": q["id"], "set": args.set, "pipeline": args.pipeline, "model": args.model,
                  "verifier_model": args.verifier_model if args.pipeline == "P1" else None,
                  "retrieval": args.retrieval, "articles": numbers, "gold_articles": q["articles"],
                  "question": q["question"], "provider_retries": retries, **row}
        with out.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        calls = len(row["usage"])
        print(f"{q['id']} {args.pipeline} {row['result_kind']}/{row['failure_reason']} "
              f"{row['seconds']}s calls={calls}", flush=True)
        await asyncio.sleep(args.pause)


if __name__ == "__main__":
    asyncio.run(main())
