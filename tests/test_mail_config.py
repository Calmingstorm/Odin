"""Admin-only mail rotation; calls use stand-ins, never real mail servers."""

import asyncio
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.config import persistence, schema
from src.health.server import _make_web_audit_middleware
from src.tools import email_client
from src.web.api import config_admin
from tests.fakes.stdlib import patch_module

SAVE = "/api/config/email/password"
TEST = "/api/config/email/test"


@pytest.fixture
async def mail(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OLD", "fixture-existing")
    monkeypatch.setattr(schema, "_ACTIVE_CONFIG_PATH", None)
    monkeypatch.setattr(schema, "_LAUNCH_CONFIG_PATH", None)
    path = tmp_path / "config.yml"
    path.write_text("discord: {token: ''}\n# header\nemail:\n  tls_verify: false\n"
                    "  connect_timeout_seconds: 7\n"
                    "  imap: {host: 127.0.0.1, username: reading, password: '${OLD}'} # setup\n"
                    "  smtp:\n    host: 127.0.0.1\n    username: sending\n"
                    "    password: ${OLD}   # old\n# footer\n")
    cfg = schema.load_config(path)
    bot = SimpleNamespace(config=cfg, boot_config_snapshot=cfg.model_dump())
    audit = AsyncMock()

    @web.middleware
    async def identity(request, handler):
        request._api_identity = SimpleNamespace(tier=request.headers.get("tier", "admin"))
        return await handler(request)

    routes = web.RouteTableDef()
    config_admin.register_discord_config(routes, bot)
    app = web.Application(middlewares=[identity, _make_web_audit_middleware()])
    app["audit_logger"] = audit
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        yield client, bot, path, audit


@pytest.mark.parametrize("protocol", ["imap", "smtp"])
@pytest.mark.parametrize("value", [" @one #two: 'test' ", "012345", 'a"b\\c',
                                   "one\r\nnext\x85\u2028\u2029🌍", "${OLD}",
                                   r"literal\${OLD} and ${NOT_SET:-default}"])
async def test_only_password_changes_and_stays_literal(mail, protocol, value, caplog):
    client, bot, path, audit = mail
    original = path.read_text()
    before = bot.config.email
    body = {"protocol": protocol, "password": value}
    assert (await client.put("/api/config", json={"email": {protocol: body}})).status == 403
    response = await client.put(SAVE, json=body)
    assert response.status == 200
    assert await response.json() == {"configured": True}
    assert getattr(before, protocol).password == "fixture-existing"
    assert getattr(bot.config.email, protocol).password == value
    saved = path.read_text()
    assert [s for s in saved.splitlines() if "password:" not in s] == [
        s for s in original.splitlines() if "password:" not in s]
    assert "# setup" in saved and "   # old" in saved
    assert schema.load_config(path) == bot.config
    for route in ("/api/config", "/api/config/meta"):
        response = await client.get(route)
        assert response.status == 200 and value not in await response.text()
    assert value not in caplog.text and value not in repr(audit.log_web_action.call_args_list)
    persistence.patch_config_paths([(("logging", "level"), "DEBUG")])
    assert getattr(schema.load_config(path).email, protocol).password == value


@pytest.mark.parametrize("protocol,mode,expected", [
    ("imap", 0o644, 0o600), ("smtp", 0o664, 0o600), ("smtp", 0o601, 0o600),
    ("imap", 0o640, 0o640), ("smtp", 0o660, 0o660), ("imap", 0o600, 0o600),
])
async def test_mail_password_mode_at_publication(mail, monkeypatch, protocol, mode, expected):
    client, _, path, _ = mail
    path.chmod(mode)
    persistence.patch_config_paths([(("logging", "level"), "DEBUG")])
    original = path.read_bytes()
    assert path.stat().st_mode & 0o777 == mode
    published = []
    exposed = []

    def copystat(src, dst, **kwargs):
        shutil.copystat(src, dst, **kwargs)
        # The old mode must never expose the staged password, even briefly.
        parent = Path(dst).parent
        if parent == path.parent or parent.stat().st_mode & 0o077:
            exposed.append(Path(dst).stat().st_mode & 0o007)

    def replace(src, dst):
        assert Path(dst) == path and path.read_bytes() == original
        assert path.stat().st_mode & 0o777 == mode
        published.append(Path(src).stat().st_mode & 0o777)
        os.replace(src, dst)

    patch_module(monkeypatch, persistence, "shutil", copystat=copystat)
    patch_module(monkeypatch, persistence, "os", replace=replace)
    body = {"protocol": protocol, "password": "fixture-new"}
    assert (await client.put(SAVE, json=body)).status == 200
    assert published == [expected] and path.stat().st_mode & 0o777 == expected
    assert not any(exposed)
    assert getattr(schema.load_config(path).email, protocol).password == body["password"]


@pytest.mark.parametrize("protocol,port", [("smtp", 465), ("smtp", 587), ("imap", 993)])
async def test_login_uses_saved_target_and_latest_password(
    mail, monkeypatch, protocol, port, caplog,
):
    client, bot, path, audit = mail
    settings = getattr(bot.config.email, protocol)
    settings.port = port
    login = MagicMock()
    transport = MagicMock()
    if protocol == "imap":
        monkeypatch.setattr(email_client.imaplib, "IMAP4_SSL", transport)
        transport.return_value = login
    else:
        monkeypatch.setattr(email_client.smtplib, "SMTP_SSL" if port == 465 else "SMTP", transport)
        transport.return_value.__enter__.return_value = login
    original = path.read_bytes()
    body = {"protocol": protocol, "password": ""}
    assert (await client.put(SAVE, json=body)).status == 200
    assert path.read_bytes() == original
    wrong = "fixture-reflected-refusal"
    login.login.side_effect = RuntimeError(wrong)
    reply = await client.post(TEST, json={**body, "password": wrong})
    expected = {"host": settings.host, "port": port, "username": settings.username,
                "protocol": protocol, "accepted": False}
    assert await reply.json() == expected
    login.login.assert_called_once_with(settings.username, wrong)
    assert wrong not in caplog.text and wrong not in repr(audit.log_web_action.call_args_list)
    assert path.read_bytes() == original
    login.login.side_effect = None
    assert (await client.put(SAVE, json={**body, "password": "fixture-new"})).status == 200
    reply = await client.post(TEST, json=body)
    assert await reply.json() == {**expected, "accepted": True}
    login.login.assert_called_with(settings.username, "fixture-new")
    assert transport.call_args.kwargs["timeout"] == 7
    if protocol == "imap":
        assert login.logout.call_count == 2
        assert not transport.call_args.kwargs["ssl_context"].check_hostname
    elif port == 465:
        login.starttls.assert_not_called()
        assert not transport.call_args.kwargs["context"].check_hostname
    else:
        assert not login.starttls.call_args.kwargs["context"].check_hostname
    login.select.assert_not_called()
    login.uid.assert_not_called()
    login.sendmail.assert_not_called()


async def test_admin_only_and_strict_body(mail):
    client, bot, path, _ = mail
    before = path.read_bytes()
    for method, url in [(client.put, SAVE), (client.post, TEST)]:
        assert (await method(url, headers={"tier": "user"}, json={})).status == 403
        assert (await method(url, data="broken")).status == 400
        for payload in [[], {"protocol": "web"}, {"protocol": "imap", "host": "draft"},
                        {"protocol": "smtp", "password": False}]:
            assert (await method(url, json=payload)).status == 400
    assert path.read_bytes() == before


@pytest.mark.parametrize("cancelled,failed", [(False, True), (True, True), (True, False)])
async def test_failure_or_cancellation_never_echoes_or_publishes_early(mail, monkeypatch,
                                                                      cancelled, failed):
    _, bot, _, _ = mail
    secret = "fixture-not-for-errors"
    routes = web.RouteTableDef()
    config_admin.register_discord_config(routes, bot)
    handler = next(r.handler for r in routes if r.path == SAVE)
    request = SimpleNamespace(json=AsyncMock(return_value={"protocol": "smtp", "password": secret}))
    monkeypatch.setattr(config_admin, "persist_config_paths_locked", AsyncMock(
        return_value=(OSError(secret) if failed else None, cancelled)))
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await handler(request)
    else:
        response = await handler(request)
        assert response.status == 500 and secret not in response.text
    assert bot.config.email.smtp.password == ("fixture-existing" if failed else secret)


async def test_first_setup_and_no_stored_password(mail):
    client, bot, path, _ = mail
    path.write_text("discord: {token: ''}\n# keep\n")
    bot.config = schema.load_config(path)
    assert (await client.post(TEST, json={"protocol": "imap"})).status == 400
    assert (await client.put(SAVE, json={"protocol": "imap", "password": "off"})).status == 200
    assert schema.load_config(path).email.imap.password == "off"


@pytest.mark.parametrize("section", [
    "  smtp: # not set\n", "  smtp:\n    password: |- # note\n      old\n",
])
async def test_literal_survives_an_empty_section_block_and_webhook_save(mail, section):
    client, bot, path, _ = mail
    path.write_text("discord: {token: ''}\nemail:\n" + section)
    body = {"protocol": "smtp", "password": "abc${OLD}"}
    assert (await client.put(SAVE, json=body)).status == 200
    persistence.patch_webhook_targets([{"id": "first", "url": "https://fixture.invalid"}],
                                      changed_fields={"first": {"url"}}, path=path)
    assert schema.load_config(path).email.smtp.password == body["password"]
