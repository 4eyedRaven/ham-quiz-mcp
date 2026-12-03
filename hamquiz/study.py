"""Study logic: daily quiz, answers + FSRS scheduling, mock exams, progress. Pure functions over a SQLite connection,
with the clock passed in so tests can move through days."""
from __future__ import annotations

import json
import random
import re
import secrets
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fsrs import Card, Rating, Scheduler

from .pools import GROUPS_PER_EXAM, PASS_SCORE, Pool, PoolError, Question, load_pool

# No same-day learning steps: this is a once-a-day habit, so every card goes straight to day intervals.
SCHEDULER = Scheduler(learning_steps=(), relearning_steps=(), enable_fuzzing=False)
GUESS_P = 0.25  # four choices

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  pool TEXT NOT NULL, qid TEXT NOT NULL, card TEXT NOT NULL, due TEXT NOT NULL,
  PRIMARY KEY (pool, qid));
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY, pool TEXT NOT NULL, qid TEXT NOT NULL, at TEXT NOT NULL, day TEXT NOT NULL,
  answer TEXT, correct INTEGER NOT NULL, guessed INTEGER NOT NULL, source TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS reviews_pool_day ON reviews(pool, day);
CREATE TABLE IF NOT EXISTS mocks (
  id TEXT PRIMARY KEY, pool TEXT NOT NULL, created TEXT NOT NULL, qids TEXT NOT NULL,
  graded_at TEXT, score INTEGER, answers TEXT);
