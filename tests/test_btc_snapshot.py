#!/usr/bin/env python3
"""Offline unit tests for the BTC market snapshot CLI."""

from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock
from email.message import EmailMessage

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import btc_snapshot as snap


BYBIT_SPOT = {
    "retCode": 0,
    "retMsg": "OK",
    "result": {
        "category": "spot",
        "list": [
            {
                "symbol": "BTCUSDT",
                "bid1Price": "54000.0",
                "bid1Size": "0.10",
                "ask1Price": "54005.4",
                "ask1Size": "0.20",
                "lastPrice": "54002.7",
                "prevPrice24h": "60000.0",
                "price24hPcnt": "-0.1000",
                "turnover24h": "2100000000.50",
                "volume24h": "40000.25",
            }
        ],
    },
}

BYBIT_PERP = {
    "retCode": 0,
    "retMsg": "OK",
    "result": {
        "category": "linear",
        "list": [
            {
                "symbol": "BTCUSDT",
                "lastPrice": "54001.00",
                "markPrice": "54010.00",
                "price24hPcnt": "-0.0995",
                "openInterest": "75000.5",
                "openInterestValue": "4050000000.00",
                "fundingRate": "0.00005000",
                "nextFundingTime": "1796342400000",
            }
        ],
    },
}

OKX_SPOT = {
    "code": "0",
    "data": [
        {
            "instId": "BTC-USDT",
            "last": "54100",
            "askPx": "54101.0",
            "bidPx": "54099.0",
            "open24h": "60000",
            "volCcy24h": "1800000000",
            "vol24h": "33000.5",
        }
    ],
    "msg": "",
}

OKX_MARK = {
    "code": "0",
    "data": [{"instId": "BTC-USDT-SWAP", "markPx": "54110.5"}],
    "msg": "",
}

OKX_FUNDING = {
    "code": "0",
    "data": [
        {
            "fundingRate": "0.00010000",
            "fundingTime": "1796342400000",
            "nextFundingTime": "1796371200000",
            "instId": "BTC-USDT-SWAP",
        }
    ],
    "msg": "",
}

OKX_OI = {
    "code": "0",
    "data": [
        {
            "instId": "BTC-USDT-SWAP",
            "oiCcy": "37000.25",
            "oiUsd": "2000000000.5",
        }
    ],
    "msg": "",
}


