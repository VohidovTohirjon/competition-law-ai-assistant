"""The verified pipeline (LEGAL_CLAIM_VERIFIER=true): generate -> deterministic checks
-> model claim verifier -> one correction quoting the problems -> prune -> fallback."""
import pytest

from app.config import get_settings
from app.services import ai_agent, claim_verifier
from app.services.claim_verifier import BlockVerdict, Verification, parse_verdicts
from app.services.llm import llm

SOURCES = [{
    "citation_number": 1, "document_id": "n1",
    "document_name": "Raqobat to‘g‘risida (O‘RQ-850)",
    "article_or_clause": "19-modda. Raqobatga qarshi kelishuvlar",
    "url": "https://lex.uz/docs/6518381",
    "excerpt": "Raqobatga qarshi kelishuvlarni tuzish taqiqlanadi. Bunday kelishuvlar haqiqiy emas.",
    "full_excerpt": "Raqobatga qarshi kelishuvlarni tuzish taqiqlanadi. Bunday kelishuvlar haqiqiy emas.",
    "evidence_type": "nhh",
}]


def blocks(*texts):
    return {"answer_blocks": [{"text": text, "source_ids": ["L1"]} for text in texts]}


@pytest.fixture
def verifier_on(monkeypatch):
    monkeypatch.setenv("LEGAL_CLAIM_VERIFIER", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class Script:
    def __init__(self, monkeypatch, generations, verdicts):
        self.generations, self.verdicts, self.requests, self.verified = list(generations), list(verdicts), [], []

        async def fake_structured(system, user, schema, **options):
            self.requests.append(user)
            return self.generations.pop(0)

        async def fake_verify(answer_blocks, sources):
            self.verified.append([b["text"] for b in answer_blocks])
            return self.verdicts.pop(0)

        monkeypatch.setattr(llm, "generate_structured", fake_structured)
        monkeypatch.setattr(claim_verifier, "verify_blocks", fake_verify)


def ok(n):
    return Verification([BlockVerdict(i, "SUPPORTED") for i in range(1, n + 1)])


@pytest.mark.anyio
async def test_supported_answer_is_delivered_after_one_verification(monkeypatch, verifier_on):
    script = Script(monkeypatch, [blocks("Raqobatga qarshi kelishuvlarni tuzish taqiqlanadi.")], [ok(1)])
    result = await ai_agent.generate_grounded_legal("s", "p", SOURCES, question="kelishuv")
    assert result.result_kind == "ok" and result.failure_reason is None
    assert len(script.requests) == 1 and len(script.verified) == 1


@pytest.mark.anyio
async def test_contradiction_triggers_a_correction_that_quotes_the_problem(monkeypatch, verifier_on):
    wrong = blocks("Raqobatga qarshi kelishuvlar haqiqiy deb topiladi.")
    fixed = blocks("Raqobatga qarshi kelishuvlar haqiqiy emas.")
    bad = Verification([BlockVerdict(1, "CONTRADICTED", "Manbada kelishuvlar haqiqiy emas deyilgan")])
    trace = []
    script = Script(monkeypatch, [wrong, fixed], [bad, ok(1)])
    result = await ai_agent.generate_grounded_legal("s", "p", SOURCES, question="kelishuv", trace=trace)
    assert result.result_kind == "ok"
    assert "haqiqiy emas deyilgan" in script.requests[1]
    assert "OLDINGI JAVOB" in script.requests[1]
    assert [step["attempt"] for step in trace] == [1, 2]


@pytest.mark.anyio
async def test_hard_failure_is_corrected_instead_of_falling_back(monkeypatch, verifier_on):
    invented = blocks("Bu 77-modda bilan tartibga solinadi.")
    fixed = blocks("Raqobatga qarshi kelishuvlarni tuzish taqiqlanadi.")
    script = Script(monkeypatch, [invented, fixed], [ok(1)])
    result = await ai_agent.generate_grounded_legal("s", "p", SOURCES, question="kelishuv")
    assert result.result_kind == "ok" and len(script.requests) == 2


@pytest.mark.anyio
async def test_still_failing_answer_is_pruned_to_its_supported_blocks(monkeypatch, verifier_on):
    mixed = blocks("Raqobatga qarshi kelishuvlarni tuzish taqiqlanadi va bunday kelishuvlar haqiqiy emas.",
                   "Ularni tuzganlar besh yilgacha ozodlikdan mahrum etiladi.")
    verdict = Verification([BlockVerdict(1, "SUPPORTED"), BlockVerdict(2, "NOT_IN_SOURCE", "Jazo manbada yo‘q")])
    script = Script(monkeypatch, [mixed, mixed], [verdict, verdict])
    result = await ai_agent.generate_grounded_legal("s", "p", SOURCES, question="kelishuv")
    assert result.result_kind == "ok" and result.failure_reason == "pruned"
    assert "ozodlikdan" not in result.answer and "taqiqlanadi" in result.answer
    assert len(script.requests) == 2


@pytest.mark.anyio
async def test_nothing_supported_falls_back_to_verified_excerpts(monkeypatch, verifier_on):
    wrong = blocks("Ularni tuzganlar besh yilgacha ozodlikdan mahrum etiladi.")
    bad = Verification([BlockVerdict(1, "NOT_IN_SOURCE", "Jazo manbada yo‘q")])
    Script(monkeypatch, [wrong, wrong], [bad, bad])
    result = await ai_agent.generate_grounded_legal("s", "p", SOURCES, question="kelishuv")
    assert result.result_kind == "source_matches" and result.failure_reason == "validation_failed"


@pytest.mark.anyio
async def test_verifier_outage_does_not_block_a_deterministically_valid_answer(monkeypatch, verifier_on):
    Script(monkeypatch, [blocks("Raqobatga qarshi kelishuvlarni tuzish taqiqlanadi.")],
           [Verification(error="HTTPException: 429")])
    result = await ai_agent.generate_grounded_legal("s", "p", SOURCES, question="kelishuv")
    assert result.result_kind == "ok"


def test_a_block_the_verifier_skipped_is_not_approved():
    verdicts = parse_verdicts({"blocks": [{"block": 1, "verdict": "supported", "problem": ""}]}, 2)
    assert [v.verdict for v in verdicts] == ["SUPPORTED", "NOT_IN_SOURCE"]


def test_question_counts_as_evidence_for_names():
    from app.services.grounding import validate_legal_answer
    answer = "Oliy Majlis Senati haqida manbada ko‘rsatilmagan [1]."
    assert "name_unsupported" not in validate_legal_answer(
        answer, SOURCES, "Oliy Majlis Senati nima qiladi?").codes
