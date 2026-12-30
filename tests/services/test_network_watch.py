"""`krater.services.network_watch`: alastor's ping and the outbound test, which hold actions on silent runners."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from krater.services import network_watch

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


def test_the_ping_is_written_at_most_every_thirty_seconds(db_session: Session) -> None:
    assert network_watch.record_edge_ping(db_session, now=NOW)
    assert not network_watch.record_edge_ping(db_session, now=NOW + timedelta(seconds=10))
    assert network_watch.last_edge_ping(db_session) == NOW

    assert network_watch.record_edge_ping(db_session, now=NOW + network_watch.EDGE_PING_WRITE_EVERY)
    assert network_watch.last_edge_ping(db_session) == NOW + network_watch.EDGE_PING_WRITE_EVERY


def test_where_the_ping_is_expected_a_missing_or_stale_one_is_a_problem(db_session: Session) -> None:
    never = network_watch.inbound_problem(db_session, now=NOW, expected=True)
    assert never is not None and "never reached" in never

    network_watch.record_edge_ping(db_session, now=NOW)
    assert network_watch.inbound_problem(db_session, now=NOW + timedelta(minutes=3), expected=True) is None
    problem = network_watch.inbound_problem(db_session, now=NOW + network_watch.EDGE_PING_FRESH, expected=True)
    assert problem is not None and "2026-11-15 12:00 UTC" in problem


def test_where_the_ping_isnt_expected_one_from_anyone_turns_nothing_on(db_session: Session) -> None:
    """The endpoint is open: a single request mustn't start holds once it goes stale."""
    assert network_watch.inbound_problem(db_session, now=NOW, expected=False) is None
    network_watch.record_edge_ping(db_session, now=NOW)
    assert network_watch.inbound_problem(db_session, now=NOW + timedelta(hours=2), expected=False) is None
    check = network_watch.LiveNetworkCheck(edge_ping_expected=False, probe=lambda: None)
    assert check.problem(db_session, now=NOW + timedelta(hours=2)) is None


def test_the_outbound_test_counts_only_once_it_has_passed_here(db_session: Session) -> None:
    results = iter(["no connection to 1.1.1.1:443 (timed out)", None, "no connection to 1.1.1.1:443 (timed out)"])
    check = network_watch.LiveNetworkCheck(edge_ping_expected=False, probe=lambda: next(results))

    assert check.problem(db_session, now=NOW) is None  # never passed here: a firewall, not an outage
    assert check.problem(db_session, now=NOW) is None  # passes
    problem = check.problem(db_session, now=NOW)
    assert problem is not None and "own internet connection is down" in problem and "1.1.1.1" in problem


def test_a_stale_ping_is_a_problem_without_running_the_outbound_test(db_session: Session) -> None:
    calls = []
    check = network_watch.LiveNetworkCheck(edge_ping_expected=True, probe=lambda: calls.append(1))
    network_watch.record_edge_ping(db_session, now=NOW)

    assert "alastor's ping" in check.problem(db_session, now=NOW + timedelta(minutes=10))
    assert calls == []


def test_the_real_outbound_test_runs(monkeypatch) -> None:
    """The real probe, with the network faked: each of its three answers."""
    calls: list = []
    refused: set = set()
    dns_down = False

    def connect(address, timeout):
        calls.append((address, timeout))
        if address in refused:
            raise OSError("timed out")
        return nullcontext()

    def look_up(*args):
        if dns_down:
            raise OSError("no name server")
        return []

    monkeypatch.setattr(network_watch.socket, "create_connection", connect)
    monkeypatch.setattr(network_watch.socket, "getaddrinfo", look_up)

    refused = {network_watch.PROBE_TARGETS[0]}
    assert network_watch.probe_outbound() is None
    assert calls == [(target, network_watch.PROBE_TIMEOUT_SECONDS) for target in network_watch.PROBE_TARGETS[:2]]

    refused = set(network_watch.PROBE_TARGETS)
    assert network_watch.probe_outbound() == (
        "no connection to 1.1.1.1:443 (timed out), 8.8.8.8:443 (timed out), 8.8.8.8:53 (timed out)"
    )

    refused, dns_down = set(), True
    assert network_watch.probe_outbound() == (
        "connections work but DNS doesn't: looking up one.one.one.one failed (no name server)"
    )
