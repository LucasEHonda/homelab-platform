"""Replaces a running service without downtime.

The new copy starts next to the old one, off the networks its callers use, and joins them once it
is healthy. Only then is the old copy stopped, so two copies exist only during the swap.

A plain `compose up` cannot do this: Compose 2.32 stops every service that depends on a recreated
one (the web server and the Cloudflare tunnel) and starts them only after the migrations finish.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from deployer.manifest import RollingService
from deployer.runner import ComposeTarget, Docker, DockerError

# Longer than the slowest request the apps allow (60 s), so the old copy finishes what it has.
STOP_SECONDS = 75
# Lets the callers' DNS answers include the new copy before the old one goes away.
SETTLE_SECONDS = 5


@dataclass(frozen=True)
class RollingSwap:
    docker: Docker
    target: ComposeTarget
    networks: Mapping[str, str]  # compose key -> real name
    health_timeout_seconds: int
    sleep: Callable[[float], None]
    clock: Callable[[], float]
    poll_seconds: float

    def can_swap(self, services: tuple[RollingService, ...]) -> bool:
        """True when each service runs as one copy; anything else needs a plain compose up."""
        return all(len(self._copies(service.name)) == 1 for service in services) and bool(services)

    def swap(self, service: RollingService) -> None:
        old = self._copies(service.name)[0]
        networks = [self.networks[key] for key in service.join_when_healthy]
        try:
            self.docker.compose_create_extra(self.target, service.name)
            new = self._new_copy(service.name, old)
            for network in networks:
                self.docker.network_disconnect(network, new)
            self.docker.start(new)
            self._wait_healthy(service.name, new)
            for network in networks:
                self.docker.network_connect(network, new, alias=service.name)
        except DockerError:
            # Nothing was taken from the old copy: it kept serving the whole time.
            for container in self._copies(service.name):
                if container != old:
                    self.docker.remove(container)
            raise
        self.sleep(SETTLE_SECONDS)
        self.docker.stop(old, STOP_SECONDS)
        self.docker.remove(old)
        # The runbooks and the Makefiles reach the service by this name.
        self.docker.rename(new, f"{self.target.project}-{service.name}-1")

    def _copies(self, service: str) -> list[str]:
        return self.docker.service_containers(self.target.project, service)

    def _new_copy(self, service: str, old: str) -> str:
        new = [container for container in self._copies(service) if container != old]
        if len(new) != 1:
            raise DockerError(f"expected one new copy of {service}, found {len(new)}")
        return new[0]

    def _wait_healthy(self, service: str, container: str) -> None:
        deadline = self.clock() + self.health_timeout_seconds
        while True:
            health = self.docker.inspect(container, "{{.State.Health.Status}}")
            if health == "healthy":
                return
            if health == "unhealthy" or self.clock() >= deadline:
                raise DockerError(f"the new copy of {service} did not become healthy")
            self.sleep(self.poll_seconds)
