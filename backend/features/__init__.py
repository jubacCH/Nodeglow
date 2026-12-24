"""HA, AI, multi-tenancy and SSO.

Every installation has these features; each stays off until it is configured:
AI needs the opt-in and a provider, HA needs ``REDIS_URL``, SSO a provider,
tenancy a second tenant. They plug into the core through the extension points
in ``extensions.py``; ``main.py`` calls :func:`register` once at startup.
"""
from __future__ import annotations

import logging

log = logging.getLogger("nodeglow.features")


def register(registry) -> None:
    """Add the routers, hooks, backends and feature flags of every feature to
    ``registry``. Idempotent per registry: the registry itself records it in
    ``registry.plugins``, so a reset registry registers again."""
    if "features" in registry.plugins:
        return
    from features import ai, ha, sso, tenancy

    ha.register(registry)
    ai.register(registry)
    tenancy.register(registry)
    sso.register(registry)
    registry.plugins.append("features")
    log.info("Features registered: HA, AI, multi-tenancy, SSO")
