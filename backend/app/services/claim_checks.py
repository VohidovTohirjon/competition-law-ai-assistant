"""Claim-level checks added for the journal study (validator v4).

The string-level validator (grounding.validate_legal_answer) checks each claimed
figure, article, act number, year, title and quotation against the union of all
retrieved evidence. A reading of real model answers found four error classes that
this design cannot see:

* a figure or article number that is in the evidence, but in another cited source
  than the one the sentence cites (cross-source attribution);
* a qualifier or verb whose polarity is flipped relative to the passage it
  paraphrases ("asossiz" -> "asosiy", "tatbiq etilmaydi" -> "tatbiq etiladi");
* a garbled institution name ("Vazirlar Qog'ozi" for "Vazirlar Mahkamasi");
* hedged or self-counted statements ("va hokazo", "quyidagi 13 ta holat").

Each check returns (code, message) pairs. They are deterministic, need no model,
and run in a few milliseconds.
"""
from __future__ import annotations

import re

CITATION_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
APOS = str.maketrans({"’": "'", "‘": "'", "ʻ": "'", "`": "'", "ʼ": "'",
                      "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-"})


def norm(value: str) -> str:
    return re.sub(r"\s+", " ", value.translate(APOS).lower()).strip()


def words(value: str) -> list[str]:
    return re.findall(r"[a-zа-яўқғҳё']+", norm(value))


def claim_lines(answer: str) -> list[tuple[str, tuple[int, ...]]]:
    """Content lines of a rendered answer with the citation numbers each carries."""
    result = []
    for line in answer.splitlines():
        if not line.strip() or re.fullmatch(r"\s*(?:\*\*[^*]+\*\*:?|#{1,4}\s.*)", line.rstrip()):
            continue
        ids: list[int] = []
        for match in CITATION_RE.finditer(line):
            ids.extend(int(value) for value in match.group(1).split(","))
        result.append((CITATION_RE.sub("", line).strip(), tuple(dict.fromkeys(ids))))
    return result


# --------------------------------------------------------------------------- polarity
# Uzbek negates a verb inside the word: etiladi / etilmaydi, taqiqlanadi /
# taqiqlanmaydi. "emas" negates the preceding word. Some qualifiers are lexical
# opposites that differ by a few letters (asossiz "without grounds" / asosiy "main").
# Only finite present-future forms: conditionals ("bo'lsa" / "bo'lmasa") and
# participles occur in both polarities inside one correct paraphrase.
NEG_VERB_RE = re.compile(r"^([a-z']{3,})(?:ma)(ydi|ydilar)$")
POS_VERB_RE = re.compile(r"^([a-z']{3,})(adi|ydi|adilar|ydilar)$")
LEXICAL_OPPOSITES = [
    ("asossiz", "asosiy"), ("asossiz", "asosli"),
    ("taqiqlanadi", "ruxsat"), ("haqiqiy emas", "haqiqiy"),
    ("foydali", "zararli"), ("manfaat", "zarar"), ("foyda", "zarar"),
    ("mustasno", "shu jumladan"), ("majburiy", "ixtiyoriy"), ("majburiy", "tavsiyaviy"),
]
STOP = {"va", "yoki", "bilan", "uchun", "bu", "ushbu", "mazkur", "hamda", "shu", "jumladan",
        "bo'lgan", "bo'lsa", "qilish", "etish", "tomonidan", "ularning", "uning", "o'z", "har",
        "bir", "ham", "esa", "deb", "agar", "yoxud", "shuningdek", "tegishli", "quyidagi"}


def _stem(token: str) -> str:
    return token[:6]


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.;:!?])\s+|\n+", text) if len(part.strip()) > 15]


def _content(tokens: list[str]) -> set[str]:
    return {_stem(token) for token in tokens if len(token) > 3 and token not in STOP}


def _negated(tokens: list[str]) -> dict[str, bool]:
    """Verb stem -> negated? for every finite verb form in the token list."""
    result: dict[str, bool] = {}
    for index, token in enumerate(tokens):
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        neg = NEG_VERB_RE.match(token)
        if neg and len(neg.group(1)) >= 4:
            result[neg.group(1)[:7]] = True
            continue
        pos = POS_VERB_RE.match(token)
        if pos and len(pos.group(1)) >= 4:
            stem = pos.group(1)[:7]
            result.setdefault(stem, following == "emas")
    return result


def _best_evidence_sentence(sentence: str, evidence: str) -> tuple[str, float]:
    claim = _content(words(sentence))
    best, score = "", 0.0
    if not claim:
        return best, score
    for candidate in _sentences(evidence):
        other = _content(words(candidate))
        if not other:
            continue
        overlap = len(claim & other) / len(claim)
        if overlap > score:
            best, score = candidate, overlap
    return best, score


