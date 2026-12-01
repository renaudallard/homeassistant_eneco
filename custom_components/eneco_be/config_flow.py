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

"""Config flow for the Eneco Belgium integration.

An entry is a login. Each meter it submits readings for is a subentry: the
first one is picked while setting the login up, and every other one is added
to it afterwards, without signing in again. An entry can instead be a login
on the e-mobility portal and one charge station, with no meters.
"""

from collections.abc import Mapping
import logging
from typing import Any, override

from aiohttp import ClientSession
import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import (
    EnecoAuthError,
    EnecoClient,
    EnecoConnectionError,
    EnecoError,
    EnecoNoAccountError,
)
from .const import (
    CONF_ACCOUNT,
    CONF_ADDRESS,
    CONF_ADJUST_ADVANCE,
    CONF_AUTO_REIMBURSE,
    CONF_EAN,
    CONF_ENERGY_TYPE,
    CONF_KIND,
    CONF_MAP_CHARGES,
    CONF_MAP_HISTORY,
    CONF_PRICE_ENTITY,
    CONF_READ_BILLS,
    CONF_READ_CHARGING,
    CONF_STATION,
    DOMAIN,
    KIND_EMOBILITY,
    PRICE_DOMAIN,
    PRICE_UNITS,
    SUBENTRY_METER,
)
from .emobility_api import ChargeStation, EmobilityClient
from .meter_flow import MeterSteps
from .migrate import VERSION, login_id, login_title, masked_login, meter_title
from .reimbursement import is_emobility

_LOGGER = logging.getLogger(__name__)


def _new_session(hass: HomeAssistant) -> ClientSession:
    """Return a cookie keeping session this flow is responsible for."""
    return async_create_clientsession(hass, auto_cleanup=False)


def _sign_in_error(client: EnecoClient | EmobilityClient) -> str:
    """Return the form error for a sign in that failed.

    Only a refusal is the password. Anything failing once Okta took it is
    the portal's, and saying the password was wrong would have it typed
    again, one more try with Okta each time.
    """
    return "invalid_auth" if client.refused else "sign_in_failed"


def _emobility_title(email: str) -> str:
    """Return the title of an e-mobility entry, without the address in it."""
    return f"eMobility {masked_login(email)}"


def _price_sensor(hass: HomeAssistant) -> str | None:
    """Return the price sensor of an electricity price entry, if there is one."""
    for item in er.async_get(hass).entities.values():
        if item.platform == PRICE_DOMAIN and item.translation_key == "current_price":
            return item.entity_id
    return None


def _price_errors(
    hass: HomeAssistant, user_input: dict[str, Any] | None
) -> dict[str, str]:
    """Return an error on the price picker unless it names a price per kWh.

    The unit is the one its state gives, or the registry's while it has no
    state.
    """
    if user_input is None:
        return {}
    entity_id = user_input[CONF_PRICE_ENTITY]
    state = hass.states.get(entity_id)
    known = er.async_get(hass).async_get(entity_id)
    unit = (
        state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if state is not None
        else known.unit_of_measurement
        if known is not None
        else None
    )
    return {} if unit in PRICE_UNITS else {CONF_PRICE_ENTITY: "not_a_price"}


REIMBURSEMENT_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PRICE_ENTITY): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor")
        ),
        vol.Required(CONF_AUTO_REIMBURSE, default=True): selector.BooleanSelector(),
        vol.Required(CONF_READ_CHARGING, default=True): selector.BooleanSelector(),
        vol.Required(CONF_MAP_CHARGES, default=False): selector.BooleanSelector(),
        vol.Required(CONF_MAP_HISTORY, default=False): selector.BooleanSelector(),
    }
)

CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
        ),
        vol.Required(CONF_PASSWORD): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
    }
)


