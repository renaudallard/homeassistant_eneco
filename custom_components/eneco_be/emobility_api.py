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

"""Client for the reimbursement page of the Eneco e-mobility portal.

my.eneco-emobility.com is a single page application signing in with an Okta
org of its own, separate from the energy portal's, and calling a REST API
with the access token. Read off the portal's own scripts: see docs/API.md.
"""

import asyncio
import base64
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import hashlib
from http import HTTPStatus
import logging
import re
import secrets
from typing import Any, Final
from urllib.parse import quote

import aiohttp
from yarl import URL

from .api import (
    REQUEST_TIMEOUT,
    EnecoAuthError,
    EnecoConnectionError,
    EnecoRefusedError,
    okta_session_token,
)

_LOGGER = logging.getLogger(__name__)

OKTA_HOST: Final = "https://login.eneco-emobility.com"
ISSUER: Final = f"{OKTA_HOST}/oauth2/aus30zl81miC6ew6n417"
CLIENT_ID: Final = "0oa32et3kytG1xJmp417"
REDIRECT_URI: Final = "https://my.eneco-emobility.com/login"
API_BASE: Final = "https://connect.eneco-emobility.com/cpm/v1"
PORTAL_URL: Final = "https://my.eneco-emobility.com/edriver-portal/reimbursement"
CARDS_URL: Final = "https://my.eneco-emobility.com/edriver-portal/charge-card"

# An OAuth error code, such as login_required: nothing else from the redirect
# is ever quoted.
_ERROR_CODE_RE: Final = re.compile(r"[a-z_]{1,64}")
# A name or a time of the portal is shown as an attribute: one short line.
_MAX_TEXT: Final = 100
# More charges than a card makes in years: the rest of an answer is not read.
_MAX_SESSIONS: Final = 5000
# The changes of the reimbursement looked at: more than are ever on their way.
_MAX_CHANGES: Final = 20


@dataclass(frozen=True, slots=True)
class Evse:
    """A charge point of a charge station, and what it is doing."""

    uid: str
    # As the portal gives it, in OCPI's words: AVAILABLE, CHARGING, ...
    status: str
    last_updated: str | None
    idle_since: str | None


@dataclass(frozen=True, slots=True)
class ChargeStation:
    """A charge station whose charging the employer reimburses."""

    identifier: str
    name: str
    # Euro per kWh, VAT included, as the reimbursement page shows it.
    amount: Decimal | None
    can_update: bool
    minimum: Decimal | None
    maximum: Decimal | None
    dynamic: bool
    evses: tuple[Evse, ...] = ()


@dataclass(frozen=True, slots=True)
class ChargeCard:
    """A charge card of the login, as the portal lists its tokens."""

    identifier: str
    # Whether an employer stands behind the card. Nothing else tells a
    # company card from a private one: a charge at home carries an amount at
    # the reimbursement rate whichever card made it.
    company: bool = False
    # Since when the card exists, as far back as it can have charged.
    started: str | None = None


@dataclass(frozen=True, slots=True)
class ChargeSession:
    """One charge made with a card."""

    started: str
    stopped: str | None
    energy: Decimal | None
    # What the portal counts for it: its cost at a public charger, what is
    # reimbursed at home.
    cost: Decimal | None
    price: Decimal | None
    place: str | None
    city: str | None
    evse_uid: str | None
    # Where it was made, for the map only: no sensor shows it.
    latitude: float | None = None
    longitude: float | None = None
    # Whether it was made on direct current, at a fast charger.
    fast: bool = False


@dataclass(frozen=True, slots=True)
class Schedule:
    """A change of the reimbursement waiting for its day."""

    run_date: str
    amount: Decimal | None
    # A switch to the dynamic tariff, which has no amount.
    dynamic: bool = False


@dataclass(frozen=True, slots=True)
class TariffChange:
    """A change in the reimbursement history."""

    modified_on: str
    amount: Decimal | None
    # The amount asked for before it, which is not the one shown as current
    # while that one lags behind.
    previous: Decimal | None = None


