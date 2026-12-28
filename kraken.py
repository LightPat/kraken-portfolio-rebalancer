import ccxt
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple, Set

QUOTE_CURRENCY = "USD"
STABLE_COINS: Set[str] = {"USD", "USDC", "USDG"}
STABLE_COIN_ORDER = ("USD", "USDC", "USDG")

_exchange = None
_kraken_snapshot = None


@dataclass
class QuoteBalanceCheck:
    warnings: List[str]
    insufficient: bool


def _consume_stable_pool(
    balances: Dict[str, float], amount: float, preferred_quote: str
) -> None:
    """Deduct a funded trade from its quote first, then other interchangeable stables."""
    remaining = amount
    order = [preferred_quote] + [
        stable for stable in STABLE_COIN_ORDER if stable != preferred_quote
    ]
    for stable in order:
        if stable not in balances:
            continue
        spent = min(max(0.0, balances[stable]), remaining)
        balances[stable] -= spent
        remaining -= spent
        if remaining <= 0:
            break


def _quote_currency(symbol: str) -> str:
    quote = symbol.split("/")[1]
    return quote.split(":")[0].upper()


def _ensure_bitnomial_markets(exchange) -> None:
    """Load Kraken's Bitnomial pairs into CCXT's market indexes."""
    exchange.load_markets()
    pairs = exchange.publicGetAssetPairs(
        {"execution_venue": "bitnomial_exchange"}
    )["result"]

    markets = exchange.markets
    markets_by_id = exchange.markets_by_id
    symbols = exchange.symbols

    for market_id, raw in pairs.items():
        symbol = raw.get("wsname") or raw.get("altname")
        if not symbol:
            raise ValueError(f"Bitnomial market {market_id} has no symbol")

        if "/" not in symbol:
            base = exchange.safe_currency_code(raw["base"])
            quote = exchange.safe_currency_code(raw["quote"])
            suffix = f":{symbol.split(':', 1)[1]}" if ":" in symbol else ""
            symbol = f"{base}/{quote}{suffix}"

        base, quote = symbol.split(":", 1)[0].split("/", 1)
        market = markets.get(symbol)
        if market is None:
            market = {
                "id": market_id,
                "symbol": symbol,
                "base": base,
                "quote": quote,
                "active": True,
                "type": "spot",
                "spot": True,
                "margin": True,
                "precision": {
                    "amount": 10 ** -int(raw["lot_decimals"]),
                    "price": float(raw["tick_size"]),
                },
                "info": raw,
            }
            markets[symbol] = market

        markets_for_id = markets_by_id.setdefault(market_id, [])
        if not any(existing["symbol"] == symbol for existing in markets_for_id):
            markets_for_id.append(market)
        if symbol not in symbols:
            symbols.append(symbol)


def get_kraken_exchange():
    """Singleton CCXT Kraken exchange instance for reuse."""
    global _exchange
    if _exchange is None:
        exchange = ccxt.kraken(
            {
                "apiKey": os.getenv("KRAKEN_API_KEY"),
                "secret": os.getenv("KRAKEN_API_SECRET"),
                "enableRateLimit": True,
            }
        )
        _ensure_bitnomial_markets(exchange)
        _exchange = exchange
    return _exchange


def is_stable_coin(currency: str) -> bool:
    return currency.upper() in STABLE_COINS


def get_best_trading_symbol(asset: str) -> str:
    """Prefer USD pair (higher volume). Fallback to other stables if pair doesn't exist."""
    exchange = get_kraken_exchange()
    # Ensure markets are loaded so we can safely inspect them
    if not getattr(exchange, "markets", None):
        try:
            exchange.load_markets()
        except Exception as e:
            print(f"⚠️ Failed to load markets from exchange: {e}")

    markets = getattr(exchange, "markets", {})
    for quote in [QUOTE_CURRENCY] + [q for q in STABLE_COINS if q != QUOTE_CURRENCY]:
        symbol = f"{asset.upper()}/{quote}"
        # Use the markets mapping (dict) rather than testing membership on the exchange object
        if symbol in markets and markets[symbol].get("active", False):
            return symbol
    raise ValueError(f"No active trading pair found for {asset} against any stablecoin")