def _http_body(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


class NormalizeSymbolTests(unittest.TestCase):
    def test_compact_usdt_pair(self):
        self.assertEqual(snap.normalize_symbol("btcusdt"), ("BTCUSDT", "BTC-USDT"))

    def test_dashed_pair(self):
        self.assertEqual(snap.normalize_symbol("ETH-USDT"), ("ETHUSDT", "ETH-USDT"))

    def test_strips_swap_suffix(self):
        self.assertEqual(
            snap.normalize_symbol("BTC-USDT-SWAP"), ("BTCUSDT", "BTC-USDT")
        )

    def test_usdc_quote(self):
        self.assertEqual(snap.normalize_symbol("solusdc"), ("SOLUSDC", "SOL-USDC"))

    def test_empty_symbol_rejected(self):
        with self.assertRaises(snap.SnapshotError):
            snap.normalize_symbol("   ")

    def test_unparseable_symbol_rejected(self):
        with self.assertRaises(snap.SnapshotError):
            snap.normalize_symbol("BTC")


class NumericHelperTests(unittest.TestCase):
    def test_to_float_parses_string(self):
        self.assertEqual(snap.to_float("12.5", "x"), 12.5)

    def test_to_float_rejects_blank(self):
        with self.assertRaises(snap.SnapshotError):
            snap.to_float("", "x")

    def test_to_float_rejects_non_numeric(self):
        with self.assertRaises(snap.SnapshotError):
            snap.to_float("abc", "x")

    def test_optional_float_none(self):
        self.assertIsNone(snap.optional_float(None))
        self.assertIsNone(snap.optional_float(""))
        self.assertIsNone(snap.optional_float("nope"))
        self.assertEqual(snap.optional_float("3.2"), 3.2)

    def test_ms_to_utc(self):
        # 1796342400000 ms == 2026-12-04 00:00:00 UTC (8h funding boundary).
        self.assertEqual(snap.ms_to_utc(1796342400000, "t"), "2026-12-04 00:00:00 UTC")

    def test_ms_to_utc_rejects_invalid(self):
        with self.assertRaises(snap.SnapshotError):
            snap.ms_to_utc("not-a-time", "t")


class SpreadTests(unittest.TestCase):
    def test_typical_spread_in_bps(self):
        spread, bps = snap.spread_bps(100.0, 100.05)
        self.assertAlmostEqual(spread, 0.05)
        self.assertAlmostEqual(bps, (0.05 / 100.025) * 10_000)

    def test_zero_spread(self):
        spread, bps = snap.spread_bps(54100.0, 54100.0)
        self.assertEqual(spread, 0.0)
        self.assertEqual(bps, 0.0)

    def test_known_bps_example(self):
        # mid = 54002.7, spread = 5.4 -> just under 1 bps.
        spread, bps = snap.spread_bps(54000.0, 54005.4)
        self.assertAlmostEqual(spread, 5.4)
        self.assertAlmostEqual(bps, (5.4 / 54002.7) * 10_000)
        self.assertAlmostEqual(bps, 1.0, places=3)

    def test_rejects_non_positive(self):
        with self.assertRaises(snap.SnapshotError):
            snap.spread_bps(0, 100)
        with self.assertRaises(snap.SnapshotError):
            snap.spread_bps(100, -1)

    def test_rejects_crossed_book(self):
        with self.assertRaises(snap.SnapshotError):
            snap.spread_bps(101, 100)


class BasisTests(unittest.TestCase):
    def test_premium_is_positive(self):
        self.assertAlmostEqual(snap.basis_bps(50000.0, 50025.0), 5.0)

    def test_discount_is_negative(self):
        self.assertAlmostEqual(snap.basis_bps(50000.0, 49950.0), -10.0)

    def test_flat_is_zero(self):
        self.assertEqual(snap.basis_bps(100.0, 100.0), 0.0)

    def test_rejects_non_positive_prices(self):
        with self.assertRaises(snap.SnapshotError):
            snap.basis_bps(0, 100)
        with self.assertRaises(snap.SnapshotError):
            snap.basis_bps(100, -1)


BYBIT_INSTRUMENT = {
    "retCode": 0,
    "retMsg": "OK",
    "result": {
        "category": "linear",
        "list": [{"symbol": "BTCUSDT", "fundingInterval": 480}],
    },
}


class FundingAnnualizationTests(unittest.TestCase):
    def test_eight_hour_interval(self):
        # 0.01% every 8h -> 3 settlements/day * 365 days = 10.95% APR.
        self.assertAlmostEqual(snap.annualized_funding_pct(0.0001, 8), 10.95)

    def test_shorter_interval_scales_up(self):
        self.assertAlmostEqual(snap.annualized_funding_pct(0.0001, 4), 21.9)
        self.assertAlmostEqual(snap.annualized_funding_pct(0.0001, 1), 87.6)

    def test_negative_rate_stays_negative(self):
        self.assertAlmostEqual(snap.annualized_funding_pct(-0.00005, 8), -5.475)

    def test_unknown_or_invalid_interval(self):
        self.assertIsNone(snap.annualized_funding_pct(0.0001, None))
        self.assertIsNone(snap.annualized_funding_pct(0.0001, 0))
        self.assertIsNone(snap.annualized_funding_pct(0.0001, -8))

    def test_bybit_interval_from_minutes(self):
        self.assertEqual(snap.bybit_funding_interval_hours(BYBIT_INSTRUMENT), 8.0)

    def test_bybit_interval_missing_or_error(self):
        self.assertIsNone(snap.bybit_funding_interval_hours(None))
        self.assertIsNone(snap.bybit_funding_interval_hours({"retCode": 10001, "retMsg": "bad"}))
        self.assertIsNone(snap.bybit_funding_interval_hours({"retCode": 0, "result": {"list": []}}))
        self.assertIsNone(
            snap.bybit_funding_interval_hours({"retCode": 0, "result": {"list": [{"fundingInterval": "0"}]}})
        )

    def test_okx_interval_from_timestamps(self):
        self.assertEqual(snap.okx_funding_interval_hours(OKX_FUNDING["data"][0]), 8.0)

    def test_okx_interval_missing_or_inverted(self):
        self.assertIsNone(snap.okx_funding_interval_hours({"fundingTime": "", "nextFundingTime": "1796342400000"}))
        self.assertIsNone(
            snap.okx_funding_interval_hours({"fundingTime": "1796371200000", "nextFundingTime": "1796342400000"})
        )


class ParseBybitTests(unittest.TestCase):
    def test_annualized_funding_with_instrument(self):
        result = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT", BYBIT_INSTRUMENT)
        self.assertEqual(result.funding_interval_hours, 8.0)
        # 0.005% every 8h -> 5.475% simple APR.
        self.assertAlmostEqual(result.funding_rate_annualized_pct, 5.475)

    def test_annualized_funding_without_instrument(self):
        result = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        self.assertIsNone(result.funding_interval_hours)
        self.assertIsNone(result.funding_rate_annualized_pct)

    def test_parses_core_fields(self):
        result = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        self.assertEqual(result.exchange, "bybit")
        self.assertEqual(result.symbol, "BTCUSDT")
        self.assertEqual(result.spot_price, 54002.7)
        self.assertEqual(result.mark_price, 54010.00)
        self.assertAlmostEqual(result.change_24h_pct, -10.0)
        self.assertEqual(result.volume_24h_base, 40000.25)
        self.assertEqual(result.volume_24h_quote, 2100000000.50)
        self.assertEqual(result.funding_rate, 0.00005)
        self.assertEqual(result.next_funding_time_utc, "2026-12-04 00:00:00 UTC")
        self.assertEqual(result.open_interest_base, 75000.5)
        self.assertEqual(result.open_interest_quote, 4050000000.00)
        self.assertEqual(result.bid, 54000.0)
        self.assertEqual(result.ask, 54005.4)
        self.assertAlmostEqual(result.spread, 5.4)
        self.assertAlmostEqual(result.spread_bps, (5.4 / 54002.7) * 10_000)
        self.assertAlmostEqual(result.basis_bps, (54010.0 - 54002.7) / 54002.7 * 10_000)
        self.assertTrue(result.fetched_at_utc.endswith("UTC"))

    def test_retcode_error(self):
        bad = {"retCode": 10001, "retMsg": "Invalid symbol", "result": {"list": []}}
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap.parse_bybit(bad, BYBIT_PERP, "BTCUSDT")
        self.assertIn("Invalid symbol", str(ctx.exception))

    def test_empty_list(self):
        empty = {"retCode": 0, "retMsg": "OK", "result": {"list": []}}
        with self.assertRaises(snap.SnapshotError):
            snap.parse_bybit(empty, BYBIT_PERP, "BTCUSDT")

    def test_missing_mark_price(self):
        perp = {
            "retCode": 0,
            "retMsg": "OK",
            "result": {"list": [{**BYBIT_PERP["result"]["list"][0], "markPrice": ""}]},
        }
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap.parse_bybit(BYBIT_SPOT, perp, "BTCUSDT")
        self.assertIn("markPrice", str(ctx.exception))


class ParseOkxTests(unittest.TestCase):
    def test_parses_core_fields(self):
        result = snap.parse_okx(OKX_SPOT, OKX_MARK, OKX_FUNDING, OKX_OI, "BTCUSDT")
        self.assertEqual(result.exchange, "okx")
        self.assertEqual(result.spot_price, 54100.0)
        self.assertEqual(result.mark_price, 54110.5)
        self.assertAlmostEqual(result.change_24h_pct, ((54100 - 60000) / 60000) * 100)
        self.assertEqual(result.volume_24h_base, 33000.5)
        self.assertEqual(result.volume_24h_quote, 1800000000.0)
        self.assertEqual(result.funding_rate, 0.0001)
        self.assertEqual(result.next_funding_time_utc, "2026-12-04 00:00:00 UTC")
        self.assertEqual(result.open_interest_base, 37000.25)
        self.assertEqual(result.open_interest_quote, 2000000000.5)
        self.assertEqual(result.bid, 54099.0)
        self.assertEqual(result.ask, 54101.0)
        self.assertAlmostEqual(result.spread, 2.0)
        self.assertAlmostEqual(result.basis_bps, (54110.5 - 54100.0) / 54100.0 * 10_000)

    def test_error_code(self):
        bad = {"code": "51001", "data": [], "msg": "Instrument doesn't exist"}
        with self.assertRaises(snap.SnapshotError) as ctx:
            snap.parse_okx(bad, OKX_MARK, OKX_FUNDING, OKX_OI, "BTCUSDT")
        self.assertIn("Instrument doesn't exist", str(ctx.exception))

    def test_zero_open24h(self):
        spot = {
            "code": "0",
            "msg": "",
            "data": [{**OKX_SPOT["data"][0], "open24h": "0"}],
        }
        with self.assertRaises(snap.SnapshotError):
            snap.parse_okx(spot, OKX_MARK, OKX_FUNDING, OKX_OI, "BTCUSDT")

    def test_annualized_funding_from_okx_timestamps(self):
        result = snap.parse_okx(OKX_SPOT, OKX_MARK, OKX_FUNDING, OKX_OI, "BTCUSDT")
        self.assertEqual(result.funding_interval_hours, 8.0)
        self.assertAlmostEqual(result.funding_rate_annualized_pct, 10.95)

    def test_falls_back_to_next_funding_time(self):
        funding = {
            "code": "0",
            "msg": "",
            "data": [{"fundingRate": "0.0001", "fundingTime": "", "nextFundingTime": "1796342400000"}],
        }
        result = snap.parse_okx(OKX_SPOT, OKX_MARK, funding, OKX_OI, "BTCUSDT")
        self.assertEqual(result.next_funding_time_utc, "2026-12-04 00:00:00 UTC")


class FormattingTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")

    def test_table_contains_key_fields(self):
        text = snap.format_snapshot(self.snapshot)
        self.assertIn("BTC Market Snapshot", text)
        self.assertIn("bybit", text)
        self.assertIn("BTCUSDT", text)
        self.assertIn("54,002.70 USDT", text)
        self.assertIn("54,010.00 USDT", text)
        self.assertIn("-10.00%", text)
        self.assertIn("0.0050%", text)
        self.assertIn("2026-12-04 00:00:00 UTC", text)
        self.assertIn("75,000.50 BTC", text)
        self.assertIn("4.05B USDT", text)
        self.assertIn("54,000.00", text)
        self.assertIn("54,005.40", text)
        self.assertIn("1.00 bps", text)
        self.assertIn("2.10B USDT", text)
        self.assertIn("Perp basis", text)
        self.assertIn("+1.35 bps", text)

    def test_table_shows_funding_apr(self):
        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT", BYBIT_INSTRUMENT)
        text = snap.format_snapshot(snapshot)
        self.assertIn("Funding APR", text)
        self.assertIn("+5.47%", text)
        self.assertIn("every 8h", text)

    def test_table_funding_apr_unknown_interval(self):
        text = snap.format_snapshot(self.snapshot)
        self.assertIn("Funding APR", text)
        self.assertIn("n/a", text)

    def test_non_btc_title(self):
        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "ETHUSDT")
        text = snap.format_snapshot(snapshot)
        self.assertIn("ETHUSDT Market Snapshot", text)
        self.assertNotIn("BTC Market Snapshot", text)

    def test_json_output_round_trip(self):
        payload = snap.snapshot_to_dict(self.snapshot)
        encoded = json.dumps(payload)
        decoded = json.loads(encoded)
        for key in (
            "exchange",
            "symbol",
            "spot_price",
            "mark_price",
            "change_24h_pct",
            "volume_24h_base",
            "volume_24h_quote",
            "funding_rate",
            "next_funding_time_utc",
            "open_interest_base",
            "open_interest_quote",
            "bid",
            "ask",
            "spread",
            "spread_bps",
            "basis_bps",
            "funding_interval_hours",
            "funding_rate_annualized_pct",
            "fetched_at_utc",
        ):
            self.assertIn(key, decoded)
        self.assertEqual(decoded["exchange"], "bybit")
        self.assertEqual(decoded["spot_price"], 54002.7)
        self.assertAlmostEqual(decoded["spread_bps"], (5.4 / 54002.7) * 10_000)

    def test_compact_quote_buckets(self):
        self.assertEqual(snap._fmt_compact_quote(2_350_000_000), "2.35B USDT")
        self.assertEqual(snap._fmt_compact_quote(2_500_000), "2.50M USDT")
        self.assertEqual(snap._fmt_compact_quote(1500), "1,500 USDT")
        self.assertIsNone(snap._fmt_compact_quote(None))