def _amount(value: Any) -> Decimal | None:
    """Return a figure of the portal as a decimal, or None if it is none."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _text(value: Any) -> str | None:
    """Return a text of the portal cut to a line, or None if it is none."""
    if not isinstance(value, str) or not value.strip():
        return None
    return " ".join(value.split())[:_MAX_TEXT]


def _evses(entry: dict[str, Any]) -> tuple[Evse, ...]:
    """Return the charge points a product entry lists for a station."""
    listed = entry.get("evses")
    return tuple(
        Evse(
            uid=item["uid"],
            status=str(item.get("status") or ""),
            last_updated=_text(item.get("last_updated")),
            idle_since=_text(item.get("idle_since")),
        )
        for item in (listed if isinstance(listed, list) else [])
        if isinstance(item, dict) and isinstance(item.get("uid"), str) and item["uid"]
    )


def _degrees(value: Any, most: float) -> float | None:
    """Return a coordinate of the portal, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        degrees = float(value)
    except ValueError:
        return None
    return degrees if -most <= degrees <= most else None


def _session(row: dict[str, Any]) -> ChargeSession:
    """Return the charge a row of a card's sessions describes."""
    location = row.get("location")
    where = location if isinstance(location, dict) else {}
    coordinates = where.get("coordinates")
    point = coordinates if isinstance(coordinates, dict) else {}
    latitude = _degrees(point.get("latitude"), 90)
    longitude = _degrees(point.get("longitude"), 180)
    return ChargeSession(
        started=row["start_date_time"],
        stopped=_text(row.get("stop_date_time")),
        energy=_amount(row.get("total_energy")),
        cost=_amount(row.get("customer_total")),
        price=_amount(row.get("cost_per_kwh")),
        place=_text(where.get("name")),
        city=_text(where.get("city")),
        evse_uid=_text(row.get("evse_uid")),
        # Both or neither: half a place is none.
        latitude=latitude if longitude is not None else None,
        longitude=longitude if latitude is not None else None,
        fast=str(row.get("connector_power_type") or "").lower().startswith("dc"),
    )


def _station(entry: dict[str, Any]) -> ChargeStation:
    """Return the charge station a product entry describes."""
    tariff = entry.get("tariff_details")
    details = tariff if isinstance(tariff, dict) else {}
    return ChargeStation(
        identifier=str(entry["id"]),
        name=str(entry.get("name") or entry["id"]),
        amount=_amount(details.get("reimbursement_amount")),
        can_update=details.get("reimbursement_tariff_can_be_updated") is True,
        minimum=_amount(details.get("min_tariff")),
        maximum=_amount(details.get("max_tariff")),
        dynamic=details.get("is_dynamic") is True,
        evses=_evses(entry),
    )


def _answered(payload: Any, status: int) -> int:
    """Return the status of an answer, its wrapper's own when that is an error.

    Every answer carries a statusCode next to its value. One refusing
    there under an HTTP 200 would pass for a change made.
    """
    wrapped = payload.get("statusCode") if isinstance(payload, dict) else None
    if (
        isinstance(wrapped, int)
        and not isinstance(wrapped, bool)
        and status < HTTPStatus.BAD_REQUEST <= wrapped <= 599
    ):
        return wrapped
    return status


