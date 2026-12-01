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

"""Diagnostics for the Eneco Belgium integration."""

from typing import Any, cast

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from . import EnecoConfigEntry
from .const import CONF_STATION
from .coordinator import EnecoState
from .reimbursement import EmobilityConfigEntry, ReimbursementCoordinator, is_emobility

TO_REDACT = {
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_STATION,
    "ean",
    "account",
    "address",
    "serial_number",
}


def _last_attempt(state: EnecoState) -> dict[str, Any]:
    """Return what one meter's last submission attempt did."""
    return {
        "attempted": state.attempted.isoformat() if state.attempted else None,
        "succeeded": state.succeeded.isoformat() if state.succeeded else None,
        "submitted_date": (
            state.submitted_date.isoformat() if state.submitted_date else None
        ),
        "values": state.values,
        "error": state.error,
        # Without these a run that sent nothing looks exactly like one that
        # sent everything: the timestamps and the values are carried over
        # from the last success either way.
        "skipped": state.skipped,
        "nothing_mapped": state.nothing_mapped,
        "failures": state.failures,
    }


def _bill(read: dict[str, Any]) -> dict[str, Any]:
    """Return what was read of one meter's bills, without their lines."""
    year = read.get("year") or {}
    card = read.get("card") or {}
    return {
        "card_version": card.get("version"),
        "product": card.get("product"),
        "bills": [
            {"invoice_type": bill["invoice_type"], "issued": bill["issued"]}
            for bill in year.get("bills", [])
        ],
        "lines": len(year.get("lines", [])),
        "error": read.get("error"),
        "comparison": {
            key: (read.get("comparison") or {}).get(key)
            for key in ("covered", "difference", "error")
        },
        "provision": {
            key: (read.get("provision") or {}).get(key)
            for key in (
                "monthly_advance",
                "period_cost",
                "volume_basis",
                "energy_price",
                "advance_split",
                "error",
            )
        },
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: EnecoConfigEntry
) -> dict[str, Any]:
    """Return what every meter is configured to do and how it last went.

    The meters are listed without their titles, which carry the whole EAN.
    """
    if is_emobility(entry):
        return _emobility(cast(EmobilityConfigEntry, entry))
    # runtime_data only exists while the entry is loaded, and the half that
    # matters when setup failed is the configuration itself.
    loaded = entry.state is ConfigEntryState.LOADED
    coordinators = entry.runtime_data.coordinators if loaded else {}
    bills = entry.runtime_data.bills if loaded else None
    read = bills.data if bills is not None else {}
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "state": entry.state.value,
        "meters": [
            {
                "data": async_redact_data(dict(subentry.data), TO_REDACT),
                "last_attempt": (
                    _last_attempt(coordinators[subentry_id].data)
                    if subentry_id in coordinators
                    else None
                ),
                "bill": _bill(read[subentry_id]) if subentry_id in read else None,
            }
            for subentry_id, subentry in entry.subentries.items()
        ],
    }


def _emobility(entry: EmobilityConfigEntry) -> dict[str, Any]:
    """Return what an e-mobility entry follows and what the portal holds."""
    loaded = entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data if loaded else None
    data = coordinator.data if coordinator is not None else None
    station = data.station if data is not None else None
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "state": entry.state.value,
        "handled": coordinator.handled if coordinator is not None else None,
        "station": (
            {
                "amount": str(station.amount),
                "can_update": station.can_update,
                "minimum": str(station.minimum),
                "maximum": str(station.maximum),
                "dynamic": station.dynamic,
            }
            if station is not None
            else None
        ),
        "scheduled": (
            str(data.schedule.amount)
            if data is not None and data.schedule is not None
            else None
        ),
        "last_change": (
            str(data.last_change.amount)
            if data is not None and data.last_change is not None
            else None
        ),
        "error": data.error if data is not None else None,
        "charging": _charging(coordinator),
    }


def _charging(coordinator: ReimbursementCoordinator | None) -> dict[str, Any] | None:
    """Return what the station does and how many cards have a last charge.

    No card number and no place: which charger a car stood at is nobody's
    business but the owner's.
    """
    charging = coordinator.charging if coordinator is not None else None
    if charging is None or not charging.read:
        return None
    sessions = charging.data.sessions
    return {
        "statuses": [evse.status for evse in charging.data.evses],
        "cards": len(sessions),
        "company_cards": sum(charging.data.company.values()),
        "cards_with_a_charge": sum(1 for last in sessions.values() if last),
        "charges_on_the_map": sum(len(c) for c in charging.data.charges.values()),
        "read": charging.last_update_success,
    }
