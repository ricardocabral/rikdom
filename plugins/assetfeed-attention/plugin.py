"""AssetFeed attention: a connector that fetches evidence and an offline report.

Provider data stays outside Rikdom's portfolio model.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from rikdom.plugin_engine.errors import PluginEngineError
from rikdom.plugin_engine.hookspecs import hookimpl
from rikdom.storage import load_json

PLUGIN_NAME = "assetfeed-attention"
ENDPOINT = "https://api.assetfeed.com/api/v2/get_chart_data"
DOCS_URL = "https://assetfeed.com/market-data/api"
KEY_ENVIRONMENT = "ASSETFEED_API_KEY"
EXTENSION = "rikdom_assetfeed"
WINDOW_DAYS = 7
DEFAULT_MAX_ASSETS = 10
OPERATION = "attention"
KINDS = ("mentions", "index")
# The provider publishes late, so the newest day is often two days old. A series
# whose newest day is older than this is treated as stale.
STALE_AFTER_DAYS = 9
MAX_BODY_BYTES = 1_000_000
HTML_NAME = "assetfeed-attention.html"
JSON_NAME = "assetfeed-attention.json"

_CLASSES = ("crypto", "stock", "etf", "forex", "commodity")
_IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,64}")
_ENTRY_KEYS = {"class", "identifier"}
_SETTING_KEYS = {"evidence", "max_assets", "holdings"}
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# A refusal about one asset; any other failure says the whole run will not work.
_ASSET_STATUSES = (400, 404, 422)

_NOTE = (
    "Values are daily, for UTC days, and arrive with a delay, so the newest day "
    "is usually not today or yesterday. Mentions are summed over the days shown. "
    "The sentiment index runs from 0 (very bearish) to 100 (very bullish) and is "
    "calculated once a day. This shows how much an asset is discussed; it is not "
    "a forecast or investment advice."
)


class AssetfeedError(PluginEngineError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        fatal: bool = True,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.fatal = fatal


def _api_key() -> str:
    key = os.environ.get(KEY_ENVIRONMENT, "").strip()
    if not key:
        raise AssetfeedError(
            f"Set {KEY_ENVIRONMENT} to your AssetFeed API key to use this plugin; "
            f"no request was made. See {DOCS_URL}"
        )
    if "\r" in key or "\n" in key:
        raise AssetfeedError(f"{KEY_ENVIRONMENT} contains invalid header characters")
    return key


def _entry(holding_id: str, entry: object) -> tuple[str, str]:
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise AssetfeedError(
            f"Setting for holding {holding_id!r} must be an object with class and identifier"
        )
    asset_class, identifier = entry["class"], entry["identifier"]
    if asset_class not in _CLASSES:
        raise AssetfeedError(
            f"class for holding {holding_id!r} must be one of: {', '.join(_CLASSES)}"
        )
    if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier.strip()):
        raise AssetfeedError(
            f"identifier for holding {holding_id!r} must be a short ticker, slug or pair"
        )
    return asset_class, identifier.strip()


def _settings(portfolio: dict) -> tuple[int, dict, str | None]:
    extensions = portfolio.get("extensions")
    block = extensions.get(EXTENSION) if isinstance(extensions, dict) else None
    if block is None:
        block = {}
    if not isinstance(block, dict) or not set(block) <= _SETTING_KEYS:
        raise AssetfeedError(
            f"extensions.{EXTENSION} accepts only: {', '.join(sorted(_SETTING_KEYS))}"
        )
    limit = block.get("max_assets", DEFAULT_MAX_ASSETS)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise AssetfeedError("max_assets must be a whole number of at least 1")
    holdings = block.get("holdings", {})
    if not isinstance(holdings, dict):
        raise AssetfeedError("holdings must be an object keyed by holding id")
    evidence = block.get("evidence")
    if evidence is not None and (not isinstance(evidence, str) or not evidence.strip()):
        raise AssetfeedError("evidence must be the path of a saved connector result")
    return limit, {str(hid): _entry(str(hid), item) for hid, item in holdings.items()}, evidence


def _holdings(portfolio: dict) -> list[dict]:
    return [h for h in portfolio.get("holdings", []) if isinstance(h, dict)]


def _plain(text: object, key: str, limit: int = 300) -> str:
    return " ".join(str(text).split()).replace(key, "[hidden]")[:limit]


def _http_failure(error: HTTPError, key: str) -> AssetfeedError:
    status = error.code
    try:
        body = json.loads(error.read(65536))
    except (OSError, ValueError, UnicodeError):
        body = None
    finally:
        error.close()
    details = body.get("error") if isinstance(body, dict) else None
    details = details if isinstance(details, dict) else {}
    message = details.get("message")
    text = (
        _plain(message, key)
        if isinstance(message, str) and message.strip()
        else "AssetFeed request failed"
    )
    if isinstance(details.get("resets_at"), str):
        text += f" Resets at {_plain(details['resets_at'], key, 40)}."
    return AssetfeedError(
        f"HTTP {status}: {text}",
        status_code=status,
        fatal=status not in _ASSET_STATUSES,
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The endpoint is fixed; a redirect would leave the expected origin.
        raise AssetfeedError("AssetFeed redirect refused")


def _open(request: Request):
    return build_opener(_NoRedirect).open(request, timeout=10)


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _chart(key: str, asset_class: str, identifier: str, kind: str) -> dict:
    query = urlencode(
        {"class": asset_class, "identifier": identifier, "kind": kind, "days": WINDOW_DAYS}
    )
    request = Request(
        f"{ENDPOINT}?{query}",
        headers={"Accept": "application/json", "User-Agent": f"rikdom-{PLUGIN_NAME}/0.1.0"},
    )
    request.add_unredirected_header("X-Api-Token", key)
    try:
        with _open(request) as response:
            body = response.read(MAX_BODY_BYTES + 1)
        if len(body) > MAX_BODY_BYTES:
            raise AssetfeedError("AssetFeed response is too large")
        payload = json.loads(body)
    except HTTPError as error:
        raise _http_failure(error, key) from None
    except (URLError, OSError, ValueError, UnicodeError):
        raise AssetfeedError(
            "AssetFeed request failed; check connectivity and try again"
        ) from None
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise AssetfeedError("AssetFeed reported an error for this request")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("series"), list):
        raise AssetfeedError("AssetFeed returned an invalid response")
    asset = data.get("asset")
    if (
        not isinstance(asset, dict)
        or asset.get("class") != asset_class
        or str(asset.get("identifier")).casefold() != identifier.casefold()
        or data.get("kind") != kind
    ):
        raise AssetfeedError(
            "AssetFeed answered for a different asset or series than requested",
            fatal=False,
        )
    return data


def _observations(series: object, kind: str, reference: date) -> list[tuple[str, int | float]]:
    """Return the dated values of one daily series, or reject the whole series.

    A null value is a missing day. Anything else that is off means the total or
    the latest value could be wrong, so nothing is taken from the series.
    """
    if not isinstance(series, list):
        raise AssetfeedError("the series is not a list", fatal=False)
    seen: set[date] = set()
    found = []
    for point in series:
        text = point.get("date") if isinstance(point, dict) else None
        if not isinstance(text, str) or not _ISO_DAY.fullmatch(text):
            raise AssetfeedError("the series has an invalid date", fatal=False)
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise AssetfeedError("the series has an invalid date", fatal=False) from None
        if day in seen:
            raise AssetfeedError(f"the series repeats {text}", fatal=False)
        if day > reference:
            raise AssetfeedError(f"the series has a future date, {text}", fatal=False)
        seen.add(day)
        value = point.get("value")
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AssetfeedError(f"the value for {text} is not a number", fatal=False)
        valid = math.isfinite(value) and value >= 0
        if kind == "mentions":
            valid = valid and float(value).is_integer()
        else:
            valid = valid and value <= 100
        if not valid:
            raise AssetfeedError(f"the value for {text} is out of range", fatal=False)
        found.append((day, value))
    if not found:
        return []
    found.sort()
    newest = found[-1][0]
    if newest < reference - timedelta(days=STALE_AFTER_DAYS):
        raise AssetfeedError(f"the newest day, {newest}, is stale", fatal=False)
    if found[0][0] < newest - timedelta(days=WINDOW_DAYS - 1):
        raise AssetfeedError(
            f"the series covers more than the requested {WINDOW_DAYS} days", fatal=False
        )
    return [(day.isoformat(), value) for day, value in found]


def _metric(series: list, gap: str | None) -> dict:
    return {"series": series, "gap": gap}


def _fetch(assets: list[tuple[str, str]], limit: int, key: str) -> dict:
    """Request both series of each asset; one gap never discards the other series."""
    today = _today()
    results, warnings = [], []
    stopped: str | None = None
    sent = usable = 0
    for position, (asset_class, identifier) in enumerate(assets):
        item = {"class": asset_class, "identifier": identifier, "name": None}
        for kind in KINDS:
            if position >= limit:
                item[kind] = _metric([], f"not requested: limit of {limit} assets per run")
            elif stopped:
                item[kind] = _metric([], "not requested: the run stopped after an error")
            else:
                sent += 1
                try:
                    data = _chart(key, asset_class, identifier, kind)
                    values = _observations(data["series"], kind, today)
                except AssetfeedError as error:
                    if error.fatal:
                        stopped = str(error)
                        warnings.append(f"AssetFeed run stopped. {error}")
                    item[kind] = _metric([], str(error))
                    continue
                name = data["asset"].get("name")
                if isinstance(name, str):
                    item["name"] = name
                usable += bool(values)
                item[kind] = _metric(
                    [{"date": day, "value": value} for day, value in values],
                    None if values else "no values for this period",
                )
        results.append(item)
    if not usable:
        reason = stopped or results[0]["mentions"]["gap"]
        raise AssetfeedError(f"No usable AssetFeed observations. {reason}")
    if len(assets) > limit:
        warnings.append(
            f"{len(assets) - limit} asset(s) were not requested because the limit of {limit} "
            f"assets per run was reached; raise max_assets in extensions.{EXTENSION}."
        )
    gaps = sum(1 for item in results for kind in KINDS if item[kind]["gap"])
    if gaps:
        warnings.append(f"{gaps} series are missing; see the gap field of each asset.")
    return {
        "status": "degraded" if gaps else "ok",
        "window_days": WINDOW_DAYS,
        "requests_sent": sent,
        "assets": results,
        "warnings": warnings,
    }


def _load_evidence(path: Path) -> tuple[str, dict, dict]:
    """Read a saved connector result and check every series again."""
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise AssetfeedError(
            f"Cannot read saved evidence {path}; run the {OPERATION} connector operation first"
        ) from None
    try:
        if (
            document["plugin"]["name"] != PLUGIN_NAME
            or document["operation"] != OPERATION
        ):
            raise ValueError
        retrieved_at = document["retrievedAt"]
        reference = datetime.fromisoformat(retrieved_at).astimezone(timezone.utc).date()
        data = document["data"]
        assets = {}
        for item in data["assets"]:
            metrics = {}
            for kind in KINDS:
                gap = item[kind]["gap"]
                try:
                    values = _observations(item[kind]["series"], kind, reference)
                except AssetfeedError as error:
                    values, gap = [], str(error)
                metrics[kind] = (values, gap)
            assets[(item["class"], item["identifier"])] = (item.get("name"), metrics)
        warnings = [str(text) for text in data["warnings"]]
    except (KeyError, TypeError, ValueError, AttributeError):
        raise AssetfeedError(f"{path} is not a saved {PLUGIN_NAME} result") from None
    return retrieved_at, assets, {"status": data.get("status"), "warnings": warnings}


def _row(holding: dict, asset: tuple[str, str] | None, saved: dict) -> dict:
    row = {
        "holding_id": str(holding.get("id")),
        "label": str(holding.get("label", holding.get("id"))),
        "class": asset[0] if asset else None,
        "identifier": asset[1] if asset else None,
        "status": "not_mapped",
        "asset_name": None,
        "mentions_total": None,
        "mentions_days": 0,
        "period_start": None,
        "period_end": None,
        "index_value": None,
        "index_date": None,
        "message": "No AssetFeed asset is set for this holding.",
    }
    if asset is None:
        return row
    if asset not in saved:
        row["status"] = "not_fetched"
        row["message"] = "Not in the saved evidence; run the connector again."
        return row
    name, metrics = saved[asset]
    counted, rated = metrics["mentions"][0], metrics["index"][0]
    gaps = [f"{kind}: {metrics[kind][1]}" for kind in KINDS if metrics[kind][1]]
    row.update(
        status="ok" if counted and rated else "partial" if counted or rated else "no_data",
        asset_name=name if isinstance(name, str) else None,
        message="; ".join(gaps) or None,
    )
    if counted:
        row.update(
            mentions_total=int(sum(value for _, value in counted)),
            mentions_days=len(counted),
            period_start=counted[0][0],
            period_end=counted[-1][0],
        )
    if rated:
        row.update(index_date=rated[-1][0], index_value=rated[-1][1])
    return row


def _same_file(first: Path, second: Path) -> bool:
    if first.resolve() == second.resolve():
        return True
    try:
        return first.samefile(second)
    except OSError:
        return False


def _protect(inputs: list, targets: list) -> None:
    for target in targets:
        if any(_same_file(Path(target), Path(source)) for source in inputs):
            raise AssetfeedError(f"The report would overwrite an input file: {target}")


def _number(value: float | int) -> str:
    return f"{int(value):,}" if float(value).is_integer() else f"{value:,.2f}"


def _cells(row: dict) -> tuple[str, str, str]:
    if row["status"] in ("not_mapped", "not_fetched"):
        # Nothing was received for this row, so there is nothing to call missing.
        return "&ndash;", "&ndash;", escape(row["message"] or "")
    if row["mentions_total"] is None:
        mentions = "no data"
    else:
        mentions = (
            f"{_number(row['mentions_total'])}<br><small>{escape(row['period_start'])} to "
            f"{escape(row['period_end'])} ({row['mentions_days']} days with data)</small>"
        )
    if row["index_value"] is None:
        index = "no data"
    else:
        index = f"{_number(row['index_value'])}<br><small>{escape(row['index_date'])}</small>"
    return mentions, index, escape(row["message"] or "")


def _page(rows: list[dict], retrieved_at: str, warnings: list[str]) -> str:
    body = []
    for row in rows:
        mentions, index, note = _cells(row)
        asset = (
            f"{escape(row['asset_name'] or row['identifier'])}"
            f"<br><small>{escape(row['class'])}: {escape(row['identifier'])}</small>"
            if row["class"]
            else ""
        )
        body.append(
            f"<tr><td>{escape(row['label'])}</td><td>{asset}</td>"
            f"<td>{mentions}</td><td>{index}</td><td>{note}</td></tr>"
        )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        "<title>AssetFeed attention</title><style>"
        "body{font:15px system-ui,sans-serif;margin:2rem;color:#1d2433}"
        "table{border-collapse:collapse;width:100%}"
        "th,td{border-bottom:1px solid #d8dde6;padding:.5rem;text-align:left;vertical-align:top}"
        "small{color:#5b6475}</style></head><body>"
        "<h1>AssetFeed attention</h1>"
        f"<p>{escape(_NOTE)}</p>"
        + "".join(f"<p><strong>Warning:</strong> {escape(text)}</p>" for text in warnings) +
        "<table><thead><tr><th>Holding</th><th>AssetFeed asset</th>"
        f"<th>Mentions, up to {WINDOW_DAYS} days (UTC)</th><th>Sentiment index, latest day</th>"
        f"<th>Note</th></tr></thead><tbody>{''.join(body)}</tbody></table>"
        f'<p><small>Source: <a href="{DOCS_URL}">{DOCS_URL}</a>. '
        f"Data retrieved {escape(retrieved_at)}.</small></p></body></html>\n"
    )


class Plugin:
    @hookimpl
    def connector_describe(self, ctx):
        return {
            "contractVersion": "1.0",
            "readOnly": True,
            "provider": "AssetFeed",
            "transport": "REST",
            "auth": {"environment": KEY_ENVIRONMENT, "scheme": "X-Api-Token"},
            "operations": {
                OPERATION: {"parameters": ["portfolio"], "requiredParameters": ["portfolio"]}
            },
        }

    @hookimpl
    def connector_query(self, ctx, operation, params):
        if operation != OPERATION or set(params) != {"portfolio"}:
            raise AssetfeedError(f"Use operation {OPERATION} with one parameter, portfolio")
        if not isinstance(params["portfolio"], str) or not params["portfolio"].strip():
            raise AssetfeedError("portfolio must be a path")
        key = _api_key()
        portfolio = load_json(params["portfolio"])
        limit, mapping, _ = _settings(portfolio)
        assets = list(dict.fromkeys(
            mapping[str(h.get("id"))] for h in _holdings(portfolio) if str(h.get("id")) in mapping
        ))
        if not assets:
            raise AssetfeedError(
                f"No holding is mapped in extensions.{EXTENSION}.holdings; no request was made"
            )
        return _fetch(assets, limit, key)

    @hookimpl
    def output(self, ctx, request):
        portfolio = load_json(request.portfolio_path)
        _, mapping, evidence = _settings(portfolio)
        if evidence is None:
            raise AssetfeedError(f"Set extensions.{EXTENSION}.evidence to the saved connector result")
        evidence_path = Path(request.portfolio_path).resolve().parent / evidence
        out_dir = Path(request.output_dir)
        html_path, json_path = out_dir / HTML_NAME, out_dir / JSON_NAME
        inputs = [request.portfolio_path, request.snapshots_path, evidence_path]
        inputs.extend(request.options.get("source_inputs", []))
        dashboard = request.options.get("dashboard_path")
        _protect(inputs, [html_path, json_path, *([dashboard] if dashboard else [])])
        if dashboard and _same_file(Path(dashboard), json_path):
            raise AssetfeedError("--out must not be the JSON report")

        retrieved_at, saved, evidence_state = _load_evidence(evidence_path)
        rows = [_row(h, mapping.get(str(h.get("id"))), saved) for h in _holdings(portfolio)]
        if not any(row["status"] in ("ok", "partial") for row in rows):
            raise AssetfeedError("The saved evidence has no usable observations for these holdings")
        warnings = list(evidence_state["warnings"])
        incomplete = sum(row["status"] in ("partial", "no_data", "not_fetched") for row in rows)
        if incomplete:
            warnings.append(f"{incomplete} holding(s) have incomplete AssetFeed data.")
        status = "degraded" if incomplete or evidence_state["status"] != "ok" else "ok"

        report = {
            "status": status,
            "retrieved_at": retrieved_at,
            "window_days": WINDOW_DAYS,
            "source": DOCS_URL,
            "note": _NOTE,
            "holdings": rows,
            "warnings": warnings,
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        html_path.write_text(_page(rows, retrieved_at, warnings), encoding="utf-8")
        if status != "ok":
            # viz does not print plugin warnings, so say it here.
            print(f"AssetFeed report is degraded. {' '.join(warnings)}", file=sys.stderr)
        summary: dict[str, int | str] = {"holdings": len(rows), "status": status}
        for row in rows:
            summary[row["status"]] = summary.get(row["status"], 0) + 1
        return {
            "plugin": PLUGIN_NAME,
            "artifacts": [
                {"type": "html_dashboard", "path": str(html_path)},
                {"type": "json", "path": str(json_path)},
            ],
            "summary": summary,
            "warnings": warnings,
        }