CREATE TABLE IF NOT EXISTS auth_fails (key TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS auth_fails_key ON auth_fails(key, at);
"""


class StudyError(ValueError):
    pass


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


# ---------- days ----------

def local_day(now: datetime, tz: ZoneInfo) -> date:
    return now.astimezone(tz).date()


def day_start(day: date, tz: ZoneInfo) -> datetime:
    """Midnight starting `day` in the study time zone, as UTC."""
    return datetime.combine(day, time(0), tzinfo=tz).astimezone(timezone.utc)


def next_day_start(now: datetime, tz: ZoneInfo) -> datetime:
    return day_start(local_day(now, tz) + timedelta(days=1), tz)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ---------- shared bits ----------

def _pool(element: str, now: datetime, tz: ZoneInfo) -> Pool:
    try:
        return load_pool(element, local_day(now, tz))
    except PoolError as e:
        raise StudyError(str(e)) from e


def _question_view(q: Question, n: int | None = None, kind: str | None = None) -> dict:
    v: dict = {}
    if n is not None:
        v["n"] = n
    v.update({"id": q.id, "group": q.group})
    if kind:
        v["kind"] = kind
    v["question"] = q.question
    v["choices"] = {"ABCD"[i]: a for i, a in enumerate(q.answers)}
    if q.figure:
        v["figure"] = q.figure
        v["figure_note"] = f"This question refers to figure {q.figure}; call get_figure to show it."
    return v


def _load_card(db: sqlite3.Connection, pool_id: str, qid: str) -> Card | None:
    row = db.execute("SELECT card FROM cards WHERE pool=? AND qid=?", (pool_id, qid)).fetchone()
    return Card.from_dict(json.loads(row["card"])) if row else None


def _save_card(db: sqlite3.Connection, pool_id: str, qid: str, card: Card) -> None:
    db.execute("INSERT OR REPLACE INTO cards(pool,qid,card,due) VALUES(?,?,?,?)",
               (pool_id, qid, json.dumps(card.to_dict()), _iso(card.due)))


def _schedule(db, pool_id: str, qid: str, rating: Rating, now: datetime, tz: ZoneInfo) -> Card:
    """FSRS review, then the daily rules: a miss or a guess comes back tomorrow; nothing comes back later today."""
    card = _load_card(db, pool_id, qid) or Card()
    card, _log = SCHEDULER.review_card(card, rating, review_datetime=now)
    tomorrow = next_day_start(now, tz)
    if rating in (Rating.Again, Rating.Hard):
        card.due = tomorrow
    elif card.due < tomorrow:
        card.due = tomorrow
    _save_card(db, pool_id, qid, card)
    return card


def _record(db, pool_id, qid, now, tz, answer, correct, guessed, source):
    db.execute("INSERT INTO reviews(pool,qid,at,day,answer,correct,guessed,source) VALUES(?,?,?,?,?,?,?,?)",
               (pool_id, qid, _iso(now), local_day(now, tz).isoformat(), answer, int(correct), int(guessed), source))


def _letter(answer: str) -> str:
    m = re.fullmatch(r"\s*\(?([A-Da-d])\)?[.):]?\s*", answer or "")
    if not m:
        raise StudyError(f"Answer must be one of A, B, C or D (got {answer!r}).")
    return m.group(1).upper()


# ---------- daily quiz ----------

def daily_quiz(db, element: str, now: datetime, tz: ZoneInfo, count: int = 10) -> dict:
    if not 1 <= count <= 50:
        raise StudyError("count must be between 1 and 50.")
    pool = _pool(element, now, tz)
    today = local_day(now, tz)
    tomorrow = _iso(next_day_start(now, tz))
    answered_today = {r["qid"] for r in db.execute(
        "SELECT DISTINCT qid FROM reviews WHERE pool=? AND day=?", (pool.id, today.isoformat()))}
    due_rows = db.execute("SELECT qid FROM cards WHERE pool=? AND due < ? ORDER BY due, qid", (pool.id, tomorrow)).fetchall()
    due = [r["qid"] for r in due_rows if r["qid"] not in answered_today and r["qid"] in pool.by_id]
    picked: list[tuple[Question, str]] = [(pool.by_id[q], "review") for q in due[:count]]

    # New questions, spread across the groups: least-studied groups first, one per group per round.
    seen = {r["qid"] for r in db.execute("SELECT qid FROM cards WHERE pool=?", (pool.id,))}
    rng = random.Random(f"{pool.id}:{today.isoformat()}")  # same quiz if asked twice in a day
    unseen = {g: [q for q in qs if q.id not in seen and q.id not in answered_today] for g, qs in pool.groups.items()}
    for qs in unseen.values():
        rng.shuffle(qs)
    order = list(pool.groups)
    rng.shuffle(order)
    order.sort(key=lambda g: sum(q.id in seen for q in pool.groups[g]) / len(pool.groups[g]))
    while len(picked) < count and any(unseen.values()):
        for g in order:
            if len(picked) >= count:
                break
            if unseen[g]:
                picked.append((unseen[g].pop(), "new"))

    due_left = max(0, len(due) - count)
    return {
        "pool": pool.id,
        "pool_title": pool.defn.title,
        "date": today.isoformat(),
        "reviews": sum(k == "review" for _, k in picked),
        "new": sum(k == "new" for _, k in picked),
        "reviews_still_due_after_this": due_left,
        "how_to_use": ("Ask these one at a time without revealing the answer. After each reply call answer_question "
                       "with the question id, the letter, and guessed=true if the user says they guessed."),
        "questions": [_question_view(q, i, k) for i, (q, k) in enumerate(picked, 1)],
    }


# ---------- answering ----------

def answer_question(db, element: str, question_id: str, answer: str, guessed: bool, now: datetime, tz: ZoneInfo) -> dict:
    pool = _pool(element, now, tz)
    q = pool.by_id.get((question_id or "").strip().upper())
    if q is None:
        raise StudyError(f"No question {question_id!r} in the {pool.defn.title} pool.")
    letter = _letter(answer)
    correct = letter == q.correct
    rating = Rating.Again if not correct else (Rating.Hard if guessed else Rating.Good)
    card = _schedule(db, pool.id, q.id, rating, now, tz)
    _record(db, pool.id, q.id, now, tz, letter, correct, guessed, "quiz")
    db.commit()
    next_day = card.due.astimezone(tz).date()
    return {
        "question_id": q.id,
        "result": "right" if correct else "wrong",
        "correct": correct,
        "guessed": bool(guessed),
        "your_answer": letter,
        "correct_answer": q.correct,
        "correct_text": q.answers["ABCD".index(q.correct)],
        "refs": q.refs,
        "next_review": next_day.isoformat(),
        "days_until_review": (next_day - local_day(now, tz)).days,
        "note": "Misses and guesses come back tomorrow." if rating != Rating.Good else "Scheduled by FSRS.",
    }


# ---------- mock exams ----------

def start_mock_exam(db, element: str, now: datetime, tz: ZoneInfo, rng: random.Random | None = None) -> dict:
    pool = _pool(element, now, tz)
    rng = rng or random.Random(secrets.randbits(64))
    picked = [rng.choice(qs) for qs in pool.groups.values()]
    exam_id = secrets.token_hex(4)
    db.execute("INSERT INTO mocks(id,pool,created,qids) VALUES(?,?,?,?)",
               (exam_id, pool.id, _iso(now), json.dumps([q.id for q in picked])))
    db.commit()
    return {
        "exam_id": exam_id,
        "pool": pool.id,
        "pool_title": pool.defn.title,
        "questions_count": len(picked),
        "pass_mark": f"{PASS_SCORE} of {GROUPS_PER_EXAM}",
        "how_to_use": ("Give all 35 questions without revealing answers, collect the user's letters, then call "
                       "grade_mock_exam with the exam_id and the answers in order (e.g. 'BACD…', '-' for blank) "
                       "or as 'n=letter' / 'id=letter' pairs."),
        "questions": [_question_view(q, i) for i, q in enumerate(picked, 1)],
    }


def parse_answers(answers: str, qids: list[str]) -> list[str | None]:
    text = (answers or "").upper()
    pairs = re.findall(r"([A-Z0-9]+)\s*[=:]\s*([A-D?-])", text)
    out: list[str | None] = [None] * len(qids)
    if pairs:
        for key, letter in pairs:
            if key.isdigit() and 1 <= int(key) <= len(qids):
                i = int(key) - 1
            elif key in qids:
                i = qids.index(key)
            else:
                raise StudyError(f"Answer key {key!r} is neither 1-{len(qids)} nor a question id on this exam.")
            out[i] = letter if letter in "ABCD" else None
        return out
    letters = re.sub(r"[^A-D?-]", "", re.sub(r"\d+", "", text))
    if len(letters) != len(qids):
        raise StudyError(f"Got {len(letters)} answers; this exam has {len(qids)}. Use '-' for a blank.")
    return [c if c in "ABCD" else None for c in letters]


def grade_mock_exam(db, element: str, exam_id: str, answers: str, now: datetime, tz: ZoneInfo) -> dict:
    row = db.execute("SELECT * FROM mocks WHERE id=?", ((exam_id or "").strip(),)).fetchone()
    if row is None:
        raise StudyError(f"No mock exam {exam_id!r}.")
    if row["graded_at"]:
        raise StudyError(f"Mock exam {exam_id} was already graded ({row['score']}/{GROUPS_PER_EXAM}).")
    pool = _pool(element, now, tz)
    if pool.id != row["pool"]:
        raise StudyError(f"Exam {exam_id} is from the {row['pool']} pool, not {pool.id}.")
    qids = json.loads(row["qids"])
    given = parse_answers(answers, qids)
    misses, score = [], 0
    for n, (qid, letter) in enumerate(zip(qids, given), 1):
        q = pool.by_id[qid]
        ok = letter == q.correct
        score += ok
        _record(db, pool.id, qid, now, tz, letter, ok, False, "mock")
        if not ok:
            _schedule(db, pool.id, qid, Rating.Again, now, tz)  # missed on a mock: due tomorrow
            misses.append({"n": n, "id": qid, "group": q.group, "question": q.question,
                           "your_answer": letter or "(blank)", "correct_answer": q.correct,
                           "correct_text": q.answers["ABCD".index(q.correct)]})
    db.execute("UPDATE mocks SET graded_at=?, score=?, answers=? WHERE id=?",
               (_iso(now), score, json.dumps(given), row["id"]))
    db.commit()
    return {
        "exam_id": row["id"], "pool": pool.id, "score": score, "out_of": len(qids),
        "passed": score >= PASS_SCORE, "pass_mark": PASS_SCORE,
        "misses": misses, "note": "Missed questions are due in tomorrow's daily quiz.",
    }


# ---------- progress ----------

def pass_probability(ps: list[float], need: int = PASS_SCORE) -> float:
    """P(at least `need` correct) for independent questions with the given chances (Poisson binomial)."""
    dist = [1.0]
    for p in ps:
        nxt = [0.0] * (len(dist) + 1)
        for k, v in enumerate(dist):
            nxt[k] += v * (1 - p)
            nxt[k + 1] += v * p
        dist = nxt
    return sum(dist[need:])


def _streak(days: set[str], today: date) -> int:
    d = today if today.isoformat() in days else today - timedelta(days=1)
    n = 0
    while d.isoformat() in days:
        n += 1
        d -= timedelta(days=1)
    return n


def progress(db, element: str, now: datetime, tz: ZoneInfo) -> dict:
    pool = _pool(element, now, tz)
    today = local_day(now, tz)
    cards = {r["qid"]: Card.from_dict(json.loads(r["card"]))
             for r in db.execute("SELECT qid, card FROM cards WHERE pool=?", (pool.id,))}
    tomorrow = next_day_start(now, tz)
    due = sum(1 for c in cards.values() if c.due < tomorrow)

    def p_correct(qid: str) -> float:
        c = cards.get(qid)
        if c is None:
            return GUESS_P
        r = SCHEDULER.get_card_retrievability(c, current_datetime=now)
        return r + (1 - r) * GUESS_P  # forgotten questions can still be guessed

    revs = db.execute("SELECT qid, day, correct FROM reviews WHERE pool=?", (pool.id,)).fetchall()
    week_ago = (today - timedelta(days=6)).isoformat()
    groups = []
    for g, qs in pool.groups.items():
        ids = {q.id for q in qs}
        g_revs = [r for r in revs if r["qid"] in ids]
        groups.append({
            "group": g,
            "seen": sum(q.id in cards for q in qs),
            "questions": len(qs),
            "expected_correct": round(sum(p_correct(q.id) for q in qs) / len(qs), 3),
            "accuracy": round(sum(r["correct"] for r in g_revs) / len(g_revs), 3) if g_revs else None,
        })
    ps = [g["expected_correct"] for g in groups]
    recent = [r for r in revs if r["day"] >= week_ago]
    return {
        "pool": pool.id,
        "pool_title": pool.defn.title,
        "date": today.isoformat(),
        "seen": len(cards),
        "total_questions": len(pool.questions),
        "due_today": due,
        "answered_today": sum(r["day"] == today.isoformat() for r in revs),
        "accuracy": round(sum(r["correct"] for r in revs) / len(revs), 3) if revs else None,
        "accuracy_last_7_days": round(sum(r["correct"] for r in recent) / len(recent), 3) if recent else None,
        "streak_days": _streak({r["day"] for r in revs}, today),
        "expected_score": round(sum(ps), 1),
        "out_of": GROUPS_PER_EXAM,
        "pass_mark": PASS_SCORE,
        "pass_chance": round(pass_probability(ps), 3),
        "weakest_groups": sorted(groups, key=lambda g: (g["expected_correct"], g["group"]))[:5],
        "method": ("Expected score: one question per group, each answered with FSRS recall probability now "
                   "(unseen or forgotten questions count as a 1-in-4 guess). Pass chance: P(at least 26 of 35)."),
    }


def list_pools(now: datetime, tz: ZoneInfo) -> dict:
    from .pools import POOL_DEFS, _load
    today = local_day(now, tz)
    out = []
    for d in POOL_DEFS:
        p = _load(d.pool_id)
        out.append({"pool": d.element, "pool_id": d.pool_id, "title": d.title, "valid_from": d.valid_from.isoformat(),
                    "valid_to": d.valid_to.isoformat(), "in_force_today": d.in_force(today),
                    "questions": len(p.questions), "groups": len(p.groups), "figures": p.figures})
    return {"date": today.isoformat(), "pools": out,
            "exam": f"{GROUPS_PER_EXAM} questions, one from each group; pass with {PASS_SCORE} correct."}
