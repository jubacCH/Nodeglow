"""Nodeglow ee/ — HA, AI, multi-tenancy and SSO (AGPL-3.0-only, see ee/LICENSE).

Loaded by the core's ``ee_loader`` (entry point ``nodeglow.plugins`` →
``nodeglow_ee:plugin``, or from the source tree). This package may import the
core; the core never imports it. See ``ee/README.md``.

The backend's own directory (``backend/``) must be importable, as it is when
the app runs: modules here import ``services``, ``routers``, ``models`` and
``extensions`` from the core.
"""

NAME = "ee"
EDITION = "enterprise"


class EnterprisePlugin:
    name = NAME
    EDITION = EDITION

    def register(self, registry) -> None:
        # Everything registers and is usable without a key. Each feature
        # stays off until it is configured: AI needs the opt-in and a
        # provider, HA needs REDIS_URL, SSO a provider, tenancy a second
        # tenant.
        from nodeglow_ee import ai, ha, sso, tenancy

        ha.register(registry)
        ai.register(registry)
        tenancy.register(registry)
        sso.register(registry)


plugin = EnterprisePlugin()
