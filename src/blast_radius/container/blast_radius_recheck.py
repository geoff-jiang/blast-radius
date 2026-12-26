"""A pytest plugin, loaded inside the sandbox: run only the tests being checked again.

The test command stays the same, so everything is still collected in the same
way and a file that cannot be loaded is reported again. Tests are matched by
the name they have in the JUnit report, because that is what was compared.
"""
import json
import re

import pytest
from _pytest.junitxml import mangle_test_address

ADDRESS = re.compile(r"\bat 0x[0-9a-fA-F]+")  # the same as in labels.py


def report_name(nodeid):
    names = mangle_test_address(nodeid)
    return ADDRESS.sub("at 0x", f"{'.'.join(names[:-1])}::{names[-1]}")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    with open("/input/recheck.json", encoding="utf-8") as f:
        wanted = set(json.load(f))
    kept, dropped = [], []
    for item in items:
        (kept if report_name(item.nodeid) in wanted else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept
