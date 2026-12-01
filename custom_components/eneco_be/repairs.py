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

"""Fix flow of the card saying a charge station's reimbursement is behind the price."""

from typing import Any

from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .api import EnecoError
from .reimbursement import ReimbursementCoordinator, is_emobility


class ReimbursementRepairFlow(RepairsFlow):
    """Ask for the proposed reimbursement, as the button does."""

    def __init__(self, entry_id: str) -> None:
        """Bind the flow to the entry of the charge station."""
        self._entry_id = entry_id

    def _coordinator(self) -> ReimbursementCoordinator | None:
        """Return the coordinator of the entry, if it is loaded."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if (
            entry is None
            or entry.state is not ConfigEntryState.LOADED
            or not is_emobility(entry)
        ):
            return None
        coordinator: ReimbursementCoordinator = entry.runtime_data
        return coordinator

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Show the confirmation; the manager hands the issue id in here."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the reimbursement once confirmed."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="entry_not_loaded")
        if user_input is None:
            data = coordinator.data
            return self.async_show_form(
                step_id="confirm",
                description_placeholders={
                    "amount": str(coordinator.proposal().amount),
                    "current": str(data.station.amount if data else None),
                },
            )
        try:
            await coordinator.async_request_now()
        except EnecoError as err:
            # An abort keeps the card: the reimbursement is still behind.
            return self.async_abort(
                reason="request_failed", description_placeholders={"error": str(err)}
            )
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Return the fix flow of a reimbursement card."""
    return ReimbursementRepairFlow(str((data or {}).get("entry_id", "")))
