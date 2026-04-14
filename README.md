# ev_charging_prices

Python script to track EV charging prices (daily or more often) and keep
historical snapshots for major networks:

- Tesla Supercharger (`Tesla`)
- Electrify America (`Electrify America`)
- EVgo (`eVgo Network`)

The tracker uses the NREL Alternative Fuel Stations API and stores snapshots in
SQLite.

## Requirements

- Python 3.10+ (tested with 3.12)
- Internet access to:
  - `https://developer.nrel.gov` (or `https://developer.nlr.gov`)

No third-party Python packages are required.

## Quick start

Collect the latest snapshot:

```bash
python3 ev_price_tracker.py collect
```

By default this uses `DEMO_KEY`. For higher limits/reliability, set your own API key:

```bash
export NREL_API_KEY="your_key_here"
python3 ev_price_tracker.py collect
```

Show the latest saved summary:

```bash
python3 ev_price_tracker.py latest
```

Show historical daily stats for one network:

```bash
python3 ev_price_tracker.py history --network Tesla --days 30
```

Export history to CSV:

```bash
python3 ev_price_tracker.py history --network Tesla --days 90 --csv-out tesla_history.csv
```

## How history works

Each `collect` run stores a new snapshot in `ev_prices.db`:

- snapshot metadata (`snapshots` table)
- per-station pricing text plus parsed numeric hints (`station_prices` table)

Run `collect` once a day (or more often) to build history.

## Daily automation (cron example)

Run every day at 6:00 AM:

```cron
0 6 * * * cd /workspace && /usr/bin/python3 /workspace/ev_price_tracker.py collect >> /workspace/ev_price_tracker.log 2>&1
```

## Notes and limitations

- Pricing coverage depends on what networks publish into NREL station metadata.
- Some stations have rich `ev_pricing` text (for example many Tesla sites), while
  others may be blank.
- Parsed numeric prices (`min/avg/max`) are best-effort extractions from text and
  should be treated as indicative rather than billing-grade.