class EnecoConfigFlow(MeterSteps[ConfigFlowResult], ConfigFlow, domain=DOMAIN):
    """Sign in, then walk down to the first meter of the login."""

    VERSION = VERSION

    def __init__(self) -> None:
        """Start with nothing discovered."""
        self._accounts = []
        self._credentials: dict[str, Any] = {}
        self._session: ClientSession | None = None
        self._stations: list[ChargeStation] = []
        self._station = ""

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask what to set up: an energy login, or a charge station."""
        return self.async_show_menu(
            step_id="user", menu_options=["energy", "emobility"]
        )

    async def async_step_energy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the portal credentials and sign in."""
        errors: dict[str, str] = {}

        if user_input is not None:
            await self.async_set_unique_id(login_id(user_input[CONF_EMAIL]))
            if self.source != SOURCE_RECONFIGURE:
                # Before signing in: a login that is set up already is where
                # its other meters go, and there is no point asking Okta.
                self._abort_if_unique_id_configured()
            # A fresh session per attempt: reusing one would leave the previous
            # Okta session cookie in place, and the portal would then happily
            # sign the earlier account back in.
            session = _new_session(self.hass)
            client = EnecoClient(
                session, user_input[CONF_EMAIL], user_input[CONF_PASSWORD]
            )
            try:
                await client.async_login()
                self._accounts = await client.async_get_accounts()
            except EnecoAuthError as err:
                _LOGGER.debug("Sign in refused: %s", err)
                # Only a dashboard listing no account is an account missing;
                # one that did not render, or a sign in again that failed, is
                # told as any other sign in: the password only when refused.
                errors["base"] = (
                    "no_accounts"
                    if isinstance(err, EnecoNoAccountError)
                    else _sign_in_error(client)
                )
                session.detach()
            except EnecoConnectionError as err:
                _LOGGER.debug("Portal unreachable: %s", err)
                errors["base"] = "cannot_connect"
                session.detach()
            except Exception:
                session.detach()
                raise
            else:
                self._replace_session(session)
                self._client = client
                self._credentials = user_input
                if self.source == SOURCE_RECONFIGURE:
                    return self._async_reconfigure_login()
                return await self.async_step_account()

        if user_input is not None:
            known_email = user_input[CONF_EMAIL]
        elif self.source == SOURCE_RECONFIGURE:
            # Asking the user to remember and retype the address the entry
            # already holds serves nobody.
            known_email = self._get_reconfigure_entry().data[CONF_EMAIL]
        else:
            known_email = None

        return self.async_show_form(
            # Its own text: reconfiguring picks no meter.
            step_id="reconfigure" if self.source == SOURCE_RECONFIGURE else "energy",
            data_schema=self.add_suggested_values_to_schema(
                CREDENTIALS_SCHEMA,
                {CONF_EMAIL: known_email} if known_email else None,
            ),
            errors=errors,
        )

    async def async_step_emobility(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in to the e-mobility portal and read the charge stations."""
        errors: dict[str, str] = {}
        reconfigure = self.source == SOURCE_RECONFIGURE

        if user_input is not None:
            session = _new_session(self.hass)
            client = EmobilityClient(
                session, user_input[CONF_EMAIL], user_input[CONF_PASSWORD]
            )
            try:
                await client.async_login()
                stations = await client.async_get_stations()
            except EnecoAuthError as err:
                _LOGGER.debug("E-mobility sign in refused: %s", err)
                errors["base"] = _sign_in_error(client)
            except EnecoConnectionError as err:
                _LOGGER.debug("E-mobility portal unreachable: %s", err)
                errors["base"] = "cannot_connect"
            else:
                if stations:
                    self._credentials = user_input
                    self._stations = stations
                    if reconfigure:
                        return self._async_reconfigure_emobility()
                    return await self.async_step_station()
                errors["base"] = "no_stations"
            finally:
                # Only used to list the charge stations; setup signs in again.
                session.detach()

        if user_input is not None:
            known_email = user_input[CONF_EMAIL]
        elif reconfigure:
            known_email = self._get_reconfigure_entry().data[CONF_EMAIL]
        else:
            known_email = None
        return self.async_show_form(
            # Its own text: reconfiguring picks no station and no price.
            step_id="emobility_reconfigure" if reconfigure else "emobility",
            data_schema=self.add_suggested_values_to_schema(
                CREDENTIALS_SCHEMA,
                {CONF_EMAIL: known_email} if known_email else None,
            ),
            errors=errors,
        )

    async def async_step_emobility_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Take the new credentials of a charge station's login."""
        return await self.async_step_emobility(user_input)

    def _async_reconfigure_emobility(self) -> ConfigFlowResult:
        """Store new credentials, if they still reach the charge station."""
        entry = self._get_reconfigure_entry()
        station = entry.data[CONF_STATION]
        if all(s.identifier != station for s in self._stations):
            return self.async_abort(reason="station_missing")
        email = self._credentials[CONF_EMAIL]
        renamed = (
            {"title": _emobility_title(email)}
            if login_id(email) != login_id(entry.data[CONF_EMAIL])
            else {}
        )
        return self._async_update_and_finish(
            entry, data={**entry.data, **self._credentials}, **renamed
        )

    async def async_step_station(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the charge station, unless the login has only one."""
        if user_input is None and len(self._stations) == 1:
            user_input = {CONF_STATION: self._stations[0].identifier}
        if user_input is not None:
            self._station = user_input[CONF_STATION]
            await self.async_set_unique_id(f"{KIND_EMOBILITY}_{self._station}")
            self._abort_if_unique_id_configured(error="station_configured")
            return await self.async_step_reimbursement()
        options = [
            selector.SelectOptionDict(value=station.identifier, label=station.name)
            for station in self._stations
        ]
        return self.async_show_form(
            step_id="station",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_STATION): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options)
                    )
                }
            ),
        )

    async def async_step_reimbursement(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the price to follow, and create the entry."""
        errors = _price_errors(self.hass, user_input)
        if user_input is not None and not errors:
            return self.async_create_entry(
                title=_emobility_title(self._credentials[CONF_EMAIL]),
                data={
                    **self._credentials,
                    CONF_KIND: KIND_EMOBILITY,
                    CONF_STATION: self._station,
                },
                options=user_input,
            )
        suggested = _price_sensor(self.hass)
        return self.async_show_form(
            step_id="reimbursement",
            data_schema=self.add_suggested_values_to_schema(
                REIMBURSEMENT_SCHEMA,
                user_input or ({CONF_PRICE_ENTITY: suggested} if suggested else None),
            ),
            errors=errors,
        )

    @override
    async def _async_meter_done(self, meter: dict[str, Any]) -> ConfigFlowResult:
        """Create the login with the meter just picked as its first."""
        return self.async_create_entry(
            title=login_title(self._credentials[CONF_EMAIL]),
            data=self._credentials,
            subentries=[
                {
                    "data": meter,
                    "subentry_type": SUBENTRY_METER,
                    "title": meter_title(meter[CONF_ENERGY_TYPE], meter[CONF_EAN]),
                    "unique_id": meter[CONF_EAN],
                }
            ],
        )

    def _async_reconfigure_login(self) -> ConfigFlowResult:
        """Store new credentials, if they still reach every meter set up.

        The meters stay as they are, so a login that cannot see the account
        of one of them would leave it failing every night.
        """
        entry = self._get_reconfigure_entry()
        if self.unique_id != entry.unique_id:
            other = self.hass.config_entries.async_entry_for_domain_unique_id(
                DOMAIN, self.unique_id or ""
            )
            if other is not None:
                return self.async_abort(reason="login_in_use")
        reachable = {account.number for account in self._accounts}
        if any(
            subentry.data[CONF_ACCOUNT] not in reachable
            for subentry in entry.subentries.values()
        ):
            return self.async_abort(reason="accounts_missing")
        # A name the user gave the entry stays, unless it is another login.
        # Told by the email: migration can leave an entry with no unique id.
        renamed = (
            {"title": login_title(self._credentials[CONF_EMAIL])}
            if self.unique_id != login_id(entry.data[CONF_EMAIL])
            else {}
        )
        return self._async_update_and_finish(
            entry, unique_id=self.unique_id, data=self._credentials, **renamed
        )

    def _async_update_and_finish(
        self, entry: ConfigEntry, **changes: Any
    ) -> ConfigFlowResult:
        """Update the entry and get it running on the change.

        A loaded entry reloads itself from its update listener when its
        credentials change. One that failed to set up has no listener, and
        must be reloaded from here or it stays failed. So must a loaded one
        given the credentials it already had, whatever else changes: its
        client keeps a refusal of them, and only a new one asks Okta again.
        """
        if not entry.update_listeners:
            return self.async_update_reload_and_abort(entry, **changes)
        if "data_updates" in changes:
            changes["data"] = {**entry.data, **changes.pop("data_updates")}
        same = dict(changes.get("data", entry.data)) == dict(entry.data)
        self.hass.config_entries.async_update_entry(entry, **changes)
        if same:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_update_and_abort(entry)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the credentials the login signs in with."""
        if is_emobility(self._get_reconfigure_entry()):
            return await self.async_step_emobility(user_input)
        return await self.async_step_energy(user_input)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle credentials the portal no longer accepts."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password again and verify it."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            session = _new_session(self.hass)
            client: EnecoClient | EmobilityClient = (
                EmobilityClient if is_emobility(entry) else EnecoClient
            )(session, entry.data[CONF_EMAIL], user_input[CONF_PASSWORD])
            try:
                await client.async_login()
            except EnecoAuthError:
                errors["base"] = _sign_in_error(client)
            except EnecoConnectionError:
                errors["base"] = "cannot_connect"
            else:
                return self._async_update_and_finish(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
            finally:
                # Only used to check the password; the reload signs in again.
                session.detach()

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    )
                }
            ),
            description_placeholders={CONF_EMAIL: entry.data[CONF_EMAIL]},
            errors=errors,
        )

    @callback
    def _replace_session(self, session: ClientSession) -> None:
        """Adopt a signed in session, releasing any earlier one."""
        if self._session is not None:
            self._session.detach()
        self._session = session

    @callback
    @override
    def async_remove(self) -> None:
        """Release the session when the flow ends, however it ends."""
        if self._session is not None:
            self._session.detach()
            self._session = None

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the subentries a login can have: its meters."""
        if is_emobility(config_entry):
            return {}
        return {SUBENTRY_METER: MeterSubentryFlow}

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the flow that turns the optional features on and off."""
        return EnecoOptionsFlow()


class MeterSubentryFlow(MeterSteps[SubentryFlowResult], ConfigSubentryFlow):
    """Add a meter to a login, or change what one submits and when.

    Both go through the client the loaded entry already signed in with.
    """

    def __init__(self) -> None:
        """Start with nothing discovered."""
        self._accounts = []

    def _signed_in_client(self) -> EnecoClient | None:
        """Return the client of the entry, if it is loaded."""
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return None
        client: EnecoClient = entry.runtime_data.client
        return client

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Read the accounts of the login and walk down to a new meter."""
        self._client = self._signed_in_client()
        if self._client is None:
            return self.async_abort(reason="entry_not_loaded")
        try:
            self._accounts = await self._client.async_get_accounts()
        except EnecoError as err:
            return self.async_abort(
                reason="cannot_connect", description_placeholders={"error": str(err)}
            )
        return await self.async_step_account()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Offer the sources and the time again, for the registers of today.

        The registers are asked for afresh: a meter replaced since it was set
        up can have different ones.
        """
        self._client = self._signed_in_client()
        if self._client is None:
            return self.async_abort(reason="entry_not_loaded")
        meter = self._get_reconfigure_subentry().data
        self._current = meter
        self._account = meter[CONF_ACCOUNT]
        self._address = meter[CONF_ADDRESS]
        return await self._async_load_registers(meter[CONF_EAN])

    @override
    async def _async_meter_done(self, meter: dict[str, Any]) -> SubentryFlowResult:
        """Add the meter, or store its new sources and time."""
        title = meter_title(meter[CONF_ENERGY_TYPE], meter[CONF_EAN])
        if self.source == SOURCE_RECONFIGURE:
            # The entry's update listener takes the change from here: it rearms
            # the trigger without signing in again.
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=title,
                data=meter,
            )
        return self.async_create_entry(
            title=title, data=meter, unique_id=meter[CONF_EAN]
        )


OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_READ_BILLS, default=False): selector.BooleanSelector(),
        vol.Required(CONF_ADJUST_ADVANCE, default=False): selector.BooleanSelector(),
    }
)


class EnecoOptionsFlow(OptionsFlow):
    """Turn the reading of bills on or off, or set what a charge station follows."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options, and store them as they are submitted."""
        if is_emobility(self.config_entry):
            return await self.async_step_reimbursement()
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )

    async def async_step_reimbursement(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the price followed, or whether it is asked for on its own."""
        errors = _price_errors(self.hass, user_input)
        if user_input is not None and not errors:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="reimbursement",
            data_schema=self.add_suggested_values_to_schema(
                REIMBURSEMENT_SCHEMA, user_input or self.config_entry.options
            ),
            errors=errors,
        )
