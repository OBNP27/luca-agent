"""Opt-in chase cadence: 'remind him Mondays and Thursdays' maps to concrete slots."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from src.proactive import _is_dateonly, describe_cadence, next_cadence_slot

BERLIN = ZoneInfo("Europe/Berlin")


def test_next_slot_is_the_coming_thursday():
    wednesday = datetime(2026, 9, 16, 10, 0, tzinfo=BERLIN)
    slot = next_cadence_slot("mon,thu@09:00", wednesday)
    assert slot == datetime(2026, 9, 17, 7, 0, tzinfo=timezone.utc)  # 09:00 Berlin (CEST)


def test_after_thursday_slot_the_next_is_monday():
    thursday_late = datetime(2026, 9, 17, 10, 0, tzinfo=BERLIN)
    slot = next_cadence_slot("mon,thu@09:00", thursday_late)
    assert slot == datetime(2026, 9, 21, 7, 0, tzinfo=timezone.utc)


def test_cadence_is_described_in_german():
    assert describe_cadence("mon,thu@09:00") == "montags und donnerstags um 9:00"


def test_berlin_midnight_counts_as_date_only():
    assert _is_dateonly(datetime(2026, 10, 17, 0, 0, tzinfo=BERLIN))
    assert not _is_dateonly(datetime(2026, 10, 17, 15, 0, tzinfo=BERLIN))
