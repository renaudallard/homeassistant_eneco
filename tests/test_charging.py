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

"""Tests for the status of a charge station and the last charge of its cards."""

from base64 import b64decode
from datetime import timedelta
from decimal import Decimal
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.eneco_be.const import (
    CONF_MAP_CHARGES,
    CONF_MAP_HISTORY,
    CONF_READ_CHARGING,
    DOMAIN,
)
from custom_components.eneco_be.diagnostics import async_get_config_entry_diagnostics
from custom_components.eneco_be.geo_location import (
    COMPANY_COLOUR,
    PRIVATE_COLOUR,
    marker,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .conftest import emobility_entry
from .emobility_portal import EVSE, Portal, set_price, setup
from .test_init import state_of

pytestmark = pytest.mark.usefixtures("brussels")

CARD = "BE-ENE-C12345678-9"
SPARE = "BE-ENE-C87654321-0"
STATUS = "sensor.eneco_charge_station_status"
LAST = "sensor.eneco_charge_card_6789_last_charge"
ENERGY = "sensor.eneco_charge_card_6789_last_charge_energy"
COST = "sensor.eneco_charge_card_6789_last_charge_cost"
SPARE_LAST = "sensor.eneco_charge_card_3210_last_charge"


def charge(
    started: str,
    stopped: str,
    energy: float,
    cost: float,
    *,
    evse: str = EVSE,
    place: str = "Home",
    city: str = "Braine",
    power: str = "ac_3phase",
) -> dict[str, Any]:
    """Return a charge the way the portal lists it for a card."""
    return {
        "id": "698F00000000000000000000000000AA",
        "evse_id": evse.replace("-", "*"),
        "evse_uid": evse,
        "total_energy": energy,
        "start_date_time": started,
        "stop_date_time": stopped,
        "customer_total": cost,
        "connector_power_type": power,
        "cost_per_kwh": cost / energy,
        "location": {
            "name": place,
            "postcal_code": "1420",
            "address": "Rue Secrète 1",
            "city": city,
            "country": "BE",
            "coordinates": {"latitude": "50.123456", "longitude": "4.345678"},
        },
    }


HOME = charge("2026-08-20T15:48:56Z", "2026-08-20T20:03:58Z", 24.269, 10.68)
AWAY = charge(
    "2026-08-12T09:10:00Z",
    "2026-08-12T09:55:00Z",
    18.5,
    11.1,
    evse="BE-XYZ-E9999999-1",
    place="Fastcharge Namur",
    city="Namur",
)


def reading(**options: Any) -> MockConfigEntry:
    """Return an e-mobility entry that reads the station and the cards."""
    return emobility_entry(**{CONF_READ_CHARGING: True, **options})


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Let ten minutes pass, and the read due then run."""
    freezer.tick(timedelta(minutes=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_the_station_status_and_the_last_charge_of_a_card(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The newest charge, with its energy, its cost and its place by name."""
    portal.cards = {CARD: [AWAY, HOME], SPARE: []}
    set_price(hass)
    await setup(hass, reading())

    status = state_of(hass, STATUS)
    assert status.state == "charging"
    assert status.attributes["last_updated"] == "2026-08-21T15:49:05Z"
    assert status.attributes["idle_since"] == "2026-08-21T18:34:45Z"

    last = state_of(hass, LAST)
    assert last.state == "2026-08-20T15:48:56+00:00"
    assert last.attributes["ended"] == "2026-08-20T20:03:58Z"
    assert last.attributes["place"] == "Home"
    assert last.attributes["city"] == "Braine"
    assert last.attributes["at_home"] is True
    assert last.attributes["price_per_kwh"] == pytest.approx(0.44, abs=0.001)
    assert state_of(hass, ENERGY).state == "24.269"
    assert state_of(hass, COST).state == "10.68"

    # A card with no charge has its sensors, holding nothing yet.
    assert state_of(hass, SPARE_LAST).state == "unknown"

    # Where the car stood is kept by name and city, no closer.
    everything = str([state.as_dict() for state in hass.states.async_all()])
    assert "Rue Secrète" not in everything
    assert "50.123456" not in everything
    assert "1420" not in everything


async def test_a_charge_away_from_home_says_so(
    hass: HomeAssistant, portal: Portal
) -> None:
    """At a charge point that is not the station's own."""
    portal.cards = {CARD: [AWAY]}
    set_price(hass)
    await setup(hass, reading())

    last = state_of(hass, LAST)
    assert last.attributes["place"] == "Fastcharge Namur"
    assert last.attributes["city"] == "Namur"
    assert last.attributes["at_home"] is False


async def test_a_company_card_is_told_from_a_private_one(
    hass: HomeAssistant, portal: Portal
) -> None:
    """By the employer behind it, on its last charge and on the map."""
    portal.cards = {CARD: [AWAY], SPARE: [AWAY]}
    portal.company_cards = {CARD}
    set_price(hass)
    entry = reading(**{CONF_MAP_CHARGES: True})
    await setup(hass, entry)

    assert state_of(hass, LAST).attributes["company_card"] is True
    assert state_of(hass, SPARE_LAST).attributes["company_card"] is False
    points = {
        state.attributes["card"]: state.attributes["company_card"]
        for state in hass.states.async_all("geo_location")
    }
    assert points == {"6789": True, "3210": False}
    colours = {
        state.attributes["card"]: drawn(state.attributes["entity_picture"])
        for state in hass.states.async_all("geo_location")
    }
    assert f'fill="{COMPANY_COLOUR}"' in colours["6789"]
    assert f'fill="{PRIVATE_COLOUR}"' in colours["3210"]
    # The employer's name is kept nowhere.
    everything = str([state.as_dict() for state in hass.states.async_all()])
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert "Acme" not in everything + str(report)
    assert report["charging"]["company_cards"] == 1


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("AVAILABLE", "available"),
        ("SuspendedEV", "suspendedev"),
        ("SUSPENDEDEVSE", "suspendedevse"),
        ("Finishing", "finishing"),
        ("OCCUPIED", "occupied"),
        ("Faulted", "faulted"),
        ("OUTOFORDER", "outoforder"),
        ("BLOCKED", "blocked"),
    ],
)
async def test_the_status_is_told_in_the_words_of_the_page(
    hass: HomeAssistant, portal: Portal, status: str, state: str
) -> None:
    """A charger's words, as the portal's page knows them, in any case."""
    portal.evses[0]["status"] = status
    set_price(hass)
    await setup(hass, reading())

    assert state_of(hass, STATUS).state == state


