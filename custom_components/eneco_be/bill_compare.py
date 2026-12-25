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

"""The year billed held against what the price integration prices it at.

The electricity and gas price integrations (be_electricity_prices,
be_gas_prices) can check an Eneco bill: an entry of theirs names this
meter's bill sensor in its settings. That entry's bill_cost action prices
the meter's own history over the days the year covers, and the difference
is what Eneco billed above it. Nothing is asked when no entry names the
sensor, and nothing is set here to link them: the price entry's link is it.
"""

import logging
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .api_billing import amount
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The price integrations, and the key of their entry data naming the bill
# sensor they check.
PRICE_LINKS: Final = {
    "be_electricity_prices": "eneco_bill",
    "be_gas_prices": "bill_entity",
}
SERVICE: Final = "bill_cost"
# The action giving the energy price of each month, to project a bill with.
RATES: Final = "energy_rate"
# How the electricity entry refuses months before a change of contract.
SWITCHED: Final = "window_before_switch"
# The months a price entry prices on their own cards, a new customer's price,
# since it does not know the contract terms then in force. Gas lists them in
# both answers, electricity in bill_cost only.
OWN_CARD: Final = "months_on_own_card"


def _linked(hass: HomeAssistant, entity_id: str | None) -> list[ConfigEntry]:
    """Return the price entries checking the bill sensor, loaded first.

    One the user disabled checks nothing.
    """
    linked = [
        entry
        for domain, key in PRICE_LINKS.items()
        for entry in hass.config_entries.async_entries(domain)
        if entity_id is not None
        and entry.data.get(key) == entity_id
        and entry.disabled_by is None
    ]
    return sorted(linked, key=lambda e: e.state is not ConfigEntryState.LOADED)


def _price_entry(hass: HomeAssistant, entity_id: str) -> ConfigEntry | None:
    """Return the loaded price entry checking the bill sensor, if one does."""
    entry = next(iter(_linked(hass, entity_id)), None)
    return entry if entry and entry.state is ConfigEntryState.LOADED else None


class RatesUnavailableError(Exception):
    """The price entry checking the bill gave no rates; the text says why."""


class UnknownTermsError(RatesUnavailableError):
    """The price entry does not know the terms the contract was signed at.

    Its prices are a new customer's, and an amount worked out earlier may
    come from them as well: older versions did not say.
    """


def _names(answer: dict[str, Any], key: str) -> list[str]:
    """Return the names a price entry's answer lists under a key."""
    found = answer.get(key)
    if not isinstance(found, list):
        return []
    return [name for name in found if isinstance(name, str)]


def _register_prices(row: Any) -> set[float | None]:
    """Return the prices of an electricity month's registers."""
    registers = row.get("registers") if isinstance(row, dict) else None
    if not isinstance(registers, dict):
        return set()
    return {amount(price) for price in registers.values()}


def _by_register(row: Any) -> bool:
    """Return whether a month prices the meter's registers apart.

    No one price is then the whole volume's, as a bill with one energy line
    charges it, so the bill's own price stands.
    """
    prices = _register_prices(row)
    return None not in prices and len(prices) > 1


def _price(entry: ConfigEntry, row: dict[str, Any]) -> float | None:
    """Return a month's price per kWh, or None for none.

    Electricity gives one per register of the entry's meter, all the same
    here (:func:`_by_register`), as a card priced the same day and night
    gives on a bi-hourly meter.
    """
    if entry.domain != "be_electricity_prices":
        return amount(row.get("eur_per_kwh"))
    prices = _register_prices(row)
    return prices.pop() if len(prices) == 1 else None


