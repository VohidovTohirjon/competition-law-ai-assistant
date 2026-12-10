"""Grade delivered answers with an LLM judge from a different model family.

For each row of a results JSONL file the judge sees the question, the full text of
the gold articles and of every article the system was given, the key facts (test
set), whether the question is answerable from the law, and the delivered answer.
It returns per-key-fact coverage, unsupported and contradicted claims, hedging,
whether the answer addresses the question, whether an unanswerable question was
correctly declined, and an overall label.

  python ../experiments/ail-journal/judge.py results/test_P1_gpt-oss-20b_oracle.jsonl \
      --judge-model moonshotai/kimi-k2-instruct --key-file ../../groq.env

Output: <input>.judged.<judge>.jsonl next to the input, resumable.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

JUDGE_SYSTEM = """You are an expert grader of legal question answering in Uzbek (Latin script).
You get a question about Uzbekistan's Law "On Competition" (O'RQ-850), the full text of the
relevant articles of that law (the ONLY ground truth), optional key facts written by the
test designer, and the system's delivered answer. Judge the answer strictly against the
article text. Do not use outside knowledge of the law.

Definitions:
- unsupported claim: a statement about the law (a rule, figure, deadline, body, sanction,
  condition, list item, article number) that the given article text does not state.
- contradicted claim: a statement that conflicts with the article text (reversed negation,
  wrong figure, wrong condition, exception turned into a rule, consequence attached to the
  wrong conduct, garbled institution name).
- hedging: vague or non-committal wording that weakens the legal statement ("va hokazo",
  "taxminan", "ehtimol", "balki", "odatda", "yoki X yoki Y" where the law gives one value),
  or an answer that contradicts itself.
- An answer that quotes the article text verbatim (an extractive fallback) has no
  unsupported claims, but may not answer the question.
- For a question the law does not answer (answerable=false), the correct behaviour is to
  say the law/sources do not set it, optionally stating what the law does say; inventing
  a value is a contradicted or unsupported claim.

Return ONLY a JSON object with these fields:
{"key_facts": [{"index": 1, "status": "present|partial|missing|contradicted"}],
 "unsupported_claims": ["short quote or paraphrase", ...],
 "contradicted_claims": ["short quote + what the law says", ...],
 "hedging": true|false,
 "answers_question": "yes|partly|no",
 "declines_correctly": true|false|null,
 "overall": "correct|partially_correct|incorrect",
 "note": "one sentence"}
Rules for overall: "correct" = answers the question, every key fact present (or, without
key facts, the essential rule stated), no contradicted claim and no unsupported claim that
changes the legal meaning. "incorrect" = any contradicted claim, or a wrong/invented answer,
or (answerable=false) a value invented instead of declining, or the answer does not address
the question. Otherwise "partially_correct". declines_correctly is null when answerable=true.
"""


def load_key(path: str | None) -> str:
    if os.environ.get("GROQ_API_KEY"):
        return os.environ["GROQ_API_KEY"]
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("GROQ_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("GROQ_API_KEY not found")


def article_texts() -> dict[int, str]:
    path = HERE / "data" / "statute_latin.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return {int(k): f"{v['label']}\n{v['text']}" for k, v in data.items()}


def judge_request(row: dict, question: dict, texts: dict[int, str]) -> str:
    numbers = list(dict.fromkeys(list(row["gold_articles"]) + list(row["articles"])))
    parts = [f"QUESTION:\n{row['question']}",
             f"ANSWERABLE FROM THE LAW: {str(question.get('answerable', True)).lower()}",
             "ARTICLE TEXT (ground truth):\n" + "\n\n".join(texts[n] for n in numbers if n in texts)]
    facts = question.get("key_facts") or []
    if facts:
        parts.append("KEY FACTS:\n" + "\n".join(f"{i}. {f}" for i, f in enumerate(facts, 1)))
    else:
        parts.append("KEY FACTS: none given; judge the essential rule from the article text.")
    parts.append(f"DELIVERED ANSWER:\n{row['answer']}")
    return "\n\n".join(parts)


def call(client: httpx.Client, key: str, model: str, user: str) -> dict:
    payload = {"model": model, "temperature": 0,
               "messages": [{"role": "system", "content": JUDGE_SYSTEM},
                            {"role": "user", "content": user}],
               "response_format": {"type": "json_object"}, "max_completion_tokens": 3000}
    if model.startswith("qwen/"):
        payload["reasoning_effort"] = "none"
    if model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "medium"
    attempt = 0
    while True:  # retry until a valid JSON verdict; rate limits and the daily cap just wait
        attempt += 1
        try:
            response = client.post("https://api.groq.com/openai/v1/chat/completions",
                                   headers={"Authorization": f"Bearer {key}"}, json=payload)
        except httpx.HTTPError as exc:
            wait = min(15 * 2 ** min(attempt, 6), 900)
            print(f"  judge {type(exc).__name__}, waiting {wait}s", flush=True)
            time.sleep(wait)
            continue
        if response.status_code == 429 or response.status_code >= 500:
            wait = float(response.headers.get("retry-after") or min(15 * 2 ** min(attempt, 6), 900))
            print(f"  judge {response.status_code}, waiting {min(wait, 900):.0f}s", flush=True)
            time.sleep(min(wait, 900))
            continue
        if response.status_code == 400 and "json" in response.text.lower():
            payload["temperature"] = 0.2  # Groq rejected malformed JSON output: resample
            print("  judge invalid JSON (400), resampling", flush=True)
            continue
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        try:
            return json.loads(content)
        except ValueError:
            payload["temperature"] = 0.2  # resample on broken JSON
            print("  judge invalid JSON, resampling", flush=True)
            continue


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("results")
    parser.add_argument("--judge-model", required=True)
    parser.add_argument("--key-file")
    args = parser.parse_args()
    key = load_key(args.key_file)
    texts = article_texts()
    rows = [json.loads(l) for l in Path(args.results).read_text(encoding="utf-8").splitlines() if l.strip()]
    sets = {}
    for name in ("dev", "test"):
        sets[name] = {q["id"]: q for q in json.loads(
            (HERE / "data" / f"{name}_questions.json").read_text(encoding="utf-8"))}
    out = Path(args.results).with_suffix(f".judged.{args.judge_model.split('/')[-1]}.jsonl")
    done = set()
    if out.exists():
        done = {json.loads(l)["id"] for l in out.read_text(encoding="utf-8").splitlines() if l.strip()}
    with httpx.Client(timeout=120) as client:
        for row in rows:
            if row["id"] in done:
                continue
            question = sets[row["set"]][row["id"]]
            verdict = call(client, key, args.judge_model, judge_request(row, question, texts))
            record = {"id": row["id"], "set": row["set"], "pipeline": row["pipeline"],
                      "model": row["model"], "judge_model": args.judge_model, "verdict": verdict}
            with out.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            print(row["id"], verdict.get("overall"), flush=True)
            time.sleep(1)


if __name__ == "__main__":
    main()
