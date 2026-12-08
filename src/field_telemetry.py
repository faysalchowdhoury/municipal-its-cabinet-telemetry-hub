"""Load the Austin snapshot in data/ and derive health, alerts and count analytics.

Nothing here generates data. Where the city publishes nothing (sign pixel health,
supply voltage, cabinet temperature, signal timing) there is no field at all.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .data_sources import DATA_DIR, DMS_IDS, RADAR_IDS, SIGNAL_IDS

LOCAL_TZ = "America/Chicago"
INTERVALS_PER_DAY = 96
LANES_PER_STATION = 4
MAX_PLAUSIBLE_MPH = 100.0
MIN_ROLLING_MONTHS = 8  # usable months needed inside a 12-month window
SLOTS_PER_WEEK = 7 * INTERVALS_PER_DAY
MIN_SLOT_COVERAGE = 0.99  # share of weekday/time slots a month needs to be used
RECENT_DAYS = 7
STALE_HOURS = 72

# Radar sites have no coordinates in the count table; these are the matching records
# in the city's Travel Sensors dataset (6yd9-yz29), joined on KITS ID.
RADAR_SITES = {
    "10": ("S Lamar at Broken Spoke", 30.240471, -97.786667),
    "1": ("Lamar at Menchaca Rd", 30.243875, -97.781705),
    "22": ("S Lamar at Collier St", 30.250802, -97.765746),
    "5": ("Lamar Bridge", 30.266800, -97.756051),
    "3": ("Lamar at Shoal Creek Blvd", 30.292767, -97.747190),
    "26": ("Lamar at Zennia St", 30.319905, -97.730292),
}


@dataclass
class Snapshot:
    signals: list[dict]
    signal_status: list[dict]
    cameras: list[dict]
    detectors: list[dict]
    signs: list[dict]
    log: pd.DataFrame
    manifest: dict

    @property
    def as_of(self) -> pd.Timestamp:
        """When the live feeds were downloaded (UTC)."""
        return pd.Timestamp(self.manifest["files"]["signals.json"]["retrieved_utc"])


def load_snapshot(data_dir: Path = DATA_DIR) -> Snapshot:
    def read(name: str):
        path = data_dir / name
        if not path.exists():
            raise FileNotFoundError(f"{path} is missing. Run: python -m src.data_sources --all")
        return json.loads(path.read_text("utf-8"))

    log = pd.DataFrame(read("device_log.json"),
                       columns=["device_id", "device_type", "location_id", "signal_id",
                                "timestamp", "status_desc", "delay"])
    log["timestamp"] = pd.to_datetime(log["timestamp"], utc=True)
    log["delay"] = pd.to_numeric(log["delay"], errors="coerce")

    order = {sid: i for i, sid in enumerate(SIGNAL_IDS)}
    sign_order = {sid: i for i, sid in enumerate(DMS_IDS)}
    return Snapshot(
        signals=sorted(read("signals.json"), key=lambda s: order[s["signal_id"]]),
        signal_status=read("signal_status.json"),
        cameras=read("cameras.json"),
        detectors=read("detectors.json"),
        signs=sorted(read("dms.json"), key=lambda s: sign_order[s["dms_id"]]),
        log=log,
        manifest=read("manifest.json"),
    )


# --------------------------------------------------------------------------- reachability

def reachability(log: pd.DataFrame, as_of: pd.Timestamp, days: int = RECENT_DAYS) -> pd.DataFrame:
    """Per device: probes, share answered, median response and latest result."""
    columns = ["device_type", "device_id", "location_id", "probes", "online_pct",
               "median_ms", "last_status", "last_seen"]
    window = log[log["timestamp"] >= as_of - pd.Timedelta(days=days)].sort_values("timestamp")
    rows = []
    for (kind, device_id), group in window.groupby(["device_type", "device_id"]):
        online = group["status_desc"] == "online"
        rows.append({
            "device_type": kind, "device_id": device_id, "location_id": group["location_id"].iloc[-1],
            "probes": len(group), "online_pct": round(100 * online.mean(), 1),
            "median_ms": float(group.loc[online, "delay"].median()) if online.any() else np.nan,
            "last_status": group["status_desc"].iloc[-1], "last_seen": group["timestamp"].iloc[-1],
        })
    return pd.DataFrame(rows, columns=columns)


def _alert(asset: str, severity: str, code: str, detail: str) -> dict:
    return {"asset": asset, "severity": severity, "code": code, "detail": detail}


def signal_key(signal: dict) -> str:
    return f"SIG-{signal['signal_id']}"


def sign_key(sign: dict) -> str:
    return f"DMS-{sign['dms_id']}"


def field_alerts(snapshot: Snapshot) -> list[dict]:
    """Alerts derived only from what the city feeds report."""
    alerts: list[dict] = []
    reach = reachability(snapshot.log, snapshot.as_of)
    states = {s["signal_id"]: s for s in snapshot.signal_status}

    for signal in snapshot.signals:
        key, signal_id = signal_key(signal), signal["signal_id"]
        state = states.get(signal_id)
        if state:
            code = str(state.get("operation_state"))
            text = state.get("operation_text", "Abnormal state")
            since = str(state.get("operation_state_datetime", ""))[:16].replace("T", " ")
            severity = {"1": "high", "2": "critical"}.get(code, "medium")
            alerts.append(_alert(key, severity, "SIGNAL_STATE", f"{text} since {since}"))
        if signal.get("detection_status") == "BROKEN":
            alerts.append(_alert(key, "medium", "DETECTION", "Signal record marks detection as broken"))

        broken = [d for d in snapshot.detectors
                  if d.get("signal_id") == signal_id and d.get("detector_status") == "BROKEN"]
        if broken:
            alerts.append(_alert(key, "medium", "DETECTOR_BROKEN", f"{len(broken)} detector(s) marked broken"))

        here = reach[reach["location_id"] == signal.get("atd_location_id")]
        for row in here[here["last_status"] != "online"].itertuples():
            alerts.append(_alert(
                key, "medium", f"{row.device_type.upper()}_UNREACHABLE",
                f"{row.device_type} {row.device_id}: last probe {row.last_status}, "
                f"{row.online_pct}% answered in {RECENT_DAYS} days",
            ))

    for sign in snapshot.signs:
        here = reach[(reach["location_id"] == sign.get("atd_location_id"))
                     & (reach["device_type"] == "digital_message_sign")]
        for row in here[here["last_status"] != "online"].itertuples():
            alerts.append(_alert(
                sign_key(sign), "high", "SIGN_UNREACHABLE",
                f"Last probe {row.last_status}, {row.online_pct}% answered in {RECENT_DAYS} days",
            ))
    return alerts


def asset_health(snapshot: Snapshot, alerts: list[dict]) -> dict[str, str]:
    """critical / warning / healthy / unknown. Unknown means no recent probe at all."""
    reach = reachability(snapshot.log, snapshot.as_of)
    recent = reach[reach["last_seen"] >= snapshot.as_of - pd.Timedelta(hours=STALE_HOURS)]
    probed = set(recent["location_id"])
    assets = {signal_key(s): s for s in snapshot.signals} | {sign_key(s): s for s in snapshot.signs}
    health = {}
    for key, asset in assets.items():
        severities = {a["severity"] for a in alerts if a["asset"] == key}
        if severities & {"critical", "high"}:
            health[key] = "critical"
        elif severities:
            health[key] = "warning"
        else:
            health[key] = "healthy" if asset.get("atd_location_id") in probed else "unknown"
    return health


# --------------------------------------------------------------------------- counts

def prepare_counts(raw: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Clean server-side lane totals into one row per station and 15-minute bin.

    Dropped: off-grid timestamps, and bins that do not hold exactly four lane records
    (missing lanes, or the duplicated hour when daylight saving time ends).
    """
    data = raw.copy()
    on_grid = data["minute"].isin([0, 15, 30, 45])
    complete = data["lanes"] == LANES_PER_STATION
    report = {
        "bins_read": len(data),
        "off_grid_dropped": int((~on_grid).sum()),
        "incomplete_lanes_dropped": int((on_grid & ~complete).sum()),
    }
    data = data[on_grid & complete].copy()

    data["station_id"] = data["int_id"].astype(str)
    data["timestamp"] = pd.to_datetime(data[["year", "month", "day", "hour", "minute"]])
    data["volume"] = data["total_volume"].astype(int)
    speed = data["speed_volume"] / data["total_volume"].where(data["total_volume"] > 0)
    bad = (speed > MAX_PLAUSIBLE_MPH) | ((speed <= 0) & (data["total_volume"] > 0))
    report["implausible_speeds_blanked"] = int(bad.sum())
    data["speed_mph"] = speed.mask(bad).round(1)
    report["bins_kept"] = len(data)
    columns = ["station_id", "timestamp", "volume", "speed_mph"]
    return data[columns].sort_values(["station_id", "timestamp"]).reset_index(drop=True), report


