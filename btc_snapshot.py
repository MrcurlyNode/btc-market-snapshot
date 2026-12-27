#!/usr/bin/env python3
"""Live BTC (and other USDT pairs) market snapshot CLI.

Fetches spot price, 24h change, volume, perpetual funding, open interest,
and best bid/ask from public exchange APIs. Bybit is the primary source;
OKX is used automatically if Bybit is unreachable. Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

USER_AGENT = "btc-market-snapshot/1.0 (+https://github.com/MrcurlyNode/btc-market-snapshot)"
HTTP_TIMEOUT = 10
DEFAULT_SYMBOL = "BTCUSDT"

BYBIT_BASE = "https://api.bybit.com"
OKX_BASE = "https://www.okx.com"


class SnapshotError(Exception):
    """Raised when a snapshot cannot be fetched or parsed."""


@dataclass
class Snapshot:
    exchange: str
    symbol: str
    fetched_at_utc: str
    spot_price: float
    mark_price: float
    change_24h_pct: float
    volume_24h_base: float
    volume_24h_quote: float
    funding_rate: float
    next_funding_time_utc: str
    open_interest_base: float
    open_interest_quote: Optional[float]
    bid: float
    ask: float
    spread: float
    spread_bps: float
    basis_bps: float
    funding_interval_hours: Optional[float] = None
    funding_rate_annualized_pct: Optional[float] = None


def normalize_symbol(symbol: str) -> tuple[str, str]:
    """Return (compact, dashed) forms, e.g. ('BTCUSDT', 'BTC-USDT')."""
    raw = (symbol or "").strip().upper().replace("_", "")
    if not raw:
        raise SnapshotError("Symbol must not be empty.")
    if "-" in raw:
        parts = [p for p in raw.split("-") if p]
        if len(parts) < 2:
            raise SnapshotError(f"Invalid symbol: {symbol}")
        # Strip SWAP / PERP suffixes used by some venues.
        if parts[-1] in {"SWAP", "PERP", "FUTURES"}:
            parts = parts[:-1]
        if len(parts) != 2:
            raise SnapshotError(f"Invalid symbol: {symbol}")
        dashed = f"{parts[0]}-{parts[1]}"
        compact = f"{parts[0]}{parts[1]}"
        return compact, dashed
    # Common quote assets, longest first, so USDT wins over USD.
    for quote in ("USDT", "USDC", "BUSD", "FDUSD", "USD"):
        if raw.endswith(quote) and len(raw) > len(quote):
            base = raw[: -len(quote)]
            return raw, f"{base}-{quote}"
    raise SnapshotError(
        f"Could not parse symbol {symbol!r}. Use a compact pair like BTCUSDT "
        "or a dashed pair like BTC-USDT."
    )


def to_float(value: Any, field: str) -> float:
    """Parse a numeric API field, raising SnapshotError on missing/invalid values."""
    if value is None or value == "":
        raise SnapshotError(f"Missing numeric field: {field}")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise SnapshotError(f"Invalid numeric field {field}: {value!r}") from exc


def optional_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ms_to_utc(ms: Any, field: str) -> str:
    """Convert a millisecond unix timestamp to 'YYYY-MM-DD HH:MM:SS UTC'."""
    timestamp_ms = to_float(ms, field)
    try:
        dt = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc)
    except (OSError, OverflowError, ValueError) as exc:
        raise SnapshotError(f"Invalid timestamp for {field}: {ms!r}") from exc
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def spread_bps(bid: float, ask: float) -> tuple[float, float]:
    """Return (absolute spread, spread in basis points) from best bid/ask."""
    if bid <= 0 or ask <= 0:
        raise SnapshotError("Bid and ask must be positive to compute spread.")
    if ask < bid:
        raise SnapshotError("Ask is below bid; cannot compute a valid spread.")
    spread = round(ask - bid, 10)
    mid = (bid + ask) / 2.0
    return spread, round((spread / mid) * 10_000.0, 8)


def fetch_json(url: str, timeout: int = HTTP_TIMEOUT) -> Any:
    """GET a JSON payload from a public HTTP endpoint."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise SnapshotError(f"HTTP {exc.code} from {url}") from exc
    except urllib.error.URLError as exc:
        raise SnapshotError(f"Network error fetching {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise SnapshotError(f"Timed out fetching {url}") from exc
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"Invalid JSON from {url}") from exc


