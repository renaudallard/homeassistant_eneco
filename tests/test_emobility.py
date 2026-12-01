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

"""Tests for the reimbursement of an e-mobility charge station."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from decimal import Decimal
import re
from typing import Any

from aiohttp import ClientSession
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.eneco_be.api import EnecoAuthError, EnecoConnectionError
from custom_components.eneco_be.const import (
    CONF_AUTO_REIMBURSE,
    CONF_KIND,
    CONF_PRICE_ENTITY,
    CONF_STATION,
    DOMAIN,
    KIND_EMOBILITY,
)
from custom_components.eneco_be.diagnostics import async_get_config_entry_diagnostics
from custom_components.eneco_be.emobility_api import (
    API_BASE,
    ISSUER,
    OKTA_HOST,
    REDIRECT_URI,
    EmobilityClient,
)
from custom_components.eneco_be.migrate import VERSION
from custom_components.eneco_be.reimbursement import label_month, propose
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import EMAIL, PASSWORD, legacy_entry
from .test_init import state_of

STATION = "ENE0000001"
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
            }
            return AiohttpClientMockResponse(
                method,
                url,
                json={"value": {"data": {"chargeStations": [station], "tokens": []}}},
            )

        async def schedule(
            method: str, url: URL, data: Any
        ) -> AiohttpClientMockResponse:
            return AiohttpClientMockResponse(
                method, url, json={"value": {"data": self.schedule}}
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
            # A change for today goes to the history at once, and only later
            # to the station's current amount.
            self.history.append(
                {
                    "modified_on": "2026-08-21T19:00:00.000Z",
                    "old_reimbursement_tariff": self.amount,
                    "new_reimbursement_tariff": data["reimbursement_amount"],
                }
            )
            return AiohttpClientMockResponse(method, url, json={"value": {"data": {}}})

        async def patch(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
            self.patched.append(data)
            return AiohttpClientMockResponse(method, url, json={"value": {"data": {}}})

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


@pytest.fixture
def portal(aioclient_mock: AiohttpClientMocker) -> Portal:
    """Return the mocked e-mobility portal."""
    mocked = Portal()
    mocked.register(aioclient_mock)
    return mocked


@pytest.fixture(autouse=True)
async def _brussels(hass: HomeAssistant) -> None:
    """Run in the zone the portal's page computes its run dates in."""
    await hass.config.async_set_time_zone("Europe/Brussels")


def set_price(
    hass: HomeAssistant, price: str = "0.515982", month: str | None = "august 2026"
) -> None:
    """Set the price sensor the way Belgian Electricity Prices does."""
    attributes: dict[str, Any] = {"unit_of_measurement": "EUR/kWh"}
    if month is not None:
        attributes |= {"snapshot_publication": month, "snapshot_stale": False}
    hass.states.async_set(PRICE, price, attributes)


def emobility_entry(**options: Any) -> MockConfigEntry:
    """Return an e-mobility entry following the price sensor."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=VERSION,
        unique_id=f"{KIND_EMOBILITY}_{STATION}",
        title="eMobility s•••@e•••.com",
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            CONF_KIND: KIND_EMOBILITY,
            CONF_STATION: STATION,
        },
        options={CONF_PRICE_ENTITY: PRICE, CONF_AUTO_REIMBURSE: True, **options},
    )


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


@pytest.mark.parametrize(
    ("label", "month"),
    [
        ("december 2026", (2026, 12)),
        ("Décembre 2026", (2026, 12)),
        ("Tarifs   dezember 2026 (BE)", (2026, 12)),
        ("août 2026", (2026, 8)),
        ("12/2026", (2026, 12)),
        ("2026-12", None),
        ("", None),
        ("card of 2026", None),
    ],
)
def test_the_month_of_a_card_label(label: str, month: tuple[int, int] | None) -> None:
    """Card labels name their month in the card's own language."""
    assert label_month(label) == month


@pytest.mark.parametrize(
    ("price", "attributes", "amount"),
    [
        ("0.515982", {"snapshot_publication": "august 2026"}, Decimal("0.52")),
        ("0.512", {}, Decimal("0.52")),
        ("0.51", {}, Decimal("0.51")),
        ("0.434382", {"snapshot_publication": "Août 2026"}, Decimal("0.44")),
        ("0.515982", {"snapshot_publication": "july 2026"}, None),
        ("0.515982", {"snapshot_publication": "august 2025"}, None),
        # Labels naming no month that can be read are no reason to wait.
        ("0.515982", {"snapshot_publication": "Q3 2026"}, Decimal("0.52")),
        ("0.515982", {"snapshot_publication": ""}, Decimal("0.52")),
        ("0.515982", {"snapshot_publication": "Custom formula"}, Decimal("0.52")),
        ("0.515982", {"snapshot_publication": "2026-08"}, Decimal("0.52")),
        ("0.515982", {"snapshot_publication": "2026-07"}, Decimal("0.52")),
        ("0.515982", {"snapshot_stale": True}, None),
        ("unavailable", {}, None),
        # Cents, or per MWh, would be asked for as they stand.
        ("51.5982", {"unit_of_measurement": "c€/kWh"}, None),
        ("515.982", {"unit_of_measurement": "EUR/MWh"}, None),
        ("0.515982", {"unit_of_measurement": None}, None),
        ("nan", {}, None),
        ("-0.1", {}, None),
        ("cheap", {}, None),
    ],
)
async def test_the_price_rounded_up_once_it_is_this_months(
    hass: HomeAssistant, price: str, attributes: dict[str, Any], amount: Any
) -> None:
    """0.512 asks for 0.52, and only a price for this month is asked for."""
    hass.states.async_set(PRICE, price, {"unit_of_measurement": "EUR/kWh"} | attributes)
    proposal = propose(hass, PRICE, dt_util.now())
    assert proposal.amount == amount
    assert (proposal.reason is None) == (amount is not None)


