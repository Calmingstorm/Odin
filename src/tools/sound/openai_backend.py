"""OpenAI Sound over the ChatGPT login Odin already uses for chat.

Rides the SAME CodexAuthPool as chat (no separate key). The address is private
and serves far more than sound, so this client can name only _FUNCTIONS.

Hard rules enforced here:
- An order is sent once. HTTP 200 means it was accepted; from then on it is never
  sent again, by any login. Another login gets a turn only when the service said no
  before starting (limit reached, login refused).
- A limit of this service never marks a login as limited: chat uses the same logins.
- No token, account ID, task ID, file ID or signed link is ever put in a log or in
  an error message.
- Audio is fetched over https from the service's own file host only, without the
  login and without following a redirect.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from ...llm.account_key import opaque_account_key
from ...llm.openai_codex import ODIN_ORIGINATOR, ODIN_USER_AGENT
from ...odin_log import get_logger

log = get_logger("sound.openai")

SOUND_URL = "https://chatgpt.com/backend-api/ps/mcp"
_FILE_HOST = ".oaiusercontent.com"
_FUNCTIONS = frozenset({
    "generate_audio", "extend_audio", "get_audio_result",
    "list_voices", "get_voice", "create_voice",
})
_ORDERS = frozenset({"generate_audio", "extend_audio", "create_voice"})

_CONNECT_SECONDS = 20
_ORDER_SECONDS = 240  # a 3-minute clip took 22 s; the tool's own limit is 300 s by default
_READ_SECONDS = 60
_FETCH_SECONDS = 120
_MAX_REPLY = 24 * 1024 * 1024  # a voice sample is one 3 MB line
_MAX_AUDIO = 64 * 1024 * 1024  # 180 s of WAV is 34.6 MB

# The connection was never made, so nothing can have been ordered. aiohttp 3.10
# gave the connect timeout its own class; before that it cannot be told apart.
_NEVER_SENT: tuple[type[Exception], ...] = (
    aiohttp.ClientConnectorError,
    getattr(aiohttp, "ConnectionTimeoutError", aiohttp.ClientConnectorError),
)

_TASK = re.compile(r"\b(?:ag|audiogen)_[0-9a-f]{32}\b")
_PRIVATE = re.compile(
    r"\s*Task ID:\s*\S+|(?:https?|sediment)://\S+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    r"|\b(?:ag|audiogen|file|user|org|account|acct)[-_](?:(?=[\w-]*\d)[\w-]{8,}|\w{20,})"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)


# How an error names a reason that rules out that anything was made.
_LIMITED = frozenset({"resource_exhausted", "rate_limited"})
_SAYS_NO = _LIMITED | {
    "invalid_argument", "failed_precondition", "out_of_range", "not_found", "already_exists",
    "permission_denied", "unauthenticated", "unimplemented",
}
# Reasons it gives for not taking an order, also under the category "unknown".
_WHY_NOT = frozenset({"invalid_transcript", "voice_required"})
_BAD_CALL = frozenset({-32700, -32600, -32601, -32602})  # JSON-RPC: the call was never run


def _turned_down(status: int) -> bool:
    """Whether an HTTP status rules out that anything was made. A 408 or 499 does not: it
    comes from something in front of the service that stopped waiting for it."""
    return 400 <= status < 500 and status not in (408, 499)


def _no_order(detail: dict, category: str) -> bool:
    """Whether the service's error says that it turned the order down before making anything.
    "Not retryable" does not say that: it is just as true of an order that went through."""
    status = detail.get("upstream_status")
    if isinstance(status, int) and status >= 400:
        return _turned_down(status)
    return category in _SAYS_NO or str(detail.get("code")) in _WHY_NOT


def _told(text: object, refused: bool) -> str:
    """The service's own words as one sentence of ours: they say what to change in the
    order. Its links and IDs, mail addresses and account IDs are taken out."""
    words = " ".join(_PRIVATE.sub("", str(text or "")[:4000]).split())[:400].rstrip(" .")
    what = "refused" if refused else "reported a problem"
    return f"OpenAI Sound {what}: {words or 'no reason given'}."


def _service_link(url: str) -> bool:
    """https to the service's own file host, nothing else."""
    try:
        link = urlsplit(url)
        return link.scheme == "https" and (link.hostname or "").lower().endswith(_FILE_HOST)
    except ValueError:
        return False


class SoundError(Exception):
    """What went wrong, in words that can be shown.

    ``sent`` means an order may have been carried out although no answer says so.
    ``category`` is the service's own name for a refusal.
    """

    def __init__(self, message: str, *, sent: bool = False, category: str = "") -> None:
        super().__init__(message)
        self.sent = sent
        self.category = category


