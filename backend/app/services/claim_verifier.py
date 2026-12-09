"""Model-based claim verification of a generated legal answer (journal study, P1).

The deterministic validator checks that every figure, article, date, title and name
in an answer exists in the evidence. It cannot read meaning: a paraphrase that
reverses a condition, merges two items, or states a consequence the article does not
attach to that conduct passes every string check. This module asks a second model to
read each answer block against the sources that block cites and to return one verdict
per block:

* SUPPORTED      every statement in the block is stated by its cited sources;
* CONTRADICTED   a statement conflicts with the cited sources (reversed meaning,
                 wrong figure, wrong condition or consequence);
* NOT_IN_SOURCE  a statement is not in the cited sources (added from model memory).

A block that says the sources do not regulate something counts as SUPPORTED when no
cited source states it. The problems are returned in Uzbek so they can be fed to the
correction round verbatim.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field, replace

from ..config import get_settings
from .llm import OpenAICompatibleProvider, llm

logger = logging.getLogger(__name__)

VERDICTS = ("SUPPORTED", "CONTRADICTED", "NOT_IN_SOURCE")

VERIFIER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["blocks"],
    "properties": {
        "blocks": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["block", "verdict", "problem"],
                "properties": {
                    "block": {"type": "integer"},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "problem": {"type": "string"},
                },
            },
        },
    },
}

VERIFIER_SYSTEM = (
    "Siz huquqiy javoblarni manbaga solishtirib tekshiruvchi qat’iy nazoratchisiz. Sizga "
    "qonun parchalari (L1, L2, ...) va raqamlangan javob bloklari beriladi. Har bir blokni "
    "faqat o‘sha blok ko‘rsatgan manbalarga solishtiring va bitta hukm bering:\n"
    "SUPPORTED — blokdagi har bir da’vo manbada aniq aytilgan (so‘zma-so‘z bo‘lishi shart emas, "
    "lekin ma’no, son, shart, istisno va oqibat aynan bir xil);\n"
    "CONTRADICTED — biror da’vo manbaga zid: ma’no teskari (inkor/tasdiq, asosli/asossiz), "
    "son yoki foiz boshqa, shart yoki istisno o‘zgargan, oqibat boshqa harakatga bog‘langan, "
    "tashkilot nomi buzilgan;\n"
    "NOT_IN_SOURCE — biror da’vo ko‘rsatilgan manbalarda yo‘q (modelning o‘z bilimidan qo‘shilgan "
    "jarima, muddat, organ, misol yoki umumlashtirish).\n"
    "Agar blok «manbada ko‘rsatilmagan» yoki «tartibga solinmagan» desa va haqiqatan ham "
    "ko‘rsatilgan manbalarda bu haqda hech narsa bo‘lmasa, SUPPORTED bering. Ro‘yxatdagi "
    "bandlarni qisqartirish yoki bir nechta manba jumlasini birlashtirish xato emas, agar "
    "ma’no o‘zgarmasa. SUPPORTED bo‘lmagan har bir blok uchun problem maydonida qaysi "
    "da’vo noto‘g‘ri ekanini va manbada aslida nima deyilganini bir-ikki jumlada o‘zbek "
    "tilida yozing; SUPPORTED uchun problem bo‘sh satr bo‘lsin. Shubha bo‘lsa — manbada "
    "aniq yozilmagan narsani SUPPORTED demang."
)


@dataclass
class BlockVerdict:
    block: int
    verdict: str
    problem: str = ""


@dataclass
class Verification:
    verdicts: list[BlockVerdict] = field(default_factory=list)
    error: str | None = None

    @property
    def failed_blocks(self) -> list[BlockVerdict]:
        return [v for v in self.verdicts if v.verdict != "SUPPORTED"]

    @property
    def ok(self) -> bool:
        return self.error is None and not self.failed_blocks

    def violations(self) -> tuple[str, ...]:
        names = {"CONTRADICTED": "manbaga zid", "NOT_IN_SOURCE": "manbada yo‘q"}
        return tuple(f"{v.block}-blok ({names.get(v.verdict, v.verdict)}): {v.problem}".strip()
                     for v in self.failed_blocks)


_providers: dict[tuple, OpenAICompatibleProvider] = {}


def _verifier_provider() -> OpenAICompatibleProvider | None:
    settings = get_settings()
    profiles = llm.profiles()
    if not profiles or not profiles[0].configured:
        return None
    profile = profiles[0]
    if settings.legal_verifier_model.strip():
        profile = replace(profile, models=(settings.legal_verifier_model.strip(),))
    provider = _providers.get(profile.cache_key)
    if provider is None:
        provider = _providers[profile.cache_key] = OpenAICompatibleProvider(profile)
    return provider


def verifier_request(blocks: list[dict], sources: list[dict]) -> str:
    """The verifier sees the same full evidence the generator saw, labelled L1..Ln."""
    parts = ["MANBALAR:"]
    for index, source in enumerate(sources, 1):
        text = source.get("full_excerpt") or source.get("excerpt") or ""
        parts.append(f"[L{index}] {source.get('article_or_clause') or ''}\n{text}")
    parts.append("\nJAVOB BLOKLARI:")
    for index, block in enumerate(blocks, 1):
        ids = ", ".join(block.get("source_ids") or [])
        parts.append(f"{index}-blok (manbalar: {ids}):\n{block.get('text', '')}")
    parts.append("\nHar bir blok uchun hukmni JSON ko‘rinishida qaytaring.")
    return "\n\n".join(parts)


def parse_verdicts(value: dict, n_blocks: int) -> list[BlockVerdict]:
    by_block: dict[int, BlockVerdict] = {}
    for item in value.get("blocks") or []:
        try:
            number = int(item.get("block"))
        except (TypeError, ValueError):
            continue
        verdict = str(item.get("verdict") or "").upper().strip()
        if 1 <= number <= n_blocks and verdict in VERDICTS:
            by_block[number] = BlockVerdict(number, verdict, re.sub(r"\s+", " ", str(item.get("problem") or "")).strip())
    # A block the verifier skipped is not silently approved.
    return [by_block.get(i, BlockVerdict(i, "NOT_IN_SOURCE", "Tekshiruvchi bu blokka hukm bermadi"))
            for i in range(1, n_blocks + 1)]


async def verify_blocks(blocks: list[dict], sources: list[dict]) -> Verification:
    """Never raises: a verifier failure is reported in `error` and the caller decides."""
    provider = _verifier_provider()
    if provider is None or not blocks:
        return Verification(error="verifier_unavailable")
    settings = get_settings()
    value = None
    for attempt in range(settings.legal_verifier_retries + 1):
        try:
            content = await provider.generate(
                VERIFIER_SYSTEM, verifier_request(blocks, sources), temperature=0.0,
                response_schema=VERIFIER_SCHEMA, request_type="verifier",
                max_tokens=settings.legal_verifier_max_tokens,
            )
            value = json.loads(content)
            break
        except Exception as exc:  # provider error, invalid JSON: reported, not hidden
            logger.warning("Claim verifier failed attempt=%s error_type=%s", attempt + 1,
                           type(exc).__name__)
            if attempt >= settings.legal_verifier_retries:
                return Verification(error=f"{type(exc).__name__}: {getattr(exc, 'detail', exc)}")
            provider.reset_runtime_state()
            await asyncio.sleep(min(15 * 2 ** attempt, 240))
    if not isinstance(value, dict):
        return Verification(error="verifier_invalid_json")
    return Verification(parse_verdicts(value, len(blocks)))