@pytest.mark.parametrize(
    ("label", "ready"),
    [
        (None, False),
        ("", False),
        ("Q3 2026", False),
        # Ecopower dates its card by the month before: not this month's yet.
        ("2026-08", False),
        ("2026-09", True),
        ("september 2026", True),
        ("august 2026", False),
    ],
)
async def test_what_is_trusted_in_the_night_of_the_first(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, label: str | None, ready: bool
) -> None:
    """Before 06:00 on the 1st only a label naming this month is taken."""
    freezer.move_to("2026-09-01T01:00:00+00:00")
    attributes = {"unit_of_measurement": "€/kWh"}
    if label is not None:
        attributes["snapshot_publication"] = label
    hass.states.async_set(PRICE, "0.515982", attributes)
    assert (propose(hass, PRICE, dt_util.now()).amount is not None) is ready

    freezer.move_to("2026-09-01T04:00:00+00:00")
    assert (propose(hass, PRICE, dt_util.now()).amount is not None) is (
        label != "august 2026"
    )


async def test_the_price_is_asked_for_and_a_correction_followed(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """From today, rounded up; a corrected price follows, one request a day."""
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert portal.posted == [request(0.52)]
    assert state_of(hass, REIMBURSEMENT).state == "0.44"
    attributes = state_of(hass, REIMBURSEMENT).attributes
    assert attributes["last_change_amount"] == 0.52
    assert (
        state_of(hass, "sensor.eneco_charge_station_proposed_reimbursement").state
        == "0.52"
    )
    last = state_of(hass, LAST_REQUEST)
    assert last.attributes["amount"] == "0.52"

    # Nothing more that day: not on a read, a restart or a corrected price.
    await entry.runtime_data.async_refresh()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    set_price(hass, "0.529")
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    assert len(portal.posted) == 1

    # The day after, the portal took the change in, and the correction goes.
    portal.amount = 0.52
    freezer.move_to("2026-08-22T19:00:00+00:00")
    set_price(hass, "0.5291")
    await hass.async_block_till_done()
    assert [body["reimbursement_amount"] for body in portal.posted] == [0.52, 0.53]
    assert portal.posted[1]["run_date"] == "2026-08-21T22:00:00.000Z"


def portal_reads(mocker: AiohttpClientMocker) -> int:
    """Return how often the charge stations were read off the portal."""
    return sum(1 for _, url, _, _ in mocker.mock_calls if "get-products" in str(url))


async def test_a_price_the_portal_has_is_not_looked_up_again(
    hass: HomeAssistant, portal: Portal, aioclient_mock: AiohttpClientMocker
) -> None:
    """The price sensor writes its state every hour; the portal is left alone."""
    portal.amount = 0.52
    set_price(hass)
    await setup(hass, emobility_entry())
    reads = portal_reads(aioclient_mock)

    for age in range(5):
        hass.states.async_set(
            PRICE,
            "0.515982",
            {
                "unit_of_measurement": "EUR/kWh",
                "snapshot_publication": "august 2026",
                "age": age,
            },
        )
        await hass.async_block_till_done()

    assert portal_reads(aioclient_mock) == reads
    assert portal.posted == []


async def test_a_price_arriving_late_is_followed(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """On the 1st the sensor still held August's price; September's came after."""
    freezer.move_to("2026-09-01T04:30:00+00:00")
    set_price(hass, "0.434382", None)
    await setup(hass, emobility_entry())
    assert portal.posted == []

    freezer.move_to("2026-09-02T08:00:00+00:00")
    set_price(hass, "0.515982", None)
    await hass.async_block_till_done()
    assert [body["reimbursement_amount"] for body in portal.posted] == [0.52]


@pytest.mark.parametrize("where", ["current", "waiting", "history"])
async def test_nothing_is_asked_for_that_the_portal_has(
    hass: HomeAssistant, portal: Portal, where: str
) -> None:
    """A change made by hand this morning shows only in the history."""
    if where == "current":
        portal.amount = 0.52
    elif where == "waiting":
        portal.schedule = {
            "run_date": "2026-08-22T22:00:00.000Z",
            "reimbursement_amount": 0.52,
        }
    else:
        portal.history.append(
            {
                "modified_on": "2026-08-21T07:55:03.872Z",
                "old_reimbursement_tariff": 0.44,
                "new_reimbursement_tariff": 0.52,
            }
        )
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)

    assert portal.posted == []
    assert portal.patched == []
    assert entry.runtime_data.handled == {}


@pytest.mark.parametrize("where", ["waiting", "processing"])
async def test_the_price_is_asked_for_when_the_portal_is_leaving_it(
    hass: HomeAssistant, portal: Portal, where: str
) -> None:
    """At 0.52 now, but another amount is on its way: 0.52 is asked for again."""
    portal.amount = 0.52
    if where == "waiting":
        portal.schedule = {
            "run_date": "2026-08-25T22:00:00.000Z",
            "reimbursement_amount": 0.60,
        }
    else:
        portal.history.append(
            {
                "modified_on": "2026-08-21T18:00:00.000Z",
                "old_reimbursement_tariff": 0.52,
                "new_reimbursement_tariff": 0.60,
            }
        )
    set_price(hass)
    await setup(hass, emobility_entry())

    sent = portal.patched if where == "waiting" else portal.posted
    assert [body["reimbursement_amount"] for body in sent] == [0.52]


async def test_an_old_history_entry_is_no_change_on_its_way(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The newest entry does not leave from the current amount: it is done."""
    portal.amount = 0.48
    portal.history.append(
        {
            "modified_on": "2026-08-01T07:00:00.000Z",
            "old_reimbursement_tariff": 0.44,
            "new_reimbursement_tariff": 0.52,
        }
    )
    set_price(hass)
    await setup(hass, emobility_entry())

    assert [body["reimbursement_amount"] for body in portal.posted] == [0.52]


async def test_a_change_waiting_is_replaced(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The page patches a waiting change: a second post is refused."""
    portal.schedule = {
        "run_date": "2026-08-22T22:00:00.000Z",
        "reimbursement_amount": 0.50,
    }
    set_price(hass)
    await setup(hass, emobility_entry())

    assert portal.posted == []
    assert portal.patched == [
        {"reimbursement_amount": 0.52, "run_date": TODAY_RUN_DATE, "set_dynamic": False}
    ]


async def test_the_month_price_is_waited_for(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Last month's card is not asked for; the new one is as it comes."""
    set_price(hass, "0.434382", "july 2026")
    await setup(hass, emobility_entry())
    assert portal.posted == []
    assert (
        state_of(hass, "sensor.eneco_charge_station_proposed_reimbursement").state
        == "unknown"
    )

    set_price(hass, "0.515982", "august 2026")
    await hass.async_block_till_done()
    assert portal.posted == [request(0.52)]


async def test_not_before_six_on_the_first(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """A sensor naming no month can still hold the last one's at night."""
    freezer.move_to("2026-09-01T01:00:00+00:00")
    set_price(hass, month=None)
    entry = emobility_entry()
    await setup(hass, entry)
    assert portal.posted == []

    # At 06:00 it is taken, with no price moving and no read due.
    freezer.move_to("2026-09-01T04:00:01+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [body["reimbursement_amount"] for body in portal.posted] == [0.52]
    assert portal.posted[0]["run_date"] == "2026-08-31T22:00:00.000Z"


async def test_a_sensor_naming_its_month_is_followed_at_once(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """The card came out at 01:01: asked for then, not at 06:00."""
    freezer.move_to("2026-08-31T22:00:00+00:00")
    set_price(hass, "0.434382", "august 2026")
    await setup(hass, emobility_entry())
    assert portal.posted == []

    freezer.move_to("2026-08-31T23:01:00+00:00")
    set_price(hass, "0.515982", "september 2026")
    await hass.async_block_till_done()
    assert [body["reimbursement_amount"] for body in portal.posted] == [0.52]
    assert portal.posted[0]["run_date"] == "2026-08-31T22:00:00.000Z"


async def test_switched_off_only_the_button_asks(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Off, nothing is sent until the button is pressed."""
    set_price(hass)
    await setup(hass, emobility_entry(**{CONF_AUTO_REIMBURSE: False}))
    assert portal.posted == []

    await hass.services.async_call(
        "button", "press", {"entity_id": BUTTON}, blocking=True
    )
    assert portal.posted == [request(0.52)]

    # Pressed again, the portal has it.
    await hass.services.async_call(
        "button", "press", {"entity_id": BUTTON}, blocking=True
    )
    assert len(portal.posted) == 1


async def test_a_request_made_is_no_failure_when_the_read_after_it_fails(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The press went through; only showing what the portal has now did not."""
    portal.reads_fail_after_request = True
    set_price(hass)
    await setup(hass, emobility_entry(**{CONF_AUTO_REIMBURSE: False}))

    await hass.services.async_call(
        "button", "press", {"entity_id": BUTTON}, blocking=True
    )

    assert portal.posted == [request(0.52)]
    last = state_of(hass, LAST_REQUEST)
    assert last.attributes["amount"] == "0.52"
    assert last.attributes["last_error"] is None


async def test_the_button_says_why_it_cannot(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Last month's price is never sent, by hand either."""
    set_price(hass, month="july 2026")
    await setup(hass, emobility_entry(**{CONF_AUTO_REIMBURSE: False}))

    with pytest.raises(HomeAssistantError, match="this month's price"):
        await hass.services.async_call(
            "button", "press", {"entity_id": BUTTON}, blocking=True
        )
    assert portal.posted == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"maximum": 0.50}, "outside what the portal accepts"),
        ({"minimum": 0.60}, "outside what the portal accepts"),
        ({"can_update": False}, "does not let this reimbursement be changed"),
        ({"dynamic": True}, "reimbursed on a dynamic tariff"),
        (
            {
                "schedule": {
                    "run_date": "2026-09-14T22:00:00.000Z",
                    "reimbursement_amount": None,
                    "set_dynamic": True,
                    "procurement_fee": 0.02,
                }
            },
            "switch to the dynamic tariff is waiting",
        ),
    ],
)
async def test_a_reimbursement_the_portal_refuses_is_not_sent(
    hass: HomeAssistant, portal: Portal, change: dict[str, Any], error: str
) -> None:
    """The reason shows, and the reimbursement read stays shown."""
    for key, value in change.items():
        setattr(portal, key, value)
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)

    assert portal.posted == []
    assert portal.patched == []
    assert state_of(hass, REIMBURSEMENT).state == "0.44"
    assert error in state_of(hass, LAST_REQUEST).attributes["last_error"]
    assert entry.runtime_data.handled == {}


async def test_a_refusal_that_stays_is_not_tried_every_hour(
    hass: HomeAssistant,
    portal: Portal,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The price sensor writes hourly: one warning, and only the 6 h reads."""
    portal.can_update = False
    set_price(hass)
    await setup(hass, emobility_entry())

    for hour in range(1, 25):
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        hass.states.async_set(
            PRICE,
            "0.515982",
            {
                "unit_of_measurement": "EUR/kWh",
                "snapshot_publication": "august 2026",
                "age": hour,
            },
        )
        await hass.async_block_till_done()

    warnings = [
        record
        for record in caplog.records
        if "Could not change the reimbursement" in record.getMessage()
    ]
    assert len(warnings) == 1
    # Set up, then every six hours.
    assert portal_reads(aioclient_mock) == 5
    assert portal.posted == []


async def test_nothing_is_wrong_when_a_fixed_tariff_is_at_the_price(
    hass: HomeAssistant, portal: Portal
) -> None:
    """A reimbursement that cannot be changed, and need not be."""
    portal.can_update = False
    portal.amount = 0.52
    set_price(hass)
    await setup(hass, emobility_entry())

    assert state_of(hass, LAST_REQUEST).attributes["last_error"] is None


async def test_two_presses_at_once_send_one_request(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Each reading no change on its way, both would ask for one."""
    portal.slow = True
    set_price(hass)
    entry = emobility_entry(**{CONF_AUTO_REIMBURSE: False})
    await setup(hass, entry)
    coordinator = entry.runtime_data

    await asyncio.gather(
        coordinator.async_request_now(),
        coordinator.async_request_now(),
        coordinator.async_refresh(),
    )

    assert portal.posted == [request(0.52)]


async def test_a_request_the_portal_fails_is_tried_again_an_hour_later(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """Not with every write of the price sensor, and it goes once the portal is back."""
    portal.post_status = 503
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)
    assert portal.post_attempts == 1
    assert "HTTP 503" in state_of(hass, LAST_REQUEST).attributes["last_error"]
    assert state_of(hass, REIMBURSEMENT).state == "0.44"

    def write(age: int) -> None:
        hass.states.async_set(
            PRICE,
            "0.515982",
            {
                "unit_of_measurement": "EUR/kWh",
                "snapshot_publication": "august 2026",
                "age": age,
            },
        )

    freezer.tick(timedelta(minutes=30))
    write(1)
    await hass.async_block_till_done()
    assert portal.post_attempts == 1

    portal.post_status = 200
    freezer.tick(timedelta(minutes=31))
    write(2)
    await hass.async_block_till_done()
    assert portal.posted == [request(0.52)]
    assert state_of(hass, LAST_REQUEST).attributes["last_error"] is None


async def test_a_password_refused_while_running_is_tried_once(
    hass: HomeAssistant, portal: Portal
) -> None:
    """It asks for a new one, and no press adds a failure to the account."""
    portal.amount = 0.52
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)
    signed_in = portal.sign_ins

    portal.locked_out = True
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert portal.sign_ins == signed_in + 1
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == "reauth"

    for _ in range(3):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "button", "press", {"entity_id": BUTTON}, blocking=True
            )
    assert portal.sign_ins == signed_in + 1


async def test_the_request_is_dated_in_winter_time_too(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """1 December in Brussels starts at 23:00 UTC the day before."""
    freezer.move_to("2026-11-30T23:01:00+00:00")
    set_price(hass, "0.515982", "december 2026")
    await setup(hass, emobility_entry())

    assert [body["run_date"] for body in portal.posted] == ["2026-11-30T23:00:00.000Z"]


async def test_a_refused_password_asks_for_a_new_one(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Okta refusing the credentials starts a reauth, and is not retried."""
    aioclient_mock.post(
        f"{OKTA_HOST}/api/v1/authn",
        status=401,
        json={"errorCode": "E0000004", "errorSummary": "Authentication failed"},
    )
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == "reauth"


async def test_a_station_no_longer_listed_is_not_set_up_again_and_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Signed in, the station is gone for good: no sign in every few minutes."""
    aioclient_mock.post(
        f"{API_BASE}/products/get-products/",
        json={"value": {"data": {"chargeStations": [{"id": "ENE9999999"}]}}},
    )
    portal = Portal()
    portal.register(aioclient_mock)
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    for _ in range(6):
        freezer.tick(timedelta(minutes=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert portal.sign_ins == 1


async def test_what_okta_says_is_cut_short(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A refusal is shown in the interface: one line, and not a page of it."""
    aioclient_mock.post(
        f"{OKTA_HOST}/api/v1/authn",
        status=401,
        json={
            "errorSummary": "Authentication failed\n![x](https://e.example/p) " * 200
        },
    )
    session = aioclient_mock.create_session(hass.loop)
    client = EmobilityClient(session, EMAIL, PASSWORD)

    with pytest.raises(EnecoAuthError) as raised:
        await client.async_login()
    await session.close()

    assert client.refused
    assert len(str(raised.value)) == 200
    assert "\n" not in str(raised.value)


@pytest.fixture
async def session(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> AsyncGenerator[ClientSession]:
    """Return a session bound to the request mocker."""
    client_session = aioclient_mock.create_session(hass.loop)
    yield client_session
    await client_session.close()


@pytest.mark.parametrize(
    "location",
    [
        "https://elsewhere.example/login?code=c0de&state={state}",
        "https://[::1/login?code=c0de&state={state}",
        "https://my.eneco-emobility.com:99999/login?code=c0de&state={state}",
        f"{REDIRECT_URI}?code=c0de&state=other",
        f"{REDIRECT_URI}?error=login_required&state={{state}}",
        f"{REDIRECT_URI}?state={{state}}",
    ],
)
async def test_a_sign_in_okta_did_not_authorize_fails(
    aioclient_mock: AiohttpClientMocker, session: ClientSession, location: str
) -> None:
    """Only a code sent back to the portal, for this sign in, is redeemed."""

    async def authorize(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(
            method,
            url,
            status=302,
            headers={"Location": location.format(state=url.query["state"])},
        )

    aioclient_mock.post(
        f"{OKTA_HOST}/api/v1/authn",
        json={"status": "SUCCESS", "sessionToken": "one-shot"},
    )
    aioclient_mock.get(
        re.compile(rf"{re.escape(ISSUER)}/v1/authorize.*"), side_effect=authorize
    )
    client = EmobilityClient(session, EMAIL, PASSWORD)

    with pytest.raises(EnecoAuthError) as raised:
        await client.async_login()
    assert "one-shot" not in str(raised.value)
    assert "c0de" not in str(raised.value)
    assert not any(
        str(url).endswith("/v1/token") for _, url, _, _ in aioclient_mock.mock_calls
    )


async def test_a_refusal_under_an_http_200_is_no_change_made(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, session: ClientSession
) -> None:
    """The wrapper of every answer has a status of its own."""
    aioclient_mock.post(
        f"{API_BASE}/actionschedulers/reimbursement",
        json={"value": None, "statusCode": 400, "message": "refused"},
    )
    Portal().register(aioclient_mock)
    client = EmobilityClient(session, EMAIL, PASSWORD)

    with pytest.raises(EnecoConnectionError, match="HTTP 400"):
        await client.async_set_amount(
            STATION, Decimal("0.52"), dt_util.now(), replace=False
        )


async def test_a_token_refused_signs_in_again_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, session: ClientSession
) -> None:
    """The token lasts an hour and comes with no refresh token."""
    portal = Portal()
    answers = iter([401, 200])

    async def products(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(
            method,
            url,
            status=next(answers),
            json={"value": {"data": {"chargeStations": [{"id": STATION}]}}},
        )

    aioclient_mock.post(f"{API_BASE}/products/get-products/", side_effect=products)
    portal.register(aioclient_mock)
    client = EmobilityClient(session, EMAIL, PASSWORD)

    stations = await client.async_get_stations()

    assert [station.identifier for station in stations] == [STATION]
    assert portal.sign_ins == 2


async def test_a_token_refused_twice_is_an_error_not_a_loop(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, session: ClientSession
) -> None:
    """Signed in again once, and refused again: said, with no third try."""
    portal = Portal()
    aioclient_mock.post(f"{API_BASE}/products/get-products/", status=401)
    portal.register(aioclient_mock)
    client = EmobilityClient(session, EMAIL, PASSWORD)

    with pytest.raises(EnecoAuthError, match="refused the access token"):
        await client.async_get_stations()
    assert portal.sign_ins == 2
    assert not client.refused


async def test_a_charge_station_is_set_up(hass: HomeAssistant, portal: Portal) -> None:
    """Menu, sign in, and the price sensor of an electricity entry offered."""
    er.async_get(hass).async_get_or_create(
        "sensor",
        "be_electricity_prices",
        "eneco_current_price",
        suggested_object_id="eneco_current_price",
        translation_key="current_price",
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "emobility"}
    )
    assert result["step_id"] == "emobility"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["step_id"] == "reimbursement"
    assert result["data_schema"] is not None
    schema = result["data_schema"].schema
    (price,) = (key for key in schema if key == CONF_PRICE_ENTITY)
    assert price.description == {"suggested_value": PRICE}

    set_price(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PRICE_ENTITY: PRICE, CONF_AUTO_REIMBURSE: True}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "eMobility s•••@e•••.com"
    entry = result["result"]
    assert entry.unique_id == f"{KIND_EMOBILITY}_{STATION}"
    assert dict(entry.data) == {
        CONF_EMAIL: EMAIL,
        CONF_PASSWORD: PASSWORD,
        CONF_KIND: KIND_EMOBILITY,
        CONF_STATION: STATION,
    }
    assert dict(entry.options) == {CONF_PRICE_ENTITY: PRICE, CONF_AUTO_REIMBURSE: True}
    assert entry.state is ConfigEntryState.LOADED
    # No meters can be added to it.
    assert entry.supported_subentry_types == {}

    # The same station again is refused.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "emobility"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "station_configured"


async def test_a_sensor_in_another_unit_is_refused(
    hass: HomeAssistant, portal: Portal
) -> None:
    """In the flow and in the options: a price in cents is no price per kWh."""
    hass.states.async_set("sensor.cents", "51.6", {"unit_of_measurement": "c€/kWh"})
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "emobility"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PRICE_ENTITY: "sensor.cents", CONF_AUTO_REIMBURSE: True},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_PRICE_ENTITY: "not_a_price"}

    set_price(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PRICE_ENTITY: PRICE, CONF_AUTO_REIMBURSE: True}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    result = await hass.config_entries.options.async_init(result["result"].entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_PRICE_ENTITY: "sensor.cents", CONF_AUTO_REIMBURSE: True},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_PRICE_ENTITY: "not_a_price"}


async def test_a_login_with_no_charge_station(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Signed in, no station listed: said so, not a refused password."""
    aioclient_mock.post(
        f"{API_BASE}/products/get-products/",
        json={"value": {"data": {"chargeStations": [], "tokens": []}}},
    )
    Portal().register(aioclient_mock)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "emobility"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_stations"}


async def test_reauth_signs_in_to_the_emobility_portal(
    hass: HomeAssistant, portal: Portal
) -> None:
    """A new password is checked against the org it belongs to."""
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)
    signed_in = portal.sign_ins

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"
    assert portal.sign_ins > signed_in


async def test_reconfigure_changes_the_login_and_keeps_the_station(
    hass: HomeAssistant, portal: Portal
) -> None:
    """New credentials are taken once they still list the charge station."""
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)

    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "emobility_reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "other@work.be", CONF_PASSWORD: "new"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_EMAIL] == "other@work.be"
    assert entry.data[CONF_STATION] == STATION
    assert entry.data[CONF_KIND] == KIND_EMOBILITY
    assert entry.title == "eMobility o•••@w•••.be"
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_refuses_a_login_without_the_station(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Another login's stations are not this entry's."""
    portal = Portal()
    listed = [STATION]

    async def products(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        station = {"id": listed[0], "tariff_details": {"reimbursement_amount": 0.52}}
        return AiohttpClientMockResponse(
            method, url, json={"value": {"data": {"chargeStations": [station]}}}
        )

    aioclient_mock.post(f"{API_BASE}/products/get-products/", side_effect=products)
    portal.register(aioclient_mock)
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    listed[0] = "ENE9999999"

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: "other@work.be", CONF_PASSWORD: "new"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "station_missing"
    assert entry.data[CONF_EMAIL] == EMAIL


async def test_a_login_with_two_stations_asks_which(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The picker names them, and the one picked is the entry's."""
    aioclient_mock.post(
        f"{API_BASE}/products/get-products/",
        json={
            "value": {
                "data": {
                    "chargeStations": [
                        {"id": "ENE0000002", "name": "Garage"},
                        {"id": STATION, "name": "Home"},
                    ]
                }
            }
        },
    )
    Portal().register(aioclient_mock)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "emobility"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["step_id"] == "station"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_STATION: STATION}
    )
    assert result["step_id"] == "reimbursement"
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["unique_id"] == f"{KIND_EMOBILITY}_{STATION}"


@pytest.mark.parametrize(
    ("status", "error"), [(401, "invalid_auth"), (500, "cannot_connect")]
)
async def test_a_sign_in_that_fails_in_the_flow(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, status: int, error: str
) -> None:
    """A refused password and an Okta that is down are told apart."""
    aioclient_mock.post(
        f"{OKTA_HOST}/api/v1/authn", status=status, json={"errorSummary": "no"}
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "emobility"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "emobility"
    assert result["errors"] == {"base": error}


async def test_options_change_what_is_followed(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The options of a charge station are the price and the switch."""
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "reimbursement"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PRICE_ENTITY: PRICE, CONF_AUTO_REIMBURSE: False}
    )
    await hass.async_block_till_done()

    assert dict(entry.options) == {CONF_PRICE_ENTITY: PRICE, CONF_AUTO_REIMBURSE: False}
    assert entry.runtime_data.automatic is False


async def test_an_emobility_login_takes_no_meters_in_migration(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    portal: Portal,
) -> None:
    """A meter from before subentries never lands in a charge station's entry."""
    set_price(hass)
    emobility = emobility_entry()
    emobility.add_to_hass(hass)
    legacy = legacy_entry()
    legacy.add_to_hass(hass)

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    assert emobility.subentries == {}
    assert dict(emobility.data)[CONF_KIND] == KIND_EMOBILITY
    assert legacy.version == VERSION
    assert len(legacy.subentries) == 1


async def test_diagnostics_hide_the_login_and_the_station(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The station id and the login are not handed out."""
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)

    report = await async_get_config_entry_diagnostics(hass, entry)

    text = str(report)
    assert EMAIL not in text
    assert PASSWORD not in text
    assert STATION not in text
    assert report["station"]["amount"] == "0.44"
    assert report["handled"]["amount"] == "0.52"


async def test_removing_the_entry_drops_its_store_and_cards(
    hass: HomeAssistant, portal: Portal, hass_storage: dict[str, Any]
) -> None:
    """What was asked for goes with the entry, and so does its card."""
    set_price(hass)
    entry = emobility_entry()
    await setup(hass, entry)
    key = f"{DOMAIN}.reimbursement.{entry.entry_id}"
    assert key in hass_storage
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_AUTO_REIMBURSE: False}
    )
    portal.posted.clear()
    set_price(hass, "0.529")
    await hass.async_block_till_done()
    assert card(hass) is not None

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage
    assert not any(domain == DOMAIN for domain, _ in ir.async_get(hass).issues)


def price_entry(hass: HomeAssistant, *, bands: bool) -> None:
    """Register the sensors of a Belgian Electricity Prices entry."""
    entry = MockConfigEntry(domain="be_electricity_prices")
    entry.add_to_hass(hass)
    keys = ["current_price", *(("price_peak", "price_offpeak") if bands else ())]
    for key in keys:
        er.async_get(hass).async_get_or_create(
            "sensor",
            "be_electricity_prices",
            f"eneco_{key}",
            suggested_object_id=f"eneco_{key}",
            translation_key=key,
            config_entry=entry,
        )


@pytest.mark.parametrize(
    ("bands", "amount"),
    [(True, 0.50), (False, 0.56)],
)
async def test_a_day_and_night_meter_takes_the_mean(
    hass: HomeAssistant, portal: Portal, bands: bool, amount: float
) -> None:
    """(0.55 + 0.441) / 2 is 0.4955, asked for as 0.50."""
    price_entry(hass, bands=bands)
    hass.states.async_set("sensor.eneco_price_peak", "0.55")
    hass.states.async_set("sensor.eneco_price_offpeak", "0.441")
    # Daytime: the current price is the day one.
    set_price(hass, "0.551")
    await setup(hass, emobility_entry())

    assert portal.posted == [request(amount)]
    proposed = state_of(hass, "sensor.eneco_charge_station_proposed_reimbursement")
    assert proposed.attributes["day_night_mean"] is bands


async def test_a_missing_night_price_is_waited_for(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The switching current price is never taken in its place."""
    price_entry(hass, bands=True)
    hass.states.async_set("sensor.eneco_price_peak", "0.55")
    hass.states.async_set("sensor.eneco_price_offpeak", "unavailable")
    set_price(hass, "0.551")
    await setup(hass, emobility_entry())
    assert portal.posted == []
    proposed = state_of(hass, "sensor.eneco_charge_station_proposed_reimbursement")
    assert "night" in proposed.attributes["reason"]

    hass.states.async_set("sensor.eneco_price_offpeak", "0.441")
    await hass.async_block_till_done()
    assert portal.posted == [request(0.50)]


def card(hass: HomeAssistant, month: str = "2026-08") -> ir.IssueEntry | None:
    """Return the reimbursement card of the entry for a month, if raised."""
    (entry,) = [e for e in hass.config_entries.async_entries(DOMAIN) if e.unique_id]
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"reimbursement_outdated_{entry.entry_id}_{month}"
    )


async def test_switched_off_a_card_says_the_price_moved(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The card's fix asks for the price, and the card goes with it."""
    set_price(hass)
    await setup(hass, emobility_entry(**{CONF_AUTO_REIMBURSE: False}))
    issue = card(hass)
    assert issue is not None
    assert issue.active
    assert issue.is_fixable
    assert issue.translation_placeholders == {"amount": "0.52", "current": "0.44"}
    assert portal.posted == []

    assert await async_setup_component(hass, "repairs", {})
    manager = repairs_flow_manager(hass)
    assert manager is not None
    result = await manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    result = await manager.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert portal.posted == [request(0.52)]
    assert card(hass) is None


async def test_a_card_whose_request_fails_stays(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The reason is told and the reimbursement is still behind."""
    portal.post_status = 503
    set_price(hass)
    await setup(hass, emobility_entry(**{CONF_AUTO_REIMBURSE: False}))
    issue = card(hass)
    assert issue is not None

    assert await async_setup_component(hass, "repairs", {})
    manager = repairs_flow_manager(hass)
    assert manager is not None
    result = await manager.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    result = await manager.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "request_failed"
    assert card(hass) is not None


@pytest.mark.parametrize("case", ["automatic", "automatic refused", "held", "refused"])
async def test_no_card_when_nothing_is_to_do(
    hass: HomeAssistant, portal: Portal, case: str
) -> None:
    """On, it asks by itself, the reason of a refusal on its sensor; off, held."""
    if case == "held":
        portal.amount = 0.52
    if case.endswith("refused"):
        # A card whose fix can only fail is no use.
        portal.maximum = 0.50
    set_price(hass)
    automatic = case.startswith("automatic")
    await setup(hass, emobility_entry(**{CONF_AUTO_REIMBURSE: automatic}))
    assert card(hass) is None


async def test_a_disabled_entry_takes_its_card_down_and_a_reload_does_not(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Ignored, the card stays so through a reload; disabled, it goes."""
    set_price(hass)
    entry = emobility_entry(**{CONF_AUTO_REIMBURSE: False})
    await setup(hass, entry)
    issue = card(hass)
    assert issue is not None
    ir.async_get(hass).async_ignore(DOMAIN, issue.issue_id, True)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    issue = card(hass)
    assert issue is not None
    assert issue.dismissed_version is not None

    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert card(hass) is None


async def test_a_price_sensor_that_is_gone_is_told(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Renamed or removed, it would leave nothing followed and nothing said."""
    entry = emobility_entry()
    await setup(hass, entry)
    missing = f"price_sensor_missing_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, missing)
    assert issue is not None
    assert issue.translation_placeholders == {"entity": PRICE}
    assert portal.posted == []

    set_price(hass)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, missing) is None
    assert portal.posted == [request(0.52)]

    # Gone again, the card goes with the entry.
    hass.states.async_remove(PRICE)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, missing) is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, missing) is None


async def test_a_price_sensor_still_loading_is_not_taken_for_gone(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Known to the registry with no state yet, as while its integration loads."""
    price_entry(hass, bands=False)
    entry = emobility_entry()
    await setup(hass, entry)

    missing = f"price_sensor_missing_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, missing) is None


async def test_an_ignored_card_comes_back_next_month(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """Ignored, it stays so for the month, through a gap in the price."""
    set_price(hass)
    entry = emobility_entry(**{CONF_AUTO_REIMBURSE: False})
    await setup(hass, entry)
    issue = card(hass)
    assert issue is not None
    ir.async_get(hass).async_ignore(DOMAIN, issue.issue_id, True)

    hass.states.async_set(PRICE, "unavailable")
    await hass.async_block_till_done()
    set_price(hass, "0.529")
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    issue = card(hass)
    assert issue is not None
    assert issue.dismissed_version is not None
    assert issue.translation_placeholders == {"amount": "0.53", "current": "0.44"}

    freezer.move_to("2026-09-01T05:00:00+00:00")
    set_price(hass, "0.529", "september 2026")
    await hass.async_block_till_done()

    assert card(hass, "2026-08") is None
    issue = card(hass, "2026-09")
    assert issue is not None
    assert issue.dismissed_version is None
