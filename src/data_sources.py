"""Download the City of Austin open datasets this project uses into data/.

    python -m src.data_sources            # live status feeds only (quick)
    python -m src.data_sources --all      # also the 2017-2021 count archive (about a minute)

All datasets are published as public domain on https://data.austintexas.gov.
data/manifest.json records the dataset id, query and retrieval time of every file.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
BASE_URL = "https://data.austintexas.gov/resource"
USER_AGENT = "its-cabinet-telemetry-hub"

# The study corridor: Lamar Boulevard, listed south to north.
SIGNAL_IDS = ("125", "123", "121", "118", "110", "108", "103", "3")
DMS_IDS = ("13", "5", "6", "7")
RADAR_IDS = ("10", "1", "22", "5", "3", "26")
ARCHIVE_YEARS = (2017, 2018, 2019, 2020, 2021)  # the whole published radar archive
BASELINE_YEAR = 2019
LOG_DAYS = 30
ROW_LIMIT = 300_000
LIVE_TIMEOUT_S = 60
ARCHIVE_TIMEOUT_S = 400
# Everything a failed download can raise: network, HTTP framing, bad JSON, truncation.
REFRESH_ERRORS = (OSError, http.client.HTTPException, RuntimeError, ValueError)
_REFRESH_LOCK = threading.Lock()  # a timer, a button and a second browser tab can coincide


def _in(values) -> str:
    return "(" + ",".join(f"'{v}'" for v in values) + ")"


def fetch(dataset: str, timeout: int = LIVE_TIMEOUT_S, **query) -> list[dict]:
    """One SoQL query. Raises rather than silently returning a truncated result."""
    query.setdefault("limit", ROW_LIMIT)
    params = urllib.parse.urlencode({f"${k}": v for k, v in query.items()})
    request = urllib.request.Request(f"{BASE_URL}/{dataset}.json?{params}", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        rows = json.load(response)
    if len(rows) >= int(query["limit"]):
        raise RuntimeError(f"{dataset}: result hit the {query['limit']} row limit and may be truncated")
    return rows


def _live_feeds() -> dict[str, tuple[str, dict, list[dict]]]:
    """filename -> (dataset id, query, rows)."""
    out: dict[str, tuple[str, dict, list[dict]]] = {}

    def pull(name: str, dataset: str, **query) -> list[dict]:
        rows = fetch(dataset, **query)
        out[name] = (dataset, query, rows)
        return rows

    signals = pull("signals.json", "p53x-x73x", where=f"signal_id in{_in(SIGNAL_IDS)}")
    signs = pull("dms.json", "4r2j-b4rx", where=f"dms_id in{_in(DMS_IDS)}")
    if len(signals) != len(SIGNAL_IDS) or len(signs) != len(DMS_IDS):
        raise RuntimeError("The city feed no longer lists every corridor signal and sign")
    locations = [s["atd_location_id"] for s in signals]

    pull("signal_status.json", "5zpr-dehc", where=f"signal_id in{_in(SIGNAL_IDS)}")
    pull("cameras.json", "b4k4-adkb", where=f"atd_location_id in{_in(locations)} and camera_status='TURNED_ON'")
    pull("detectors.json", "qpuw-8eeb", where=f"signal_id in{_in(SIGNAL_IDS)}")

    since = (datetime.now(timezone.utc) - timedelta(days=LOG_DAYS)).strftime("%Y-%m-%dT00:00:00")
    all_locations = locations + [s["atd_location_id"] for s in signs]
    pull("device_log.json", "pj7k-98z2",
         select="device_id,device_type,location_id,signal_id,timestamp,status_desc,delay",
         where=f"location_id in{_in(all_locations)} and timestamp>'{since}'", order="timestamp")
    return out


def _archive_feeds() -> dict[str, tuple[str, dict, pd.DataFrame]]:
    radar_query = dict(
        select="int_id,year,month,day,hour,minute,count(*) as lanes,"
               "sum(volume) as total_volume,sum(speed*volume) as speed_volume",
        group="int_id,year,month,day,hour,minute",
        order="int_id,year,month,day,hour,minute",
    )
    radar_rows: list[dict] = []
    for year in ARCHIVE_YEARS:  # one request per year stays under the row limit
        radar_rows += fetch("i626-g7ub", ARCHIVE_TIMEOUT_S,
                            where=f"int_id in{_in(RADAR_IDS)} and year={year}", **radar_query)
    radar_query["where"] = f"int_id in{_in(RADAR_IDS)} and year in {ARCHIVE_YEARS}, one request per year"
    class_query = dict(
        select="intersection_name,month,heavy_vehicle,sum(volume) as total_volume",
        where=f"intersection_name like '%LAMAR%' and year={BASELINE_YEAR}",
        group="intersection_name,month,heavy_vehicle",
        order="intersection_name,month,heavy_vehicle",
    )
    classes = fetch("sh59-i6y9", ARCHIVE_TIMEOUT_S, **class_query)
    return {
        "radar_counts.csv.gz": ("i626-g7ub", radar_query, pd.DataFrame(radar_rows)),
        "camera_classes.csv": ("sh59-i6y9", class_query, pd.DataFrame(classes)),
    }


def refresh_due(retrieved_ts: float, last_attempt_ts: float, minutes: int, now_ts: float) -> bool:
    """True once `minutes` have passed since the newer of the last download and the last attempt.

    Counting failed attempts too stops an unreachable portal from being retried in a loop.
    """
    return now_ts >= max(retrieved_ts, last_attempt_ts) + minutes * 60


def refresh(include_archive: bool = False, data_dir: Path = DATA_DIR) -> dict:
    """Fetch first, write afterwards, so a failed download leaves the old snapshot intact."""
    with _REFRESH_LOCK:
        return _refresh(include_archive, data_dir)


def _refresh(include_archive: bool, data_dir: Path) -> dict:
    live = _live_feeds()
    archive = _archive_feeds() if include_archive else {}

    data_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = data_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text("utf-8")) if manifest_path.exists() else {"files": {}}
    retrieved = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def record(name: str, dataset: str, query: dict, count: int) -> None:
        manifest["files"][name] = {
            "dataset": dataset, "source": f"https://data.austintexas.gov/d/{dataset}",
            "query": query, "rows": count, "retrieved_utc": retrieved,
        }

    for name, (dataset, query, rows) in live.items():
        temp = data_dir / (name + ".tmp")
        temp.write_text(json.dumps(rows, indent=1), "utf-8")
        os.replace(temp, data_dir / name)
        record(name, dataset, query, len(rows))
    for name, (dataset, query, frame) in archive.items():
        temp = data_dir / (name + ".tmp")
        frame.to_csv(temp, index=False, compression="gzip" if name.endswith(".gz") else None)
        os.replace(temp, data_dir / name)
        record(name, dataset, query, len(frame))

    temp = data_dir / "manifest.json.tmp"
    temp.write_text(json.dumps(manifest, indent=2), "utf-8")
    os.replace(temp, manifest_path)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--all", action="store_true", help="also re-download the count archive")
    result = refresh(include_archive=parser.parse_args().all)
    for filename, info in result["files"].items():
        print(f"{filename:22} {info['rows']:>7} rows  {info['retrieved_utc']}")