def invalidate_kraken_snapshot() -> None:
    """Drop the in-memory Kraken snapshot so the next read is fresh."""
    global _kraken_snapshot
    _kraken_snapshot = None


def get_cached_ticker_prices() -> Dict[str, float]:
    """Return ticker prices from the current command snapshot, if one exists."""
    if _kraken_snapshot is None:
        return {}
    return dict(_kraken_snapshot["prices"])


def _extract_ticker_prices(tickers: Dict) -> Dict[str, float]:
    prices: Dict[str, float] = {}
    for symbol, ticker in tickers.items():
        price = ticker.get("last") or ticker.get("close")
        if price is not None:
            prices[symbol] = float(price)
    return prices


def _fetch_tickers_batch_once(exchange, symbols: List[str]) -> Dict[str, float]:
    return _extract_ticker_prices(exchange.fetch_tickers(symbols))


def get_btc_usd_price() -> float:
    """Return Kraken's current BTC/USD price."""
    symbol = get_best_trading_symbol("BTC")
    if _quote_currency(symbol) != "USD":
        raise ValueError(f"Kraken does not have a BTC/USD market; selected {symbol}")
    cached_price = get_cached_ticker_prices().get(symbol)
    if cached_price is not None and float(cached_price) > 0:
        return float(cached_price)
    exchange = get_kraken_exchange()
    ticker = exchange.fetch_ticker(symbol)
    price = ticker.get("last") or ticker.get("close")
    if price is None or float(price) <= 0:
        raise ValueError(f"No valid BTC price available for {symbol}")
    return float(price)


def get_kraken_btc_balance() -> float:
    """Return the total BTC balance held on Kraken, including locked funds."""
    if _kraken_snapshot is not None:
        total = _kraken_snapshot["total"]
        free = _kraken_snapshot["free"]
    else:
        balance = get_kraken_exchange().fetch_balance()
        total = balance.get("total") or {}
        free = balance.get("free") or {}
    if "BTC" in total and total["BTC"] is not None:
        amount = float(total["BTC"])
    else:
        amount = float(free.get("BTC") or 0.0)
    if amount < 0:
        raise ValueError(f"Kraken returned a negative BTC balance: {amount}")
    return amount


def fetch_tickers_batch(symbols: List[str]) -> Dict[str, float]:
    """Fetch multiple tickers in one API call. Returns {symbol: last_price}."""
    unique_symbols = list(dict.fromkeys(symbols))
    if not unique_symbols:
        return {}

    cached_prices = get_cached_ticker_prices()
    prices = {
        symbol: cached_prices[symbol]
        for symbol in unique_symbols
        if symbol in cached_prices
    }
    missing_symbols = [symbol for symbol in unique_symbols if symbol not in prices]
    if not missing_symbols:
        return prices

    exchange = get_kraken_exchange()
    try:
        prices.update(_fetch_tickers_batch_once(exchange, missing_symbols))
    except Exception as e:
        print(f"⚠️ Batch ticker fetch failed: {e}. Retrying batch once.")
        try:
            prices.update(_fetch_tickers_batch_once(exchange, missing_symbols))
        except Exception as retry_error:
            print(f"⚠️ Batch ticker retry failed: {retry_error}.")

    missing_symbols = [symbol for symbol in unique_symbols if symbol not in prices]
    if missing_symbols:
        print(
            f"⚠️ Fetching {len(missing_symbols)} missing ticker(s) individually."
        )
        for symbol in missing_symbols:
            try:
                ticker = exchange.fetch_ticker(symbol)
                price = ticker.get("last") or ticker.get("close")
                if price is not None:
                    prices[symbol] = float(price)
            except Exception:
                pass
    return prices


