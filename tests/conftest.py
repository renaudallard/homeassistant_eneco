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

"""Shared fixtures for the Eneco Belgium tests."""

import json
import re
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.eneco_be.const import (
    CONF_ACCOUNT,
    CONF_ADDRESS,
    CONF_AUTO_REIMBURSE,
    CONF_EAN,
    CONF_ENERGY_TYPE,
    CONF_KIND,
    CONF_PRICE_ENTITY,
    CONF_READ_CHARGING,
    CONF_REGISTERS,
    CONF_SOURCES,
    CONF_STATION,
    CONF_SUBMIT_TIME,
    DOMAIN,
    KIND_EMOBILITY,
    SUBENTRY_METER,
)
from custom_components.eneco_be.coordinator import EnecoCoordinator
from custom_components.eneco_be.migrate import VERSION
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigFlowResult,
    ConfigSubentry,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .emobility_portal import PRICE, STATION, Portal

ACCOUNT = "1234567890"
ADDRESS = "a" * 64
EAN = "541449000000000001"
METER_NUMBER = "1SAG1100000000"

EMAIL = "someone@example.com"
PASSWORD = "hunter2"

API = "https://api-prd.be-digitalcore.enecogroup.com/eneco-be/xapi/site/api/v1"

REGISTERS = ["offtake_day", "offtake_night", "injection_day", "injection_night"]

SOURCES = {
    "offtake_day": "sensor.import_day",
    "offtake_night": "sensor.import_night",
    "injection_day": "sensor.export_day",
    "injection_night": "sensor.export_night",
}

# The subentry id of the meter the tests set up, fixed so that stored state
# and repair ids can be spelled out.
METER_ID = "01JMETERSUBENTRY000000000"


@pytest.fixture(autouse=True)
def _auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load this custom integration."""
    return


@pytest.fixture(autouse=True)
def _fixed_clock(freezer: FrozenDateTimeFactory) -> None:
    """Pin the clock so the tests do not depend on when they run.

    The integration compares the wall clock against the submission time to
    decide whether it missed today, so a suite run late in the evening would
    otherwise behave differently from one run at lunchtime.
    """
    freezer.move_to("2026-08-21T19:00:00+00:00")


async def energy_flow(hass: HomeAssistant) -> ConfigFlowResult:
    """Start the config flow and pick an energy login from its menu."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "energy"}
    )


def dashboard_page(accounts: list[dict[str, str]]) -> str:
    """Return a dashboard page carrying the given account claims."""
    payload = json.dumps({"props": {"pageProps": {"accounts": accounts}}})
    return (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        f"{payload}"
        "</script></body></html>"
    )


def mock_login(
    mocker: AiohttpClientMocker,
    *,
    accounts: list[dict[str, str]],
    access_token: Any = None,
) -> None:
    """Register the whole sign in sequence.

    ``access_token`` is a side effect answering the session endpoint, for a
    test that needs each sign in to hand out a different token.
    """
    mocker.post(
        "https://login.eneco.be/api/v1/authn",
        json={"status": "SUCCESS", "sessionToken": "one-shot"},
    )
    mocker.get("https://eneco.be/api/auth/csrf/", json={"csrfToken": "csrf"})
    mocker.post(
        "https://eneco.be/api/auth/signin/okta/",
        json={"url": "https://login.eneco.be/oauth2/x/v1/authorize?client_id=y"},
    )
    mocker.get(
        re.compile(r"https://login\.eneco\.be/login/sessionCookieRedirect.*"),
        text="",
    )
    mocker.get(
        "https://eneco.be/api/auth/session/",
        json={"accessToken": "bearer"},
        side_effect=access_token,
    )
    mocker.get("https://eneco.be/fr/my-eneco/dashboard/", text=dashboard_page(accounts))


def mock_discovery(
    mocker: AiohttpClientMocker,
    *,
    addresses: list[dict[str, Any]] | None = None,
    points: list[dict[str, Any]] | None = None,
    registers: list[dict[str, str]] | None = None,
    ean: str = EAN,
    energy_type: str = "Electricity",
) -> None:
    """Register the account, address and meter lookups."""
    mocker.get(
        f"{API}/accounts/{ACCOUNT}/delivery-addresses",
        json={
            "data": {
                "addresses": addresses
                if addresses is not None
                else [
                    {
                        "id": ADDRESS,
                        "address": "Rue de la Loi 1, 1000 Bruxelles",
                        "hasActiveContracts": True,
                    }
                ]
            }
        },
    )
    mocker.get(
        f"{API}/accounts/{ACCOUNT}/delivery-addresses/{ADDRESS}/service-delivery-points",
        json={
            "data": {
                "serviceDeliveryPoints": points
                if points is not None
                else [{"ean": EAN, "type": "Electricity", "meterType": "Digital"}]
            }
        },
    )
    mocker.get(
        re.compile(rf"{re.escape(API)}/accounts/{ACCOUNT}/meter-readings/registers.*"),
        json={
            "data": {
                "ean": ean,
                "meterNumber": METER_NUMBER,
                "energyType": energy_type,
                "meterType": "Digital",
                "meterRegime": "Smr3",
                "hasInjection": True,
                "registers": registers
                if registers is not None
                else [
                    {"direction": "OffTake", "meterTimeFrameType": "HI"},
                    {"direction": "OffTake", "meterTimeFrameType": "LO"},
                    {"direction": "Injection", "meterTimeFrameType": "HI"},
                    {"direction": "Injection", "meterTimeFrameType": "LO"},
                ],
            }
        },
    )


