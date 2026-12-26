from pathlib import Path

from breaks import alarm, welcome


def test_welcome():
    assert welcome("Ada") == "Hello, Ada!"


def test_alarm():
    assert alarm("Ada") == "HELLO, ADA!"


def test_every_run_starts_clean():
    marker = Path(__file__).with_name("marker")
    assert not marker.exists()
    marker.touch()
