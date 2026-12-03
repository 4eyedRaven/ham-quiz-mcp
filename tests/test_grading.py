import random

import pytest

from hamquiz import study
from hamquiz.pools import load_pool

from .conftest import TZ


def exam(db, clock, element="technician"):
    return study.start_mock_exam(db, element, clock(), TZ, rng=random.Random(7))


def key(ex, element="technician"):
    p = load_pool(element, __import__("datetime").date(2026, 12, 3))
    return [p.by_id[q["id"]].correct for q in ex["questions"]]


def wrong(c):
    return "B" if c == "A" else "A"


@pytest.mark.parametrize("element", ["technician", "general"])
def test_mock_has_one_question_per_group(db, clock, element):
    ex = exam(db, clock, element)
    groups = [q["group"] for q in ex["questions"]]
    assert len(groups) == 35 and len(set(groups)) == 35
    assert all(set(q) <= {"n", "id", "group", "question", "choices", "figure", "figure_note"} for q in ex["questions"])


def test_pass_at_26(db, clock):
    ex = exam(db, clock)
    k = key(ex)
    answers = k[:26] + [wrong(c) for c in k[26:]]
    r = study.grade_mock_exam(db, "technician", ex["exam_id"], "".join(answers), clock(), TZ)
    assert r["score"] == 26 and r["passed"]
    assert [m["n"] for m in r["misses"]] == list(range(27, 36))
    assert all(m["correct_answer"] == k[m["n"] - 1] for m in r["misses"])


def test_fail_at_25_and_misses_due_tomorrow(db, clock):
    ex = exam(db, clock)
    k = key(ex)
    answers = k[:25] + [wrong(c) for c in k[25:]]
    r = study.grade_mock_exam(db, "technician", ex["exam_id"], ", ".join(answers), clock(), TZ)
    assert r["score"] == 25 and not r["passed"] and len(r["misses"]) == 10
    from datetime import datetime, timezone
    clock.dt = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
    quiz = study.daily_quiz(db, "technician", clock(), TZ, count=10)
    assert {q["id"] for q in quiz["questions"] if q["kind"] == "review"} == {m["id"] for m in r["misses"]}


def test_answer_formats_and_blanks(db, clock):
    ex = exam(db, clock)
    k = key(ex)
    qids = [q["id"] for q in ex["questions"]]
    assert study.parse_answers("1=A, 35:d", qids)[0] == "A"
    assert study.parse_answers(f"{qids[3]}={k[3]}", qids)[3] == k[3]
    blanks = "-" * 35
    r = study.grade_mock_exam(db, "technician", ex["exam_id"], blanks, clock(), TZ)
    assert r["score"] == 0 and r["misses"][0]["your_answer"] == "(blank)"
    with pytest.raises(study.StudyError, match="already graded"):
        study.grade_mock_exam(db, "technician", ex["exam_id"], blanks, clock(), TZ)


def test_wrong_answer_count_and_unknown_exam(db, clock):
    ex = exam(db, clock)
    with pytest.raises(study.StudyError, match="Got 3 answers"):
        study.grade_mock_exam(db, "technician", ex["exam_id"], "ABC", clock(), TZ)
    with pytest.raises(study.StudyError, match="No mock exam"):
        study.grade_mock_exam(db, "technician", "nope", "A" * 35, clock(), TZ)
    with pytest.raises(study.StudyError, match="not general"):
        study.grade_mock_exam(db, "general", ex["exam_id"], "A" * 35, clock(), TZ)
