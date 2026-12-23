# assetfeed-attention

Shows, next to each holding you map, how much people discussed the asset and the
latest AssetFeed sentiment index. Data comes from the AssetFeed market data API
(<https://assetfeed.com/market-data/api>).

It works in two steps:

1. The `attention` connector operation (`external/connector`) makes the requests
   and prints the evidence as JSON.
2. The `output` hook renders that saved file. It needs no key and no network.

It is optional. It never writes to portfolio or snapshot files.

## Try it offline

The fixtures hold synthetic evidence, so the report runs without a key:

```bash
uv run rikdom viz --plugin assetfeed-attention --plugins-dir plugins \
  --portfolio plugins/assetfeed-attention/fixtures/report/portfolio.json \
  --snapshots plugins/assetfeed-attention/fixtures/report/snapshots.jsonl \
  --out out/assetfeed-attention.html
```

## Map your holdings

Add this to `portfolio.json`. It contains no secrets.

```json
{
  "extensions": {
    "rikdom_assetfeed": {
      "evidence": "assetfeed-evidence.json",
      "max_assets": 10,
      "holdings": {
        "h-apple": {"class": "stock", "identifier": "AAPL"},
        "h-btc": {"class": "crypto", "identifier": "bitcoin"}
      }
    }
  }
}
```

`evidence` is the saved connector result, relative to the portfolio folder.

Only mapped holdings are looked up. Nothing is guessed from a ticker, because the
same ticker can belong to different listings. `class` is `crypto`, `stock`,
`etf`, `forex` or `commodity`. `identifier` is what AssetFeed uses: a coin or
commodity slug (`bitcoin`, `gold`), a stock or ETF ticker (`AAPL`), or a forex
pair (`EUR-USD`). Check that a ticker refers to your listing before mapping it.

## Fetch and render

```bash
export ASSETFEED_API_KEY="your-own-key"
uv run rikdom connector query --plugin assetfeed-attention --plugins-dir plugins \
  --operation attention --params '{"portfolio":"data/portfolio.json"}' \
  > data/assetfeed-evidence.new.json \
  && mv data/assetfeed-evidence.new.json data/assetfeed-evidence.json

uv run rikdom viz --plugin assetfeed-attention --plugins-dir plugins \
  --portfolio data/portfolio.json --snapshots data/snapshots.jsonl \
  --out out/assetfeed-attention.html
```

Writing to a temporary name first keeps your last good evidence when a fetch
fails. `viz` writes `assetfeed-attention.html` and `assetfeed-attention.json` to
the folder of `--out`, and copies the page to `--out`. It refuses an `--out` that
is the portfolio, snapshots, FX history, evidence file or JSON report.
`--snapshots` is required by the command, but this plugin does not read it.

The key is sent only as the `X-Api-Token` header to
`https://api.assetfeed.com`. Redirects are refused and responses are limited to
1 MB.

## Requests and failures

Each mapped asset needs two requests, one for mentions and one for the sentiment
index. A run looks up at most `max_assets` assets (10 by default).

- If one of the two series is unavailable, the other is kept and the gap is
  recorded.
- A rejected key, quota refusal, server or network error stops the run. If
  nothing usable arrived before it, the command fails and prints no evidence.
  Otherwise the evidence has `"status": "degraded"`, and `viz` says so in the
  terminal, the HTML and the JSON.

## What the numbers mean

- Each request asks for 7 days. The data is daily, by UTC day, and arrives with
  a delay: the newest day is often the day before yesterday. The report shows the
  dates that actually arrived.
- Mentions are the sum over the days that have a value. The row shows the first
  and last day and the number of days.
- The index is the latest day that has a value, from 0 (very bearish) to 100
  (very bullish).
- A missing value is shown as "no data", never as zero.
- A series with a repeated, invalid or future date, with days spread over more
  than 7, or with a newest day more than 9 days old is rejected as a whole.

The figures describe how much an asset is discussed. They are not a forecast and
do not change holdings, quantities or valuations.

## Verification

Fixtures and tests are offline and use mocked responses.

```bash
uv run rikdom plugins list --plugins-dir plugins
uv run python -m unittest tests.test_plugin_contracts -v
uv run python -m unittest tests.test_assetfeed_attention -v
```

## Provider reference

- [AssetFeed market data API](https://assetfeed.com/market-data/api)
