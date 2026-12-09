# test_questions.json: held-out test set (O‘RQ-850 "On Competition")

- Created 2026-12-09, before any system tuning, and frozen from that date. Do not edit it or tune against it. Any change requires a new versioned file.
- 100 Uzbek (Latin) questions written by hand from `statute_latin.json` (articles 1-49). They do not reuse or paraphrase the 99 development questions in `experiments/llm_eval/questions.json`.
- Counts by type: definition 20, specific 30, scenario 20, compound 15 (two gold articles each), unanswerable 15 (`answerable: false`; the closest related articles are listed).
- `key_facts` (1-4 per item) are the grading key. They quote or closely paraphrase the statute, and each figure gives the statute's words with the digits in brackets (e.g. "o‘ttiz ming [30 000] baravari"). For scenario items, a key fact may state the expected conclusion. For unanswerable items, the key facts say what the law does and does not set.
- Coverage: 44 of 49 articles. Articles 45-49 are used twice (45, 48). One question names an article number. Some unanswerable items target topics that are delegated to the Cabinet of Ministers or left to "qonunchilik". Article 46 quotes Administrative Code fines, so no unanswerable item asks about those.
- Integrity: check the sha256 of test_questions.json against the value recorded at freeze time.
