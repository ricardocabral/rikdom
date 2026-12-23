from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from rikdom.cli import main
from rikdom.plugin_engine.contracts import OutputRequest, PluginContext
from rikdom.plugin_engine.manifest import load_manifest
from rikdom.plugin_engine.runtime import load_plugin_instance

_ROOT = Path(__file__).resolve().parents[1]
_PLUGINS = _ROOT / "plugins"
_PLUGIN_DIR = _PLUGINS / "assetfeed-attention"
_plugin = load_plugin_instance(_PLUGIN_DIR, load_manifest(_PLUGIN_DIR))
_module = sys.modules[type(_plugin).__module__]
AssetfeedError = _module.AssetfeedError

KEY = "test-secret-key"
DOCS_URL = "https://assetfeed.com/market-data/api"
TRANSPORT = "urllib.request.OpenerDirector.open"
CTX = PluginContext(run_id="test", plugin_name="assetfeed-attention")
TODAY = datetime.now(timezone.utc).date()


def day(age):
    return (TODAY - timedelta(days=age)).isoformat()


# What a key with a 7-day window gets: seven days ending the day before yesterday.
DAYS = [day(age) for age in range(8, 1, -1)]
AAPL = {"class": "stock", "identifier": "AAPL"}
BITCOIN = {"class": "crypto", "identifier": "bitcoin"}


def holding(holding_id, label="Example", asset_type_id="stock"):
    return {
        "id": holding_id,
        "asset_type_id": asset_type_id,
        "label": label,
        "market_value": {"amount": 100, "currency": "USD"},
        "as_of": "2026-12-20T00:00:00Z",
    }


def make_portfolio(mapping, extra=(), **settings):
    return {
        "holdings": [holding(hid) for hid in mapping] + list(extra),
        "extensions": {
            "rikdom_assetfeed": {"evidence": "evidence.json", "holdings": mapping, **settings}
        },
    }


def series(values, days=None):
    return [{"date": d, "value": v} for d, v in zip(days or DAYS, values)]


def chart(asset, kind, points, name="Example Asset"):
    return {
        "success": True,
        "data": {
            "asset": {**asset, "name": name},
            "kind": kind,
            "unit": "mentions per day" if kind == "mentions" else "index",
            "days": 7,
            "series": points,
        },
        "meta": None,
    }


def answers(asset=AAPL, mentions=None, index=None, name="Apple"):
    key = (asset["class"], asset["identifier"])
    return {
        (*key, "mentions"): chart(asset, "mentions", mentions or series([10] * 7), name),
        (*key, "index"): chart(asset, "index", index or series(range(50, 57)), name),
    }


def http_error(status, message=None):
    body = {"success": False, "error": {"message": message}} if message else None
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    return HTTPError(_module.ENDPOINT, status, "failed", {}, io.BytesIO(raw))


