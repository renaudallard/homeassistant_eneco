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

"""Entities of an e-mobility entry: the reimbursement, the proposal, the button."""

from datetime import datetime
from typing import Any, override

from homeassistant.components.button import ButtonEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import EnecoError
from .const import ATTR_LAST_ERROR, DOMAIN
from .emobility_api import PORTAL_URL
from .reimbursement import ReimbursementCoordinator, band_sensors

EUR_PER_KWH = "EUR/kWh"


def station_device(station: str) -> DeviceInfo:
    """Return the device that stands for a charge station."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"emobility_{station}")},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer="Eneco",
        name="Eneco charge station",
        configuration_url=PORTAL_URL,
    )


class ReimbursementEntity(CoordinatorEntity[ReimbursementCoordinator]):
    """An entity of the charge station an e-mobility entry follows."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: ReimbursementCoordinator, key: str) -> None:
        """Attach the entity to the device that stands for the charge station."""
        super().__init__(coordinator)
        station = coordinator.station_id
        self._attr_translation_key = key
        self._attr_unique_id = f"{station}_{key}"
        self._attr_device_info = station_device(station)


class ReimbursementSensor(ReimbursementEntity, SensorEntity):
    """The reimbursement the portal holds now, VAT included."""

    _attr_native_unit_of_measurement = EUR_PER_KWH
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: ReimbursementCoordinator) -> None:
        """Name the sensor."""
        super().__init__(coordinator, "reimbursement")

    @property
    @override
    def native_value(self) -> float | None:
        """Return the reimbursement per kWh."""
        amount = self.coordinator.data.station.amount
        return None if amount is None else float(amount)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the change waiting, the last change and the bounds."""
        data = self.coordinator.data
        schedule = data.schedule
        change = data.last_change
        station = data.station
        return {
            "scheduled_amount": _float(schedule.amount) if schedule else None,
            "scheduled_from": schedule.run_date if schedule else None,
            "last_change_amount": _float(change.amount) if change else None,
            "last_change": change.modified_on if change else None,
            "minimum": _float(station.minimum),
            "maximum": _float(station.maximum),
        }


class ProposedReimbursementSensor(ReimbursementEntity, SensorEntity):
    """The price of the sensor followed, rounded up to the cent."""

    _attr_native_unit_of_measurement = EUR_PER_KWH
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: ReimbursementCoordinator) -> None:
        """Name the sensor."""
        super().__init__(coordinator, "proposed_reimbursement")

    @property
    @override
    def available(self) -> bool:
        """Return True: it is read off the price sensor, not the portal."""
        return True

    @property
    @override
    def native_value(self) -> float | None:
        """Return the reimbursement to ask for, once the price is this month's."""
        return _float(self.coordinator.proposal().amount)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the sensor followed and why there is no proposal, if none."""
        coordinator = self.coordinator
        bands = band_sensors(coordinator.hass, coordinator.price_entity)
        return {
            "price_entity": coordinator.price_entity,
            "day_night_mean": bands is not None,
            "reason": coordinator.proposal().reason,
            "automatic": coordinator.automatic,
        }


class LastRequestSensor(ReimbursementEntity, SensorEntity):
    """When a reimbursement was last asked for, and how much."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ReimbursementCoordinator) -> None:
        """Name the sensor."""
        super().__init__(coordinator, "last_request")

    @property
    @override
    def available(self) -> bool:
        """Return True: it shows what was stored, whatever the portal does."""
        return True

    @property
    @override
    def native_value(self) -> datetime | None:
        """Return when the last request was sent."""
        at = self.coordinator.handled.get("requested_at")
        return dt_util.parse_datetime(at) if isinstance(at, str) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the amount asked for and the last error."""
        handled = self.coordinator.handled
        data = self.coordinator.data
        return {
            "amount": handled.get("amount"),
            ATTR_LAST_ERROR: data.error if data is not None else None,
        }


class RequestReimbursementButton(ReimbursementEntity, ButtonEntity):
    """Ask for the proposed reimbursement now."""

    def __init__(self, coordinator: ReimbursementCoordinator) -> None:
        """Name the button."""
        super().__init__(coordinator, "request_reimbursement")

    @property
    @override
    def available(self) -> bool:
        """Return True: a press reads the portal first, and says why if that fails."""
        return True

    @override
    async def async_press(self) -> None:
        """Ask for the proposed reimbursement, and say why when none may be."""
        try:
            await self.coordinator.async_request_now()
        except EnecoError as err:
            raise HomeAssistantError(str(err)) from err


def _float(value: Any) -> float | None:
    """Return a decimal as a float for a state or an attribute."""
    return None if value is None else float(value)


def reimbursement_sensors(
    coordinator: ReimbursementCoordinator,
) -> list[SensorEntity]:
    """Return the sensors of an e-mobility entry."""
    return [
        ReimbursementSensor(coordinator),
        ProposedReimbursementSensor(coordinator),
        LastRequestSensor(coordinator),
    ]
