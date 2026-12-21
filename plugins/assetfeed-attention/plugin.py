"""AssetFeed attention report. Provider data stays outside Rikdom's portfolio model."""

from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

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
HTML_NAME = "assetfeed-attention.html"
JSON_NAME = "assetfeed-attention.json"

_CLASSES = ("crypto", "stock", "etf", "forex", "commodity")
_CLASS_BY_ASSET_TYPE = {"stock": "stock", "etf": "etf", "cryptocurrency": "crypto"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,64}")
_ENTRY_KEYS = {"class", "identifier", "skip"}
_SETTING_KEYS = {"max_assets", "holdings"}
# A refusal about one asset; any other failure says the whole run will not work.
_ASSET_STATUSES = (400, 404, 422)

_NOTE = (
    "Values are daily, for UTC days. Mentions are summed over the days shown. "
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


def _entry(holding_id: str, entry: object) -> dict:
    if not isinstance(entry, dict) or not set(entry) <= _ENTRY_KEYS:
        raise AssetfeedError(
            f"Setting for holding {holding_id!r} must be an object with "
            "class and identifier, or skip"
        )
    if "skip" in entry:
        if entry["skip"] is not True:
            raise AssetfeedError(f"skip for holding {holding_id!r} must be true")
        return {"skip": True}
    asset_class, identifier = entry.get("class"), entry.get("identifier")
    if asset_class not in _CLASSES:
        raise AssetfeedError(
            f"class for holding {holding_id!r} must be one of: {', '.join(_CLASSES)}"
        )
    if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier.strip()):
        raise AssetfeedError(
            f"identifier for holding {holding_id!r} must be a short ticker, slug or pair"
        )
    return {"class": asset_class, "identifier": identifier.strip()}


def _settings(portfolio: dict) -> tuple[int, dict]:
    extensions = portfolio.get("extensions")
    block = extensions.get(EXTENSION) if isinstance(extensions, dict) else None
    if block is None:
        return DEFAULT_MAX_ASSETS, {}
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
    return limit, {str(hid): _entry(str(hid), item) for hid, item in holdings.items()}


def _asset(holding: dict, mapping: dict) -> tuple[str, str] | None:
    chosen = mapping.get(str(holding.get("id")))
    if chosen is not None:
        if chosen.get("skip"):
            return None
        return chosen["class"], chosen["identifier"]
    asset_class = _CLASS_BY_ASSET_TYPE.get(holding.get("asset_type_id"))
    identifiers = holding.get("identifiers")
    ticker = identifiers.get("ticker") if isinstance(identifiers, dict) else None
    if asset_class is None or not isinstance(ticker, str):
        return None
    ticker = ticker.strip()
    if not _IDENTIFIER.fullmatch(ticker):
        return None
    return asset_class, ticker.upper() if asset_class != "crypto" else ticker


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


class _Client:
    """Sends the chart requests and counts them."""

    def __init__(self, key: str):
        self.key = key
        self.sent = 0

    def chart(self, asset_class: str, identifier: str, kind: str) -> dict:
        self.sent += 1
        return _chart(self.key, asset_class, identifier, kind)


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
        with urlopen(request, timeout=10) as response:  # nosec B310: fixed HTTPS provider endpoint
            payload = json.loads(response.read())
    except HTTPError as error:
        raise _http_failure(error, key) from None
    except (URLError, OSError, ValueError, UnicodeError):
        raise AssetfeedError(
            "AssetFeed request failed; check connectivity and try again"
        ) from None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise AssetfeedError("AssetFeed reported an error for this request")
    if not isinstance(data, dict) or not isinstance(data.get("series"), list):
        raise AssetfeedError("AssetFeed returned an invalid response")
    return data


def _points(data: dict) -> list[tuple[str, float | int]]:
    found = []
    for point in data["series"]:
        if not isinstance(point, dict) or not isinstance(point.get("date"), str):
            continue
        value = point.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if isinstance(value, float) and not math.isfinite(value):
            continue
        found.append((point["date"], value))
    return sorted(found, key=lambda item: item[0])


def _asset_name(*datas: dict) -> str | None:
    for data in datas:
        asset = data.get("asset")
        if isinstance(asset, dict) and isinstance(asset.get("name"), str):
            return asset["name"]
    return None


