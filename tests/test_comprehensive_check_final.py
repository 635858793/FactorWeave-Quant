"""Placeholder kept for history; no specification ever existed.

This file was a 0-byte placeholder. It is explicitly skipped rather
than silently collecting zero tests; real coverage lives in the
test_batch*/test_rounds* regression suites.
"""
import pytest

pytestmark = pytest.mark.skip(
    reason="test_comprehensive_check_final.py: empty placeholder, no spec; see regression suites")


def test_placeholder_never_runs():
    raise AssertionError("skipped placeholder must not run")
