from datetime import date

import pytest

from hamquiz.pools import POOLS_DIR, PoolError, load_pool, pool_def


def test_technician_pool_starts_july_2026():
    assert pool_def("technician", date(2026, 7, 1)).pool_id == "technician-2026-2030"
    assert pool_def("technician", date(2030, 6, 30)).pool_id == "technician-2026-2030"
    with pytest.raises(PoolError, match="in force on 2026-06-30"):
        pool_def("technician", date(2026, 6, 30))
    with pytest.raises(PoolError):
        pool_def("technician", date(2030, 7, 1))


def test_general_pool_ends_june_2027():
    assert pool_def("general", date(2023, 7, 1)).pool_id == "general-2023-2027"
    assert pool_def("general", date(2027, 6, 30)).pool_id == "general-2023-2027"
    with pytest.raises(PoolError, match="general"):
        pool_def("general", date(2027, 7, 1))


def test_default_and_unknown_pool():
    assert pool_def("", date(2026, 12, 3)).element == "technician"
    with pytest.raises(PoolError, match="Unknown pool"):
        pool_def("extra", date(2026, 12, 3))


@pytest.mark.parametrize("element,count,figures", [
    ("technician", 409, ["t-1.png", "t-2.png", "t-3.png"]),
    ("general", 423, ["g7-1.png"]),
])
def test_pools_load_with_35_groups(element, count, figures):
    p = load_pool(element, date(2026, 12, 3))
    assert len(p.questions) == count
    assert len(p.groups) == 35
    assert p.figures == figures
    assert all(q.correct in "ABCD" and len(q.answers) == 4 for q in p.questions)
    for f in figures:
        assert (POOLS_DIR / p.id / f).is_file()


def test_figure_lookup_and_no_traversal():
    p = load_pool("technician", date(2026, 12, 3))
    assert p.figure_path("T-1").name == "t-1.png"
    assert p.figure_path("figure T-2").name == "t-2.png"
    with_fig = next(q for q in p.questions if q.figure == "t-3.png")
    assert p.figure_path(with_fig.id).name == "t-3.png"
    for bad in ["../../etc/passwd", "t-9", "technician-2026-2030.json"]:
        with pytest.raises(PoolError):
            p.figure_path(bad)