def load_counts(data_dir: Path = DATA_DIR) -> tuple[pd.DataFrame, dict]:
    counts, report = prepare_counts(pd.read_csv(data_dir / "radar_counts.csv.gz"))
    missing = set(RADAR_IDS) - set(counts["station_id"])
    if missing:
        raise ValueError(f"No usable counts for stations {sorted(missing)}")
    return counts, report


def load_camera_classes(data_dir: Path = DATA_DIR) -> pd.DataFrame:
    """Light / heavy vehicle totals per intersection from the camera detector archive."""
    raw = pd.read_csv(data_dir / "camera_classes.csv")
    raw["class"] = np.where(raw["heavy_vehicle"].astype(str).str.lower() == "true", "Heavy", "Light")
    table = raw.pivot_table(index="intersection_name", columns="class", values="total_volume",
                            aggfunc="sum", fill_value=0)
    return table.reindex(columns=["Light", "Heavy"], fill_value=0)


def daily_volumes(history: pd.DataFrame) -> pd.Series:
    """Daily totals, keeping only days with all 96 bins."""
    grouped = history.groupby(history["timestamp"].dt.normalize())["volume"]
    return grouped.sum()[grouped.count() == INTERVALS_PER_DAY]


def monthly_traffic(history: pd.DataFrame) -> pd.DataFrame:
    """Monthly average daily traffic, after the FHWA Traffic Monitoring Guide formula.

    Each of the 7 x 96 weekday/time slots is averaged over the month, so a missing
    reading costs one observation, not the whole day. Weekday totals are then weighted
    by how often that weekday occurs in the month.

    A month is used only if at least 99% of its slots were observed. The few slots
    never observed take that month's average for the same time of day; their number
    is reported as `estimated_slots`.
    """
    columns = ["madt", "calendar_days", "observed_days", "estimated_slots"]
    time = history["timestamp"]
    data = pd.DataFrame({
        "month": time.dt.to_period("M"), "weekday": time.dt.day_of_week,
        "slot": time.dt.hour * 4 + time.dt.minute // 15, "volume": history["volume"], "day": time.dt.normalize(),
    })
    slots = data.groupby(["month", "weekday", "slot"])["volume"].mean()
    observed_days = data.groupby("month")["day"].nunique()
    rows = {}
    for month, values in slots.groupby(level="month"):
        week = values.droplevel("month").unstack("slot").reindex(index=range(7), columns=range(INTERVALS_PER_DAY))
        missing = int(week.isna().sum().sum())
        if SLOTS_PER_WEEK - missing < MIN_SLOT_COVERAGE * SLOTS_PER_WEEK:
            continue
        weekday_totals = week.fillna(week.mean()).sum(axis=1)
        occurrences = pd.Series(pd.date_range(month.start_time, periods=month.days_in_month).day_of_week).value_counts()
        rows[month] = {
            "madt": float((weekday_totals * occurrences).sum() / month.days_in_month),
            "calendar_days": month.days_in_month,
            "observed_days": int(observed_days[month]),
            "estimated_slots": missing,
        }
    return pd.DataFrame.from_dict(rows, orient="index", columns=columns)


