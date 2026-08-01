"""Context-aware marketplace listing classification.

Classification happens before statistical filtering so raw conditions and each
company/grade cohort are analyzed independently. Ambiguous data is preserved in
an explicit Unknown cohort rather than guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from typing import Any


@dataclass(frozen=True)
class ListingClassification:
    market_type: str
    cohort: str
    condition: str = ""
    grade_company: str = ""
    grade_value: str = ""
    product_type: str = "single card"
    confidence: int = 50
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_COMPANY = {
    "PSA": r"\bpsa\b",
    "CGC": r"\bcgc\b",
    "BGS": r"\b(?:bgs|beckett)\b",
    "TAG": r"\btag\b",
    "SGC": r"\bsgc\b",
}
_GRADE = re.compile(r"(?<!\d)(10|[1-9](?:\.5)?)(?!\d)")
_HP_STAT = re.compile(r"(?:\b\d{2,3}\s*hp\b|\bhp\s*\d{2,3}\b)", re.I)
_HP_CONDITION = re.compile(
    r"\b(?:heavily played|heavy played|heavy play|condition\s*[:\-]?\s*hp|raw\s+hp|hp\s*(?:condition|card)|hp\s*[/,\-]\s*(?:dmg|damaged))\b",
    re.I,
)
_CONDITIONS = [
    ("Damaged", re.compile(r"\b(?:damaged|dmg|poor condition)\b", re.I)),
    ("Heavily Played", _HP_CONDITION),
    ("Moderately Played", re.compile(r"\b(?:moderately played|moderate played|condition\s*[:\-]?\s*mp|raw\s+mp)\b", re.I)),
    ("Lightly Played", re.compile(r"\b(?:lightly played|light played|condition\s*[:\-]?\s*lp|raw\s+lp)\b", re.I)),
    ("Near Mint", re.compile(r"\b(?:near mint|nm[\-/ ]?mt|condition\s*[:\-]?\s*nm|raw\s+nm)\b", re.I)),
]
_PRODUCT_RULES = [
    ("jumbo", re.compile(r"\b(?:jumbo|oversized|over sized|giant card|large promo card)\b", re.I)),
    ("sealed", re.compile(r"\b(?:booster box|booster pack|elite trainer box|\betb\b|sealed|blister|tin|case)\b", re.I)),
    ("lot", re.compile(r"\b(?:lot|bundle|collection|playset|set of \d+|\d+\s+cards?|x\s?\d+)\b", re.I)),
    ("non-standard", re.compile(r"\b(?:proxy|custom|replica|fan made|metal card|gold card|altered|autograph|signed)\b", re.I)),
]


def _normalize_grade(value: str) -> str:
    try:
        number=float(value)
    except (TypeError, ValueError):
        return ""
    if number < 1 or number > 10:
        return ""
    return str(int(number)) if number.is_integer() else str(number)


def classify_listing(sale: Any) -> ListingClassification:
    title=" ".join(str(getattr(sale, "title", "") or "").split())
    title_without_hp_stats=_HP_STAT.sub(" ", title)
    reasons=[]

    product_type="single card"
    for label, pattern in _PRODUCT_RULES:
        if pattern.search(title):
            product_type=label
            reasons.append(f"Detected {label} product wording.")
            break

    existing_company=str(getattr(sale, "grade_company", "") or "").upper().strip()
    existing_grade=_normalize_grade(str(getattr(sale, "grade_value", "") or ""))
    company=existing_company if existing_company in _COMPANY else ""
    if not company:
        for label, pattern in _COMPANY.items():
            if re.search(pattern, title):
                company=label
                reasons.append(f"Detected grading company {label}.")
                break

    grade=existing_grade
    if company and not grade:
        # Prefer a number directly following the company name.
        m=re.search(rf"(?:{_COMPANY[company]})\s*(10|[1-9](?:\.5)?)\b", title, re.I)
        if m:
            grade=_normalize_grade(m.group(1))
        else:
            nearby=_GRADE.findall(title)
            if nearby:
                grade=_normalize_grade(nearby[-1])
        if grade:
            reasons.append(f"Detected numerical grade {grade}.")

    if company:
        cohort=f"{company} {grade or 'Unknown'}"
        confidence=98 if grade and existing_company else 94 if grade else 72
        return ListingClassification("graded", cohort, grade_company=company,
                                     grade_value=grade, product_type=product_type,
                                     confidence=confidence, reasons=tuple(reasons))

    existing_condition=str(getattr(sale, "condition", "") or "").strip()
    canonical={
        "near mint":"Near Mint", "lightly played":"Lightly Played",
        "moderately played":"Moderately Played", "heavily played":"Heavily Played",
        "damaged":"Damaged", "unstated / other":"Raw — Unknown",
        "other / unknown":"Raw — Unknown", "":"Raw — Unknown",
    }
    condition=canonical.get(existing_condition.lower(), "")

    # Re-evaluate weak/ambiguous HP labels against the title. Numeric HP is never condition evidence.
    if condition == "Heavily Played" and _HP_STAT.search(title) and not _HP_CONDITION.search(title_without_hp_stats):
        condition="Raw — Unknown"
        reasons.append("HP appears beside a number and was interpreted as hit points, not condition.")

    if not condition or condition == "Raw — Unknown":
        for label, pattern in _CONDITIONS:
            if pattern.search(title_without_hp_stats):
                condition=label
                reasons.append(f"Detected explicit {label} condition wording.")
                break
    condition=condition or "Raw — Unknown"
    confidence=92 if condition != "Raw — Unknown" else 48
    if condition == "Raw — Unknown" and not reasons:
        reasons.append("No explicit raw condition was found.")
    return ListingClassification("raw", condition, condition=condition,
                                 product_type=product_type, confidence=confidence,
                                 reasons=tuple(reasons))


def cohort_key(sale: Any) -> str:
    return classify_listing(sale).cohort
