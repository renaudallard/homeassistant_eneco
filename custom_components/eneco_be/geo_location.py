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

"""The charges made with the charge cards, as points on the map.

Only when asked for: a point keeps where a car stood, to the coordinates.
Each charge of the last weeks is one entity, there while the portal lists the
charge and gone once it is too old. They are in no registry, so none is left
behind.
"""

from base64 import b64encode
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast, override
from xml.sax.saxutils import escape

from homeassistant.components.geo_location import GeolocationEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_PICTURE, UnitOfLength
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util, location as location_util

from .charging_entity import card_tail
from .const import DOMAIN
from .emobility_api import ChargeSession
from .reimbursement import EmobilityConfigEntry

# The fill of a marker: a company card's charges, then a private card's.
COMPANY_COLOUR = "#0f6d3a"
PRIVATE_COLOUR = "#b35c00"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Keep a point on the map for every charge the last read lists for it."""
    charging = cast(EmobilityConfigEntry, entry).runtime_data.charging
    if charging is None or not charging.mapped:
        return
    shown: dict[tuple[str, str], ChargeLocation] = {}

    @callback
    def _sync() -> None:
        """Add the charges that are new, and take away those that are gone."""
        if not charging.read:
            return
        wanted = {
            (card, session.started): session
            for card, sessions in charging.data.charges.items()
            for session in sessions
        }
        for key in set(shown) - set(wanted):
            entry.async_create_task(hass, shown.pop(key).async_remove())
        home = {evse.uid for evse in charging.data.evses}
        company = charging.data.company
        new = {
            key: ChargeLocation(
                hass,
                key[0],
                session,
                at_home=session.evse_uid in home,
                company=company.get(key[0]),
            )
            for key, session in wanted.items()
            if key not in shown
        }
        shown.update(new)
        if new:
            async_add_entities(new.values())

    _sync()
    entry.async_on_unload(charging.async_add_listener(_sync))


def marker(day: str | None, card: str, energy: Decimal | None, *, company: bool) -> str:
    """Return the picture of a marker: the day, the card and the kWh charged.

    The map labels a point without a picture with the first letter of its
    first three words, 531 for 536O 30/11/2026 18:48, which tells nothing.
    """
    kwh = ""
    # Only what a car takes, and fits: the portal's figures have no bound.
    if energy is not None and 0 <= energy < Decimal("999.5"):
        kwh = f"{int(energy.quantize(Decimal(1), ROUND_HALF_UP))} kWh"
    fill = COMPANY_COLOUR if company else PRIVATE_COLOUR
    text = '<text x="24" y="{}" font-size="{}"{}>{}</text>'
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48"'
        ' viewBox="0 0 48 48" font-family="sans-serif" fill="#fff"'
        ' text-anchor="middle">'
        f'<circle cx="24" cy="24" r="24" fill="{fill}"/>'
        + text.format(18, 11, ' font-weight="bold"', escape(day or ""))
        + text.format(29, 9, "", escape(card))
        + text.format(39, 9, "", kwh)
        + "</svg>"
    )
    return "data:image/svg+xml;base64," + b64encode(svg.encode()).decode("ascii")


class ChargeLocation(GeolocationEvent):
    """Where one charge was made, with the card that made it."""

    _attr_should_poll = False
    _attr_source = DOMAIN
    _attr_icon = "mdi:ev-station"
    _attr_unit_of_measurement = UnitOfLength.KILOMETERS
    # Drawn again from the other attributes, so not worth keeping.
    _unrecorded_attributes = frozenset({ATTR_ENTITY_PICTURE})

    def __init__(
        self,
        hass: HomeAssistant,
        card: str,
        session: ChargeSession,
        *,
        at_home: bool,
        company: bool | None,
    ) -> None:
        """Place the charge, and name it by its card and when it began."""
        self._card = card
        self._session = session
        self._at_home = at_home
        self._company = company
        started = dt_util.parse_datetime(session.started)
        began = dt_util.as_local(started) if started else None
        when = f"{began:%d/%m/%Y %H:%M}" if began else ""
        self._attr_name = f"{card_tail(card)} {when}".rstrip()
        # Short enough to be the label of a marker, which a time is not.
        self._day = f"{began:%d/%m}" if began else None
        self._attr_entity_picture = marker(
            self._day, card_tail(card), session.energy, company=bool(company)
        )
        self._attr_latitude = session.latitude
        self._attr_longitude = session.longitude
        # From home, which is what the state of such an entity is.
        metres = (
            location_util.distance(
                hass.config.latitude,
                hass.config.longitude,
                session.latitude,
                session.longitude,
            )
            if session.latitude is not None and session.longitude is not None
            else None
        )
        self._attr_distance = None if metres is None else metres / 1000

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the charge: its card, its times, its energy, its cost, its place."""
        session = self._session
        return {
            "card": card_tail(self._card),
            "day": self._day,
            "started": session.started,
            "ended": session.stopped,
            "energy_kwh": None if session.energy is None else float(session.energy),
            "cost": None if session.cost is None else float(session.cost),
            "price_per_kwh": None if session.price is None else float(session.price),
            "place": session.place,
            "city": session.city,
            "at_home": self._at_home,
            "company_card": self._company,
        }