class _LoginRefusedError(SoundError):
    """This login cannot be served now and nothing was started; another one may be."""


@dataclass(frozen=True, slots=True)
class RemoteFile:
    name: str
    file_id: str = field(repr=False)
    url: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Reply:
    """One answer, and the login (as our own opaque key) that owns what it names."""

    account: str
    content: list[dict] = field(repr=False)
    data: dict = field(repr=False)

    @property
    def text(self) -> str:
        return "\n".join(
            str(part.get("text", "")) for part in self.content if part.get("type") == "text"
        )

    @property
    def task(self) -> str | None:
        found = _TASK.search(self.text) or _TASK.search(str(self.data.get("task_id", "")))
        return found.group(0) if found else None

    @property
    def wav(self) -> RemoteFile | None:
        return self._file("audio/wav")

    @property
    def continuation(self) -> RemoteFile | None:
        """What the service needs to go on from the end of this clip."""
        return self._file("application/octet-stream")

    def _file(self, media_type: str) -> RemoteFile | None:
        for part in self.content:
            if part.get("type") != "resource_link" or part.get("mimeType") != media_type:
                continue
            url = (part.get("_meta") or {}).get("openai/downloadUrl")
            file_id = str(part.get("uri", "")).rsplit("/", 1)[-1]
            if isinstance(url, str) and url and file_id:
                return RemoteFile(str(part.get("name") or "audio"), file_id, url)
        return None


