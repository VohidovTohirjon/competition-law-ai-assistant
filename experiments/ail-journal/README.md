# Journal study: verified generation for Norma (Artificial Intelligence and Law)

Code and data for the experiments of the journal article. Everything runs Norma's own
backend code; only settings, prompt version and validator version differ.

## Data
- `data/dev_questions.json`: 99 development questions (the COLING-draft set). All
  validator v3/v4 checks and prompt v2 rules were designed while reading answers to
  these questions, so dev results are optimistic for the new pipeline.
- `data/test_questions.json`: 100 held-out questions with key facts, written and
  frozen on 2026-12-09 before any tuning (sha256
  a081d20de2157d86b98e40740e029270ebfc079a2e9e134c17d634e9e11e847d). See
  `data/test_questions_README.md`.
- `data/statute_latin.json`: the 49 articles in Latin script (grading ground truth).

## Pipelines
| id  | prompt | validator | budget | correction | verifier | prune |
|-----|--------|-----------|--------|------------|----------|-------|
| P0  | v1 (deployed) | v1 (deployed) | 1024 | presentation errors only | no | no |
| P1a | v2 | v4 | 2048 | presentation errors only | no | no |
| P1  | v2 | v4 | 2048 | every failure, quotes previous answer | gpt-oss-120b | yes |

## Run (Windows PowerShell, from `backend\`)
```powershell
..\..\.venv\Scripts\Activate.ps1
python ..\experiments\ail-journal\run_pipeline.py --set test --pipeline P1 --model openai/gpt-oss-20b --key-file ..\..\groq.env --limit 3
.\..\experiments\ail-journal\run_all.ps1
```
Results go to `experiments/ail-journal/results/*.jsonl` (resumable), judge verdicts to
`*.judged.<judge>.jsonl`. The Groq key is read from `groq.env` outside the repository
and is never printed or written.
