#!/usr/bin/env python3
"""Build the stop-indexed offline schedule ZIP used by the mobile app.

Usage:
    python build_dublin_schedules.py ireland.json.gz.zip dublin-schedules.zip

Requires ijson:
    python -m pip install ijson
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import ijson


DUBLIN_BOUNDS = (-6.60, 53.20, -5.90, 53.50)

# Preserve the operators covered by the original Dublin pack.
EXISTING_AGENCIES = {"1", "2", "3", "03C"}

# These services must retain all their relevant stops, including stops outside
# the Dublin map bounds.
DUBLIN_EXPRESS_ROUTES = {"1178_782", "026_783_a", "1178_784"}
ADDITIONAL_AGENCIES = {
    "587",   # Wexford Bus
    "WFRD",  # Bus Eireann Waterford
}

DOWNLOAD_URL = (
    "https://github.com/derekcaulfield/GTFS-Schedule/"
    "releases/latest/download/dublin-schedules.zip"
)


@contextlib.contextmanager
def json_stream(source: Path):
    """Open the JSON inside ireland.json.gz.zip, handling a real gzip member."""
    with zipfile.ZipFile(source) as archive:
        raw = archive.open("ireland.json.gz")
        try:
            magic = raw.read(2)
            raw.close()
            raw = archive.open("ireland.json.gz")
            if magic == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=raw) as stream:
                    yield stream
            else:
                yield raw
        finally:
            raw.close()


def items(source: Path, prefix: str):
    with json_stream(source) as stream:
        yield from ijson.items(stream, f"{prefix}.item")


def metadata_from(source: Path) -> dict:
    with json_stream(source) as stream:
        return dict(ijson.kvitems(stream, "metadata"))


def inside_dublin(stop: dict) -> bool:
    west, south, east, north = DUBLIN_BOUNDS
    return south <= stop["lat"] <= north and west <= stop["lng"] <= east


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "ireland.json.gz.zip")
    output = Path(sys.argv[2] if len(sys.argv) > 2 else "dublin-schedules.zip")
    if not source.exists():
        raise SystemExit(f"Missing source archive: {source}")

    metadata = metadata_from(source)

    routes = {}
    for row in items(source, "routes"):
        route_id, number, name, _headsigns, operator, agency_id, route_type = row
        route_id, agency_id = str(route_id), str(agency_id)
        if int(route_type) != 3:
            continue
        keep = (
            agency_id in EXISTING_AGENCIES
            or agency_id in ADDITIONAL_AGENCIES
            or route_id in DUBLIN_EXPRESS_ROUTES
        )
        if keep:
            routes[route_id] = {
                "n": str(number),
                "name": str(name),
                "operator": str(operator),
                "agency": agency_id,
                "all_stops": (
                    agency_id in ADDITIONAL_AGENCIES
                    or route_id in DUBLIN_EXPRESS_ROUTES
                ),
            }

    missing_routes = DUBLIN_EXPRESS_ROUTES - routes.keys()
    if missing_routes:
        raise SystemExit(
            f"Source is incomplete; missing Dublin Express routes: {sorted(missing_routes)}"
        )
    for agency_id, label in (("587", "Wexford Bus"), ("WFRD", "Waterford")):
        if not any(route["agency"] == agency_id for route in routes.values()):
            raise SystemExit(f"Source is incomplete; no {label} routes found")

    trips = {}
    for row in items(source, "trips"):
        trip_id, route_id, destination, service_id, direction = row
        route_id = str(route_id)
        if route_id not in routes:
            continue
        direction_value = None if direction in (None, "") else int(direction)
        trips[str(trip_id)] = (
            route_id, str(destination or ""), str(service_id), direction_value
        )

    all_stops = {}
    for row in items(source, "stops"):
        stop_id, code, name, latitude, longitude, _parent, _location_type = row
        if latitude in (None, "") or longitude in (None, ""):
            continue
        stop_id = str(stop_id)
        all_stops[stop_id] = {
            "code": str(code or stop_id),
            "name": str(name or ""),
            "lat": float(latitude),
            "lng": float(longitude),
        }

    with tempfile.TemporaryDirectory() as temp_dir:
        db = sqlite3.connect(Path(temp_dir) / "departures.sqlite")
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute(
            "CREATE TABLE departures("
            "stop_id TEXT, trip_id TEXT, departure INTEGER, stop_sequence INTEGER)"
        )
        batch = []
        kept = 0
        used_stops = set()
        used_services = set()
        route_departure_counts = {}

        for row in items(source, "stop_times"):
            stop_id, trip_id, arrival, departure, sequence, _headsign, _pickup, _dropoff, _timepoint = row
            stop_id, trip_id = str(stop_id), str(trip_id)
            trip = trips.get(trip_id)
            stop = all_stops.get(stop_id)
            if not trip or not stop:
                continue
            route_id, _destination, service_id, _direction = trip
            route = routes[route_id]
            if not route["all_stops"] and not inside_dublin(stop):
                continue
            departure_value = departure if departure not in (None, "") else arrival
            if departure_value in (None, ""):
                continue
            batch.append((stop_id, trip_id, int(departure_value), int(sequence)))
            kept += 1
            used_stops.add(stop_id)
            used_services.add(service_id)
            route_departure_counts[route_id] = route_departure_counts.get(route_id, 0) + 1
            if len(batch) >= 25_000:
                db.executemany("INSERT INTO departures VALUES(?,?,?,?)", batch)
                batch.clear()
        if batch:
            db.executemany("INSERT INTO departures VALUES(?,?,?,?)", batch)
        db.execute(
            "CREATE INDEX departures_stop ON departures(stop_id, departure, trip_id)"
        )
        db.execute(
            "CREATE INDEX departures_trip_sequence ON departures(trip_id, stop_sequence)"
        )
        db.commit()

        for route_id in sorted(DUBLIN_EXPRESS_ROUTES):
            if route_departure_counts.get(route_id, 0) == 0:
                raise SystemExit(f"No offline departure records generated for {route_id}")
        for agency_id, label in (("587", "Wexford Bus"), ("WFRD", "Waterford")):
            matching = [
                route_id for route_id, route in routes.items()
                if route["agency"] == agency_id and route_departure_counts.get(route_id, 0)
            ]
            if not matching:
                raise SystemExit(f"No offline departure records generated for {label}")

        calendars = [
            row for row in items(source, "calendar") if str(row[0]) in used_services
        ]
        exceptions = [
            row for row in items(source, "calendar_dates") if str(row[0]) in used_services
        ]

        pack_manifest = {
            "schema_version": 1,
            "region": "Dublin",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_version": metadata.get("version", ""),
            "valid_from": metadata.get("valid_from", ""),
            "valid_until": metadata.get("valid_until", ""),
            "timezone": "Europe/Dublin",
            "stop_count": len(used_stops),
            "departure_count": kept,
            "calendar": calendars,
            "calendar_dates": exceptions,
        }

        output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(
            output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
        ) as archive:
            archive.writestr(
                "manifest.json", json.dumps(pack_manifest, separators=(",", ":"))
            )
            cursor = db.execute(
                "SELECT stop_id, trip_id, departure FROM departures "
                "ORDER BY stop_id, departure, trip_id"
            )
            current_stop = None
            departures = []

            def write_stop(stop_id: str, rows: list) -> None:
                stop = all_stops[stop_id]
                payload = {"stop": {"id": stop_id, **stop}, "departures": rows}
                archive.writestr(
                    f"stops/{stop_id}.json",
                    json.dumps(payload, separators=(",", ":")),
                )

            for stop_id, trip_id, departure in cursor:
                if current_stop is not None and stop_id != current_stop:
                    write_stop(current_stop, departures)
                    departures = []
                current_stop = stop_id
                route_id, destination, service_id, direction = trips[trip_id]
                route = routes[route_id]
                departures.append([
                    route["n"], destination or route["name"], service_id,
                    departure, trip_id, route_id, direction,
                ])
            if current_stop is not None:
                write_stop(current_stop, departures)

            # Select one stable representative trip for every route/direction.
            # The longest stop sequence best preserves journey variants while
            # avoiding duplicate paths for every scheduled trip.
            representatives = {}
            for trip_id, stop_total in db.execute(
                "SELECT trip_id, COUNT(*) FROM departures GROUP BY trip_id"
            ):
                route_id, _destination, _service_id, direction = trips[trip_id]
                key = (route_id, direction)
                candidate = (int(stop_total), trip_id)
                previous = representatives.get(key)
                if previous is None or candidate[0] > previous[0] or (
                    candidate[0] == previous[0] and candidate[1] < previous[1]
                ):
                    representatives[key] = candidate

            route_directions = {}
            for (route_id, direction), (_count, trip_id) in representatives.items():
                ordered_stops = []
                path = []
                for (stop_id,) in db.execute(
                    "SELECT stop_id FROM departures WHERE trip_id = ? "
                    "ORDER BY stop_sequence",
                    (trip_id,),
                ):
                    stop = all_stops[stop_id]
                    ordered_stops.append({
                        "id": stop_id,
                        "code": stop["code"],
                        "name": stop["name"],
                        "lat": stop["lat"],
                        "lng": stop["lng"],
                    })
                    path.append([stop["lat"], stop["lng"]])
                route_directions.setdefault(route_id, []).append({
                    "id": "" if direction is None else str(direction),
                    "path": path,
                    "stops": ordered_stops,
                })

            for route_id, directions in sorted(route_directions.items()):
                directions.sort(key=lambda item: item["id"])
                archive.writestr(
                    f"routes/{route_id}.json",
                    json.dumps({"directions": directions}, separators=(",", ":")),
                )

    checksum = sha256(output)
    uploaded_at = datetime.now(timezone.utc)
    timestamp = uploaded_at.strftime("%Y%m%dT%H%M%SZ")
    result = {
        "version": f"{timestamp}-{checksum[:16]}",
        "uploaded_at": uploaded_at.isoformat().replace("+00:00", "Z"),
        "size_bytes": output.stat().st_size,
        "sha256": checksum,
        "download_url": DOWNLOAD_URL,
    }
    manifest_path = output.with_suffix(".manifest.json")
    manifest_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        **result,
        "stops": len(used_stops),
        "departures": kept,
        "dublin_express": {
            route_id: route_departure_counts[route_id]
            for route_id in sorted(DUBLIN_EXPRESS_ROUTES)
        },
        "wexford_route_ids": sorted(
            route_id for route_id, route in routes.items()
            if route["agency"] == "587" and route_departure_counts.get(route_id, 0)
        ),
        "waterford_route_ids": sorted(
            route_id for route_id, route in routes.items()
            if route["agency"] == "WFRD" and route_departure_counts.get(route_id, 0)
        ),
        "route_layer_count": len(route_directions),
        "manifest_file": str(manifest_path),
    }, indent=2))


if __name__ == "__main__":
    main()
