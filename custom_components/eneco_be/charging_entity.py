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

"""Entities of an e-mobility entry: the station's status, each card's last charge."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .charging import ChargingCoordinator, MonthTotals
from .const import DOMAIN
from .emobility_api import CARDS_URL, ChargeSession, Evse
from .reimbursement_entity import station_device

# The states the portal's own page has a word for, a charger's, and OCPI's
# beside them, all in lower case. UNKNOWN is left out: it is what Home
# Assistant already calls a state it does not know.
STATUSES: Final = (
    "available",
    "preparing",
    "charging",
    "suspendedevse",
    "suspendedev",
    "finishing",
    "reserved",
    "unavailable",
    "faulted",
    "outoforder",
    "occupied",
    "blocked",
    "inoperative",
    "planned",
    "removed",
)
STATUS: Final = "station_status"
DUE: Final = "reimbursement_this_month"
CARD_PREFIX: Final = "card_"


@dataclass(frozen=True, kw_only=True)
class CardSensorDescription(SensorEntityDescription):
    """Describes a sensor of a card and how to read it off its last charge."""

    value_fn: Callable[[ChargeSession], datetime | float | None]


def _float(value: Any) -> float | None:
    """Return a decimal as a float for a state or an attribute."""
    return None if value is None else float(value)


CARD_SENSORS: Final = (
    CardSensorDescription(
        key="last_charge",
        translation_key="last_charge",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda session: dt_util.parse_datetime(session.started),
    ),
    CardSensorDescription(
        key="last_charge_energy",
        translation_key="last_charge_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        value_fn=lambda session: _float(session.energy),
    ),
    CardSensorDescription(
        key="last_charge_cost",
        translation_key="last_charge_cost",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
        value_fn=lambda session: _float(session.cost),
    ),
)


@dataclass(frozen=True, kw_only=True)
class MonthSensorDescription(SensorEntityDescription):
    """Describes a sensor of what a card charged since the month began."""

    value_fn: Callable[[MonthTotals], Decimal]


MONTH_SENSORS: Final = tuple(
    MonthSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        # A sum that starts again each month, and can be put right by a
        # charge listed late: a total with its last reset, not one that
        # only ever grows.
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=1,
        value_fn=value_fn,
    )
    for key, value_fn in (
        ("home_this_month", lambda month: month.home),
        ("public_this_month", lambda month: month.public),
        ("fast_this_month", lambda month: month.fast),
    )
)


def card_device(card: str) -> DeviceInfo:
    """Return the device that stands for a charge card."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{CARD_PREFIX}{card}")},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer="Eneco",
        name=f"Eneco charge card {card_tail(card)}",
        configuration_url=CARDS_URL,
    )


def card_tail(card: str) -> str:
    """Return the end of a card's number, enough to tell two cards apart."""
    return "".join(char for char in card if char.isalnum())[-4:]


class StationStatusSensor(CoordinatorEntity[ChargingCoordinator], SensorEntity):
    """What a charge point of the station is doing, in the portal's words."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(STATUSES)

    def __init__(self, coordinator: ChargingCoordinator, uid: str, number: int) -> None:
        """Bind the sensor to one charge point, numbered when there are several."""
        super().__init__(coordinator)
        self._uid = uid
        if number:
            self._attr_translation_key = "station_status_numbered"
            self._attr_translation_placeholders = {"number": str(number)}
        else:
            self._attr_translation_key = "station_status"
        self._attr_unique_id = f"{coordinator.station_id}_{uid}_{STATUS}"
        self._attr_device_info = station_device(coordinator.station_id)

    @property
    def _evse(self) -> Evse | None:
        """Return the charge point as last read."""
        return next(
            (e for e in self.coordinator.data.evses if e.uid == self._uid), None
        )

    @property
    @override
    def available(self) -> bool:
        """Return whether the last read listed the charge point."""
        return super().available and self._evse is not None

    @property
    @override
    def native_value(self) -> str | None:
        """Return the state, or none for one this integration has no word for.

        Available once the charge a busy state stood for has ended: the
        portal can leave the state behind.
        """
        if self._uid in self.coordinator.data.ended:
            return "available"
        evse = self._evse
        status = evse.status.lower() if evse is not None else ""
        return status if status in STATUSES else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return since when the state holds, and since when it draws nothing.

        And what the portal itself says, with the end of the charge that
        tells otherwise, when the state shown is not the portal's.
        """
        evse = self._evse
        return {
            "last_updated": evse.last_updated if evse else None,
            "idle_since": evse.idle_since if evse else None,
            "portal_status": evse.status.lower() if evse else None,
            "charge_ended": self.coordinator.data.ended.get(self._uid),
        }