def _emas_flip(claim: list[str], source: list[str]) -> str | None:
    """"mumkin emas" in the source but plain "mumkin" in the claim, or the reverse."""
    def negated_words(tokens):
        return {tokens[i - 1] for i in range(1, len(tokens)) if tokens[i] == "emas"}
    source_neg, claim_neg = negated_words(source), negated_words(claim)
    for word in source_neg - claim_neg:
        if word in claim and len(word) > 3:
            return f"{word} emas ≠ {word}"
    for word in claim_neg - source_neg:
        if word in source and len(word) > 3:
            return f"{word} ≠ {word} emas"
    return None


def _suffix_opposites(claim: list[str], source: list[str]) -> list[tuple[str, str]]:
    """Uzbek -li / -siz adjectives are opposites (asosli / asossiz, huquqli / huquqsiz)."""
    pairs = []
    for token in set(source) | set(claim):
        if token.endswith("siz") and len(token) > 5:
            pairs.append((token, token[:-3] + "li"))
    return pairs


def polarity_mismatches(answer: str, evidence_by_id: dict[int, str],
                        min_overlap: float = 0.5) -> list[str]:
    """Answer sentences whose polarity differs from the passage they paraphrase."""
    problems: list[str] = []
    all_evidence = "\n".join(evidence_by_id.values())
    for text, ids in claim_lines(answer):
        evidence = "\n".join(evidence_by_id[i] for i in ids if i in evidence_by_id) or all_evidence
        for sentence in _sentences(text) or [text]:
            match, score = _best_evidence_sentence(sentence, evidence)
            if score < min_overlap:
                continue
            claim_tokens, source_tokens = words(sentence), words(match)
            claim_text, source_text = " ".join(claim_tokens), " ".join(source_tokens)
            claim_neg, source_neg = _negated(claim_tokens), _negated(source_tokens)
            for stem, negated in claim_neg.items():
                if stem in source_neg and source_neg[stem] != negated:
                    problems.append(f"'{sentence[:70]}' ({'inkor' if negated else 'tasdiq'}: {stem}…)")
                    break
            else:
                emas_flip = _emas_flip(claim_tokens, source_tokens)
                if emas_flip:
                    problems.append(f"'{sentence[:70]}' ({emas_flip})")
                    continue
                for word_a, word_b in LEXICAL_OPPOSITES + _suffix_opposites(claim_tokens, source_tokens):
                    for left, right in ((word_a, word_b), (word_b, word_a)):
                        if (re.search(rf"\b{left}", claim_text) and not re.search(rf"\b{left}", source_text)
                                and re.search(rf"\b{right}", source_text)
                                and not re.search(rf"\b{right}", claim_text)):
                            problems.append(f"'{sentence[:70]}' ({left} ≠ {right})")
                            break
                    else:
                        continue
                    break
    return list(dict.fromkeys(problems))


# ----------------------------------------------------------------- institution names
INSTITUTION_HEADS = ("mahkamasi", "majlisi", "majlis", "senati", "palatasi", "qo'mitasi",
                     "vazirligi", "agentligi", "inspeksiyasi", "sudi", "banki", "administratsiyasi",
                     "kengashi", "prokuraturasi", "hokimligi")
NAME_FIRST_WORDS = {"vazirlar", "oliy", "markaziy", "konstitutsiyaviy", "vaziri", "vaqf"}
KNOWN_INSTITUTIONS = {"vazirlar mahkamasi", "oliy majlis", "oliy majlisi", "oliy sud", "oliy sudi",
                      "markaziy bank", "markaziy banki", "prezident administratsiyasi",
                      "prezidenti administratsiyasi", "qonunchilik palatasi", "oliy majlisning senati",
                      "oliy majlisi senati", "iqtisodiy sud", "iqtisodiy sudi"}


