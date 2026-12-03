"""Question pools: which one is in force on a given day, and loading it."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path

POOLS_DIR = Path(__file__).resolve().parent.parent / "pools"
GROUPS_PER_EXAM = 35
PASS_SCORE = 26


class PoolError(ValueError):
    """Unknown pool name, or no pool in force on the requested day."""


@dataclass(frozen=True)
class PoolDef:
    element: str  # "technician" or "general"
    pool_id: str  # folder and file stem, e.g. "technician-2026-2030"
    title: str
    valid_from: date
    valid_to: date  # inclusive

    def in_force(self, day: date) -> bool:
        return self.valid_from <= day <= self.valid_to


# Add the next pool here (and copy its files into pools/) when NCVEC publishes it.
POOL_DEFS: tuple[PoolDef, ...] = (
    PoolDef("technician", "technician-2026-2030", "Technician (Element 2)", date(2026, 7, 1), date(2030, 6, 30)),
    PoolDef("general", "general-2023-2027", "General (Element 3)", date(2023, 7, 1), date(2027, 6, 30)),
)
ELEMENTS = ("technician", "general")


@dataclass
class Question:
    id: str
    group: str  # e.g. "T1A"
    question: str
    answers: list[str]
    correct: str  # "A".."D"
    refs: str
    figure: str | None


@dataclass
class Pool:
    defn: PoolDef
    questions: list[Question]
    by_id: dict[str, Question] = field(default_factory=dict)
    groups: dict[str, list[Question]] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.defn.pool_id

    @property
    def figures(self) -> list[str]:
        return sorted({q.figure for q in self.questions if q.figure})

    def figure_path(self, name: str) -> Path:
        """Resolve a figure by file name ("t-1.png"), short name ("T-1", "figure T-1") or question id."""
        key = name.strip()
        q = self.by_id.get(key.upper())
        if q is not None:
            if not q.figure:
                raise PoolError(f"Question {q.id} has no figure.")
            key = q.figure
        key = re.sub(r"^figure\s+", "", key, flags=re.I).lower()
        if not key.endswith(".png"):
            key += ".png"
        if key not in self.figures:
            raise PoolError(f"No figure {name!r} in the {self.defn.title} pool. Figures: {', '.join(self.figures)}")
        return POOLS_DIR / self.id / key


def pool_def(element: str, day: date) -> PoolDef:
    element = (element or "technician").strip().lower()
    if element not in ELEMENTS:
        raise PoolError(f"Unknown pool {element!r}; use 'technician' or 'general'.")
    for d in POOL_DEFS:
        if d.element == element and d.in_force(day):
            return d
    known = "; ".join(f"{d.pool_id} ({d.valid_from} to {d.valid_to})" for d in POOL_DEFS if d.element == element)
    raise PoolError(f"No {element} question pool included here is in force on {day}. Included: {known}.")


@lru_cache(maxsize=None)
def _load(pool_id: str) -> Pool:
    defn = next(d for d in POOL_DEFS if d.pool_id == pool_id)
    raw = json.loads((POOLS_DIR / pool_id / f"{pool_id}.json").read_text(encoding="utf-8"))
    qs = [
        Question(
            id=r["id"], group=r["id"][:3], question=r["question"], answers=list(r["answers"]),
            correct="ABCD"[r["correct"]], refs=r.get("refs", ""), figure=r.get("figure") or None,
        )
        for r in raw
    ]
    pool = Pool(defn, qs)
    for q in qs:
        pool.by_id[q.id] = q
        pool.groups.setdefault(q.group, []).append(q)
    pool.groups = dict(sorted(pool.groups.items()))
    if len(pool.groups) != GROUPS_PER_EXAM:
        raise PoolError(f"{pool_id} has {len(pool.groups)} groups, expected {GROUPS_PER_EXAM}")
    return pool


def load_pool(element: str, day: date) -> Pool:
    return _load(pool_def(element, day).pool_id)
