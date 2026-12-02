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

"""Regression tests for defects found by review.

Each test here failed before the fix it guards.
"""

import ast
import asyncio
from datetime import date, datetime, time, timedelta
from http import HTTPStatus
import importlib.util
import json
import logging
from pathlib import Path
import re
from typing import Any

import aiohttp
from freezegun.api import FrozenDateTimeFactory
from multidict import CIMultiDict, CIMultiDictProxy
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.eneco_be.api import (
    EnecoAuthError,
    EnecoClient,
    EnecoConnectionError,
    EnecoError,
    Register,
    _endpoint,
)
from custom_components.eneco_be.const import (
    ATTR_LAST_ERROR,
    CONF_ENERGY_TYPE,
    CONF_SOURCES,
    CONF_SUBMIT_TIME,
    DOMAIN,
    SUBENTRY_METER,
)
from custom_components.eneco_be.coordinator import (
    REPAIR_AFTER_FAILURES,
    EnecoState,
    MeterStore,
)
from custom_components.eneco_be.diagnostics import async_get_config_entry_diagnostics
from custom_components.eneco_be.migrate import login_title
from custom_components.eneco_be.sensor import EnecoSensor
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_EMAIL,
    CONF_PASSWORD,
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
    UnitOfEnergy,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import (
    ACCOUNT,
    ADDRESS,
    API,
    EAN,
    EMAIL,
    METER_ID,
    METER_NUMBER,
    PASSWORD,
    coordinator_of,
    energy_flow,
    legacy_entry,
    login_entry,
    mock_discovery,
    mock_login,
    stored_meter,
    update_meter,
)
from .test_init import (
    LAST,
    NEXT,
    STATUS,
    SUBMIT_TIME,
    press,
    press_failing,
    set_sources,
    setup_entry,
    state_of,
    submissions,
)

SESSION_TOKEN = "20111ONE-SHOT-OKTA-TOKEN"