def unsupported_institutions(answer: str, evidence: str, question: str = "") -> list[str]:
    """Two-word institution names ("X Mahkamasi") that neither the evidence nor the
    question nor the list of real national bodies contains."""
    known = norm(evidence + " " + question)
    found: list[str] = []
    for match in re.finditer(r"([A-ZА-ЯЎҚҒҲ][\w'‘’ʻ`-]+)\s+([\w'‘’ʻ`-]+)", answer):
        first, second = norm(match.group(1)), norm(match.group(2))
        before = answer[:match.start()].rstrip(" *-•\t")
        sentence_start = not before or before[-1] in ".!?:;\n)]" or re.search(r"\d[.)]$", before)
        if sentence_start and first not in NAME_FIRST_WORDS:
            continue  # a capital at the start of a sentence is not a proper name
        head = next((h for h in INSTITUTION_HEADS if second.startswith(h.rstrip("i"))), None)
        if not head:
            continue
        stem = second[:max(4, len(head) - 2)]
        if any(name.startswith(f"{first} {stem}") for name in KNOWN_INSTITUTIONS):
            continue
        if re.search(rf"\b{re.escape(first)} {re.escape(stem)}", known):
            continue
        found.append(f"{match.group(1)} {match.group(2)}")
    # The same garbling on the first word: "Vazirlar Qog'ozi" -- a known first word
    # with a head noun that is not an institution at all.
    for match in re.finditer(r"\bVazirlar\s+([\w'‘’ʻ`-]+)", answer):
        if not norm(match.group(1)).startswith("mahkama"):
            found.append(f"Vazirlar {match.group(1)}")
    return list(dict.fromkeys(found))


# ------------------------------------------------------------- per-source attribution
def wrong_source_figures(answer: str, evidence_by_id: dict[int, str],
                         supported) -> list[str]:
    """Figures a line asserts that are absent from the sources it cites but present
    in another retrieved source. `supported(number, evidence) -> bool` is the
    validator's own whole-figure matcher, so script and number-word handling agree."""
    if len(evidence_by_id) < 2:
        return []
    problems: list[str] = []
    for text, ids in claim_lines(answer):
        cited = [i for i in ids if i in evidence_by_id]
        if not cited:
            continue
        own = "\n".join(evidence_by_id[i] for i in cited)
        others = "\n".join(v for k, v in evidence_by_id.items() if k not in cited)
        for number in supported.claimed(text):
            if not supported.ok(number, own) and supported.ok(number, others):
                problems.append(f"{number} ([{', '.join(map(str, cited))}] emas)")
    return list(dict.fromkeys(problems))


def wrong_source_articles(answer: str, evidence_by_id: dict[int, str],
                          label_by_id: dict[int, str]) -> list[str]:
    """A line that says "N-modda" while citing a source whose own label is a different
    article, when another retrieved source IS article N: a claim moved between sources."""
    article_re = re.compile(r"\b(\d{1,3})\s*-?\s*modda", re.IGNORECASE)
    own_number = {}
    for key, label in label_by_id.items():
        match = re.match(r"\s*(\d{1,3})", norm(label))
        if match:
            own_number[key] = int(match.group(1))
    problems: list[str] = []
    for text, ids in claim_lines(answer):
        cited = [i for i in ids if i in own_number]
        if not cited:
            continue
        for match in article_re.finditer(norm(text)):
            number = int(match.group(1))
            cited_numbers = {own_number[i] for i in cited}
            mentioned = any(re.search(rf"\b{number}\s*-?\s*mod", norm(evidence_by_id.get(i, "")))
                            for i in cited)
            if number not in cited_numbers and not mentioned and number in own_number.values():
                problems.append(f"{number}-modda ([{', '.join(map(str, cited))}] boshqa modda)")
    return list(dict.fromkeys(problems))


# ------------------------------------------------------------- hedging and self-count
HEDGE_RE = re.compile(r"\b(?:va hokazo|va boshqalar|taxminan|ehtimol|balki|odatda|"
                      r"tahminan|yoki\s+\d+\s*%?\s*yoki)\b", re.IGNORECASE)
SELF_COUNT_RE = re.compile(r"\b(?:quyidagi|jami|hammasi|barcha)\s+(\d{1,2})\s*(?:ta|band|holat|shart|"
                           r"mezon|asos|vazifa|tamoyil|printsip)", re.IGNORECASE)


def hedges(answer: str, evidence: str = "") -> list[str]:
    """Vague wording the evidence itself does not use ("va hokazo", "taxminan")."""
    known = norm(evidence)
    return list(dict.fromkeys(match.group(0) for match in HEDGE_RE.finditer(norm(answer))
                              if match.group(0) not in known))


def self_counts(answer: str, evidence: str, count_words) -> list[str]:
    """"quyidagi 13 ta holat": a count the statute does not state is the model counting
    its own list (often wrongly) and presenting the count as law."""
    known = norm(evidence)
    result = []
    for match in SELF_COUNT_RE.finditer(norm(answer)):
        value = int(match.group(1))
        spelled = count_words(value) or ""
        if not re.search(rf"\b{value}\b", known) and not (spelled and spelled in known):
            result.append(match.group(0))
    return result
