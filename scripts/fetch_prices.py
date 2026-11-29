#!/usr/bin/env python3
"""Fetch flight prices from SerpApi Google Flights for every route in config/routes.json.

Writes, per route:
  data/<route_id>/latest.json   full snapshot of the newest run (for the dashboard)
  data/<route_id>/history.json  one compact entry per run and return date (price trend)
and a top-level data/index.json listing all routes with their newest cheapest price,
plus data/usage.json counting searches this script spent per month.

Only the standard library is used, so the GitHub Action needs no pip install.
Environment:
  SERPAPI_KEY    required
  ROUTE_ID       optional, only fetch this route
  DRY_RUN=1      read responses from tests/fixtures instead of calling SerpApi
"""
from __future__ import annotations

import calendar
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "routes.json"
BAGGAGE_PATH = ROOT / "config" / "airlines_baggage.json"
DATA_DIR = ROOT / "data"
SEARCH_URL = "https://serpapi.com/search.json"
ACCOUNT_URL = "https://serpapi.com/account.json"
TRAVEL_CLASS = {"economy": 1, "premium_economy": 2, "business": 3, "first": 4}
# SerpApi "stops": 0 any, 1 nonstop only, 2 one stop or fewer, 3 two stops or fewer
STOPS_PARAM = {0: 1, 1: 2, 2: 3}
BAG_RANK = {"included": 0, "fare-dependent": 1, "unknown": 2, "extra": 3}
MAX_HISTORY_ENTRIES = 5000  # per route, ~2 years at 2 runs/day x 3 return dates


# --------------------------------------------------------------------------- io

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class NoResults(Exception):
    """SerpApi answered fine but Google Flights had no flights for the query."""


class SerpApiClient:
    def __init__(self, api_key: str, dry_run: bool = False):
        self.api_key = api_key
        self.dry_run = dry_run
        self.searches = 0

    def _get(self, url: str, params: dict) -> dict:
        query = urllib.parse.urlencode({**params, "api_key": self.api_key})
        req = urllib.request.Request(f"{url}?{query}", headers={"User-Agent": "flight-cost-monitor/1.0"})
        with urllib.request.urlopen(req, timeout=90) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def search(self, params: dict) -> dict:
        self.searches += 1
        if self.dry_run:
            name = "return_legs.json" if "departure_token" in params else "outbound.json"
            return json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
        data = self._get(SEARCH_URL, {"engine": "google_flights", **params})
        if data.get("error"):
            if "hasn't returned any results" in data["error"]:
                raise NoResults(data["error"])
            raise RuntimeError(f"SerpApi error: {data['error']}")
        return data

    def searches_left(self) -> int | None:
        """Account API calls are free and don't count toward the quota."""
        if self.dry_run:
            return None
        try:
            acc = self._get(ACCOUNT_URL, {})
            left = acc.get("total_searches_left", acc.get("plan_searches_left"))
            return int(left) if left is not None else None
        except Exception as exc:  # noqa: BLE001 - budget check is best effort
            print(f"warning: could not read SerpApi account usage: {exc}", file=sys.stderr)
            return None


# ----------------------------------------------------------------------- budget

