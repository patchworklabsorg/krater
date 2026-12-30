"""Telling admins that a partner's machine stopped polling, and that it is back."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.config import Settings
from krater.models import OpsAlert, PartnerAssignment, PartnerMachine
from krater.partner import sites as partner_sites
from krater.services import ops_alerts, partner_silence
from krater.services.network_watch import SteadyNetwork
from krater.slack import SlackError
from krater.slack.fake import FakeSlackClient
from tests.partner.support import CODE, always_open, make_sites

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
CHANNEL = "C_ALERTS"
RUN = timedelta(minutes=5)


class Watch:
    """The worker's `ops_watch` every 5 minutes, only for partner machines."""

    def __init__(self, session, monkeypatch) -> None:
        self.session, self.slack, self.now = session, FakeSlackClient(), NOW
        self.settings = Settings(compute_providers="vast,partner", base_url="https://krater.example")
        self.up_since: datetime | None = NOW - timedelta(days=9)
        self.polls: set[uuid.UUID] = set()
        self.use(always_open())
        monkeypatch.setattr(partner_silence, "current", lambda path: self.sites)

    def use(self, sites) -> None:
        self.sites = sites

    def machine(self, key: str = "m-1", *, last: timedelta = timedelta(), polls: bool = False, **values):
        row = PartnerMachine(
            site_code=values.pop("site_code", CODE),
            machine_key=key,
            gpu_name="RTX 3090",
            num_gpus=2,
            available=values.pop("available", True),
            first_seen_at=NOW - timedelta(days=30),
            last_seen_at=NOW - last,
            token_sha256=uuid.uuid4().hex * 2,
            **values,
        )
        self.session.add(row)
        self.session.flush()
        if polls:
            self.polls.add(row.id)
        return row

    def run(self) -> list[str]:
        """One run now. Returns the texts that it posted."""
        for machine in self.session.scalars(sa.select(PartnerMachine)):
            if machine.id in self.polls:
                machine.last_seen_at = self.now
        self.session.flush()
        before = set(self.slack.messages)
        partner_silence.check(self.session, self.settings, now=self.now, up_since=self.up_since)
        ops_alerts.deliver(self.session, self.slack, CHANNEL, now=self.now, settings=self.settings)
        return [message["text"] for key, message in self.slack.messages.items() if key not in before]

    def go(self, span: timedelta) -> list[str]:
        """Runs every 5 minutes for `span`, from the next one on."""
        texts, end = [], self.now + span
        while self.now < end:
            self.now += RUN
            texts += self.run()
        return texts


@pytest.fixture
def watch(db_session, monkeypatch) -> Watch:
    return Watch(db_session, monkeypatch)


def _job(watch: Watch, machine: PartnerMachine, *, ended_after: timedelta | None = None, phase: str = "running"):
    last = machine.last_seen_at
    watch.session.add(
        PartnerAssignment(
            machine_id=machine.id,
            label=f"job-{uuid.uuid4()}",
            gpu_indexes=[0],
            disk_gb=10,
            launch={},
            created_at=last - timedelta(hours=1),
            agent_phase=phase,
            agent_seen_at=last,
            ended_at=None if ended_after is None else last + ended_after,
        )
    )
    watch.session.flush()


def test_a_silent_machine_is_one_message_and_one_when_it_is_back(watch: Watch) -> None:
    machine = watch.machine(last=timedelta(minutes=5))
    watch.machine("m-2", polls=True)
    assert watch.go(timedelta(minutes=5)) == []

    (text,) = watch.go(timedelta(minutes=5))
    assert "A partner machine stopped polling" in text and "`PTN-4821/m-1`" in text
    assert "since 2026-12-09 11:55 UTC (15 minutes)" in text and "No job was on it" in text
    assert "https://krater.example/admin/compute/partner" in text
    assert watch.go(timedelta(hours=4)) == []

    watch.polls.add(machine.id)
    assert watch.go(timedelta(minutes=10)) == []
    (text,) = watch.go(timedelta(hours=1))
    assert "A partner machine polls again" in text and "`PTN-4821/m-1`, after about 4 h 15 min" in text


