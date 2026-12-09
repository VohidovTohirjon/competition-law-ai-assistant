"""Regression tests for the v4 claim-level checks (app/services/claim_checks.py).

Each case is a real error class seen in model answers on the development questions:
polarity flips, garbled institution names, figures and articles moved between
sources, hedges and self-counted lists. Faithful paraphrases must stay valid.
"""
from app.services.grounding import validate_legal_answer


def _src(n, article, text):
    return {"citation_number": n, "article_or_clause": article, "full_excerpt": text,
            "document_title": "Raqobat to‘g‘risida"}


ART_10 = _src(1, "10-modda. Ustun mavqeni suiiste’mol qilish",
              "Tovarni ishlab chiqarish yoki realizatsiya qilish imkoniyati bo‘lgan taqdirda "
              "uni sotishdan asossiz ravishda bosh tortish taqiqlanadi.")
ART_13 = _src(2, "13-modda. Iqtisodiy jamlanish",
              "Agar ishtirokchilarning bozordagi ulushi 40 foizdan oshsa, kelishuv "
              "vakolatli organ bilan oldindan kelishiladi.")
ART_5 = _src(3, "5-modda. Qonunning qo‘llanilishi",
             "Ushbu Qonun intellektual mulk obyektlariga oid munosabatlarga tatbiq etilmaydi. "
             "Raqobat sohasidagi davlat siyosati Vazirlar Mahkamasi tomonidan amalga oshiriladi.")


def codes(answer, sources, question=""):
    return validate_legal_answer(answer, sources, question).codes


def test_faithful_paraphrase_stays_valid():
    answer = ("Tovarni sotishdan asossiz ravishda bosh tortish taqiqlanadi [1].\n"
              "Ulush 40 foizdan oshsa, kelishuv oldindan kelishiladi [2].")
    assert codes(answer, [ART_10, ART_13]) == ()


def test_lexical_polarity_flip_is_rejected():
    answer = "Tovarni sotishdan asosiy ravishda bosh tortish taqiqlanadi [1]."
    assert "polarity_mismatch" in codes(answer, [ART_10])


def test_verb_polarity_flip_is_rejected():
    answer = "Ushbu Qonun intellektual mulk obyektlariga oid munosabatlarga tatbiq etiladi [3]."
    assert "polarity_mismatch" in codes(answer, [ART_5])


def test_garbled_institution_name_is_rejected_and_real_name_accepted():
    bad = "Raqobat sohasidagi davlat siyosatini Vazirlar Qog‘ozi amalga oshiradi [3]."
    good = "Raqobat sohasidagi davlat siyosatini Vazirlar Mahkamasining qarori bilan amalga oshiriladi [3]."
    assert "name_unsupported" in codes(bad, [ART_5])
    assert "name_unsupported" not in codes(good, [ART_5])


def test_figure_from_another_source_is_rejected():
    answer = "Sotishdan bosh tortish 40 foizdan oshsa taqiqlanadi [1].\nKelishuv kelishiladi [2]."
    assert "number_wrong_source" in codes(answer, [ART_10, ART_13])


def test_article_attributed_to_the_wrong_source_is_rejected():
    answer = "13-moddaga ko‘ra sotishdan asossiz bosh tortish taqiqlanadi [1].\nUlush 40 foiz [2]."
    assert "article_wrong_source" in codes(answer, [ART_10, ART_13])


def test_hedge_is_repairable_unless_the_statute_uses_it():
    result = validate_legal_answer("Taqiqlar: sotishdan bosh tortish va hokazo [1].", [ART_10])
    assert "hedged_claim" in result.codes and result.repairable
    quoted = _src(1, "3-modda", "Tovarlar, ishlar, xizmatlar va boshqalar.")
    assert "hedged_claim" not in codes("Tovarlar, ishlar, xizmatlar va boshqalar [1].", [quoted])


def test_self_count_not_in_statute_is_rejected():
    result = validate_legal_answer("Qonunda quyidagi 13 ta holat bor: bosh tortish [1].", [ART_10])
    assert "count_unsupported" in result.codes


def test_name_given_in_the_question_is_accepted():
    answer = "Oliy Majlis Senati bu masalani ko‘rib chiqadi deb aytilmagan [1]."
    assert "name_unsupported" not in codes(answer, [ART_10], "Oliy Majlis Senati nima qiladi?")


def test_conditional_forms_do_not_count_as_polarity():
    answer = "Imkoniyati bo‘lmasa emas, bo‘lgan taqdirda sotishdan asossiz bosh tortish taqiqlanadi [1]."
    assert "polarity_mismatch" not in codes(answer, [ART_10])