def _first_list_item(payload: dict[str, Any], list_key: str, source: str) -> dict[str, Any]:
    items = payload.get(list_key)
    if not isinstance(items, list) or not items:
        raise SnapshotError(f"{source} returned an empty {list_key}.")
    item = items[0]
    if not isinstance(item, dict):
        raise SnapshotError(f"{source} returned a malformed {list_key} entry.")
    return item


def basis_bps(spot: float, mark: float) -> float:
    """Return the perpetual premium (mark vs spot) in basis points.

    Positive values mean the perp trades above spot (longs paying up);
    negative values mean it trades at a discount. Computed as
    (mark - spot) / spot * 10_000.
    """
    if spot <= 0 or mark <= 0:
        raise SnapshotError("Spot and mark prices must be positive to compute basis.")
    return (mark - spot) / spot * 10_000.0


def annualized_funding_pct(rate: float, interval_hours: Optional[float]) -> Optional[float]:
    """Return the simple (non-compounded) annualized funding rate in percent.

    ``rate`` is the per-interval funding fraction (0.0001 == 0.01%) and
    ``interval_hours`` is how often it settles (8 for most majors, 4 or 1 for
    some altcoins). The rate is multiplied by the number of settlements in a
    365-day year. Returns None when the interval is unknown or not positive.
    """
    if interval_hours is None or interval_hours <= 0:
        return None
    periods_per_year = 365.0 * 24.0 / interval_hours
    return rate * periods_per_year * 100.0


def bybit_funding_interval_hours(instrument: Optional[dict[str, Any]]) -> Optional[float]:
    """Read fundingInterval (minutes) from a Bybit v5 instruments-info payload."""
    if not isinstance(instrument, dict) or instrument.get("retCode") != 0:
        return None
    items = (instrument.get("result") or {}).get("list")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    minutes = optional_float(items[0].get("fundingInterval"))
    if minutes is None or minutes <= 0:
        return None
    return minutes / 60.0


def okx_funding_interval_hours(funding_row: dict[str, Any]) -> Optional[float]:
    """Infer the OKX funding interval from fundingTime and nextFundingTime (ms)."""
    current = optional_float(funding_row.get("fundingTime"))
    upcoming = optional_float(funding_row.get("nextFundingTime"))
    if current is None or upcoming is None or upcoming <= current:
        return None
    return (upcoming - current) / 3_600_000.0


def parse_bybit(
    spot: dict[str, Any],
    perp: dict[str, Any],
    symbol: str,
    instrument: Optional[dict[str, Any]] = None,
) -> Snapshot:
    """Build a Snapshot from Bybit v5 spot + linear ticker payloads.

    ``instrument`` is the optional linear instruments-info payload, used only
    to read the funding interval for the annualized funding rate.
    """
    if spot.get("retCode") != 0:
        raise SnapshotError(f"Bybit spot error: {spot.get('retMsg', 'unknown')}")
    if perp.get("retCode") != 0:
        raise SnapshotError(f"Bybit perp error: {perp.get('retMsg', 'unknown')}")

    spot_row = _first_list_item(spot.get("result") or {}, "list", "Bybit spot")
    perp_row = _first_list_item(perp.get("result") or {}, "list", "Bybit perp")

    bid = to_float(spot_row.get("bid1Price"), "bid1Price")
    ask = to_float(spot_row.get("ask1Price"), "ask1Price")
    spread, bps = spread_bps(bid, ask)

    # Bybit price24hPcnt is a fraction (-0.0891 == -8.91%).
    change_pct = to_float(spot_row.get("price24hPcnt"), "price24hPcnt") * 100.0
    oi_quote = optional_float(perp_row.get("openInterestValue"))
    spot_price = to_float(spot_row.get("lastPrice"), "lastPrice")
    mark_price = to_float(perp_row.get("markPrice"), "markPrice")
    funding_rate = to_float(perp_row.get("fundingRate"), "fundingRate")
    interval_hours = bybit_funding_interval_hours(instrument)

    return Snapshot(
        exchange="bybit",
        symbol=symbol,
        fetched_at_utc=now_utc(),
        spot_price=spot_price,
        mark_price=mark_price,
        change_24h_pct=change_pct,
        volume_24h_base=to_float(spot_row.get("volume24h"), "volume24h"),
        volume_24h_quote=to_float(spot_row.get("turnover24h"), "turnover24h"),
        funding_rate=funding_rate,
        next_funding_time_utc=ms_to_utc(perp_row.get("nextFundingTime"), "nextFundingTime"),
        open_interest_base=to_float(perp_row.get("openInterest"), "openInterest"),
        open_interest_quote=oi_quote,
        bid=bid,
        ask=ask,
        spread=spread,
        spread_bps=bps,
        basis_bps=basis_bps(spot_price, mark_price),
        funding_interval_hours=interval_hours,
        funding_rate_annualized_pct=annualized_funding_pct(funding_rate, interval_hours),
    )