def _annual(months: pd.DataFrame) -> dict:
    """Day-weighted mean of the usable months. No external adjustment factors."""
    return {
        "aadt": float((months["madt"] * months["calendar_days"]).sum() / months["calendar_days"].sum())
        if len(months) else None,
        "months_used": len(months),
        "observed_days": int(months["observed_days"].sum()),
        "estimated_slots": int(months["estimated_slots"].sum()),
    }


def estimate_aadt(history: pd.DataFrame) -> dict:
    """AADT over all usable months in `history` (pass at most one year)."""
    return _annual(monthly_traffic(history))


def rolling_aadt(history: pd.DataFrame, min_months: int = MIN_ROLLING_MONTHS) -> pd.DataFrame:
    """Trailing 12-month AADT at the end of every month, same method as estimate_aadt.

    A window with fewer than `min_months` usable months has no value (NaN).
    """
    columns = ["window_end", "aadt", "months_used", "observed_days", "estimated_slots"]
    months = monthly_traffic(history)
    if months.empty:
        return pd.DataFrame(columns=columns)
    index = pd.PeriodIndex(months.index, freq="M")
    rows = []
    for end in pd.period_range(index.min() + 11, index.max(), freq="M"):
        result = _annual(months[(index > end - 12) & (index <= end)])
        if result["months_used"] < min_months:
            result["aadt"] = None
        rows.append({"window_end": end.to_timestamp(), **result})
    frame = pd.DataFrame(rows, columns=columns)
    frame["aadt"] = frame["aadt"].astype(float)
    return frame


