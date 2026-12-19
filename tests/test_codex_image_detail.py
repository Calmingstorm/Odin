"""Live screenshot detail is operator configuration, not image content."""

import copy

import pytest
import yaml
from pydantic import ValidationError

from src.computer.capabilities import native_transport_evidence
from src.config.schema import Config, active_config_path, load_config, set_active_config_path
from tests.test_computer_native_vision_r5 import client, frame, message, serving
from tests.test_llm_gateway import _gw


def test_only_tagged_frames_use_the_latest_setting_on_both_paths():
    codex = client()
    gateway = _gw(codex=codex)
    config = Config(discord={"token": "test"})
    gateway.get_config = lambda: config
    gateway.wire_callbacks()
    screenshot = message(frame())["content"][1]
    blocks = [
        {"type": "image", "source": None},
        {"type": "image", "source": {"type": "url", "url": "https://example.invalid"}},
        {"type": "image", "source": {"type": "base64", "data": "QQ==", "detail": "other"}},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "Qg=="}},
        screenshot,
    ]
    messages = [{"role": "user", "content": blocks}]
    original = copy.deepcopy(messages)
    ordinary = [
        {"type": "input_image", "image_url": "data:image/png;base64,QQ=="},
        {"type": "input_image", "image_url": "data:image/jpeg;base64,Qg=="},
    ]
    for preference in (None, "high", "low", "auto", "default"):
        if preference:
            config = Config(discord={"token": "test"}, computer={"image_detail": preference})
        extra = {} if preference in (None, "default") else {"detail": preference}
        expected = {
            "type": "input_image",
            "image_url": "data:image/png;base64," + screenshot["source"]["data"],
            **extra,
        }
        for convert in (codex._convert_messages, codex._convert_messages_with_tools):
            assert convert(messages)[0]["content"] == [*ordinary, expected]
        assert native_transport_evidence(serving(codex)).native_images == 1
        assert messages == original


@pytest.mark.parametrize("invalid", ["HIGH", "", "bogus", None, 1, [], {}])
def test_startup_warns_once_without_rewriting_but_strict_saves_reject(tmp_path, caplog, invalid):
    path = tmp_path / "config.yml"
    values = {"discord": {"token": "test"}, "computer": {"image_detail": invalid}}
    original = yaml.safe_dump(values)
    path.write_text(original)
    previous = active_config_path()
    try:
        assert load_config(path).computer.image_detail == "default"
    finally:
        set_active_config_path(previous)
    assert path.read_text() == original
    warnings = [r for r in caplog.records if "computer.image_detail" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].levelname == "WARNING"
    with pytest.raises(ValidationError, match="image_detail"):
        Config.model_validate(values)
