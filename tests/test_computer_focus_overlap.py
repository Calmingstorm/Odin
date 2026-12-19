"""A later empty device sample cannot prove an interrupted focus click was safe."""

import pytest

from src.computer.error_guidance import failure_guidance
from src.computer.runtime import x11_guardian
from tests.test_computer_x11_focus_controller import setup
from tests.test_computer_x11_focus_guardian import FakeScope
from tests.test_computer_x11_guardian_r5 import rig


@pytest.mark.parametrize("during_click", [False, True])
async def test_real_focus_guardian_distinguishes_refusal_from_uncertain_overlap(
    tmp_path, monkeypatch, during_click
):
    from types import SimpleNamespace

    from src.computer.runtime.x11_attached import X11AttachedBackend

    native, helper, _ = rig()
    helper.process.poll = lambda: 0 if helper.fenced else None
    native.keyboard_mapping_identity = "mapping"
    native.pointer = lambda: (340, 370)
    native.query_pointer = lambda _: None
    native.move = lambda x, y: native.calls.append(("move", x, y))
    native.close = lambda: None
    native.owned_release_state = native.held
    monkeypatch.setattr("src.computer.runtime.x11_owned_device.open_input", lambda *a, **k: native)
    monkeypatch.setattr(x11_guardian, "InjectionHelper", lambda *a, **k: helper)
    binding = {
        "window": 11,
        "focus_window": 11,
        "keyboard_focus": 99,
        "rect": [100, 200, 600, 400],
        "window_rect": [100, 200, 600, 400],
        "focused": False,
        "modal": False,
        "window_kind": "normal",
    }
    scope = FakeScope(binding)
    connection = SimpleNamespace(power_status=lambda: "on", topology=lambda: "topology")
    request = {
        "action": {"type": "focus", "x": 340, "y": 370},
        "expected_candidate": X11AttachedBackend._binding_token(binding),
        "expected_keyboard_focus": 99,
        "input_mode": "shared",
        "expected_device_identity": native.identity(),
    }

    def tap():
        native.events.extend([("buttons", 3, True), ("buttons", 3, False)])

    if during_click:
        helper.after_send = lambda: tap() if native.buttons else None
    else:
        tap()
    raw = x11_guardian._focus_only(
        request,
        {"display_name": ":177", "xauthority": "fake"},
        connection,
        "topology",
        SimpleNamespace(),
        scope,
        controller_fd=None,
        authorize=None,
    )
    assert raw["reason"] == "human_input_overlap"
    assert raw["injected"] is during_click
    assert raw["released"] is not during_click
    assert not any(native.held().values()) and helper.fenced
    assert native.calls == (
        [("move", 340, 370), ("button", 1, True), ("fence",), ("button", 1, False)]
        if during_click
        else [("fence",)]
    )
    async with setup(tmp_path) as (controller, backend, ctx, _, action):

        async def acquire(*args, **kwargs):
            return raw

        backend.focus_acquire = acquire
        result = await controller.act(ctx, action)
        assert "next_observation" not in result
        assert failure_guidance(result)["terminal"] is during_click
        if during_click:
            assert result["status"] == "unknown"
            assert result["reason"] == "input_release_unknown"
            assert result["execution"] == {"injected": None, "sent": None, "released": False}
            assert controller.store.get_session(action["session_id"]).state != "active"
        else:
            assert result["status"] == "unavailable"
            assert result["reason"] == "focus_preflight_refused"
            assert result["execution"] == {"injected": False, "sent": False, "released": True}
            assert controller.store.get_session(action["session_id"]).state == "active"