def plan_extra_searches(*, searches_left: int, base_per_run: int, runs_per_day: int,
                        reserve: int, now: datetime) -> int:
    """How many optional searches (return-leg details) this run may spend.

    Keeps enough quota for the base searches of every remaining scheduled run this
    month, then spreads whatever is left evenly over those runs.
    """
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    runs_left = max(1, (days_in_month - now.day + 1) * runs_per_day)
    spare = searches_left - reserve - base_per_run * runs_left
    return max(0, spare // runs_left)


def local_searches_left(usage: dict, budget: int, now: datetime) -> int:
    return budget - usage.get(now.strftime("%Y-%m"), 0)


# -------------------------------------------------------------------- normalize

def baggage_for(airline: str, table: dict) -> dict:
    info = table["airlines"].get(airline)
    if info is None:  # loose match, e.g. "Qatar Airways" vs "Qatar"
        low = airline.lower()
        info = next((v for k, v in table["airlines"].items() if k.lower() in low or low in k.lower()), None)
    info = info or table["default"]
    return {"airline": airline, "status": info["status"], "note": info["note"]}


def worst_baggage(items: list[dict]) -> str:
    if not items:
        return "unknown"
    return max(items, key=lambda b: BAG_RANK.get(b["status"], 2))["status"]


def normalize_option(opt: dict, pax: int, bag_table: dict) -> dict:
    flights = opt.get("flights", [])
    airlines = list(dict.fromkeys(f.get("airline", "?") for f in flights))
    baggage = [baggage_for(a, bag_table) for a in airlines]
    price = opt.get("price")
    first, last = (flights[0], flights[-1]) if flights else ({}, {})
    return {
        "price": price,
        "price_per_person": round(price / pax) if isinstance(price, (int, float)) and pax else None,
        "origin": first.get("departure_airport", {}).get("id"),
        "origin_name": first.get("departure_airport", {}).get("name"),
        "destination": last.get("arrival_airport", {}).get("id"),
        "departure_time": first.get("departure_airport", {}).get("time"),
        "arrival_time": last.get("arrival_airport", {}).get("time"),
        "total_duration_minutes": opt.get("total_duration"),
        "stops": max(0, len(flights) - 1),
        "airlines": airlines,
        "legs": [
            {
                "from": f.get("departure_airport", {}).get("id"),
                "to": f.get("arrival_airport", {}).get("id"),
                "departure_time": f.get("departure_airport", {}).get("time"),
                "arrival_time": f.get("arrival_airport", {}).get("time"),
                "airline": f.get("airline"),
                "flight_number": f.get("flight_number"),
                "duration_minutes": f.get("duration"),
                "airplane": f.get("airplane"),
                "overnight": bool(f.get("overnight")),
                "operated_by": f.get("plane_and_crew_by"),
                "also_sold_by": f.get("ticket_also_sold_by") or [],
                "extensions": f.get("extensions") or [],
            }
            for f in flights
        ],
        "layovers": [
            {"airport": l.get("id"), "name": l.get("name"), "duration_minutes": l.get("duration"),
             "overnight": bool(l.get("overnight"))}
            for l in opt.get("layovers", [])
        ],
        "baggage": baggage,
        "baggage_flag": worst_baggage(baggage),
        "extensions": opt.get("extensions", []),
    }


def excluded_carrier(option: dict, exclude: list[str] | None) -> str | None:
    """Return the first entry of `exclude` that this option touches, else None.

    An entry of two letters/digits (e.g. "DE", "IB") is an IATA code and is matched
    against each leg's flight number. A longer entry (e.g. "Condor", "Iberia") is a
    name and is matched, case-insensitively, against the airline of every leg, the
    "operated by" carrier, airlines that also sell the ticket, and leg notes. So a
    codeshare marketed or operated by an excluded carrier is caught either way.
    """
    if not exclude:
        return None
    texts = list(option.get("airlines") or []) + list(option.get("extensions") or [])
    codes = set()
    for leg in option.get("legs") or []:
        texts += [leg.get("airline") or "", leg.get("operated_by") or ""]
        texts += list(leg.get("also_sold_by") or []) + list(leg.get("extensions") or [])
        num = (leg.get("flight_number") or "").strip().upper()
        if num:
            codes.add(num.split()[0] if " " in num else num[:2])
    texts = [t.lower() for t in texts if isinstance(t, str) and t]
    for entry in exclude:
        e = entry.strip()
        if len(e) == 2 and e.isalnum():
            if e.upper() in codes:
                return entry
        elif e and any(e.lower() in t for t in texts):
            return entry
    return None


def disallowed_carrier(option: dict, allowed: list[str] | None) -> str | None:
    """With an allowlist, return the first carrier on this option that is not on it, else None.

    Every leg must be flown by an allowed airline (name match, or a two-letter IATA code
    matching the flight number), and its "operated by" carrier, when Google shows one,
    must be allowed too. Options without per-leg data (the scraper) are checked by their
    airline names. Google's own include_airlines filter lets codeshares through, so this
    catches e.g. a Condor flight sold together with Etihad.
    """
    if not allowed:
        return None
    names = [a.strip().lower() for a in allowed if a.strip() and not (len(a.strip()) == 2 and a.strip().isalnum())]
    codes = {a.strip().upper() for a in allowed if len(a.strip()) == 2 and a.strip().isalnum()}

    def name_ok(text: str) -> bool:
        t = text.lower()
        return any(n in t for n in names)

    legs = option.get("legs") or []
    if legs and any("airline" in l for l in legs):
        for leg in legs:
            num = (leg.get("flight_number") or "").strip().upper()
            code = num.split()[0] if " " in num else num[:2]
            airline = leg.get("airline") or ""
            if not (name_ok(airline) or (code and code in codes)):
                return airline or num or "?"
            op = leg.get("operated_by")
            if op and not name_ok(op):
                return op
        return None
    for airline in option.get("airlines") or []:
        if not name_ok(airline):
            return airline
    return None


def carrier_filter_reason(option: dict, route: dict) -> str | None:
    """Why this option is hidden by the route's carrier rules (only_carriers, exclude_carriers), or None."""
    bad = disallowed_carrier(option, route.get("only_carriers"))
    if bad:
        return f"not allowed: {bad}"
    bad = excluded_carrier(option, route.get("exclude_carriers"))
    return f"excluded: {bad}" if bad else None


def label_long_trip(option: dict, threshold: int | None, minutes_key: str = "total_duration_minutes") -> None:
    """Mark an option whose outbound (or fetched return) takes longer than `threshold` minutes."""
    out_min = option.get(minutes_key) or 0
    back = option.get("return_leg") or {}
    back_min = back.get(minutes_key) or 0
    longest = max(out_min, back_min)
    option["long_trip"] = bool(threshold and longest > threshold)
    if option["long_trip"]:
        which = "outbound" if out_min >= back_min else "return"
        option["duration_label"] = f"Longer trip: {which} {longest // 60}h{longest % 60:02d} (over {threshold // 60} h)"
    else:
        option["duration_label"] = None


def collect_options(resp: dict) -> list[dict]:
    opts = []
    for group in ("best_flights", "other_flights"):
        for o in resp.get(group, []) or []:
            o = dict(o)
            o["_best"] = group == "best_flights"
            opts.append(o)
    return opts


# ------------------------------------------------------------------------ fetch

def origin_groups(route: dict, settings: dict) -> list[list[str]]:
    """Google Flights accepts at most 7 airports per side, so split long origin lists."""
    size = settings.get("max_airports_per_search", 7)
    o = route["origins"]
    return [o[i:i + size] for i in range(0, len(o), size)]


def searches_per_run(route: dict, settings: dict) -> int:
    return len(origin_groups(route, settings)) * len(route["return_dates"])


def base_params(route: dict, settings: dict, return_date: str, origins: list[str] | None = None) -> dict:
    pax = route["passengers"]
    params = {
        "departure_id": ",".join(origins or route["origins"]),
        "arrival_id": ",".join(route["destinations"]),
        "outbound_date": route["outbound_date"],
        "return_date": return_date,
        "type": 1,  # round trip
        "travel_class": TRAVEL_CLASS[route.get("travel_class", "economy")],
        "adults": pax.get("adults", 1),
        "children": pax.get("children", 0),
        "infants_in_seat": pax.get("infants_in_seat", 0),
        "infants_on_lap": pax.get("infants_on_lap", 0),
        "currency": route.get("currency", settings.get("currency", "PLN")),
        "hl": settings.get("hl", "en"),
        "gl": settings.get("gl", "pl"),
        "sort_by": 2,  # price
    }
    if route.get("max_stops") is not None:
        params["stops"] = STOPS_PARAM[route["max_stops"]]
    if route.get("include_airlines"):
        # IATA codes and/or STAR_ALLIANCE, SKYTEAM, ONEWORLD
        params["include_airlines"] = ",".join(route["include_airlines"])
    elif route.get("exclude_airlines"):
        params["exclude_airlines"] = ",".join(route["exclude_airlines"])
    if route.get("max_duration_minutes"):
        params["max_duration"] = route["max_duration_minutes"]
    return params


def fetch_route(client: SerpApiClient, route: dict, settings: dict, bag_table: dict,
                extra_budget: int, now_iso: str) -> tuple[dict, int]:
    pax = sum(route["passengers"].values())
    results = []
    raw_by_date = []
    groups = origin_groups(route, settings)
    for rd in route["return_dates"]:
        raw, errors, urls, insights, empty = [], [], [], None, []
        for group in groups:
            params = base_params(route, settings, rd, group)
            try:
                resp = client.search(params)
            except NoResults:
                empty.append(group)
                continue  # a legitimate empty answer, e.g. no 1-stop flights from these airports
            except Exception as exc:  # noqa: BLE001 - keep other groups and dates going
                errors.append(f"{','.join(group)}: {exc}")
                print(f"error: {route['id']} return {rd} from {','.join(group)}: {exc}", file=sys.stderr)
                continue
            for o in collect_options(resp):
                o["_params"] = params
                raw.append(o)
            url = resp.get("search_metadata", {}).get("google_flights_url")
            if url:
                urls.append({"origins": group, "url": url})
            insights = insights or resp.get("price_insights")
        raw.sort(key=lambda o: o.get("price") or 10**12)
        options, kept_raw, excluded = [], [], 0
        for o in raw:
            n = normalize_option(o, pax, bag_table)
            if carrier_filter_reason(n, route):
                excluded += 1
                continue
            n["google_best"] = o["_best"]
            n["return_leg"] = None
            options.append(n)
            kept_raw.append(o)
        raw = kept_raw
        raw_by_date.append((rd, raw, options))
        results.append({
            "return_date": rd,
            "error": "; ".join(errors) if errors and len(errors) == len(groups) else None,
            "partial_errors": errors if errors and len(errors) < len(groups) else [],
            "origin_groups_without_results": empty,
            "google_flights_urls": urls,
            "price_insights": insights,
            "excluded_options": excluded,
            "options": options,
        })

    # Optional: fetch the return flights for the cheapest deals across all dates.
    candidates = [(no["price"] or 10**12, rd, ro["_params"], ro, no)
                  for rd, raw, opts in raw_by_date
                  for ro, no in zip(raw, opts) if ro.get("departure_token")]
    candidates.sort(key=lambda c: c[0])
    used_extra = 0
    for _, rd, params, ro, no in candidates[:min(extra_budget, route.get("return_details_top_n", 0))]:
        try:
            resp = client.search({**params, "departure_token": ro["departure_token"]})
        except NoResults:
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"warning: return leg for {rd} failed: {exc}", file=sys.stderr)
            continue
        used_extra += 1
        legs = sorted(collect_options(resp), key=lambda o: o.get("price") or 10**12)
        backs = [b for b in (normalize_option(l, pax, bag_table) for l in legs) if not carrier_filter_reason(b, route)]
        if backs:
            back = backs[0]
            no["return_leg"] = back
            all_bags = no["baggage"] + [b for b in back["baggage"] if b["airline"] not in no["airlines"]]
            no["baggage"] = all_bags
            no["baggage_flag"] = worst_baggage(all_bags)

    threshold = route.get("long_trip_minutes")
    for r in results:
        for o in r["options"]:
            label_long_trip(o, threshold)

    snapshot = {
        "route": {k: route[k] for k in route if k != "enabled"},
        "fetched_at": now_iso,
        "passengers_total": pax,
        "price_note": "Prices are round-trip totals for all passengers, as shown by Google Flights.",
        "only_carriers": route.get("only_carriers") or [],
        "exclude_carriers": route.get("exclude_carriers") or [],
        "results": results,
    }
    return snapshot, used_extra