class FetchJsonAndFallbackTests(unittest.TestCase):
    def test_fetch_json_success(self):
        body = _http_body({"ok": True})
        handle = mock.MagicMock()
        handle.read.return_value = body
        handle.__enter__.return_value = handle
        handle.__exit__.return_value = False
        with mock.patch("urllib.request.urlopen", return_value=handle):
            self.assertEqual(snap.fetch_json("https://example.invalid/x"), {"ok": True})

    def test_fetch_json_http_error(self):
        error = urllib.error.HTTPError(
            "https://example.invalid/x", 418, "I'm a teapot", EmailMessage(), io.BytesIO(b"")
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.fetch_json("https://example.invalid/x")
        self.assertIn("HTTP 418", str(ctx.exception))

    def test_fetch_json_network_error(self):
        error = urllib.error.URLError("timed out")
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.fetch_json("https://example.invalid/x")
        self.assertIn("Network error", str(ctx.exception))

    def test_fetch_json_invalid_payload(self):
        handle = mock.MagicMock()
        handle.read.return_value = b"not-json"
        handle.__enter__.return_value = handle
        handle.__exit__.return_value = False
        with mock.patch("urllib.request.urlopen", return_value=handle):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.fetch_json("https://example.invalid/x")
        self.assertIn("Invalid JSON", str(ctx.exception))

    def test_auto_falls_back_to_okx(self):
        def fake_fetch_json(url: str, timeout: int = 10):
            if "bybit.com" in url:
                raise snap.SnapshotError("Bybit down")
            if "market/ticker" in url:
                return OKX_SPOT
            if "mark-price" in url:
                return OKX_MARK
            if "funding-rate" in url:
                return OKX_FUNDING
            if "open-interest" in url:
                return OKX_OI
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch.object(snap, "fetch_json", side_effect=fake_fetch_json):
            result = snap.fetch_snapshot("BTCUSDT", exchange="auto")
        self.assertEqual(result.exchange, "okx")
        self.assertEqual(result.spot_price, 54100.0)

    def test_auto_uses_bybit_when_available(self):
        def fake_fetch_json(url: str, timeout: int = 10):
            if "instruments-info" in url:
                return BYBIT_INSTRUMENT
            if "category=spot" in url:
                return BYBIT_SPOT
            if "category=linear" in url:
                return BYBIT_PERP
            raise AssertionError(f"OKX should not be called: {url}")

        with mock.patch.object(snap, "fetch_json", side_effect=fake_fetch_json):
            result = snap.fetch_snapshot("BTCUSDT", exchange="auto")
        self.assertEqual(result.exchange, "bybit")
        self.assertEqual(result.funding_interval_hours, 8.0)

    def test_bybit_instrument_failure_does_not_break_snapshot(self):
        def fake_fetch_json(url: str, timeout: int = 10):
            if "instruments-info" in url:
                raise snap.SnapshotError("instrument endpoint down")
            if "category=spot" in url:
                return BYBIT_SPOT
            if "category=linear" in url:
                return BYBIT_PERP
            raise AssertionError(f"OKX should not be called: {url}")

        with mock.patch.object(snap, "fetch_json", side_effect=fake_fetch_json):
            result = snap.fetch_snapshot("BTCUSDT", exchange="bybit")
        self.assertEqual(result.exchange, "bybit")
        self.assertIsNone(result.funding_rate_annualized_pct)

    def test_all_venues_fail(self):
        with mock.patch.object(snap, "fetch_json", side_effect=snap.SnapshotError("down")):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.fetch_snapshot("BTCUSDT", exchange="auto")
        message = str(ctx.exception)
        self.assertIn("bybit", message)
        self.assertIn("okx", message)

    def test_forced_exchange_does_not_fallback(self):
        with mock.patch.object(snap, "fetch_json", side_effect=snap.SnapshotError("down")):
            with self.assertRaises(snap.SnapshotError) as ctx:
                snap.fetch_snapshot("BTCUSDT", exchange="bybit")
        self.assertIn("bybit", str(ctx.exception))
        self.assertNotIn("okx:", str(ctx.exception))

    def test_unknown_exchange(self):
        with self.assertRaises(snap.SnapshotError):
            snap.fetch_snapshot("BTCUSDT", exchange="binance")


class CliTests(unittest.TestCase):
    def test_json_flag_prints_object(self):
        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        buffer = io.StringIO()
        with mock.patch.object(snap, "fetch_snapshot", return_value=snapshot):
            with mock.patch("sys.stdout", buffer):
                code = snap.main(["--json", "--symbol", "BTCUSDT"])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["symbol"], "BTCUSDT")
        self.assertEqual(payload["exchange"], "bybit")

    def test_default_prints_table(self):
        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        buffer = io.StringIO()
        with mock.patch.object(snap, "fetch_snapshot", return_value=snapshot):
            with mock.patch("sys.stdout", buffer):
                code = snap.main([])
        self.assertEqual(code, 0)
        self.assertIn("BTC Market Snapshot", buffer.getvalue())
        self.assertTrue(buffer.getvalue().startswith("BTC Market Snapshot"))

    def test_error_returns_nonzero(self):
        buffer = io.StringIO()
        with mock.patch.object(snap, "fetch_snapshot", side_effect=snap.SnapshotError("boom")):
            with mock.patch("sys.stderr", buffer):
                code = snap.main(["--symbol", "BTCUSDT"])
        self.assertEqual(code, 1)
        self.assertIn("error: boom", buffer.getvalue())

    def test_parser_defaults(self):
        args = snap.build_parser().parse_args([])
        self.assertEqual(args.symbol, "BTCUSDT")
        self.assertEqual(args.exchange, "auto")
        self.assertFalse(args.as_json)
        self.assertFalse(args.as_csv)
        self.assertFalse(args.no_header)

    def test_csv_flag_prints_header_and_row(self):
        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        buffer = io.StringIO()
        with mock.patch.object(snap, "fetch_snapshot", return_value=snapshot):
            with mock.patch("sys.stdout", buffer):
                code = snap.main(["--csv"])
        self.assertEqual(code, 0)
        lines = buffer.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], ",".join(snap.CSV_FIELDS))
        self.assertTrue(lines[1].startswith("bybit,BTCUSDT,"))

    def test_csv_no_header_prints_single_row(self):
        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        buffer = io.StringIO()
        with mock.patch.object(snap, "fetch_snapshot", return_value=snapshot):
            with mock.patch("sys.stdout", buffer):
                code = snap.main(["--csv", "--no-header"])
        self.assertEqual(code, 0)
        lines = buffer.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("bybit,BTCUSDT,"))

    def test_json_and_csv_are_mutually_exclusive(self):
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                snap.main(["--json", "--csv"])
        self.assertEqual(ctx.exception.code, 2)

    def test_no_header_requires_csv(self):
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                snap.main(["--no-header"])
        self.assertEqual(ctx.exception.code, 2)