async def test_timeout_becomes_a_client_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A stalled request must not escape as a bare TimeoutError.

    aiohttp raises the builtin TimeoutError, which is an OSError and not an
    aiohttp.ClientError, so it used to sail past every handler in the client.
    """
    aioclient_mock.post("https://login.eneco.be/api/v1/authn", exc=TimeoutError())
    session = aioclient_mock.create_session(hass.loop)
    try:
        with pytest.raises(EnecoConnectionError):
            await EnecoClient(session, EMAIL, PASSWORD).async_login()
    finally:
        await session.close()


async def test_timeout_at_setup_is_retried(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A timeout during setup must leave the entry retrying, not dead.

    SETUP_ERROR is never retried, so the integration would stay broken until the
    user reloaded it by hand.
    """
    aioclient_mock.post("https://login.eneco.be/api/v1/authn", exc=TimeoutError())
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_session_token_never_reaches_the_message(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The one shot Okta token is a query parameter, so it must not be quoted.

    aiohttp puts the full URL into ClientResponseError, which would end up in the
    log and in the entry's failure reason shown by the frontend.
    """
    aioclient_mock.post(
        "https://login.eneco.be/api/v1/authn",
        json={"status": "SUCCESS", "sessionToken": SESSION_TOKEN},
    )
    aioclient_mock.get("https://eneco.be/api/auth/csrf/", json={"csrfToken": "csrf"})
    aioclient_mock.post(
        "https://eneco.be/api/auth/signin/okta/",
        json={"url": "https://login.eneco.be/oauth2/x/v1/authorize?client_id=y"},
    )

    url = "https://login.eneco.be/login/sessionCookieRedirect"

    async def boom(method: str, u: Any, data: Any) -> None:
        raise aiohttp.ClientResponseError(
            request_info=aiohttp.RequestInfo(
                url=u,
                method=method,
                headers=CIMultiDictProxy(CIMultiDict()),
                real_url=u,
            ),
            history=(),
            status=HTTPStatus.BAD_GATEWAY,
            message="Bad Gateway",
        )

    aioclient_mock.get(url, side_effect=boom)

    session = aioclient_mock.create_session(hass.loop)
    try:
        with pytest.raises(EnecoConnectionError) as raised:
            await EnecoClient(session, EMAIL, PASSWORD).async_login()
    finally:
        await session.close()

    assert SESSION_TOKEN not in str(raised.value)
    assert SESSION_TOKEN not in repr(raised.value.__cause__)


@pytest.mark.parametrize("transport", [False, True])
async def test_account_number_never_reaches_the_user(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    transport: bool,
) -> None:
    """Error text is shown in the UI and kept by the recorder, so keep ids out.

    Every REST path carries the CRM account number, and aiohttp quotes the URL
    it was handed in its own message, so a connection that fails rather than
    answers used to hand the number straight to the interface, the store, the
    repair and the diagnostics that take care to redact it.
    """
    url = f"{API}/accounts/{ACCOUNT}/meter-readings"
    if transport:
        aioclient_mock.post(
            url, exc=aiohttp.ConnectionTimeoutError(f"Connection timeout to host {url}")
        )
    else:
        aioclient_mock.post(url, status=HTTPStatus.INTERNAL_SERVER_ERROR, json={})
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press_failing(hass)

    status = state_of(hass, STATUS)
    assert status.state == "failed"
    assert ACCOUNT not in str(status.attributes[ATTR_LAST_ERROR])

    report = await async_get_config_entry_diagnostics(hass, config_entry)
    assert ACCOUNT not in str(report)

    stored = await Store[dict[str, Any]](
        hass, 1, MeterStore.key_for(config_entry.entry_id)
    ).async_load()
    assert ACCOUNT not in str(stored)


async def test_an_ean_in_a_query_never_reaches_the_user(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The URL aiohttp quotes carries the query too, and there the EAN.

    Only the account number was taken out of it, so the whole EAN went to
    the interface, the store, the repair and the diagnostics.
    """
    url = f"{API}/accounts/{ACCOUNT}/meter-readings/registers?ean={EAN}"
    aioclient_mock.get(
        url, exc=aiohttp.ConnectionTimeoutError(f"Connection timeout to host {url}")
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press_failing(hass)

    error = str(state_of(hass, STATUS).attributes[ATTR_LAST_ERROR])
    assert "Connection timeout" in error
    assert EAN not in error
    assert ACCOUNT not in error
    report = await async_get_config_entry_diagnostics(hass, config_entry)
    assert EAN not in str(report)


async def test_error_attribute_is_not_recorded(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The free-form error text has no business in the states database."""
    assert ATTR_LAST_ERROR in EnecoSensor._unrecorded_attributes  # noqa: SLF001


async def test_a_failure_keeps_the_last_success(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """One bad night must not erase a submission that did go through."""
    posts: list[int] = []

    async def answer(method: str, url: Any, data: Any) -> Any:
        posts.append(1)
        if len(posts) == 1:
            return AiohttpClientMockResponse(method, url, json={"data": None})
        return AiohttpClientMockResponse(
            method, url, status=HTTPStatus.INTERNAL_SERVER_ERROR, json={}
        )

    aioclient_mock.post(f"{API}/accounts/{ACCOUNT}/meter-readings", side_effect=answer)
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)
    first = state_of(hass, LAST).state
    assert first != "unknown"

    # Force a second attempt for the same day by clearing the guard.
    entry = config_entry
    coordinator_of(entry).data.submitted_date = None
    await press_failing(hass)

    assert state_of(hass, STATUS).state == "failed"
    assert state_of(hass, LAST).state == first


async def test_the_same_date_is_not_submitted_twice(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A second run on a date already done is a no op, and says so."""
    set_sources(hass)
    await setup_entry(hass, config_entry)

    await press(hass)
    assert len(submissions(mock_portal)) == 1
    assert state_of(hass, STATUS).state == "success"

    await press(hass)
    assert len(submissions(mock_portal)) == 1
    # Reporting success would claim something was sent when nothing was.
    assert state_of(hass, STATUS).state == "already_submitted"


async def test_next_submission_is_never_in_the_past(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Asked inside the trigger second, the answer must still be ahead."""
    await setup_entry(hass, config_entry)
    coordinator = coordinator_of(config_entry)

    at = dt_util.now().replace(hour=23, minute=50, second=0, microsecond=278000)
    freezer.move_to(at)
    assert coordinator.next_submission > dt_util.now()

    freezer.move_to(at.replace(microsecond=0))
    assert coordinator.next_submission > dt_util.now()


async def test_the_reading_date_is_local_not_utc(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The date sent is the household's date, which is not the UTC one."""
    brussels = dt_util.get_time_zone("Europe/Brussels")
    assert brussels is not None
    hass.config.time_zone = "Europe/Brussels"
    dt_util.set_default_time_zone(brussels)
    # 23:30 in Brussels is already the next day in neither, but 00:30 local is
    # still the previous day in UTC.
    freezer.move_to(datetime(2026, 8, 21, 22, 30, tzinfo=dt_util.UTC))

    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)

    posted = submissions(mock_portal)[0]
    assert {r["registeredDate"] for r in posted} == {"2026-08-22"}
    assert dt_util.utcnow().date() == date(2026, 8, 21)


async def test_the_trigger_does_not_fire_early(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """One second before the configured time, nothing must have been sent."""
    set_sources(hass)
    await setup_entry(hass, config_entry)

    now = dt_util.now()
    just_before = now.replace(hour=23, minute=49, second=59, microsecond=0)
    if just_before <= now:
        just_before += timedelta(days=1)
    async_fire_time_changed(hass, dt_util.as_utc(just_before))
    await hass.async_block_till_done()

    assert submissions(mock_portal) == []


async def test_diagnostics_survive_an_unloaded_entry(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """runtime_data is gone once unloaded, and the download must still work."""
    await setup_entry(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    report = await async_get_config_entry_diagnostics(hass, config_entry)
    assert report["meters"][0]["last_attempt"] is None
    assert report["meters"][0]["data"]["ean"] == "**REDACTED**"
    assert report["entry"]["data"]["email"] == "**REDACTED**"


def test_the_register_key_round_trip_is_total() -> None:
    """Anything key() accepts, from_key() must read back."""
    for direction in ("OffTake", "Injection"):
        for timeframe in ("TH", "HI", "LO", "EX"):
            register = Register(direction, timeframe)
            assert Register.from_key(register.key) == register

    # An undocumented wire value is refused where it is discovered, rather than
    # being stored in the options and failing every submission afterwards.
    with pytest.raises(EnecoError):
        _ = Register("OffTake", "ZZ").key
    with pytest.raises(EnecoError):
        Register.from_key("offtake_zz")


def test_state_defaults() -> None:
    """A fresh state reports pending, with nothing carried over."""
    state = EnecoState()
    assert state.attempted is None
    assert state.succeeded is None
    assert state.submitted_date is None
    assert state.values == {}
    assert state.error is None


async def test_submit_time_option_is_read_back(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """An unparseable stored time must fall back rather than crash setup."""
    config_entry.add_to_hass(hass)
    update_meter(hass, config_entry, **{CONF_SUBMIT_TIME: "nonsense"})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert coordinator_of(config_entry).submit_time == time(23, 50)
    assert state_of(hass, NEXT).state != "unknown"
    assert DOMAIN in hass.config.components


async def test_state_survives_a_reload(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A restart or a reload must not look like a fresh install."""
    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)

    submitted = state_of(hass, LAST).state
    assert state_of(hass, STATUS).state == "success"

    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert state_of(hass, LAST).state == submitted
    assert state_of(hass, STATUS).state == "success"


async def test_the_same_date_guard_survives_a_reload(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Restarting on a day already submitted must not post it again."""
    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)
    assert len(submissions(mock_portal)) == 1

    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    await press(hass)
    assert len(submissions(mock_portal)) == 1


async def test_stored_state_is_written(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The outcome of every attempt reaches the store."""
    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)

    stored = stored_meter(hass_storage, config_entry)
    assert stored["submitted_date"] == dt_util.now().date().isoformat()
    assert stored["values"]["offtake_day"] == 1235
    assert stored["error"] is None


@pytest.mark.parametrize(
    "stored",
    [
        {},
        {"submitted_date": "not a date", "values": "not a mapping"},
        {"attempted": None, "succeeded": "nonsense", "values": {"offtake_day": 1}},
        # A mapping is not enough: what it maps to has to be a number too.
        {"values": {"offtake_day": "not a number"}},
        {"values": {"offtake_day": None}},
        {"failures": "not a number"},
    ],
)
async def test_unreadable_stored_state_is_ignored(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    stored: dict[str, Any],
) -> None:
    """A store written by another version must not stop the entry loading."""
    hass_storage[f"{DOMAIN}.{config_entry.entry_id}.meters"] = {
        "version": 1,
        "data": {"meters": {METER_ID: stored}},
    }
    set_sources(hass)
    await setup_entry(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    # Nothing trustworthy was restored, so today is still submittable.
    await press(hass)
    assert len(submissions(mock_portal)) == 1


async def test_removing_the_entry_forgets_the_store(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Nothing of the account should be left behind after a removal."""
    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)
    key = f"{DOMAIN}.{config_entry.entry_id}.meters"
    assert key in hass_storage

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


async def test_a_repair_is_raised_once_failures_persist(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A failed status sensor is easy to miss, a repair card is not."""
    aioclient_mock.post(
        f"{API}/accounts/{ACCOUNT}/meter-readings",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    issue_id = f"submission_failed_{config_entry.entry_id}_{METER_ID}"

    for _ in range(REPAIR_AFTER_FAILURES - 1):
        await press_failing(hass)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    await press_failing(hass)
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["count"] == str(REPAIR_AFTER_FAILURES)


async def test_the_repair_clears_once_a_submission_lands(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Fixing the cause must take the card away again."""
    failing = True

    async def answer(method: str, url: Any, data: Any) -> Any:
        if failing:
            return AiohttpClientMockResponse(
                method, url, status=HTTPStatus.INTERNAL_SERVER_ERROR, json={}
            )
        return AiohttpClientMockResponse(method, url, json={"data": None})

    aioclient_mock.post(f"{API}/accounts/{ACCOUNT}/meter-readings", side_effect=answer)
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    issue_id = f"submission_failed_{config_entry.entry_id}_{METER_ID}"

    for _ in range(REPAIR_AFTER_FAILURES):
        await press_failing(hass)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None

    failing = False
    await press(hass)

    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
    assert state_of(hass, STATUS).state == "success"


async def test_the_catch_up_waits_for_home_assistant_to_start(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A catch-up must not read the sources while they are still loading.

    Setting up an entry is not the moment to read another integration's
    sensors: on the restart this exists for, they are usually not added yet,
    and reading them then spends the day's only attempt on nothing.
    """
    hass.set_state(CoreState.not_running)
    config_entry.add_to_hass(hass)
    update_meter(hass, config_entry, **{CONF_SUBMIT_TIME: "06:00:00"})

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert submissions(mock_portal) == []

    set_sources(hass)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    assert len(submissions(mock_portal)) == 1
    assert state_of(hass, STATUS).state == "success"


@pytest.mark.parametrize("reported", ["nan", "inf", "-inf", "1e400"])
async def test_a_source_that_is_not_a_number_is_reported(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    reported: str,
) -> None:
    """float() accepts nan and inf where round() does not.

    Letting either through raised out of the coordinator, which took every
    entity of the entry unavailable instead of recording a failed attempt.
    """
    set_sources(hass)
    hass.states.async_set(
        "sensor.import_night",
        reported,
        {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR},
    )
    await setup_entry(hass, config_entry)
    await press_failing(hass)

    assert submissions(mock_portal) == []
    assert state_of(hass, STATUS).state == "failed"
    assert "sensor.import_night" in state_of(hass, STATUS).attributes[ATTR_LAST_ERROR]


async def test_options_open_on_an_entry_without_an_energy_type(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Entries predating gas support have no energy type in their data.

    The coordinator always read it with a default, so such an entry loads and
    submits; only the options form insisted on the key and raised KeyError at
    the user the moment they pressed Configure. Those entries are meters of a
    login now, and changing the sources of one has to open just the same.
    """
    legacy = legacy_entry()
    data = dict(legacy.data)
    del data["energy_type"]
    legacy.add_to_hass(hass)
    hass.config_entries.async_update_entry(legacy, data=data)

    set_sources(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    (entry,) = hass.config_entries.async_entries(DOMAIN)
    ((subentry_id, meter),) = entry.subentries.items()
    assert meter.data["energy_type"] == "Electricity"
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_METER),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
    )
    assert result["type"] is FlowResultType.FORM


async def test_a_register_eneco_has_never_shown_us_is_dropped(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A tariff code outside the documented enums must not sink the meter.

    Register.key raises for one, and the config flow read the keys of every
    register outside any try, so a single unknown code left the flow raising
    Unknown error with its session still open and the meter unusable.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(
        aioclient_mock,
        registers=[
            {"direction": "OffTake", "meterTimeFrameType": "HI"},
            {"direction": "OffTake", "meterTimeFrameType": "ZZ"},
        ],
    )

    result = await energy_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sources"
    schema = result["data_schema"]
    assert schema is not None
    assert "offtake_day" in schema.schema
    assert not any(str(key).startswith("offtake_zz") for key in schema.schema)


def test_the_shipped_sources_parse_on_the_previous_python() -> None:
    """Nothing in the integration may need Python 3.14 to be read.

    ruff format writes the PEP 758 form of a multiple exception except clause
    because the target version says 3.14, and it has twice turned a
    parenthesised clause back into one no older parser accepts. Nothing here
    gains anything from the short form, and a file that will not parse is a
    file no older editor, linter or packaging tool can look at, so the clauses
    that ruff would rewrite carry a fmt: skip and this keeps them honest.
    """
    package = Path(__file__).resolve().parent.parent / "custom_components" / "eneco_be"
    sources = sorted(package.rglob("*.py"))
    # A relative path here quietly matched nothing whenever pytest ran from
    # anywhere but the repository root, and the guard passed having read none
    # of the files it is supposed to be guarding.
    assert len(sources) > 1
    for source in sources:
        ast.parse(source.read_text(encoding="utf-8"), feature_version=(3, 13))


async def test_next_submission_survives_the_autumn_clock_change(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The probe used to lose the fold and land an hour in the past.

    Adding a second to a local time always yields fold zero, so during the
    repeated hour of the autumn change the probe moved backwards in absolute
    time and the helper handed back the moment that had just passed.
    """
    await hass.config.async_set_time_zone("Europe/Brussels")
    config_entry.add_to_hass(hass)
    update_meter(hass, config_entry, **{CONF_SUBMIT_TIME: "02:30:00"})
    set_sources(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # The second pass through 02:30 on the night the hour repeats.
    freezer.move_to("2026-10-25T01:30:00+00:00")
    assert dt_util.now().fold == 1

    coordinator = coordinator_of(config_entry)
    assert coordinator.next_submission > dt_util.now()


async def test_setting_up_inside_the_submit_second_reports_success(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The catch-up must leave the trigger's own second to the trigger.

    Arming the schedule inside the configured second fires it right away, and
    the catch-up saw a time that was no longer before the submit time and asked
    for a second refresh. One reading reached Eneco either way, but the second
    pass found the date already done and left that on the status sensor.
    """
    # Half a second into the configured second, so the trigger armed by the
    # setup is already due and the catch-up must not step on it.
    freezer.move_to(
        dt_util.now().replace(hour=23, minute=50, second=0, microsecond=500000)
    )
    set_sources(hass)
    await setup_entry(hass, config_entry)

    # Drive the trigger rather than waiting on its own deadline, which is a
    # fraction of a second in the past and fires whenever the loop gets to it.
    async_fire_time_changed(hass, dt_util.now())
    await hass.async_block_till_done()

    assert len(submissions(mock_portal)) == 1
    assert state_of(hass, STATUS).state == "success"


async def test_an_expired_token_is_renewed_even_without_json(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 401 must be acted on whatever the body looks like.

    The status was only handed back once the body had been decoded, so a
    portal answering an expired token with an HTML error page turned into a
    plain connection failure: the token was never dropped, the one retry never
    ran, and nothing ever asked the user to sign in again.
    """
    calls: list[str] = []

    async def answer(method: str, url: Any, data: Any) -> Any:
        calls.append(str(url))
        if len(calls) == 1:
            return AiohttpClientMockResponse(
                method,
                url,
                status=HTTPStatus.UNAUTHORIZED,
                text="<html><body>Unauthorized</body></html>",
            )
        return AiohttpClientMockResponse(method, url, json={"data": None})

    aioclient_mock.post(f"{API}/accounts/{ACCOUNT}/meter-readings", side_effect=answer)
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    client = EnecoClient(async_get_clientsession(hass), EMAIL, PASSWORD)
    await client.async_login()
    await client.async_submit_readings(
        ACCOUNT,
        EAN,
        METER_NUMBER,
        "Electricity",
        dt_util.now().date(),
        {Register("OffTake", "HI"): 1},
    )

    assert len(calls) == 2


async def test_the_repair_outlives_a_restart(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A repair Home Assistant forgets on restart tells nobody anything.

    Only a persistent issue keeps its severity and its text across a restart;
    the rest come back inactive and are never listed. Nothing here raises the
    card again except a submission, and there is one of those a day, so a
    restart could hide a meter that has stopped reporting for another day.
    """
    aioclient_mock.post(
        f"{API}/accounts/{ACCOUNT}/meter-readings",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    for _ in range(REPAIR_AFTER_FAILURES):
        await press_failing(hass)

    issue = issue_registry.async_get_issue(
        DOMAIN, f"submission_failed_{config_entry.entry_id}_{METER_ID}"
    )
    assert issue is not None
    assert issue.is_persistent


@pytest.mark.parametrize("reported", ["-12.4", "1e30", "4294967296"])
async def test_a_source_outside_what_a_meter_can_read(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    reported: str,
) -> None:
    """An index is never negative and never larger than the portal can hold.

    Nothing bounded the value between the sensor and the wire, so a source
    reporting a huge number was posted and then broke the store on the way
    out, after Eneco had already accepted it. The state never reached disk,
    the coordinator reported the day as failed, and the same date was offered
    again on the next restart.
    """
    set_sources(hass)
    hass.states.async_set(
        "sensor.import_night",
        reported,
        {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.KILO_WATT_HOUR},
    )
    await setup_entry(hass, config_entry)
    await press_failing(hass)

    assert submissions(mock_portal) == []
    assert state_of(hass, STATUS).state == "failed"
    assert "sensor.import_night" in state_of(hass, STATUS).attributes[ATTR_LAST_ERROR]


async def test_a_meter_the_portal_will_not_name_reads_as_electricity(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Both and Unknown are energy types too, and neither means gas.

    The picker offers an energy sensor for anything it does not recognise, and
    the coordinator asked for cubic metres for anything that was not exactly
    Electricity, so the two disagreed about the very sensor just chosen.
    """
    config_entry.add_to_hass(hass)
    # The meter's own, in its subentry: the entry holds the login only.
    update_meter(hass, config_entry, **{CONF_ENERGY_TYPE: "Both"})
    set_sources(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await press(hass)

    assert {r["readingValue"] for r in submissions(mock_portal)[0]} == {
        1235,
        987,
        55,
        11,
    }


async def test_removing_the_entry_takes_the_repair_with_it(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A card naming a meter nobody has set up any more helps no one.

    Only a submission clears the repair, and a removed entry never makes one,
    so the card stayed on the dashboard for good once the issue was made to
    survive restarts.
    """
    aioclient_mock.post(
        f"{API}/accounts/{ACCOUNT}/meter-readings",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    for _ in range(REPAIR_AFTER_FAILURES):
        await press_failing(hass)

    issue_id = f"submission_failed_{config_entry.entry_id}_{METER_ID}"
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_diagnostics_say_when_nothing_was_sent(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A run that sent nothing must not read as one that sent everything.

    The timestamps and the values are carried forward from the last success,
    so a report holding only those describes a submission that did not happen,
    and says nothing about how long it has been going wrong.
    """
    config_entry.add_to_hass(hass)
    update_meter(hass, config_entry, **{CONF_SOURCES: {}})
    set_sources(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await press(hass)

    report = await async_get_config_entry_diagnostics(hass, config_entry)
    last = report["meters"][0]["last_attempt"]
    assert last["nothing_mapped"] is True
    assert last["skipped"] is False
    assert last["failures"] == 0


@pytest.mark.parametrize("transport", [False, True])
async def test_the_debug_log_does_not_name_the_account(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    transport: bool,
) -> None:
    """Debug logs are what gets pasted into a bug report.

    Every REST path is /accounts/<crm account number>/something, and all three
    debug lines in the client printed the path as it stood.
    """
    url = f"{API}/accounts/{ACCOUNT}/meter-readings"
    if transport:
        # aiohttp quotes the URL it was given in its own message, so this path
        # carries the account number in the exception as well as in the path.
        aioclient_mock.post(
            url, exc=aiohttp.ConnectionTimeoutError(f"Connection timeout to host {url}")
        )
    else:
        aioclient_mock.post(url, status=HTTPStatus.INTERNAL_SERVER_ERROR, json={})
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    with caplog.at_level(logging.DEBUG, logger="custom_components.eneco_be"):
        await press_failing(hass)

    assert "meter-readings" in caplog.text
    assert ACCOUNT not in caplog.text


async def test_unloading_mid_catch_up_still_records_the_date(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unloading must not lose a reading the portal has already taken.

    The catch-up ran as a config entry background task, and unloading cancels
    those. Cancelled between the answer and the store write, the guard against
    sending a date twice had nothing recorded, and the next setup offered the
    same day again to a portal that will not let anyone undo it.
    """
    hass.set_state(CoreState.not_running)
    config_entry.add_to_hass(hass)
    update_meter(hass, config_entry, **{CONF_SUBMIT_TIME: "06:00:00"})
    set_sources(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = coordinator_of(config_entry)
    written = asyncio.Event()
    release = asyncio.Event()
    real_save = coordinator._store.async_save  # noqa: SLF001

    async def slow_save(subentry_id: str, state: dict[str, Any]) -> None:
        written.set()
        await release.wait()
        await real_save(subentry_id, state)

    monkeypatch.setattr(coordinator._store, "async_save", slow_save)  # noqa: SLF001

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await written.wait()

    unloading = hass.async_create_task(
        hass.config_entries.async_unload(config_entry.entry_id)
    )
    await asyncio.sleep(0)
    release.set()
    assert await unloading

    stored = stored_meter(hass_storage, config_entry)
    assert stored["submitted_date"] == dt_util.now().date().isoformat()


async def test_the_button_says_when_the_submission_did_not_go_through(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A press that sends nothing must not come back as success.

    The coordinator records operational failures rather than raising them, so
    the service call returned cleanly and the button's own state advanced to
    the press timestamp: a script pressing it carried on as though the
    readings had been sent.
    """
    set_sources(hass)
    hass.states.async_set("sensor.import_night", STATE_UNAVAILABLE)
    await setup_entry(hass, config_entry)

    with pytest.raises(HomeAssistantError, match="sensor.import_night"):
        await press(hass)

    assert submissions(mock_portal) == []
    assert state_of(hass, STATUS).state == "failed"


async def test_a_day_already_done_is_not_an_error_for_the_button(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Only a failure is a failure: a no op is a perfectly good outcome."""
    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)
    await press(hass)

    assert len(submissions(mock_portal)) == 1
    assert state_of(hass, STATUS).state == "already_submitted"


async def test_the_button_does_not_report_an_earlier_press(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh that raises leaves the previous attempt's error in place.

    The coordinator only replaces its data when the update returns, so reading
    the error straight off it blamed this press for a failure that belonged to
    an earlier one, on a day whose readings had in fact reached Eneco.
    """
    set_sources(hass)
    hass.states.async_set("sensor.import_night", STATE_UNAVAILABLE)
    await setup_entry(hass, config_entry)
    await press_failing(hass)

    set_sources(hass)
    coordinator = coordinator_of(config_entry)

    async def unwritable(subentry_id: str, state: dict[str, Any]) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(coordinator._store, "async_save", unwritable)  # noqa: SLF001
    coordinator.data.submitted_date = None
    await press(hass)

    assert len(submissions(mock_portal)) == 1


async def test_the_repair_goes_when_the_entry_is_disabled(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A card nobody can act on must not outlive the entry that raised it.

    Only a submission clears the repair, and a disabled entry makes none, so
    once the card was made to survive restarts it stayed up for good. Setting
    the entry up again has to put it straight back.
    """
    aioclient_mock.post(
        f"{API}/accounts/{ACCOUNT}/meter-readings",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    for _ in range(REPAIR_AFTER_FAILURES):
        await press_failing(hass)

    issue_id = f"submission_failed_{config_entry.entry_id}_{METER_ID}"
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None

    await hass.config_entries.async_set_disabled_by(
        config_entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    await hass.config_entries.async_set_disabled_by(config_entry.entry_id, None)
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None


async def test_a_submission_in_flight_does_not_outlive_the_entry(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
    issue_registry: ir.IssueRegistry,
) -> None:
    """Removing an entry must not leave its store and its card behind.

    Unloading waits ten seconds for a task and then carries on without
    cancelling it, and one portal call can take three quarters of a minute, so
    a submission can still be running when the entry has gone. Writing then
    put the store file and the repair straight back.
    """
    aioclient_mock.post(
        f"{API}/accounts/{ACCOUNT}/meter-readings",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    coordinator = coordinator_of(config_entry)
    coordinator.data.failures = REPAIR_AFTER_FAILURES - 1

    key = f"{DOMAIN}.{config_entry.entry_id}.meters"
    issue_id = f"submission_failed_{config_entry.entry_id}_{METER_ID}"

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage

    # A task that outlived the ten second wait is already inside the update
    # when the entry goes, so the coordinator's own shutdown flag, which does
    # stop a fresh refresh, never gets a say. This is that task finishing.
    await coordinator._async_update_data()  # noqa: SLF001
    await hass.async_block_till_done()

    assert key not in hass_storage
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_a_submission_in_flight_raises_no_card_once_disabled(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Disabling the entry takes its cards down, and they stay down.

    A disabled entry is still configured, so a submission finishing after
    the disable raised the card again, with nothing to clear it until the
    entry came back. The failure is kept: enabling brings the card back.
    """
    aioclient_mock.post(
        f"{API}/accounts/{ACCOUNT}/meter-readings",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    set_sources(hass)
    await setup_entry(hass, config_entry)
    coordinator = coordinator_of(config_entry)
    coordinator.data.failures = REPAIR_AFTER_FAILURES - 1
    issue_id = f"submission_failed_{config_entry.entry_id}_{METER_ID}"

    await hass.config_entries.async_set_disabled_by(
        config_entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    await coordinator._async_update_data()  # noqa: SLF001
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    await hass.config_entries.async_set_disabled_by(config_entry.entry_id, None)
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None


async def test_a_start_behind_the_trigger_keeps_the_success(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The catch-up runs once Home Assistant tells it has started.

    That comes after it is running, and the trigger can fire in between.
    While that submission is still on the wire the date is not recorded yet,
    so the catch-up ran a second pass behind it, which found the date done
    and left already_submitted on the status sensor for a day that had in
    fact just succeeded. A trigger firing while still starting leaves the
    day to the catch-up instead, so it has to be running here.
    """
    release = asyncio.Event()

    async def answer(method: str, url: Any, data: Any) -> Any:
        await release.wait()
        return AiohttpClientMockResponse(method, url, json={"data": None})

    aioclient_mock.post(f"{API}/accounts/{ACCOUNT}/meter-readings", side_effect=answer)
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)

    hass.set_state(CoreState.not_running)
    config_entry.add_to_hass(hass)
    update_meter(hass, config_entry, **{CONF_SUBMIT_TIME: "12:00:00"})
    set_sources(hass)
    freezer.move_to(dt_util.now().replace(hour=11, minute=59, second=58))
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # Running, not yet told it started: the trigger fires, and its
    # submission is still on the wire.
    hass.set_state(CoreState.running)
    freezer.move_to(dt_util.now().replace(hour=12, minute=0, second=0))
    async_fire_time_changed(hass, dt_util.now())
    for _ in range(100):
        await asyncio.sleep(0)
    assert len(submissions(aioclient_mock)) == 1
    assert coordinator_of(config_entry).data.submitted_date is None

    # Told it started a couple of minutes later, with the date not recorded
    # yet because the call has not come back.
    freezer.move_to(dt_util.now().replace(hour=12, minute=2, second=0))
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    for _ in range(100):
        await asyncio.sleep(0)
    release.set()
    await hass.async_block_till_done()

    assert len(submissions(aioclient_mock)) == 1
    assert state_of(hass, STATUS).state == "success"


async def test_no_catch_up_is_started_while_stopping(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Shutting down is not the moment to start a submission.

    Home Assistant asks integrations not to start work it then has to wait
    for, and warns in the log about tasks still running at the final stage.
    A reading started now is dated today and would be sent again on the next
    start in any case.
    """
    hass.set_state(CoreState.not_running)
    config_entry.add_to_hass(hass)
    update_meter(hass, config_entry, **{CONF_SUBMIT_TIME: "06:00:00"})
    set_sources(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    hass.set_state(CoreState.stopping)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    assert submissions(mock_portal) == []


async def test_nothing_is_posted_when_the_meter_cannot_be_read(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The meter number comes from the register lookup made just before.

    When that lookup fails there is no meter number to send, and a batch
    without one is what the portal has refused since October 2026. The
    attempt fails on the lookup instead, with nothing posted.
    """
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    aioclient_mock.get(
        re.compile(rf"{re.escape(API)}/accounts/{ACCOUNT}/meter-readings/registers.*"),
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    aioclient_mock.post(f"{API}/accounts/{ACCOUNT}/meter-readings", json={"data": None})
    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press_failing(hass)

    assert submissions(aioclient_mock) == []
    assert state_of(hass, STATUS).state == "failed"


async def test_the_repair_keeps_the_ean_out_of_the_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Home Assistant appends the repairs of the domain to the diagnostics.

    It does so as they are, after the integration has redacted its own part,
    so a placeholder carrying the entry title put the whole EAN back into a
    file the README asks users to attach to a bug report.
    """
    aioclient_mock.post(
        f"{API}/accounts/{ACCOUNT}/meter-readings",
        status=HTTPStatus.INTERNAL_SERVER_ERROR,
        json={},
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)
    set_sources(hass)
    await setup_entry(hass, config_entry)
    for _ in range(REPAIR_AFTER_FAILURES):
        await press_failing(hass)

    issue = issue_registry.async_get_issue(
        DOMAIN, f"submission_failed_{config_entry.entry_id}_{METER_ID}"
    )
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["ean_end"] == EAN[-4:]

    # The file a user downloads, not only the part the integration writes.
    assert await async_setup_component(hass, "diagnostics", {})
    client = await hass_client()
    response = await client.get(
        f"/api/diagnostics/config_entry/{config_entry.entry_id}"
    )
    assert response.status == HTTPStatus.OK
    download = await response.text()
    assert json.loads(download)["issues"]
    assert EAN not in download

    # Every language has to name the same placeholders the repair hands over,
    # or the card shows the raw template.
    package = Path(__file__).parent.parent / "custom_components" / DOMAIN
    sources = [package / "strings.json", *sorted(package.glob("translations/*.json"))]
    for source in sources:
        text = json.loads(source.read_text(encoding="utf-8"))
        template = text["issues"]["submission_failed"]["description"]
        named = set(re.findall(r"{(\w+)}", template))
        assert named == set(issue.translation_placeholders), source.name


async def test_a_refused_login_does_not_log_the_address(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Home Assistant names the entry by its title when setup fails.

    An entry for a login titled after its address put that address in the
    warning, the one line a user pastes when sign in stops working.
    """
    aioclient_mock.post(
        "https://login.eneco.be/api/v1/authn",
        status=HTTPStatus.UNAUTHORIZED,
        json={"errorSummary": "Authentication failed"},
    )
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, title=login_title(EMAIL))

    with caplog.at_level(logging.DEBUG):
        assert not await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert "could not authenticate" in caplog.text
    assert EMAIL not in caplog.text


async def test_a_trigger_while_starting_leaves_the_day_to_the_catch_up(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The time going by during startup must not cost the day.

    The trigger is armed during setup, so it could fire before the sources
    were loaded, fail on them, and then make the catch-up stand down.
    """
    hass.set_state(CoreState.starting)
    # The clock of the tests reads 12:00.
    await setup_entry(hass, login_entry(**{CONF_SUBMIT_TIME: "12:01:00"}))
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    set_sources(hass)
    freezer.tick(timedelta(minutes=2))
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    assert len(submissions(mock_portal)) == 1
    assert state_of(hass, STATUS).state == "success"


async def test_sources_fixed_after_a_failed_day_catch_it_up(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Fixing a source the same day used to wait for tomorrow.

    Changing the sources only armed the trigger again, so the day the fix
    was for was lost unless the button was pressed.
    """
    # The clock of the tests reads 12:00, and the sources have no value.
    entry = await setup_entry(hass, login_entry(**{CONF_SUBMIT_TIME: "12:01:00"}))
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state_of(hass, STATUS).state == "failed"

    freezer.tick(timedelta(minutes=5))
    set_sources(hass)
    update_meter(hass, entry, **{CONF_SOURCES: {"offtake_day": "sensor.import_day"}})
    await hass.async_block_till_done()

    assert len(submissions(mock_portal)) == 1
    assert state_of(hass, STATUS).state == "success"


async def test_a_time_moved_before_now_catches_up_today(
    hass: HomeAssistant, mock_portal: AiohttpClientMocker
) -> None:
    """As a meter set up after its time does, not tomorrow."""
    set_sources(hass)
    await setup_entry(hass, login_entry(**{CONF_SUBMIT_TIME: "13:00:00"}))
    assert submissions(mock_portal) == []

    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": SUBMIT_TIME, "time": "11:00:00"},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert len(submissions(mock_portal)) == 1


async def test_a_change_during_a_submission_leaves_it_alone(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The submission running reads the meter as it was, and goes through.

    A catch-up queued behind it would find the day done and report it as
    already submitted, over the success it just had.
    """
    set_sources(hass)
    entry = await setup_entry(hass, login_entry(**{CONF_SUBMIT_TIME: "13:00:00"}))
    coordinator = coordinator_of(entry)
    real = coordinator.client.async_submit_readings
    release = asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> None:
        await release.wait()
        await real(*args, **kwargs)

    monkeypatch.setattr(coordinator.client, "async_submit_readings", held)
    lock = coordinator._store.lock(coordinator.subentry_id)  # noqa: SLF001
    # As the daily trigger starts it, so nothing waits on it.
    running = asyncio.create_task(coordinator.async_refresh())
    for _ in range(100):
        if lock.locked():
            break
        await asyncio.sleep(0)
    assert lock.locked()

    update_meter(hass, entry, **{CONF_SUBMIT_TIME: "11:00:00"})
    for _ in range(100):
        await asyncio.sleep(0)
    release.set()
    await running
    await hass.async_block_till_done()

    assert len(submissions(mock_portal)) == 1
    assert state_of(hass, STATUS).state == "success"


def test_the_portal_check_hides_names_and_addresses() -> None:
    """Its output is meant to be pasted, so nothing of a name may show.

    Asked to keep nothing, the mask kept the whole value: ``value[-0:]``.
    """
    spec = importlib.util.spec_from_file_location(
        "check_portal", Path(__file__).parent.parent / "tools" / "check-portal.py"
    )
    assert spec is not None and spec.loader is not None
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)

    assert tool.mask("Rue de la Loi 16, 1000 Bruxelles", 0) == "…"
    assert tool.mask("1234567890", 4) == "…7890"
    assert tool.plain("Home", 0) == "Home"


async def test_setting_the_time_it_has_tries_the_day_once(
    hass: HomeAssistant, mock_portal: AiohttpClientMocker
) -> None:
    """Only a change catches up: setting the same time again is none.

    An automation setting the time every minute while a source was down
    tried the day each time, and raised the repair within minutes. One set
    also tried twice, the update listener taking the change first.
    """
    entry = await setup_entry(hass, login_entry(**{CONF_SUBMIT_TIME: "13:00:00"}))
    for _ in range(3):
        await hass.services.async_call(
            "time",
            "set_value",
            {"entity_id": SUBMIT_TIME, "time": "11:00:00"},
            blocking=True,
        )
        await hass.async_block_till_done()

    assert state_of(hass, STATUS).state == "failed"
    assert coordinator_of(entry).data.failures == 1


async def test_started_within_the_second_of_a_trigger_left_for_later(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The catch-up stands down for the whole second its trigger fires in.

    A trigger that left the day to it while starting made it stand down
    too, when startup ended within that second, and the day was lost.
    """
    hass.set_state(CoreState.starting)
    await setup_entry(hass, login_entry(**{CONF_SUBMIT_TIME: "12:01:00"}))
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    set_sources(hass)
    freezer.tick(timedelta(milliseconds=400))
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    assert len(submissions(mock_portal)) == 1


async def test_the_schedule_stays_usable_after_an_unexpected_failure(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The time and the next submission come from the meter, not the attempt.

    Both went unavailable with the attempt, so the time could not be moved
    until a submission went through again, the next day at best.
    """
    set_sources(hass)
    await setup_entry(hass, config_entry)
    coordinator = coordinator_of(config_entry)

    async def broken() -> EnecoState:
        raise RuntimeError("Session is closed")

    monkeypatch.setattr(coordinator, "_async_submit", broken)
    await press(hass)

    assert not coordinator.last_update_success
    assert state_of(hass, STATUS).state == STATE_UNAVAILABLE
    assert state_of(hass, NEXT).state != STATE_UNAVAILABLE
    assert state_of(hass, SUBMIT_TIME).state != STATE_UNAVAILABLE


@pytest.mark.parametrize("how", ["reauth", "reconfigure", "reconfigure unnamed"])
async def test_the_same_password_confirmed_again_is_tried_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    how: str,
) -> None:
    """The entry's client keeps Okta's refusal until it is replaced.

    Confirming the password it already had changed nothing in the entry, so
    nothing reloaded it: once a locked account opened again, every night
    failed without asking Okta, and asked for the password once more. An
    entry migration left without a unique id gets one, a change, so it did
    not reload either.
    """
    okta = {"status": "SUCCESS"}
    lapsed = {"once": False}

    async def authn(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(
            method, url, json={"status": okta["status"], "sessionToken": "one-shot"}
        )

    async def registers(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        if lapsed["once"]:
            lapsed["once"] = False
            return AiohttpClientMockResponse(
                method, url, status=HTTPStatus.UNAUTHORIZED, json={}
            )
        return AiohttpClientMockResponse(
            method,
            url,
            json={
                "data": {
                    "ean": EAN,
                    "meterNumber": METER_NUMBER,
                    "energyType": "Electricity",
                    "registers": [
                        {"direction": d, "meterTimeFrameType": t}
                        for d in ("OffTake", "Injection")
                        for t in ("HI", "LO")
                    ],
                }
            },
        )

    # Registered first, so these answer before the defaults.
    aioclient_mock.post("https://login.eneco.be/api/v1/authn", side_effect=authn)
    aioclient_mock.get(
        re.compile(rf"{re.escape(API)}/accounts/{ACCOUNT}/meter-readings/registers.*"),
        side_effect=registers,
    )
    mock_login(
        aioclient_mock,
        accounts=[{"crmAccountNumber": ACCOUNT, "alias": "Home", "role": "owner"}],
    )
    mock_discovery(aioclient_mock)
    aioclient_mock.post(f"{API}/accounts/{ACCOUNT}/meter-readings", json={"data": None})
    set_sources(hass)
    config_entry.add_to_hass(hass)
    if how.endswith("unnamed"):
        hass.config_entries.async_update_entry(config_entry, unique_id=None)
    await setup_entry(hass, config_entry)

    # The token lapses on a night Okta has the account locked.
    okta["status"] = "LOCKED_OUT"
    lapsed["once"] = True
    await press_failing(hass)
    assert list(config_entry.async_get_active_flows(hass, {SOURCE_REAUTH}))

    # It opens again, and the same password is confirmed.
    okta["status"] = "SUCCESS"
    if how == "reauth":
        (flow,) = config_entry.async_get_active_flows(hass, {SOURCE_REAUTH})
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_PASSWORD: PASSWORD}
        )
    else:
        result = await config_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
        )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()

    await press(hass)
    assert len(submissions(aioclient_mock)) == 1


async def test_a_day_left_to_the_catch_up_keeps_its_time_after(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Only the catch-up it was left to may submit within the trigger's second.

    The mark stayed for the whole day, so a time moved later that day, or
    sources changed, submitted at once, before the time chosen.
    """
    hass.set_state(CoreState.starting)
    await setup_entry(hass, login_entry(**{CONF_SUBMIT_TIME: "12:01:00"}))
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    # Started, but the sources are not there yet: the catch-up fails.
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert state_of(hass, STATUS).state == "failed"

    freezer.tick(timedelta(minutes=1))
    set_sources(hass)
    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": SUBMIT_TIME, "time": "14:00:00"},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert submissions(mock_portal) == []


async def test_the_diagnostics_hold_nothing_personal(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A user is asked to attach them to an issue, in public."""
    set_sources(hass)
    await setup_entry(hass, config_entry)
    await press(hass)

    report = str(await async_get_config_entry_diagnostics(hass, config_entry))
    for secret in (PASSWORD, EMAIL, ACCOUNT, EAN, ADDRESS, METER_NUMBER):
        assert secret not in report, secret


def test_error_texts_hold_no_id_of_the_portal() -> None:
    """Every id a REST path or its query carries is taken out."""
    text = _endpoint(
        f"Connection timeout to host {API}/accounts/{ACCOUNT}/delivery-addresses/"
        f"{ADDRESS}/invoices and /accounts/{ACCOUNT}/contracts/1-1000/products"
        f" and /meter-readings?eans={EAN} done"
    )
    for secret in (ACCOUNT, ADDRESS, "1-1000", EAN):
        assert secret not in text, secret
    assert text.endswith(" done")


async def test_a_submission_failing_past_the_password_does_not_ask_for_it(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The portal giving no access token says nothing about the password.

    It still raised a prompt saying Eneco no longer accepts it, which stayed
    up after the next night went through.
    """
    set_sources(hass)
    await setup_entry(hass, config_entry)
    client = coordinator_of(config_entry).client

    async def no_token() -> str:
        raise EnecoAuthError("the portal returned no access token")

    monkeypatch.setattr(client, "_async_read_access_token", no_token)
    client._token = None  # noqa: SLF001
    await press_failing(hass)

    assert not client.refused
    assert state_of(hass, STATUS).attributes[ATTR_LAST_ERROR] == (
        "the portal returned no access token"
    )
    assert not list(config_entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def test_a_value_too_large_to_convert_is_no_reading(
    hass: HomeAssistant,
    mock_portal: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A finite value in MWh can come out of the conversion as infinity.

    round() then raised OverflowError, which nothing caught, and the
    attempt failed with a traceback instead of naming the source.
    """
    set_sources(hass)
    hass.states.async_set(
        "sensor.export_day",
        "1e306",
        {ATTR_UNIT_OF_MEASUREMENT: UnitOfEnergy.MEGA_WATT_HOUR},
    )
    await setup_entry(hass, config_entry)
    await press_failing(hass)

    assert submissions(mock_portal) == []
    assert state_of(hass, STATUS).attributes[ATTR_LAST_ERROR] == (
        "no usable value from sensor.export_day"
    )
