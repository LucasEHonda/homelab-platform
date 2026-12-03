"""Rolling deploys: the old release keeps serving until the new copy is healthy, whatever fails."""

import os
from pathlib import Path

import pytest

from tests.test_service import API, Env, default_inspect

ROLLING = {
    "api": {"join_when_healthy": ["backend"]},
    "web": {"join_when_healthy": ["edge"]},
}


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = Env(tmp_path)
    health = {"test": ["CMD", "true"]}
    env.docker.manifest["rolling"] = ROLLING
    env.docker.rendered = {
        "services": {
            "migrate": {"image": API},
            "api": {"image": API, "healthcheck": health, "networks": {"backend": None}},
            "web": {"image": "web", "healthcheck": health, "networks": {"edge": None}},
            "backup": {"image": "postgres:16"},
            "cloudflared": {"image": "cloudflared"},
        },
        "networks": {"backend": {"name": "ix-games_backend"}, "edge": {"name": "ix-games_edge"}},
    }
    env.docker.inspect_fn = rolled_health
    env.deploy("v1.0.0")  # first deploy: nothing runs yet, so it is a plain compose up
    env.docker.copies = {"api": ["old-api"], "web": ["old-web"]}
    env.docker.steps = []
    env.docker.up_calls = 0
    return env


def rolled_health(container: str, template: str, index: int) -> str | None:
    if template == "{{.State.Health.Status}}":
        return "healthy"
    return default_inspect(container, template, index)


def unhealthy(container: str, template: str, index: int) -> str | None:
    if template == "{{.State.Health.Status}}":
        return "unhealthy"
    return default_inspect(container, template, index)


def test_old_copy_stops_only_after_the_new_one_is_healthy_and_reachable(env: Env) -> None:
    assert env.deploy("v1.1.0").status == "live"
    assert env.docker.up_calls == 0  # a full compose up would stop the web server and the tunnel
    assert env.docker.steps == [
        "run migrate",
        "create api",
        "disconnect ix-games_backend new-api",
        "start new-api",
        "connect ix-games_backend new-api as api",
        "stop old-api",
        "remove old-api",
        "rename new-api ix-games-api-1",
        "create web",
        "disconnect ix-games_edge new-web",
        "start new-web",
        "connect ix-games_edge new-web as web",
        "stop old-web",
        "remove old-web",
        "rename new-web ix-games-web-1",
        "up backup cloudflared",
    ]


def test_failed_migration_replaces_nothing(env: Env) -> None:
    before = os.readlink(env.link)
    env.docker.fail_step = "run migrate"
    deployment = env.deploy("v1.1.0")
    assert deployment.status == "rolled_back"
    assert env.docker.steps == ["run migrate"]
    assert env.docker.up_calls == 0
    assert os.readlink(env.link) == before


def test_new_copy_that_never_gets_healthy_is_removed_and_the_old_one_stays(env: Env) -> None:
    before = os.readlink(env.link)
    env.docker.inspect_fn = unhealthy
    deployment = env.deploy("v1.1.0")
    assert deployment.status == "rolled_back"
    assert env.docker.copies["api"] == ["old-api"]
    assert "stop old-api" not in env.docker.steps
    assert env.docker.up_calls == 0
    assert os.readlink(env.link) == before


def test_new_copy_that_cannot_start_is_removed(env: Env) -> None:
    env.docker.fail_step = "start new-api"
    assert env.deploy("v1.1.0").status == "rolled_back"
    assert env.docker.copies["api"] == ["old-api"]


def test_failure_after_the_api_was_replaced_restores_the_whole_old_release(env: Env) -> None:
    before = os.readlink(env.link)
    env.docker.fail_step = "start new-web"
    assert env.deploy("v1.1.0").status == "rolled_back"
    assert env.docker.up_calls == 1
    assert os.readlink(env.link) == before


def test_leftover_copy_falls_back_to_a_plain_compose_up(env: Env) -> None:
    env.docker.copies["api"] = ["old-api", "leftover"]
    assert env.deploy("v1.1.0").status == "live"
    assert env.docker.up_calls == 1
    assert env.docker.steps == []


def test_rolling_service_without_a_healthcheck_is_blocked(env: Env) -> None:
    del env.docker.rendered["services"]["web"]["healthcheck"]
    deployment = env.deploy("v1.1.0")
    assert deployment.status == "blocked"
    assert "healthcheck" in deployment.detail
