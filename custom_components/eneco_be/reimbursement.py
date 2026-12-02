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

"""Keep the reimbursement of an e-mobility charge station at the price paid.

An entry of this kind is a login on my.eneco-emobility.com and one charge
station of it, with nothing of the energy portal. As soon as the price sensor
it follows has the month's price, and again whenever that price is corrected,
the price rounded up to the cent is asked for as the reimbursement from that
day on, unless the portal already has it. On a day and night meter it is the
mean of the two. At most one request is made a day, the portal's own unit.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
import logging
import re
from typing import Any, Final, override
import unicodedata

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_EMAIL,
    CONF_PASSWORD,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    CoreState,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import EnecoAuthError, EnecoConnectionError, EnecoError
from .charging import ChargingCoordinator
from .const import (
    CONF_AUTO_REIMBURSE,
    CONF_KIND,
    CONF_MAP_CHARGES,
    CONF_MAP_HISTORY,
    CONF_PRICE_ENTITY,
    CONF_READ_CHARGING,
    CONF_STATION,
    DOMAIN,
    KIND_EMOBILITY,
    PRICE_DOMAIN,
    PRICE_UNITS,
)
from .emobility_api import ChargeStation, EmobilityClient, Schedule, TariffChange

_LOGGER = logging.getLogger(__name__)

PLATFORMS: Final = [Platform.BUTTON, Platform.GEO_LOCATION, Platform.SENSOR]

STORAGE_VERSION: Final = 1
UPDATE_INTERVAL: Final = timedelta(hours=6)
# Not before this on the 1st for a price sensor saying nothing of its month,
# which can still hold the last one's around midnight. One naming its month
# is taken as soon as it names this one.
RUN_FROM: Final = time(6, 0)
# A request that failed is not tried again sooner than this.
RETRY_AFTER: Final = timedelta(hours=1)
# How long after a request the portal is read once more. Read at once, it
# still lists the change as waiting and has not put it in its history, which
# it does within ten seconds; the sensors would show that until the next read,
# hours later.
READ_AGAIN_AFTER: Final = timedelta(minutes=1)
CENT: Final = Decimal("0.01")

# The day and night price sensors of a Belgian Electricity Prices entry.
BANDS: Final = ("price_peak", "price_offpeak")
# be_electricity_prices names the month of the card it prices in this
# attribute, in the words of the card: "december 2026", "décembre 2026".
ATTR_PUBLICATION: Final = "snapshot_publication"
ATTR_STALE: Final = "snapshot_stale"

_MONTHS: Final[dict[str, int]] = {
    name: number
    for number, names in enumerate(
        (
            ("january", "janvier", "januari", "januar"),
            ("february", "fevrier", "februari", "februar"),
            ("march", "mars", "maart", "marz"),
            ("april", "avril"),
            ("may", "mai", "mei"),
            ("june", "juin", "juni"),
            ("july", "juillet", "juli"),
            ("august", "aout", "augustus"),
            ("september", "septembre"),
            ("october", "octobre", "oktober"),
            ("november", "novembre"),
            ("december", "decembre", "dezember"),
        ),
        start=1,
    )
    for name in names
}
_MONTH_RE: Final = re.compile(r"\b([a-z]{3,9}) (20\d\d)\b")
_NUMERIC_MONTH_RE: Final = re.compile(r"\b(0[1-9]|1[0-2])/(20\d\d)\b")
_ISO_MONTH_RE: Final = re.compile(r"\b(20\d\d)-(0[1-9]|1[0-2])\b")
_MAX_LABEL: Final = 200


type EmobilityConfigEntry = ConfigEntry[ReimbursementCoordinator]


def is_emobility(entry: ConfigEntry) -> bool:
    """Return whether an entry is an e-mobility login rather than an energy one."""
    return entry.data.get(CONF_KIND) == KIND_EMOBILITY


def label_month(label: str) -> tuple[int, int] | None:
    """Return the year and month a card's publication label names, if any."""
    folded = "".join(
        char
        for char in unicodedata.normalize("NFKD", label[:_MAX_LABEL].lower())
        if not unicodedata.combining(char)
    )
    folded = " ".join(folded.split())
    for match in _MONTH_RE.finditer(folded):
        if (month := _MONTHS.get(match.group(1))) is not None:
            return int(match.group(2)), month
    if numeric := _NUMERIC_MONTH_RE.search(folded):
        return int(numeric.group(2)), int(numeric.group(1))
    return None