def _ensure_kraken_snapshot() -> Dict:
    """Fetch balances, positions, and tickers once for the current command."""
    global _kraken_snapshot
    if _kraken_snapshot is None:
        _kraken_snapshot = _build_kraken_snapshot()
    return _kraken_snapshot


def _build_kraken_snapshot() -> Dict:
    """Take one Kraken snapshot: balance, margin positions, and batch tickers."""
    started_at = time.monotonic()
    exchange = get_kraken_exchange()
    balance = exchange.fetch_balance()
    free_balances = balance.get("free") or {}
    total_balances = balance.get("total") or {}
    raw_positions = _fetch_raw_margin_positions()

    needed_symbols = []
    asset_to_symbol = {}
    for currency, amount in free_balances.items():
        if amount and amount > 0 and not is_stable_coin(str(currency).upper()):
            try:
                symbol = get_best_trading_symbol(str(currency).upper())
                needed_symbols.append(symbol)
                asset_to_symbol[str(currency).upper()] = symbol
            except Exception as e:
                print(f"⚠️ Skipping {currency} - no trading pair found: {e}")

    for position in raw_positions:
        symbol = position.get("symbol")
        if symbol:
            needed_symbols.append(symbol)

    try:
        needed_symbols.append(get_best_trading_symbol("BTC"))
    except Exception as e:
        print(f"⚠️ BTC trading pair unavailable for snapshot pricing: {e}")

    prices = fetch_tickers_batch(needed_symbols)
    positions = _normalize_margin_positions(raw_positions, prices)
    portfolio = _portfolio_from_snapshot_parts(
        free_balances, asset_to_symbol, prices, positions
    )
    print(f"⏱️ Kraken snapshot completed in {time.monotonic() - started_at:.2f}s")
    return {
        "free": free_balances,
        "total": total_balances,
        "prices": prices,
        "positions": positions,
        "portfolio": portfolio,
        "asset_to_symbol": asset_to_symbol,
    }


def _portfolio_from_snapshot_parts(
    balance: Dict,
    asset_to_symbol: Dict[str, str],
    prices: Dict[str, float],
    positions: List[Dict],
) -> Tuple[
    Dict[str, float],
    Dict[str, float],
    Dict[str, float],
    Dict[str, float],
    float,
    Dict[str, float],
]:
    spot_value_by_asset: Dict[str, float] = {}
    stable_breakdown: Dict[str, float] = {s: 0.0 for s in STABLE_COINS}
    total_equity = 0.0

    for currency, amount in balance.items():
        if not amount or amount <= 0:
            continue
        currency = str(currency).upper()

        if is_stable_coin(currency):
            stable_breakdown[currency] = amount
            total_equity += amount
        else:
            symbol = asset_to_symbol.get(currency)
            if not symbol:
                continue
            price = prices.get(symbol)
            if price is None:
                continue
            value = amount * price
            spot_value_by_asset[currency] = value
            total_equity += value

    short_notional_by_asset: Dict[str, float] = {}
    short_used_margin_by_asset: Dict[str, float] = {}
    long_margin_notional_by_asset: Dict[str, float] = {}
    for position in positions:
        asset = position["asset"]
        if position["side"] == "short":
            short_notional_by_asset[asset] = (
                short_notional_by_asset.get(asset, 0.0) + position["notional_usd"]
            )
            short_used_margin_by_asset[asset] = (
                short_used_margin_by_asset.get(asset, 0.0)
                + position["used_margin_usd"]
            )
        else:
            long_margin_notional_by_asset[asset] = (
                long_margin_notional_by_asset.get(asset, 0.0)
                + position["notional_usd"]
            )
        total_equity += position["used_margin_usd"] + position["unrealized_pnl_usd"]

    return (
        spot_value_by_asset,
        short_notional_by_asset,
        short_used_margin_by_asset,
        long_margin_notional_by_asset,
        max(0.0, total_equity),
        stable_breakdown,
    )


def fetch_portfolio() -> Tuple[
    Dict[str, float],
    Dict[str, float],
    Dict[str, float],
    Dict[str, float],
    float,
    Dict[str, float],
]:
    """Return spot and margin values, account equity, and free stable balances."""
    return _ensure_kraken_snapshot()["portfolio"]


