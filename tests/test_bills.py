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

"""Tests for reading the bills and tariff cards, an option off by default."""

from datetime import date, timedelta
from http import HTTPStatus
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.eneco_be import api, api_billing
from custom_components.eneco_be.api import (
    EnecoAuthError,
    EnecoClient,
    EnecoConnectionError,
    EnecoError,
)
from custom_components.eneco_be.bill_compare import (
    RatesUnavailableError,
    UnknownTermsError,
    async_energy_rates,
)
from custom_components.eneco_be.bill_year import not_read
from custom_components.eneco_be.bills import BillCoordinator
from custom_components.eneco_be.binary_sensor import threshold
from custom_components.eneco_be.const import (
    CONF_ADJUST_ADVANCE,
    CONF_READ_BILLS,
    DOMAIN,
)
from custom_components.eneco_be.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant, ServiceCall, State, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .bill_pdf import ELECTRICITY, make_pdf
from .conftest import (
    ACCOUNT,
    ADDRESS,
    API,
    EAN,
    EMAIL,
    METER_ID,
    PASSWORD,
    login_entry,
    mock_discovery,
    mock_login,
)

LAST_BILL = "sensor.eneco_541449000000000001_last_yearly_bill"
TARIFF_CARD = "sensor.eneco_541449000000000001_tariff_card"
BILL_DIFFERENCE = "sensor.eneco_541449000000000001_bill_difference"
BILL_DISAGREES = "binary_sensor.eneco_541449000000000001_bill_disagrees"
# Every entity reading bills adds, by the end of its unique id.
BILL_SUFFIXES = (
    "_last_bill",
    "_tariff_card",
    "_bill_difference",
    "_bill_disagrees",
    "_monthly_advance",
    "_current_advance",
    "_proposed_advance",
)

CONTRACT = "1-1000"
INVOICES = f"{API}/accounts/{ACCOUNT}/delivery-addresses/{ADDRESS}/invoices"
ADVANCES = f"{API}/accounts/{ACCOUNT}/delivery-addresses/{ADDRESS}/advance-amounts"
CONSUMPTION = f"{API}/accounts/{ACCOUNT}/delivery-addresses/{ADDRESS}/consumption"
READINGS = f"{API}/accounts/{ACCOUNT}/meter-readings"
PRODUCT = f"{API}/accounts/{ACCOUNT}/contracts/{CONTRACT}/products"
DOWNLOAD = "https://eneco.be/api/my-eneco/download"
CARD = "https://cdn.eneco.be/downloads/{lang}/general/tk/BC_032_012210_{LANG}_ENECO_POWER_FLEX.pdf"

OTHER_EAN = "541449000000000099"
# The same bill a cent dearer, to tell which of two is shown.
DEARER = [
    row.replace("€ 58,04", "€ 58,05").replace("€ 350,09", "€ 350,10")
    for row in ELECTRICITY
]


def document(invoice: str) -> str:
    """Return the link the invoice list gives for a bill."""
    return f"{DOWNLOAD}/{invoice}?accountNumber={ACCOUNT}&fileId=SAP/Invoice/{invoice}"


def invoice(
    identifier: str,
    kind: str,
    issued: str,
    energy: str = "Electricity",
    due: Any = -234.09,
) -> dict[str, Any]:
    """Return an entry of the invoice list."""
    return {
        "invoiceId": identifier,
        "invoiceType": kind,
        "invoiceEnergyType": energy,
        "invoiceDate": f"{issued}T00:00:00+00:00",
        "invoicingPeriodStartDate": "2025-02-01T00:00:00+00:00",
        "invoicingPeriodEndDate": "2026-02-01T00:00:00+00:00",
        "dueAmount": due,
        "documents": [
            {"documentType": "Invoice", "url": document(identifier)},
            {"documentType": "SimplifiedBill", "url": document(f"{identifier}-S")},
        ],
    }


def mock_advances(
    mocker: AiohttpClientMocker,
    advances: dict[str, Any] | None = None,
    readings: list[dict[str, Any]] | None = None,
    volumes: dict[str, Any] | None = None,
) -> None:
    """Register the advances, readings and monthly volumes, empty by default."""
    mocker.get(
        ADVANCES, json={"data": advances or {"advancePayments": [], "totals": {}}}
    )
    mocker.get(READINGS, json={"data": readings or []})
    mocker.get(CONSUMPTION, json={"data": volumes or {"periods": []}})


def mock_bill(mocker: AiohttpClientMocker, identifier: str, rows: list[str]) -> None:
    """Serve a bill the way the website does, behind a trailing slash redirect."""
    url = document(identifier)
    slashed = url.replace(f"/{identifier}?", f"/{identifier}/?")
    mocker.get(
        url,
        status=HTTPStatus.PERMANENT_REDIRECT,
        headers={"Location": slashed.removeprefix("https://eneco.be")},
    )
    mocker.get(slashed, content=make_pdf(rows))


def downloads(mocker: AiohttpClientMocker, identifier: str, path: str = "/") -> int:
    """Return how many times a bill was downloaded, or its first link asked."""
    return sum(
        1
        for method, url, _, _ in mocker.mock_calls
        if method.lower() == "get" and str(url.path).endswith(f"/{identifier}{path}")
    )


def sign_ins(mocker: AiohttpClientMocker) -> list[Any]:
    """Return every password sign in made."""
    return [
        url
        for method, url, _, _ in mocker.mock_calls
        if method.lower() == "post" and str(url).endswith("/api/v1/authn")
    ]


@pytest.fixture
def portal(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """Register a portal with a product and a yearly bill for the meter."""
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[{"ean": EAN, "type": "Electricity", "contractId": CONTRACT}],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    invoice("FA1", "AdvanceInvoice", "2026-07-30", "Both"),
                    invoice("CN2", "YearlyBill", "2026-04-26"),
                    invoice("CN1", "YearlyBill", "2025-02-11"),
                ]
            }
        },
    )
    aioclient_mock.get(
        PRODUCT,
        json={
            "data": {
                "contractId": CONTRACT,
                "tariff": {
                    "product": "ENECO_POWER_FLEX",
                    "productType": "Variable",
                    "currentTariff": [
                        {
                            "tariffCardByLanguage": [
                                {
                                    "language": lang.upper(),
                                    "tariffCard": CARD.format(
                                        lang=lang, LANG=lang.upper()
                                    ),
                                    "type": "Normal",
                                }
                                for lang in ("nl", "fr")
                            ]
                        }
                    ],
                },
            }
        },
    )
    mock_advances(aioclient_mock)
    return aioclient_mock


def state_of(hass: HomeAssistant, entity_id: str) -> State:
    """Return the state of an entity that has to exist."""
    found = hass.states.get(entity_id)
    assert found is not None, entity_id
    return found


def bills_entry(hass: HomeAssistant, **options: Any) -> MockConfigEntry:
    """Return the login of the tests with the given options."""
    entry = login_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    return entry


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set the login up and let the first read of the bills finish."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_bill_and_card_read(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """A yearly bill of a full year is the year on its own, line by line."""
    mock_bill(portal, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert bill.attributes["unit_of_measurement"] == "EUR"
    assert bill.attributes["issued"] == "2026-04-26"
    assert bill.attributes["period_start"] == "2025-02-01"
    assert bill.attributes["period_end"] == "2026-01-31"
    assert bill.attributes["balance"] == -234.09
    assert bill.attributes["bills"] == [
        {
            "invoice_type": "YearlyBill",
            "issued": "2026-04-26",
            "period_start": "2025-02-01",
            "period_end": "2026-01-31",
        }
    ]
    assert bill.attributes["last_error"] is None
    lines = bill.attributes["lines"]
    assert len(lines) == 11
    assert lines[1] == {
        "section": "energy",
        "label": "Conso. simple",
        "code": "Energiecomponent ElectricityAplusTH",
        "start": "2025-02-01",
        "end": "2025-03-31",
        "quantity": 334.51,
        "unit": "kWh",
        "unit_price": 0.1735,
        "vat": 0.06,
        "total": 58.04,
    }

    card = state_of(hass, TARIFF_CARD)
    assert card.state == "012210"
    assert card.attributes["card_month"] == "2022-10"
    assert card.attributes["product"] == "ENECO_POWER_FLEX"
    assert card.attributes["product_type"] == "Variable"
    assert set(card.attributes["urls"]) == {"nl", "fr"}
    # Only the newest bill, and not its simplified copy.
    assert downloads(portal, "CN2") == 1
    assert downloads(portal, "CN1") == 0


async def test_a_bill_is_downloaded_once(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """The daily read lists the invoices again but keeps a bill it has."""
    mock_bill(portal, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done(wait_background_tasks=True)

    listed = [
        url for method, url, _, _ in portal.mock_calls if str(url).startswith(INVOICES)
    ]
    assert len(listed) == 2
    assert downloads(portal, "CN2") == 1
    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    # From the list, as what was kept of the bill does not hold it.
    assert bill.attributes["balance"] == -234.09


async def test_the_last_bill_survives_a_restart_without_portal(
    hass: HomeAssistant, portal: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """What was read is kept, so a portal that is down shows the last bill."""
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)
    assert f"{DOMAIN}.{entry.entry_id}.bills" in hass_storage

    assert await hass.config_entries.async_unload(entry.entry_id)
    portal.clear_requests()
    mock_login(
        portal,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    portal.get(INVOICES, status=HTTPStatus.INTERNAL_SERVER_ERROR)
    portal.get(
        f"{API}/accounts/{ACCOUNT}/delivery-addresses/{ADDRESS}/service-delivery-points",
        json={"data": {"serviceDeliveryPoints": []}},
    )
    await setup(hass, entry)

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert bill.attributes["balance"] == -234.09
    assert bill.attributes["last_error"] == "the portal returned HTTP 500"
    assert state_of(hass, TARIFF_CARD).state == "012210"


async def test_a_failed_sign_in_keeps_the_last_bill(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """A token refused again after signing in fails the read, and the bill stays."""
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)

    portal.clear_requests()
    mock_login(portal, accounts=[])
    portal.get(INVOICES, status=HTTPStatus.UNAUTHORIZED)
    portal.get(
        f"{API}/accounts/{ACCOUNT}/delivery-addresses/{ADDRESS}/service-delivery-points",
        json={"data": {"serviceDeliveryPoints": []}},
    )
    bills = entry.runtime_data.bills
    assert bills is not None
    await bills.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not bills.last_update_success
    assert state_of(hass, LAST_BILL).state == "1139.28"
    assert state_of(hass, TARIFF_CARD).state == "012210"


async def test_a_bill_of_another_meter_is_passed_over(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """Only a bill printing the meter's own EAN is taken for it."""
    mock_bill(portal, "CN2", [row.replace(EAN, OTHER_EAN) for row in ELECTRICITY])
    mock_bill(portal, "CN1", DEARER)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    assert state_of(hass, LAST_BILL).state == "1139.29"