def _iso_month(label: str) -> tuple[int, int] | None:
    """Return the year and month a label gives as 2026-12, if it does.

    Good to say a price is this month's, not that it is not: Ecopower dates
    its card by the month its index settled, the one before.
    """
    match = _ISO_MONTH_RE.search(label[:_MAX_LABEL])
    return (int(match.group(1)), int(match.group(2))) if match else None


class StationGoneError(EnecoError):
    """The login works, and its charge station is not listed any more."""


@dataclass(frozen=True, slots=True)
class Proposal:
    """The reimbursement the price asks for, or why there is none yet."""

    amount: Decimal | None
    reason: str | None = None


@callback
def band_sensors(hass: HomeAssistant, entity_id: str) -> tuple[str, str] | None:
    """Return the day and night price sensors of the entry a price sensor is of.

    Belgian Electricity Prices has them on an entry billed on two bands, a
    bi-hourly meter or a digital one on a day and night card, whose current
    price switches between the two through the day. Disabled ones count:
    their price is then missing, and the current one is not taken instead.
    """
    registry = er.async_get(hass)
    item = registry.async_get(entity_id)
    if item is None or item.platform != PRICE_DOMAIN or item.config_entry_id is None:
        return None
    found = {
        other.translation_key: other.entity_id
        for other in er.async_entries_for_config_entry(registry, item.config_entry_id)
        if other.platform == PRICE_DOMAIN and other.translation_key in BANDS
    }
    if all(band in found for band in BANDS):
        return found[BANDS[0]], found[BANDS[1]]
    return None


def _price(hass: HomeAssistant, entity_id: str) -> Decimal | None:
    """Return the price a sensor holds, or None if it holds none."""
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        price = Decimal(state.state)
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 0 else None


@callback
def propose(hass: HomeAssistant, entity_id: str, now: datetime) -> Proposal:
    """Return the price rounded up to the cent, once it is this month's.

    A sensor naming the month its price is for must name this one and not
    say it is stale. One that names none, or whose label gives none that
    can be read (a quarter, nothing at all), is taken as it is, from 06:00
    on the 1st. On two bands, the price is the mean of the day and night
    prices.
    """
    price = _price(hass, entity_id)
    if price is None:
        return Proposal(None, "the price sensor has no price")
    state = hass.states.get(entity_id)
    attributes = state.attributes if state is not None else {}
    if attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in PRICE_UNITS:
        return Proposal(None, "the price sensor is not in EUR/kWh")
    if attributes.get(ATTR_STALE) is True:
        return Proposal(None, "the price sensor says its price is stale")
    label = str(attributes.get(ATTR_PUBLICATION) or "")
    this_month = (now.year, now.month)
    named = label_month(label)
    if named is not None and named != this_month:
        return Proposal(None, "the price sensor does not have this month's price yet")
    if (
        named is None
        and _iso_month(label) != this_month
        and now.day == 1
        and now.time() < RUN_FROM
    ):
        return Proposal(None, "the price sensor does not say its price is this month's")
    if (bands := band_sensors(hass, entity_id)) is not None:
        day, night = (_price(hass, band) for band in bands)
        if day is None or night is None:
            return Proposal(None, "the day or night price sensor has no price")
        price = (day + night) / 2
    return Proposal(price.quantize(CENT, rounding=ROUND_CEILING))


@dataclass(frozen=True, slots=True)
class ReimbursementData:
    """What the portal holds for the charge station."""

    station: ChargeStation
    schedule: Schedule | None
    # The newest changes of the history, oldest first.
    changes: tuple[TariffChange, ...]
    # Why the last request could not be made, if it could not.
    error: str | None = None

    @property
    def last_change(self) -> TariffChange | None:
        """Return the newest change of the history, if it has any."""
        return self.changes[-1] if self.changes else None