class FakeApi:
    """Stands in for the HTTP boundary; keyed by (class, identifier, kind)."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.requests = []

    def __call__(self, request, data=None, timeout=None):
        self.requests.append(request)
        query = {k: v[0] for k, v in parse_qs(urlsplit(request.full_url).query).items()}
        outcome = self.responses[(query["class"], query["identifier"], query["kind"])]
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, bytes):
            return io.BytesIO(outcome)
        return io.BytesIO(json.dumps(outcome).encode("utf-8"))

    def queries(self):
        return [
            {k: v[0] for k, v in parse_qs(urlsplit(r.full_url).query).items()}
            for r in self.requests
        ]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict("os.environ", {"ASSETFEED_API_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.portfolio = self.root / "portfolio.json"
        self.snapshots = self.root / "snapshots.jsonl"
        self.evidence = self.root / "evidence.json"
        self.out = self.root / "out"
        self.snapshots.write_text("", encoding="utf-8")

    def write_portfolio(self, portfolio):
        self.portfolio.write_text(json.dumps(portfolio), encoding="utf-8")

    def fetch(self, portfolio, responses):
        self.write_portfolio(portfolio)
        api = FakeApi(responses)
        with patch(TRANSPORT, side_effect=api):
            data = _plugin.connector_query(CTX, "attention", {"portfolio": str(self.portfolio)})
        return data, api

    def save(self, data, retrieved_at=None):
        self.evidence.write_text(
            json.dumps(
                {
                    "plugin": {"name": "assetfeed-attention"},
                    "operation": "attention",
                    "retrievedAt": retrieved_at or datetime.now(timezone.utc).isoformat(),
                    "data": data,
                }
            ),
            encoding="utf-8",
        )

    def render(self, **options):
        request = OutputRequest(str(self.portfolio), str(self.snapshots), str(self.out), options)
        errors = io.StringIO()
        with patch(TRANSPORT, side_effect=AssertionError("render must be offline")):
            with redirect_stderr(errors):
                payload = _plugin.output(CTX, request)
        return payload, errors.getvalue()

    def report(self):
        return json.loads((self.out / "assetfeed-attention.json").read_text("utf-8"))

    def html(self):
        return (self.out / "assetfeed-attention.html").read_text("utf-8")


class ConnectorTests(Base):
    def test_describe_needs_no_key_or_network(self) -> None:
        with patch.dict("os.environ", {"ASSETFEED_API_KEY": ""}), patch(TRANSPORT) as transport:
            described = _plugin.connector_describe(CTX)
        transport.assert_not_called()
        self.assertTrue(described["readOnly"])
        self.assertEqual(list(described["operations"]), ["attention"])

    def test_without_key_or_with_broken_key_makes_no_request(self) -> None:
        self.write_portfolio(make_portfolio({"h1": AAPL}))
        for key in ("", "  ", "a\nb"):
            with patch.dict("os.environ", {"ASSETFEED_API_KEY": key}), patch(TRANSPORT) as transport:
                with self.assertRaisesRegex(AssetfeedError, "ASSETFEED_API_KEY"):
                    _plugin.connector_query(CTX, "attention", {"portfolio": str(self.portfolio)})
            transport.assert_not_called()

    def test_two_requests_per_asset_for_seven_days_with_token_header(self) -> None:
        data, api = self.fetch(make_portfolio({"h1": AAPL, "h2": AAPL}), answers())
        self.assertEqual(
            api.queries(),
            [{**AAPL, "kind": kind, "days": "7"} for kind in ("mentions", "index")],
        )
        for request in api.requests:
            self.assertEqual(request.get_header("X-api-token"), KEY)
            self.assertNotIn(KEY, request.full_url)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["assets"][0]["mentions"]["series"], series([10] * 7))
        self.assertNotIn(KEY, json.dumps(data))

    def test_tickers_are_never_guessed(self) -> None:
        unmapped = {**holding("h9"), "identifiers": {"ticker": "MSFT"}}
        data, api = self.fetch(make_portfolio({"h1": AAPL}, [unmapped]), answers())
        self.assertEqual(len(api.requests), 2)
        self.write_portfolio({"holdings": [unmapped]})
        with patch(TRANSPORT) as transport:
            with self.assertRaisesRegex(AssetfeedError, "No holding is mapped"):
                _plugin.connector_query(CTX, "attention", {"portfolio": str(self.portfolio)})
        transport.assert_not_called()

    def test_invalid_settings_and_parameters_fail_before_any_request(self) -> None:
        bad = [
            make_portfolio({"h1": {"class": "bond", "identifier": "X"}}),
            make_portfolio({"h1": {"class": "stock", "identifier": "a b"}}),
            make_portfolio({"h1": {"class": "stock"}}),
            make_portfolio({"h1": AAPL}, max_assets=0),
            make_portfolio({"h1": AAPL}, max_asset=3),
        ]
        for portfolio in bad:
            self.write_portfolio(portfolio)
            with patch(TRANSPORT) as transport, self.assertRaises(AssetfeedError):
                _plugin.connector_query(CTX, "attention", {"portfolio": str(self.portfolio)})
            transport.assert_not_called()
        for operation, params in (("other", {}), ("attention", {}), ("attention", {"portfolio": 1})):
            with self.assertRaises(AssetfeedError):
                _plugin.connector_query(CTX, operation, params)

    def test_unavailable_sentiment_keeps_the_mentions(self) -> None:
        responses = answers()
        responses[("stock", "AAPL", "index")] = http_error(422, "No sentiment index.")
        data, _ = self.fetch(make_portfolio({"h1": AAPL}), responses)
        self.assertEqual(data["status"], "degraded")
        self.assertEqual(len(data["assets"][0]["mentions"]["series"]), 7)
        self.assertEqual(data["assets"][0]["index"]["gap"], "HTTP 422: No sentiment index.")
        self.save(data)
        _, errors = self.render()
        row = self.report()["holdings"][0]
        self.assertEqual((row["status"], row["mentions_total"]), ("partial", 70))
        self.assertIsNone(row["index_value"])
        self.assertIn("No sentiment index.", self.html())
        self.assertIn("degraded", errors)

    def test_answer_for_another_asset_or_series_is_rejected(self) -> None:
        for wrong in (
            chart({"class": "stock", "identifier": "MSFT"}, "index", series([1] * 7)),
            chart({"class": "etf", "identifier": "AAPL"}, "index", series([1] * 7)),
            chart(AAPL, "mentions", series([1] * 7)),
        ):
            responses = {**answers(), ("stock", "AAPL", "index"): wrong}
            data, _ = self.fetch(make_portfolio({"h1": AAPL}), responses)
            self.assertEqual(data["assets"][0]["index"]["series"], [])
            self.assertIn("different asset or series", data["assets"][0]["index"]["gap"])

    def test_bad_daily_observations_reject_the_series(self) -> None:
        cases = {
            "repeats": series([1, 1], [day(3), day(3)]),
            "more than the requested": series([1, 1], [day(20), day(2)]),
            "stale": series([1], [day(30)]),
            "invalid date": series([1], ["2026-13-45"]),
            "future date": series([1], [day(-1)]),
            "out of range": series([-4]),
            "not a number": series(["12"]),
        }
        for reason, points in cases.items():
            responses = answers(mentions=points)
            data, _ = self.fetch(make_portfolio({"h1": AAPL}), responses)
            metric = data["assets"][0]["mentions"]
            self.assertEqual(metric["series"], [], reason)
            self.assertIn(reason, metric["gap"])

    def test_null_is_a_missing_day_and_late_data_is_accepted(self) -> None:
        points = series([5, None, 0, None, 3], [day(age) for age in (9, 8, 7, 6, 5)])
        data, _ = self.fetch(make_portfolio({"h1": AAPL}), answers(mentions=points))
        self.save(data)
        self.render()
        row = self.report()["holdings"][0]
        self.assertEqual((row["mentions_total"], row["mentions_days"]), (8, 3))
        self.assertEqual((row["period_start"], row["period_end"]), (day(9), day(5)))

    def test_rejected_key_on_first_request_fails_without_evidence(self) -> None:
        self.write_portfolio(make_portfolio({"h1": AAPL, "h2": BITCOIN}))
        api = FakeApi({("stock", "AAPL", "mentions"): http_error(401, f"Bad key {KEY}")})
        with patch(TRANSPORT, side_effect=api), self.assertRaises(AssetfeedError) as raised:
            _plugin.connector_query(CTX, "attention", {"portfolio": str(self.portfolio)})
        self.assertEqual(len(api.requests), 1)
        self.assertIn("No usable AssetFeed observations. HTTP 401", str(raised.exception))
        self.assertNotIn(KEY, str(raised.exception))

    def test_later_fatal_error_gives_degraded_evidence_and_stops(self) -> None:
        responses = {**answers(), ("crypto", "bitcoin", "mentions"): http_error(429, "Slow down.")}
        data, api = self.fetch(make_portfolio({"h1": AAPL, "h2": BITCOIN}), responses)
        self.assertEqual(len(api.requests), 3)
        self.assertEqual(data["status"], "degraded")
        self.assertIn("run stopped", data["warnings"][0])
        self.save(data)
        payload, errors = self.render()
        self.assertEqual(payload["summary"]["status"], "degraded")
        self.assertEqual(self.report()["status"], "degraded")
        self.assertIn("run stopped", self.html())
        self.assertIn("run stopped", errors)

    def test_no_value_at_all_fails(self) -> None:
        self.write_portfolio(make_portfolio({"h1": AAPL}))
        api = FakeApi(answers(mentions=series([None] * 7), index=series([None] * 7)))
        with patch(TRANSPORT, side_effect=api), self.assertRaisesRegex(AssetfeedError, "No usable"):
            _plugin.connector_query(CTX, "attention", {"portfolio": str(self.portfolio)})

    def test_limit_is_reported(self) -> None:
        data, api = self.fetch(
            make_portfolio({"h1": AAPL, "h2": BITCOIN}, max_assets=1), answers()
        )
        self.assertEqual(len(api.requests), 2)
        self.assertEqual(data["status"], "degraded")
        self.assertIn("max_assets", data["warnings"][0])

    def test_oversized_and_broken_responses_are_sanitized(self) -> None:
        self.write_portfolio(make_portfolio({"h1": AAPL}))
        for outcome, message in (
            (b"x" * (_module.MAX_BODY_BYTES + 1), "too large"),
            (b"<html>", "request failed"),
            (URLError(f"refused {KEY}"), "request failed"),
            ({"success": False}, "reported an error"),
            ({"success": True, "data": {}}, "invalid response"),
        ):
            api = FakeApi({("stock", "AAPL", "mentions"): outcome})
            with patch(TRANSPORT, side_effect=api), self.assertRaisesRegex(AssetfeedError, message) as e:
                _plugin.connector_query(CTX, "attention", {"portfolio": str(self.portfolio)})
            self.assertNotIn(KEY, str(e.exception))

    def test_redirects_are_refused(self) -> None:
        with self.assertRaisesRegex(AssetfeedError, "redirect"):
            _module._NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com")


class OutputTests(Base):
    def setUp(self) -> None:
        super().setUp()
        data, _ = self.fetch(make_portfolio({"h1": AAPL}), answers())
        self.data = data
        self.save(data)

    def test_renders_offline_without_a_key(self) -> None:
        with patch.dict("os.environ", {"ASSETFEED_API_KEY": ""}):
            payload, errors = self.render()
        row = self.report()["holdings"][0]
        self.assertEqual((row["mentions_total"], row["mentions_days"]), (70, 7))
        self.assertEqual((row["index_value"], row["index_date"]), (56, day(2)))
        self.assertEqual(row["period_end"], day(2))
        self.assertEqual(payload["summary"], {"holdings": 1, "status": "ok", "ok": 1})
        self.assertEqual(errors, "")
        self.assertNotRegex(self.html(), r"(?i)real[- ]?time|\blive\b")

    def test_unmapped_and_unfetched_holdings_are_listed(self) -> None:
        self.write_portfolio(
            make_portfolio({"h1": AAPL, "h2": BITCOIN}, [holding("h3", "<b>Fund</b>")])
        )
        self.render()
        statuses = [row["status"] for row in self.report()["holdings"]]
        self.assertEqual(statuses, ["ok", "not_fetched", "not_mapped"])
        self.assertIn("&lt;b&gt;Fund&lt;/b&gt;", self.html())

    def test_saved_evidence_is_validated_again(self) -> None:
        self.data["assets"][0]["mentions"]["series"].append({"date": day(2), "value": 99})
        self.save(self.data)
        self.render()
        row = self.report()["holdings"][0]
        self.assertIsNone(row["mentions_total"])
        self.assertIn("repeats", row["message"])

    def test_unusable_evidence_keeps_the_previous_report(self) -> None:
        self.render()
        before = self.html()
        for content in ("", "{}", "not json"):
            self.evidence.write_text(content, encoding="utf-8")
            with self.assertRaises(AssetfeedError):
                self.render()
        self.save({"status": "ok", "assets": [], "warnings": []})
        with self.assertRaisesRegex(AssetfeedError, "no usable observations"):
            self.render()
        self.assertEqual(self.html(), before)

    def test_refuses_targets_that_are_inputs(self) -> None:
        fx = self.root / "fx_rates.jsonl"
        fx.write_text("", encoding="utf-8")
        for target in (self.portfolio, self.snapshots, self.evidence, fx,
                       self.out / "assetfeed-attention.json"):
            with self.assertRaises(AssetfeedError):
                self.render(dashboard_path=str(target), source_inputs=[str(fx)])
            self.assertFalse(self.out.exists())


class CliTests(Base):
    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def query(self, responses):
        with patch(TRANSPORT, side_effect=FakeApi(responses)):
            return self.cli(
                "connector", "query", "--plugin", "assetfeed-attention",
                "--plugins-dir", str(_PLUGINS), "--operation", "attention",
                "--params", json.dumps({"portfolio": str(self.portfolio)}),
            )

    def viz(self, out, *extra):
        return self.cli(
            "viz", "--plugin", "assetfeed-attention", "--plugins-dir", str(_PLUGINS),
            "--portfolio", str(self.portfolio), "--snapshots", str(self.snapshots),
            "--out", str(out), *extra,
        )

    def test_fetch_then_render(self) -> None:
        self.write_portfolio(make_portfolio({"h1": AAPL}))
        code, stdout, _ = self.query(answers())
        self.assertEqual(code, 0)
        self.evidence.write_text(stdout, encoding="utf-8")
        target = self.out / "page.html"
        code, _, err = self.viz(target)
        self.assertEqual(code, 0, err)
        self.assertIn("Apple", target.read_text("utf-8"))

    def test_failed_fetch_exits_with_an_error_and_prints_no_evidence(self) -> None:
        self.write_portfolio(make_portfolio({"h1": AAPL}))
        code, stdout, err = self.query({("stock", "AAPL", "mentions"): http_error(401)})
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("HTTP 401", err)

    def test_out_cannot_replace_an_input_or_the_json_report(self) -> None:
        data, _ = self.fetch(make_portfolio({"h1": AAPL}), answers())
        self.save(data)
        for target in (self.portfolio, self.snapshots, self.evidence,
                       self.out / "assetfeed-attention.json"):
            before = target.read_bytes() if target.exists() else None
            code, _, err = self.viz(target)
            self.assertEqual(code, 1, str(target))
            self.assertIn("Visualize failed", err)
            self.assertEqual(target.read_bytes() if target.exists() else None, before)
            self.assertFalse(self.out.exists())


class DocumentationTests(unittest.TestCase):
    def test_readme_points_to_docs_and_avoids_forbidden_claims(self) -> None:
        text = (_PLUGIN_DIR / "README.md").read_text("utf-8")
        self.assertIn(DOCS_URL, text)
        self.assertIn("ASSETFEED_API_KEY", text)
        self.assertIsNone(re.search(r"real[- ]?time|\blive\b|\bplans?\b|credit|\bpric", text, re.I))


if __name__ == "__main__":
    unittest.main()