def peak_hour_factor(history: pd.DataFrame) -> dict:
    """PHF = peak hour volume / (4 x busiest 15 minutes inside that hour)."""
    data = history.sort_values("timestamp").reset_index(drop=True)
    hourly = data["volume"].rolling(4).sum()
    hourly = hourly[(data["timestamp"] - data["timestamp"].shift(3)) == pd.Timedelta(minutes=45)]
    if hourly.empty:
        raise ValueError("PHF needs four contiguous 15-minute intervals")
    end = int(hourly.idxmax())
    window = data.iloc[end - 3 : end + 1]
    total, v15 = int(window["volume"].sum()), int(window["volume"].max())
    return {
        "peak_hour_start": window["timestamp"].iloc[0],
        "peak_hour_volume": total,
        "peak_15min_volume": v15,
        "phf": round(total / (4 * v15), 3) if v15 else 0.0,
    }


# --------------------------------------------------------------------------- MULTI composer

# Composer limits. The city does not publish sign geometry, so this is an assumption.
VMS_LINES_PER_PAGE = 3
VMS_CHARS_PER_LINE = 18
VMS_MAX_PAGES = 2
VMS_ALLOWED_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,:;!?'-/&()+#%@")


def parse_vms_message(text: str) -> list[list[str]]:
    """Validate operator text and split it into pages. A blank line starts a new page."""
    pages: list[list[str]] = [[]]
    for raw in text.strip().upper().splitlines():
        line = raw.strip()
        if line:
            pages[-1].append(line)
        elif pages[-1]:
            pages.append([])
    pages = [p for p in pages if p]
    if len(pages) > VMS_MAX_PAGES:
        raise ValueError(f"Message has {len(pages)} pages; the limit is {VMS_MAX_PAGES}.")
    for number, page in enumerate(pages, 1):
        if len(page) > VMS_LINES_PER_PAGE:
            raise ValueError(f"Page {number} has {len(page)} lines; the limit is {VMS_LINES_PER_PAGE}.")
        for line in page:
            if len(line) > VMS_CHARS_PER_LINE:
                raise ValueError(f"'{line}' is {len(line)} characters; the limit is {VMS_CHARS_PER_LINE}.")
            bad = sorted(set(line) - VMS_ALLOWED_CHARS)
            if bad:
                raise ValueError(f"Unsupported characters: {' '.join(bad)}")
    return pages


def to_multi_string(text: str) -> str:
    """Encode text as an NTCIP 1203 MULTI string (centred, [nl] and [np] tags)."""
    return "[np]".join("[jl3]" + "[nl]".join(page) for page in parse_vms_message(text))
