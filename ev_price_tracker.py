#!/usr/bin/env python3
"""Track EV charging prices daily and keep local history.

Data source:
  NREL Alternative Fuel Stations API
  https://developer.nrel.gov/docs/transportation/alt-fuel-stations-v1/

The script stores snapshots in SQLite and can report latest and historical
pricing for major charging networks.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Iterable, Sequence

DEFAULT_DB_PATH = "ev_prices.db"
DEFAULT_COUNTRY = "US"
DEFAULT_NETWORKS = ("Tesla", "Electrify America", "eVgo Network")
DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_USER_AGENT = "ev-price-tracker/1.0"
API_HOSTS = ("https://developer.nlr.gov", "https://developer.nrel.gov")


@dataclass
class ParsedPrice:
    """Normalized view of an ev_pricing text blob."""

    raw_text: str
    is_free: bool
    currency: str | None
    unit: str | None
    price_min: float | None
    price_max: float | None


class NrelClient:
    """Small API client with endpoint fallback for NREL/NLR migration."""

    def __init__(self, api_key: str, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> None:
        self.api_key = api_key
        self.timeout = timeout

    def fetch_stations(
        self,
        country: str,
        networks: Sequence[str],
        status: str = "E",
    ) -> dict:
        params = {
            "api_key": self.api_key,
            "fuel_type": "ELEC",
            "country": country,
            "status": status,
            "ev_network": ",".join(networks),
            "limit": "all",
        }
        return self._request_json("/api/alt-fuel-stations/v1.json", params)

    def _request_json(self, path: str, params: dict) -> dict:
        query = urllib.parse.urlencode(params)
        last_error: Exception | None = None

        for host in API_HOSTS:
            url = f"{host}{path}?{query}"
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as response:
                    payload = response.read().decode("utf-8")
                    return json.loads(payload)
            except urllib.error.HTTPError as exc:
                # 4xx means request itself is invalid; do not retry another host.
                if 400 <= exc.code < 500:
                    body = exc.read().decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"API request failed ({exc.code}) for {url}\n{body}"
                    ) from exc
                last_error = exc
            except Exception as exc:  # pragma: no cover - fallback path
                last_error = exc

        raise RuntimeError(f"Unable to fetch API response: {last_error}")


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collected_at TEXT NOT NULL,
            source TEXT NOT NULL,
            country TEXT NOT NULL,
            request_networks TEXT NOT NULL,
            total_stations INTEGER NOT NULL,
            stations_with_pricing INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS station_prices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id INTEGER NOT NULL,
            station_id INTEGER NOT NULL,
            network TEXT NOT NULL,
            station_name TEXT NOT NULL,
            city TEXT,
            state TEXT,
            ev_pricing TEXT,
            is_free INTEGER NOT NULL DEFAULT 0,
            currency TEXT,
            price_unit TEXT,
            price_min REAL,
            price_max REAL,
            FOREIGN KEY(snapshot_id) REFERENCES snapshots(id),
            UNIQUE(snapshot_id, station_id)
        );

        CREATE INDEX IF NOT EXISTS idx_station_prices_snapshot
            ON station_prices(snapshot_id);
        CREATE INDEX IF NOT EXISTS idx_station_prices_network
            ON station_prices(network);
        CREATE INDEX IF NOT EXISTS idx_snapshots_collected_at
            ON snapshots(collected_at);
        """
    )


def parse_price(raw_value: str | None) -> ParsedPrice:
    text = (raw_value or "").strip()
    lower = text.lower()

    if not text:
        return ParsedPrice(raw_text=text, is_free=False, currency=None, unit=None, price_min=None, price_max=None)

    if "free" in lower:
        return ParsedPrice(raw_text=text, is_free=True, currency="USD", unit="session", price_min=0.0, price_max=0.0)

    currency = "CAD" if "c$" in lower or "cad" in lower else "USD"
    unit = detect_unit(lower)

    # Examples handled:
    # - "$0.59 per kWh"
    # - "$0.31-$0.48/kWh + $0.99 session fee"
    # - "$0.36/min"
    money_values = [float(v) for v in re.findall(r"(?:c\$|\$)\s*(\d+(?:\.\d+)?)", text, flags=re.IGNORECASE)]
    if money_values:
        return ParsedPrice(
            raw_text=text,
            is_free=False,
            currency=currency,
            unit=unit,
            price_min=min(money_values),
            price_max=max(money_values),
        )

    # Fallback if currency symbol omitted (less common).
    fallback = re.findall(
        r"(\d+(?:\.\d+)?)\s*(?:/|per\s+)(kwh|kw-hr|minute|min|hour|hr|session)",
        lower,
    )
    if fallback:
        numeric_values = [float(v[0]) for v in fallback]
        if unit is None:
            unit = detect_unit(" ".join(v[1] for v in fallback))
        return ParsedPrice(
            raw_text=text,
            is_free=False,
            currency=currency,
            unit=unit,
            price_min=min(numeric_values),
            price_max=max(numeric_values),
        )

    return ParsedPrice(raw_text=text, is_free=False, currency=currency, unit=unit, price_min=None, price_max=None)


