# Copyright (c) 2026 Renaud Allard <renaud@allard.it>
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""Tests that secrets posted to Okta never follow a redirect to another host."""

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
import pytest

from custom_components.eneco_be import emobility_api
from custom_components.eneco_be.api import (
    EnecoAuthError,
    EnecoConnectionError,
    EnecoRefusedError,
    okta_session_token,
)
from custom_components.eneco_be.emobility_api import EmobilityClient


async def _servers(path: str, seen: list[str]) -> tuple[TestServer, TestServer]:
    """Return an Okta answering 307 to another host that keeps what it is sent."""

    async def elsewhere(request: web.Request) -> web.Response:
        seen.append(await request.text())
        return web.json_response(
            {"status": "SUCCESS", "sessionToken": "x", "access_token": "taken"}
        )

    other = web.Application()
    other.router.add_route("*", "/{tail:.*}", elsewhere)
    away = TestServer(other, host="127.0.0.1")
    await away.start_server()

    async def okta(request: web.Request) -> web.Response:
        raise web.HTTPTemporaryRedirect(str(away.make_url(path)))

    app = web.Application()
    app.router.add_post(path, okta)
    issuer = TestServer(app, host="127.0.0.1")
    await issuer.start_server()
    return issuer, away


async def test_the_password_is_not_posted_elsewhere(socket_enabled: None) -> None:
    """A redirect is a portal fault, not a refusal of the password."""
    seen: list[str] = []
    okta, away = await _servers("/api/v1/authn", seen)
    try:
        async with ClientSession() as session:
            with pytest.raises(EnecoConnectionError, match="HTTP 307") as raised:
                await okta_session_token(
                    session, str(okta.make_url("")).rstrip("/"), "me@x.be", "secret"
                )
    finally:
        await okta.close()
        await away.close()
    assert not isinstance(raised.value, EnecoRefusedError)
    assert seen == []


async def test_the_code_is_not_redeemed_elsewhere(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """The code and its verifier would get a token for the login anywhere."""
    seen: list[str] = []
    okta, away = await _servers("/v1/token", seen)
    monkeypatch.setattr(emobility_api, "ISSUER", str(okta.make_url("")).rstrip("/"))
    try:
        async with ClientSession() as session:
            client = EmobilityClient(session, "me@x.be", "secret")
            with pytest.raises((EnecoAuthError, EnecoConnectionError)):
                await client._async_redeem_code("the-code", "the-verifier")  # noqa: SLF001
    finally:
        await okta.close()
        await away.close()
    assert not client.refused
    assert seen == []