@pytest.mark.parametrize("status", ["UNKNOWN", "SOMETHING_NEW", ""])
async def test_a_status_with_no_word_here_is_unknown(
    hass: HomeAssistant, portal: Portal, status: str
) -> None:
    """Not a state Home Assistant would refuse for the sensor."""
    portal.evses[0]["status"] = status
    set_price(hass)
    await setup(hass, reading())

    assert state_of(hass, STATUS).state == "unknown"


def station_charge(started: str, stopped: str | None) -> dict[str, Any]:
    """Return a charge the way the portal lists it for a charge point."""
    return {
        "id": "698F00000000000000000000000000AA",
        "start_date_time": started,
        "stop_date_time": stopped,
        "total_energy": "24.269",
        "total_reimbursement_cost": "10.68",
    }


async def test_a_status_left_charging_after_the_car_went_is_put_right(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Charging since 15:49 for the portal; the charge begun then ended at 18:03."""
    portal.station_charges = [
        station_charge("2026-08-19T08:00:00Z", "2026-08-19T11:00:00Z"),
        station_charge("2026-08-21T15:48:56Z", "2026-08-21T18:03:58Z"),
    ]
    set_price(hass)
    await setup(hass, reading())

    status = state_of(hass, STATUS)
    assert status.state == "available"
    assert status.attributes["portal_status"] == "charging"
    assert status.attributes["charge_ended"] == "2026-08-21T18:03:58Z"
    assert status.attributes["last_updated"] == "2026-08-21T15:49:05Z"
    # Asked from a day before the status was set, in UTC as the page does.
    assert portal.station_searches == [
        {
            "StartDate": "2026-08-20T15:49:05.000Z",
            "EndDate": "2026-08-22T19:00:00.000Z",
            "EvseUid": EVSE,
        }
    ]


@pytest.mark.parametrize(
    "charges",
    [
        [],
        # The one before: ended before the status was set.
        [station_charge("2026-08-19T08:00:00Z", "2026-08-19T11:00:00Z")],
        # Still going: no end.
        [station_charge("2026-08-21T15:48:56Z", None)],
    ],
)
async def test_a_charge_still_going_is_charging(
    hass: HomeAssistant, portal: Portal, charges: list[dict[str, Any]]
) -> None:
    """No charge ended since the status was set: it stands."""
    portal.station_charges = charges
    set_price(hass)
    await setup(hass, reading())

    status = state_of(hass, STATUS)
    assert status.state == "charging"
    assert status.attributes["charge_ended"] is None


async def test_a_free_charge_point_is_not_asked_for_its_charges(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Only a busy status can have been left behind."""
    portal.evses[0]["status"] = "AVAILABLE"
    portal.station_charges = [
        station_charge("2026-08-21T15:48:56Z", "2026-08-21T18:03:58Z")
    ]
    set_price(hass)
    await setup(hass, reading())

    assert state_of(hass, STATUS).state == "available"
    assert portal.station_searches == []


async def test_charges_at_the_station_that_cannot_be_read_leave_the_status(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The portal's word stands, and the cards are read all the same."""
    portal.station_search_status = 500
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    await setup(hass, reading())

    assert state_of(hass, STATUS).state == "charging"
    assert state_of(hass, ENERGY).state == "24.269"


async def test_both_are_read_again_every_ten_minutes(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """The car is unplugged, and a charge made since shows."""
    portal.cards = {CARD: [AWAY]}
    set_price(hass)
    await setup(hass, reading())
    assert state_of(hass, STATUS).state == "charging"
    assert state_of(hass, ENERGY).state == "18.5"

    portal.evses[0]["status"] = "AVAILABLE"
    portal.cards[CARD].append(HOME)
    await tick(hass, freezer)

    assert state_of(hass, STATUS).state == "available"
    assert state_of(hass, ENERGY).state == "24.269"


async def test_how_far_back_the_charges_are_asked_for(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """As far as allowed once, then a month for a card with none, or since its last charge."""
    portal.cards = {CARD: [HOME], SPARE: []}
    set_price(hass)
    await setup(hass, reading())
    await tick(hass, freezer)

    asked = {
        card: [s["startDate"] for s in portal.searches if s["evcoId"] == card]
        for card in (CARD, SPARE)
    }
    # 21 August 2026, 21:00 in Brussels; the charge began the 20th at 17:48.
    # The first look ends the 22nd at 21:00 and reaches 360 days back.
    # Then from before the month began, whose charges are added up.
    assert asked[CARD] == ["2025-08-27T21:00:00", "2026-07-31T00:00:00"]
    assert asked[SPARE] == ["2025-08-27T21:00:00", "2026-07-21T21:10:00"]
    assert {s["endDate"] for s in portal.searches} == {
        "2026-08-22T21:00:00",
        "2026-08-22T21:10:00",
    }
    assert all(s["useNewCalc"] is True for s in portal.searches)


async def test_a_last_charge_over_a_year_ago_stays_and_breaks_nothing(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """The portal refuses a search over more than a year: none is that long."""
    old = charge("2025-09-01T08:00:00Z", "2025-09-01T09:00:00Z", 12.0, 5.28)
    portal.cards = {CARD: [old]}
    set_price(hass)
    await setup(hass, reading())
    assert state_of(hass, ENERGY).state == "12.0"

    freezer.move_to("2026-11-01T12:00:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert state_of(hass, STATUS).state == "charging"
    assert state_of(hass, ENERGY).state == "12.0"
    assert portal.searches[-1]["startDate"] == "2025-11-07T13:00:00"


async def test_a_read_that_fails_makes_them_unavailable_until_the_next(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """A status that may be an hour old is not shown as the station's."""
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    await setup(hass, reading())

    portal.down = True
    await tick(hass, freezer)
    assert state_of(hass, STATUS).state == "unavailable"
    assert state_of(hass, LAST).state == "unavailable"

    portal.down = False
    await tick(hass, freezer)
    assert state_of(hass, STATUS).state == "charging"
    assert state_of(hass, ENERGY).state == "24.269"


async def test_charges_that_cannot_be_read_do_not_stop_the_reimbursement(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """The entry loads, and the sensors come with the first read that works."""
    portal.search_status = 500
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    entry = reading()
    await setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert portal.posted != []
    assert state_of(hass, "sensor.eneco_charge_station_reimbursement").state == "0.44"
    assert hass.states.get(STATUS) is None

    portal.search_status = 200
    await tick(hass, freezer)
    assert state_of(hass, STATUS).state == "charging"
    assert state_of(hass, ENERGY).state == "24.269"


async def test_a_card_the_login_gains_gets_its_sensors_at_the_next_read(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """With no reload of the entry."""
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    await setup(hass, reading())
    assert hass.states.get(SPARE_LAST) is None

    portal.cards[SPARE] = [AWAY]
    await tick(hass, freezer)
    assert state_of(hass, SPARE_LAST).state == "2026-08-12T09:10:00+00:00"
    assert state_of(hass, ENERGY).state == "24.269"


async def test_two_charge_points_are_numbered(
    hass: HomeAssistant, portal: Portal
) -> None:
    """One sensor each, told apart by a number."""
    portal.evses.append({"uid": "BE-ENE-E0000001-2", "status": "AVAILABLE"})
    set_price(hass)
    await setup(hass, reading())

    assert state_of(hass, "sensor.eneco_charge_station_status_1").state == "charging"
    assert state_of(hass, "sensor.eneco_charge_station_status_2").state == "available"


async def test_switched_off_nothing_is_read_and_the_sensors_go(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """The status, the cards' sensors and the cards' devices."""
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    entry = reading()
    await setup(hass, entry)
    devices = dr.async_get(hass)
    assert devices.async_get_device({(DOMAIN, f"card_{CARD}")}) is not None

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_READ_CHARGING: False}
    )
    await hass.async_block_till_done()
    searched = len(portal.searches)
    await tick(hass, freezer)

    assert len(portal.searches) == searched
    registry = er.async_get(hass)
    assert registry.async_get(STATUS) is None
    assert registry.async_get(LAST) is None
    assert devices.async_get_device({(DOMAIN, f"card_{CARD}")}) is None
    # The reimbursement is still followed.
    assert state_of(hass, "sensor.eneco_charge_station_reimbursement").state == "0.44"


async def test_a_card_that_is_gone_takes_its_sensors_along(
    hass: HomeAssistant, portal: Portal
) -> None:
    """At the next setup, the card the login no longer lists is cleared."""
    portal.cards = {CARD: [HOME], SPARE: []}
    set_price(hass)
    entry = reading()
    await setup(hass, entry)
    registry = er.async_get(hass)
    assert registry.async_get(SPARE_LAST) is not None

    del portal.cards[SPARE]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(SPARE_LAST) is None
    assert dr.async_get(hass).async_get_device({(DOMAIN, f"card_{SPARE}")}) is None
    assert state_of(hass, ENERGY).state == "24.269"


async def test_a_charge_point_no_longer_listed_takes_its_status_along(
    hass: HomeAssistant, portal: Portal
) -> None:
    """A replaced charge point left its status unavailable for good."""
    set_price(hass)
    entry = reading()
    await setup(hass, entry)
    registry = er.async_get(hass)
    old = registry.async_get(STATUS)
    assert old is not None

    portal.evses = [{**portal.evses[0], "uid": f"{EVSE}0"}]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get_entity_id("sensor", DOMAIN, old.unique_id) is None
    # The new one takes the name the old one left.
    new = registry.async_get(STATUS)
    assert new is not None
    assert new.unique_id == old.unique_id.replace(EVSE, f"{EVSE}0")
    assert state_of(hass, STATUS).state == "charging"


async def test_a_card_another_entry_reads_is_left_to_it(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Two stations of one login list the same cards: one set of sensors."""
    other = MockConfigEntry(domain=DOMAIN, version=2, data={"kind": "emobility"})
    other.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{CARD}_last_charge",
        config_entry=other,
        suggested_object_id="another_last_charge",
    )
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    await setup(hass, reading())

    assert hass.states.get(LAST) is None
    assert hass.states.get(ENERGY) is None
    assert state_of(hass, STATUS).state == "charging"


async def test_diagnostics_name_no_card_and_no_place(
    hass: HomeAssistant, portal: Portal
) -> None:
    """How many cards and what the station does, nothing of where."""
    portal.cards = {CARD: [AWAY], SPARE: []}
    set_price(hass)
    entry = reading(**{CONF_MAP_CHARGES: True})
    await setup(hass, entry)

    report = await async_get_config_entry_diagnostics(hass, entry)

    assert report["charging"] == {
        "statuses": ["CHARGING"],
        "cards": 2,
        "company_cards": 0,
        "cards_with_a_charge": 1,
        "charges_on_the_map": 1,
        "read": True,
    }
    assert "50.12" not in str(report)
    text = str(report)
    assert CARD not in text
    assert "Namur" not in text
    assert EVSE not in text


async def test_an_entry_from_before_the_option_reads_them(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Set up when there was no such option: on, as for a new entry."""
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    entry = emobility_entry()
    options = {k: v for k, v in entry.options.items() if k != CONF_READ_CHARGING}
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert state_of(hass, STATUS).state == "charging"
    assert state_of(hass, ENERGY).state == "24.269"


def drawn(picture: str) -> str:
    """Return the SVG a marker's picture holds."""
    head = "data:image/svg+xml;base64,"
    assert picture.startswith(head)
    return b64decode(picture.removeprefix(head), validate=True).decode()


def on_the_map(hass: HomeAssistant) -> list[State]:
    """Return the charges the map shows, oldest first."""
    return sorted(
        hass.states.async_all("geo_location"),
        key=lambda state: state.attributes["started"],
    )


async def test_the_charges_are_put_on_the_map(
    hass: HomeAssistant, portal: Portal
) -> None:
    """One point each, with the card: those at home too, which the map groups."""
    portal.cards = {CARD: [AWAY, HOME], SPARE: []}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True}))

    point, at_home = on_the_map(hass)
    assert at_home.entity_id == "geo_location.6789_20_08_2026_17_48"
    assert at_home.attributes["at_home"] is True
    assert at_home.attributes["energy_kwh"] == 24.269
    assert point.attributes["at_home"] is False
    assert point.entity_id == "geo_location.6789_12_08_2026_11_10"
    # Named for a reader, in local time, and with a day short enough for a marker.
    assert point.name == "6789 12/08/2026 11:10"
    assert point.attributes["day"] == "12/08"
    # Drawn on the marker, which the map shows instead of the name's initials:
    # 18.5 kWh rounds up.
    svg = drawn(point.attributes["entity_picture"])
    assert ">12/08</text>" in svg
    assert ">6789</text>" in svg
    assert ">19 kWh</text>" in svg
    assert point.attributes["source"] == DOMAIN
    assert point.attributes["latitude"] == 50.12346
    assert point.attributes["longitude"] == 4.34568
    assert point.attributes["card"] == "6789"
    assert point.attributes["started"] == "2026-08-12T09:10:00Z"
    assert point.attributes["energy_kwh"] == 18.5
    assert point.attributes["cost"] == 11.1
    assert point.attributes["place"] == "Fastcharge Namur"
    assert point.attributes["city"] == "Namur"
    # The state of such an entity is how far it is from home.
    assert float(point.state) > 0
    assert point.attributes["unit_of_measurement"] == "km"


@pytest.mark.parametrize(
    ("energy", "line"),
    [
        (Decimal("24.269"), ">24 kWh<"),
        (Decimal("0.4"), ">0 kWh<"),
        (Decimal("-0"), ">0 kWh<"),
        (Decimal("1E+2"), ">100 kWh<"),
        (Decimal("999.4"), ">999 kWh<"),
        (Decimal(1000), "></text></svg>"),
        (Decimal("999.5"), "></text></svg>"),
        (Decimal("1E+30"), "></text></svg>"),
        (Decimal(-1), "></text></svg>"),
        (None, "></text></svg>"),
    ],
)
def test_a_marker_shows_only_the_energy_a_car_takes(
    energy: Decimal | None, line: str
) -> None:
    """The portal's figures have no bound, and the marker room for 7 letters."""
    assert line in drawn(marker("12/08", "6789", energy, company=False))


def test_a_marker_without_a_day_still_shows_the_card() -> None:
    """A start the portal gave unreadably leaves its line empty."""
    svg = drawn(marker(None, "6789", Decimal(18), company=True))
    assert 'font-weight="bold"></text>' in svg
    assert ">6789</text>" in svg


async def test_a_charge_begun_late_is_named_by_the_day_it_was_here(
    hass: HomeAssistant, portal: Portal
) -> None:
    """The portal tells the time in UTC, where it was still the day before."""
    late = charge("2026-08-19T22:30:00Z", "2026-08-20T04:00:00Z", 30.0, 13.2)
    portal.cards = {CARD: [late], SPARE: []}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True}))

    (point,) = on_the_map(hass)
    assert point.name == "6789 20/08/2026 00:30"
    assert point.attributes["day"] == "20/08"


async def test_nothing_is_on_the_map_unless_asked_for(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Off by default: no point, and no coordinate anywhere."""
    portal.cards = {CARD: [AWAY, HOME]}
    set_price(hass)
    entry = reading()
    await setup(hass, entry)

    assert on_the_map(hass) == []
    assert "50.12" not in str([s.as_dict() for s in hass.states.async_all()])
    # Not kept for a map nobody asked for either.
    assert entry.runtime_data.charging.data.charges == {}


async def test_the_map_follows_the_charges_as_they_come_and_age(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """A new charge gets its point at the next read; one over 30 days old goes."""
    portal.cards = {CARD: [AWAY]}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True}))
    assert len(on_the_map(hass)) == 1

    newer = charge(
        "2026-08-21T19:02:00Z",
        "2026-08-21T19:07:00Z",
        9.0,
        5.4,
        evse="BE-ABC-E1111111-1",
        place="Shop Wavre",
        city="Wavre",
    )
    portal.cards[CARD].append(newer)
    await tick(hass, freezer)
    assert [point.attributes["place"] for point in on_the_map(hass)] == [
        "Fastcharge Namur",
        "Shop Wavre",
    ]
    # With the map, a card's charges are asked for over its weeks.
    assert portal.searches[-1]["startDate"] == "2026-07-21T21:10:00"

    # 12 September: the charge of 12 August is over 30 days old.
    freezer.move_to("2026-09-12T12:00:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [point.attributes["place"] for point in on_the_map(hass)] == ["Shop Wavre"]


@pytest.mark.parametrize(
    "coordinates",
    [
        {"latitude": "north", "longitude": "4.3"},
        {"latitude": "95.0", "longitude": "4.3"},
        {"latitude": "50.1"},
        None,
    ],
)
async def test_a_charge_with_no_place_to_put_it_is_left_off_the_map(
    hass: HomeAssistant, portal: Portal, coordinates: dict[str, str] | None
) -> None:
    """Coordinates that are none, or not on the globe."""
    lost = charge("2026-08-12T09:10:00Z", "2026-08-12T09:55:00Z", 18.5, 11.1, evse="X")
    lost["location"]["coordinates"] = coordinates
    portal.cards = {CARD: [lost]}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True}))

    assert on_the_map(hass) == []
    assert state_of(hass, ENERGY).state == "18.5"


def month_of(hass: HomeAssistant, tail: str) -> dict[str, str]:
    """Return what a card charged this month, by where."""
    return {
        where: state_of(
            hass, f"sensor.eneco_charge_card_{tail}_{name}_this_month"
        ).state
        for where, name in (
            ("home", "charged_at_home"),
            ("public", "charged_at_public_chargers"),
            ("fast", "fast_charged"),
        )
    }


async def test_what_a_card_charged_this_month_by_where(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """At home, at public chargers and at fast ones, since the 1st in Brussels."""
    portal.cards = {
        CARD: [
            # July still: 30 July at home, and the 31st until the evening.
            charge("2026-07-30T08:00:00Z", "2026-07-30T09:00:00Z", 10.0, 4.4),
            charge("2026-07-31T21:59:00Z", "2026-07-31T22:30:00Z", 3.0, 1.32),
            # 1 August, half past midnight in Brussels.
            charge("2026-07-31T22:30:00Z", "2026-07-31T23:30:00Z", 5.5, 2.42),
            charge(
                "2026-08-05T10:00:00Z",
                "2026-08-05T10:25:00Z",
                30.0,
                19.5,
                evse="BE-FST-E1-1",
                place="Fast A4",
                city="Arlon",
                power="dc",
            ),
            AWAY,
            HOME,
        ],
        SPARE: [],
    }
    set_price(hass)
    await setup(hass, reading())

    assert month_of(hass, "6789") == {
        "home": "29.769",
        "public": "18.5",
        "fast": "30.0",
    }
    assert month_of(hass, "3210") == {"home": "0.0", "public": "0.0", "fast": "0.0"}
    home = state_of(hass, "sensor.eneco_charge_card_6789_charged_at_home_this_month")
    assert home.attributes["state_class"] == "total"
    assert home.attributes["last_reset"] == "2026-08-01T00:00:00+02:00"

    # September: nothing charged yet, and a new start.
    freezer.move_to("2026-09-02T12:00:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert month_of(hass, "6789") == {"home": "0.0", "public": "0.0", "fast": "0.0"}
    home = state_of(hass, "sensor.eneco_charge_card_6789_charged_at_home_this_month")
    assert home.attributes["last_reset"] == "2026-09-01T00:00:00+02:00"


DUE = "sensor.eneco_charge_station_reimbursement_this_month"


async def test_the_reimbursement_of_the_month_counts_company_cards_only(
    hass: HomeAssistant, portal: Portal
) -> None:
    """A private card's charge at home has an amount too, and is no one's to pay back."""
    portal.cards = {
        CARD: [
            charge("2026-07-30T08:00:00Z", "2026-07-30T09:00:00Z", 10.0, 4.4),
            charge("2026-08-03T08:00:00Z", "2026-08-03T09:00:00Z", 5.5, 2.42),
            AWAY,
            HOME,
        ],
        SPARE: [charge("2026-08-10T08:00:00Z", "2026-08-10T09:00:00Z", 7.924, 3.49)],
    }
    portal.company_cards = {CARD}
    set_price(hass)
    await setup(hass, reading())

    due = state_of(hass, DUE)
    assert due.state == "13.1"
    assert due.attributes["energy_kwh"] == pytest.approx(29.769)
    assert due.attributes["charges"] == 2
    assert due.attributes["cards"] == ["6789"]
    assert due.attributes["last_reset"] == "2026-08-01T00:00:00+02:00"
    assert due.attributes["unit_of_measurement"] == "EUR"


async def test_the_month_goes_at_the_next_setup_once_no_card_is_a_company_s(
    hass: HomeAssistant, portal: Portal
) -> None:
    """With no company card left, its sum stayed unavailable for good."""
    portal.cards = {CARD: [HOME]}
    portal.company_cards = {CARD}
    set_price(hass)
    entry = reading()
    await setup(hass, entry)
    assert state_of(hass, DUE).state == "10.68"

    portal.company_cards = set()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert er.async_get(hass).async_get(DUE) is None


async def test_no_reimbursement_of_the_month_without_a_company_card(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Nothing is to be paid back to a login of private cards."""
    portal.cards = {CARD: [HOME]}
    set_price(hass)
    entry = reading()
    await setup(hass, entry)
    assert hass.states.get(DUE) is None

    # It comes with the card, and goes when the reading is switched off.
    portal.company_cards = {CARD}
    await entry.runtime_data.charging.async_refresh()
    await hass.async_block_till_done()
    assert state_of(hass, DUE).state == "10.68"

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_READ_CHARGING: False}
    )
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(DUE) is None


LONG_AGO = charge(
    "2024-03-10T09:00:00Z",
    "2024-03-10T09:40:00Z",
    21.0,
    12.6,
    evse="BE-OLD-E1-1",
    place="Old Town",
    city="Gent",
)
LAST_WINTER = charge(
    "2025-12-24T15:00:00Z",
    "2025-12-24T15:30:00Z",
    33.0,
    21.4,
    evse="BE-SKI-E1-1",
    place="Ski Road",
    city="Malmedy",
    power="dc",
)


def searched(portal: Portal, card: str) -> list[tuple[str, str]]:
    """Return the windows the charges of a card were asked for over."""
    return [
        (s["startDate"][:10], s["endDate"][:10])
        for s in portal.searches
        if s["evcoId"] == card
    ]


@pytest.mark.parametrize(
    ("history", "places"),
    [
        (True, ["Old Town", "Ski Road", "Fastcharge Namur", "Home"]),
        (False, ["Fastcharge Namur", "Home"]),
    ],
)
async def test_every_charge_ever_made_is_on_the_map_when_asked(
    hass: HomeAssistant, portal: Portal, history: bool, places: list[str]
) -> None:
    """Back to the card's first day, a year a search; else the last 30 days."""
    portal.cards = {CARD: [LONG_AGO, LAST_WINTER, AWAY, HOME]}
    set_price(hass)
    entry = reading(**{CONF_MAP_CHARGES: True, CONF_MAP_HISTORY: history})
    await setup(hass, entry)

    shown = sorted(on_the_map(hass), key=lambda state: state.attributes["started"])
    assert [point.attributes["place"] for point in shown] == places
    # Each charge once, though the first search of all reaches back a year too.
    kept = entry.runtime_data.charging.data.charges[CARD]
    assert sorted(session.place or "" for session in kept) == sorted(places)
    windows = searched(portal, CARD)
    if history:
        # Four years of 360 days from 30 days ago, the last reaching before
        # 19 July 2023, when the card began; then the usual search.
        assert windows == [
            ("2025-07-27", "2026-07-22"),
            ("2024-08-01", "2025-07-27"),
            ("2023-08-07", "2024-08-01"),
            ("2022-08-12", "2023-08-07"),
            ("2025-08-27", "2026-08-22"),
        ]
    else:
        assert windows == [("2025-08-27", "2026-08-22")]


async def test_the_older_charges_are_read_once_a_day(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """Not with every read: they no longer change."""
    portal.cards = {CARD: [LONG_AGO, AWAY]}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True, CONF_MAP_HISTORY: True}))
    assert len(portal.searches) == 5

    await tick(hass, freezer)
    assert len(portal.searches) == 6
    assert len(on_the_map(hass)) == 2

    freezer.tick(timedelta(days=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(portal.searches) == 11
    assert len(on_the_map(hass)) == 2


async def test_older_charges_that_cannot_be_read_leave_the_rest(
    hass: HomeAssistant, portal: Portal, freezer: FrozenDateTimeFactory
) -> None:
    """The recent ones are on the map, and the old are tried again in an hour."""
    portal.cards = {CARD: [LONG_AGO, AWAY, HOME]}
    portal.no_search_ending_before = "2026-08-01"
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True, CONF_MAP_HISTORY: True}))

    assert [p.attributes["place"] for p in on_the_map(hass)] == [
        "Fastcharge Namur",
        "Home",
    ]
    assert state_of(hass, ENERGY).state == "24.269"

    portal.no_search_ending_before = None
    await tick(hass, freezer)
    assert len(on_the_map(hass)) == 2
    freezer.tick(timedelta(minutes=55))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert sorted(p.attributes["place"] for p in on_the_map(hass)) == [
        "Fastcharge Namur",
        "Home",
        "Old Town",
    ]