class CsvFormattingTests(unittest.TestCase):
    def test_round_trips_through_csv_reader(self):
        import csv as csv_module

        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        rows = list(csv_module.DictReader(io.StringIO(snap.format_csv(snapshot))))
        self.assertEqual(len(rows), 1)
        expected = snap.snapshot_to_dict(snapshot)
        self.assertEqual(set(rows[0]), set(expected))
        self.assertEqual(rows[0]["exchange"], "bybit")
        self.assertEqual(float(rows[0]["spot_price"]), expected["spot_price"])
        self.assertEqual(float(rows[0]["funding_rate"]), expected["funding_rate"])
        self.assertEqual(rows[0]["next_funding_time_utc"], expected["next_funding_time_utc"])

    def test_none_values_become_empty_cells(self):
        import csv as csv_module
        import dataclasses

        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        snapshot = dataclasses.replace(snapshot, open_interest_quote=None)
        row = next(csv_module.DictReader(io.StringIO(snap.format_csv(snapshot))))
        self.assertEqual(row["open_interest_quote"], "")

    def test_header_matches_dataclass_order(self):
        snapshot = snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")
        header = snap.format_csv(snapshot).splitlines()[0].split(",")
        self.assertEqual(header, list(snap.Snapshot.__dataclass_fields__))
        self.assertEqual(header[0], "exchange")


