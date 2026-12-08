"""Tests run against the real data snapshot in data/.

Rule and threshold tests also use small hand-written inputs, because a boundary
case has to be constructed. Those inputs live only here and are never displayed.
"""

import csv
import io
import json
import urllib.error
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from src import cabinet_switch_security as net
from src import data_sources
from src import field_telemetry as ft

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = str(ROOT / "app" / "dashboard.py")
AT = datetime(2026, 1, 15, 12, 0)


@pytest.fixture(scope="module")
def snap():
    return ft.load_snapshot()


@pytest.fixture(scope="module")
def counts():
    return ft.load_counts()[0]


# ---------------------------------------------------------------- real snapshot

def test_snapshot_covers_corridor(snap):
    assert [s["signal_id"] for s in snap.signals] == list(data_sources.SIGNAL_IDS)
    assert [s["dms_id"] for s in snap.signs] == list(data_sources.DMS_IDS)
    assert set(ft.RADAR_SITES) == set(data_sources.RADAR_IDS)
    assert not snap.log.empty


def test_every_data_file_has_provenance(snap):
    files = {p.name for p in data_sources.DATA_DIR.iterdir() if p.name != "manifest.json"}
    assert files == set(snap.manifest["files"])
    for info in snap.manifest["files"].values():
        assert info["source"].startswith("https://data.austintexas.gov/d/")
        assert info["retrieved_utc"] and info["query"]


def test_reachability_matches_log(snap):
    reach = ft.reachability(snap.log, snap.as_of, days=30)
    recent = snap.log[snap.log["timestamp"] >= snap.as_of - pd.Timedelta(days=30)]
    assert reach["probes"].sum() == len(recent)
    assert reach["online_pct"].between(0, 100).all()


def test_alerts_and_health_are_consistent(snap):
    alerts = ft.field_alerts(snap)
    health = ft.asset_health(snap, alerts)
    assert len(health) == 12
    for alert in alerts:
        expected = "critical" if alert["severity"] in ("critical", "high") else ("warning", "critical")
        assert health[alert["asset"]] in expected


@pytest.mark.parametrize("state,severity", [("1", "high"), ("2", "critical"), ("3", "medium")])
def test_signal_state_severity(snap, state, severity):
    changed = ft.Snapshot(**{**vars(snap), "signal_status": [
        {"signal_id": "125", "operation_state": state, "operation_text": "x"}]})
    found = [a for a in ft.field_alerts(changed) if a["code"] == "SIGNAL_STATE"]
    assert [(a["asset"], a["severity"]) for a in found] == [("SIG-125", severity)]


def test_device_with_no_probes_is_unknown_not_healthy(snap):
    empty = ft.Snapshot(**{**vars(snap), "log": snap.log.iloc[0:0], "signal_status": [],
                           "detectors": [], "signals": [dict(s, detection_status="OK") for s in snap.signals]})
    assert set(ft.asset_health(empty, ft.field_alerts(empty)).values()) == {"unknown"}