def expected(data: ReimbursementData) -> Decimal | None:
    """Return the amount the portal is at, or on its way to.

    A change waiting for its day comes first. Then the history, which has a
    change seconds after it was asked for, while the amount shown as current
    follows hours later. Each entry names the amount asked for before it, so
    the newest entries make a chain: when the amount shown is where that
    chain starts, or anywhere along it, the chain's end is where the portal
    is going. An amount the chain never passed through was set some other
    way, and stands.
    """
    if data.schedule is not None:
        return data.schedule.amount
    current = data.station.amount
    changes = data.changes
    if not changes or changes[-1].amount == current:
        return current
    for index in range(len(changes) - 1, -1, -1):
        if changes[index].previous == current:
            return changes[-1].amount
        if index and changes[index - 1].amount != changes[index].previous:
            # The chain ends here: what came before was not asked in a row.
            break
    return current


def held(data: ReimbursementData, amount: Decimal) -> bool:
    """Return whether the portal has an amount already, or will without us."""
    return expected(data) == amount


def refusal(data: ReimbursementData, amount: Decimal) -> str | None:
    """Return why the portal would not take an amount, if it would not."""
    station = data.station
    if not station.can_update:
        return "the portal does not let this reimbursement be changed"
    if station.dynamic:
        return "the charge station is reimbursed on a dynamic tariff"
    if data.schedule is not None and data.schedule.dynamic:
        # Replacing it would undo a choice made on the portal.
        return "a switch to the dynamic tariff is waiting on the portal"
    if (station.minimum is not None and amount < station.minimum) or (
        station.maximum is not None and amount > station.maximum
    ):
        return f"{amount} €/kWh is outside what the portal accepts"
    return None


def issue_prefix(entry_id: str) -> str:
    """Return how the ids of an entry's reimbursement cards start."""
    return f"reimbursement_outdated_{entry_id}_"


def issue_id(entry_id: str, now: datetime) -> str:
    """Return the id of the card saying the reimbursement is behind the price.

    One per month: a card the user ignored stays ignored when raised again
    under the same id, and next month's has to show.
    """
    return f"{issue_prefix(entry_id)}{now:%Y-%m}"


def sensor_issue_id(entry_id: str) -> str:
    """Return the id of the card saying the price sensor followed is gone."""
    return f"price_sensor_missing_{entry_id}"


