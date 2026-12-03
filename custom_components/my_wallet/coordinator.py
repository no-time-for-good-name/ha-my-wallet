"""Data update coordinator for a single wallet."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_BASE_CURRENCY,
    CONF_CASH_AMOUNT,
    CONF_REBALANCE_PRECISION,
    CONF_SCAN_INTERVAL,
    CONF_VALORS,
    DEFAULT_REBALANCE_PRECISION,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_REBALANCE_PRECISION,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    VALOR_AMOUNT,
    VALOR_SYMBOL,
    VALOR_TARGET_SHARE,
)
from .yahoo import Quote, fetch_fx_rates, fetch_quotes

_LOGGER = logging.getLogger(__name__)


@dataclass
class ValorData:
    """Computed state for a single valor inside the wallet."""

    symbol: str
    amount: float
    quote: Quote | None = None
    fx_rate: float | None = None
    error: str | None = None
    target_share: float | None = None
    rebalance_units: float | None = None

    @property
    def available(self) -> bool:
        return self.quote is not None and self.fx_rate is not None

    @property
    def value(self) -> float | None:
        """Valor value converted to the wallet base currency."""
        if not self.available:
            return None
        return self.amount * self.quote.price * self.fx_rate

    @property
    def has_target(self) -> bool:
        """Whether a target share is configured for this valor."""
        return self.target_share is not None and self.target_share > 0


def _cash_amount(entry: ConfigEntry) -> float | None:
    """Tracked free cash from the entry, or None when cash tracking is off."""
    value = entry.data.get(CONF_CASH_AMOUNT)
    if value is None:
        return None
    return max(0.0, float(value))


def _unit_value(item: ValorData) -> float:
    """Per-unit value of the valor in the base currency."""
    assert item.quote is not None and item.fx_rate is not None
    return item.quote.price * item.fx_rate


def _rebalance_units(
    item: ValorData, universe: float, precision: int
) -> float | None:
    """Unrounded-to-target unit delta for the valor, or None if not computable.

    Positive: buy, negative: sell. The delta targets universe × target share,
    rounded to `precision` decimal places.
    """
    if (
        not item.has_target
        or item.quote is None
        or not item.quote.price
        or item.value is None
        or not item.fx_rate
    ):
        return None
    target_value = universe * (item.target_share or 0.0) / 100
    raw = (target_value - item.value) / _unit_value(item)
    return round(raw, precision)


@dataclass
class WalletData:
    """Result of one coordinator update."""

    valors: dict[str, ValorData] = field(default_factory=dict)
    # Tracked free cash (base currency); None when cash tracking is off.
    cash: float | None = None
    # Cash left after executing the suggested rebalance trades.
    cash_after_rebalance: float | None = None

    @property
    def total(self) -> float | None:
        """Wallet total in base currency; None when nothing is available."""
        values = [v.value for v in self.valors.values() if v.value is not None]
        if not values:
            return None
        return sum(values)

    @property
    def rebalance_universe(self) -> float | None:
        """Valor total plus tracked cash: the base for target shares."""
        total = self.total
        if total is None:
            return None
        return total + (self.cash or 0.0)

    @property
    def all_available(self) -> bool:
        return all(v.available for v in self.valors.values())


class WalletCoordinator(DataUpdateCoordinator[WalletData]):
    """Coordinator that periodically refreshes all valors of one wallet."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.base_currency: str = entry.data[CONF_BASE_CURRENCY]
        precision = int(
            entry.data.get(CONF_REBALANCE_PRECISION, DEFAULT_REBALANCE_PRECISION)
        )
        self.rebalance_precision: int = min(
            MAX_REBALANCE_PRECISION, max(0, precision)
        )
        interval = min(MAX_SCAN_INTERVAL, max(MIN_SCAN_INTERVAL, int(entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.data.get(CONF_NAME, entry.title)}",
            update_interval=timedelta(minutes=interval),
        )

    @property
    def valors(self) -> list[dict[str, Any]]:
        """Configured valors of this wallet (list of {symbol, amount})."""
        return list(self.entry.data.get(CONF_VALORS, []))

    async def _async_update_data(self) -> WalletData:
        valors = self.valors
        if not valors:
            return WalletData()

        session = async_get_clientsession(self.hass)
        symbols = [v[VALOR_SYMBOL] for v in valors]
        try:
            quotes = await fetch_quotes(session, symbols)
        except aiohttp.ClientError as err:  # pragma: no cover - defensive
            raise UpdateFailed(f"Yahoo Finance request failed: {err}") from err

        # Collect distinct currency pairs that need an FX rate.
        pairs: set[tuple[str, str]] = {
            (quote.currency, self.base_currency)
            for quote in quotes.values()
            if quote is not None and quote.currency != self.base_currency
        }
        fx_rates = await fetch_fx_rates(session, pairs) if pairs else {}

        data = WalletData()
        for valor in valors:
            symbol = valor[VALOR_SYMBOL]
            amount = float(valor[VALOR_AMOUNT])
            target = valor.get(VALOR_TARGET_SHARE)
            target = float(target) if target is not None and float(target) > 0 else None
            quote = quotes.get(symbol)
            item = ValorData(
                symbol=symbol, amount=amount, quote=quote, target_share=target
            )
            if quote is None:
                item.error = "quote_unavailable"
            elif quote.currency == self.base_currency:
                item.fx_rate = 1.0
            else:
                item.fx_rate = fx_rates.get((quote.currency, self.base_currency))
                if item.fx_rate is None:
                    item.error = "fx_rate_unavailable"
            data.valors[symbol] = item

        # Rebalance in whole wallet context: how many units to buy (+) or sell
        # (-) so the valor's value reaches universe × target share. The
        # universe is the valor total plus the tracked free cash (when cash
        # tracking is enabled), so leftover cash is treated as an implicit 0%
        # position and the plan deploys it into undervalued valors — i.e. the
        # cash share of the portfolio is minimized. Rounded to the
        # wallet-configured number of decimal places (0 = whole units only).
        cash = _cash_amount(self.entry)
        data.cash = cash
        universe = data.rebalance_universe
        if universe is not None and universe > 0:
            step = 10**self.rebalance_precision
            # Sells first: they free cash used by the buys in the second pass.
            remaining_cash = cash or 0.0
            for item in data.valors.values():
                units = _rebalance_units(item, universe, self.rebalance_precision)
                if units is not None and units < 0:
                    item.rebalance_units = units
                    remaining_cash += -units * _unit_value(item)
            for item in data.valors.values():
                if item.rebalance_units is not None:
                    continue  # already set by the sell pass
                units = _rebalance_units(item, universe, self.rebalance_precision)
                if units is None or units <= 0:
                    continue
                # A buy can never exceed the cash actually available.
                unit_value = _unit_value(item)
                max_units = math.floor(remaining_cash / unit_value * step) / step
                units = min(units, max_units)
                if units > 0:
                    item.rebalance_units = units
                    remaining_cash -= units * unit_value
            if cash is not None:
                data.cash_after_rebalance = round(remaining_cash, 2)

        if not data.all_available:
            _LOGGER.warning(
                "Wallet %s: some valors could not be updated: %s",
                self.name,
                [s for s, v in data.valors.items() if not v.available],
            )
        return data
