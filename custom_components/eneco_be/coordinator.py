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

"""Collect meter readings from Home Assistant and submit them to Eneco."""

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import logging
from math import isfinite
from typing import TYPE_CHECKING, Any, override

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfEnergy,
    UnitOfVolume,
)
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .api import EnecoAuthError, EnecoClient, EnecoError, EnecoValidationError, Register
from .const import (
    CONF_ACCOUNT,
    CONF_EAN,
    CONF_ENERGY_TYPE,
    CONF_SOURCES,
    CONF_SUBMIT_TIME,
    DEFAULT_SUBMIT_TIME,
    DOMAIN,
    ELECTRICITY,
    GAS,
)

if TYPE_CHECKING:
    from . import EnecoConfigEntry

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

# The portal keeps a meter index in a signed 32 bit integer.
MAX_INDEX = 2**31 - 1

# How many consecutive failures before the user is told out loud.
REPAIR_AFTER_FAILURES = 3


class ReadingUnavailableError(EnecoError):
    """A configured source entity did not offer a usable value."""


class NothingMappedError(EnecoError):
    """No register has a source entity, so there is nothing to send."""


@dataclass(slots=True)
class EnecoState:
    """Outcome of the most recent submission attempt."""

    attempted: datetime | None = None
    succeeded: datetime | None = None
    submitted_date: date | None = None
    values: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    skipped: bool = False
    nothing_mapped: bool = False
    failures: int = 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON friendly form for the store."""
        return {
            "attempted": self.attempted.isoformat() if self.attempted else None,
            "succeeded": self.succeeded.isoformat() if self.succeeded else None,
            "submitted_date": (
                self.submitted_date.isoformat() if self.submitted_date else None
            ),
            "values": self.values,
            "error": self.error,
            "skipped": self.skipped,
            "nothing_mapped": self.nothing_mapped,
            "failures": self.failures,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EnecoState:
        """Rebuild a stored state, ignoring anything that no longer parses."""

        def moment(key: str) -> datetime | None:
            raw = data.get(key)
            return dt_util.parse_datetime(raw) if isinstance(raw, str) else None

        def whole(value: Any) -> int | None:
            """Return an integer, or None for anything that is not one."""
            try:
                return int(value)
            except (TypeError, ValueError):  # fmt: skip
                return None

        raw_date = data.get("submitted_date")
        submitted = dt_util.parse_date(raw_date) if isinstance(raw_date, str) else None
        raw_values = data.get("values")
        values = raw_values if isinstance(raw_values, dict) else {}
        return cls(
            attempted=moment("attempted"),
            succeeded=moment("succeeded"),
            submitted_date=submitted,
            values={
                str(key): reading
                for key, value in values.items()
                if (reading := whole(value)) is not None
            },
            error=data.get("error"),
            skipped=bool(data.get("skipped")),
            nothing_mapped=bool(data.get("nothing_mapped")),
            failures=whole(data.get("failures")) or 0,
        )


def repair_prefix(entry_id: str) -> str:
    """Return what the repair id of every meter of an entry starts with."""
    return f"submission_failed_{entry_id}_"


DATA_STORES: HassKey[dict[str, MeterStore]] = HassKey(DOMAIN)


class MeterStore:
    """The submission state of every meter of one login, in one file.

    Kept per entry rather than per meter so that a meter removed while its
    entry was not loaded leaves nothing behind: whatever the entry no longer
    has is dropped the next time it loads.

    One instance serves an entry for as long as Home Assistant runs, across
    reloads. A reload does not wait for a submission the daily trigger
    started, and the coordinator left running it has to record its outcome
    where the next one reads, without writing back the other meters as they
    stood before. Each meter also has a lock here that a submission holds, so
    the coordinator set up next waits for one still running and then sees
    the date it recorded.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Bind the store to an entry without reading it."""
        self._store = Store[dict[str, Any]](
            hass, STORAGE_VERSION, self.key_for(entry_id)
        )
        self._meters: dict[str, dict[str, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._loaded = False

    @staticmethod
    def for_entry(hass: HomeAssistant, entry_id: str) -> MeterStore:
        """Return the store of an entry, the same one across reloads."""
        stores = hass.data.setdefault(DATA_STORES, {})
        if (store := stores.get(entry_id)) is None:
            store = stores[entry_id] = MeterStore(hass, entry_id)
        return store

    @staticmethod
    def key_for(entry_id: str) -> str:
        """Return the storage key of an entry's meters."""
        return f"{DOMAIN}.{entry_id}.meters"

    async def async_load(self, keep: Iterable[str]) -> None:
        """Read the stored states once, dropping meters the entry lost."""
        if not self._loaded:
            stored = await self._store.async_load()
            raw = stored.get("meters") if isinstance(stored, dict) else None
            self._meters = raw if isinstance(raw, dict) else {}
            self._loaded = True
        wanted = set(keep)
        kept = {
            key: value
            for key, value in self._meters.items()
            if key in wanted and isinstance(value, dict)
        }
        if len(kept) != len(self._meters):
            self._meters = kept
            await self._store.async_save({"meters": dict(self._meters)})

    def lock(self, subentry_id: str) -> asyncio.Lock:
        """Return the lock a submission of one meter holds."""
        return self._locks.setdefault(subentry_id, asyncio.Lock())

    def get(self, subentry_id: str) -> dict[str, Any] | None:
        """Return the stored state of one meter, if there is one."""
        return self._meters.get(subentry_id)

    async def async_save(self, subentry_id: str, state: dict[str, Any]) -> None:
        """Record one meter's state and write every meter's back."""
        self._meters[subentry_id] = state
        # A copy: the store serialises later, and another meter may record its
        # own state in the meantime.
        await self._store.async_save({"meters": dict(self._meters)})

    @staticmethod
    async def async_remove_for(hass: HomeAssistant, entry_id: str) -> None:
        """Delete the file and forget the store, along with the entry."""
        store = hass.data.get(DATA_STORES, {}).pop(entry_id, None)
        if store is None:
            store = MeterStore(hass, entry_id)
        store._meters = {}
        await store._store.async_remove()