class ReimbursementCoordinator(DataUpdateCoordinator[ReimbursementData]):
    """Read the reimbursement of a charge station and keep it at the price."""

    config_entry: EmobilityConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: EmobilityConfigEntry, client: EmobilityClient
    ) -> None:
        """Bind the coordinator to the entry's charge station."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} reimbursement",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.station_id: str = entry.data[CONF_STATION]
        self.price_entity: str = entry.options[CONF_PRICE_ENTITY]
        self.automatic: bool = entry.options.get(CONF_AUTO_REIMBURSE, True)
        self._store = Store[dict[str, Any]](
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        # The last request made, as stored.
        self.handled: dict[str, Any] = {}
        # The amount last held against the portal, which had it or was asked
        # for it: a price still asking for it needs no other look.
        self._looked: Decimal | None = None
        self._failed_at: datetime | None = None
        self._error: str | None = None
        # One read and request at a time: the button and the run by itself
        # each reading no change waiting would both send one.
        self._lock = asyncio.Lock()
        # What reads the station's status and the cards, when that is asked for.
        self.charging: ChargingCoordinator | None = None
        self._read_again: CALLBACK_TYPE | None = None

    @callback
    def _async_read_later(self) -> None:
        """Read the portal once more, a minute after a request."""

        @callback
        def _read(_now: datetime) -> None:
            self._read_again = None
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), f"{DOMAIN} reimbursement"
            )

        self._async_cancel_read_later()
        self._read_again = async_call_later(self.hass, READ_AGAIN_AFTER, _read)

    @callback
    def _async_cancel_read_later(self) -> None:
        """Drop the read planned after a request, if one is."""
        if self._read_again is not None:
            self._read_again()
            self._read_again = None

    @override
    async def async_shutdown(self) -> None:
        """Stop with the entry, or with Home Assistant, the planned read too."""
        self._async_cancel_read_later()
        await super().async_shutdown()

    async def async_load(self) -> None:
        """Restore the last request made."""
        stored = await self._store.async_load()
        self.handled = stored if isinstance(stored, dict) else {}

    def _requested_today(self, now: datetime) -> bool:
        """Return whether a request was already made on this local day."""
        at = self.handled.get("requested_at")
        made = dt_util.parse_datetime(at) if isinstance(at, str) else None
        return made is not None and dt_util.as_local(made).date() == now.date()

    @callback
    def proposal(self) -> Proposal:
        """Return the reimbursement the price asks for now."""
        return propose(self.hass, self.price_entity, dt_util.now())

    @callback
    def _due(self, now: datetime) -> bool:
        """Return whether a request may be made by itself now.

        Not twice a day: a change is dated by the day, and a sensor moving
        every hour must not reach the portal every hour. It does not ask
        whether the price is ready, only whether to look.
        """
        if not self.automatic or self._requested_today(now):
            return False
        return self._failed_at is None or now - self._failed_at >= RETRY_AFTER

    @callback
    def async_look(self, *_: Any) -> None:
        """Read the portal when the price asks for an amount not looked at yet."""
        now = dt_util.now()
        amount = propose(self.hass, self.price_entity, now).amount
        if self._due(now) and amount is not None and amount != self._looked:
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), f"{DOMAIN} reimbursement"
            )

    @callback
    def async_track_price(self) -> None:
        """Look again whenever a price followed asks for another amount.

        And at 06:00, when a sensor naming no month is first taken on the
        1st: its price need not move then, and the next read can be hours off.
        """

        @callback
        def _changed(_event: Event[EventStateChangedData]) -> None:
            if self.data is not None:
                # The proposed reimbursement sensor shows the price as it is.
                self.async_update_listeners()
            self.async_look()

        watched = [
            self.price_entity,
            *(band_sensors(self.hass, self.price_entity) or ()),
        ]
        self.config_entry.async_on_unload(
            async_track_state_change_event(self.hass, watched, _changed)
        )
        self.config_entry.async_on_unload(
            async_track_time_change(
                self.hass,
                self.async_look,
                hour=RUN_FROM.hour,
                minute=RUN_FROM.minute,
                second=1,
            )
        )

    @override
    async def _async_update_data(self) -> ReimbursementData:
        """Read the portal, and ask for the price if it is due.

        A request that fails leaves what was read standing, with the reason
        next to it: the reimbursement shown is still the portal's.
        """
        try:
            async with self._lock:
                data = await self._async_read()
                now = dt_util.now()
                if self._due(now):
                    try:
                        if await self._async_request(data, now):
                            data = await self._async_read_again(data)
                    except EnecoAuthError:
                        raise
                    except EnecoError:
                        # Told once where it was found, and kept for the
                        # last request sensor.
                        pass
        except EnecoAuthError as err:
            if self.client.refused:
                raise ConfigEntryAuthFailed(str(err)) from err
            raise UpdateFailed(str(err)) from err
        except StationGoneError as err:
            # No later try brings it back: setting up is not tried again
            # every few minutes, each time signing in.
            raise ConfigEntryError(str(err)) from err
        except EnecoError as err:
            raise UpdateFailed(str(err)) from err
        return ReimbursementData(data.station, data.schedule, data.changes, self._error)

    async def _async_read(self) -> ReimbursementData:
        """Read the charge station, its waiting change and its last change."""
        stations = await self.client.async_get_stations()
        station = next((s for s in stations if s.identifier == self.station_id), None)
        if station is None:
            raise StationGoneError("the login no longer lists the charge station")
        schedule = await self.client.async_get_schedule(self.station_id)
        changes = await self.client.async_get_changes(self.station_id)
        return ReimbursementData(station, schedule, tuple(changes))

    async def _async_read_again(self, data: ReimbursementData) -> ReimbursementData:
        """Read the portal after a request, to show what it has now.

        The request went through: a read failing here does not make it a
        failure, and what was read before it stands until the next read.
        """
        try:
            return await self._async_read()
        except EnecoError as err:
            _LOGGER.debug("Could not read the portal after the request: %s", err)
            return data

    async def async_request_now(self) -> None:
        """Ask for the proposed reimbursement now, even a second time a day.

        Nothing is sent when the portal already has it. Raises EnecoError
        saying why when nothing may be asked.
        """
        async with self._lock:
            data = await self._async_read()
            failure: EnecoError | None = None
            try:
                if await self._async_request(data, dt_util.now(), manual=True):
                    data = await self._async_read_again(data)
            except EnecoError as err:
                failure = err
            self.async_set_updated_data(
                ReimbursementData(
                    data.station, data.schedule, data.changes, self._error
                )
            )
        if failure is not None:
            raise failure

    async def _async_request(
        self, data: ReimbursementData, now: datetime, *, manual: bool = False
    ) -> bool:
        """Ask for the proposed reimbursement from today, unless already held.

        Returns whether a request was sent, and raises EnecoError saying why
        when none may be.
        """
        proposal = propose(self.hass, self.price_entity, now)
        amount = proposal.amount
        if amount is None:
            if manual:
                raise EnecoError(proposal.reason or "no price")
            return False
        if held(data, amount):
            self._settled(amount)
            return False
        if (problem := refusal(data, amount)) is not None:
            # Nothing a later try changes: the amount is not looked at again
            # until the price asks for another, or the portal is read anew.
            self._looked = amount
            self._problem(problem)
            raise EnecoError(problem)
        try:
            await self.client.async_set_amount(
                self.station_id,
                amount,
                dt_util.start_of_local_day(now),
                replace=data.schedule is not None,
            )
        except EnecoError as err:
            self._fail(now, str(err))
            raise
        _LOGGER.info(
            "Asked for a reimbursement of %s EUR/kWh from %s%s",
            amount,
            now.date(),
            " by hand" if manual else "",
        )
        self._settled(amount)
        self.handled = {"amount": str(amount), "requested_at": now.isoformat()}
        await self._store.async_save(self.handled)
        self._async_read_later()
        return True

    @callback
    def async_review_issue(self) -> None:
        """Raise a card while the price asks for what the portal does not have.

        Only when it is not kept at the price by itself. The card
        goes as soon as the portal has the amount, whoever set it there, and
        last month's goes with the month. While the price or the portal
        cannot be read, the card stays as it is: deleted, one the user
        ignored would come back fresh within the month.
        """
        self._async_review_sensor()
        now = dt_util.now()
        entry_id = self.config_entry.entry_id
        current = issue_id(entry_id, now)
        for domain, other in list(ir.async_get(self.hass).issues):
            if domain == DOMAIN and other.startswith(issue_prefix(entry_id)):
                if other != current:
                    ir.async_delete_issue(self.hass, DOMAIN, other)
        amount = propose(self.hass, self.price_entity, now).amount
        data = self.data
        if self.automatic or (
            data is not None
            and amount is not None
            and (held(data, amount) or refusal(data, amount) is not None)
        ):
            ir.async_delete_issue(self.hass, DOMAIN, current)
            return
        if amount is None or data is None or data.station.amount is None:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            current,
            is_fixable=True,
            # Raised again from the first read after a restart.
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="reimbursement_outdated",
            translation_placeholders={
                "amount": str(amount),
                "current": str(data.station.amount),
            },
            data={"entry_id": self.config_entry.entry_id},
        )

    @callback
    def _async_review_sensor(self) -> None:
        """Raise a card when the price sensor followed is gone.

        Renamed or removed, it leaves nothing to follow, and nothing would
        say so. Gone is no state and no entry in the registry, once Home
        Assistant runs: while it starts, a sensor has no state yet.
        """
        if self.hass.state is not CoreState.running:
            return
        card = sensor_issue_id(self.config_entry.entry_id)
        if (
            self.hass.states.get(self.price_entity) is not None
            or er.async_get(self.hass).async_get(self.price_entity) is not None
        ):
            ir.async_delete_issue(self.hass, DOMAIN, card)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            card,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="price_sensor_missing",
            translation_placeholders={"entity": self.price_entity},
        )

    def _fail(self, now: datetime, error: str) -> None:
        """Keep why a request could not be made, and hold the next try."""
        self._failed_at = now
        self._problem(error)

    def _problem(self, error: str) -> None:
        """Keep why no request was made, and log it when it is news."""
        error = error[:500]
        if error != self._error:
            _LOGGER.warning("Could not change the reimbursement: %s", error)
        self._error = error

    def _settled(self, amount: Decimal) -> None:
        """Note that the portal has an amount, or was just asked for it."""
        self._looked = amount
        self._failed_at = None
        self._error = None


def storage_key(entry_id: str) -> str:
    """Return the key of the store of an e-mobility entry."""
    return f"{DOMAIN}.reimbursement.{entry_id}"


async def async_setup_emobility(
    hass: HomeAssistant, entry: EmobilityConfigEntry
) -> bool:
    """Sign in to the e-mobility portal and follow the price."""
    session = async_create_clientsession(hass)
    client = EmobilityClient(session, entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD])
    try:
        await client.async_login()
    except EnecoAuthError as err:
        if client.refused:
            raise ConfigEntryAuthFailed(str(err)) from err
        raise ConfigEntryNotReady(str(err)) from err
    except EnecoConnectionError as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = ReimbursementCoordinator(hass, entry, client)
    await coordinator.async_load()
    await coordinator.async_config_entry_first_refresh()
    if entry.options.get(CONF_READ_CHARGING, True):
        coordinator.charging = ChargingCoordinator(
            hass,
            entry,
            client,
            coordinator.station_id,
            mapped=entry.options.get(CONF_MAP_CHARGES, False),
            history=entry.options.get(CONF_MAP_HISTORY, False),
        )
        # Not the first refresh that fails the setup: the reimbursement is
        # followed all the same, and the sensors come with the first read
        # that goes through.
        await coordinator.charging.async_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_track_price()
    # Every read, and every change of the price, looks at the card again.
    entry.async_on_unload(
        coordinator.async_add_listener(coordinator.async_review_issue)
    )
    coordinator.async_review_issue()

    @callback
    def _started(_hass: HomeAssistant) -> None:
        # Only now can a sensor with no state be told from one still loading,
        # and a price that came in while the entry was set up is seen.
        coordinator.async_review_issue()
        coordinator.async_look()

    entry.async_on_unload(async_at_started(hass, _started))
    credentials, options = dict(entry.data), dict(entry.options)

    async def _async_reload(hass: HomeAssistant, changed: ConfigEntry) -> None:
        # Only for new credentials or options: a new name is no reason to
        # sign in again and read every charge anew.
        if dict(changed.data) != credentials or dict(changed.options) != options:
            hass.config_entries.async_schedule_reload(changed.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


@callback
def _async_delete_cards(hass: HomeAssistant, entry_id: str) -> None:
    """Take down every card of an entry."""
    for domain, other in list(ir.async_get(hass).issues):
        if domain == DOMAIN and (
            other.startswith(issue_prefix(entry_id))
            or other == sensor_issue_id(entry_id)
        ):
            ir.async_delete_issue(hass, DOMAIN, other)


async def async_unload_emobility(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the entities of an e-mobility entry.

    Its card stays through a reload, or one the user ignored would come back
    fresh. A disabled entry follows nothing, and its card could not be acted
    on: that one goes.
    """
    if entry.disabled_by is not None:
        _async_delete_cards(hass, entry.entry_id)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_emobility(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop what was stored about the requests made, and the cards."""
    _async_delete_cards(hass, entry.entry_id)
    await Store[dict[str, Any]](
        hass, STORAGE_VERSION, storage_key(entry.entry_id)
    ).async_remove()
