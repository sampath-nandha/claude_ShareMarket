"""Level-confluence rule: a trade counts as confirmed when the option OI wall AND every level group of at least one
chosen combination sit within `near_points` of the entry price.

Groups (the "focus" levels):
  OI      option OI walls (OI_R call wall, OI_S put wall)
  VWAP    yesterday's closing VWAP (PDVWAP)
  OR      opening range high / low, first 15 minutes (ORH, ORL)
  DAY_HL  today's high / low so far (SH, SL)
  PIVOT   floor pivot P, R1, S1
  CPR     central pivot range top / bottom (CPR_TC, CPR_BC)

A merged level (several levels within the merge distance) counts as each of its members.
Used by the paper trader (live), the paper backtest and `mmm research confluence`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

GROUPS: dict[str, tuple[str, ...]] = {
    "OI": ("OI_R", "OI_S"),
    "VWAP": ("PDVWAP",),
    "OR": ("ORH", "ORL"),
    "DAY_HL": ("SH", "SL"),
    "PIVOT": ("PIV_P", "PIV_R1", "PIV_S1"),
    "CPR": ("CPR_TC", "CPR_BC"),
}
CONFIDENCE_TIERS = ("LOW", "MEDIUM", "HIGH")


def near_levels(levels: Iterable[Any], price: float, points: float) -> list[dict[str, Any]]:
    """Levels within `points` of `price`, nearest first: [{kind, price, distance, members}]."""
    out = []
    for lv in levels:
        dist = float(lv.price) - float(price)
        if abs(dist) <= points:
            members = list(lv.tags) if lv.kind == "MERGED" and getattr(lv, "tags", None) else [lv.kind]
            out.append({"kind": lv.kind, "price": round(float(lv.price), 2), "distance": round(dist, 2), "members": members})
    return sorted(out, key=lambda r: abs(r["distance"]))


def kinds_of(near: Iterable[dict[str, Any]]) -> set[str]:
    return {m for r in near for m in r["members"]}


def groups_present(kinds: Iterable[str]) -> list[str]:
    ks = set(kinds)
    return [g for g, members in GROUPS.items() if ks & set(members)]


def combo_name(combo: Sequence[str]) -> str:
    return " + ".join(combo)


def matching_combos(kinds: Iterable[str], combos: Sequence[Sequence[str]]) -> list[str]:
    """Names of the combinations whose every group has a level among `kinds`."""
    present = set(groups_present(kinds))
    return [combo_name(c) for c in combos if c and set(c) <= present]


def validate_combos(combos: Sequence[Sequence[str]]) -> None:
    for c in combos:
        bad = [g for g in c if g not in GROUPS]
        if bad:
            raise ValueError(f"unknown level group(s) {bad} in confluence {list(c)}; known: {list(GROUPS)}")


def confidence(groups: Sequence[str], score: float | None, high_score: float = 60.0) -> tuple[str, list[str]]:
    """Transparent confidence tier from what is known at entry (there is no calibrated win probability yet).

    One point per level group beyond the first two (OI + one), one point for a Stage-2 score >= `high_score`.
    0 points -> LOW, 1 -> MEDIUM, 2+ -> HIGH. Returns (tier, reasons).
    """
    pts, why = 0, []
    extra = max(0, len(groups) - 2)
    if extra:
        pts += extra
        why.append(f"{len(groups)} level groups near entry ({', '.join(groups)}): +{extra}")
    else:
        why.append(f"{len(groups)} level group(s) near entry ({', '.join(groups) or 'none'}): +0")
    if score is not None and score >= high_score:
        pts += 1
        why.append(f"signal score {score:.0f} >= {high_score:.0f}: +1")
    elif score is not None:
        why.append(f"signal score {score:.0f} < {high_score:.0f}: +0")
    tier = CONFIDENCE_TIERS[min(pts, 2)]
    return tier, why
