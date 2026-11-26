# Cambridge Day Restaurant Roundup

Crawls the [Food + Drink category](https://www.cambridgeday.com/category/arts-and-culture/food/)
of cambridgeday.com going back 3 years, uses Claude to pull out every restaurant/cafe/bar/bakery
named in each article, looks up a street address for each one via Google Places, and writes it
all into a Google Sheet (Restaurant | Address | Excerpt | Article link | Date). When an article
names several restaurants, each gets its own row but they all share that article's link.

Re-running the script later only processes articles it hasn't seen before (tracked in
`cambridgeday_state.json`) and appends new rows to the same Google Sheet.

## 1. Install dependencies

```bash
cd "Cambridge Day Restaurants"
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

## 2. Get an Anthropic API key

Create one at [console.anthropic.com](https://console.anthropic.com/), then:

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
```

## 3. Get a Google Maps/Places API key

1. In [Google Cloud Console](https://console.cloud.google.com/), create or pick a project.
2. Enable the **Places API**.
3. Create an API key (Credentials -> Create Credentials -> API key). Restrict it to the
   Places API if you want.

```bash
export GOOGLE_MAPS_API_KEY="AIza..."
```

(If you skip this, pass `--skip-places` and addresses will only be filled in when the
article text itself states one.)

## 4. Set up Google Sheets OAuth (so the script can write to a Sheet in your Drive)

1. In the same (or another) Google Cloud project, enable the **Google Sheets API**.
2. Go to "OAuth consent screen", set it to "External" (or "Internal" for a Workspace
   account), add yourself as a test user, and fill in the minimal required fields.
   Make sure you click **Save** after adding the test user -- it's easy to add the
   email and navigate away without it taking effect.
3. Go to "Credentials" -> "Create Credentials" -> "OAuth client ID" -> Application type
   **Desktop app**.
4. Download the JSON and save it as `client_secret.json` in this folder (or point to it
   with `--client-secrets /path/to/file.json`).

The first time you run the script it will open a browser window asking you to sign in
and approve access; after that it caches a `token.json` here so you won't be prompted
again.

## 5. Run it

```bash
python3 cambridgeday_restaurants.py
```

Useful flags:

- `--dry-run` — crawl, extract and resolve addresses, but skip Google entirely; writes
  the results to `cambridgeday_state.dry-run.json` so you can sanity-check quality
  before spending a real Google Sheets write.
- `--limit 5` — only process the first 5 new articles (good for a quick test).
- `--years-back 1` — change the lookback window (default 3 years).
- `-v` — verbose logging.
- `--fill-missing-addresses` — don't crawl or call Claude at all; just look up (via
  Google Places) and fill in the Address column for rows already in the sheet that
  don't have one yet (e.g. if an earlier run used `--skip-places`). Requires
  `GOOGLE_MAPS_API_KEY` to be set and a sheet to already exist in
  `cambridgeday_state.json`:

  ```bash
  python3 cambridgeday_restaurants.py --fill-missing-addresses
  ```

- `--add-coordinates` — don't crawl or call Claude either; geocode the Address column
  into new Latitude/Longitude columns (added at the end of the header row the first
  time you run this) for any row that has an address but no coordinates yet. Same
  `GOOGLE_MAPS_API_KEY` requirement as above:

  ```bash
  python3 cambridgeday_restaurants.py --add-coordinates
  ```

  Both of these flags can be passed together in one run.

- `--add-cuisine` — don't crawl again, but does call Claude: re-reads each row's
  source article (not just the stored excerpt, for better accuracy on incidental
  mentions) and fills in a Cuisine column (added if missing) for rows that don't
  have one yet. Rows from the same article are grouped into a single Claude call.
  Requires `ANTHROPIC_API_KEY`:

  ```bash
  python3 cambridgeday_restaurants.py --add-cuisine
  ```

On first success the script prints the Google Sheet's URL and remembers its ID in
`cambridgeday_state.json`, so later runs append rows to that same sheet instead of
creating a new one.

## Troubleshooting

- **Switched from an earlier Docs-based version of this script?** Delete `token.json`
  before your next run. It caches whatever scopes you approved last time, and the
  Sheets version requests a different scope (`spreadsheets` instead of
  `documents`/`drive.file`) -- the cached token won't cover it, and you'll get a
  permissions error instead of a fresh consent prompt. (Likewise re-run the consent
  flow if Google ever shows an "access_denied" / "Error 403" page -- that means your
  account wasn't actually saved as a test user on the OAuth consent screen; add it,
  click Save, then retry the same authorization URL the script printed.)

- **`anthropic.APIConnectionError` / `TypeError: Decompressor.decompress() got an
  unexpected keyword argument 'output_buffer_limit'`** — this means `python3` resolved
  to an Anaconda (or other) environment that already has an old `zstandard` package
  installed (conda uses it internally), which conflicts with the newer `httpx2` library
  the `anthropic` package depends on. Fix: use the virtualenv from step 1
  (`source venv/bin/activate` or run `venv/bin/python3 cambridgeday_restaurants.py`
  directly) instead of whatever `python3` your shell finds by default — a fresh venv
  won't have `zstandard` installed at all, which avoids the conflict entirely.

## Notes / limitations

- Restaurant identification is done by Claude reading each article's text — it will
  pick up restaurants mentioned only in passing (previous occupants of a space, a
  competitor named for comparison, etc.), not just the main subject of a review.
- Addresses come from the article text when it's stated there (Cambridge Day's reviews
  often end with a little "name / address / price" card), otherwise from a Google
  Places text search biased toward Cambridge/Somerville, MA. A handful of rows may
  still end up with a blank address if Places can't find a confident match.
- The script is polite about load on cambridgeday.com (identifies itself via a custom
  User-Agent, small delay between requests) — don't drop `--sleep` to 0 for a full
  3-year crawl.