def test_the_alert_says_that_a_job_was_there_also_once_krater_moved_it(watch: Watch) -> None:
    machine = watch.machine(last=timedelta(minutes=20))
    _job(watch, machine, ended_after=timedelta(minutes=5))
    _job(watch, machine, phase="exited")
    _job(watch, machine, ended_after=-timedelta(minutes=5))

    (text,) = watch.run()

    assert "1 job was on it; Krater moves it." in text


def test_a_whole_site_is_one_message_also_when_the_polls_straddle_a_check(watch: Watch) -> None:
    machines = [watch.machine(f"m-{n:02}", last=timedelta(minutes=12 + n / 2)) for n in range(12)]
    _job(watch, machines[0])

    (text,) = watch.run()
    assert "12 partner machines stopped polling" in text and "`PTN-4821`: 12 of 12 machines" in text
    assert "1 job was on them" in text and "whole site" in text and "`m-00`" in text and "and 2 more" in text
    assert watch.go(timedelta(hours=1)) == []

    # Back over a few minutes: still one note.
    watch.polls = {machine.id for machine in machines[:6]}
    watch.go(RUN)
    watch.polls = {machine.id for machine in machines}
    (text,) = watch.go(timedelta(hours=1))
    assert "12 partner machines poll again" in text and len(text.splitlines()) == 2


def test_another_machine_is_told_while_one_is_already_away(watch: Watch) -> None:
    watch.machine(last=timedelta(hours=3))
    second = watch.machine("m-2", polls=True)
    assert len(watch.run()) == 1

    watch.polls.discard(second.id)
    (text,) = watch.go(timedelta(minutes=30))
    assert "`PTN-4821/m-2`" in text and "m-1" not in text and "1 other was silent already" in text


def test_admins_hear_again_once_a_day(watch: Watch) -> None:
    watch.machine(last=timedelta(hours=1))
    assert len(watch.run()) == 1

    (text,) = watch.go(timedelta(hours=25))
    assert "(still)" in text


def test_a_machine_that_comes_and_goes_sends_no_stream(watch: Watch) -> None:
    machine = watch.machine(polls=True)
    texts = []
    for _ in range(12):  # 12 hours
        watch.polls.discard(machine.id)
        texts += watch.go(timedelta(minutes=30))
        watch.polls.add(machine.id)
        texts += watch.go(timedelta(minutes=30))

    assert len([text for text in texts if "stopped polling" in text]) == partner_silence.FLAPS
    assert len(texts) == 2 * partner_silence.FLAPS - 1
    (text,) = watch.go(timedelta(hours=7))
    assert "polls again" in text


@pytest.mark.parametrize(
    "why",
    ["paused", "not approved", "site ended", "site unknown", "closed"],
)
def test_no_alert_for_a_machine_that_is_away_on_purpose(watch: Watch, why: str) -> None:
    machine = watch.machine(last=timedelta(hours=1), available=why != "paused")
    if why == "not approved":
        machine.token_sha256 = None
    elif why == "site ended":
        watch.use(make_sites(ended=True))
    elif why == "site unknown":
        machine.site_code = "PTN-0001"
    elif why == "closed":
        watch.use(make_sites(blackouts=[{"start": "2026-12-01T00:00:00Z", "end": "2026-12-20T00:00:00Z"}]))

    assert watch.go(timedelta(hours=2)) == []


def test_a_lent_machine_that_stops_polling_is_told(watch: Watch) -> None:
    watch.machine(last=timedelta(hours=1), available=False, loan="lent")

    assert len(watch.run()) == 1


def test_silence_counts_from_the_start_of_the_sites_window(watch: Watch) -> None:
    watch.use(make_sites())  # 06:00 to 14:00
    machine = watch.machine(last=timedelta(hours=20))
    watch.now = datetime(2026, 12, 9, 5, 50, tzinfo=UTC)
    assert watch.go(timedelta(minutes=20)) == []  # 06:10
    assert len(watch.go(RUN)) == 1

    # The window closes, and the machine stays away: that is not back, and no reminder.
    assert watch.go(timedelta(hours=16)) == []
    watch.polls.add(machine.id)
    assert watch.go(timedelta(minutes=10)) == []
    (text,) = watch.go(timedelta(minutes=10))
    assert "polls again" in text


