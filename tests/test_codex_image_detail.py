"""Codex image detail preferences preserve the backend wire shape when invalid."""

import pytest

from src.llm.openai_codex import CodexChatClient


ENV = "ODIN_CODEX_INPUT_IMAGE_DETAIL"


@pytest.mark.parametrize("detail", [None, "auto", "low", "high"])
def test_base64_image_shape_with_detail_preference(monkeypatch, detail):
    monkeypatch.delenv(ENV, raising=False)
    if detail is not None:
        monkeypatch.setenv(ENV, detail)
    client = CodexChatClient(auth=object(), model="test")
    blocks = [
        {"type": "image", "source": None},
        {"type": "image", "source": {"type": "url", "url": "https://example.invalid"}},
        {"type": "image", "source": {"type": "base64", "data": "QQ==", "detail": "other"}},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "Qg=="}},
    ]
    messages = [{"role": "user", "content": blocks}]
    extra = {} if detail is None else {"detail": detail}
    expected = [
        {"type": "input_image", "image_url": "data:image/png;base64,QQ==", **extra},
        {"type": "input_image", "image_url": "data:image/jpeg;base64,Qg==", **extra},
    ]
    for convert in (client._convert_messages, client._convert_messages_with_tools):
        assert convert(messages)[0]["content"] == expected


@pytest.mark.parametrize("invalid", ["", "HIGH", "original", " high", "low "])
def test_invalid_detail_warns_once_and_falls_back_to_unset_wire_shape(monkeypatch, caplog, invalid):
    monkeypatch.setenv(ENV, invalid)
    with caplog.at_level("WARNING", logger="codex"):
        client = CodexChatClient(auth=object(), model="test")
        image = client._convert_image_block(
            {"source": {"type": "base64", "media_type": "image/png", "data": "QQ=="}}
        )
    assert image == {"type": "input_image", "image_url": "data:image/png;base64,QQ=="}
    warnings = [record for record in caplog.records if ENV in record.getMessage()]
    assert len(warnings) == 1