def _look_up(client: _Client, asset_class: str, identifier: str) -> dict:
    mentions = client.chart(asset_class, identifier, "mentions")
    index = client.chart(asset_class, identifier, "index")
    counted, rated = _points(mentions), _points(index)
    result = {
        "status": "ok" if counted or rated else "no_data",
        "asset_name": _asset_name(mentions, index),
        "mentions_total": sum(value for _, value in counted) if counted else None,
        "mentions_days": len(counted),
        "period_start": counted[0][0] if counted else None,
        "period_end": counted[-1][0] if counted else None,
        "index_value": rated[-1][1] if rated else None,
        "index_date": rated[-1][0] if rated else None,
        "message": None,
    }
    if not counted and not rated:
        result["message"] = "AssetFeed has no values for this period."
    return result


def _blank(status: str, message: str | None) -> dict:
    return {
        "status": status,
        "asset_name": None,
        "mentions_total": None,
        "mentions_days": 0,
        "period_start": None,
        "period_end": None,
        "index_value": None,
        "index_date": None,
        "message": message,
    }


def _collect(
    holdings: list[dict], mapping: dict, limit: int, client: _Client
) -> tuple[list[dict], list[str]]:
    assets: dict[tuple[str, str], dict] = {}
    warnings: list[str] = []
    stopped = False
    left_out = 0
    for holding in holdings:
        asset = _asset(holding, mapping)
        if asset is None or asset in assets:
            continue
        if len(assets) >= limit:
            assets[asset] = _blank(
                "limit",
                f"Not requested: the limit of {limit} assets per run was reached.",
            )
            left_out += 1
        elif stopped:
            assets[asset] = _blank("stopped", "Not requested: the run stopped after an error.")
        else:
            try:
                assets[asset] = _look_up(client, *asset)
            except AssetfeedError as error:
                if error.fatal:
                    stopped = True
                    warnings.append(f"AssetFeed run stopped. {error}")
                    assets[asset] = _blank("error", str(error))
                else:
                    assets[asset] = _blank("no_data", str(error))
    if left_out:
        warnings.append(
            f"{left_out} asset(s) were not requested because the limit of {limit} assets "
            f"per run was reached; raise max_assets in extensions.{EXTENSION} to include them."
        )
    rows = []
    for holding in holdings:
        asset = _asset(holding, mapping)
        found = assets.get(asset) if asset else None
        row = {
            "holding_id": str(holding.get("id")),
            "label": str(holding.get("label", holding.get("id"))),
            "class": asset[0] if asset else None,
            "identifier": asset[1] if asset else None,
            **(found or _blank("not_covered", "Not matched to an AssetFeed asset.")),
        }
        rows.append(row)
    return rows, warnings


def _number(value: float | int) -> str:
    return f"{int(value):,}" if float(value).is_integer() else f"{value:,.2f}"


def _cells(row: dict) -> tuple[str, str, str]:
    if row["status"] not in ("ok", "no_data"):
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


def _page(rows: list[dict], generated_at: str) -> str:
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
        f"<h1>AssetFeed attention, last {WINDOW_DAYS} days</h1>"
        f"<p>{escape(_NOTE)}</p>"
        "<table><thead><tr><th>Holding</th><th>AssetFeed asset</th>"
        f"<th>Mentions, {WINDOW_DAYS} days (UTC)</th><th>Sentiment index, latest day</th>"
        f"<th>Note</th></tr></thead><tbody>{''.join(body)}</tbody></table>"
        f'<p><small>Source: <a href="{DOCS_URL}">{DOCS_URL}</a>. '
        f"Generated {escape(generated_at)}.</small></p></body></html>\n"
    )


class Plugin:
    @hookimpl
    def output(self, ctx, request):
        key = _api_key()
        portfolio = load_json(request.portfolio_path)
        holdings = [h for h in portfolio.get("holdings", []) if isinstance(h, dict)]
        limit, mapping = _settings(portfolio)
        out_dir = Path(request.output_dir)
        html_path, json_path = out_dir / HTML_NAME, out_dir / JSON_NAME
        protected = {Path(request.portfolio_path).resolve(), Path(request.snapshots_path).resolve()}
        if {html_path.resolve(), json_path.resolve()} & protected:
            raise AssetfeedError("The report would overwrite the portfolio or snapshots file")

        client = _Client(key)
        rows, warnings = _collect(holdings, mapping, limit, client)
        generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        report = {
            "generated_at": generated_at,
            "window_days": WINDOW_DAYS,
            "max_assets": limit,
            "source": DOCS_URL,
            "note": _NOTE,
            "holdings": rows,
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        html_path.write_text(_page(rows, generated_at), encoding="utf-8")
        summary: dict[str, int] = {"holdings": len(rows), "requests_sent": client.sent}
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