def _fetch_raw_margin_positions() -> List[Dict]:
    """Fetch open Kraken spot-margin positions without pricing them."""
    exchange = get_kraken_exchange()
    try:
        positions = exchange.fetch_positions()
    except (ccxt.NotSupported, AttributeError):
        try:
            exchange.load_markets()
            response = exchange.privatePostOpenPositions(
                {"docalcs": "true", "consolidation": "market"}
            )
        except Exception as e:
            raise RuntimeError(
                "Failed to fetch Kraken spot-margin positions. Confirm the API key "
                f"has account permissions and margin trading is enabled: {e}"
            ) from e
        raw_positions = response.get("result", [])
        if isinstance(raw_positions, dict):
            raw_positions = list(raw_positions.values())
        positions = []
        for raw_position in raw_positions:
            symbol = exchange.safe_symbol(raw_position.get("pair"))
            size_base = float(raw_position.get("vol") or 0.0)
            entry_price = (
                float(raw_position.get("cost") or 0.0) / size_base
                if size_base
                else 0.0
            )
            raw_side = raw_position.get("type")
            if raw_side not in {"buy", "sell"}:
                raise ValueError(
                    f"Unexpected Kraken margin position side: {raw_side!r}"
                )
            side = "long" if raw_side == "buy" else "short"
            positions.append(
                {
                    "info": raw_position,
                    "symbol": symbol,
                    "side": side,
                    "contracts": size_base,
                    "entryPrice": entry_price,
                    "initialMargin": float(raw_position.get("margin") or 0.0),
                    "unrealizedPnl": float(raw_position.get("net") or 0.0),
                }
            )
    except Exception as e:
        raise RuntimeError(
            "Failed to fetch Kraken spot-margin positions. Confirm the API key has "
            f"the required account permissions and margin trading is enabled: {e}"
        ) from e
    return positions


def _normalize_margin_positions(
    positions: List[Dict], prices: Dict[str, float]
) -> List[Dict]:
    """Convert raw margin positions into USD-priced position details."""
    position_details = []
    for position in positions:
        info = position.get("info") or {}
        size_base = float(position.get("contracts") or info.get("vol") or 0.0)
        if size_base <= 0:
            continue

        symbol = position.get("symbol")
        side = position.get("side")
        if not symbol or side not in {"long", "short"}:
            raise ValueError(f"Unexpected Kraken margin position: {position!r}")
        entry_price = float(
            position.get("entryPrice")
            or (
                float(info.get("cost") or 0.0) / size_base
                if size_base
                else 0.0
            )
        )
        used_margin = float(
            position.get("initialMargin") or info.get("margin") or 0.0
        )
        if used_margin <= 0:
            raise RuntimeError(
                f"Kraken did not return used margin for open position {symbol}"
            )
        price = prices.get(symbol)
        if price is None or price <= 0:
            raise RuntimeError(
                f"Failed to fetch a valid price for open margin position {symbol}"
            )
        unrealized_pnl = float(
            position.get("unrealizedPnl")
            if position.get("unrealizedPnl") is not None
            else info.get("net") or 0.0
        )
        if entry_price <= 0:
            raise RuntimeError(
                f"Kraken did not return an entry price for margin position {symbol}"
            )
        if unrealized_pnl == 0.0:
            sign = 1 if side == "long" else -1
            unrealized_pnl = sign * (price - entry_price) * size_base
        position_details.append(
            {
                "asset": symbol.split("/")[0].upper(),
                "symbol": symbol,
                "side": side,
                "size_base": size_base,
                "entry_price": entry_price,
                "used_margin_usd": used_margin,
                "unrealized_pnl_usd": unrealized_pnl,
                "mark_price": price,
                "notional_usd": size_base * price,
            }
        )
    return position_details


def fetch_margin_positions() -> List[Dict]:
    """Return open Kraken spot-margin positions in normalized USD terms."""
    return list(_ensure_kraken_snapshot()["positions"])