class OpenAISoundBackend:
    def __init__(self, *, get_auth: Callable) -> None:
        # get_auth resolves the LIVE shared pool at CALL time (may return None): a
        # Codex login or reload replaces the pool.
        self._get_auth = get_auth
        self._session: aiohttp.ClientSession | None = None
        self._calls = 0

    def is_configured(self) -> bool:
        pool = self._get_auth()
        return pool is not None and pool.is_configured()

    def accounts(self) -> list[str]:
        """The opaque keys of every usable login, the serving one first."""
        pool = self._get_auth()
        rows = pool.describe_accounts() if pool is not None else []
        rows.sort(key=lambda row: not row["is_current"])
        return [row["key"] for row in rows if row["configured"] and row["key"]]

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # No cookies: a session one login was given must not travel with another's.
            self._session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        return self._session

    @staticmethod
    def _headers(token: str, account_id: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "originator": ODIN_ORIGINATOR,
            "User-Agent": ODIN_USER_AGENT,
        }
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        return headers

    async def _logins(self, only: str | None) -> AsyncIterator[tuple[str, str, str | None]]:
        """(opaque key, token, account ID): the one named, else chat's own and then the rest.

        A login without a key is left out: nobody could say later that a clip is its own.
        """
        pool = self._get_auth()
        if pool is None or not pool.is_configured():
            raise SoundError("OpenAI Sound needs a ChatGPT login, and there is none.")
        tried: set[str | None] = set()
        if only is None:
            try:
                token, account_id, _index = await pool.acquire()
            except Exception:
                # Never the pool's own words: they name accounts.
                raise SoundError("No ChatGPT login is working right now.") from None
            key = opaque_account_key(account_id)
            tried.add(key)
            if key:
                yield key, token, account_id
        for row in pool.describe_accounts():
            if not (row["configured"] and row["key"]) or row["key"] in tried:
                continue
            if only and row["key"] != only:
                continue
            try:
                token, account_id = await pool.token_for(row["index"])
            except Exception:
                continue
            # The pool may have been reloaded meanwhile: go by the login itself.
            key = opaque_account_key(account_id)
            if not key or key != row["key"]:
                continue
            tried.add(key)
            yield key, token, account_id

    async def call(self, function: str, arguments: dict[str, Any], *,
                   account: str | None = None) -> Reply:
        """Ask once. ``account`` names the login that owns the clip or voice."""
        if function not in _FUNCTIONS:
            raise ValueError(f"not a sound function: {function}")
        refusal: SoundError | None = None
        async for key, token, account_id in self._logins(account):
            try:
                return await self._ask(function, arguments, key, self._headers(token, account_id))
            except _LoginRefusedError as error:
                refusal = error
            except SoundError as error:
                error.sent = error.sent and function in _ORDERS  # looking something up is no order
                raise
        raise refusal or SoundError(
            "The ChatGPT login that made this is no longer connected to Odin." if account else
            "Odin cannot tell its ChatGPT logins apart right now (its log says why), so nothing "
            "made with them could be found again."
        )

    async def _ask(self, function: str, arguments: dict[str, Any], key: str,
                   headers: dict[str, str]) -> Reply:
        self._calls += 1
        call_id = self._calls
        body = {
            "jsonrpc": "2.0", "id": call_id, "method": "tools/call",
            "params": {"name": f"sound.{function}", "arguments": arguments},
        }
        timeout = aiohttp.ClientTimeout(
            total=_ORDER_SECONDS if function in _ORDERS else _READ_SECONDS,
            sock_connect=_CONNECT_SECONDS,
        )
        try:
            async with self._get_session().post(
                SOUND_URL, headers=headers, json=body, timeout=timeout, allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise self._http_error(resp.status)
                message = await self._read_answer(resp, call_id)
        except _NEVER_SENT:
            raise SoundError("OpenAI Sound could not be reached.") from None
        except (TimeoutError, aiohttp.ClientError) as error:
            log.warning("sound %s: connection lost (%s)", function, type(error).__name__)
            raise SoundError("The connection to OpenAI Sound was lost.", sent=True) from None
        if message is None:
            raise SoundError("OpenAI Sound sent no answer.", sent=True)
        return self._reply(message, key)

    @staticmethod
    def _http_error(status: int) -> SoundError:
        if status == 429:
            return _LoginRefusedError("The limit of OpenAI Sound is reached (HTTP 429).")
        if status in (401, 403):
            return _LoginRefusedError(
                f"OpenAI Sound does not accept this ChatGPT login (HTTP {status}).")
        return SoundError(f"OpenAI Sound answered HTTP {status}.", sent=not _turned_down(status))

    @staticmethod
    async def _read_answer(resp: aiohttp.ClientResponse, call_id: int) -> dict | None:
        """The message that answers our call, from an event stream or plain JSON.

        Splits lines itself: a voice sample is one line far above aiohttp's limit.
        """
        def answer(raw: bytes) -> dict | None:
            try:
                parsed = json.loads(raw)
            except ValueError:
                return None
            for item in parsed if isinstance(parsed, list) else [parsed]:
                if isinstance(item, dict) and item.get("id") == call_id and (
                    "result" in item or "error" in item
                ):
                    return item
            return None

        size, tail = 0, b""
        whole: list[bytes] = []  # a plain JSON body
        event: list[bytes] = []  # the data lines of the event being read
        async for chunk in resp.content.iter_chunked(65536):
            size += len(chunk)
            if size > _MAX_REPLY:
                raise SoundError("OpenAI Sound's answer is too large.", sent=True)
            if resp.content_type != "text/event-stream":
                whole.append(chunk)
                continue
            *lines, tail = (tail + chunk).split(b"\n")
            for line in lines:
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    event.append(line[5:].removeprefix(b" "))
                elif not line and event:
                    found = answer(b"\n".join(event))
                    event.clear()
                    if found is not None:
                        return found
        if tail.startswith(b"data:"):
            event.append(tail[5:].strip())
        return answer(b"\n".join(event) if event else b"".join(whole))

    @staticmethod
    def _reply(message: dict, key: str) -> Reply:
        result = message.get("result")
        if not isinstance(result, dict):
            error = message.get("error")
            error = error if isinstance(error, dict) else {}
            refused = error.get("code") in _BAD_CALL
            raise SoundError(_told(error.get("message"), refused), sent=not refused)
        content = [part for part in result.get("content") or [] if isinstance(part, dict)]
        data = result.get("structuredContent")
        reply = Reply(key, content, data if isinstance(data, dict) else {})
        if not result.get("isError"):
            return reply
        detail = (result.get("_meta") or {}).get("openai/sheep_error")
        detail = detail if isinstance(detail, dict) else {}
        category = str(detail.get("category") or reply.data.get("error_code") or "").lower()
        words = detail.get("message") or reply.text
        refused = _no_order(detail, category)
        if refused and (detail.get("upstream_status") == 429 or category in _LIMITED):
            raise _LoginRefusedError(_told(words, True), category=category)
        raise SoundError(_told(words, refused), sent=not refused, category=category)

    async def fetch(self, file: RemoteFile) -> bytes:
        """The audio behind a signed link. The link is the permission: no login goes along."""
        if not _service_link(file.url):
            raise SoundError("OpenAI Sound named an unexpected place for the audio.")
        timeout = aiohttp.ClientTimeout(total=_FETCH_SECONDS, sock_connect=_CONNECT_SECONDS)
        data = bytearray()
        try:
            async with self._get_session().get(
                file.url, timeout=timeout, allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise SoundError(f"The audio could not be fetched (HTTP {resp.status}).")
                async for chunk in resp.content.iter_chunked(1 << 18):
                    data += chunk
                    if len(data) > _MAX_AUDIO:
                        raise SoundError("The audio file is too large.")
        except (TimeoutError, aiohttp.ClientError, ValueError) as error:
            raise SoundError(
                f"The audio could not be fetched ({type(error).__name__})."
            ) from None
        return bytes(data)