def parse_okx(
    spot: dict[str, Any],
    mark: dict[str, Any],
    funding: dict[str, Any],
    open_interest: dict[str, Any],
    symbol: str,
) -> Snapshot:
    """Build a Snapshot from OKX v5 spot, mark, funding, and OI payloads."""
    for name, payload in (
        ("spot", spot),
        ("mark", mark),
        ("funding", funding),
        ("open interest", open_interest),
    ):
        if str(payload.get("code")) != "0":
            raise SnapshotError(f"OKX {name} error: {payload.get('msg') or 'unknown'}")

    spot_row = _first_list_item(spot, "data", "OKX spot")
    mark_row = _first_list_item(mark, "data", "OKX mark")
    funding_row = _first_list_item(funding, "data", "OKX funding")
    oi_row = _first_list_item(open_interest, "data", "OKX open interest")

    bid = to_float(spot_row.get("bidPx"), "bidPx")
    ask = to_float(spot_row.get("askPx"), "askPx")
    spread, bps = spread_bps(bid, ask)

    last = to_float(spot_row.get("last"), "last")
    open_24h = to_float(spot_row.get("open24h"), "open24h")
    if open_24h == 0:
        raise SnapshotError("OKX open24h is zero; cannot compute 24h change.")
    change_pct = ((last - open_24h) / open_24h) * 100.0

    mark_price = to_float(mark_row.get("markPx"), "markPx")

    # Prefer the scheduled funding time; fall back to next period.
    funding_time = funding_row.get("fundingTime") or funding_row.get("nextFundingTime")
    funding_rate = to_float(funding_row.get("fundingRate"), "fundingRate")
    interval_hours = okx_funding_interval_hours(funding_row)

    return Snapshot(
        exchange="okx",
        symbol=symbol,
        fetched_at_utc=now_utc(),
        spot_price=last,
        mark_price=mark_price,
        change_24h_pct=change_pct,
        volume_24h_base=to_float(spot_row.get("vol24h"), "vol24h"),
        volume_24h_quote=to_float(spot_row.get("volCcy24h"), "volCcy24h"),
        funding_rate=funding_rate,
        next_funding_time_utc=ms_to_utc(funding_time, "fundingTime"),
        open_interest_base=to_float(oi_row.get("oiCcy"), "oiCcy"),
        open_interest_quote=optional_float(oi_row.get("oiUsd")),
        bid=bid,
        ask=ask,
        spread=spread,
        spread_bps=bps,
        basis_bps=basis_bps(last, mark_price),
        funding_interval_hours=interval_hours,
        funding_rate_annualized_pct=annualized_funding_pct(funding_rate, interval_hours),
    )


def fetch_bybit(symbol_compact: str) -> Snapshot:
    spot = fetch_json(
        f"{BYBIT_BASE}/v5/market/tickers?category=spot&symbol={symbol_compact}"
    )
    perp = fetch_json(
        f"{BYBIT_BASE}/v5/market/tickers?category=linear&symbol={symbol_compact}"
    )
    # The funding interval is a nice-to-have: never fail the snapshot over it.
    try:
        instrument = fetch_json(
            f"{BYBIT_BASE}/v5/market/instruments-info?category=linear&symbol={symbol_compact}"
        )
    except SnapshotError:
        instrument = None
    return parse_bybit(spot, perp, symbol_compact, instrument)