class CardSensor(CoordinatorEntity[ChargingCoordinator], SensorEntity):
    """One figure of the last charge made with a charge card."""

    _attr_has_entity_name = True
    entity_description: CardSensorDescription

    def __init__(
        self,
        coordinator: ChargingCoordinator,
        card: str,
        description: CardSensorDescription,
    ) -> None:
        """Bind the sensor to one card."""
        super().__init__(coordinator)
        self.entity_description = description
        self._card = card
        self._attr_unique_id = f"{card}_{description.key}"
        self._attr_device_info = card_device(card)

    @property
    def _session(self) -> ChargeSession | None:
        """Return the last charge found for the card."""
        return self.coordinator.data.sessions.get(self._card)

    @property
    @override
    def available(self) -> bool:
        """Return whether the last read still listed the card."""
        return super().available and self._card in self.coordinator.data.sessions

    @property
    @override
    def native_value(self) -> datetime | float | None:
        """Return the figure, or none while the card has no charge."""
        session = self._session
        return None if session is None else self.entity_description.value_fn(session)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the rest of the charge, on the sensor holding when it began.

        The place by its name and city only: where a car was is not kept to
        the street or the coordinates.
        """
        session = self._session
        if self.entity_description.key != "last_charge" or session is None:
            return None
        home = {evse.uid for evse in self.coordinator.data.evses}
        return {
            "ended": session.stopped,
            "price_per_kwh": _float(session.price),
            "place": session.place,
            "city": session.city,
            "at_home": session.evse_uid in home,
            "company_card": self.coordinator.data.company.get(self._card),
        }


class CardMonthSensor(CoordinatorEntity[ChargingCoordinator], SensorEntity):
    """What a card charged since the month began, at one kind of place."""

    _attr_has_entity_name = True
    entity_description: MonthSensorDescription

    def __init__(
        self,
        coordinator: ChargingCoordinator,
        card: str,
        description: MonthSensorDescription,
    ) -> None:
        """Bind the sensor to one card."""
        super().__init__(coordinator)
        self.entity_description = description
        self._card = card
        self._attr_unique_id = f"{card}_{description.key}"
        self._attr_device_info = card_device(card)

    @property
    @override
    def available(self) -> bool:
        """Return whether the last read still listed the card."""
        return super().available and self._card in self.coordinator.data.month

    @property
    @override
    def native_value(self) -> float:
        """Return the kWh charged since the month began."""
        return float(
            self.entity_description.value_fn(self.coordinator.data.month[self._card])
        )

    @property
    @override
    def last_reset(self) -> datetime:
        """Return when the month began."""
        return self.coordinator.data.month_start


class ReimbursementMonthSensor(CoordinatorEntity[ChargingCoordinator], SensorEntity):
    """What the company cards charged at the station this month comes to.

    The portal counts an amount for every charge at home, whichever card
    made it, and only a company card's is reimbursed: a private card's
    charges are left out.
    """

    _attr_has_entity_name = True
    _attr_translation_key = DUE
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: ChargingCoordinator) -> None:
        """Attach the sensor to the charge station."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.station_id}_{DUE}"
        self._attr_device_info = station_device(coordinator.station_id)

    @property
    def _counted(self) -> dict[str, MonthTotals]:
        """Return this month's sums of the company cards, by card."""
        data = self.coordinator.data
        return {
            card: month for card, month in data.month.items() if data.company.get(card)
        }

    @property
    @override
    def native_value(self) -> float:
        """Return the amount of their charges at home since the month began."""
        return float(sum((m.home_amount for m in self._counted.values()), Decimal(0)))

    @property
    @override
    def last_reset(self) -> datetime:
        """Return when the month began."""
        return self.coordinator.data.month_start

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the energy and the charges behind the amount, and whose."""
        counted = self._counted
        return {
            "energy_kwh": float(sum((m.home for m in counted.values()), Decimal(0))),
            "charges": sum(m.home_charges for m in counted.values()),
            "cards": sorted(card_tail(card) for card in counted),
        }


@callback
def charging_sensors(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: ChargingCoordinator
) -> list[SensorEntity]:
    """Return the sensors of the station's charge points and of the cards.

    A card another entry of the same login already has sensors for is left
    to that entry: a second set under the same ids would be refused.
    """
    if not coordinator.read:
        return []
    registry = er.async_get(hass)
    evses = coordinator.data.evses
    entities: list[SensorEntity] = [
        StationStatusSensor(coordinator, evse.uid, n + 1 if len(evses) > 1 else 0)
        for n, evse in enumerate(evses)
    ]
    if any(coordinator.data.company.values()):
        entities.append(ReimbursementMonthSensor(coordinator))
    for card in coordinator.data.sessions:
        taken = (
            registry.async_get(entity_id)
            for description in CARD_SENSORS
            if (
                entity_id := registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{card}_{description.key}"
                )
            )
        )
        if any(item and item.config_entry_id != entry.entry_id for item in taken):
            continue
        entities += [CardSensor(coordinator, card, d) for d in CARD_SENSORS]
        entities += [CardMonthSensor(coordinator, card, d) for d in MONTH_SENSORS]
    return entities


@callback
def async_prune_charging(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: ChargingCoordinator | None
) -> None:
    """Take away what is no longer read: everything, or what the read lacks.

    With no coordinator the reading is switched off, and the station's own
    sensors go too; otherwise those of a charge point no longer listed, and
    the month's sum once no card is a company's. Nothing is taken away on a
    read that failed: it says nothing of the cards.
    """
    if coordinator is not None and not coordinator.read:
        return
    cards: set[str] = set()
    wanted: set[str] = set()
    if coordinator is not None:
        data = coordinator.data
        cards = set(data.sessions)
        station = coordinator.station_id
        wanted = {f"{station}_{evse.uid}_{STATUS}" for evse in data.evses}
        if any(data.company.values()):
            wanted.add(f"{station}_{DUE}")
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            item.domain == "sensor"
            and item.unique_id.endswith((f"_{STATUS}", f"_{DUE}"))
            and item.unique_id not in wanted
        ):
            registry.async_remove(item.entity_id)
    # A card's sensors go with its device.
    devices = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        if any(
            domain == DOMAIN
            and key.startswith(CARD_PREFIX)
            and key.removeprefix(CARD_PREFIX) not in cards
            for domain, key in device.identifiers
        ):
            # Left to another entry of the login that still reads the card.
            devices.async_update_device(
                device.id, remove_config_entry_id=entry.entry_id
            )