async def async_energy_rates(
    hass: HomeAssistant, unique_id: str, start: str, end: str
) -> dict[str, float] | None:
    """Return the energy price of each month, VAT included.

    Given by the entry checking the bill sensor, or None when none does, or
    one too old to price by the month: the bill's own price then stands.
    Electricity is priced per register, and a meter whose registers are
    priced apart gives None too: no one price is its whole volume's. So does
    a period reaching back before a change of contract the electricity
    entry recorded.
    One that does but cannot answer raises RatesUnavailableError, since the
    bill's price can be far from today's, and an advance set from it far
    too low. So does one that could not read the card the contract was
    signed on: its months are then on their own cards, not the contract's.
    A gas entry with no such card to read, nor the contract's figures typed
    in its settings, raises UnknownTermsError.
    """
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    entry = next(iter(_linked(hass, entity_id)), None)
    if entry is None:
        return None
    if entry.state is not ConfigEntryState.LOADED:
        raise RatesUnavailableError(f"{entry.title} is not loaded")
    if not hass.services.has_service(entry.domain, RATES):
        return None
    try:
        answer = await hass.services.async_call(
            entry.domain,
            RATES,
            {"entry_id": entry.entry_id, "start": start, "end": end},
            blocking=True,
            return_response=True,
        )
    # Another integration's failure, whatever it raised: the next read asks
    # again.
    except Exception as err:
        _LOGGER.debug("%s gave no energy rates: %r", entry.title, err)
        if (
            entry.domain == "be_electricity_prices"
            and getattr(err, "translation_key", None) == SWITCHED
        ):
            # The period reaches back before a change of contract the entry
            # recorded: it prices none of the months before it, and the
            # bill's price stands for the period.
            return None
        why = str(err) or type(err).__name__
        raise RatesUnavailableError(f"{entry.title} gave no rates: {why}") from err
    answer = answer or {}
    signed = answer.get("signing_month_not_read")
    if isinstance(signed, str):
        raise RatesUnavailableError(
            f"{entry.title} could not read the card the contract was signed on "
            f"for {signed}"
        )
    if _names(answer, OWN_CARD):
        raise UnknownTermsError(
            f"{entry.title} does not know the terms the contract was signed "
            "at; type them in its settings"
        )
    months = answer.get("months")
    if (
        entry.domain == "be_electricity_prices"
        and isinstance(months, list)
        and any(_by_register(row) for row in months)
    ):
        _LOGGER.debug("%s prices the meter by register", entry.title)
        return None
    rates: dict[str, float] = {}
    for row in months if isinstance(months, list) else []:
        month = row.get("month") if isinstance(row, dict) else None
        price = _price(entry, row) if isinstance(row, dict) else None
        if not isinstance(month, str) or price is None:
            raise RatesUnavailableError(f"{entry.title} gave a rate that is no price")
        rates[month] = price
    if not rates:
        raise RatesUnavailableError(f"{entry.title} priced no month")
    return rates


def _result(error: str, **found: Any) -> dict[str, Any]:
    return {
        "expected": None,
        "difference": None,
        "covered": None,
        "price_entry": None,
        "entry_id": None,
        "error": error,
    } | found


# The lists a price entry's bill_cost names what it could not read or price
# in, each with what it says of them.
_NOT_COVERED: Final = (
    ("months_on_stand_in_card", "no card of its own for"),
    (OWN_CARD, "the contract terms in force are not known for"),
    ("months_not_read", "the green energy cost card could not be read for"),
    ("meters_not_read", "the recorder could not read"),
    ("network_months_not_read", "the network tariff sheet could not be read for"),
    ("profiles_not_read", "no profile of its own for"),
)


def _not_covered(answer: dict[str, Any]) -> str:
    """Say why a bill was not read and priced in full.

    The lists the price entry's answer gives are added to the reason, not
    put in its place: neither integration names every cause in one, and gas
    lists its stand-in months whatever its meter's history covers.
    """
    reasons = [
        "the meter's history does not cover every day of the bill, "
        "or not every day could be priced as billed"
    ]
    for key, says in _NOT_COVERED:
        if names := _names(answer, key):
            reasons.append(f"{says} {', '.join(names)}")
    # One month, not a list: the card the contract was signed on, which
    # every month is billed off, could not be read just now.
    signed = answer.get("signing_month_not_read")
    if isinstance(signed, str):
        reasons.append(
            f"the card the contract was signed on could not be read for {signed}"
        )
    return "; ".join(reasons)


async def async_compare(
    hass: HomeAssistant, unique_id: str, year: dict[str, Any]
) -> dict[str, Any]:
    """Return what the year is priced at by the entry checking its sensor.

    The difference is only given when the price entry answers that it read
    and priced every day of the year in full (``covered``): priced over fewer
    days, the cost would pass for a bill far from what was used.
    """
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    entry = None if entity_id is None else _price_entry(hass, entity_id)
    if entry is None:
        return _result("no electricity or gas price entry checks this bill")
    if not hass.services.has_service(entry.domain, SERVICE):
        return _result(
            f"{entry.title} cannot price a bill: update it",
            price_entry=entry.title,
            entry_id=entry.entry_id,
        )
    try:
        answer = await hass.services.async_call(
            entry.domain,
            SERVICE,
            {
                "entry_id": entry.entry_id,
                "start": year["period_start"],
                "end": year["period_end"],
            },
            blocking=True,
            return_response=True,
        )
    # Another integration's failure, whatever it raised: the bill read
    # stands, and the next read asks again.
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("%s did not price the bill: %r", entry.title, err)
        return _result(
            f"{entry.title} did not price the bill: {err}",
            price_entry=entry.title,
            entry_id=entry.entry_id,
        )
    cost = amount(answer.get("cost")) if answer is not None else None
    if answer is None or cost is None:
        return _result(
            f"{entry.title} priced nothing for the bill",
            price_entry=entry.title,
            entry_id=entry.entry_id,
        )
    expected = round(cost, 2)
    if answer.get("covered") is not True:
        return _result(
            _not_covered(answer),
            expected=expected,
            covered=False,
            price_entry=entry.title,
            entry_id=entry.entry_id,
        )
    return {
        "expected": expected,
        "difference": round(year["total"] - expected, 2),
        "covered": True,
        "price_entry": entry.title,
        "entry_id": entry.entry_id,
        "error": None,
    }
