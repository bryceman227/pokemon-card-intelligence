"""Transparent market-intelligence calculations.

This module is deliberately independent of FastAPI and the database layer so it
can be reused by API routes, background jobs, and tests.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any


def _clamp(value: float, low: float = 0, high: float = 100) -> float:
    return max(low, min(high, value))


def _parse_date(value: str) -> datetime | None:
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt)
        except (TypeError, ValueError):
            pass
    return None


def _weighted_median(values: list[tuple[float, float]]) -> float | None:
    usable = sorted(
        (float(value), max(0.0, float(weight)))
        for value, weight in values
        if math.isfinite(float(value))
    )
    total = sum(weight for _, weight in usable)
    if not usable or total <= 0:
        return None

    halfway = total / 2
    running = 0.0
    for value, weight in usable:
        running += weight
        if running >= halfway:
            return value
    return usable[-1][0]


def build_market_intelligence(
    points: list[dict[str, Any]],
    metrics: dict[str, Any],
    outlook: dict[str, Any],
    sales: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a deterministic, explainable market-research assessment."""

    sales = sales or []
    count = int(metrics.get("sales") or 0)
    volatility = metrics.get("volatility")
    change = outlook.get("change_percent")
    populated = [point for point in points if point.get("median") is not None]

    liquidity_score = (
        round(_clamp((math.log1p(count) / math.log1p(60)) * 100))
        if count
        else 0
    )
    stability_score = (
        0
        if volatility is None
        else round(_clamp(100 - float(volatility) * 1.8))
    )
    momentum_score = (
        0
        if change is None
        else round(_clamp(50 + float(change) * 1.6))
    )

    coverage_count = min(count / 30, 1)
    coverage_periods = min(len(populated) / 8, 1)
    coverage_score = round(
        (coverage_count * 0.7 + coverage_periods * 0.3) * 100
    )

    dated_prices: list[tuple[float, float]] = []
    now = datetime.now()
    for item in sales:
        price = item.get("numeric_price")
        sale_date = _parse_date(str(item.get("date") or ""))
        if price is None or sale_date is None:
            continue
        try:
            numeric_price = float(price)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(numeric_price):
            continue
        age_days = max(0, (now - sale_date).days)
        weight = max(0.2, math.exp(-age_days / 180))
        dated_prices.append((numeric_price, weight))

    recency_score = 0
    if dated_prices:
        recent_weight = sum(weight for _, weight in dated_prices)
        recency_score = round(_clamp(recent_weight / max(1, count) * 100))

    confidence_score = round(
        liquidity_score * 0.35
        + coverage_score * 0.35
        + stability_score * 0.20
        + recency_score * 0.10
    )
    if count < 3:
        confidence_score = min(confidence_score, 24)

    score = round(
        liquidity_score * 0.25
        + stability_score * 0.20
        + momentum_score * 0.25
        + coverage_score * 0.15
        + confidence_score * 0.15
    )
    score = round(_clamp(score))

    baseline = _weighted_median(dated_prices)
    if baseline is None:
        baseline = metrics.get("median")

    fair_value = None
    valuation_range = {"low": None, "high": None}
    if baseline is not None and count >= 3:
        trend_adjustment = _clamp(
            (float(change or 0) / 100) * 0.35,
            -0.12,
            0.12,
        )
        confidence_shrink = confidence_score / 100
        fair_value = round(
            float(baseline) * (1 + trend_adjustment * confidence_shrink),
            2,
        )
        uncertainty = _clamp(
            (float(volatility or 25) / 100)
            * (1.15 - confidence_shrink * 0.45),
            0.08,
            0.35,
        )
        valuation_range = {
            "low": round(fair_value * (1 - uncertainty), 2),
            "high": round(fair_value * (1 + uncertainty), 2),
        }

    if count < 3:
        rating = "Insufficient data"
    elif score >= 80:
        rating = "Strong"
    elif score >= 65:
        rating = "Positive"
    elif score >= 45:
        rating = "Neutral"
    elif score >= 30:
        rating = "Cautious"
    else:
        rating = "High risk"

    liquidity = "High" if count >= 30 else "Moderate" if count >= 10 else "Low"
    risk = (
        "Low"
        if stability_score >= 75
        else "Moderate"
        if stability_score >= 45
        else "High"
    )
    confidence = (
        "High"
        if confidence_score >= 75
        else "Moderate"
        if confidence_score >= 45
        else "Low"
    )
    trend = outlook.get("direction") or "Insufficient data"

    safeguards: list[str] = []
    if count < 10:
        safeguards.append(
            "Fewer than 10 matching sales; one transaction can materially change the result."
        )
    if len(populated) < 4:
        safeguards.append(
            "Limited period coverage; the observed trend may not represent a durable move."
        )
    if volatility is not None and float(volatility) >= 35:
        safeguards.append(
            "High price dispersion; verify condition, grading company, and listing completeness."
        )
    if fair_value is None:
        safeguards.append(
            "Fair value is withheld until at least three usable sales are available."
        )

    if count < 3:
        summary = (
            "There are not enough matching sales to produce a dependable "
            "assessment or fair-value estimate."
        )
    else:
        value_text = (
            f" Estimated fair value is ${fair_value:,.2f}."
            if fair_value is not None
            else ""
        )
        change_text = (
            f" Observed period change is {float(change):+.1f}%."
            if change is not None
            else ""
        )
        summary = (
            f"The selected market is rated {rating.lower()} with {liquidity.lower()} "
            f"liquidity, {risk.lower()} pricing risk, and {confidence.lower()} data "
            f"confidence.{change_text}{value_text}"
        )

    return {
        "score": score,
        "rating": rating,
        "trend": trend,
        "liquidity": liquidity,
        "risk": risk,
        "confidence": confidence,
        "confidence_score": confidence_score,
        "fair_value": fair_value,
        "valuation_range": valuation_range,
        "components": {
            "liquidity": liquidity_score,
            "stability": stability_score,
            "momentum": momentum_score,
            "coverage": coverage_score,
            "confidence": confidence_score,
        },
        "summary": summary,
        "safeguards": safeguards,
        "methodology": {
            "minimum_sales_for_fair_value": 3,
            "fair_value_basis": (
                "Recency-weighted median of dated sales when available; otherwise "
                "the selected market median. Trend adjustments are confidence-scaled "
                "and capped at ±12%."
            ),
            "score_weights": {
                "liquidity": 0.25,
                "stability": 0.20,
                "momentum": 0.25,
                "coverage": 0.15,
                "confidence": 0.15,
            },
        },
        "disclaimer": (
            "Research estimate only. It is not financial advice and does not guarantee "
            "future sale prices."
        ),
    }
