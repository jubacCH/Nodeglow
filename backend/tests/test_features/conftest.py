"""Tests of HA, AI, multi-tenancy and SSO (``features/``).

They run with the tenancy backend ``features.tenancy`` registered (marker
``ee_tenancy``), not with the core's ``SingleTenancy`` the rest of the suite
pins (see ``tests/conftest.py``).
"""
import pytest


def pytest_collection_modifyitems(config, items):
    here = config.rootpath / "tests" / "test_features"
    for item in items:
        if here in item.path.parents:
            item.add_marker(pytest.mark.ee_tenancy)


@pytest.fixture(autouse=True)
def _features_tenancy_state():
    """The tenancy backend caches default sites per tenant id; tests reuse ids."""
    from features.tenancy import backend, support

    backend.reset_state()
    support.reset_audit_window()
    yield
    backend.reset_state()
    support.reset_audit_window()