def js_time(moment: datetime) -> str:
    """Return a moment in UTC the way JavaScript prints one.

    The page sends its dates so: the run date of a change is the midnight of
    the chosen day in the browser's zone, 2026-11-30T23:00:00.000Z for
    1 December.
    """
    utc = moment.astimezone(UTC)
    return utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class EmobilityClient:
    """Read and change the reimbursement of the charge stations of a login.

    The access token lasts an hour and comes with no refresh token, so a
    call that finds it refused signs in again, once.
    """

    def __init__(
        self, session: aiohttp.ClientSession, email: str, password: str
    ) -> None:
        """Initialise the client without contacting the portal."""
        self._session = session
        self._email = email
        self._password = password
        self._token: str | None = None
        self._login_lock = asyncio.Lock()
        # Why Okta refused the credentials, once it has: every try with them
        # counts toward locking the account.
        self._refused: str | None = None

    @property
    def refused(self) -> bool:
        """Return whether Okta refused the credentials, so only new ones help."""
        return self._refused is not None

    def _check_session(self) -> None:
        """Raise a portal error for a session closed by unloading the entry."""
        if self._session.closed:
            raise EnecoConnectionError("the session was closed by a reload")

    async def async_login(self) -> None:
        """Sign in and obtain an access token."""
        async with self._login_lock:
            await self._async_login_locked()

    async def _async_renew_token(self, stale: str | None) -> None:
        """Sign in again, unless another call already replaced ``stale``."""
        async with self._login_lock:
            if self._token is not None and self._token != stale:
                return
            self._token = None
            await self._async_login_locked()

    async def _async_login_locked(self) -> None:
        """Run the sign in chain; the caller holds the lock."""
        if self._refused is not None:
            raise EnecoAuthError(self._refused)
        self._check_session()
        try:
            session_token = await okta_session_token(
                self._session, OKTA_HOST, self._email, self._password
            )
        except EnecoRefusedError as err:
            self._refused = str(err)
            raise
        verifier = secrets.token_urlsafe(48)
        code = await self._async_authorize(session_token, verifier)
        self._token = await self._async_redeem_code(code, verifier)

    async def _async_authorize(self, session_token: str, verifier: str) -> str:
        """Trade the session token for an authorization code.

        Okta answers with a redirect to the portal carrying the code, which
        is read here and not followed. The URL is never quoted in an error:
        the session token and the code are in it.
        """
        state = secrets.token_urlsafe(16)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        params = {
            "client_id": CLIENT_ID,
            "response_type": "code",
            "response_mode": "query",
            "scope": "openid profile",
            "redirect_uri": REDIRECT_URI,
            "state": state,
            "nonce": secrets.token_urlsafe(16),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "sessionToken": session_token,
            "prompt": "none",
        }
        try:
            self._check_session()
            async with self._session.get(
                f"{ISSUER}/v1/authorize",
                params=params,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                status = response.status
                location = response.headers.get("Location", "")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EnecoConnectionError(
                f"could not complete the sign in: {type(err).__name__}"
            ) from None
        if status != HTTPStatus.FOUND:
            raise EnecoAuthError(f"Okta did not authorize the sign in (HTTP {status})")
        try:
            target = URL(location)
            where = str(target.with_query(None).with_fragment(None))
        except ValueError:
            # yarl refuses a host or a port it cannot read.
            raise EnecoAuthError("Okta redirected somewhere unexpected") from None
        if where != REDIRECT_URI:
            raise EnecoAuthError("Okta redirected somewhere unexpected")
        if target.query.get("state") != state:
            raise EnecoAuthError("Okta answered for another sign in")
        if error := target.query.get("error"):
            reason = error if _ERROR_CODE_RE.fullmatch(error) else "unknown"
            raise EnecoAuthError(f"Okta did not authorize the sign in ({reason})")
        code = target.query.get("code")
        if not code:
            raise EnecoAuthError("Okta returned no authorization code")
        return code

    async def _async_redeem_code(self, code: str, verifier: str) -> str:
        """Exchange the authorization code for an access token."""
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        }
        try:
            self._check_session()
            # Not followed: a 307 or 308 would hand the code and its verifier
            # to whatever host it names.
            async with self._session.post(
                f"{ISSUER}/v1/token",
                data=form,
                headers={"Accept": "application/json"},
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                status = response.status
                payload = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EnecoConnectionError(
                f"could not complete the sign in: {type(err).__name__}"
            ) from None
        except (ValueError, RecursionError):  # fmt: skip
            raise EnecoConnectionError("Okta did not answer with JSON") from None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if status != HTTPStatus.OK or not isinstance(token, str) or not token:
            raise EnecoAuthError(f"Okta issued no access token (HTTP {status})")
        return token

    async def async_get_stations(self) -> list[ChargeStation]:
        """Return the charge stations of the login."""
        return (await self.async_get_products())[0]

    async def async_get_products(self) -> tuple[list[ChargeStation], list[ChargeCard]]:
        """Return the charge stations and the charge cards of the login."""
        data = await self._async_api(
            "POST", "/products/get-products/", "products", {"identityType": "contact"}
        )
        stations = data.get("chargeStations") if isinstance(data, dict) else None
        if not isinstance(stations, list):
            raise EnecoConnectionError("the portal listed no charge stations")
        tokens = data.get("tokens")
        return (
            [
                _station(entry)
                for entry in stations
                if isinstance(entry, dict) and entry.get("id")
            ],
            [
                ChargeCard(
                    identifier=entry["id"],
                    company=_text(entry.get("edriverEmployer")) is not None,
                    started=_text(entry.get("startDate")),
                )
                for entry in (tokens if isinstance(tokens, list) else [])
                if isinstance(entry, dict)
                and isinstance(entry.get("id"), str)
                and entry["id"]
            ],
        )

    async def async_get_sessions(
        self, card: str, start: datetime, end: datetime
    ) -> list[ChargeSession]:
        """Return the charges made with a card between two local times, oldest first.

        The page asks with times in the browser's zone, with no zone given.
        Charges come as they are billed, so one can show hours or days late.
        """
        payload = await self._async_api(
            "POST",
            "/chargesessionsoverview/evcoid/search",
            "charges of a card",
            {
                "startDate": start.strftime("%Y-%m-%dT%H:%M:%S"),
                "endDate": end.strftime("%Y-%m-%dT%H:%M:%S"),
                "evcoId": card,
                "useNewCalc": True,
            },
            raw=True,
        )
        # This one answers {"data": {"data": [...], "error": [...]}}.
        outer = payload.get("data") if isinstance(payload, dict) else None
        rows = outer.get("data") if isinstance(outer, dict) else None
        if not isinstance(rows, list):
            raise EnecoConnectionError("the e-mobility portal sent no charges")
        # ISO times in UTC, all written alike, so they sort as text.
        return sorted(
            (
                _session(row)
                for row in rows[:_MAX_SESSIONS]
                if isinstance(row, dict) and isinstance(row.get("start_date_time"), str)
            ),
            key=lambda session: session.started,
        )

    async def async_get_last_stop(
        self, evse: str, start: datetime, end: datetime
    ) -> str | None:
        """Return when the newest charge at a charge point ended, if any did.

        Whatever card made it. A charge still going has no end to list.
        """
        payload = await self._async_api(
            "POST",
            "/cdrs/evse/search",
            "charges at the station",
            {"StartDate": js_time(start), "EndDate": js_time(end), "EvseUid": evse},
            raw=True,
        )
        # This one answers {"data": [...]}.
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise EnecoConnectionError("the e-mobility portal sent no charges")
        # ISO times in UTC, all written alike, so they sort as text.
        stops = [
            row["stop_date_time"]
            for row in rows[:_MAX_SESSIONS]
            if isinstance(row, dict) and isinstance(row.get("stop_date_time"), str)
        ]
        return _text(max(stops, default=None))

    async def async_get_schedule(self, station: str) -> Schedule | None:
        """Return the change of the reimbursement waiting for its day, if any.

        The portal answers with every field null when none is waiting.
        """
        data = await self._async_api(
            "GET",
            f"/actionschedulers/reimbursement/{quote(station, safe='')}",
            "schedule",
            missing_ok=True,
        )
        if not isinstance(data, dict) or not data.get("run_date"):
            return None
        return Schedule(
            run_date=str(data["run_date"]),
            amount=_amount(data.get("reimbursement_amount")),
            dynamic=data.get("set_dynamic") is True,
        )

    async def async_get_changes(self, station: str) -> list[TariffChange]:
        """Return the newest changes in the reimbursement history, oldest first.

        A change is in the history seconds after it was asked for, while the
        amount shown as current only follows hours later.
        """
        path = "/chargestation/reimbursementtariffaudithistory/"
        data = await self._async_api("GET", path + quote(station, safe=""), "history")
        listed = data.get("data") if isinstance(data, dict) else None
        rows = listed if isinstance(listed, list) else []
        # ISO times in UTC, all written alike, so they sort as text.
        changes = [
            TariffChange(
                modified_on=row["modified_on"],
                amount=_amount(row.get("new_reimbursement_tariff")),
                previous=_amount(row.get("old_reimbursement_tariff")),
            )
            for row in rows
            if isinstance(row, dict) and isinstance(row.get("modified_on"), str)
        ]
        changes.sort(key=lambda change: change.modified_on)
        return changes[-_MAX_CHANGES:]

    async def async_set_amount(
        self, station: str, amount: Decimal, day: datetime, *, replace: bool
    ) -> None:
        """Ask for a new reimbursement from a day on, as the page does.

        A change already waiting is replaced with a PATCH, which is what the
        page does too rather than post a second one. It changes what the
        employer pays back, so only the reimbursement logic sends it.
        """
        body = {
            "reimbursement_amount": float(amount),
            "run_date": js_time(day),
            "set_dynamic": False,
        }
        if replace:
            await self._async_api(
                "PATCH",
                f"/actionschedulers/reimbursement/{quote(station, safe='')}",
                "schedule change",
                body,
            )
            return
        await self._async_api(
            "POST",
            "/actionschedulers/reimbursement",
            "schedule",
            {"charge_station_id": station, **body},
        )

    async def _async_api(
        self,
        method: str,
        path: str,
        what: str,
        body: dict[str, Any] | None = None,
        *,
        missing_ok: bool = False,
        raw: bool = False,
    ) -> Any:
        """Call the API, signing in again once if the token is refused.

        ``what`` names the call in errors and logs, which never carry the
        path: it holds the charge station id. ``raw`` hands the answer back
        as it came, for the calls that do not wrap it in a value.
        """
        if self._token is None:
            await self._async_renew_token(None)
        token = self._token
        payload, status = await self._async_api_once(method, path, what, body)
        if status == HTTPStatus.UNAUTHORIZED:
            _LOGGER.debug("Token refused reading %s, signing in again", what)
            await self._async_renew_token(token)
            payload, status = await self._async_api_once(method, path, what, body)
        if status == HTTPStatus.UNAUTHORIZED:
            raise EnecoAuthError("the e-mobility portal refused the access token")
        if status == HTTPStatus.NOT_FOUND and missing_ok:
            return None
        if status >= HTTPStatus.BAD_REQUEST:
            raise EnecoConnectionError(
                f"the e-mobility portal returned HTTP {status} for the {what}"
            )
        if raw:
            return payload
        value = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(value, dict):
            if method != "GET" and status < HTTPStatus.MULTIPLE_CHOICES:
                return None
            raise EnecoConnectionError(f"the e-mobility portal sent no {what}")
        return value.get("data")

    async def _async_api_once(
        self, method: str, path: str, what: str, body: dict[str, Any] | None
    ) -> tuple[Any, int]:
        """Perform a single call and return its body and status."""
        try:
            self._check_session()
            async with self._session.request(
                method,
                f"{API_BASE}{path}",
                json=body,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            ) as response:
                status = response.status
                if status == HTTPStatus.NO_CONTENT:
                    return None, status
                try:
                    payload = await response.json(content_type=None)
                    return payload, _answered(payload, status)
                except (ValueError, RecursionError):  # fmt: skip
                    if status < HTTPStatus.BAD_REQUEST:
                        raise
                    return None, status
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("%s of the %s failed: %s", method, what, type(err).__name__)
            raise EnecoConnectionError(
                f"could not reach the e-mobility portal: {type(err).__name__}"
            ) from None
        except (ValueError, RecursionError):  # fmt: skip
            raise EnecoConnectionError(
                f"the e-mobility portal sent no JSON for the {what}"
            ) from None