def get_open_orders(symbols: List[str] | None = None) -> List[Dict]:
    """Fetch all open orders (or only for specific symbols)."""
    exchange = get_kraken_exchange()
    if not symbols:
        return exchange.fetch_open_orders()
    orders = []
    for symbol in symbols:
        try:
            orders.extend(exchange.fetch_open_orders(symbol))
        except Exception:
            pass
    return orders


def cancel_order(order_id: str) -> Dict:
    """Cancel a single order by ID."""
    exchange = get_kraken_exchange()
    return exchange.cancel_order(order_id)


def get_safe_post_only_price(
    ticker: Dict, side: str, buffer_pct: float = 0.0005
) -> float:
    """Return a limit price that is guaranteed to post (not cross the book)."""
    last = ticker.get("last") or ticker.get("close") or 0.0
    if side == "buy":
        ask = ticker.get("ask") or last
        return round(ask * (1 - buffer_pct), 8)  # slightly below ask → posts
    else:  # sell
        bid = ticker.get("bid") or last
        return round(bid * (1 + buffer_pct), 8)  # slightly above bid → posts


def _margin_order_error(error: Exception) -> RuntimeError:
    error_text = str(error).lower()
    if isinstance(error, ccxt.InsufficientFunds) or any(
        phrase in error_text
        for phrase in ("insufficient funds", "insufficient margin", "not enough")
    ):
        reason = "Insufficient quote funds or margin collateral."
    elif any(
        phrase in error_text
        for phrase in (
            "permission",
            "not permitted",
            "margin disabled",
            "margin is disabled",
            "not enabled",
        )
    ):
        reason = "Margin trading is disabled or the API key lacks margin permission."
    else:
        reason = "Kraken rejected the spot-margin order."
    return RuntimeError(
        f"{reason} Spot-margin leverage is fixed at 2x. "
        f"Kraken returned: {error}"
    )


def _force_2x_leverage(params: Dict) -> None:
    requested_leverage = params.get("leverage", 2)
    try:
        is_2x = float(requested_leverage) == 2
    except (TypeError, ValueError):
        is_2x = False
    if not is_2x:
        print(
            f"⚠️ Refusing spot-margin leverage {requested_leverage!r}; "
            "clamping to Kraken minimum 2x."
        )
    params["leverage"] = "2"


# US retail margin orders must use Kraken's Bitnomial :BTNL pair symbols.
def _margin_symbol(symbol: str) -> str:
    """Return the Bitnomial symbol required for US retail margin orders."""
    if symbol.endswith(":BTNL"):
        return symbol
    return f"{symbol}:BTNL"


def create_market_order(
    symbol: str,
    side: str,
    amount: float,
    margin: bool = False,
    reduce_only: bool = False,
) -> Dict:
    """Place a market order, optionally as a 2x spot-margin order."""
    exchange = get_kraken_exchange()
    params = {}
    if margin:
        _force_2x_leverage(params)
    if reduce_only:
        params["reduceOnly"] = True

    try:
        order_symbol = _margin_symbol(symbol) if margin else symbol
        return exchange.create_order(
            order_symbol, "market", side, amount, None, params
        )
    except Exception as e:
        if margin:
            raise _margin_order_error(e) from e
        raise


def create_post_only_limit_order(
    symbol: str,
    side: str,
    amount: float,
    price: float,
    margin: bool = False,
    reduce_only: bool = False,
) -> Dict:
    """
    Place a post-only limit order (maker fees).
    If the book shifted and it would cross, automatically fall back to market order.
    """
    exchange = get_kraken_exchange()
    params = {"postOnly": True}
    if margin:
        _force_2x_leverage(params)
    if reduce_only:
        params["reduceOnly"] = True

    try:
        order_symbol = _margin_symbol(symbol) if margin else symbol
        order = exchange.create_order(
            order_symbol, "limit", side, amount, price, params
        )
        return order
    except Exception as e:
        err = str(e).lower()
        if any(
            kw in err
            for kw in [
                "post only",
                "would cross",
                "immediately match",
                "postonly",
            ]
        ):
            print(
                f"⚠️ Post-only {side} for {symbol} failed (book shift) → falling back to MARKET"
            )
            return create_market_order(
                symbol, side, amount, margin=margin, reduce_only=reduce_only
            )
        # Any other error bubbles up
        if margin:
            raise _margin_order_error(e) from e
        raise


