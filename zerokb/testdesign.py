"""Test-design techniques: pairwise combinations (own implementation, no deps).

Given factors with levels, produce a small set of combinations covering every
pair of levels across factors — plus each-branch coverage as a floor.
"""

from __future__ import annotations

from itertools import combinations, product


def pairwise(factors: dict[str, list[str]], max_cases: int = 40) -> list[dict[str, str]]:
    """Greedy in-parameter-order pairwise covering array."""
    names = [n for n, lv in factors.items() if lv]
    if not names:
        return []
    if len(names) == 1:
        return [{names[0]: lv} for lv in factors[names[0]]]

    # all pairs that must be covered: ((f1, l1), (f2, l2))
    uncovered: set[tuple[tuple[str, str], tuple[str, str]]] = set()
    for f1, f2 in combinations(names, 2):
        for l1 in factors[f1]:
            for l2 in factors[f2]:
                uncovered.add(((f1, l1), (f2, l2)))

    cases: list[dict[str, str]] = []
    # full cartesian is fine when small
    total = 1
    for n in names:
        total *= len(factors[n])
    if total <= max_cases:
        return [dict(zip(names, combo)) for combo in product(*(factors[n] for n in names))]

    while uncovered and len(cases) < max_cases:
        best_case: dict[str, str] | None = None
        best_gain = -1
        # greedy: try seeding from a few uncovered pairs
        for seed in list(uncovered)[:30]:
            case = {seed[0][0]: seed[0][1], seed[1][0]: seed[1][1]}
            for n in names:
                if n in case:
                    continue
                # pick level maximizing newly covered pairs
                best_lv, best_lv_gain = factors[n][0], -1
                for lv in factors[n]:
                    gain = sum(
                        1
                        for (a, b) in uncovered
                        if (a == (n, lv) and b[0] in case and case[b[0]] == b[1])
                        or (b == (n, lv) and a[0] in case and case[a[0]] == a[1])
                    )
                    if gain > best_lv_gain:
                        best_lv, best_lv_gain = lv, gain
                case[n] = best_lv
            gain = sum(
                1 for (a, b) in uncovered
                if case.get(a[0]) == a[1] and case.get(b[0]) == b[1]
            )
            if gain > best_gain:
                best_gain, best_case = gain, case
        if not best_case or best_gain <= 0:
            break
        cases.append(best_case)
        uncovered = {
            (a, b) for (a, b) in uncovered
            if not (best_case.get(a[0]) == a[1] and best_case.get(b[0]) == b[1])
        }
    return cases


def combination_label(combo: dict[str, str]) -> str:
    return "; ".join(f"{k} = {v}" for k, v in sorted(combo.items()))
