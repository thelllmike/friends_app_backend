"""Shared test setup."""
import pytest

from tests.helpers import set_setting


@pytest.fixture(scope="session", autouse=True)
def _paid_features_mode():
    """Most tests check Premium vs free behaviour, so run with the 'all features free' switch off."""
    set_setting("all_features_free", False)
    yield
    set_setting("all_features_free", True)
