from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler

from rikdom.plugin_engine.contracts import OutputRequest, PluginContext
from rikdom.plugin_engine.manifest import load_manifest
from rikdom.plugin_engine.runtime import load_plugin_instance

_PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "assetfeed-attention"
_plugin = load_plugin_instance(_PLUGIN_DIR, load_manifest(_PLUGIN_DIR))
_module = sys.modules[type(_plugin).__module__]
AssetfeedError = _module.AssetfeedError

KEY = "test-secret-key"
DAYS = [f"2026-12-{day}" for day in range(14, 21)]
DOCS_URL = "https://assetfeed.com/market-data/api"


def holding(holding_id, asset_type_id, label, ticker=None):
    item = {
        "id": holding_id,
        "asset_type_id": asset_type_id,
        "label": label,
        "market_value": {"amount": 100, "currency": "USD"},
        "as_of": "2026-12-20T00:00:00Z",
    }
    if ticker:
        item["identifiers"] = {"ticker": ticker}
    return item


def make_portfolio(holdings, settings=None):
    portfolio = {"holdings": holdings}
    if settings is not None:
        portfolio["extensions"] = {"rikdom_assetfeed": settings}
    return portfolio


def chart(asset_class, identifier, name, kind, values):
    return {
        "success": True,
        "data": {
            "asset": {"class": asset_class, "identifier": identifier, "name": name},
            "kind": kind,
            "unit": "mentions per day" if kind == "mentions" else "index",
            "days": len(values),
            "series": [
                {"date": day, "value": value} for day, value in zip(DAYS, values)
            ],
        },
        "meta": None,
    }


def http_error(status, body=None):
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    return HTTPError(
        "https://api.assetfeed.com/api/v2/get_chart_data",
        status,
        "failed",
        {},
        io.BytesIO(raw),
    )


class FakeApi:
    """Stands in for the HTTP boundary; keyed by (class, identifier, kind)."""

    def __init__(self, responses=None, default=None):
        self.responses = responses or {}
        self.default = default
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        query = {k: v[0] for k, v in parse_qs(urlsplit(request.full_url).query).items()}
        key = (query.get("class"), query.get("identifier"), query.get("kind"))
        outcome = self.responses.get(key, self.default)
        if outcome is None:
            raise AssertionError(f"unexpected request {key}")
        if isinstance(outcome, BaseException):
            raise outcome
        return io.BytesIO(json.dumps(outcome).encode("utf-8"))

    def queries(self):
        return [
            {k: v[0] for k, v in parse_qs(urlsplit(r.full_url).query).items()}
            for r in self.requests
        ]


def stock_api(identifier="AAPL", name="Apple", mentions=None, index=None):
    return {
        ("stock", identifier, "mentions"): chart(
            "stock", identifier, name, "mentions", mentions or [10] * 7
        ),
        ("stock", identifier, "index"): chart(
            "stock", identifier, name, "index", index or [50, 51, 52, 53, 54, 55, 56]
        ),
    }


class AssetfeedAttentionTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict("os.environ", {"ASSETFEED_API_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_output(self, portfolio, api=None):
        portfolio_path = self.root / "portfolio.json"
        portfolio_path.write_text(json.dumps(portfolio), encoding="utf-8")
        snapshots_path = self.root / "snapshots.jsonl"
        snapshots_path.write_text("", encoding="utf-8")
        out_dir = self.root / "out"
        request = OutputRequest(
            portfolio_path=str(portfolio_path),
            snapshots_path=str(snapshots_path),
            output_dir=str(out_dir),
            options={},
        )
        ctx = PluginContext(run_id="test", plugin_name="assetfeed-attention")
        api = api if api is not None else FakeApi()
        with patch.object(_module, "urlopen", side_effect=api):
            payload = _plugin.output(ctx, request)
        return payload, out_dir, api

    def rows(self, out_dir):
        report = json.loads((out_dir / "assetfeed-attention.json").read_text("utf-8"))
        return {row["holding_id"]: row for row in report["holdings"]}

    def html(self, out_dir):
        return (out_dir / "assetfeed-attention.html").read_text("utf-8")

    # --- key handling -------------------------------------------------

    def test_without_key_makes_no_request_and_writes_nothing(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        for value in ("", "   "):
            with self.subTest(value=value):
                with patch.dict("os.environ", {"ASSETFEED_API_KEY": value}):
                    with self.assertRaises(AssetfeedError) as raised:
                        self.run_output(portfolio)
                self.assertIn("ASSETFEED_API_KEY", str(raised.exception))
                self.assertFalse((self.root / "out").exists())

    def test_without_key_urlopen_is_never_called(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        with patch.dict("os.environ", {"ASSETFEED_API_KEY": ""}):
            with patch.object(_module, "urlopen") as urlopen:
                with self.assertRaises(AssetfeedError):
                    self.run_output(portfolio, api=urlopen)
        urlopen.assert_not_called()

    def test_key_with_line_break_is_rejected_before_request(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        with patch.dict("os.environ", {"ASSETFEED_API_KEY": "bad\r\nX-Evil: 1"}):
            with self.assertRaises(AssetfeedError):
                self.run_output(portfolio, api=FakeApi(default=chart(
                    "stock", "AAPL", "Apple", "mentions", [1] * 7)))

    def test_import_and_construction_make_no_network_calls(self) -> None:
        with patch.object(_module, "urlopen") as urlopen:
            load_plugin_instance(_PLUGIN_DIR, load_manifest(_PLUGIN_DIR))
        urlopen.assert_not_called()

    # --- request shape ------------------------------------------------

    def test_sends_two_requests_per_asset_with_token_header(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", " aapl ")])
        _, _, api = self.run_output(portfolio, FakeApi(stock_api()))
        self.assertEqual(len(api.requests), 2)
        for request in api.requests:
            url = urlsplit(request.full_url)
            self.assertEqual(url.scheme, "https")
            self.assertEqual(url.netloc, "api.assetfeed.com")
            self.assertEqual(url.path, "/api/v2/get_chart_data")
            headers = {n.lower(): v for n, v in request.header_items()}
            self.assertEqual(headers["x-api-token"], KEY)
            self.assertNotIn(KEY, request.full_url)
        self.assertEqual(
            api.queries(),
            [
                {"class": "stock", "identifier": "AAPL", "kind": "mentions", "days": "7"},
                {"class": "stock", "identifier": "AAPL", "kind": "index", "days": "7"},
            ],
        )

    def test_redirect_does_not_forward_the_token(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, _, api = self.run_output(portfolio, FakeApi(stock_api()))
        redirected = HTTPRedirectHandler().redirect_request(
            api.requests[0], None, 302, "Found", {}, "https://other.example/x"
        )
        self.assertIsNone(redirected.get_header("X-api-token"))

    # --- coverage and mapping ----------------------------------------

    def test_uncovered_holdings_are_listed_without_requests(self) -> None:
        portfolio = make_portfolio(
            [
                holding("fund", "fund", "Some Fund"),
                holding("cash", "cash_equivalent", "Cash"),
                holding("reit", "reit", "HGLG11", "HGLG11"),
                holding("noticker", "stock", "Unlabelled stock"),
            ]
        )
        payload, out_dir, api = self.run_output(portfolio)
        self.assertEqual(api.requests, [])
        rows = self.rows(out_dir)
        self.assertEqual({r["status"] for r in rows.values()}, {"not_covered"})
        self.assertEqual(payload["warnings"], [])

    def test_default_mapping_for_stock_etf_and_crypto(self) -> None:
        api = FakeApi(default=chart("x", "x", "X", "mentions", [1] * 7))
        portfolio = make_portfolio(
            [
                holding("a", "stock", "Apple", "AAPL"),
                holding("b", "etf", "Fund", "spy"),
                holding("c", "cryptocurrency", "Bitcoin", "BTC"),
            ]
        )
        self.run_output(portfolio, api)
        pairs = {(q["class"], q["identifier"]) for q in api.queries()}
        self.assertEqual(
            pairs, {("stock", "AAPL"), ("etf", "SPY"), ("crypto", "BTC")}
        )

    def test_explicit_mapping_overrides_and_can_skip(self) -> None:
        api = FakeApi(default=chart("x", "x", "X", "mentions", [1] * 7))
        portfolio = make_portfolio(
            [
                holding("btc", "cryptocurrency", "Bitcoin"),
                holding("gold", "other_asset", "Gold"),
                holding("petr", "stock", "Petrobras", "PETR4"),
            ],
            {
                "holdings": {
                    "btc": {"class": "crypto", "identifier": "BTC"},
                    "gold": {"class": "commodity", "identifier": "gold"},
                    "petr": {"skip": True},
                }
            },
        )
        _, out_dir, _ = self.run_output(portfolio, api)
        pairs = {(q["class"], q["identifier"]) for q in api.queries()}
        self.assertEqual(pairs, {("crypto", "BTC"), ("commodity", "gold")})
        self.assertEqual(self.rows(out_dir)["petr"]["status"], "not_covered")

    def test_same_asset_in_two_accounts_is_requested_once(self) -> None:
        portfolio = make_portfolio(
            [
                holding("a1", "stock", "Apple (account 1)", "AAPL"),
                holding("a2", "stock", "Apple (account 2)", "AAPL"),
            ]
        )
        _, out_dir, api = self.run_output(portfolio, FakeApi(stock_api()))
        self.assertEqual(len(api.requests), 2)
        rows = self.rows(out_dir)
        self.assertEqual(rows["a1"]["mentions_total"], rows["a2"]["mentions_total"])

    def test_invalid_settings_fail_before_any_request(self) -> None:
        holdings = [holding("a", "stock", "Apple", "AAPL")]
        bad = (
            {"max_assets": 0},
            {"max_assets": "10"},
            {"max_assets": True},
            {"holdings": []},
            {"holdings": {"a": {"class": "bonds", "identifier": "X"}}},
            {"holdings": {"a": {"class": "stock"}}},
            {"holdings": {"a": {"class": "stock", "identifier": "A B"}}},
            {"holdings": {"a": {"class": "stock", "identifer": "AAPL"}}},
            {"unknown_setting": 1},
        )
        for settings in bad:
            with self.subTest(settings=settings):
                api = FakeApi(stock_api())
                with self.assertRaises(AssetfeedError):
                    self.run_output(make_portfolio(holdings, settings), api)
                self.assertEqual(api.requests, [])

    # --- limit --------------------------------------------------------

    def test_default_limit_is_ten_assets(self) -> None:
        holdings = [holding(f"h{i}", "stock", f"Stock {i}", f"T{i}") for i in range(12)]
        api = FakeApi(default=chart("stock", "x", "X", "mentions", [1] * 7))
        payload, out_dir, _ = self.run_output(make_portfolio(holdings), api)
        self.assertEqual(len(api.requests), 20)
        rows = self.rows(out_dir)
        self.assertEqual(rows["h9"]["status"], "ok")
        self.assertEqual(rows["h10"]["status"], "limit")
        self.assertEqual(rows["h11"]["status"], "limit")
        self.assertTrue(any("10" in w for w in payload["warnings"]))

    def test_limit_can_be_changed_in_settings(self) -> None:
        holdings = [holding(f"h{i}", "stock", f"Stock {i}", f"T{i}") for i in range(5)]
        api = FakeApi(default=chart("stock", "x", "X", "mentions", [1] * 7))
        self.run_output(make_portfolio(holdings, {"max_assets": 2}), api)
        self.assertEqual(len(api.requests), 4)

    # --- values -------------------------------------------------------

    def test_mentions_are_summed_and_index_is_latest_value(self) -> None:
        api = FakeApi(
            stock_api(
                mentions=[1, 2, 3, 4, 5, 6, 1240],
                index=[40, 41, 42, 43, 44, 45, 46],
            )
        )
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, api)
        row = self.rows(out_dir)["h1"]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["asset_name"], "Apple")
        self.assertEqual(row["mentions_total"], 1261)
        self.assertEqual(row["mentions_days"], 7)
        self.assertEqual((row["period_start"], row["period_end"]), (DAYS[0], DAYS[-1]))
        self.assertEqual(row["index_value"], 46)
        self.assertEqual(row["index_date"], DAYS[-1])

    def test_null_index_is_no_data_never_zero(self) -> None:
        api = FakeApi(stock_api(index=[None] * 7))
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, api)
        row = self.rows(out_dir)["h1"]
        self.assertEqual(row["status"], "ok")
        self.assertIsNone(row["index_value"])
        self.assertIsNone(row["index_date"])
        page = self.html(out_dir)
        self.assertIn("no data", page)

    def test_index_uses_latest_day_that_has_a_value(self) -> None:
        api = FakeApi(stock_api(index=[40, 41, 42, None, None, 45, None]))
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, api)
        row = self.rows(out_dir)["h1"]
        self.assertEqual((row["index_value"], row["index_date"]), (45, DAYS[5]))

    def test_zero_mentions_is_a_real_zero_but_missing_days_are_not_counted(self) -> None:
        api = FakeApi(stock_api(mentions=[0, 0, None, 0, 0, 0, 0]))
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, api)
        row = self.rows(out_dir)["h1"]
        self.assertEqual(row["mentions_total"], 0)
        self.assertEqual(row["mentions_days"], 6)

    def test_series_without_any_value_is_no_data(self) -> None:
        api = FakeApi(stock_api(mentions=[None] * 7, index=[None] * 7))
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, api)
        row = self.rows(out_dir)["h1"]
        self.assertEqual(row["status"], "no_data")
        self.assertIsNone(row["mentions_total"])
        self.assertIsNone(row["index_value"])

    def test_malformed_series_points_are_treated_as_missing(self) -> None:
        payload = chart("stock", "AAPL", "Apple", "mentions", [5, 5, 5, 5, 5, 5, 5])
        payload["data"]["series"][0]["value"] = "many"
        payload["data"]["series"][1]["value"] = True
        payload["data"]["series"][2] = "junk"
        api = FakeApi(stock_api())
        api.responses[("stock", "AAPL", "mentions")] = payload
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, api)
        row = self.rows(out_dir)["h1"]
        self.assertEqual(row["mentions_total"], 20)
        self.assertEqual(row["mentions_days"], 4)

    # --- API errors ---------------------------------------------------

    def test_asset_without_data_shows_the_api_message_and_run_continues(self) -> None:
        message = "No data for this kind of asset."
        api = FakeApi(stock_api("MSFT", "Microsoft"))
        api.responses[("stock", "PETR4", "mentions")] = http_error(
            422, {"success": False, "error": {"code": "no_data", "message": message}}
        )
        portfolio = make_portfolio(
            [
                holding("p", "stock", "Petrobras", "PETR4"),
                holding("m", "stock", "Microsoft", "MSFT"),
            ]
        )
        payload, out_dir, _ = self.run_output(portfolio, api)
        rows = self.rows(out_dir)
        self.assertEqual(rows["p"]["status"], "no_data")
        self.assertIn(message, rows["p"]["message"])
        self.assertEqual(rows["m"]["status"], "ok")
        self.assertIn(message, self.html(out_dir))
        index_requests = [q for q in api.queries() if q["kind"] == "index"]
        self.assertEqual([q["identifier"] for q in index_requests], ["MSFT"])
        self.assertEqual(payload["summary"]["no_data"], 1)

    def test_quota_refusal_stops_the_run_and_shows_the_message(self) -> None:
        body = {
            "success": False,
            "error": {
                "code": "quota_reached",
                "message": "Your quota for this period is used up.",
                "resets_at": "2026-12-31T00:00:00Z",
            },
        }
        api = FakeApi(default=http_error(429, body))
        portfolio = make_portfolio(
            [
                holding("a", "stock", "Apple", "AAPL"),
                holding("b", "stock", "Microsoft", "MSFT"),
            ]
        )
        payload, out_dir, _ = self.run_output(portfolio, api)
        self.assertEqual(len(api.requests), 1)
        rows = self.rows(out_dir)
        self.assertEqual(rows["a"]["status"], "error")
        self.assertIn("Your quota for this period is used up.", rows["a"]["message"])
        self.assertIn("2026-12-31", rows["a"]["message"])
        self.assertEqual(rows["b"]["status"], "stopped")
        self.assertTrue(any("quota" in w for w in payload["warnings"]))

    def test_auth_and_server_errors_stop_the_run_without_leaking_the_key(self) -> None:
        for status in (401, 403, 500):
            with self.subTest(status=status):
                api = FakeApi(
                    default=http_error(
                        status,
                        {"success": False, "error": {"message": f"Refused {KEY}"}},
                    )
                    if status == 500
                    else http_error(
                        status, {"success": False, "error": {"message": "Bad key."}}
                    )
                )
                portfolio = make_portfolio(
                    [
                        holding("a", "stock", "Apple", "AAPL"),
                        holding("b", "stock", "Microsoft", "MSFT"),
                    ]
                )
                _, out_dir, _ = self.run_output(portfolio, api)
                self.assertEqual(len(api.requests), 1)
                rows = self.rows(out_dir)
                self.assertEqual(rows["a"]["status"], "error")
                self.assertIn(f"HTTP {status}", rows["a"]["message"])
                self.assertEqual(rows["b"]["status"], "stopped")
                combined = self.html(out_dir) + json.dumps(rows)
                self.assertNotIn(KEY, combined)

    def test_http_error_without_readable_body_gets_a_plain_message(self) -> None:
        api = FakeApi(default=http_error(502))
        portfolio = make_portfolio([holding("a", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, api)
        self.assertIn("HTTP 502", self.rows(out_dir)["a"]["message"])

    def test_transport_and_payload_failures_are_sanitized(self) -> None:
        failures = (
            URLError(KEY),
            TimeoutError(KEY),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                api = FakeApi(default=failure)
                portfolio = make_portfolio([holding("a", "stock", "Apple", "AAPL")])
                _, out_dir, _ = self.run_output(portfolio, api)
                row = self.rows(out_dir)["a"]
                self.assertEqual(row["status"], "error")
                self.assertNotIn(KEY, json.dumps(row))
        for body in ([], {"success": True, "data": "x"}, {"success": False}):
            with self.subTest(body=body):
                api = FakeApi(default=body)
                portfolio = make_portfolio([holding("a", "stock", "Apple", "AAPL")])
                _, out_dir, _ = self.run_output(portfolio, api)
                self.assertEqual(self.rows(out_dir)["a"]["status"], "error")

    # --- output -------------------------------------------------------

    def test_result_shape_and_artifacts(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        payload, out_dir, _ = self.run_output(portfolio, FakeApi(stock_api()))
        self.assertEqual(payload["plugin"], "assetfeed-attention")
        kinds = {a["type"]: Path(a["path"]) for a in payload["artifacts"]}
        self.assertEqual(kinds["html_dashboard"], out_dir / "assetfeed-attention.html")
        self.assertEqual(kinds["json"], out_dir / "assetfeed-attention.json")
        for path in kinds.values():
            self.assertTrue(path.is_file())
        report = json.loads(kinds["json"].read_text("utf-8"))
        self.assertEqual(report["window_days"], 7)
        self.assertEqual(report["source"], DOCS_URL)
        self.assertIn("UTC", report["note"])

    def test_page_says_daily_utc_and_never_claims_real_time(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        _, out_dir, _ = self.run_output(portfolio, FakeApi(stock_api()))
        page = self.html(out_dir)
        self.assertIn("UTC", page)
        self.assertIn(DOCS_URL, page)
        self.assertIsNone(re.search(r"real[- ]?time|\blive\b", page, re.I))

    def test_page_escapes_holding_labels(self) -> None:
        portfolio = make_portfolio(
            [holding("h1", "fund", "<script>alert(1)</script>")]
        )
        _, out_dir, _ = self.run_output(portfolio)
        page = self.html(out_dir)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_rows_that_were_not_requested_do_not_claim_no_data(self) -> None:
        holdings = [holding("fund", "fund", "Some Fund")] + [
            holding(f"s{i}", "stock", f"Stock {i}", f"T{i}") for i in range(3)
        ]
        api = FakeApi(default=chart("stock", "x", "X", "mentions", [1] * 7))
        _, out_dir, _ = self.run_output(
            make_portfolio(holdings, {"max_assets": 1}), api
        )
        rows = self.rows(out_dir)
        self.assertEqual(rows["s1"]["status"], "limit")
        page = self.html(out_dir)
        for label in ("Some Fund", "Stock 1", "Stock 2"):
            row = re.search(rf"<tr><td>{label}</td>.*?</tr>", page).group(0)
            self.assertNotIn("no data", row, label)

    def test_same_responses_give_identical_results(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        first, first_dir, _ = self.run_output(portfolio, FakeApi(stock_api()))
        rows_first = self.rows(first_dir)
        second, second_dir, _ = self.run_output(portfolio, FakeApi(stock_api()))
        self.assertEqual(first, second)
        self.assertEqual(rows_first, self.rows(second_dir))

    def test_portfolio_and_snapshot_files_are_not_modified(self) -> None:
        portfolio = make_portfolio([holding("h1", "stock", "Apple", "AAPL")])
        self.run_output(portfolio, FakeApi(stock_api()))
        self.assertEqual(
            json.loads((self.root / "portfolio.json").read_text("utf-8")), portfolio
        )
        self.assertEqual((self.root / "snapshots.jsonl").read_text("utf-8"), "")

    def test_refuses_to_overwrite_the_portfolio_file(self) -> None:
        portfolio = make_portfolio([holding("h1", "fund", "Fund")])
        portfolio_path = self.root / "assetfeed-attention.json"
        portfolio_path.write_text(json.dumps(portfolio), encoding="utf-8")
        snapshots_path = self.root / "snapshots.jsonl"
        snapshots_path.write_text("", encoding="utf-8")
        request = OutputRequest(
            portfolio_path=str(portfolio_path),
            snapshots_path=str(snapshots_path),
            output_dir=str(self.root),
            options={},
        )
        with patch.object(_module, "urlopen") as urlopen:
            with self.assertRaises(AssetfeedError):
                _plugin.output(PluginContext(run_id="t", plugin_name="x"), request)
        urlopen.assert_not_called()
        self.assertEqual(
            json.loads(portfolio_path.read_text("utf-8")), portfolio
        )


class DocumentationTests(unittest.TestCase):
    def test_readme_points_to_docs_and_avoids_forbidden_claims(self) -> None:
        text = (_PLUGIN_DIR / "README.md").read_text("utf-8")
        self.assertIn(DOCS_URL, text)
        self.assertIn("ASSETFEED_API_KEY", text)
        self.assertIsNone(re.search(r"real[- ]?time|\blive\b", text, re.I))


if __name__ == "__main__":
    unittest.main()