def detect_unit(lower_text: str) -> str | None:
    if "kwh" in lower_text or "kw-hr" in lower_text:
        return "kWh"
    if "/min" in lower_text or "per minute" in lower_text or "minute" in lower_text:
        return "minute"
    if "/hr" in lower_text or "per hour" in lower_text or " hour" in lower_text:
        return "hour"
    if "session" in lower_text:
        return "session"
    return None


def to_station_rows(stations: Iterable[dict]) -> list[tuple]:
    rows: list[tuple] = []
    for station in stations:
        parsed = parse_price(station.get("ev_pricing"))
        rows.append(
            (
                int(station.get("id")),
                station.get("ev_network") or "Unknown",
                station.get("station_name") or "Unknown",
                station.get("city"),
                station.get("state"),
                parsed.raw_text if parsed.raw_text else None,
                1 if parsed.is_free else 0,
                parsed.currency,
                parsed.unit,
                parsed.price_min,
                parsed.price_max,
            )
        )
    return rows


def save_snapshot(
    conn: sqlite3.Connection,
    *,
    collected_at: str,
    source: str,
    country: str,
    networks: Sequence[str],
    station_rows: Sequence[tuple],
) -> int:
    stations_with_pricing = sum(1 for row in station_rows if row[5])
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO snapshots (
            collected_at, source, country, request_networks,
            total_stations, stations_with_pricing
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            collected_at,
            source,
            country,
            ",".join(networks),
            len(station_rows),
            stations_with_pricing,
        ),
    )
    snapshot_id = int(cur.lastrowid)

    cur.executemany(
        """
        INSERT INTO station_prices (
            snapshot_id, station_id, network, station_name, city, state, ev_pricing,
            is_free, currency, price_unit, price_min, price_max
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [(snapshot_id, *row) for row in station_rows],
    )
    conn.commit()
    return snapshot_id


def format_float(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:.3f}".rstrip("0").rstrip(".")


def print_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, val in enumerate(row):
            widths[idx] = max(widths[idx], len(str(val)))

    def render(values: Sequence[object]) -> str:
        return " | ".join(str(v).ljust(widths[i]) for i, v in enumerate(values))

    divider = "-+-".join("-" * w for w in widths)
    print(render(headers))
    print(divider)
    for row in rows:
        print(render(row))


def get_latest_snapshot_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT id FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
    return int(row[0]) if row else None


def latest_summary_rows(conn: sqlite3.Connection, snapshot_id: int) -> list[tuple]:
    return conn.execute(
        """
        SELECT
            network,
            COUNT(*) AS total_stations,
            SUM(CASE WHEN ev_pricing IS NOT NULL THEN 1 ELSE 0 END) AS with_pricing,
            SUM(CASE WHEN is_free = 1 THEN 1 ELSE 0 END) AS free_entries,
            SUM(CASE WHEN price_min IS NOT NULL THEN 1 ELSE 0 END) AS numeric_entries,
            MIN(price_min) AS min_price,
            AVG(price_min) AS avg_price,
            MAX(price_max) AS max_price
        FROM station_prices
        WHERE snapshot_id = ?
        GROUP BY network
        ORDER BY network
        """,
        (snapshot_id,),
    ).fetchall()


def history_rows(conn: sqlite3.Connection, network: str, days: int) -> list[tuple]:
    return conn.execute(
        """
        SELECT
            DATE(s.collected_at) AS snapshot_date,
            COUNT(*) AS stations,
            SUM(CASE WHEN sp.ev_pricing IS NOT NULL THEN 1 ELSE 0 END) AS with_pricing,
            SUM(CASE WHEN sp.price_min IS NOT NULL THEN 1 ELSE 0 END) AS numeric_entries,
            MIN(sp.price_min) AS min_price,
            AVG(sp.price_min) AS avg_price,
            MAX(sp.price_max) AS max_price
        FROM station_prices sp
        JOIN snapshots s ON s.id = sp.snapshot_id
        WHERE
            sp.network = ?
            AND DATE(s.collected_at) >= DATE('now', ?)
        GROUP BY DATE(s.collected_at)
        ORDER BY DATE(s.collected_at) DESC
        """,
        (network, f"-{days} day"),
    ).fetchall()


def write_history_csv(path: str, rows: Sequence[tuple]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "snapshot_date",
                "stations",
                "with_pricing",
                "numeric_entries",
                "min_price",
                "avg_price",
                "max_price",
            ]
        )
        for row in rows:
            writer.writerow(row)


def cmd_collect(args: argparse.Namespace) -> int:
    client = NrelClient(api_key=args.api_key, timeout=args.timeout)
    payload = client.fetch_stations(country=args.country, networks=args.networks, status=args.status)
    stations = payload.get("fuel_stations", [])
    station_rows = to_station_rows(stations)
    collected_at = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")

    conn = sqlite3.connect(args.db)
    init_db(conn)
    snapshot_id = save_snapshot(
        conn,
        collected_at=collected_at,
        source="NREL AFDC API",
        country=args.country,
        networks=args.networks,
        station_rows=station_rows,
    )

    print(f"Saved snapshot {snapshot_id} at {collected_at}")
    print(f"Total stations fetched: {len(station_rows)}")
    with_pricing = sum(1 for r in station_rows if r[5])
    print(f"Stations with pricing text: {with_pricing}")
    print()

    summary = latest_summary_rows(conn, snapshot_id)
    rows = [
        (
            network,
            total,
            with_price,
            free_entries,
            numeric,
            format_float(min_price),
            format_float(avg_price),
            format_float(max_price),
        )
        for (
            network,
            total,
            with_price,
            free_entries,
            numeric,
            min_price,
            avg_price,
            max_price,
        ) in summary
    ]
    print_table(
        (
            "network",
            "stations",
            "pricing_text",
            "free_entries",
            "numeric_prices",
            "min_price",
            "avg_price",
            "max_price",
        ),
        rows,
    )
    return 0


def cmd_latest(args: argparse.Namespace) -> int:
    conn = sqlite3.connect(args.db)
    init_db(conn)
    snapshot_id = get_latest_snapshot_id(conn)
    if snapshot_id is None:
        print("No snapshots found. Run `collect` first.")
        return 1

    meta = conn.execute(
        """
        SELECT collected_at, country, source, total_stations, stations_with_pricing
        FROM snapshots WHERE id = ?
        """,
        (snapshot_id,),
    ).fetchone()
    print(f"Latest snapshot id: {snapshot_id}")
    print(f"Collected at: {meta[0]}")
    print(f"Country: {meta[1]}")
    print(f"Source: {meta[2]}")
    print(f"Total stations: {meta[3]}, pricing text present: {meta[4]}")
    print()

    summary = latest_summary_rows(conn, snapshot_id)
    rows = [
        (
            network,
            total,
            with_price,
            free_entries,
            numeric,
            format_float(min_price),
            format_float(avg_price),
            format_float(max_price),
        )
        for (
            network,
            total,
            with_price,
            free_entries,
            numeric,
            min_price,
            avg_price,
            max_price,
        ) in summary
    ]
    print_table(
        (
            "network",
            "stations",
            "pricing_text",
            "free_entries",
            "numeric_prices",
            "min_price",
            "avg_price",
            "max_price",
        ),
        rows,
    )
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    conn = sqlite3.connect(args.db)
    init_db(conn)

    rows_raw = history_rows(conn, network=args.network, days=args.days)
    if not rows_raw:
        print(
            f"No history found for network={args.network!r}. "
            "Run `collect` at least once (preferably daily)."
        )
        return 1

    rows = [
        (
            snapshot_date,
            stations,
            with_pricing,
            numeric,
            format_float(min_price),
            format_float(avg_price),
            format_float(max_price),
        )
        for (
            snapshot_date,
            stations,
            with_pricing,
            numeric,
            min_price,
            avg_price,
            max_price,
        ) in rows_raw
    ]
    print_table(
        (
            "date",
            "stations",
            "pricing_text",
            "numeric_prices",
            "min_price",
            "avg_price",
            "max_price",
        ),
        rows,
    )

    if args.csv_out:
        write_history_csv(args.csv_out, rows_raw)
        print()
        print(f"Wrote CSV history to: {args.csv_out}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Track EV charging prices for Tesla/Electrify America/EVgo and "
            "store daily history in SQLite."
        )
    )
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="SQLite database path")

    subparsers = parser.add_subparsers(dest="command", required=True)

    collect = subparsers.add_parser("collect", help="Fetch latest stations and store snapshot")
    collect.add_argument(
        "--api-key",
        default=os.environ.get("NREL_API_KEY", "DEMO_KEY"),
        help="NREL API key (or set NREL_API_KEY env var). Default: DEMO_KEY",
    )
    collect.add_argument("--country", default=DEFAULT_COUNTRY, help="Country code (US/CA/all)")
    collect.add_argument(
        "--status",
        default="E",
        help="Station status filter (E=available, P=planned, T=temporary, all)",
    )
    collect.add_argument(
        "--networks",
        nargs="+",
        default=list(DEFAULT_NETWORKS),
        help=(
            "EV network names recognized by NREL (space-separated list). "
            "Default: Tesla Electrify America 'eVgo Network'"
        ),
    )
    collect.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})",
    )
    collect.set_defaults(func=cmd_collect)

    latest = subparsers.add_parser("latest", help="Show summary for latest saved snapshot")
    latest.set_defaults(func=cmd_latest)

    history = subparsers.add_parser("history", help="Show daily historical summary for one network")
    history.add_argument("--network", required=True, help="Network name, e.g. Tesla")
    history.add_argument("--days", type=int, default=30, help="Lookback window in days")
    history.add_argument("--csv-out", help="Optional CSV output path for history rows")
    history.set_defaults(func=cmd_history)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("Interrupted.")
        return 130
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