def test_a_site_that_returns_while_krater_settles_is_one_note(watch: Watch) -> None:
    machines = [watch.machine(f"m-{n}", last=timedelta(hours=1)) for n in range(4)]
    assert len(watch.run()) == 1
    watch.up_since = None
    assert watch.go(timedelta(minutes=30)) == []
    watch.up_since = watch.now + RUN

    watch.polls = {machine.id for machine in machines[:2]}
    assert watch.go(RUN) == []
    watch.polls = {machine.id for machine in machines}
    assert watch.go(timedelta(minutes=10)) == []
    (text,) = watch.go(timedelta(hours=1))
    assert "4 partner machines poll again" in text and "after about 1 h 35 min" in text


def test_nothing_is_said_when_the_busy_times_are_unknown(watch: Watch) -> None:
    class Unknown(partner_sites.BusyTimes):
        def get(self, site, now):
            return [], False

    watch.machine(last=timedelta(hours=1))
    partner_silence.check(watch.session, watch.settings, now=NOW, up_since=watch.up_since, busy=Unknown())

    assert watch.session.scalar(sa.select(sa.func.count()).select_from(OpsAlert)) == 0


def test_a_cancelled_or_removed_machine_ends_its_alert_without_a_word(watch: Watch) -> None:
    one, two = watch.machine(last=timedelta(hours=1)), watch.machine("m-2", last=timedelta(hours=1))
    assert len(watch.run()) == 1
    one.token_sha256 = None
    watch.session.delete(two)

    assert watch.go(timedelta(days=2)) == []
    assert not watch.session.scalars(sa.select(OpsAlert).where(OpsAlert.opened_at.is_not(None))).all()


def test_no_alert_because_krater_itself_was_away(watch: Watch) -> None:
    machines = [watch.machine(f"m-{n}", last=timedelta(hours=1)) for n in range(3)]
    watch.up_since = None  # its network is down
    assert watch.run() == []
    watch.up_since = watch.now + RUN  # back, or the worker just started
    assert watch.go(timedelta(minutes=10)) == []

    watch.polls = {machine.id for machine in machines[:2]}
    (text,) = watch.go(timedelta(minutes=10))  # one doesn't come back
    assert "`PTN-4821/m-2`" in text


def test_steady_network_starts_anew_after_a_break(db_session) -> None:
    class Check:
        down: str | None = None

        def problem(self, session, *, now):
            return self.down

    check = Check()
    steady = SteadyNetwork(check)

    def at(minutes: int) -> datetime | None:
        return steady.up_since(db_session, now=NOW + timedelta(minutes=minutes))

    assert (at(0), at(5)) == (NOW, NOW)
    check.down = "down"
    assert at(10) is None
    check.down = None
    assert at(15) == at(20) == NOW + timedelta(minutes=15)
    assert at(40) == NOW + timedelta(minutes=40)  # nobody looked for 20 minutes


def test_no_alert_where_partner_compute_is_off_or_only_borrowed(watch: Watch) -> None:
    watch.machine(last=timedelta(hours=1))
    watch.settings = Settings(compute_providers="vast,partner", compute_partner_use="testing")
    assert watch.run() == []
    watch.settings = Settings(compute_providers="vast")
    assert watch.run() == []


def test_a_sites_file_that_cant_be_read_stops_no_other_alert(watch: Watch, monkeypatch) -> None:
    def broken(path):
        raise partner_sites.SitesError("not JSON")

    monkeypatch.setattr(partner_silence, "current", broken)
    watch.machine(last=timedelta(hours=1))
    ops_alerts.check(watch.session, watch.settings, now=NOW, up_since=watch.up_since)

    assert watch.session.get(OpsAlert, "prices_stale").opened_at == NOW


def test_a_message_that_slack_refused_goes_out_in_the_next_run(watch: Watch, monkeypatch) -> None:
    watch.machine(last=timedelta(hours=1))

    def refuse(*args, **kwargs):
        raise SlackError("down")

    with monkeypatch.context() as patch:
        patch.setattr(watch.slack, "post_message", refuse)
        assert watch.run() == []
    assert len(watch.go(RUN)) == 1


def test_the_problems_card_has_one_entry_for_all_machines(watch: Watch) -> None:
    for n in range(3):
        watch.machine(f"m-{n}", last=timedelta(hours=1))
    watch.run()

    (problem,) = ops_alerts.recent(watch.session, now=NOW)

    assert problem.open and problem.title == "Partner machines stopped polling"
    assert problem.message.count("no poll since") == 3 and problem.history_count == 3