class WatchModeTests(unittest.TestCase):
    def _run(self, argv, fetch):
        out, err = io.StringIO(), io.StringIO()
        sleeps = []
        with mock.patch.object(snap, "fetch_snapshot", side_effect=fetch):
            with mock.patch.object(snap.time, "sleep", side_effect=sleeps.append):
                with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                    try:
                        code = snap.main(argv)
                    except SystemExit as exc:
                        code = exc.code
        return code, out.getvalue(), err.getvalue(), sleeps

    def _snapshot(self):
        return snap.parse_bybit(BYBIT_SPOT, BYBIT_PERP, "BTCUSDT")

    def test_watch_count_fetches_n_times_and_sleeps_between(self):
        shot = self._snapshot()
        code, out, _, sleeps = self._run(["--watch", "2.5", "--count", "3"], [shot, shot, shot])
        self.assertEqual(code, 0)
        self.assertEqual(out.count("BTC Market Snapshot"), 3)
        self.assertEqual(sleeps, [2.5, 2.5])

    def test_watch_csv_prints_header_once(self):
        shot = self._snapshot()
        code, out, _, _ = self._run(["--watch", "1", "--count", "2", "--csv"], [shot, shot])
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("exchange,symbol,"))
        self.assertTrue(lines[1].startswith("bybit,BTCUSDT,"))
        self.assertTrue(lines[2].startswith("bybit,BTCUSDT,"))

    def test_watch_survives_transient_error_after_first_success(self):
        shot = self._snapshot()
        fetch = [shot, snap.SnapshotError("temporary"), shot]
        code, out, err, _ = self._run(["--watch", "1", "--count", "3"], fetch)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("BTC Market Snapshot"), 2)
        self.assertIn("error: temporary", err)

    def test_watch_first_error_exits_nonzero(self):
        code, _, err, sleeps = self._run(["--watch", "1", "--count", "3"], [snap.SnapshotError("down")])
        self.assertEqual(code, 1)
        self.assertIn("error: down", err)
        self.assertEqual(sleeps, [])

    def test_count_requires_watch(self):
        code, _, err, _ = self._run(["--count", "2"], [])
        self.assertEqual(code, 2)
        self.assertIn("--count requires --watch", err)

    def test_watch_rejects_non_positive_values(self):
        for argv in (["--watch", "0"], ["--watch", "-1"], ["--watch", "1", "--count", "0"]):
            code, _, _, _ = self._run(argv, [])
            self.assertEqual(code, 2, argv)


if __name__ == "__main__":
    unittest.main()
