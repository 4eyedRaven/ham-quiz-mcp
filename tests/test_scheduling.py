from datetime import datetime, timedelta, timezone

import pytest

from hamquiz import study
from hamquiz.pools import load_pool

from .conftest import TZ


def correct_letter(qid):
    return load_pool("technician", datetime(2026, 12, 3).date()).by_id[qid].correct


def wrong_letter(qid):
    return next(c for c in "ABCD" if c != correct_letter(qid))


def test_quiz_has_no_answers_and_spreads_new_questions(db, clock):
    quiz = study.daily_quiz(db, "technician", clock(), TZ, count=10)
    assert quiz["new"] == 10 and quiz["reviews"] == 0
    qs = quiz["questions"]
    assert len({q["group"] for q in qs}) == 10  # one per group
    allowed = {"n", "id", "group", "kind", "question", "choices", "figure", "figure_note"}
    assert all(set(q) <= allowed for q in qs)
    assert all(set(q["choices"]) == set("ABCD") for q in qs)


def test_new_questions_cover_all_groups_before_repeating(db, clock):
    quiz = study.daily_quiz(db, "technician", clock(), TZ, count=40)
    groups = [q["group"] for q in quiz["questions"]]
    assert len(set(groups[:35])) == 35


def test_same_quiz_twice_in_a_day(db, clock):
    a = study.daily_quiz(db, "technician", clock(), TZ)
    b = study.daily_quiz(db, "technician", clock(), TZ)
    assert [q["id"] for q in a["questions"]] == [q["id"] for q in b["questions"]]


def test_miss_and_guess_are_due_tomorrow(db, clock):
    qs = study.daily_quiz(db, "technician", clock(), TZ, count=3)["questions"]
    miss = study.answer_question(db, "technician", qs[0]["id"], wrong_letter(qs[0]["id"]), False, clock(), TZ)
    guess = study.answer_question(db, "technician", qs[1]["id"], correct_letter(qs[1]["id"]), True, clock(), TZ)
    good = study.answer_question(db, "technician", qs[2]["id"], correct_letter(qs[2]["id"]), False, clock(), TZ)
    assert miss["result"] == "wrong" and miss["correct_answer"] == correct_letter(qs[0]["id"])
    assert miss["next_review"] == "2026-12-04" and miss["days_until_review"] == 1
    assert guess["result"] == "right" and guess["next_review"] == "2026-12-04"
    assert good["days_until_review"] >= 1


def test_nothing_comes_back_the_same_day(db, clock):
    qs = study.daily_quiz(db, "technician", clock(), TZ, count=5)["questions"]
    for q in qs:
        study.answer_question(db, "technician", q["id"], wrong_letter(q["id"]), False, clock(), TZ)
    later = study.daily_quiz(db, "technician", clock(), TZ, count=5)
    assert later["reviews"] == 0
    assert not {q["id"] for q in qs} & {q["id"] for q in later["questions"]}


def test_reviews_come_first_next_day(db, clock):
    qs = study.daily_quiz(db, "technician", clock(), TZ, count=4)["questions"]
    missed = {q["id"] for q in qs[:2]}
    for q in qs:
        letter = wrong_letter(q["id"]) if q["id"] in missed else correct_letter(q["id"])
        study.answer_question(db, "technician", q["id"], letter, False, clock(), TZ)
    # 00:30 New York the next day
    clock.dt = datetime(2026, 12, 4, 5, 30, tzinfo=timezone.utc)
    quiz = study.daily_quiz(db, "technician", clock(), TZ, count=5)
    assert [q["kind"] for q in quiz["questions"][:2]] == ["review", "review"]
    assert {q["id"] for q in quiz["questions"][:2]} == missed
    assert quiz["questions"][2]["kind"] == "new"


def test_day_boundary_uses_study_timezone(db):
    # 23:30 New York on Dec 3 is already Dec 4 in UTC; a miss is still due on Dec 4 (New York).
    late = datetime(2026, 12, 4, 4, 30, tzinfo=timezone.utc)
    assert study.local_day(late, TZ).isoformat() == "2026-12-03"
    q = study.daily_quiz(db, "technician", late, TZ, count=1)["questions"][0]
    r = study.answer_question(db, "technician", q["id"], wrong_letter(q["id"]), False, late, TZ)
    assert r["next_review"] == "2026-12-04"


def test_answer_validation(db, clock):
    q = study.daily_quiz(db, "technician", clock(), TZ, count=1)["questions"][0]
    assert study.answer_question(db, "technician", q["id"].lower(), f"({correct_letter(q['id']).lower()})", False, clock(), TZ)["correct"]
    with pytest.raises(study.StudyError):
        study.answer_question(db, "technician", q["id"], "E", False, clock(), TZ)
    with pytest.raises(study.StudyError):
        study.answer_question(db, "technician", "T9Z99", "A", False, clock(), TZ)


def test_progress_streak_and_expected_score(db, clock):
    empty = study.progress(db, "technician", clock(), TZ)
    assert empty["seen"] == 0 and empty["accuracy"] is None and empty["streak_days"] == 0
    assert empty["expected_score"] == pytest.approx(35 * 0.25, abs=0.1)
    assert empty["pass_chance"] < 0.001

    for day in range(3):
        clock.dt = datetime(2026, 12, 3, 15, tzinfo=timezone.utc) + timedelta(days=day)
        for q in study.daily_quiz(db, "technician", clock(), TZ, count=10)["questions"]:
            study.answer_question(db, "technician", q["id"], correct_letter(q["id"]), False, clock(), TZ)
    p = study.progress(db, "technician", clock(), TZ)
    assert p["streak_days"] == 3
    assert 20 <= p["seen"] <= 30 and p["accuracy"] == 1.0  # good answers from day 1 can be due again by day 3
    assert p["expected_score"] > empty["expected_score"]
    assert len(p["weakest_groups"]) == 5
    # A missed day keeps yesterday's streak alive until the end of today, then it resets.
    clock.dt += timedelta(days=1)
    assert study.progress(db, "technician", clock(), TZ)["streak_days"] == 3
    clock.dt += timedelta(days=1)
    assert study.progress(db, "technician", clock(), TZ)["streak_days"] == 0


def test_pass_probability():
    assert study.pass_probability([1.0] * 35) == pytest.approx(1.0)
    assert study.pass_probability([1.0] * 26 + [0.0] * 9) == pytest.approx(1.0)
    assert study.pass_probability([1.0] * 25 + [0.0] * 10) == pytest.approx(0.0)
    assert 0.4 < study.pass_probability([26 / 35] * 35) < 0.7