async def test_a_card_that_does_not_say_when_it_began_is_followed_back(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Until a year holds no charge."""
    portal.cards_began = None
    portal.cards = {CARD: [LAST_WINTER, AWAY]}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True, CONF_MAP_HISTORY: True}))

    assert len(on_the_map(hass)) == 2
    # The year of the charge, the empty one before it, then the usual search.
    assert [start for start, _ in searched(portal, CARD)] == [
        "2025-07-27",
        "2024-08-01",
        "2025-08-27",
    ]


async def test_without_the_map_no_older_charge_is_read(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Every charge ever made is for the map: off, it reads nothing more."""
    portal.cards = {CARD: [LONG_AGO, AWAY]}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_HISTORY: True}))

    assert on_the_map(hass) == []
    assert len(portal.searches) == 1


async def test_an_old_charge_with_no_place_is_left_off_the_map(
    hass: HomeAssistant, portal: Portal
) -> None:
    """Among the older ones too."""
    lost = charge("2024-03-10T09:00:00Z", "2024-03-10T09:40:00Z", 21.0, 12.6, evse="X")
    lost["location"]["coordinates"] = None
    portal.cards = {CARD: [lost, AWAY]}
    set_price(hass)
    await setup(hass, reading(**{CONF_MAP_CHARGES: True, CONF_MAP_HISTORY: True}))

    assert [p.attributes["place"] for p in on_the_map(hass)] == ["Fastcharge Namur"]