class EnecoCoordinator(DataUpdateCoordinator[EnecoState]):
    """Read the configured sensors and hand their values to the portal.

    Nothing is polled: a refresh means "submit the readings now". Operational
    failures are recorded in the state rather than raised, so the entities that
    report them stay available.
    """

    config_entry: EnecoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: EnecoConfigEntry,
        subentry_id: str,
        client: EnecoClient,
        store: MeterStore,
    ) -> None:
        """Initialise the coordinator without contacting the portal.

        The state the last run of Home Assistant knew is restored from the
        store straight away. Without it a restart looks exactly like a fresh
        install, and the guard against submitting a date twice would be gone
        with it.
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,
        )
        self.client = client
        self.subentry_id = subentry_id
        # What the subentry held when last seen: it can be removed while a
        # submission is still running, and that submission still needs it.
        self.meter: Mapping[str, Any] = entry.subentries[subentry_id].data
        self.data = EnecoState()
        self._unsub: CALLBACK_TYPE | None = None
        # The date the daily trigger last fired for, so a catch-up arriving
        # behind it stands down rather than running a second time.
        self._triggered: date | None = None
        # The date the trigger fired for while Home Assistant was starting,
        # and left to the catch-up.
        self._deferred: date | None = None
        self._store = store
        if stored := store.get(subentry_id):
            self.data = EnecoState.from_dict(stored)
            _LOGGER.debug("Restored %s", self.data)

    @callback
    def async_update_meter(self, meter: Mapping[str, Any]) -> None:
        """Take on a changed subentry: new sources, or a new time to submit.

        Today is caught up if its time has gone by and nothing went through,
        as for a meter just set up: a source fixed after a failed attempt,
        or a time moved before now, would otherwise wait for tomorrow. Not
        while a submission is running, which reads the meter as it was, and
        not for the meter as it already was: setting the same time again is
        no change, and the update listener may have taken this one first.
        """
        changed = meter != self.meter
        self.meter = meter
        self.async_schedule()
        self.async_update_listeners()
        if (
            changed
            and self.hass.state is CoreState.running
            and not self._store.lock(self.subentry_id).locked()
        ):
            # Whatever the trigger ran today is over: a day it got through
            # is skipped, and one it did not is tried again.
            self._triggered = None
            self.async_catch_up(self.hass)

    @property
    def _is_current(self) -> bool:
        """Return whether the meter is still part of a configured entry."""
        entry = self.hass.config_entries.async_get_entry(self.config_entry.entry_id)
        return entry is not None and self.subentry_id in entry.subentries

    @callback
    def async_review_repair(self) -> None:
        """Bring the repair card into line with the restored state."""
        self._async_review_repair(self.data)

    @callback
    def async_clear_repair(self) -> None:
        """Take the repair down with the entry that raised it.

        Only a submission clears it, and an entry that is unloaded makes none.
        Disabling one would otherwise leave the card up for good, naming a
        meter nobody is submitting for any more.
        """
        ir.async_delete_issue(self.hass, DOMAIN, self.repair_id)

    @property
    def repair_id(self) -> str:
        """Return the id of the repair raised for this meter."""
        return f"{repair_prefix(self.config_entry.entry_id)}{self.subentry_id}"

    @property
    def energy_type(self) -> str:
        """Return the kind of meter this coordinator submits for."""
        return str(self.meter.get(CONF_ENERGY_TYPE, ELECTRICITY))

    @property
    def submit_time(self) -> time:
        """Return the local time of day readings are sent."""
        configured = self.meter.get(CONF_SUBMIT_TIME, DEFAULT_SUBMIT_TIME)
        return dt_util.parse_time(configured) or time.fromisoformat(DEFAULT_SUBMIT_TIME)

    @property
    def next_submission(self) -> datetime:
        """Return when the next submission is due, in local time."""
        at = self.submit_time
        # The helper works to whole seconds and is inclusive of the moment it is
        # given, so asking from the current second hands back the trigger that
        # has just fired. Start from the next second and the answer is always
        # ahead. Add that second in UTC, the way the trigger itself does:
        # adding it to a local time throws the fold away, and inside the hour
        # the autumn clock change repeats that moves the probe an hour back.
        probe = dt_util.as_local(
            dt_util.utcnow().replace(microsecond=0) + timedelta(seconds=1)
        )
        return dt_util.find_next_time_expression_time(
            probe, [at.second], [at.minute], [at.hour]
        )

    @callback
    def async_schedule(self) -> None:
        """Arm the daily trigger, replacing any previous one."""
        self.async_cancel_schedule()
        at = self.submit_time

        async def _submit(now: datetime) -> None:
            if self.hass.state in (CoreState.not_running, CoreState.starting):
                # The sources may not be loaded yet, and spending the day on
                # them would make the catch-up stand down once Home Assistant
                # runs. That catch-up submits for today instead.
                _LOGGER.debug("Daily submission due while starting, left for later")
                self._deferred = dt_util.now().date()
                return
            _LOGGER.debug("Daily submission triggered at %s", now)
            self._triggered = dt_util.now().date()
            await self.async_refresh()

        self._unsub = async_track_time_change(
            self.hass, _submit, hour=at.hour, minute=at.minute, second=at.second
        )
        _LOGGER.debug("Next submission due %s", self.next_submission)

    @callback
    def async_catch_up(self, _hass: HomeAssistant) -> None:
        """Submit straight away if today's moment has already gone by.

        A wall clock trigger cannot fire while Home Assistant is down, so
        without this a restart across the configured time costs a whole day.
        The reading is dated today either way, and a date that has already been
        submitted is skipped, so the worst this can do is nothing.

        Called once Home Assistant is running, never during setup: reading a
        source sensor that its own integration has not added yet would spend
        the day's attempt on a value nobody has published. The argument is what
        async_at_started hands its callback; the coordinator has its own hass.
        """
        if self.hass.is_stopping:
            # Home Assistant asks integrations not to start work it will then
            # have to wait for, and a submission started now would be dated
            # today and sent again on the next start anyway.
            return
        now = dt_util.now()
        # Left here by a trigger that fired while starting: this catch-up,
        # the first once Home Assistant runs, takes it, and no later one.
        deferred = self._deferred == now.date()
        self._deferred = None
        # Whole seconds: the trigger fires for the whole of its own second, and
        # landing here in the middle of it would submit twice over, the second
        # of them reporting the day as already done. Unless it left the day
        # here.
        if now.time().replace(microsecond=0) <= self.submit_time and not deferred:
            return
        # Starting up can take minutes, so the trigger may already have gone
        # off, and its submission may still be on the wire with the date not
        # recorded yet. Either way today is spoken for.
        if self._triggered == now.date():
            return
        if self.data.submitted_date == now.date():
            return
        _LOGGER.debug("Today's submission was missed, catching up")
        # Not a background task: unloading the entry cancels those, and being
        # cancelled between a reading the portal has taken and the record of
        # it would offer the same date again. A date already submitted cannot
        # be corrected, so unload waits for this instead.
        self.config_entry.async_create_task(
            self.hass, self.async_refresh(), f"{DOMAIN} catch up"
        )

    @callback
    def async_cancel_schedule(self) -> None:
        """Cancel the daily trigger if one is armed."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    async def async_set_submit_time(self, value: time) -> None:
        """Change the time of day readings are sent and re-arm the trigger."""
        meter = {**self.meter, CONF_SUBMIT_TIME: value.isoformat()}
        if self._is_current:
            self.hass.config_entries.async_update_subentry(
                self.config_entry,
                self.config_entry.subentries[self.subentry_id],
                data=meter,
            )
        self.async_update_meter(meter)

    @override
    async def _async_update_data(self) -> EnecoState:
        """Submit, then remember the outcome across restarts.

        One submission per meter at a time, across reloads too, and from the
        latest state recorded: a coordinator from before a reload may have
        attempted one since this one restored its own.
        """
        async with self._store.lock(self.subentry_id):
            if stored := self._store.get(self.subentry_id):
                latest = EnecoState.from_dict(stored)
                if latest.attempted is not None and (
                    self.data.attempted is None
                    or latest.attempted > self.data.attempted
                ):
                    self.data = latest
            state = await self._async_submit()
            state.failures = self.data.failures + 1 if state.error else 0
            # Unloading waits ten seconds and then carries on without
            # cancelling, and one call can take three quarters of a minute, so
            # this can still be running once the entry or the meter is gone.
            # Writing then would put back the state and the repair that
            # removing it took away. A disabled entry keeps its state, and
            # its card comes back from it when the entry is enabled again.
            if self._is_current:
                if self.config_entry.disabled_by is None:
                    self._async_review_repair(state)
                await self._store.async_save(self.subentry_id, state.as_dict())
        return state

    @callback
    def _async_review_repair(self, state: EnecoState) -> None:
        """Raise a repair once failures stop looking like a blip.

        A failed status sensor is easy to never look at, and a household can go
        weeks without noticing that nothing is reaching Eneco.
        """
        if state.failures < REPAIR_AFTER_FAILURES:
            ir.async_delete_issue(self.hass, DOMAIN, self.repair_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.repair_id,
            is_fixable=False,
            # A card that only survives until the next restart is no use here:
            # nothing raises it again until the next submission, and there is
            # exactly one of those a day.
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="submission_failed",
            # Not the title, which carries the whole EAN: Home Assistant adds
            # every repair of the domain to the diagnostics as it is, past the
            # redaction the integration applies there.
            translation_placeholders={
                "ean_end": self.meter[CONF_EAN][-4:],
                "count": str(state.failures),
                "error": state.error or "",
            },
        )

    async def _async_submit(self) -> EnecoState:
        """Submit today's readings and report what happened.

        Never raises: everything that can go wrong is recorded in the state, so
        the entities reporting it stay available and an unexpected exception is
        the only thing that marks the coordinator failed.
        """
        now = dt_util.now()
        today = now.date()
        previous = self.data

        # Carry the last success forward, so one bad night does not erase the
        # timestamp and the values of a submission that did go through.
        state = EnecoState(
            attempted=now,
            succeeded=previous.succeeded,
            submitted_date=previous.submitted_date,
            values=dict(previous.values),
        )

        if previous.submitted_date == today:
            _LOGGER.debug("Readings for %s already submitted, skipping", today)
            state.skipped = True
            return state

        try:
            values = self._collect_values()
        except NothingMappedError:
            _LOGGER.debug("No source entity is mapped, nothing to submit")
            state.nothing_mapped = True
            return state
        except EnecoError as err:
            _LOGGER.warning("Skipping submission: %s", err)
            state.error = str(err)
            return state

        account = self.meter[CONF_ACCOUNT]
        ean = self.meter[CONF_EAN]
        try:
            # Asked for every time rather than stored with the entry, so an
            # entry set up before the meter number was sent carries on as it
            # is, and a replaced meter is followed without a reconfigure.
            meter = await self.client.async_get_meter(account, ean)
            await self.client.async_submit_readings(
                account,
                ean,
                meter.number,
                self.energy_type,
                today,
                values,
            )
        except EnecoAuthError as err:
            state.error = str(err)
            # Only a refusal of the password needs a new one. Anything failing
            # once Okta took it is the portal's, and the next night may pass.
            if self.client.refused:
                _LOGGER.warning("Eneco no longer accepts the stored password: %s", err)
                self.config_entry.async_start_reauth(self.hass)
            else:
                _LOGGER.warning("Could not sign in to submit the readings: %s", err)
        except EnecoValidationError as err:
            _LOGGER.warning("Eneco rejected the readings: %s", err)
            state.error = ", ".join(err.codes)
        except EnecoError as err:
            _LOGGER.warning("Could not submit the readings: %s", err)
            state.error = str(err)
        else:
            state.succeeded = now
            state.submitted_date = today
            state.values = {register.key: value for register, value in values.items()}
            _LOGGER.debug("Submitted %s for %s", state.values, today)

        return state

    def _collect_values(self) -> dict[Register, int]:
        """Return one whole unit value per mapped register.

        A register with no source entity is not part of the submission at all:
        a mechanical meter has no sensor, and a meter can be readable for some
        registers and not others.

        Among the registers that *are* mapped it is all or nothing, because a
        partial set would record an incoherent moment across them and the date
        cannot be submitted again to correct it.
        """
        mapping: Mapping[str, str] = self.meter.get(CONF_SOURCES, {})
        mapped = {key: entity for key, entity in mapping.items() if entity}
        if not mapped:
            raise NothingMappedError("no register has a source entity")

        values: dict[Register, int] = {}
        unusable: list[str] = []

        for key, entity_id in mapped.items():
            value = self._read_value(entity_id)
            if value is None:
                unusable.append(entity_id)
                continue
            values[Register.from_key(key)] = value

        if unusable:
            raise ReadingUnavailableError(f"no usable value from {', '.join(unusable)}")
        return values

    def _read_value(self, entity_id: str) -> int | None:
        """Return an entity's state in the meter's own unit, or None.

        Electricity meters are read in whole kWh and gas meters in whole cubic
        metres, which is what the portal stores for each.
        """
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            raw = float(state.state)
        except ValueError:
            return None
        # float() is happy with nan and inf, and round() is not: without this a
        # source stuck on either takes the whole coordinator down with it.
        if not isfinite(raw):
            _LOGGER.warning("%s reports %s, which is not a number", entity_id, raw)
            return None

        # Only a gas meter is read as a volume. The portal also answers Both
        # and Unknown, and the picker offers an energy sensor for either, so
        # asking for cubic metres here would refuse the sensor it just chose.
        gas = self.energy_type == GAS
        wanted = UnitOfVolume.CUBIC_METERS if gas else UnitOfEnergy.KILO_WATT_HOUR
        converter = VolumeConverter if gas else EnergyConverter

        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit != wanted:
            try:
                raw = converter.convert(raw, unit, wanted)
            except (HomeAssistantError, TypeError):  # fmt: skip
                _LOGGER.warning(
                    "%s reports %s, which cannot be read as %s", entity_id, unit, wanted
                )
                return None
            # A value finite in MWh can be past what a float holds in kWh.
            if not isfinite(raw):
                _LOGGER.warning("%s reports a value too large to read", entity_id)
                return None
        value = round(raw)

        # An index is never negative, and the portal keeps it in a 32 bit
        # integer. Beyond that the store cannot hold the number either, and it
        # would fail on the way out after the readings had been accepted.
        if not 0 <= value <= MAX_INDEX:
            _LOGGER.warning(
                "%s reports %s, which is not a meter index", entity_id, value
            )
            return None
        return value
