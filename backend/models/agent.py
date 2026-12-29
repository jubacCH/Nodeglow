"""Agent model — registered agent host configuration only.

Time-series snapshots live in ClickHouse `agent_metrics` table; query them
via `services.clickhouse_client` helpers.
"""
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Index, Integer, String, Text, func
from sqlalchemy import false as sa_false

from models.base import Base
from models.tenant import TenantScoped, tenant_fk, tenant_parent_unique


class Agent(TenantScoped, Base):
    """A registered agent host that reports metrics."""
    __tablename__ = "agents"
    __tenant_index__ = False  # covered by uq_agents_tenant_id_id
    id         = Column(Integer, primary_key=True, autoincrement=True)
    name       = Column(String(128), nullable=False)
    hostname   = Column(String(256), nullable=True)
    token      = Column(String(64), nullable=False, unique=True, index=True)
    platform   = Column(String(32), nullable=True)
    arch       = Column(String(32), nullable=True)
    agent_version = Column(String(16), nullable=True)
    enabled    = Column(Boolean, default=True)
    log_levels = Column(String(32), nullable=True, default="1,2,3")
    log_channels = Column(Text, nullable=True, default="System,Application")
    log_file_paths = Column(Text, nullable=True)
    agent_log_level = Column(String(16), nullable=True, default="errors")
    pending_command = Column(String(32), nullable=True)
    # A probe is an agent that also runs checks for hosts in its network,
    # rather than only reporting on the machine it sits on.
    is_probe   = Column(Boolean, default=False, nullable=False)
    probe_interval_seconds = Column(Integer, nullable=True)
    # Syslog relay (probes only, phase 10): the probe listens for syslog
    # inside the customer network and forwards it over its token. Port NULL
    # = the agent's default (514). ``syslog_relay_status`` is the relay's
    # last reported counters (JSON), NULL until a relaying probe reports.
    syslog_relay_enabled = Column(Boolean, default=False, nullable=False,
                                  server_default=sa_false())
    syslog_relay_port = Column(Integer, nullable=True)
    syslog_relay_status = Column(Text, nullable=True)
    # What the probe reported about deploying agents (part C): JSON
    # {enabled, credentials: [names], arch: [...]}. The opt-in lives on the
    # probe; this is only the last report of it. NULL for every other agent.
    deploy_capability = Column(Text, nullable=True)
    watched_services = Column(Text, nullable=True)
    # Latest reported state of the watched services plus the failure streaks,
    # JSON (see services.agent_services). NULL until the agent first reports
    # service states — always the case for agents that predate the feature.
    service_states = Column(Text, nullable=True)
    # The agent's self-update keeps failing: JSON {error, failed_since,
    # attempts} from its last heartbeat (see services.agent_update). NULL
    # while updates work, and for agents that never report it.
    update_status = Column(Text, nullable=True)
    # Use of each reported volume against the tenant's disk limits, with the
    # streaks that damp alerts: JSON (see services.agent_disks). NULL until
    # the first heartbeat with a disk list.
    disk_states = Column(Text, nullable=True)
    # How far the agent's clock is off, in seconds (positive: ahead), as its
    # last log batch showed; NULL while it is within the tolerance or no log
    # batch came yet (see services.agent_clock).
    clock_offset_seconds = Column(Integer, nullable=True)
    # A first log batch that looked off (positive: ahead): a clock that is
    # off, or forwarded lines from another machine. It counts once the next
    # such batch agrees.
    clock_suspect_seconds = Column(Integer, nullable=True)
    # When a log batch was last within the tolerance: for some hours after
    # it no batch counts as a clock that is off (a collector's forwarded
    # events).
    clock_ok_at = Column(DateTime, nullable=True)
    last_seen  = Column(DateTime, nullable=True)
    # The heartbeat before last_seen: with a correct clock, the lines of a log
    # batch were written after it (services.agent_clock).
    previous_seen = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    site_id    = Column(Integer, nullable=True)

    __table_args__ = (
        # Hostnames are unique per tenant: two customers may both run "srv01".
        Index("ix_agents_hostname_lower", "tenant_id", func.lower(hostname), unique=True),
        tenant_parent_unique("agents"),
        tenant_fk("site_id", "sites", name="fk_agents_site"),
    )