@pytest.fixture
def mock_portal(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """Register a portal that answers everything the happy path needs."""
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)
    aioclient_mock.post(f"{API}/accounts/{ACCOUNT}/meter-readings", json={"data": None})
    return aioclient_mock


def meter_data(**changes: Any) -> dict[str, Any]:
    """Return what the meter subentry of the tests holds."""
    return {
        CONF_ACCOUNT: ACCOUNT,
        CONF_ADDRESS: ADDRESS,
        CONF_EAN: EAN,
        CONF_ENERGY_TYPE: "Electricity",
        CONF_REGISTERS: REGISTERS,
        CONF_SOURCES: SOURCES,
        CONF_SUBMIT_TIME: "23:50:00",
        **changes,
    }


def login_entry(**changes: Any) -> MockConfigEntry:
    """Return a login holding the one meter of the tests."""
    meter = meter_data(**changes)
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="Energy s•••@e•••.com",
        unique_id=EMAIL,
        data={CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD},
        subentries_data=[
            {
                "data": meter,
                "subentry_id": METER_ID,
                "subentry_type": SUBENTRY_METER,
                "title": f"{meter[CONF_ENERGY_TYPE]} {meter[CONF_EAN]}",
                "unique_id": meter[CONF_EAN],
            }
        ],
    )


def legacy_entry(
    ean: str = EAN,
    email: str = EMAIL,
    *,
    energy_type: str = "Electricity",
    registers: list[str] | None = None,
    sources: dict[str, str] | None = None,
    submit_time: str = "23:50:00",
    **changes: Any,
) -> MockConfigEntry:
    """Return an entry as version 1 wrote it, one meter signed in on its own."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=1,
        title=f"Eneco {ean}",
        unique_id=ean,
        data={
            CONF_EMAIL: email,
            CONF_PASSWORD: PASSWORD,
            CONF_ACCOUNT: ACCOUNT,
            CONF_ADDRESS: ADDRESS,
            CONF_EAN: ean,
            CONF_ENERGY_TYPE: energy_type,
            CONF_REGISTERS: REGISTERS if registers is None else registers,
        },
        options={
            CONF_SOURCES: SOURCES if sources is None else sources,
            CONF_SUBMIT_TIME: submit_time,
        },
        **changes,
    )


def meter_of(entry: ConfigEntry) -> ConfigSubentry:
    """Return the meter subentry of the tests."""
    return entry.subentries[METER_ID]


def coordinator_of(entry: ConfigEntry) -> EnecoCoordinator:
    """Return the coordinator of the meter of the tests."""
    coordinator: EnecoCoordinator = entry.runtime_data.coordinators[METER_ID]
    return coordinator


def update_meter(hass: HomeAssistant, entry: ConfigEntry, **changes: Any) -> None:
    """Change what the meter subentry of the tests holds."""
    subentry = meter_of(entry)
    hass.config_entries.async_update_subentry(
        entry, subentry, data={**subentry.data, **changes}
    )


def stored_meter(hass_storage: dict[str, Any], entry: ConfigEntry) -> Any:
    """Return what the store holds for the meter of the tests."""
    return hass_storage[f"{DOMAIN}.{entry.entry_id}.meters"]["data"]["meters"][METER_ID]


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """Return a configured login for the meter used in the tests."""
    return login_entry()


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
        options={
            CONF_PRICE_ENTITY: PRICE,
            CONF_AUTO_REIMBURSE: True,
            # Read in the tests of it only: it reads the portal every ten minutes.
            CONF_READ_CHARGING: False,
            **options,
        },
    )


@pytest.fixture
def portal(aioclient_mock: AiohttpClientMocker) -> Portal:
    """Return the mocked e-mobility portal."""
    mocked = Portal()
    mocked.register(aioclient_mock)
    return mocked


@pytest.fixture
async def brussels(hass: HomeAssistant) -> None:
    """Run in the zone the e-mobility portal's page computes its run dates in."""
    await hass.config.async_set_time_zone("Europe/Brussels")
