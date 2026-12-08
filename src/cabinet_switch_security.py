"""Cabinet switch model and IT/DTS compliance audit.

No agency publishes switch state, so this module generates none. It audits a JSON
export that you collect from your own switches (format in README.md).

A control whose inputs are missing is reported as NOT ASSESSED. It never passes
by default.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field, fields
from datetime import datetime

import pandas as pd

VLANS = {10: "Signal Controllers", 20: "VMS Boards", 30: "CCTV & Detectors", 99: "Management / SNMPv3"}
ROLE_VLAN = {"signal_controller": 10, "vms_controller": 20, "cctv": 30, "radar_detector": 30, "management": 99}

POE_PORT_MAX_W = 30.0  # IEEE 802.3at (PoE+) maximum at the sourcing port
POE_WARN_PCT, POE_CRIT_PCT = 80.0, 95.0
SFP_RX_WARN_DBM, SFP_RX_CRIT_DBM = -18.0, -22.0  # policy defaults; tune to your optics
LATENCY_WARN_MS = 10.0

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


@dataclass
class SwitchPort:
    name: str
    role: str | None = None
    vlan: int | None = None
    admin_up: bool | None = None
    link_up: bool | None = None
    expected_mac: str | None = None
    seen_mac: str | None = None
    dot1x_state: str | None = None  # authorized | unauthorized | idle
    poe_watts: float | None = None
    traffic_mbps: float | None = None


@dataclass
class SFPUplink:
    port: str
    neighbor: str | None = None
    link_up: bool | None = None
    tx_dbm: float | None = None
    rx_dbm: float | None = None
    latency_ms: float | None = None
    rstp_role: str | None = None  # root | designated | alternate | disabled
    rstp_state: str | None = None  # forwarding | discarding


@dataclass
class SNMPSession:
    source_ip: str
    version: str  # v1 | v2c | v3
    security_level: str | None = None  # noAuthNoPriv | authNoPriv | authPriv


@dataclass
class CabinetSwitch:
    switch_id: str
    cabinet_id: str | None = None
    mgmt_ip: str | None = None
    ports: list[SwitchPort] = field(default_factory=list)
    uplinks: list[SFPUplink] = field(default_factory=list)
    snmp_sessions: list[SNMPSession] | None = None  # [] means polled and none seen
    door_open: bool | None = None
    door_work_order: str | None = None
    telnet_enabled: bool | None = None
    http_enabled: bool | None = None
    poe_budget_w: float | None = None
    temp_c: float | None = None


# --------------------------------------------------------------------------- import

_BOOL = {"admin_up", "link_up", "door_open", "telnet_enabled", "http_enabled"}
_NUMBER = {"poe_watts", "traffic_mbps", "tx_dbm", "rx_dbm", "latency_ms", "poe_budget_w", "temp_c"}
_ENUMS = {
    "dot1x_state": {"authorized", "unauthorized", "idle"},
    "version": {"v1", "v2c", "v3"},
    "security_level": {"noAuthNoPriv", "authNoPriv", "authPriv"},
}


def _build(cls, raw, where: str):
    """Strict construction: a misspelled key must not silently skip a control."""
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: expected an object")
    allowed = {f.name for f in fields(cls)}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"{where}: unknown field(s) {', '.join(unknown)}")
    for key, value in raw.items():
        if value is None or key in ("ports", "uplinks", "snmp_sessions"):
            continue
        if key in _BOOL:
            ok = isinstance(value, bool)
        elif key in _NUMBER:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif key == "vlan":
            ok = isinstance(value, int) and not isinstance(value, bool)
        else:
            ok = isinstance(value, str) and (key not in _ENUMS or value in _ENUMS[key])
        if not ok:
            raise ValueError(f"{where}: invalid value for {key}: {value!r}")
    try:
        return cls(**raw)
    except TypeError as error:
        raise ValueError(f"{where}: {error}") from None


def _build_list(cls, raw, where: str) -> list:
    if not isinstance(raw, list):
        raise ValueError(f"{where}: expected a list")
    return [_build(cls, item, f"{where}[{i}]") for i, item in enumerate(raw)]


_TOP_LEVEL = {"switches", "fixture_notice"}


def fixture_notice(text: str) -> str | None:
    """The label of a sample file, or None for a normal export."""
    document = json.loads(text)
    notice = document.get("fixture_notice") if isinstance(document, dict) else None
    return str(notice) if notice else None


def load_switch_export(text: str) -> list[CabinetSwitch]:
    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"Not valid JSON: {error}") from None
    if not isinstance(document, dict) or not isinstance(document.get("switches"), list) or not document["switches"]:
        raise ValueError('Expected {"switches": [ ... ]} with at least one switch')
    unknown = sorted(set(document) - _TOP_LEVEL)
    if unknown:
        raise ValueError(f"unknown top-level field(s) {', '.join(unknown)}")
    switches = []
    for i, raw in enumerate(document["switches"]):
        where = f"switches[{i}]"
        switch = _build(CabinetSwitch, raw, where)
        switch.ports = _build_list(SwitchPort, raw.get("ports") or [], f"{where}.ports")
        switch.uplinks = _build_list(SFPUplink, raw.get("uplinks") or [], f"{where}.uplinks")
        if raw.get("snmp_sessions") is not None:
            switch.snmp_sessions = _build_list(SNMPSession, raw["snmp_sessions"], f"{where}.snmp_sessions")
        switches.append(switch)
    ids = [s.switch_id for s in switches]
    if len(set(ids)) != len(ids):
        raise ValueError("switch_id values must be unique")
    return switches


# --------------------------------------------------------------------------- summaries

def poe_summary(switch: CabinetSwitch) -> dict:
    readings = [p.poe_watts for p in switch.ports if p.poe_watts is not None]
    used = round(sum(readings), 1) if readings else None
    if used is None or not switch.poe_budget_w:
        return {"used_w": used, "budget_w": switch.poe_budget_w, "utilization_pct": None, "status": "unknown"}
    pct = round(100 * used / switch.poe_budget_w, 1)
    status = "critical" if pct >= POE_CRIT_PCT else "warning" if pct >= POE_WARN_PCT else "ok"
    return {"used_w": used, "budget_w": switch.poe_budget_w, "utilization_pct": pct, "status": status}


def port_table(switch: CabinetSwitch) -> pd.DataFrame:
    return pd.DataFrame([{
        "Port": p.name, "Role": p.role, "VLAN": p.vlan, "Admin up": p.admin_up, "Link up": p.link_up,
        "802.1X": p.dot1x_state, "MAC seen": p.seen_mac, "PoE+ W": p.poe_watts,
        "PoE+ %": None if p.poe_watts is None else round(100 * p.poe_watts / POE_PORT_MAX_W, 1),
        "Mbps": p.traffic_mbps,
    } for p in switch.ports])


def vlan_traffic(switches: list[CabinetSwitch]) -> pd.DataFrame:
    totals: dict[int, float] = {}
    for switch in switches:
        for p in switch.ports:
            if p.vlan is not None and p.traffic_mbps is not None:
                totals[p.vlan] = totals.get(p.vlan, 0.0) + p.traffic_mbps
    return pd.DataFrame(
        [{"vlan": v, "name": VLANS.get(v, "Not in policy"), "mbps": round(m, 2)} for v, m in sorted(totals.items())],
        columns=["vlan", "name", "mbps"],
    )


# --------------------------------------------------------------------------- audit

def unassessed_controls(switch: CabinetSwitch) -> list[str]:
    """Security controls that cannot be evaluated because inputs are missing."""
    missing = []
    ports = switch.ports
    if not ports or any(
        p.link_up is None or (p.link_up and p.dot1x_state is None and not (p.seen_mac and p.expected_mac))
        for p in ports
    ):
        missing.append("802.1X / MAC access")
    if not ports or any(p.role is None or (p.role == "unused" and p.admin_up is None) for p in ports):
        missing.append("unused ports")
    if not ports or any(p.role is None or (p.role in ROLE_VLAN and p.vlan is None) for p in ports):
        missing.append("VLAN segmentation")
    if switch.snmp_sessions is None or any(
        s.version == "v3" and s.security_level is None for s in switch.snmp_sessions
    ):
        missing.append("SNMP version")
    if switch.door_open is None:
        missing.append("cabinet door")
    if switch.telnet_enabled is None or switch.http_enabled is None:
        missing.append("management services")
    return missing


def audit_switch(switch: CabinetSwitch) -> list[dict]:
    findings: list[dict] = []

    def add(rule: str, severity: str, category: str, target: str, detail: str, fix: str) -> None:
        findings.append({
            "rule_id": rule, "severity": severity, "category": category,
            "switch_id": switch.switch_id, "cabinet_id": switch.cabinet_id or "",
            "target": target, "detail": detail, "remediation": fix,
        })

    for p in switch.ports:
        unknown_mac = bool(p.seen_mac and p.expected_mac and p.seen_mac.lower() != p.expected_mac.lower())
        if p.link_up is not False and (unknown_mac or p.dot1x_state == "unauthorized"):
            add("SEC-001", "critical", "security", p.name,
                f"802.1X violation: unauthorized device {p.seen_mac or '(MAC not reported)'}",
                "Shut the port, locate the device, and enforce 802.1X with a restrict or shutdown action.")
        if p.role == "unused" and p.admin_up:
            add("SEC-005", "medium", "security", p.name, "Unused port is administratively up",
                "Shut down spare ports and move them to an unused VLAN.")
        expected = ROLE_VLAN.get(p.role)
        if expected is not None and p.vlan is not None and p.vlan != expected:
            add("SEC-007", "high", "security", p.name,
                f"{p.role.replace('_', ' ')} is on VLAN {p.vlan}; policy requires VLAN {expected}",
                f"Reassign the access port to VLAN {expected}.")
        if p.poe_watts is not None and p.poe_watts > POE_PORT_MAX_W:
            add("OPS-002", "high", "availability", p.name,
                f"Port draws {p.poe_watts} W, above the {POE_PORT_MAX_W:.0f} W PoE+ limit",
                "Check the powered device; use a dedicated supply or injector.")

    for session in switch.snmp_sessions or []:
        if session.version in ("v1", "v2c"):
            add("SEC-002", "high", "security", session.source_ip,
                f"Unencrypted SNMP{session.version} polling from {session.source_ip}",
                "Disable v1/v2c communities and require SNMPv3 authPriv.")
        elif session.security_level not in (None, "authPriv"):
            add("SEC-003", "medium", "security", session.source_ip,
                f"SNMPv3 session uses {session.security_level} (no privacy)",
                "Require the authPriv security level.")

    if switch.door_open:
        if switch.door_work_order:
            add("SEC-004", "info", "security", "cabinet door",
                f"Door open under work order {switch.door_work_order}", "No action; confirm closure afterwards.")
        else:
            add("SEC-004", "critical", "security", "cabinet door", "Cabinet door tamper: open with no work order",
                "Dispatch a technician and review switch logs.")

    cleartext = [n for n, on in (("Telnet", switch.telnet_enabled), ("HTTP", switch.http_enabled)) if on]
    if cleartext:
        add("SEC-006", "high", "security", "management plane",
            f"Cleartext management enabled: {' and '.join(cleartext)}",
            "Disable it and allow SSH / HTTPS from VLAN 99 only.")

    poe = poe_summary(switch)
    if poe["status"] in ("warning", "critical"):
        add("OPS-001", "high" if poe["status"] == "critical" else "medium", "availability", "PoE+ budget",
            f"PoE+ load {poe['used_w']} W is {poe['utilization_pct']}% of {poe['budget_w']:.0f} W",
            "Shed or re-home powered devices, or install a larger supply.")

    for link in switch.uplinks:
        if link.link_up is False:
            add("OPS-003", "high", "availability", link.port, f"SFP uplink to {link.neighbor or '?'} is down",
                "Test the fiber span with an OTDR and check the SFP module.")
            continue
        if link.rx_dbm is not None and link.rx_dbm <= SFP_RX_WARN_DBM:
            add("OPS-004", "high" if link.rx_dbm <= SFP_RX_CRIT_DBM else "medium", "availability", link.port,
                f"Low optical receive power {link.rx_dbm} dBm", "Clean connectors and inspect splices.")
        if link.latency_ms is not None and link.latency_ms > LATENCY_WARN_MS:
            add("OPS-005", "medium", "availability", link.port, f"Uplink latency {link.latency_ms} ms",
                "Check for congestion or an unexpected ring path.")
    return findings


def run_security_audit(switches: list[CabinetSwitch], at: datetime, notice: str | None = None) -> dict:
    findings = sorted(
        (f for s in switches for f in audit_switch(s)),
        key=lambda f: (SEVERITY_RANK[f["severity"]], f["switch_id"], f["rule_id"]),
    )
    devices = []
    for s in switches:
        security = [f for f in findings
                    if f["switch_id"] == s.switch_id and f["category"] == "security" and f["severity"] != "info"]
        missing = unassessed_controls(s)
        devices.append({
            "switch_id": s.switch_id, "cabinet_id": s.cabinet_id, "mgmt_ip": s.mgmt_ip,
            "security_findings": len(security), "not_assessed": missing,
            "status": "FAIL" if security else "INCOMPLETE" if missing else "PASS",
        })
    statuses = [d["status"] for d in devices]
    overall = ("FAIL" if "FAIL" in statuses else
               "PASS" if statuses and set(statuses) == {"PASS"} else "INCOMPLETE")
    return {
        "report": "DTS network onboarding compliance audit",
        "data_source": f"SAMPLE FIXTURE, not a real network: {notice}" if notice
        else "Operator-supplied switch export; accuracy depends on the collector",
        "generated_at": at.isoformat(timespec="seconds"),
        "summary": {
            "switches_audited": len(switches),
            "switches_passed": statuses.count("PASS"),
            "switches_failed": statuses.count("FAIL"),
            "switches_incomplete": statuses.count("INCOMPLETE"),
            "overall": overall,
            "findings_by_severity": {k: sum(f["severity"] == k for f in findings) for k in SEVERITY_RANK},
        },
        "devices": devices,
        "findings": findings,
    }


CSV_FIELDS = ["rule_id", "severity", "category", "switch_id", "cabinet_id", "target", "detail", "remediation"]


def report_to_json(report: dict) -> str:
    return json.dumps(report, indent=2)


def _spreadsheet_safe(value: str) -> str:
    """Stop imported text from being executed as a formula when the CSV is opened."""
    return "'" + value if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


def report_to_csv(report: dict) -> str:
    """One row per finding, plus one NOT_ASSESSED row per missing control."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    rows = list(report["findings"])
    for device in report["devices"]:
        rows += [{
            "rule_id": "NOT_ASSESSED", "severity": "info", "category": "security",
            "switch_id": device["switch_id"], "cabinet_id": device["cabinet_id"] or "",
            "target": control, "detail": "Inputs missing from the export", "remediation": "Collect and re-run.",
        } for control in device["not_assessed"]]
    writer.writerows({k: _spreadsheet_safe(str(v)) for k, v in row.items()} for row in rows)
    return buffer.getvalue()
