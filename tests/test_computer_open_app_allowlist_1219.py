"""Operator launch policy, tested with synthetic X11 map replies only."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from src.computer.integration import ComputerIntegration
from src.computer.runtime.x11_attached import AttachedFailure
from src.config.apply_registry import build_field_record
from src.config.schema import ComputerUseConfig
from tests.test_computer_x11_desktop_backend import APP, OPEN, RAISE, raster

OTHER = "org.example.Paint.desktop"
MISSING = "NotRegistered.desktop"


def test_open_app_allowlist_schema_and_registry():
    assert ComputerUseConfig().open_app_allowlist == ["*"]
    exact = ["A" * 111 + ".desktop", "Org.Example+tool_v2-guest.desktop"]
    assert ComputerUseConfig(open_app_allowlist=exact).model_dump()["open_app_allowlist"] == exact
    record = build_field_record("computer.open_app_allowlist", [], boot_value=["*"], has_boot=True)
    assert record["apply_mode"] == "restart"
    assert record["type"] == "array" and record["sensitivity"] == "public"
    assert record["pending_restart"] and record["effective"] == ["*"] and record["desired"] == []


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "*",
        (APP,),
        [b"Editor.desktop"],
        [1],
        [APP, APP],
        ["*", APP],
        ["*", "*"],
        ["org.example.*.desktop"],
        ["../Editor.desktop"],
        ["Editor.desktop\n"],
        [" Editor.desktop"],
        ["Editor.DESKTOP"],
        ["A" * 112 + ".desktop"],
        [f"App{i}.desktop" for i in range(65)],
    ],
)
def test_open_app_allowlist_rejects_invalid_values(bad):
    with pytest.raises(ValidationError, match="open_app_allowlist"):
        ComputerUseConfig(open_app_allowlist=bad)


@pytest.fixture
def attached_integration(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected native worker")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)

    def build(**kwargs):
        settings = ComputerUseConfig(
            environment="existing_session", display=":177", monitor_names=["fake"], **kwargs
        )
        bot = SimpleNamespace(config=SimpleNamespace(computer=settings))
        return ComputerIntegration(bot, controller=object()), settings

    return build


@pytest.mark.parametrize(
    "config, expected",
    [
        ({}, [OTHER, APP]),
        ({"open_app_allowlist": ["*"]}, [OTHER, APP]),
        ({"open_app_allowlist": []}, []),
        ({"open_app_allowlist": [MISSING, APP]}, [APP]),
        ({"open_app_allowlist": [APP.lower()]}, []),
    ],
)
async def test_open_app_map_and_dispatch_use_pinned_policy(
    monkeypatch, attached_integration, config, expected
):
    service, desired = attached_integration(enabled=True, **config)
    desired.open_app_allowlist[:] = [MISSING]
    backend = service._backend()
    service.settings.open_app_allowlist[:] = [MISSING]

    backend._started = True
    backend._selected = "source"
    backend._sources = {
        "source": {"name": "fake", "width": 100, "height": 80, "seal": "s", "index": 0},
        "right": {"name": "second", "width": 100, "height": 80, "seal": "s", "index": 1},
    }
    backend._device_identity = {"synthetic": 1}
    backend._incarnation_epoch = 5
    monkeypatch.setattr(backend, "_incarnation_barrier", AsyncMock(return_value=5))
    reply = raster(backend)
    reply["desktop"]["open_apps"] = [OTHER, APP]
    monkeypatch.setattr(backend, "_read_worker", AsyncMock(return_value=reply))
    await backend.observe_with_map()

    public = backend.desktop_map()
    assert public["open_apps"] == expected
    assert backend.desktop_candidate(RAISE, public["windows"][0]["window_choice"])
    for desktop_id in (OTHER, APP, APP.lower(), MISSING):
        candidate = backend.desktop_candidate(OPEN, desktop_id)
        if desktop_id in expected:
            assert candidate["desktop_id"] == desktop_id
        else:
            assert candidate is None
    assert reply["desktop"]["open_apps"] == [OTHER, APP]


async def test_open_app_allowlist_does_not_enable_computer_use(attached_integration):
    service, _ = attached_integration(open_app_allowlist=["*"])
    assert not service.enabled
    backend = service._backend()
    with pytest.raises(AttachedFailure, match="disabled"):
        await backend.start("never-started")