def test_failed_refresh_keeps_previous_snapshot(tmp_path, monkeypatch):
    (tmp_path / "signals.json").write_text("[1]", "utf-8")

    def offline(*args, **kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(data_sources.urllib.request, "urlopen", offline)
    with pytest.raises(urllib.error.URLError):
        data_sources.refresh(data_dir=tmp_path)
    assert (tmp_path / "signals.json").read_text("utf-8") == "[1]"


def test_truncated_download_is_rejected(monkeypatch):
    monkeypatch.setattr(data_sources.urllib.request, "urlopen", lambda *a, **k: io.StringIO('[{}, {}]'))
    with pytest.raises(RuntimeError, match="truncated"):
        data_sources.fetch("abcd-1234", limit=2)


# ---------------------------------------------------------------- counts and AADT

def test_counts_are_clean(counts):
    assert set(counts["station_id"]) == set(ft.RADAR_SITES)
    assert counts["timestamp"].dt.minute.isin([0, 15, 30, 45]).all()
    assert not counts.duplicated(["station_id", "timestamp"]).any()
    assert (counts["volume"] >= 0).all()
    assert counts["speed_mph"].dropna().between(0, ft.MAX_PLAUSIBLE_MPH).all()


def test_cleaning_rules():
    base = {"int_id": 1, "year": 2019, "month": 3, "day": 5, "hour": 8}
    raw = pd.DataFrame([
        {**base, "minute": 0, "lanes": 4, "total_volume": 100, "speed_volume": 3000},
        {**base, "minute": 7, "lanes": 4, "total_volume": 100, "speed_volume": 3000},
        {**base, "minute": 15, "lanes": 8, "total_volume": 200, "speed_volume": 6000},
        {**base, "minute": 30, "lanes": 4, "total_volume": 10, "speed_volume": 1400},
    ])
    clean, report = ft.prepare_counts(raw)
    assert list(clean["volume"]) == [100, 10]
    assert clean["speed_mph"].iloc[0] == 30.0 and pd.isna(clean["speed_mph"].iloc[1])
    assert (report["off_grid_dropped"], report["incomplete_lanes_dropped"],
            report["implausible_speeds_blanked"]) == (1, 1, 1)


def test_daily_volumes_use_complete_days_only(counts):
    history = counts[counts["station_id"] == "1"]
    daily = ft.daily_volumes(history)
    sizes = history.groupby(history["timestamp"].dt.normalize()).size()
    assert list(daily.index) == list(sizes[sizes == 96].index)


def flat_days(first, last, per_bin):
    return pd.concat([pd.DataFrame({"timestamp": pd.date_range(d, periods=96, freq="15min"), "volume": per_bin})
                      for d in pd.date_range(first, last)])


def test_aadt_weights_months_by_length():
    history = pd.concat([flat_days("2019-03-01", "2019-03-31", 100), flat_days("2019-04-01", "2019-04-30", 200)])
    result = ft.estimate_aadt(history)
    assert result["aadt"] == pytest.approx((9600 * 31 + 19200 * 30) / 61)
    assert (result["months_used"], result["observed_days"], result["estimated_slots"]) == (2, 61, 0)


def test_a_repeatedly_missing_slot_does_not_drop_the_month():
    history = flat_days("2019-03-01", "2019-03-31", 100)
    time = history["timestamp"]
    gappy = history[~((time.dt.day_of_week == 0) & (time.dt.hour == 4) & (time.dt.minute == 0))]
    assert ft.daily_volumes(gappy).index.day_of_week.isin([0]).sum() == 0
    result = ft.estimate_aadt(gappy)
    assert result["aadt"] == pytest.approx(9600) and result["estimated_slots"] == 1


def test_month_below_slot_coverage_is_not_used():
    history = flat_days("2019-03-01", "2019-03-31", 100)
    gappy = history[history["timestamp"].dt.hour != 4]
    assert ft.estimate_aadt(gappy) == {"aadt": None, "months_used": 0, "observed_days": 0, "estimated_slots": 0}


def test_aadt_without_a_full_week_is_none():
    history = pd.DataFrame({"timestamp": pd.date_range("2019-03-04", periods=96, freq="15min"), "volume": 1})
    assert ft.estimate_aadt(history)["aadt"] is None


def test_aadt_on_real_stations(counts):
    for station in ft.RADAR_SITES:
        result = ft.estimate_aadt(counts[counts["station_id"] == station])
        assert result["months_used"] >= 1
        assert 5_000 < result["aadt"] < 80_000


def test_peak_hour_factor_known_values():
    history = pd.DataFrame({"timestamp": pd.date_range("2019-03-05 07:00", periods=6, freq="15min"),
                            "volume": [10, 200, 250, 300, 250, 10]})
    result = ft.peak_hour_factor(history)
    assert result["peak_hour_start"] == pd.Timestamp("2019-03-05 07:15")
    assert result["phf"] == pytest.approx(1000 / 1200, abs=0.001)


def test_peak_hour_factor_rejects_gaps():
    history = pd.DataFrame({"timestamp": pd.to_datetime(
        ["2019-03-05 07:00", "2019-03-05 07:15", "2019-03-05 09:00", "2019-03-05 09:15"]), "volume": [1, 2, 3, 4]})
    with pytest.raises(ValueError):
        ft.peak_hour_factor(history)


def test_camera_classes():
    classes = ft.load_camera_classes()
    assert list(classes.columns) == ["Light", "Heavy"]
    assert (classes.sum(axis=1) > 0).all()


# ---------------------------------------------------------------- MULTI

def test_multi_string_pages_and_lines():
    assert ft.to_multi_string("crash ahead\nmerge left\n\nexpect delays") == (
        "[jl3]CRASH AHEAD[nl]MERGE LEFT[np][jl3]EXPECT DELAYS")
    assert ft.to_multi_string("") == ""


@pytest.mark.parametrize("bad", ["X" * 19, "A\nB\nC\nD", "A\n\nB\n\nC", "HELLO [fl]", "<SCRIPT>"])
def test_invalid_messages_are_rejected(bad):
    with pytest.raises(ValueError):
        ft.parse_vms_message(bad)


# ---------------------------------------------------------------- switch audit

def good_switch(**changes) -> dict:
    switch = {
        "switch_id": "SW-TEST", "poe_budget_w": 100, "door_open": False,
        "telnet_enabled": False, "http_enabled": False,
        "snmp_sessions": [{"source_ip": "192.0.2.5", "version": "v3", "security_level": "authPriv"}],
        "ports": [
            {"name": "Gi1/1", "role": "signal_controller", "vlan": 10, "admin_up": True, "link_up": True,
             "dot1x_state": "authorized", "poe_watts": 0, "traffic_mbps": 0.5},
            {"name": "Gi1/2", "role": "cctv", "vlan": 30, "admin_up": True, "link_up": True,
             "dot1x_state": "authorized", "poe_watts": 20, "traffic_mbps": 4.0},
            {"name": "Gi1/3", "role": "unused", "admin_up": False, "link_up": False},
        ],
        "uplinks": [{"port": "Gi1/9", "link_up": True, "rx_dbm": -11.0, "latency_ms": 1.0}],
    }
    return {**switch, **changes}


def load(**changes):
    return net.load_switch_export(json.dumps({"switches": [good_switch(**changes)]}))[0]


def rules(switch):
    return {f["rule_id"] for f in net.audit_switch(switch)}


def test_compliant_switch_passes():
    report = net.run_security_audit([load()], AT)
    assert report["findings"] == [] and report["summary"]["overall"] == "PASS"


def test_missing_inputs_never_pass():
    bare = net.load_switch_export('{"switches": [{"switch_id": "SW-X"}]}')
    report = net.run_security_audit(bare, AT)
    assert report["summary"]["overall"] == "INCOMPLETE"
    assert len(report["devices"][0]["not_assessed"]) == 6
    assert "NOT_ASSESSED" in net.report_to_csv(report)


@pytest.mark.parametrize("field,value,rule", [
    ("door_open", True, "SEC-004"), ("telnet_enabled", True, "SEC-006"),
    ("snmp_sessions", [{"source_ip": "192.0.2.9", "version": "v2c"}], "SEC-002"),
    ("snmp_sessions", [{"source_ip": "192.0.2.9", "version": "v1"}], "SEC-002"),
    ("snmp_sessions", [{"source_ip": "192.0.2.9", "version": "v3", "security_level": "authNoPriv"}], "SEC-003"),
])
def test_switch_level_rules(field, value, rule):
    assert rules(load(**{field: value})) == {rule}


@pytest.mark.parametrize("change,rule", [
    ({"dot1x_state": "unauthorized"}, "SEC-001"),
    ({"expected_mac": "02:00:00:00:00:01", "seen_mac": "02:00:00:00:00:02"}, "SEC-001"),
    ({"vlan": 99}, "SEC-007"),
    ({"role": "unused"}, "SEC-005"),
    ({"poe_watts": 31}, "OPS-002"),
])
def test_port_rules(change, rule):
    ports = good_switch()["ports"]
    ports[0] = {**ports[0], **change}
    assert rules(load(ports=ports)) == {rule}


def test_work_order_downgrades_open_door():
    report = net.run_security_audit([load(door_open=True, door_work_order="WO-1")], AT)
    assert report["findings"][0]["severity"] == "info" and report["summary"]["overall"] == "PASS"


@pytest.mark.parametrize("budget,status", [(26.0, "ok"), (25.0, "warning"), (21.0, "critical"), (None, "unknown")])
def test_poe_budget_thresholds(budget, status):
    switch = load(poe_budget_w=budget)
    assert net.poe_summary(switch)["status"] == status
    assert ("OPS-001" in rules(switch)) == (status in ("warning", "critical"))


@pytest.mark.parametrize("uplink,rule", [
    ({"link_up": False}, "OPS-003"), ({"link_up": True, "rx_dbm": -19.0}, "OPS-004"),
    ({"link_up": True, "latency_ms": 25}, "OPS-005"),
])
def test_uplink_rules(uplink, rule):
    assert rules(load(uplinks=[{"port": "Gi1/9", **uplink}])) == {rule}


def test_vlan_traffic():
    traffic = net.vlan_traffic([load()])
    assert dict(zip(traffic["vlan"], traffic["mbps"])) == {10: 0.5, 30: 4.0}


@pytest.mark.parametrize("text", [
    "not json", "{}", '{"switches": []}', '{"switches": [{}]}',
    '{"switches": [{"switch_id": "A", "telnet_enable": true}]}',
    '{"switches": [{"switch_id": "A", "door_open": "false"}]}',
    '{"switches": [{"switch_id": "A"}, {"switch_id": "A"}]}',
    '{"switches": [{"switch_id": "A", "snmp_sessions": [{"source_ip": "x", "version": "2"}]}]}',
])
def test_bad_exports_are_rejected(text):
    with pytest.raises(ValueError):
        net.load_switch_export(text)


def test_report_exports_and_formula_escaping():
    report = net.run_security_audit([load(switch_id="=HYPERLINK(1)", door_open=True)], AT)
    assert json.loads(net.report_to_json(report)) == report
    row = next(csv.DictReader(io.StringIO(net.report_to_csv(report))))
    assert row["switch_id"] == "'=HYPERLINK(1)" and row["rule_id"] == "SEC-004"


# ---------------------------------------------------------------- dashboard smoke test

def test_dashboard_renders_and_validates_drafts():
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_file(DASHBOARD, default_timeout=90).run()
    assert not app.exception and not app.error
    assert len(app.tabs) == 4
    assert any("No switch export loaded" in i.value for i in app.info)

    app.text_area(key="draft").set_value("CRASH AHEAD\nMERGE LEFT").run()
    assert any(c.value == "[jl3]CRASH AHEAD[nl]MERGE LEFT" for c in app.code)
    app.text_area(key="draft").set_value("X" * 40).run()
    assert any("Rejected" in e.value for e in app.error)


# ---------------------------------------------------------------- rolling AADT

def test_rolling_aadt_known_series():
    # 100 vehicles per bin through 2018, 200 per bin through 2019.
    history = pd.concat([flat_days("2018-01-01", "2018-12-31", 100), flat_days("2019-01-01", "2019-12-31", 200)])
    rolling = ft.rolling_aadt(history).set_index("window_end")["aadt"]
    assert rolling.index[0] == pd.Timestamp("2018-12-01") and len(rolling) == 13
    assert rolling["2018-12-01"] == pytest.approx(9600)
    assert rolling["2019-06-01"] == pytest.approx((9600 * 184 + 19200 * 181) / 365)
    assert rolling["2019-12-01"] == pytest.approx(19200)


def test_rolling_aadt_blank_when_coverage_is_thin():
    history = pd.concat([flat_days("2018-01-01", "2018-01-31", 1), flat_days("2019-01-01", "2019-01-31", 1)])
    rolling = ft.rolling_aadt(history)
    assert rolling["aadt"].isna().all() and rolling["months_used"].max() == 1


@pytest.mark.parametrize("station", list(ft.RADAR_SITES))
def test_rolling_window_ending_december_2019_equals_baseline(counts, station):
    history = counts[counts["station_id"] == station]
    baseline = ft.estimate_aadt(history[history["timestamp"].dt.year == data_sources.BASELINE_YEAR])
    row = ft.rolling_aadt(history).set_index("window_end").loc["2019-12-01"]
    if baseline["months_used"] >= ft.MIN_ROLLING_MONTHS:
        assert row["aadt"] == pytest.approx(baseline["aadt"])
    else:
        assert pd.isna(row["aadt"])


def test_rolling_aadt_reaches_the_2021_data(counts):
    latest = ft.rolling_aadt(counts[counts["station_id"] == "10"]).dropna(subset=["aadt"]).iloc[-1]
    assert latest["window_end"].year == 2021


# ---------------------------------------------------------------- sample fixture

SAMPLE = ROOT / "examples" / "sample_cabinet_switch_audit.json"


def test_sample_fixture_shows_all_three_outcomes_and_is_labelled():
    text = SAMPLE.read_text("utf-8")
    notice = net.fixture_notice(text)
    report = net.run_security_audit(net.load_switch_export(text), AT, notice)
    assert {d["switch_id"]: d["status"] for d in report["devices"]} == {
        "SAMPLE-SW-PASS": "PASS", "SAMPLE-SW-FAIL": "FAIL", "SAMPLE-SW-INCOMPLETE": "INCOMPLETE"}
    assert {f["rule_id"] for f in report["findings"]} == {
        "SEC-001", "SEC-002", "SEC-004", "SEC-005", "SEC-006", "SEC-007", "OPS-001", "OPS-003", "OPS-004"}
    assert {f["switch_id"] for f in report["findings"]} == {"SAMPLE-SW-FAIL"}
    assert report["data_source"].startswith("SAMPLE FIXTURE")


def test_normal_export_is_not_marked_sample_and_typos_are_rejected():
    text = json.dumps({"switches": [good_switch()]})
    assert net.fixture_notice(text) is None
    assert net.run_security_audit(net.load_switch_export(text), AT)["data_source"].startswith("Operator")
    with pytest.raises(ValueError, match="top-level"):
        net.load_switch_export(json.dumps({"switches": [good_switch()], "fixture_notise": "x"}))


# ---------------------------------------------------------------- refresh controls

@pytest.mark.parametrize("retrieved,attempt,now,due", [
    (0, 0, 299, False), (0, 0, 300, True), (0, 200, 300, False), (0, 200, 500, True),
])
def test_refresh_due(retrieved, attempt, now, due):
    assert data_sources.refresh_due(retrieved, attempt, 5, now) is due


def run_dashboard():
    from streamlit.testing.v1 import AppTest

    return AppTest.from_file(DASHBOARD, default_timeout=120).run()


def test_refresh_button_reports_success_and_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(data_sources, "refresh", lambda *a, **k: calls.append(1))
    app = run_dashboard()
    next(b for b in app.button if b.label == "Refresh city feeds").click().run()
    assert calls == [1] and any("Feeds updated" in s.value for s in app.success)

    def offline(*args, **kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(data_sources, "refresh", offline)
    next(b for b in app.button if b.label == "Refresh city feeds").click().run()
    assert not app.exception
    assert any("showing the previous snapshot" in e.value for e in app.error)


def test_auto_refresh_downloads_only_when_enabled_and_due(monkeypatch):
    calls = []
    monkeypatch.setattr(data_sources, "refresh", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(data_sources, "refresh_due", lambda *a: not calls)
    app = run_dashboard()
    assert calls == []
    app.toggle(key="auto_refresh").set_value(True).run()
    assert not app.exception and calls == [1]