def summarize(snapshot: dict) -> list[dict]:
    """Compact rows for history.json: one per return date."""
    rows = []
    for r in snapshot["results"]:
        priced = [o for o in r["options"] if isinstance(o["price"], (int, float))]
        if not priced:
            rows.append({"fetched_at": snapshot["fetched_at"], "return_date": r["return_date"],
                         "min_price": None, "error": r["error"]})
            continue
        best = min(priced, key=lambda o: o["price"])
        by_origin: dict[str, int] = {}
        for o in priced:
            if o["origin"] and (o["origin"] not in by_origin or o["price"] < by_origin[o["origin"]]):
                by_origin[o["origin"]] = o["price"]
        rows.append({
            "fetched_at": snapshot["fetched_at"],
            "return_date": r["return_date"],
            "min_price": best["price"],
            "min_price_airlines": best["airlines"],
            "min_price_origin": best["origin"],
            "min_price_destination": best["destination"],
            "min_price_baggage_flag": best["baggage_flag"],
            "min_price_long_trip": best.get("long_trip", False),
            "min_price_by_origin": dict(sorted(by_origin.items(), key=lambda kv: kv[1])),
            "options_count": len(priced),
            "price_level": (r.get("price_insights") or {}).get("price_level"),
        })
    return rows


# ------------------------------------------------------------------------- main

