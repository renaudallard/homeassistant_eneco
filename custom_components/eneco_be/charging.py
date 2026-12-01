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

"""Read what a charge station is doing and the last charge of each charge card.

The portal gives both to the login of an e-mobility entry: the state of each
charge point of the station, and for every charge card the charges made with
it, at home or anywhere else.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import logging
from typing import Final, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import EnecoAuthError, EnecoConnectionError, EnecoError
from .const import DOMAIN
from .emobility_api import ChargeCard, ChargeSession, EmobilityClient, Evse

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL: Final = timedelta(minutes=10)
# The portal refuses a search over more than a year (HTTP 400, seen at 366
# days), so none is ever asked over more than this.
MAX_WINDOW: Final = timedelta(days=360)
# How far back a card's charges are asked for: as far as the portal lets the
# first time, to find the last charge of a card seldom used, then a month
# while it has none, as charges are listed when billed and can show days late.
LATER_LOOK: Final = timedelta(days=31)
# What the map holds: the charges of the last weeks, and no more of them
# than a map can show apart.
MAP_WINDOW: Final = timedelta(days=30)
MAX_MAPPED: Final = 50
# With every charge on the map, the older ones are read a year at a time back
# to the day the card began: once as the entry loads, then once a day, as
# they no longer change. A read of them that fails is tried again in an hour.
HISTORY_EVERY: Final = timedelta(days=1)
HISTORY_RETRY: Final = timedelta(hours=1)
# No card is older than this many years of searches.
MAX_HISTORY_WINDOWS: Final = 15
# The times are sent without a zone, the way the page does: a day more on
# each side covers whichever one the portal reads them in.
MARGIN: Final = timedelta(days=1)


# The states of a charge point with a car on it.
BUSY: Final = frozenset(
    {"charging", "suspendedev", "suspendedevse", "finishing", "occupied"}
)


@dataclass(frozen=True, slots=True)
class MonthTotals:
    """What a card charged since the month began, in kWh, by where."""

    home: Decimal
    public: Decimal
    fast: Decimal
    # What the portal counts for the charges at home, and how many they are.
    home_amount: Decimal
    home_charges: int


def _month(
    listed: list[ChargeSession], home: set[str], month_start: datetime
) -> MonthTotals:
    """Return what the charges begun this month add up to.

    At home is at the station's own charge points; elsewhere, a charge on
    direct current is a fast one. The sums match the portal's own, which it
    gives rounded to the kWh.
    """
    zero = Decimal(0)
    at_home, public, fast, amount, charges = zero, zero, zero, zero, 0
    for session in listed:
        started = dt_util.parse_datetime(session.started)
        if started is None or started < month_start:
            continue
        energy = session.energy or zero
        if session.evse_uid in home:
            at_home += energy
            amount += session.cost or zero
            charges += 1
        elif session.fast:
            fast += energy
        else:
            public += energy
    return MonthTotals(at_home, public, fast, amount, charges)


@dataclass(frozen=True, slots=True)
class ChargingData:
    """The charge points of the station, and the last charge of each card."""

    evses: tuple[Evse, ...]
    sessions: dict[str, ChargeSession | None]
    # By card, whether it is a company card.
    company: dict[str, bool]
    # By card, what it charged since the month began, and when that was.
    month: dict[str, MonthTotals]
    month_start: datetime
    # By card, the charges of the last weeks, to put on the map. Empty unless
    # that was asked for.
    charges: dict[str, tuple[ChargeSession, ...]]
    # By charge point, when the charge ended that its busy status never
    # followed: the portal has left one charging hours after the car was gone.
    ended: dict[str, str]


def _for_the_map(
    listed: list[ChargeSession], now: datetime
) -> tuple[ChargeSession, ...]:
    """Return the charges to put on the map: the recent ones that have a place.

    Those at the station itself too: the map groups the points that fall
    on one another, and opens the group.
    """
    since = now - MAP_WINDOW
    return tuple(
        session
        for session in listed
        if session.latitude is not None
        and (started := dt_util.parse_datetime(session.started)) is not None
        and started >= since
    )[-MAX_MAPPED:]


class ChargingCoordinator(DataUpdateCoordinator[ChargingData]):
    """Read the station's charge points and each card's last charge."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: EmobilityClient,
        station_id: str,
        *,
        mapped: bool = False,
        history: bool = False,
    ) -> None:
        """Bind the coordinator to the entry's charge station."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} charging",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.station_id = station_id
        # Whether the charges are kept for the map, and whether all of them
        # are, back to the first, rather than those of the last weeks.
        self.mapped = mapped
        self.history = mapped and history
        self._history: dict[str, tuple[ChargeSession, ...]] = {}
        self._history_due: datetime | None = None
        # The last charge found for each card, kept when a read finds none
        # newer, and the cards already looked a year back for.
        self._last: dict[str, ChargeSession] = {}
        self._looked_far: set[str] = set()
        # Whether a read ever went through: until one has there is no data,
        # and nothing to make sensors of.
        self.read = False

    def _since(
        self, card: str, now: datetime, until: datetime, month_start: datetime
    ) -> datetime:
        """Return from when to ask for the charges of a card, up to ``until``.

        From its last charge on once it has one, and from the start of the
        month at the latest, whose charges are added up. A last charge can
        be over a year ago: the search then covers what the portal allows,
        and finding nothing newer leaves the charge known standing.
        """
        furthest = until - MAX_WINDOW
        month = month_start - MARGIN
        known = self._last.get(card)
        started = dt_util.parse_datetime(known.started) if known else None
        if started is None:
            if card not in self._looked_far:
                return furthest
            return min(now - LATER_LOOK, month)
        since = min(dt_util.as_local(started) - MARGIN, month)
        if self.mapped:
            # The map shows weeks of charges, not only the last one.
            since = min(since, now - MAP_WINDOW - MARGIN)
        return max(since, furthest)

    async def _async_read_history(self, cards: list[ChargeCard], now: datetime) -> None:
        """Read every card's older charges, when they are wanted and due.

        A failure leaves the ones read before, and the rest of the read
        alone: the map is then short of them until the next try.
        """
        if not self.history or (
            self._history_due is not None and now < self._history_due
        ):
            return
        try:
            self._history = {
                card.identifier: await self._async_card_history(card, now)
                for card in cards
            }
        except EnecoConnectionError as err:
            _LOGGER.debug("Could not read the older charges: %s", err)
            self._history_due = now + HISTORY_RETRY
            return
        self._history_due = now + HISTORY_EVERY

    async def _async_card_history(
        self, card: ChargeCard, now: datetime
    ) -> tuple[ChargeSession, ...]:
        """Return the charges of a card older than the map's weeks, oldest first.

        A year at a time, as far as the portal lets one search reach, back
        to the day the card began. A card that does not say when it began
        is followed back until a year holds no charge.
        """
        began = dt_util.parse_datetime(card.started) if card.started else None
        until = now - MAP_WINDOW
        found: list[ChargeSession] = []
        for _ in range(MAX_HISTORY_WINDOWS):
            since = until - MAX_WINDOW
            listed = await self.client.async_get_sessions(card.identifier, since, until)
            found = listed + found
            if (began is None and not listed) or (began is not None and since <= began):
                break
            until = since
        return tuple(session for session in found if session.latitude is not None)

    @override
    async def _async_update_data(self) -> ChargingData:
        """Read the station and the charges of every card."""
        try:
            stations, cards = await self.client.async_get_products()
            station = next(
                (s for s in stations if s.identifier == self.station_id), None
            )
            if station is None:
                raise UpdateFailed("the login no longer lists the charge station")
            now = dt_util.now()
            sessions: dict[str, ChargeSession | None] = {}
            charges: dict[str, tuple[ChargeSession, ...]] = {}
            month: dict[str, MonthTotals] = {}
            home = {evse.uid for evse in station.evses}
            month_start = dt_util.start_of_local_day(now.replace(day=1))
            until = now + MARGIN
            await self._async_read_history(cards, now)
            for card in cards:
                listed = await self.client.async_get_sessions(
                    card.identifier,
                    self._since(card.identifier, now, until, month_start),
                    until,
                )
                found = listed[-1] if listed else None
                month[card.identifier] = _month(listed, home, month_start)
                if self.history:
                    # Everything read, old and new, each charge once.
                    older = self._history.get(card.identifier, ())
                    placed = (s for s in listed if s.latitude is not None)
                    charges[card.identifier] = tuple(
                        {s.started: s for s in (*older, *placed)}.values()
                    )
                elif self.mapped:
                    charges[card.identifier] = _for_the_map(listed, now)
                self._looked_far.add(card.identifier)
                known = self._last.get(card.identifier)
                if found is not None and (
                    known is None or found.started >= known.started
                ):
                    self._last[card.identifier] = found
                sessions[card.identifier] = self._last.get(card.identifier)
            ended = {
                evse.uid: stop
                for evse in station.evses
                if (stop := await self._async_ended(evse, until)) is not None
            }
        except EnecoAuthError as err:
            if self.client.refused:
                raise ConfigEntryAuthFailed(str(err)) from err
            raise UpdateFailed(str(err)) from err
        except EnecoError as err:
            raise UpdateFailed(str(err)) from err
        self.read = True
        company = {card.identifier: card.company for card in cards}
        return ChargingData(
            station.evses, sessions, company, month, month_start, charges, ended
        )

    async def _async_ended(self, evse: Evse, until: datetime) -> str | None:
        """Return when the charge a busy status stands for ended, if it has.

        The portal sets a charge point to charging as a charge begins, and
        has been seen to leave it there once the car was unplugged. A charge
        there that ended after the status was last updated says it is over.
        Not being able to ask leaves the status as the portal gives it.
        """
        updated = (
            dt_util.parse_datetime(evse.last_updated) if evse.last_updated else None
        )
        if evse.status.lower() not in BUSY or updated is None:
            return None
        try:
            stop = await self.client.async_get_last_stop(
                evse.uid, max(updated - MARGIN, until - MAX_WINDOW), until
            )
        except EnecoConnectionError as err:
            _LOGGER.debug("Could not read the charges at the station: %s", err)
            return None
        stopped = dt_util.parse_datetime(stop) if stop else None
        return stop if stopped is not None and stopped > updated else None