def get_free_balance(currency: str) -> float:
    """Quick free balance lookup (used during execution)."""
    if _kraken_snapshot is not None:
        free_balances = _kraken_snapshot["free"]
    else:
        free_balances = get_kraken_exchange().fetch_balance()["free"]
    return float(free_balances.get(currency.upper(), 0.0) or 0.0)


def get_order_remaining(order: Dict) -> float:
    """Return the remaining base amount for an order, even if CCXT doesn't expose `remaining`."""
    remaining = order.get("remaining")
    if remaining is None:
        amount = float(order.get("amount", 0.0) or 0.0)
        filled = float(order.get("filled", 0.0) or 0.0)
        remaining = max(0.0, amount - filled)
    return float(remaining)


def fetch_order(order_id: str, symbol: str) -> Dict | None:
    """Refresh a single order by ID and symbol."""
    exchange = get_kraken_exchange()
    try:
        return exchange.fetch_order(order_id, symbol)
    except Exception as e:
        print(f"⚠️ Failed to refresh order {order_id}: {e}")
        return None


def cancel_open_orders(symbols: List[str] | None = None) -> List[str]:
    """Cancel all open orders, optionally filtered by a list of symbols."""
    cancelled = []
    orders = get_open_orders(symbols)
    for order in orders:
        try:
            cancel_order(order["id"])
            cancelled.append(order["id"])
        except Exception as e:
            print(f"⚠️ Failed to cancel open order {order.get('id')}: {e}")
    return cancelled


def validate_quote_balances(
    plan: List[Dict],
) -> QuoteBalanceCheck:
    """Check quote funding against the combined USD, USDC, and USDG pool."""
    warnings = []
    if _kraken_snapshot is not None:
        balance = _kraken_snapshot["free"]
    else:
        balance = get_kraken_exchange().fetch_balance()["free"]
    projected = {
        stable: float(balance.get(stable, 0.0) or 0.0)
        for stable in STABLE_COIN_ORDER
    }
    insufficient = False

    for trade in plan:
        quote = _quote_currency(trade["symbol"])
        action = trade["action"]
        if action in {"cover_short", "reduce_short"}:
            continue
        elif action in {"open_short", "increase_short"}:
            needed = trade["capital_usd"]
        elif trade["action"] in {"open_long", "increase_long", "buy"}:
            needed = trade["amount_usd"]
        else:
            continue

        total_available = sum(projected.values())
        quote_available = projected.get(quote, 0.0)

        if total_available < needed:
            shortfall = needed - total_available
            warnings.append(
                f"⚠️ insufficient stables: "
                f"{trade['action'].replace('_', ' ')} {trade['asset']}/{quote} "
                f"requires ${shortfall:,.2f} more {quote}. "
                f"Total available: ${total_available:,.2f}."
            )
            insufficient = True
            continue

        if quote_available < needed:
            quote_shortfall = needed - quote_available
            source_stables = [
                (stable, amount)
                for stable, amount in projected.items()
                if stable != quote and amount > 0
            ]
            source_stable = max(source_stables, key=lambda item: item[1])[0]
            warnings.append(
                f"⚠️ CONVERSION NEEDED: convert ${quote_shortfall:,.2f} "
                f"{source_stable} → {quote} to "
                f"{trade['action'].replace('_', ' ')} "
                f"{trade['asset']}/{quote}."
            )
            insufficient = True
            continue
        _consume_stable_pool(projected, needed, quote)

    return QuoteBalanceCheck(warnings=warnings, insufficient=insufficient)
