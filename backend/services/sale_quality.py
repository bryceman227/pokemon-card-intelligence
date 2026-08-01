"""Explainable sale-quality filtering for market analytics.

Suspicious sales are excluded from calculations by default but returned to the
client with reasons so users can inspect them. The original stored data is never
deleted or modified.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass
from typing import Any

from services.listing_classifier import classify_listing


@dataclass(frozen=True)
class QualityDecision:
    accepted: bool
    reasons: tuple[str, ...]
    severity: str = "accepted"


_GRADED = re.compile(r"\b(?:psa|bgs|cgc|sgc|tag|beckett)\s*(?:10|9(?:\.5)?|8(?:\.5)?|7(?:\.5)?|6(?:\.5)?|5(?:\.5)?|4(?:\.5)?|3(?:\.5)?|2(?:\.5)?|1)?\b", re.I)
_JUMBO = re.compile(r"\b(?:jumbo|oversized|oversize|giant card)\b", re.I)
_LOT = re.compile(r"\b(?:lot|bundle|collection|playset|set of \d+|x\s?\d+|\d+\s?cards?)\b", re.I)
_SEALED = re.compile(r"\b(?:booster box|booster pack|elite trainer box|\betb\b|case|sealed product|blister|tin)\b", re.I)
_NONSTANDARD = re.compile(r"\b(?:proxy|custom|metal card|gold card|fan made|reprint card|replica|signed|autograph|altered|error card)\b", re.I)


def listing_quality_reasons(title: str, is_raw_market: bool) -> list[str]:
    text = " ".join((title or "").split())
    reasons: list[str] = []
    if is_raw_market and _GRADED.search(text):
        reasons.append("Listing title appears to describe a graded card in a raw market.")
    if _JUMBO.search(text):
        reasons.append("Listing title appears to describe a jumbo or oversized card.")
    if _LOT.search(text):
        reasons.append("Listing title appears to contain a lot, bundle, or multiple cards.")
    if _SEALED.search(text):
        reasons.append("Listing title appears to describe sealed product rather than one card.")
    if _NONSTANDARD.search(text):
        reasons.append("Listing title appears to describe a non-standard, altered, or special item.")
    return reasons


def _quartiles(values: list[float]) -> tuple[float, float]:
    if len(values) < 4:
        med = statistics.median(values)
        return med, med
    q = statistics.quantiles(values, n=4, method="inclusive")
    return q[0], q[2]


def statistical_outlier_reasons(price: float, peer_prices: list[float]) -> list[str]:
    """Return robust, conservative outlier reasons for one price.

    Filtering is deliberately cautious: at least five peer values are required.
    A point must breach both a robust dispersion boundary and a broad median-ratio
    sanity check before it is excluded.
    """
    usable = [float(v) for v in peer_prices if math.isfinite(float(v)) and float(v) > 0]
    if len(usable) < 5 or not math.isfinite(price) or price <= 0:
        return []

    median = statistics.median(usable)
    if median <= 0:
        return []

    deviations = [abs(v - median) for v in usable]
    mad = statistics.median(deviations)
    q1, q3 = _quartiles(usable)
    iqr = q3 - q1

    # Wide sanity bounds reduce the chance of hiding legitimate market movement.
    ratio_high = price > median * 4
    ratio_low = price < median * 0.20

    mad_outlier = False
    if mad > 0:
        robust_z = 0.6745 * (price - median) / mad
        mad_outlier = abs(robust_z) > 6.0

    iqr_outlier = False
    if iqr > 0:
        iqr_outlier = price < q1 - 3.0 * iqr or price > q3 + 3.0 * iqr

    reasons: list[str] = []
    if ratio_high and (mad_outlier or iqr_outlier):
        reasons.append(
            f"Price ${price:,.2f} is {price / median:.1f}× the peer median of ${median:,.2f}."
        )
    elif ratio_low and (mad_outlier or iqr_outlier):
        reasons.append(
            f"Price ${price:,.2f} is unusually low versus the peer median of ${median:,.2f}."
        )
    return reasons


def classify_sales(
    rows: list[tuple[Any, Any, float]],
    *,
    is_raw_market: bool | None = None,
) -> tuple[list[tuple[Any, Any, float]], list[dict[str, Any]]]:
    """Split rows into accepted/excluded groups using exact market cohorts.

    Listing rules run first. Statistical rules then run independently inside
    cohorts such as Near Mint, PSA 9, and PSA 10, preventing legitimate graded
    premiums from being compared with raw prices.
    """
    candidates: list[tuple[Any, Any, float, Any]] = []
    excluded: list[dict[str, Any]] = []

    for sale, dt, price in rows:
        classification = classify_listing(sale)
        reasons = listing_quality_reasons(
            getattr(sale, "title", ""),
            classification.market_type == "raw",
        )
        if classification.product_type != "single card":
            reasons.append(f"Classified as {classification.product_type}, not a normal single card.")
        if reasons:
            excluded.append({
                "sale": sale, "date": dt, "price": price, "reasons": reasons,
                "category": "listing", "classification": classification.to_dict(),
            })
        else:
            candidates.append((sale, dt, price, classification))

    by_cohort: dict[str, list[tuple[Any, Any, float, Any]]] = {}
    for row in candidates:
        by_cohort.setdefault(row[3].cohort, []).append(row)

    accepted: list[tuple[Any, Any, float]] = []
    for cohort, cohort_rows in by_cohort.items():
        peers = [price for _, _, price, _ in cohort_rows]
        for sale, dt, price, classification in cohort_rows:
            reasons = statistical_outlier_reasons(price, peers)
            if reasons:
                excluded.append({
                    "sale": sale, "date": dt, "price": price,
                    "reasons": [f"Within {cohort}: {reason}" for reason in reasons],
                    "category": "statistical",
                    "classification": classification.to_dict(),
                })
            else:
                accepted.append((sale, dt, price))

    accepted.sort(key=lambda row: row[1])
    return accepted, excluded
