"""#821: an auto-resumed turn's reply is stored in session history by the
same rule as a normal turn (#768): whole when tools were used, capped at
4,000 characters when no tools were used."""

from __future__ import annotations

from src.discord.turn_resume import _SESSION_RESPONSE_CAP, TurnResumeManager


class _Sessions:
    def __init__(self):
        self.messages = []

    def add_message(self, channel_id, role, text, **kwargs):
        self.messages.append((channel_id, role, text))

    def prune(self):
        pass


def _manager():
    m = object.__new__(TurnResumeManager)
    m._sessions = _Sessions()
    return m


def test_tool_using_reply_is_stored_whole():
    m = _manager()
    text = "x" * 4_050 + " Finding 3"
    m._append_session("c1", text, False, ["read_file"] * 10)
    assert m._sessions.messages[-1][2] == text


def test_reply_without_tools_keeps_the_cap():
    m = _manager()
    m._append_session("c1", "y" * 5_000, False, [])
    assert len(m._sessions.messages[-1][2]) == _SESSION_RESPONSE_CAP


def test_error_reply_is_still_the_short_marker():
    m = _manager()
    m._append_session("c1", "z" * 9_000, True, ["run_command"])
    stored = m._sessions.messages[-1][2]
    assert stored.startswith("[Resumed request ended with an error")
    assert "z" not in stored