def main() -> int:
    dry_run = os.environ.get("DRY_RUN") == "1"
    api_key = os.environ.get("SERPAPI_KEY", "")
    if not api_key and not dry_run:
        print("SERPAPI_KEY is not set", file=sys.stderr)
        return 1
    only_route = os.environ.get("ROUTE_ID") or None

    config = load_json(CONFIG_PATH, None)
    settings = config.get("settings", {})
    bag_table = load_json(BAGGAGE_PATH, {"default": {"status": "unknown", "note": ""}, "airlines": {}})
    routes = [r for r in config["routes"] if r.get("enabled", True) and (not only_route or r["id"] == only_route)]
    if not routes:
        print("No enabled routes to fetch.")
        return 0

    now = datetime.now(timezone.utc)
    now_iso = now.replace(microsecond=0).isoformat()
    month = now.strftime("%Y-%m")
    usage_path = DATA_DIR / "usage.json"
    usage = load_json(usage_path, {})

    client = SerpApiClient(api_key, dry_run)
    base_per_run = sum(searches_per_run(r, settings) for r in routes)
    left = client.searches_left()
    if left is None:
        left = local_searches_left(usage, settings.get("monthly_search_budget", 250), now)
    if left < base_per_run and not dry_run:
        print(f"Only {left} searches left this month, need {base_per_run}. Skipping run.")
        return 0
    extra_total = plan_extra_searches(
        searches_left=left, base_per_run=base_per_run,
        runs_per_day=settings.get("runs_per_day", 2),
        reserve=settings.get("reserve_searches", 10), now=now)
    print(f"Searches left: {left}; base this run: {base_per_run}; extra allowed: {extra_total}")

    index = load_json(DATA_DIR / "index.json", {"routes": []})
    index_by_id = {r["id"]: r for r in index.get("routes", [])}
    for route in routes:
        snapshot, used = fetch_route(client, route, settings, bag_table, extra_total, now_iso)
        extra_total -= used
        route_dir = DATA_DIR / route["id"]
        save_json(route_dir / "latest.json", snapshot)
        rows = summarize(snapshot)
        history = load_json(route_dir / "history.json", {"route_id": route["id"], "entries": []})
        history["entries"] = (history["entries"] + rows)[-MAX_HISTORY_ENTRIES:]
        save_json(route_dir / "history.json", history)
        prices = [r for r in rows if r.get("min_price") is not None]
        best = min(prices, key=lambda r: r["min_price"]) if prices else None
        all_time = [e["min_price"] for e in history["entries"] if e.get("min_price") is not None]
        index_by_id[route["id"]] = {
            "id": route["id"],
            "name": route["name"],
            "outbound_date": route["outbound_date"],
            "return_dates": route["return_dates"],
            "currency": route.get("currency", settings.get("currency", "PLN")),
            "updated_at": now_iso,
            "latest_min_price": best["min_price"] if best else None,
            "latest_min_return_date": best["return_date"] if best else None,
            "all_time_min_price": min(all_time) if all_time else None,
        }
        print(f"{route['id']}: " + ", ".join(f"{r['return_date']}={r.get('min_price')}" for r in rows))

    index["routes"] = list(index_by_id.values())
    index["updated_at"] = now_iso
    save_json(DATA_DIR / "index.json", index)
    if not dry_run:
        usage[month] = usage.get(month, 0) + client.searches
        save_json(usage_path, usage)
    print(f"Searches used this run: {client.searches}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
