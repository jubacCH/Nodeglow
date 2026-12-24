"""High availability: scheduler leader election."""
from extensions import Registry


def register(registry: Registry) -> None:
    from features.ha.coordinator import LeaderElectionCoordinator

    registry.set_scheduler_coordinator(LeaderElectionCoordinator())
    registry.enable_feature("ha_scheduler")
