"""The optional detail preference belongs to the transport, never to image content."""

import pytest

from src.llm.openai_codex import CodexChatClient

ENV = "ODIN_CODEX_INPUT_IMAGE_DETAIL"


@pytest.mark.parametrize("detail", [None, "auto", "low", "high"])
def test_base64_image_shape_is_the_same_with_and_without_tools(monkeypatch, detail):
    monkeypatch.delenv(ENV, raising=False)
    if detail is not None:
        monkeypatch.setenv(ENV, detail)
    client = CodexChatClient(auth=object(), model="test")
    monkeypatch.setenv(ENV, "invalid-after-construction")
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


@pytest.mark.parametrize("unsupported", ["", "HIGH", "original", " high", "low "])
def test_bad_transport_detail_refused_before_any_request(monkeypatch, unsupported):
    monkeypatch.setenv(ENV, unsupported)
    with pytest.raises(ValueError, match=ENV):
        CodexChatClient(auth=object(), model="test")