async def test_a_bill_naming_two_meters_is_refused(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """Lines that are not split by meter are not handed to either."""
    mock_bill(portal, "CN2", [*ELECTRICITY, f"EAN {OTHER_EAN}"])
    mock_bill(portal, "CN1", [row.replace(EAN, OTHER_EAN) for row in ELECTRICITY])
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == STATE_UNKNOWN
    assert bill.attributes["last_error"] == (
        "the bill of 2026-04-26 was not read: the bill covers more than one meter"
    )


async def test_a_refused_bill_leaves_the_one_before(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """A bill that does not add up is refused and named; the older one shows.

    The same on a first read as on a day a newer bill comes in after one was
    already shown: the dates on the sensor say which bill it is.
    """
    mock_bill(portal, "CN2", [row.replace("€ 58,04", "€ 58,40") for row in ELECTRICITY])
    mock_bill(portal, "CN1", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert bill.attributes["issued"] == "2025-02-11"
    assert bill.attributes["last_error"] == (
        "the bill of 2026-04-26 was not read: energy lines add up to 350.45,"
        " the bill says 350,09"
    )

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done(wait_background_tasks=True)
    # Neither is fetched again: one was read, the other refused for good.
    assert downloads(portal, "CN2") == 1
    assert downloads(portal, "CN1") == 1
    assert "350.45" in state_of(hass, LAST_BILL).attributes["last_error"]


async def test_a_bill_that_will_not_download_is_tried_again(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """One bill answering an error does not stop the card or the others.

    It does not sign in again either: a 404 says nothing about the session.
    """
    portal.get(document("CN2"), status=HTTPStatus.NOT_FOUND)
    mock_bill(portal, "CN1", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert bill.attributes["last_error"] == (
        "the bill of 2026-04-26 was not read: the bill answered HTTP 404"
    )
    assert state_of(hass, TARIFF_CARD).state == "012210"
    assert len(sign_ins(portal)) == 1

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert downloads(portal, "CN2", "") == 2
    assert downloads(portal, "CN1") == 1
    assert len(sign_ins(portal)) == 1


async def test_off_by_default(hass: HomeAssistant, portal: AiohttpClientMocker) -> None:
    """Without the option nothing about bills is fetched or shown."""
    await setup(hass, bills_entry(hass))

    assert hass.states.get(LAST_BILL) is None
    assert hass.states.get(TARIFF_CARD) is None
    assert not [
        url for _, url, _, _ in portal.mock_calls if str(url).startswith(INVOICES)
    ]


async def test_options_flow_turns_it_on_and_off(
    hass: HomeAssistant,
    portal: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
    hass_storage: dict[str, Any],
) -> None:
    """Turning the option on adds the sensors, turning it off removes them."""
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass)
    await setup(hass, entry)

    for value in (True, False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_READ_BILLS: value, CONF_ADJUST_ADVANCE: value}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.options == {CONF_READ_BILLS: value, CONF_ADJUST_ADVANCE: value}
        unique_ids = [
            item.unique_id
            for item in er.async_entries_for_config_entry(
                entity_registry, entry.entry_id
            )
        ]
        bill_ids = [u for u in unique_ids if u.endswith(BILL_SUFFIXES)]
        if value:
            assert state_of(hass, LAST_BILL).state == "1139.28"
            assert BillCoordinator.key_for(entry.entry_id) in hass_storage
            # The meter's six and the address's three.
            assert len(bill_ids) == 9
            assert entity_registry.async_get_entity_id(
                "button", DOMAIN, f"{entry.entry_id}_{ADDRESS}_apply_advance"
            )
        else:
            assert hass.states.get(LAST_BILL) is None
            assert entity_registry.async_get(LAST_BILL) is None
            assert entity_registry.async_get(TARIFF_CARD) is None
            assert bill_ids == []
            assert not entity_registry.async_get_entity_id(
                "button", DOMAIN, f"{entry.entry_id}_{ADDRESS}_apply_advance"
            )
            # What was read goes with them.
            assert BillCoordinator.key_for(entry.entry_id) not in hass_storage


async def test_a_bill_moved_off_the_website_is_not_fetched(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """The cookies of the session only ever go to the website."""
    portal.get(
        document("CN2"),
        status=HTTPStatus.FOUND,
        headers={"Location": "https://elsewhere.example/bill.pdf"},
    )
    # Served there too, so that following it would show as a bill read.
    portal.get(
        "https://elsewhere.example/bill.pdf",
        content=make_pdf(DEARER),
    )
    mock_bill(portal, "CN1", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    assert not [
        url for _, url, _, _ in portal.mock_calls if url.host == "elsewhere.example"
    ]
    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert "moved off the Eneco website" in bill.attributes["last_error"]


async def test_a_bill_moved_somewhere_unreadable_is_that_bill_alone(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """A redirect yarl cannot read failed every meter's bills each day."""
    portal.get(
        document("CN2"),
        status=HTTPStatus.PERMANENT_REDIRECT,
        headers={"Location": "http://[oops/"},
    )
    mock_bill(portal, "CN1", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)

    assert entry.runtime_data.bills is not None
    assert entry.runtime_data.bills.last_update_success
    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert "moved somewhere unreadable" in bill.attributes["last_error"]


async def test_a_lapsed_session_is_signed_in_again_for_a_bill(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """The website answers a lapsed session with its login page."""
    answers = [b"<html>login</html>", make_pdf(ELECTRICITY)]

    async def bill(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(method, url, response=answers.pop(0))

    portal.get(document("CN2"), side_effect=bill)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    assert state_of(hass, LAST_BILL).state == "1139.28"
    assert len(sign_ins(portal)) == 2


async def test_diagnostics_and_removal(
    hass: HomeAssistant, portal: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """Diagnostics tell what was read without the lines; removal drops it all."""
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)

    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["entry"]["options"] == {CONF_READ_BILLS: True}
    assert report["meters"][0]["bill"] == {
        "card_version": "012210",
        "product": "ENECO_POWER_FLEX",
        "bills": [{"invoice_type": "YearlyBill", "issued": "2026-04-26"}],
        "lines": 11,
        "error": None,
        "comparison": {
            "covered": None,
            "difference": None,
            "error": "no electricity or gas price entry checks this bill",
        },
        "provision": {
            "monthly_advance": None,
            "period_cost": None,
            "volume_basis": None,
            "energy_price": None,
            "advance_split": None,
            "error": "no official reading at both ends of the last bill",
        },
    }

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert BillCoordinator.key_for(entry.entry_id) not in hass_storage


# The bill of the tests, after an intermediary one: 15/03/2025 to 31/01/2026.
SHORT = [row.replace("01/02/2025", "15/03/2025") for row in ELECTRICITY]


def year_before(end: str) -> list[str]:
    """Return the bill of the tests moved a year back, ending on ``end``."""
    return [
        row.replace("01/02/2025", "15/02/2024")
        .replace("31/03/2025", "31/03/2024")
        .replace("01/04/2025", "01/04/2024")
        .replace("31/01/2026", end)
        for row in ELECTRICITY
    ]


def month_bill(start: date, end: date) -> list[str]:
    """Return a monthly bill of one line per block."""
    first, last = start.strftime("%d/%m/%Y"), end.strftime("%d/%m/%Y")
    return [
        f"EAN {EAN}",
        f"Conso. simple {first} - {last} 100,00 kWh 10,00 €c 6% € 10,00",
        "Total coût de l’énergie Eneco (hors TVA) € 10,00",
        f"Distribution fixe {first} - {last} 1,00 année 5,00 € 6% € 5,00",
        "Total des tarifs de réseau (hors TVA) € 5,00",
        f"Redevance de raccordement {first} - {last} 100,00 kWh 1,00 €c 0% € 1,00",
        "Total des impôts, taxes et suppléments (hors TVA) € 1,00",
    ]


def mock_months(
    mocker: AiohttpClientMocker, first: date, count: int
) -> list[dict[str, Any]]:
    """Serve ``count`` monthly bills from ``first`` on; return them newest first."""
    listed = []
    for n in range(count):
        month = first.month - 1 + n
        start = date(first.year + month // 12, month % 12 + 1, 1)
        month += 1
        end = date(first.year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        mock_bill(mocker, f"M{n:02d}", month_bill(start, end))
        issued = (end + timedelta(days=5)).isoformat()
        listed.append(invoice(f"M{n:02d}", "MonthlyBill", issued))
    return listed[::-1]


def mock_invoices(mocker: AiohttpClientMocker, invoices: list[dict[str, Any]]) -> None:
    """Register a portal listing the given invoices for the meter."""
    mock_login(
        mocker,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(mocker, points=[{"ean": EAN, "type": "Electricity"}])
    mocker.get(INVOICES, json={"data": {"invoices": invoices}})
    mock_advances(mocker)


async def test_a_short_yearly_bill_is_the_year(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """However many days the readings put in it, a yearly bill is the year."""
    mock_bill(portal, "CN2", SHORT)
    # It follows on: only its kind keeps it out.
    mock_bill(portal, "CN1", year_before("14/03/2025"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert bill.attributes["period_start"] == "2025-03-15"
    assert len(bill.attributes["bills"]) == 1
    assert bill.attributes["last_error"] is None
    assert downloads(portal, "CN1") == 0


async def test_an_intermediary_bill_is_part_of_the_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The intermediary bills before a yearly one are its year, VAT included."""
    mock_invoices(
        aioclient_mock,
        [
            invoice("CN2", "YearlyBill", "2026-04-26", due=803.639),
            invoice("IN1", "IntermediaryInvoice", "2025-04-01", due=-154.6065),
            invoice("CN1", "YearlyBill", "2024-02-20"),
        ],
    )
    mock_bill(aioclient_mock, "CN2", SHORT)
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN1", DEARER)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "2278.56"
    # Each bill settles the advances of its own days: their balances add up.
    assert bill.attributes["balance"] == 649.03
    assert bill.attributes["issued"] == "2026-04-26"
    assert bill.attributes["period_start"] == "2024-02-15"
    assert bill.attributes["period_end"] == "2026-01-31"
    assert [b["invoice_type"] for b in bill.attributes["bills"]] == [
        "IntermediaryInvoice",
        "YearlyBill",
    ]
    assert len(bill.attributes["lines"]) == 22
    assert bill.attributes["lines"][0]["start"] == "2024-02-15"
    assert bill.attributes["last_error"] is None
    assert downloads(aioclient_mock, "CN1") == 0


@pytest.mark.parametrize(
    ("due", "read"),
    [
        (-154.6065, -154.6065),
        (803, 803.0),
        (None, None),
        ("803.639", None),
        (True, None),
        # Home Assistant's decoder refuses these, but a price integration's
        # answer, which goes through the same helper, can hold them.
        (float("nan"), None),
        (float("inf"), None),
    ],
)
def test_an_amount_is_a_finite_number(due: Any, read: float | None) -> None:
    """What an invoice asked for is a number or nothing."""
    assert api_billing.invoice({"invoiceId": "CN2", "dueAmount": due}).due == read


async def test_a_bill_without_an_amount_leaves_no_balance(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A balance missing one bill of the year would pass for the year's."""
    mock_invoices(
        aioclient_mock,
        [
            invoice("CN2", "YearlyBill", "2026-04-26", due=None),
            invoice("IN1", "IntermediaryInvoice", "2025-04-01", due=-154.6065),
        ],
    )
    mock_bill(aioclient_mock, "CN2", SHORT)
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "2278.56"
    assert bill.attributes["balance"] is None


async def test_a_bill_of_the_meter_beside_it_does_not_end_the_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The other meter's yearly bill is read before it can end the year.

    Two electricity meters at one address: the other one's yearly bill is
    listed between this one's yearly and intermediary bills.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[
            {"ean": EAN, "type": "Electricity"},
            {"ean": OTHER_EAN, "type": "Electricity"},
        ],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    invoice("CN2", "YearlyBill", "2026-04-26"),
                    invoice("NB1", "YearlyBill", "2025-06-01"),
                    invoice("IN1", "IntermediaryInvoice", "2025-04-01"),
                    invoice("CN1", "YearlyBill", "2024-02-20"),
                ]
            }
        },
    )
    mock_advances(aioclient_mock)
    mock_bill(aioclient_mock, "CN2", SHORT)
    mock_bill(aioclient_mock, "NB1", [row.replace(EAN, OTHER_EAN) for row in DEARER])
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN1", DEARER)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "2278.56"
    assert [b["invoice_type"] for b in bill.attributes["bills"]] == [
        "IntermediaryInvoice",
        "YearlyBill",
    ]
    assert bill.attributes["last_error"] is None


async def test_an_intermediary_bill_after_the_year_waits(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """One newer than any yearly bill belongs to a year not billed yet."""
    mock_invoices(
        aioclient_mock,
        [
            invoice("IN2", "IntermediaryInvoice", "2026-07-01"),
            invoice("CN2", "YearlyBill", "2026-04-26"),
        ],
    )
    mock_bill(aioclient_mock, "IN2", month_bill(date(2026, 2, 1), date(2026, 6, 30)))
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert len(bill.attributes["bills"]) == 1
    assert bill.attributes["last_error"] is None
    assert downloads(aioclient_mock, "IN2") == 0


async def test_bills_that_do_not_follow_on_are_not_added(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A gap in a year is named, and the year before it shows."""
    mock_invoices(
        aioclient_mock,
        [
            invoice("CN2", "YearlyBill", "2026-04-26"),
            invoice("IN1", "IntermediaryInvoice", "2025-04-01"),
            invoice("CN1", "YearlyBill", "2024-02-20"),
        ],
    )
    mock_bill(aioclient_mock, "CN2", SHORT)
    mock_bill(aioclient_mock, "IN1", year_before("13/03/2025"))
    mock_bill(aioclient_mock, "CN1", DEARER)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.29"
    assert bill.attributes["issued"] == "2024-02-20"
    assert bill.attributes["last_error"] == (
        "the bills up to 2026-01-31 were not used: they start on 2025-03-15"
        " and the bill before them ends on 2025-03-13"
    )


async def test_intermediary_bills_alone_show_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A part of a year is not shown as if it were one."""
    mock_invoices(aioclient_mock, [invoice("IN1", "IntermediaryInvoice", "2025-04-01")])
    mock_bill(aioclient_mock, "IN1", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == STATE_UNKNOWN
    assert bill.attributes["lines"] == []
    assert bill.attributes["last_error"] == (
        "no yearly bill closes the intermediary ones yet"
    )
    disagrees = state_of(hass, BILL_DISAGREES)
    assert disagrees.state == STATE_UNKNOWN
    assert disagrees.attributes["last_error"] == "no year billed yet"


async def test_no_yearly_bill_yet_says_so(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Advances alone, as for a new customer: the sensor said nothing of why."""
    mock_invoices(
        aioclient_mock,
        [invoice("FA1", "AdvanceInvoice", "2026-07-30", "Electricity", 100.0)],
    )
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == STATE_UNKNOWN
    assert bill.attributes["last_error"] == "no yearly bill yet"


async def test_monthly_bills_make_a_year_of_twelve(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The last twelve are the year, and the one before is not fetched."""
    mock_invoices(aioclient_mock, mock_months(aioclient_mock, date(2025, 1, 1), 13))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "202.8"
    assert bill.attributes["period_start"] == "2025-02-01"
    assert bill.attributes["period_end"] == "2026-01-31"
    assert len(bill.attributes["bills"]) == 12
    assert bill.attributes["last_error"] is None
    assert downloads(aioclient_mock, "M00") == 0


async def test_eleven_monthly_bills_are_not_a_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Fewer than twelve show nothing, and say how many there are."""
    mock_invoices(aioclient_mock, mock_months(aioclient_mock, date(2025, 1, 1), 11))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == STATE_UNKNOWN
    assert bill.attributes["last_error"] == (
        "the bills up to 2025-11-30 were not used: 11 monthly bills follow on, not 12"
    )


async def test_monthly_bills_after_a_yearly_one(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Until twelve have come, the yearly bill before them is the year."""
    months = mock_months(aioclient_mock, date(2026, 2, 1), 3)
    mock_invoices(aioclient_mock, [*months, invoice("CN2", "YearlyBill", "2026-02-05")])
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.state == "1139.28"
    assert [b["invoice_type"] for b in bill.attributes["bills"]] == ["YearlyBill"]
    assert bill.attributes["last_error"] == (
        "the bills up to 2026-04-30 were not used: 3 monthly bills follow on, not 12"
    )


async def test_the_invoices_are_listed_without_dates(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """Every invoice is listed, however far back the year has to reach."""
    mock_bill(portal, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    queries = [
        dict(url.query)
        for _, url, _, _ in portal.mock_calls
        if str(url).startswith(INVOICES)
    ]
    assert queries == [{"ShowActiveContractsOnly": "false"}]


async def test_a_bill_stored_before_the_year_is_not_shown(
    hass: HomeAssistant, portal: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """A bill kept by an older version is not shown as the year it is not."""
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    hass_storage[BillCoordinator.key_for(entry.entry_id)] = {
        "version": 1,
        "minor_version": 1,
        "key": BillCoordinator.key_for(entry.entry_id),
        "data": {
            "meters": {
                METER_ID: {
                    "card": None,
                    "bill": {"invoice_type": "YearlyBill", "total": 1074.87},
                    "error": None,
                }
            },
            "seen": {},
        },
    }
    portal.clear_requests()
    mock_login(
        portal,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    portal.get(INVOICES, status=HTTPStatus.INTERNAL_SERVER_ERROR)
    portal.get(
        f"{API}/accounts/{ACCOUNT}/delivery-addresses/{ADDRESS}/service-delivery-points",
        json={"data": {"serviceDeliveryPoints": []}},
    )
    await setup(hass, entry)

    bill = state_of(hass, LAST_BILL)
    assert bill.state == STATE_UNKNOWN
    assert bill.attributes["last_error"] == "the portal returned HTTP 500"
    bills = entry.runtime_data.bills
    assert bills is not None
    assert "bill" not in bills.data[METER_ID]


async def test_a_link_off_the_website_is_refused(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A bill is only fetched from the website, whatever the list says."""
    session = aioclient_mock.create_session(hass.loop)
    client = EnecoClient(session, EMAIL, PASSWORD)
    try:
        with pytest.raises(EnecoError, match="not on the Eneco website"):
            await client.async_get_document("https://eneco.be.example/bill.pdf")
    finally:
        await session.close()
    assert aioclient_mock.call_count == 0


async def test_an_oversized_download_is_refused(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Something far larger than a bill is not read into memory whole."""
    monkeypatch.setattr(api, "MAX_DOCUMENT_BYTES", 1000)
    aioclient_mock.get(document("CN2"), content=b"%PDF" + b"0" * 2000)
    session = aioclient_mock.create_session(hass.loop)
    client = EnecoClient(session, EMAIL, PASSWORD)
    try:
        with pytest.raises(EnecoError, match="too large"):
            await client.async_get_document(document("CN2"))
    finally:
        await session.close()


def price_entry(
    hass: HomeAssistant,
    domain: str = "be_electricity_prices",
    key: str = "eneco_bill",
    checks: str = LAST_BILL,
    state: ConfigEntryState = ConfigEntryState.LOADED,
) -> MockConfigEntry:
    """Add an entry of a price integration naming a bill sensor to check."""
    entry = MockConfigEntry(domain=domain, title="Power Flex", data={key: checks})
    entry.add_to_hass(hass)
    entry.mock_state(hass, state)
    return entry


def bill_cost(
    hass: HomeAssistant, answer: Any, domain: str = "be_electricity_prices"
) -> list[ServiceCall]:
    """Register a price integration's bill_cost action answering ``answer``."""
    calls: list[ServiceCall] = []

    async def handler(call: ServiceCall) -> Any:
        calls.append(call)
        if isinstance(answer, Exception):
            raise answer
        return answer

    hass.services.async_register(
        domain, "bill_cost", handler, supports_response=SupportsResponse.ONLY
    )
    return calls


@pytest.mark.parametrize(
    ("domain", "key"),
    [("be_electricity_prices", "eneco_bill"), ("be_gas_prices", "bill_entity")],
)
async def test_the_year_is_held_against_the_entry_checking_it(
    hass: HomeAssistant, portal: AiohttpClientMocker, domain: str, key: str
) -> None:
    """The price entry naming the bill sensor prices the year's days."""
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = price_entry(hass, domain, key)
    calls = bill_cost(hass, {"cost": 1100.0, "covered": True}, domain)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    difference = state_of(hass, BILL_DIFFERENCE)
    assert difference.state == "39.28"
    assert difference.attributes["unit_of_measurement"] == "EUR"
    assert difference.attributes["expected"] == 1100.0
    assert difference.attributes["covered"] is True
    assert difference.attributes["price_entry"] == "Power Flex"
    assert difference.attributes["last_error"] is None
    assert [dict(call.data) for call in calls] == [
        {"entry_id": entry.entry_id, "start": "2025-02-01", "end": "2026-01-31"}
    ]


@pytest.mark.parametrize(
    ("link", "answer", "error", "expected"),
    [
        (None, None, "no electricity or gas price entry checks this bill", None),
        ("other", None, "no electricity or gas price entry checks this bill", None),
        ("unloaded", None, "no electricity or gas price entry checks this bill", None),
        ("bill", None, "Power Flex cannot price a bill: update it", None),
        (
            "bill",
            {"cost": 1100.0, "covered": False},
            "the meter's history does not cover every day of the bill, "
            "or not every day could be priced as billed",
            1100.0,
        ),
        (
            "bill",
            {
                "cost": 1100.0,
                "covered": False,
                "months_on_stand_in_card": ["2025-10", "2025-11"],
                "months_not_read": [],
                "meters_not_read": ["sensor.night", 3],
            },
            "the meter's history does not cover every day of the bill, or not "
            "every day could be priced as billed; no card of its own for 2025-10, "
            "2025-11; the recorder could not read sensor.night",
            1100.0,
        ),
        (
            "bill",
            {
                "cost": 1100.0,
                "covered": False,
                "months_not_read": ["2025-12"],
            },
            "the meter's history does not cover every day of the bill, or not "
            "every day could be priced as billed; the green energy cost card could "
            "not be read for 2025-12",
            1100.0,
        ),
        (
            "bill",
            {"cost": 1100.0, "covered": False, "months_not_read": "2025-12"},
            "the meter's history does not cover every day of the bill, "
            "or not every day could be priced as billed",
            1100.0,
        ),
        (
            "bill",
            {
                "cost": 1100.0,
                "covered": False,
                "network_months_not_read": ["2026-01"],
                "profiles_not_read": ["load 2025", "solar 2025"],
            },
            "the meter's history does not cover every day of the bill, or not "
            "every day could be priced as billed; the network tariff sheet could "
            "not be read for 2026-01; no profile of its own for load 2025, solar 2025",
            1100.0,
        ),
        (
            "bill",
            {"cost": 1100.0, "covered": False, "signing_month_not_read": "2025-05"},
            "the meter's history does not cover every day of the bill, or not "
            "every day could be priced as billed; the card the contract was signed "
            "on could not be read for 2025-05",
            1100.0,
        ),
        (
            "bill",
            {
                "cost": 1100.0,
                "covered": False,
                "months_on_own_card": ["2025-02", "2025-03"],
            },
            "the meter's history does not cover every day of the bill, or not "
            "every day could be priced as billed; the contract terms in force "
            "are not known for 2025-02, 2025-03",
            1100.0,
        ),
        (
            "bill",
            HomeAssistantError("the recorder is busy"),
            "Power Flex did not price the bill: the recorder is busy",
            None,
        ),
        ("bill", {"cost": None}, "Power Flex priced nothing for the bill", None),
        ("bill", {"cost": True}, "Power Flex priced nothing for the bill", None),
        (
            "bill",
            {"cost": float("nan"), "covered": True},
            "Power Flex priced nothing for the bill",
            None,
        ),
        (
            "bill",
            {"cost": float("inf"), "covered": True},
            "Power Flex priced nothing for the bill",
            None,
        ),
    ],
)
async def test_a_year_not_priced_says_why(
    hass: HomeAssistant,
    portal: AiohttpClientMocker,
    link: str | None,
    answer: Any,
    error: str,
    expected: float | None,
) -> None:
    """No difference is shown unless every day of the year was priced."""
    mock_bill(portal, "CN2", ELECTRICITY)
    if link == "other":
        price_entry(hass, checks="sensor.something_else")
    elif link == "unloaded":
        price_entry(hass, state=ConfigEntryState.NOT_LOADED)
        bill_cost(hass, {"cost": 1100.0, "covered": True})
    elif link == "bill":
        price_entry(hass)
        if answer is not None:
            bill_cost(hass, answer)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    difference = state_of(hass, BILL_DIFFERENCE)
    assert difference.state == STATE_UNKNOWN
    assert difference.attributes["last_error"] == error
    assert difference.attributes["expected"] == expected
    # The year itself still shows.
    assert state_of(hass, LAST_BILL).state == "1139.28"


@pytest.mark.parametrize("domain", ["be_gas_prices", "be_electricity_prices"])
@pytest.mark.parametrize("rate", [float("nan"), float("inf"), 0.1])
async def test_a_rate_that_is_no_number_is_not_taken(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, rate: float, domain: str
) -> None:
    """A rate that is not a number would cost the period nothing or all.

    The advance proposed from it would be the contract's minimum or maximum.
    Electricity gives it for each register of the meter.
    """
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    key = "bill_entity" if domain == "be_gas_prices" else "eneco_bill"
    price_entry(hass, domain, key, sensor.entity_id)
    row: dict[str, Any] = (
        {"eur_per_kwh": rate}
        if domain == "be_gas_prices"
        else {"registers": {"single": rate}}
    )

    async def handler(call: ServiceCall) -> Any:
        return {"months": [{"month": "2026-02", **row}]}

    hass.services.async_register(
        domain, "energy_rate", handler, supports_response=SupportsResponse.ONLY
    )
    if rate == 0.1:
        got = await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
        assert got == {"2026-02": rate}
        return
    with pytest.raises(RatesUnavailableError):
        await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")


@pytest.mark.parametrize("how", ["not loaded", "raises", "empty"])
async def test_a_gas_price_entry_that_cannot_answer_is_no_bill_price(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, how: str
) -> None:
    """The entry checking the bill gave no rates: the bill's price stood in.

    On an indexed contract that price is far below what is used now, and the
    advance proposed from it, and sent, far too low.
    """
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    price_entry(
        hass,
        "be_gas_prices",
        "bill_entity",
        sensor.entity_id,
        ConfigEntryState.SETUP_RETRY
        if how == "not loaded"
        else ConfigEntryState.LOADED,
    )

    async def handler(call: ServiceCall) -> Any:
        if how == "raises":
            raise HomeAssistantError("nothing priced yet")
        return {"months": []}

    hass.services.async_register(
        "be_gas_prices", "energy_rate", handler, supports_response=SupportsResponse.ONLY
    )
    with pytest.raises(RatesUnavailableError):
        await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        (
            "signing_month_not_read",
            "2025-05",
            "could not read the card the contract was signed on for 2025-05$",
        ),
        ("signing_month_not_read", None, None),
        ("signing_month_not_read", ["2025-05"], None),
        (
            "months_on_own_card",
            ["2026-02"],
            "does not know the terms the contract was signed at; "
            "type them in its settings$",
        ),
        ("months_on_own_card", [], None),
        ("months_on_own_card", [None, 3], None),
        ("months_on_own_card", "2026-02", None),
    ],
)
async def test_months_off_the_contract_s_terms_are_no_rates(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    key: str,
    value: Any,
    error: str | None,
) -> None:
    """The gas entry did not price the months at the contract's terms.

    It could not read the card the contract was signed on, or nobody holds
    that card and its figures were not typed. The months are then on their
    own cards, a new customer's price, so no rate is taken, as a bill priced
    so is not covered. A value of another kind is no claim.

    Only the second says that the prices given before were no better.
    """
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    price_entry(hass, "be_gas_prices", "bill_entity", sensor.entity_id)

    async def handler(call: ServiceCall) -> Any:
        return {key: value, "months": [{"month": "2026-02", "eur_per_kwh": 0.1}]}

    hass.services.async_register(
        "be_gas_prices", "energy_rate", handler, supports_response=SupportsResponse.ONLY
    )
    if error is None:
        got = await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
        assert got == {"2026-02": 0.1}
        return
    with pytest.raises(RatesUnavailableError, match=error) as raised:
        await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
    assert isinstance(raised.value, UnknownTermsError) is (key == "months_on_own_card")


@pytest.mark.parametrize(
    "registers",
    [
        {"peak": 0.3, "offpeak": 0.2},
        {"single": 0.3, "night": 0.2},
        {"peak": 0.3, "offpeak": 0.3},
        {"single": 0.3},
        ["single"],
        {},
    ],
)
async def test_electricity_on_more_than_one_register_keeps_the_bill_price(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, registers: Any
) -> None:
    """A meter priced differently per register has no one price for it all.

    The bill's own price then stands. One priced the same on each has one,
    and a row without its registers none.
    """
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    price_entry(hass, checks=sensor.entity_id)

    async def handler(call: ServiceCall) -> Any:
        return {"months": [{"month": "2026-02", "registers": registers}]}

    hass.services.async_register(
        "be_electricity_prices",
        "energy_rate",
        handler,
        supports_response=SupportsResponse.ONLY,
    )
    if isinstance(registers, dict) and set(registers.values()) == {0.3}:
        got = await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
        assert got == {"2026-02": 0.3}
        return
    if len(registers) == 2:
        got = await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
        assert got is None
        return
    with pytest.raises(RatesUnavailableError, match="no price"):
        await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")


@pytest.mark.parametrize("domain", ["be_electricity_prices", "be_gas_prices"])
async def test_a_period_before_a_contract_change_keeps_the_bill_price(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, domain: str
) -> None:
    """The electricity entry prices no month before the change it recorded.

    The bill's own price then stands for the period. Gas refusing the same
    is still an error.
    """
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    key = "bill_entity" if domain == "be_gas_prices" else "eneco_bill"
    price_entry(hass, domain, key, sensor.entity_id)

    async def handler(call: ServiceCall) -> Any:
        raise ServiceValidationError(
            translation_domain=domain,
            translation_key="window_before_switch",
            translation_placeholders={"switched": "2026-06-15"},
        )

    hass.services.async_register(
        domain, "energy_rate", handler, supports_response=SupportsResponse.ONLY
    )
    if domain == "be_electricity_prices":
        got = await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
        assert got is None
        return
    with pytest.raises(RatesUnavailableError):
        await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")


async def test_no_gas_price_entry_leaves_the_bill_price(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """With no entry checking the bill, the bill's own price is the design."""
    unique_id = f"{EAN}_last_bill"
    entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    assert await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31") is None


async def test_the_difference_goes_with_the_other_bill_sensors(
    hass: HomeAssistant,
    portal: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """Turning bills off takes the difference sensor away too."""
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)
    assert entity_registry.async_get(BILL_DIFFERENCE) is not None

    assert entity_registry.async_get(BILL_DISAGREES) is not None

    hass.config_entries.async_update_entry(entry, options={CONF_READ_BILLS: False})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entity_registry.async_get(BILL_DIFFERENCE) is None
    assert entity_registry.async_get(BILL_DISAGREES) is None


def bill_check(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    count: str | None,
    lines: list[dict[str, Any]] | None = None,
    period: tuple[str, str] | None = None,
) -> str:
    """Give the price entry a Bill check sensor counting ``count`` lines off.

    ``period`` is the year the check is of, as the price entries copy it
    from the bill sensor.
    """
    check = er.async_get(hass).async_get_or_create(
        "sensor", entry.domain, f"{entry.entry_id}_bill_check", config_entry=entry
    )
    attributes: dict[str, Any] = {"lines": lines or []}
    if period is not None:
        attributes |= {"period_start": period[0], "period_end": period[1]}
    if count is not None:
        hass.states.async_set(check.entity_id, count, attributes)
    return check.entity_id


def off(
    priced: Any, label: str = "Conso. simple", status: str = "off"
) -> dict[str, Any]:
    """Return a line of the Bill check: the bill's 334,51 kWh at 0,1735."""
    return {
        "label": label,
        "section": "energy",
        "start": "2025-02-01",
        "end": "2025-03-31",
        "billed": 0.1735,
        "priced": priced,
        "status": status,
    }


# The year of the tests costs 1139.28: the threshold is 1% of it, 11.39. A
# cent a kWh off on its first line, 334,51 kWh at 6% VAT, is 3.55 EUR.
@pytest.mark.parametrize(
    ("cost", "covered", "count", "lines", "state", "error", "eur"),
    [
        (1139.28, True, "0", [], "off", None, 0.0),
        (1127.89, True, "0", [], "off", None, 0.0),
        (1127.88, True, "0", [], "on", None, 0.0),
        (1150.67, True, "0", [], "off", None, 0.0),
        (1150.68, True, "0", [], "on", None, 0.0),
        (1139.28, True, "1", [off(0.1835)], "off", None, 3.55),
        (1139.28, True, "1", [off(0.1635)], "off", None, 3.55),
        (1139.28, True, "1", [off(0.2135)], "on", None, 14.18),
        (1139.28, True, "1", [off([0.18, 0.19])], "off", None, 2.3),
        (1139.28, True, "1", [off([0.15, 0.16])], "off", None, 4.79),
        (1139.28, True, "1", [off(0.1835, label="Elsewhere")], "on", None, None),
        (1139.28, True, "0", [off(0.5, status="ok")], "off", None, 0.0),
        (
            1100.0,
            False,
            "0",
            [],
            STATE_UNKNOWN,
            "the meter's history does not cover every day of the bill, "
            "or not every day could be priced as billed",
            0.0,
        ),
        (1100.0, False, "1", [off(0.2135)], "on", None, 14.18),
        (
            1100.0,
            False,
            "1",
            [off(0.1835)],
            STATE_UNKNOWN,
            "the meter's history does not cover every day of the bill, "
            "or not every day could be priced as billed",
            3.55,
        ),
        (
            1139.28,
            True,
            None,
            None,
            STATE_UNKNOWN,
            "the price entry's Bill check has not checked this year yet",
            None,
        ),
        (1100.0, True, None, None, "on", None, None),
        (
            1139.28,
            True,
            "unknown",
            [],
            STATE_UNKNOWN,
            "the price entry's Bill check has not checked this year yet",
            None,
        ),
    ],
)
async def test_the_bill_disagrees_by_what_it_moves(
    hass: HomeAssistant,
    portal: AiohttpClientMocker,
    cost: float,
    covered: bool,
    count: str | None,
    lines: list[dict[str, Any]] | None,
    state: str,
    error: str | None,
    eur: float | None,
) -> None:
    """Lines off count by what they move the bill, the total by its gap.

    Both from 5 EUR or 1% of the bill, whichever is more. A line the bill
    does not hold cannot be weighed, and is not taken for a small one.
    """
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = price_entry(hass)
    bill_check(hass, entry, count, lines)
    bill_cost(hass, {"cost": cost, "covered": covered})
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    disagrees = state_of(hass, BILL_DISAGREES)
    assert disagrees.state == state
    assert disagrees.attributes["device_class"] == "problem"
    assert disagrees.attributes["last_error"] == error
    assert disagrees.attributes["threshold"] == 11.39
    assert disagrees.attributes["lines_off_eur"] == eur


async def test_the_bill_disagrees_follows_the_bill_check(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """A line found off later turns it on without waiting for a bill read."""
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = price_entry(hass)
    check = bill_check(hass, entry, "0")
    bill_cost(hass, {"cost": 1139.28, "covered": True})
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))
    assert state_of(hass, BILL_DISAGREES).state == "off"

    hass.states.async_set(check, "1", {"lines": [off(0.2135)]})
    await hass.async_block_till_done()
    disagrees = state_of(hass, BILL_DISAGREES)
    assert disagrees.state == "on"
    assert disagrees.attributes["lines_off"] == [
        {
            "label": "Conso. simple",
            "start": "2025-02-01",
            "end": "2025-03-31",
            "eur": 14.18,
        }
    ]


async def test_a_bill_unchecked_cannot_disagree(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """With no price entry checking the bill, nothing can be told."""
    mock_bill(portal, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    disagrees = state_of(hass, BILL_DISAGREES)
    assert disagrees.state == STATE_UNKNOWN
    assert disagrees.attributes["last_error"] == (
        "no electricity or gas price entry checks this bill"
    )


def test_the_threshold_is_five_euro_or_one_percent() -> None:
    """Five euro up to a 500 EUR bill, then a hundredth of it."""
    assert threshold(100.0) == 5.0
    assert threshold(500.0) == 5.0
    assert threshold(1139.28) == pytest.approx(11.3928)


async def test_a_card_not_read_keeps_the_last_and_the_bills_go_on(
    hass: HomeAssistant, portal: AiohttpClientMocker
) -> None:
    """The card only shows on its own sensor.

    Its call failing cost the meter that day's bills and advance, and kept
    the cache of bills read from ever being trimmed.
    """
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)
    assert state_of(hass, TARIFF_CARD).state == "012210"
    bills = entry.runtime_data.bills
    assert bills is not None

    with patch.object(
        bills.client,
        "async_get_tariff_card",
        side_effect=EnecoConnectionError("the portal returned HTTP 500"),
    ):
        await bills.async_refresh()
        await hass.async_block_till_done()

    card = state_of(hass, TARIFF_CARD)
    assert card.state == "012210"
    assert card.attributes["last_error"] == (
        "the tariff card was not read: the portal returned HTTP 500"
    )
    assert state_of(hass, LAST_BILL).attributes["last_error"] is None


@pytest.mark.parametrize(
    ("method", "answer", "error"),
    [
        ("async_get_tariff_card", None, "the contract names no tariff card"),
        ("async_get_delivery_points", [], "the address no longer lists the meter"),
    ],
)
async def test_a_card_answered_without_one_keeps_the_last(
    hass: HomeAssistant,
    portal: AiohttpClientMocker,
    method: str,
    answer: Any,
    error: str,
) -> None:
    """An answer naming no card is a card not read, not a card gone.

    The sensor went unknown with no reason in its last_error.
    """
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)
    assert state_of(hass, TARIFF_CARD).state == "012210"
    bills = entry.runtime_data.bills
    assert bills is not None

    with patch.object(bills.client, method, return_value=answer):
        await bills.async_refresh()
        await hass.async_block_till_done()

    card = state_of(hass, TARIFF_CARD)
    assert card.state == "012210"
    assert card.attributes["last_error"] == error


@pytest.mark.parametrize("refused", [True, False])
async def test_a_refused_sign_in_on_the_bills_asks_for_the_password(
    hass: HomeAssistant, portal: AiohttpClientMocker, refused: bool
) -> None:
    """A login whose meters submit nothing only signs in for its bills.

    The refusal then reached nobody who could ask for a new password, and
    the bills failed every day without a word. Any other sign in failure
    passes by itself, as it did before, without asking for the password.
    """
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = bills_entry(hass, **{CONF_READ_BILLS: True})
    await setup(hass, entry)
    bills = entry.runtime_data.bills
    assert bills is not None

    async def lapsed(*args: Any) -> None:
        # The token lapsed: the next call signs in again.
        bills.client._token = None  # noqa: SLF001
        if refused:
            raise api.EnecoRefusedError("Authentication failed")
        raise EnecoAuthError("the portal returned no access token")

    with patch.object(bills.client, "_async_okta_session_token", lapsed):
        bills.client._token = None  # noqa: SLF001
        await bills.async_refresh()
        await hass.async_block_till_done()

    assert not bills.last_update_success
    assert bool(list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))) is refused


def billed(entry: dict[str, Any], start: str, end: str) -> dict[str, Any]:
    """Return an entry of the invoice list billing ``start`` to the day before ``end``."""
    return entry | {
        "invoicingPeriodStartDate": f"{start}T00:00:00+00:00",
        "invoicingPeriodEndDate": f"{end}T00:00:00+00:00",
    }


NEXT_YEAR = [
    row.replace("31/01/2026", "31/01/2027")
    .replace("01/02/2025", "01/02/2026")
    .replace("31/03/2025", "31/03/2026")
    .replace("01/04/2025", "01/04/2026")
    for row in ELECTRICITY
]


@pytest.mark.parametrize("issued", ["2026-05-10", None])
async def test_bills_are_ordered_by_the_days_they_bill(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, issued: str | None
) -> None:
    """An intermediary bill issued after its yearly one, or with no date.

    Ordered by when they were issued, it came first, was set aside as part
    of a year not billed yet, and the year shown was the yearly bill's own
    days, with no error.
    """
    late = billed(
        invoice("IN1", "IntermediaryInvoice", issued or "2000-01-01"),
        "2024-02-15",
        "2025-03-15",
    )
    if issued is None:
        late["invoiceDate"] = None
    mock_invoices(
        aioclient_mock,
        [
            late,
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-03-15", "2026-02-01"
            ),
            billed(
                invoice("CN1", "YearlyBill", "2024-02-20"), "2023-02-15", "2024-02-15"
            ),
        ],
    )
    mock_bill(aioclient_mock, "CN2", SHORT)
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2024-02-15"
    assert bill.attributes["period_end"] == "2026-01-31"
    assert bill.attributes["last_error"] is None


async def test_a_bill_issued_late_does_not_hide_the_newest_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The intermediary of the year before came first and broke the newest one."""
    mock_invoices(
        aioclient_mock,
        [
            billed(
                invoice("CN3", "YearlyBill", "2027-04-20"), "2026-02-01", "2027-02-01"
            ),
            billed(
                invoice("IN1", "IntermediaryInvoice", "2026-05-10"),
                "2024-02-15",
                "2025-03-15",
            ),
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-03-15", "2026-02-01"
            ),
        ],
    )
    mock_bill(aioclient_mock, "CN3", NEXT_YEAR)
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN2", SHORT)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2026-02-01"
    assert bill.attributes["period_end"] == "2027-01-31"
    assert bill.attributes["last_error"] is None


async def test_an_older_year_issued_late_is_not_the_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A bill of the year before, issued after the newest one, was shown."""
    mock_invoices(
        aioclient_mock,
        [
            billed(
                invoice("CN1B", "YearlyBill", "2026-06-01"), "2024-02-15", "2025-02-01"
            ),
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-02-01", "2026-02-01"
            ),
        ],
    )
    mock_bill(aioclient_mock, "CN1B", year_before("31/01/2025"))
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_end"] == "2026-01-31"
    assert bill.attributes["last_error"] is None


async def test_a_bill_with_no_document_is_named(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Left out of the list before anything looked at it, it went unsaid.

    An intermediary bill with no PDF gave a year short of it with no error,
    where one that would not download is named.
    """
    mock_invoices(
        aioclient_mock,
        [
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-03-15", "2026-02-01"
            ),
            billed(
                invoice("IN1", "IntermediaryInvoice", "2025-03-20"),
                "2024-02-15",
                "2025-03-15",
            )
            | {"documents": []},
            billed(
                invoice("CN1", "YearlyBill", "2024-02-20"), "2023-02-15", "2024-02-15"
            ),
        ],
    )
    mock_bill(aioclient_mock, "CN2", SHORT)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2025-03-15"
    assert bill.attributes["last_error"] == (
        "the bill of 2025-03-20 was not read: it has no document"
    )


async def test_an_unreadable_bill_of_two_meters_is_no_ones(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """With two meters of one energy, only the EAN a bill prints says whose.

    One whose PDF would not read may be either meter's. Taken as this one's,
    the other meter's yearly bill ended this year with no error. Billing days
    this year's bills bill, it can only be the other meter's.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[
            {"ean": EAN, "type": "Electricity"},
            {"ean": OTHER_EAN, "type": "Electricity"},
        ],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    billed(
                        invoice("CN2", "YearlyBill", "2026-04-26"),
                        "2025-03-15",
                        "2026-02-01",
                    ),
                    billed(
                        invoice("NB1", "YearlyBill", "2025-06-01"),
                        "2025-02-01",
                        "2026-02-01",
                    ),
                    billed(
                        invoice("IN1", "IntermediaryInvoice", "2025-04-01"),
                        "2024-02-15",
                        "2025-03-15",
                    ),
                    billed(
                        invoice("CN1", "YearlyBill", "2024-02-20"),
                        "2023-02-15",
                        "2024-02-15",
                    ),
                ]
            }
        },
    )
    mock_advances(aioclient_mock)
    mock_bill(aioclient_mock, "CN2", SHORT)
    unreadable_pdf(aioclient_mock, "NB1")
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN1", DEARER)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert [b["invoice_type"] for b in bill.attributes["bills"]] == [
        "IntermediaryInvoice",
        "YearlyBill",
    ]
    assert bill.attributes["last_error"] is None


@pytest.mark.parametrize("same", [False, True])
async def test_a_bill_check_of_another_year_is_not_weighed(
    hass: HomeAssistant, portal: AiohttpClientMocker, same: bool
) -> None:
    """Until the price entry checks the year shown, its lines are of another.

    A line off in that other year matched none of this one, could not be
    weighed, and made a year priced exactly as billed a problem. A check of
    the year shown is weighed as ever.
    """
    mock_bill(portal, "CN2", ELECTRICITY)
    entry = price_entry(hass)
    if same:
        line = off(0.30)
        period = ("2025-02-01", "2026-01-31")
    else:
        line = off(0.1737) | {"start": "2024-02-01", "end": "2024-03-31"}
        period = ("2024-02-01", "2025-01-31")
    bill_check(hass, entry, "1", [line], period)
    bill_cost(hass, {"cost": 1139.28, "covered": True})
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    disagrees = state_of(hass, BILL_DISAGREES)
    if same:
        assert disagrees.state == "on"
        assert disagrees.attributes["lines_off_eur"] > 0
    else:
        assert disagrees.state == STATE_UNKNOWN
        assert disagrees.attributes["last_error"] == (
            "the price entry's Bill check has not checked this year yet"
        )


def test_an_undated_bill_is_named_as_one() -> None:
    """It was named the bill of None."""
    undated = api_billing.invoice({"invoiceId": "X1", "invoiceType": "YearlyBill"})
    assert not_read(undated, "it has no document") == (
        "an undated bill was not read: it has no document"
    )


@pytest.mark.parametrize("dated", [True, False])
async def test_an_unreadable_bill_of_its_own_still_ends_the_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, dated: bool
) -> None:
    """This meter's bill of the year before, its PDF unreadable, two meters.

    Passed over, the year ran on into older bills and the newest was lost.
    Ending where the year starts, or with no days to go by, it is what
    closes it once this meter's next bill does not follow on.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[
            {"ean": EAN, "type": "Electricity"},
            {"ean": OTHER_EAN, "type": "Electricity"},
        ],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    billed(
                        invoice("CN2", "YearlyBill", "2026-04-26"),
                        "2025-02-01",
                        "2026-02-01",
                    ),
                    billed(
                        invoice("BAD", "YearlyBill", "2025-04-26"),
                        "2024-02-01",
                        "2025-02-01",
                    )
                    | ({} if dated else {"invoicingPeriodEndDate": None}),
                    billed(
                        invoice("IN0", "IntermediaryInvoice", "2025-03-20"),
                        "2023-02-15",
                        "2024-02-01",
                    ),
                    billed(
                        invoice("CN0", "YearlyBill", "2024-04-26"),
                        "2022-02-15",
                        "2023-02-15",
                    ),
                ]
            }
        },
    )
    mock_advances(aioclient_mock)
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    unreadable_pdf(aioclient_mock, "BAD")
    mock_bill(aioclient_mock, "IN0", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN0", year_before("31/01/2025"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2025-02-01"
    assert bill.attributes["last_error"] is None


async def test_an_old_bill_with_no_document_is_no_error_for_two_meters(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Whose it is cannot be told, and it is past the year: nothing to say.

    A meter with no older bill of its own reads on to the end of the list,
    and each day named an old bill with no PDF.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[
            {"ean": EAN, "type": "Electricity"},
            {"ean": OTHER_EAN, "type": "Electricity"},
        ],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    invoice("CN2", "YearlyBill", "2026-04-26"),
                    invoice("OLD", "YearlyBill", "2019-06-01") | {"documents": []},
                ]
            }
        },
    )
    mock_advances(aioclient_mock)
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2025-02-01"
    assert bill.attributes["last_error"] is None


async def test_an_intermediary_comes_before_a_bill_ending_the_same_day(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The other meter's unreadable bill ending the day this one's does.

    Issued later, it came first, seemed to close the year where it begins,
    and the year was the yearly bill without its intermediary, unsaid.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[
            {"ean": EAN, "type": "Electricity"},
            {"ean": OTHER_EAN, "type": "Electricity"},
        ],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    billed(
                        invoice("CN2", "YearlyBill", "2026-04-26"),
                        "2025-03-15",
                        "2026-02-01",
                    ),
                    billed(
                        invoice("NB1", "ClosingBill", "2025-04-10"),
                        "2024-06-01",
                        "2025-03-15",
                    ),
                    billed(
                        invoice("IN1", "IntermediaryInvoice", "2025-03-20"),
                        "2024-02-15",
                        "2025-03-15",
                    ),
                    billed(
                        invoice("CN1", "YearlyBill", "2024-02-20"),
                        "2023-02-15",
                        "2024-02-15",
                    ),
                ]
            }
        },
    )
    mock_advances(aioclient_mock)
    mock_bill(aioclient_mock, "CN2", SHORT)
    unreadable_pdf(aioclient_mock, "NB1")
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN1", DEARER)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert [b["invoice_type"] for b in bill.attributes["bills"]] == [
        "IntermediaryInvoice",
        "YearlyBill",
    ]
    assert bill.attributes["last_error"] is None


async def test_a_bill_not_downloaded_of_two_meters_still_ends_the_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """With two meters of one energy, whose bill it is waits on its PDF.

    One that would not download was passed over, so the bill of the year
    before ended nothing, and a year two years old was shown.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[
            {"ean": EAN, "type": "Electricity"},
            {"ean": OTHER_EAN, "type": "Electricity"},
        ],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    billed(
                        invoice("CN3", "YearlyBill", "2026-04-26"),
                        "2025-02-01",
                        "2026-02-01",
                    ),
                    billed(
                        invoice("CN2", "YearlyBill", "2025-03-01"),
                        "2024-02-15",
                        "2025-02-01",
                    ),
                    billed(
                        invoice("IN1", "IntermediaryInvoice", "2024-03-01"),
                        "2023-06-01",
                        "2024-02-15",
                    ),
                    billed(
                        invoice("CN1", "YearlyBill", "2023-07-20"),
                        "2022-06-01",
                        "2023-06-01",
                    ),
                ]
            }
        },
    )
    mock_advances(aioclient_mock)
    mock_bill(aioclient_mock, "CN3", ELECTRICITY)
    aioclient_mock.get(document("CN2"), status=HTTPStatus.INTERNAL_SERVER_ERROR)
    mock_bill(aioclient_mock, "IN1", year_before("14/02/2024"))
    mock_bill(aioclient_mock, "CN1", year_before("31/01/2025"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2025-02-01"
    assert bill.attributes["last_error"].startswith(
        "the bill of 2025-03-01 was not read"
    )


@pytest.mark.parametrize("broken", ["unreadable", "500"])
async def test_the_other_meters_intermediary_does_not_reopen_the_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, broken: str
) -> None:
    """This meter's bill of the year before unread, the other's ending with it.

    Its intermediary ending that day too kept the unread bill from closing
    the year, which then ran on into this meter's older bills and was lost.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        points=[
            {"ean": EAN, "type": "Electricity"},
            {"ean": OTHER_EAN, "type": "Electricity"},
        ],
    )
    aioclient_mock.get(
        INVOICES,
        json={
            "data": {
                "invoices": [
                    billed(
                        invoice("CN2", "YearlyBill", "2026-04-26"),
                        "2025-02-01",
                        "2026-02-01",
                    ),
                    billed(
                        invoice("CN1", "YearlyBill", "2025-02-20"),
                        "2024-06-01",
                        "2025-02-01",
                    ),
                    billed(
                        invoice("OI", "IntermediaryInvoice", "2025-02-10"),
                        "2024-02-15",
                        "2025-02-01",
                    ),
                    billed(
                        invoice("IN0", "IntermediaryInvoice", "2024-06-10"),
                        "2023-06-01",
                        "2024-06-01",
                    ),
                ]
            }
        },
    )
    mock_advances(aioclient_mock)
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    if broken == "500":
        aioclient_mock.get(document("CN1"), status=HTTPStatus.INTERNAL_SERVER_ERROR)
    else:
        unreadable_pdf(aioclient_mock, "CN1")
    mock_bill(
        aioclient_mock,
        "OI",
        [row.replace(EAN, OTHER_EAN) for row in year_before("31/01/2025")],
    )
    mock_bill(aioclient_mock, "IN0", year_before("31/05/2024"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["issued"] == "2026-04-26"
    assert bill.attributes["period_start"] == "2025-02-01"


def unreadable_pdf(mocker: AiohttpClientMocker, identifier: str) -> None:
    """Serve a bill the way the website does, as a PDF that will not read."""
    url = document(identifier)
    slashed = url.replace(f"/{identifier}?", f"/{identifier}/?")
    mocker.get(
        url,
        status=HTTPStatus.PERMANENT_REDIRECT,
        headers={"Location": slashed.removeprefix("https://eneco.be")},
    )
    mocker.get(slashed, content=b"%PDF-1.4\nbroken\n")


def shared_portal(
    mocker: AiohttpClientMocker, shared: bool, invoices: list[Any]
) -> None:
    """Register the meter's invoices, with a second meter of its energy if shared."""
    mock_login(
        mocker,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    points = [{"ean": EAN, "type": "Electricity"}]
    if shared:
        points.append({"ean": OTHER_EAN, "type": "Electricity"})
    mock_discovery(mocker, points=points)
    mocker.get(INVOICES, json={"data": {"invoices": invoices}})
    mock_advances(mocker)


@pytest.mark.parametrize("shared", [False, True])
async def test_an_unreadable_monthly_bill_of_two_meters_is_named(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, shared: bool
) -> None:
    """15 monthly bills of this meter, the third newest unreadable.

    With two meters it was taken for what closed the year, and two months
    were shown as one, with nothing said.
    """
    listed = []
    first = date(2024, 9, 1)
    for n in range(15):
        month = first.month - 1 + n
        start = date(first.year + month // 12, month % 12 + 1, 1)
        month += 1
        nxt = date(first.year + month // 12, month % 12 + 1, 1)
        end = nxt - timedelta(days=1)
        ident = f"M{n:02d}"
        if n == 12:
            unreadable_pdf(aioclient_mock, ident)
        else:
            mock_bill(aioclient_mock, ident, month_bill(start, end))
        listed.append(
            billed(
                invoice(ident, "MonthlyBill", (end + timedelta(days=5)).isoformat()),
                start.isoformat(),
                nxt.isoformat(),
            )
        )
    shared_portal(aioclient_mock, shared, listed[::-1])
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert len(bill.attributes["bills"]) == 12
    assert bill.attributes["last_error"].startswith("the bill of 2025-10-05")


@pytest.mark.parametrize("shared", [False, True])
async def test_an_unreadable_intermediary_of_two_meters_is_named(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, shared: bool
) -> None:
    """The year's intermediary unreadable: the year is shown without it.

    With two meters it was passed over with nothing said.
    """
    shared_portal(
        aioclient_mock,
        shared,
        [
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-03-15", "2026-02-01"
            ),
            billed(
                invoice("IN1", "IntermediaryInvoice", "2025-04-01"),
                "2024-02-15",
                "2025-03-15",
            ),
            billed(
                invoice("CN1", "YearlyBill", "2024-02-20"), "2023-02-15", "2024-02-15"
            ),
        ],
    )
    mock_bill(aioclient_mock, "CN2", SHORT)
    unreadable_pdf(aioclient_mock, "IN1")
    mock_bill(aioclient_mock, "CN1", DEARER)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2025-03-15"
    assert bill.attributes["last_error"].startswith("the bill of 2025-04-01")


@pytest.mark.parametrize("after", ["yearly", "nothing", "intermediary"])
async def test_an_unreadable_yearly_bill_of_no_days_only_closes_the_year(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, after: str
) -> None:
    """A yearly bill the list gives no days can only close the year.

    Named as possibly missing from it, it set an error every day on a year
    that was right.
    """
    listed = [
        billed(invoice("CN2", "YearlyBill", "2026-04-26"), "2025-02-01", "2026-02-01"),
        billed(invoice("BAD", "YearlyBill", "2025-04-26"), "2024-02-01", "2025-02-01")
        | {"invoicingPeriodEndDate": None},
    ]
    if after == "yearly":
        listed.append(
            billed(
                invoice("CN1", "YearlyBill", "2024-04-26"), "2023-02-15", "2024-02-15"
            )
        )
        mock_bill(aioclient_mock, "CN1", older_than_a_year_before("14/02/2024"))
    elif after == "intermediary":
        listed.append(
            billed(
                invoice("IN0", "IntermediaryInvoice", "2024-03-20"),
                "2023-02-15",
                "2024-02-01",
            )
        )
        mock_bill(aioclient_mock, "IN0", older_than_a_year_before("31/01/2024"))
    shared_portal(aioclient_mock, True, listed)
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    unreadable_pdf(aioclient_mock, "BAD")
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2025-02-01"
    assert bill.attributes["last_error"] is None


def older_than_a_year_before(end: str) -> list[str]:
    """Return the bill of the tests moved two years back, ending on ``end``."""
    return [
        row.replace("01/02/2025", "15/02/2023")
        .replace("31/03/2025", "31/03/2023")
        .replace("01/04/2025", "01/04/2023")
        .replace("31/01/2026", end)
        for row in ELECTRICITY
    ]


@pytest.mark.parametrize("how", ["unreadable", "failed"])
@pytest.mark.parametrize("kind", ["YearlyBill", "IntermediaryInvoice"])
async def test_a_monthly_meter_passes_over_the_other_meters_bad_bill(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, how: str, kind: str
) -> None:
    """This meter billed monthly, the other's bill of another kind unreadable.

    Taken as this meter's, it broke the run of monthly bills, and the year
    was lost every day.
    """
    listed = []
    first = date(2024, 9, 1)
    for n in range(14):
        month = first.month - 1 + n
        start = date(first.year + month // 12, month % 12 + 1, 1)
        month += 1
        nxt = date(first.year + month // 12, month % 12 + 1, 1)
        end = nxt - timedelta(days=1)
        ident = f"M{n:02d}"
        mock_bill(aioclient_mock, ident, month_bill(start, end))
        listed.append(
            billed(
                invoice(ident, "MonthlyBill", (end + timedelta(days=5)).isoformat()),
                start.isoformat(),
                nxt.isoformat(),
            )
        )
    listed.append(
        billed(invoice("OTHER", kind, "2025-06-20"), "2024-11-01", "2025-06-01")
    )
    if how == "unreadable":
        unreadable_pdf(aioclient_mock, "OTHER")
    else:
        aioclient_mock.get(document("OTHER"), status=HTTPStatus.INTERNAL_SERVER_ERROR)
    listed.sort(key=lambda i: i["invoicingPeriodEndDate"], reverse=True)
    shared_portal(aioclient_mock, True, listed)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert len(bill.attributes["bills"]) == 12


@pytest.mark.parametrize("other_later", [True, False])
async def test_an_intermediary_of_the_other_meter_beside_this_ones_is_unsaid(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, other_later: bool
) -> None:
    """Both meters changed product on one day; the other's PDF is unreadable.

    This meter's own intermediary follows on: its year is whole. The other's
    was named or not depending on which was issued first.
    """
    shared_portal(
        aioclient_mock,
        True,
        [
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-03-15", "2026-02-01"
            ),
            billed(
                invoice(
                    "OIN",
                    "IntermediaryInvoice",
                    "2025-04-02" if other_later else "2025-03-30",
                ),
                "2024-02-15",
                "2025-03-15",
            ),
            billed(
                invoice("IN1", "IntermediaryInvoice", "2025-04-01"),
                "2024-02-15",
                "2025-03-15",
            ),
            billed(
                invoice("CN1", "YearlyBill", "2024-02-20"), "2023-02-15", "2024-02-15"
            ),
        ],
    )
    mock_bill(aioclient_mock, "CN2", SHORT)
    unreadable_pdf(aioclient_mock, "OIN")
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN1", older_than_a_year_before("14/02/2024"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2024-02-15"
    assert bill.attributes.get("last_error") is None


@pytest.mark.parametrize("shared", [False, True])
async def test_an_intermediary_of_no_days_stays_named(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, shared: bool
) -> None:
    """With no days it can be anywhere in time, so one joining after says nothing.

    A bill of this meter joining the year after it took its name away, and
    the gap it may leave went unsaid, where one meter names it.
    """
    listed = [
        billed(invoice("CN2", "YearlyBill", "2026-04-26"), "2025-03-15", "2026-02-01"),
        billed(
            invoice("OLD", "IntermediaryInvoice", "2025-06-01"),
            "2024-01-01",
            "2024-02-15",
        )
        | {"invoicingPeriodEndDate": None},
        billed(
            invoice("IN1", "IntermediaryInvoice", "2025-04-01"),
            "2024-02-15",
            "2025-03-15",
        ),
        billed(invoice("CN1", "YearlyBill", "2024-01-05"), "2023-02-15", "2024-01-01"),
    ]
    shared_portal(aioclient_mock, shared, listed)
    mock_bill(aioclient_mock, "CN2", SHORT)
    unreadable_pdf(aioclient_mock, "OLD")
    mock_bill(aioclient_mock, "IN1", year_before("14/03/2025"))
    mock_bill(aioclient_mock, "CN1", older_than_a_year_before("31/12/2023"))
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["last_error"].startswith("the bill of 2025-06-01")


async def test_a_disabled_gas_price_entry_leaves_the_bill_price(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Disabled by the user, it was taken for one failing, for good.

    And a disabled one listed before a loaded one naming the same bill hid
    the loaded one.
    """
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    disabled = price_entry(
        hass,
        "be_gas_prices",
        "bill_entity",
        sensor.entity_id,
        ConfigEntryState.NOT_LOADED,
    )
    hass.config_entries.async_update_entry(disabled, options={})
    disabled.disabled_by = ConfigEntryDisabler.USER
    assert await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31") is None

    price_entry(hass, "be_gas_prices", "bill_entity", sensor.entity_id)

    async def handler(call: ServiceCall) -> Any:
        return {"months": [{"month": "2026-02", "eur_per_kwh": 0.1}]}

    hass.services.async_register(
        "be_gas_prices", "energy_rate", handler, supports_response=SupportsResponse.ONLY
    )
    got = await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
    assert got == {"2026-02": 0.1}


async def test_why_a_gas_price_entry_gave_no_rates_is_said(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Only "gave no rates" was said, the entry's own reason left in a debug log."""
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    price_entry(hass, "be_gas_prices", "bill_entity", sensor.entity_id)

    async def handler(call: ServiceCall) -> Any:
        raise HomeAssistantError("the window starts before the product switch")

    hass.services.async_register(
        "be_gas_prices", "energy_rate", handler, supports_response=SupportsResponse.ONLY
    )
    with pytest.raises(RatesUnavailableError, match="before the product switch"):
        await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")


@pytest.mark.parametrize("newest", [False, True])
async def test_a_bill_of_two_meters_with_no_document_is_named(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, newest: bool
) -> None:
    """The year's intermediary, or the newest yearly bill, has no PDF.

    With two meters of one energy it was passed over before anything looked
    at it, and the year short of it went unsaid, where one meter names it.
    """
    if newest:
        listed = [
            billed(
                invoice("CN3", "YearlyBill", "2026-11-20"), "2026-02-01", "2026-11-01"
            )
            | {"documents": []},
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-02-01", "2026-02-01"
            ),
        ]
        mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    else:
        listed = [
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-03-15", "2026-02-01"
            ),
            billed(
                invoice("IN1", "IntermediaryInvoice", "2025-04-01"),
                "2024-02-15",
                "2025-03-15",
            )
            | {"documents": []},
            billed(
                invoice("CN1", "YearlyBill", "2024-02-20"), "2023-02-15", "2024-02-15"
            ),
        ]
        mock_bill(aioclient_mock, "CN2", SHORT)
        mock_bill(aioclient_mock, "CN1", DEARER)
    shared_portal(aioclient_mock, True, listed)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    issued = "2026-11-20" if newest else "2025-04-01"
    assert bill.attributes["last_error"].startswith(
        f"the bill of {issued} was not read"
    )


async def test_an_unread_bill_of_two_meters_says_it_may_be_the_others(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Two meters billed the same days; the other's bill has no PDF yet.

    Named as this meter's, it read as a fault on a meter whose year was
    whole: which meter it is cannot be told, and the error says so.
    """
    shared_portal(
        aioclient_mock,
        True,
        [
            billed(
                invoice("CNB", "YearlyBill", "2026-04-27"), "2025-02-01", "2026-02-01"
            )
            | {"documents": []},
            billed(
                invoice("CN2", "YearlyBill", "2026-04-26"), "2025-02-01", "2026-02-01"
            ),
        ],
    )
    mock_bill(aioclient_mock, "CN2", ELECTRICITY)
    await setup(hass, bills_entry(hass, **{CONF_READ_BILLS: True}))

    bill = state_of(hass, LAST_BILL)
    assert bill.attributes["period_start"] == "2025-02-01"
    assert bill.attributes["last_error"] == (
        "the bill of 2026-04-27 was not read: it has no document,"
        " so it may be another meter's"
    )


async def test_a_loaded_gas_price_entry_is_taken_before_one_retrying(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Two entries name the bill; the first listed is retrying its setup.

    The loaded one answers; when it then fails with no text of its own,
    the error gives the kind of failure.
    """
    unique_id = f"{EAN}_last_bill"
    sensor = entity_registry.async_get_or_create("sensor", DOMAIN, unique_id)
    price_entry(
        hass,
        "be_gas_prices",
        "bill_entity",
        sensor.entity_id,
        ConfigEntryState.SETUP_RETRY,
    )
    price_entry(hass, "be_gas_prices", "bill_entity", sensor.entity_id)
    calls = 0

    async def handler(call: ServiceCall) -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise TimeoutError
        return {"months": [{"month": "2026-02", "eur_per_kwh": 0.1}]}

    hass.services.async_register(
        "be_gas_prices", "energy_rate", handler, supports_response=SupportsResponse.ONLY
    )
    got = await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
    assert got == {"2026-02": 0.1}
    with pytest.raises(RatesUnavailableError, match="gave no rates: TimeoutError$"):
        await async_energy_rates(hass, unique_id, "2026-02-01", "2027-01-31")
