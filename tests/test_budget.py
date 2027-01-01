from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from opsagent import budget
from opsagent.budget import Budget, RequestTooLarge, cost, worst_case


def test_worst_case_counts_bytes_schema_and_the_hidden_tokens():
    plain = worst_case("ab", "é", 100)
    assert plain == Decimal(4 + 1000) * 4 / 10**6 + Decimal(100) * 20 / 10**6
    schema = {"a": 1}                                       # {"a": 1} is 8 bytes
    assert worst_case("ab", "é", 100, schema) - plain == Decimal(8) * 4 / 10**6


def test_a_request_over_the_size_limit_is_refused_schema_included():
    size = budget.MAX_INPUT_BYTES
    worst_case("", "x" * size, 1)
    with pytest.raises(RequestTooLarge):
        worst_case("", "x" * size, 1, {"a": 1})


def test_cost_comes_from_the_usage():
    assert cost({"input_tokens": 1_000_000, "output_tokens": 100_000}) == Decimal(6)


def test_reserve_then_settle(tmp_path):
    b = Budget(tmp_path / "b.db", "1.00")
    first = b.reserve("0.60")
    assert first is not None and b.reserve("0.60") is None
    assert b.spent() == Decimal("0.60")                     # unsettled: counted at its worst case
    b.settle(first, "0.10")
    b.settle(first, "0.00")                                 # only the first settlement counts
    assert b.spent() == Decimal("0.10")
    assert b.reserve("0.90") is not None and b.reserve("0.000001") is None


def test_an_open_reservation_survives_a_restart(tmp_path):
    Budget(tmp_path / "b.db", 1).reserve("0.70")
    assert Budget(tmp_path / "b.db", 1).reserve("0.40") is None


def test_connections_at_the_same_time_cannot_overspend(tmp_path):
    def one(_):
        return Budget(tmp_path / "b.db", "0.50").reserve("0.10")

    with ThreadPoolExecutor(8) as pool:
        tickets = [t for t in pool.map(one, range(20)) if t is not None]
    assert len(tickets) == len(set(tickets)) == 5
    assert Budget(tmp_path / "b.db", "0.50").spent() == Decimal("0.50")


def test_it_fails_closed_when_the_file_cannot_be_used(tmp_path):
    (tmp_path / "file").write_text("x")
    (tmp_path / "broken.db").write_text("this is not a database " * 100)
    for path in (tmp_path, tmp_path / "file" / "b.db", tmp_path / "broken.db"):
        b = Budget(path, 2)
        assert b.reserve("0.01") is None
        assert b.spent() == b.limit == 2
        b.settle(1, "0.01")                                 # does not raise


def test_a_day_ends_and_a_total_does_not(tmp_path, monkeypatch):
    daily, total = Budget(tmp_path / "d.db", 1), Budget(tmp_path / "t.db", 1, per="all")
    monkeypatch.setattr(budget, "_today", lambda: "2027-01-01")
    assert daily.reserve(1) and total.reserve(1)
    monkeypatch.setattr(budget, "_today", lambda: "2027-01-02")
    assert daily.reserve(1) is not None and total.reserve(1) is None


def test_amounts_that_are_no_amounts_are_refused(tmp_path):
    for bad in ("-1", "NaN", "Infinity"):
        with pytest.raises(ValueError):
            Budget(tmp_path / "b.db", 1).reserve(bad)
    with pytest.raises(ValueError):
        Budget(tmp_path / "b.db", 1, per="week")