def fetch_okx(symbol_compact: str, symbol_dashed: str) -> Snapshot:
    swap_id = f"{symbol_dashed}-SWAP"
    spot = fetch_json(f"{OKX_BASE}/api/v5/market/ticker?instId={symbol_dashed}")
    mark = fetch_json(f"{OKX_BASE}/api/v5/public/mark-price?instId={swap_id}")
    funding = fetch_json(f"{OKX_BASE}/api/v5/public/funding-rate?instId={swap_id}")
    open_interest = fetch_json(f"{OKX_BASE}/api/v5/public/open-interest?instId={swap_id}")
    return parse_okx(spot, mark, funding, open_interest, symbol_compact)


def fetch_snapshot(symbol: str = DEFAULT_SYMBOL, exchange: str = "auto") -> Snapshot:
    """Fetch a snapshot from the requested venue, with automatic fallback."""
    compact, dashed = normalize_symbol(symbol)
    exchange = (exchange or "auto").strip().lower()

    sources: list[tuple[str, Callable[[], Snapshot]]] = []
    if exchange in {"auto", "bybit"}:
        sources.append(("bybit", lambda: fetch_bybit(compact)))
    if exchange in {"auto", "okx"}:
        sources.append(("okx", lambda: fetch_okx(compact, dashed)))
    if not sources:
        raise SnapshotError("Exchange must be one of: auto, bybit, okx.")

    errors: list[str] = []
    for name, loader in sources:
        try:
            return loader()
        except SnapshotError as exc:
            errors.append(f"{name}: {exc}")
            if exchange != "auto":
                break

    joined = " | ".join(errors) if errors else "no source attempted"
    raise SnapshotError(f"Could not fetch a market snapshot. {joined}")


def _fmt_price(value: float) -> str:
    abs_value = abs(value)
    if abs_value >= 1000:
        return f"{value:,.2f}"
    if abs_value >= 1:
        return f"{value:,.4f}"
    return f"{value:.8f}".rstrip("0").rstrip(".")


def _fmt_qty(value: float) -> str:
    if abs(value) >= 1000:
        return f"{value:,.2f}"
    return f"{value:,.4f}"


def _fmt_compact_quote(value: Optional[float]) -> Optional[str]:
    if value is None:
        return None
    abs_value = abs(value)
    if abs_value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f}B USDT"
    if abs_value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M USDT"
    if abs_value >= 1_000:
        return f"{value:,.0f} USDT"
    return f"{value:,.2f} USDT"


def _fmt_funding(rate: float) -> str:
    return f"{rate * 100:.4f}%  ({rate:.8f})"


def _fmt_annualized(snapshot: Snapshot) -> str:
    if snapshot.funding_rate_annualized_pct is None or snapshot.funding_interval_hours is None:
        return "n/a  (funding interval unknown)"
    return (
        f"{snapshot.funding_rate_annualized_pct:+.2f}%  "
        f"(every {snapshot.funding_interval_hours:g}h, simple APR)"
    )


def format_snapshot(snapshot: Snapshot) -> str:
    """Render a human-readable, aligned terminal table."""
    change = snapshot.change_24h_pct
    change_text = f"{change:+.2f}%"
    quote_vol = _fmt_compact_quote(snapshot.volume_24h_quote) or "n/a"
    oi_quote = _fmt_compact_quote(snapshot.open_interest_quote)
    oi_line = f"{_fmt_qty(snapshot.open_interest_base)} {_base_asset(snapshot.symbol)}"
    if oi_quote:
        oi_line = f"{oi_line}  ({oi_quote})"

    rows = [
        ("Exchange", snapshot.exchange),
        ("Symbol", snapshot.symbol),
        ("Fetched (UTC)", snapshot.fetched_at_utc),
        ("", ""),
        ("Spot price", f"{_fmt_price(snapshot.spot_price)} USDT"),
        ("Mark price", f"{_fmt_price(snapshot.mark_price)} USDT"),
        ("Perp basis", f"{snapshot.basis_bps:+.2f} bps  (mark vs spot)"),
        ("24h change", change_text),
        ("24h volume", f"{_fmt_qty(snapshot.volume_24h_base)} {_base_asset(snapshot.symbol)}  ({quote_vol})"),
        ("", ""),
        ("Funding rate", _fmt_funding(snapshot.funding_rate)),
        ("Funding APR", _fmt_annualized(snapshot)),
        ("Next funding", snapshot.next_funding_time_utc),
        ("Open interest", oi_line),
        ("", ""),
        ("Best bid", _fmt_price(snapshot.bid)),
        ("Best ask", _fmt_price(snapshot.ask)),
        ("Spread", f"{_fmt_price(snapshot.spread)} USDT  ({snapshot.spread_bps:.2f} bps)"),
    ]

    width = max(len(label) for label, _ in rows if label)
    lines = ["BTC Market Snapshot" if snapshot.symbol == "BTCUSDT" else f"{snapshot.symbol} Market Snapshot"]
    lines.append("─" * 44)
    for label, value in rows:
        if not label:
            lines.append("")
            continue
        lines.append(f"{label:<{width}}  {value}")
    return "\n".join(lines)


