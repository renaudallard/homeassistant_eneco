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

"""The e-mobility portal as the tests mock it, and the entries that read it."""

import asyncio
from datetime import datetime, timedelta
import re
from typing import Any
from zoneinfo import ZoneInfo

from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.eneco_be.emobility_api import (
    API_BASE,
    ISSUER,
    OKTA_HOST,
    REDIRECT_URI,
)
from homeassistant.core import HomeAssistant

STATION = "ENE0000001"
EVSE = "BE-ENE-E0000001-1"
PRICE = "sensor.eneco_current_price"
BUTTON = "button.eneco_charge_station_request_reimbursement"
REIMBURSEMENT = "sensor.eneco_charge_station_reimbursement"
LAST_REQUEST = "sensor.eneco_charge_station_last_reimbursement_request"
# Midnight of 21 August 2026 in Brussels, as the portal's page sends it.
TODAY_RUN_DATE = "2026-08-20T22:00:00.000Z"


class Portal:
    """The e-mobility portal as the mocks answer for it."""

    def __init__(self) -> None:
        """Start with a station reimbursed at 0.44 and nothing waiting."""
        self.amount = 0.44
        self.minimum = 0.10
        self.maximum = 0.99
        self.can_update = True
        self.dynamic = False
        self.schedule: dict[str, Any] = {
            "run_date": None,
            "reimbursement_amount": None,
            "set_dynamic": None,
            "procurement_fee": None,
        }
        self.history: list[dict[str, Any]] = [
            {
                "modified_on": "2026-07-01T07:00:00.000Z",
                "old_reimbursement_tariff": 0.42,
                "new_reimbursement_tariff": 0.44,
            }
        ]
        self.posted: list[dict[str, Any]] = []
        self.patched: list[dict[str, Any]] = []
        self.sign_ins = 0
        # The change just asked for. As the portal does within seconds: it
        # is listed as waiting at the first read of the waiting change, and
        # at the one after is no longer, and in the history.
        self.running: dict[str, Any] | None = None
        self.shown_waiting = False
        # The charge points of the station, and the charges of each card.
        self.evses: list[dict[str, Any]] = [
            {
                "uid": EVSE,
                "status": "CHARGING",
                "last_updated": "2026-08-21T15:49:05Z",
                "idle_since": "2026-08-21T18:34:45Z",
                "connectors": [{"id": 1, "standard": "IEC_62196_T2"}],
            }
        ]
        self.cards: dict[str, list[dict[str, Any]]] = {}
        # The cards an employer stands behind.
        self.company_cards: set[str] = set()
        # Since when the cards exist, and before which end no search for
        # charges is answered, while one is set.
        self.cards_began: str | None = "2023-07-19T22:00:00Z"
        self.no_search_ending_before: str | None = None
        self.searches: list[dict[str, Any]] = []
        # Whether the stations cannot be listed at all.
        self.down = False
        # The status a search for charges is answered with, while not 200.
        self.search_status = 200
        # The charges made at the station, whatever the card, and what was
        # asked of them.
        self.station_charges: list[dict[str, Any]] = []
        self.station_searches: list[dict[str, Any]] = []
        self.station_search_status = 200
        # The status a change request is answered with, while not 200.
        self.post_status = 200
        # Whether the stations stop being listed once a request was made.
        self.reads_fail_after_request = False
        # Change requests received, whatever they were answered.
        self.post_attempts = 0
        # Whether every answer takes a turn of the loop, as a real one does.
        self.slow = False
        # Whether the password stopped being taken, and the token with it.
        self.locked_out = False

    def register(self, mocker: AiohttpClientMocker) -> None:
        """Register every call the integration makes."""

        async def authn(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
            self.sign_ins += 1
            if self.locked_out:
                return AiohttpClientMockResponse(
                    method, url, status=401, json={"errorSummary": "no"}
                )
            return AiohttpClientMockResponse(
                method, url, json={"status": "SUCCESS", "sessionToken": "one-shot"}
            )

        async def authorize(
            method: str, url: URL, data: Any
        ) -> AiohttpClientMockResponse:
            state = url.query["state"]
            return AiohttpClientMockResponse(
                method,
                url,
                status=302,
                headers={"Location": f"{REDIRECT_URI}?code=c0de&state={state}"},
            )

        async def products(
            method: str, url: URL, data: Any
        ) -> AiohttpClientMockResponse:
            if self.reads_fail_after_request and self.posted:
                return AiohttpClientMockResponse(method, url, status=500)
            if self.locked_out:
                return AiohttpClientMockResponse(method, url, status=401)
            if self.down:
                return AiohttpClientMockResponse(method, url, status=503)
            if self.slow:
                await asyncio.sleep(0)
            station = {
                "id": STATION,
                "name": "Home",
                "tariff_details": {
                    "reimbursement_tariff": f"RP{round(self.amount * 100):03d}",
                    "reimbursement_tariff_can_be_updated": self.can_update,
                    "reimbursement_amount": self.amount,
                    "max_tariff": self.maximum,
                    "min_tariff": self.minimum,
                    "segment_code": "RP",
                    "is_dynamic": self.dynamic,
                },
                "evses": self.evses,
            }
            return AiohttpClientMockResponse(
                method,
                url,
                json={
                    "value": {
                        "data": {
                            "chargeStations": [station],
                            "tokens": [
                                {
                                    "id": card,
                                    "name": "Token",
                                    "startDate": self.cards_began,
                                    "edriverEmployer": "Acme Belgium"
                                    if card in self.company_cards
                                    else None,
                                }
                                for card in self.cards
                            ],
                        }
                    }
                },
            )

        async def schedule(
            method: str, url: URL, data: Any
        ) -> AiohttpClientMockResponse:
            waiting = self.schedule
            if self.running is not None and not self.shown_waiting:
                self.shown_waiting = True
                waiting = {
                    "run_date": self.running["run_date"],
                    "reimbursement_amount": self.running["reimbursement_amount"],
                    "set_dynamic": False,
                    "procurement_fee": None,
                }
            elif self.running is not None:
                # Its old amount is the one asked for before it, not the one shown.
                self.history.append(
                    {
                        "modified_on": f"2026-08-21T19:00:{len(self.posted):02d}.000Z",
                        "old_reimbursement_tariff": max(
                            self.history, key=lambda row: row["modified_on"]
                        )["new_reimbursement_tariff"]
                        if self.history
                        else self.amount,
                        "new_reimbursement_tariff": self.running[
                            "reimbursement_amount"
                        ],
                    }
                )
                self.running = None
            return AiohttpClientMockResponse(
                method, url, json={"value": {"data": waiting}}
            )

        async def history(
            method: str, url: URL, data: Any
        ) -> AiohttpClientMockResponse:
            return AiohttpClientMockResponse(
                method, url, json={"value": {"data": {"data": self.history}}}
            )

        async def post(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
            self.post_attempts += 1
            if self.slow:
                await asyncio.sleep(0)
            if self.post_status != 200:
                return AiohttpClientMockResponse(
                    method, url, status=self.post_status, text="<html>down</html>"
                )
            self.posted.append(data)
            self.running = data
            self.shown_waiting = False
            return AiohttpClientMockResponse(method, url, json={"value": {"data": {}}})

        async def patch(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
            self.patched.append(data)
            return AiohttpClientMockResponse(method, url, json={"value": {"data": {}}})

        async def search(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
            self.searches.append(data)
            if self.search_status != 200:
                return AiohttpClientMockResponse(method, url, status=self.search_status)
            # As the portal does: no search over more than a year.
            asked = datetime.fromisoformat(data["endDate"]) - datetime.fromisoformat(
                data["startDate"]
            )
            if asked > timedelta(days=365):
                return AiohttpClientMockResponse(
                    method, url, status=400, json={"errors": [], "hasErrors": True}
                )
            if (
                self.no_search_ending_before is not None
                and data["endDate"] < self.no_search_ending_before
            ):
                return AiohttpClientMockResponse(method, url, status=503)
            # The times asked are Brussels ones, those of the charges UTC.
            zone = ZoneInfo("Europe/Brussels")
            since, until = (
                datetime.fromisoformat(data[key]).replace(tzinfo=zone)
                for key in ("startDate", "endDate")
            )
            rows = [
                row
                for row in self.cards.get(data["evcoId"], [])
                if since <= datetime.fromisoformat(row["start_date_time"]) <= until
            ]
            return AiohttpClientMockResponse(
                method, url, json={"data": {"data": rows, "error": []}}
            )

        async def station_search(
            method: str, url: URL, data: Any
        ) -> AiohttpClientMockResponse:
            self.station_searches.append(data)
            if self.station_search_status != 200:
                return AiohttpClientMockResponse(
                    method, url, status=self.station_search_status
                )
            return AiohttpClientMockResponse(
                method, url, json={"data": self.station_charges}
            )

        mocker.post(f"{API_BASE}/cdrs/evse/search", side_effect=station_search)
        mocker.post(
            f"{API_BASE}/chargesessionsoverview/evcoid/search", side_effect=search
        )
        mocker.post(f"{OKTA_HOST}/api/v1/authn", side_effect=authn)
        mocker.get(
            re.compile(rf"{re.escape(ISSUER)}/v1/authorize.*"), side_effect=authorize
        )
        mocker.post(
            f"{ISSUER}/v1/token",
            json={"access_token": "bearer", "token_type": "Bearer", "expires_in": 3600},
        )
        mocker.post(f"{API_BASE}/products/get-products/", side_effect=products)
        mocker.get(
            f"{API_BASE}/actionschedulers/reimbursement/{STATION}", side_effect=schedule
        )
        mocker.patch(
            f"{API_BASE}/actionschedulers/reimbursement/{STATION}", side_effect=patch
        )
        mocker.get(
            f"{API_BASE}/chargestation/reimbursementtariffaudithistory/{STATION}",
            side_effect=history,
        )
        mocker.post(f"{API_BASE}/actionschedulers/reimbursement", side_effect=post)


def set_price(
    hass: HomeAssistant, price: str = "0.515982", month: str | None = "august 2026"
) -> None:
    """Set the price sensor the way Belgian Electricity Prices does."""
    attributes: dict[str, Any] = {"unit_of_measurement": "EUR/kWh"}
    if month is not None:
        attributes |= {"snapshot_publication": month, "snapshot_stale": False}
    hass.states.async_set(PRICE, price, attributes)


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add the entry and set it up."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def request(amount: float) -> dict[str, Any]:
    """Return the body the page posts for a reimbursement from today."""
    return {
        "charge_station_id": STATION,
        "reimbursement_amount": amount,
        "run_date": TODAY_RUN_DATE,
        "set_dynamic": False,
    }
