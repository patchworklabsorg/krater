"""A relay with more than one server: each job's order of them (`krater.partner.relays`)."""

import uuid

import pytest

from krater.partner import relays


def test_without_shares_or_a_second_server_every_job_uses_the_first() -> None:
    key = uuid.uuid4()
    for shares, servers in ((None, 2), ([50, 50], 1), ([0, 100], 1), ([], 2)):
        assert relays.order(shares, servers) is None and relays.for_job(shares, servers, key) is None


def test_the_shares_decide_which_server_a_job_uses_first() -> None:
    keys = [uuid.UUID(int=number * 7919) for number in range(4000)]
    first = [relays.for_job([70, 30], 2, key) for key in keys]
    assert {tuple(each) for each in first} == {(0, 1), (1, 0)}
    assert 0.67 < sum(each[0] == 0 for each in first) / len(keys) < 0.73
    assert first == [relays.for_job([70, 30], 2, key) for key in keys]  # and it stays so at each poll
    # A share of 0 is for a backup only.
    assert {tuple(relays.for_job([0, 100], 2, key)) for key in keys} == {(1, 0)}
    # A machine that knows fewer servers than the shares name isn't told of the others.
    assert {tuple(relays.for_job([1, 1, 90], 2, key)) for key in keys} == {(0, 1), (1, 0)}
    assert relays.order([20, 80, 50], 3) == [1, 2, 0]


def test_what_an_admin_enters() -> None:
    assert relays.parse(" ") is None
    assert relays.parse("70, 30") == [70, 30] == relays.parse("70,30")
    for wrong in ("70", "0, 0", "70, 101", "70 30", "-1, 5", "1,2,3,4,5", "70,", "a, b", "1.5, 2", "²,1"):
        with pytest.raises(ValueError):
            relays.parse(wrong)