def _base_asset(symbol: str) -> str:
    compact, _ = normalize_symbol(symbol)
    for quote in ("USDT", "USDC", "BUSD", "FDUSD", "USD"):
        if compact.endswith(quote) and len(compact) > len(quote):
            return compact[: -len(quote)]
    return compact


def snapshot_to_dict(snapshot: Snapshot) -> dict[str, Any]:
    return asdict(snapshot)


CSV_FIELDS: tuple[str, ...] = tuple(Snapshot.__dataclass_fields__)


def format_csv(snapshot: Snapshot, header: bool = True) -> str:
    """Render a snapshot as CSV (optional header + one data row).

    Column order follows the Snapshot dataclass and is stable, so rows from
    repeated runs can be appended to one file to build a time series, e.g.
    ``python3 btc_snapshot.py --csv --no-header >> btc.csv`` from cron.
    Missing optional values (e.g. OKX quote open interest) become empty cells.
    """
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, lineterminator="\n")
    if header:
        writer.writeheader()
    row = {key: ("" if value is None else value) for key, value in snapshot_to_dict(snapshot).items()}
    writer.writerow(row)
    return buffer.getvalue().rstrip("\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch a live BTC (or other USDT pair) market snapshot: "
        "spot/mark price, 24h change and volume, perpetual funding, open interest, and spread."
    )
    parser.add_argument(
        "--symbol",
        default=DEFAULT_SYMBOL,
        help="Trading pair (default: BTCUSDT). Accepts BTCUSDT or BTC-USDT.",
    )
    parser.add_argument(
        "--exchange",
        choices=("auto", "bybit", "okx"),
        default="auto",
        help="Venue to query (default: auto, Bybit then OKX fallback).",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print a machine-readable JSON object instead of the table.",
    )
    output.add_argument(
        "--csv",
        action="store_true",
        dest="as_csv",
        help="Print a CSV header and one data row (handy for logging a time series).",
    )
    parser.add_argument(
        "--no-header",
        action="store_true",
        help="With --csv, omit the header row so output can be appended to an existing file.",
    )
    parser.add_argument(
        "--watch",
        type=_positive_float,
        metavar="SECONDS",
        help="Refresh the snapshot every SECONDS until interrupted (Ctrl-C).",
    )
    parser.add_argument(
        "--count",
        type=_positive_int,
        metavar="N",
        help="With --watch, stop after N snapshots.",
    )
    return parser


def _emit(snapshot: Snapshot, args: argparse.Namespace, first: bool) -> None:
    """Print one snapshot in the selected format."""
    if args.as_json:
        print(json.dumps(snapshot_to_dict(snapshot), indent=2))
    elif args.as_csv:
        # Only the first row of a watch session carries the header.
        print(format_csv(snapshot, header=first and not args.no_header))
    else:
        if not first:
            print()
        print(format_snapshot(snapshot))
    sys.stdout.flush()


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return value


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {text!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return value


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.no_header and not args.as_csv:
        parser.error("--no-header can only be used with --csv")
    if args.count is not None and args.watch is None:
        parser.error("--count requires --watch")

    iteration = 0
    while True:
        iteration += 1
        try:
            snapshot = fetch_snapshot(symbol=args.symbol, exchange=args.exchange)
        except SnapshotError as exc:
            print(f"error: {exc}", file=sys.stderr)
            if args.watch is None or iteration == 1:
                return 1
            # In watch mode a transient failure should not end the session.
            snapshot = None
        if snapshot is not None:
            _emit(snapshot, args, first=iteration == 1)
        if args.watch is None or (args.count is not None and iteration >= args.count):
            return 0
        try:
            time.sleep(args.watch)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    sys.exit(main())
