# assetfeed-attention

Pluggy `output` plugin that adds an attention column next to each holding: how
much people discussed the asset over the last 7 days, and the latest AssetFeed
sentiment index. Data comes from the AssetFeed market data API
(<https://assetfeed.com/market-data/api>).

It is optional and off by default. Nothing changes unless you select it with
`--plugin assetfeed-attention` and provide your own AssetFeed API key. Core
contains no AssetFeed code, and the plugin never writes to the portfolio or
snapshot files: the result is a separate report next to them.

## Run

From the repository root:

```bash
export ASSETFEED_API_KEY="your-own-key"
uv run rikdom viz --plugin assetfeed-attention --plugins-dir plugins \
  --portfolio data-sample/portfolio.json \
  --snapshots data-sample/snapshots.jsonl \
  --out out/assetfeed-attention.html
```

The plugin writes two files to the folder of `--out`. If `--out` has another
name, `viz` also copies the page there:

- `assetfeed-attention.html`: a table with one row per holding.
- `assetfeed-attention.json`: the same rows as data, for scripts.

`--snapshots` is required by the command, but this plugin does not read it.

## Authentication

Set `ASSETFEED_API_KEY` in the environment. The plugin sends it only as the
`X-Api-Token` header, never in a URL, and does not forward it on a redirect. Do
not put the key in `portfolio.json`, fixtures or any file you commit.

Without a key the plugin stops with a message before it reads anything or
makes a request, and writes no files.

## Which holdings are matched

| Holding | AssetFeed class | Identifier |
| --- | --- | --- |
| `asset_type_id` `stock` | `stock` | `identifiers.ticker`, upper-cased |
| `asset_type_id` `etf` | `etf` | `identifiers.ticker`, upper-cased |
| `asset_type_id` `cryptocurrency` | `crypto` | `identifiers.ticker` as written |

Every other holding (funds, REITs, cash, bonds, and holdings without a ticker)
is listed as "Not matched to an AssetFeed asset". No request is made for it and
it is not an error. The same asset held in several accounts is requested once.

AssetFeed does not cover every ticker. If it has no data for an asset, the row
shows the message AssetFeed returned and the run continues.

To match a holding another way, or to leave one out, add settings under
`extensions.rikdom_assetfeed` in `portfolio.json`. Settings contain no secrets:

```json
{
  "extensions": {
    "rikdom_assetfeed": {
      "max_assets": 10,
      "holdings": {
        "h-crypto-btc": {"class": "crypto", "identifier": "BTC"},
        "h-gold": {"class": "commodity", "identifier": "gold"},
        "h-petr4": {"skip": true}
      }
    }
  }
}
```

`class` is one of `crypto`, `stock`, `etf`, `forex` or `commodity`. The
identifier is whatever AssetFeed uses for the asset (see the API reference
linked below). Unknown setting names are rejected so a typo does not silently
change what is requested.

## Requests and limits

Each matched asset needs two requests: one for mentions and one for the
sentiment index. By default a run looks up at most 10 assets, in portfolio
order. Raise or lower this with `max_assets`. Holdings past the limit stay in
the report as "not requested", and a warning says how many.

The number of requests your key allows depends on your AssetFeed account.
Details are on <https://assetfeed.com/market-data/api>. If AssetFeed refuses a
request because of a quota, a key problem or a server error, the run stops,
the message is shown as returned, and the remaining holdings are marked as not
requested. Results already collected are kept in the report.

## Result meaning

- The data is daily, for UTC days. Mentions are the sum over the days returned
  for the last 7 days; the row shows the first and last day and how many days
  had a value.
- The index is the latest day that has a value, shown with its date. It runs
  from 0 (very bearish) to 100 (very bullish).
- A missing value is shown as "no data". It is never turned into zero. A zero
  mention count means AssetFeed reported zero.
- The figures describe how much an asset is discussed. They are not a forecast,
  and they do not change holdings, quantities or valuations.

This plugin asks for the last 7 days. AssetFeed keeps history of up to 365 days
depending on the plan; see the API page for what your key can read.

## Verification

Contract fixtures are offline and need no key. Transport and result handling
are tested at the HTTP boundary with mocks.

```bash
uv run rikdom plugins list --plugins-dir plugins
uv run python -m unittest tests.test_plugin_contracts -v
uv run python -m unittest tests.test_assetfeed_attention -v
```

## Provider reference

- [AssetFeed market data API](https://assetfeed.com/market-data/api)
