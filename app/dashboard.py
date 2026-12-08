"""Streamlit operations dashboard. Run with: streamlit run app/dashboard.py"""

from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import cabinet_switch_security as net  # noqa: E402
from src import data_sources  # noqa: E402
from src import field_telemetry as ft  # noqa: E402

# Dark-surface colours. Status colours are reserved and always paired with an icon and label.
SURFACE, INK, MUTED, GRID = "#191919", "#efefef", "#9c9c9c", "#303030"
SERIES = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23"]
STATUS = {
    "healthy": ("#0aac23", "● No fault reported"),
    "warning": ("#fbb315", "▲ Warning"),
    "critical": ("#dc3c3d", "■ Critical"),
    "unknown": ("#8a8a8a", "○ No recent probe"),
    "archive": ("#338ced", "◆ Count site (archive data)"),
}
STATION_COLOR = {sid: SERIES[i] for i, sid in enumerate(ft.RADAR_SITES)}

st.set_page_config(page_title="Lamar Blvd ITS Operations", page_icon="🚦", layout="wide")
st.markdown(
    """<style>
    .block-container {padding-top: 2.4rem;}
    [data-testid="stMetric"] {background:#191919; border:1px solid rgba(255,255,255,.10);
        border-radius:10px; padding:14px 18px;}
    .vms-sign {background:#050505; border:8px solid #2b2b2b; border-radius:8px; padding:22px 10px;
        text-align:center; font-family:Consolas,'Courier New',monospace; font-weight:700;
        font-size:1.8rem; letter-spacing:.12em; color:#ffb000; min-height:160px; white-space:pre;
        line-height:1.5; overflow-x:auto;}
    </style>""",
    unsafe_allow_html=True,
)


def style_figure(fig: go.Figure, height: int = 320, **layout) -> go.Figure:
    fig.update_layout(
        height=height, paper_bgcolor=SURFACE, plot_bgcolor=SURFACE, font=dict(color=INK, size=13),
        margin=dict(l=55, r=15, t=44, b=45), hoverlabel=dict(bgcolor="#0b0b0b"),
        legend=dict(orientation="h", y=1.02, yanchor="bottom", x=0, traceorder="normal"), **layout,
    )
    fig.update_layout(title_x=0.01)
    fig.update_xaxes(gridcolor=GRID, linecolor="#474747", tickfont=dict(color=MUTED), automargin=True)
    fig.update_yaxes(gridcolor=GRID, linecolor="#474747", tickfont=dict(color=MUTED), automargin=True)
    return fig


def show(fig: go.Figure, key: str) -> None:
    st.plotly_chart(fig, width="stretch", key=key, theme=None, config={"displaylogo": False})


def local(timestamp) -> str:
    return "-" if pd.isna(timestamp) else f"{pd.Timestamp(timestamp).tz_convert(ft.LOCAL_TZ):%Y-%m-%d %H:%M}"


def md_safe(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def sign_face(pages: list[list[str]]) -> None:
    for page in pages or [[]]:
        body = "&#10;".join(md_safe(line) for line in page) or "&nbsp;"
        st.markdown(f'<div class="vms-sign">{body}</div>', unsafe_allow_html=True)


@st.cache_data(show_spinner="Loading count archive")
def counts_data() -> tuple[pd.DataFrame, dict, pd.DataFrame, pd.DataFrame]:
    counts, quality = ft.load_counts()
    rows, rolling = [], {}
    for sid, (name, _, _) in ft.RADAR_SITES.items():
        history = counts[counts["station_id"] == sid]
        baseline = ft.estimate_aadt(history[history["timestamp"].dt.year == data_sources.BASELINE_YEAR])
        rows.append({"station_id": sid, "Station": name, **baseline})
        rolling[sid] = ft.rolling_aadt(history)
    return counts, quality, pd.DataFrame(rows), rolling, ft.load_camera_classes()


def pull_feeds() -> None:
    """Download the live feeds and remember the outcome so it survives a rerun."""
    stamp = f"{pd.Timestamp.now(tz=ft.LOCAL_TZ):%H:%M:%S} (Austin time)"
    try:
        with st.spinner("Downloading from data.austintexas.gov"):
            data_sources.refresh()
    except data_sources.REFRESH_ERRORS as error:
        st.session_state.refresh_result = ("error", f"Refresh failed at {stamp}; showing the previous snapshot. {error}")
    else:
        st.session_state.refresh_result = ("success", f"Feeds updated at {stamp}.")
    st.session_state.last_attempt = time.time()


# --------------------------------------------------------------------------- sidebar & data

with st.sidebar:
    st.header("Data")
    if st.button("Refresh city feeds", width="stretch"):
        pull_feeds()
    if "refresh_result" in st.session_state:
        kind, message = st.session_state.refresh_result
        (st.success if kind == "success" else st.error)(message)
    auto = st.toggle("Auto-refresh", key="auto_refresh", help="Works while this page is open.")
    minutes = st.selectbox("Interval (minutes)", [5, 15, 60], index=1, key="auto_minutes", disabled=not auto)

try:
    snap = ft.load_snapshot()
    counts, quality, aadt, rolling, classes = counts_data()
except FileNotFoundError as error:
    st.error(str(error))
    st.stop()

@st.fragment(run_every=20)
def auto_refresh(retrieved_ts: float, every: int) -> None:
    if data_sources.refresh_due(retrieved_ts, st.session_state.get("last_attempt", 0.0), every, time.time()):
        pull_feeds()
        st.rerun()
    st.caption(f"Auto-refresh every {every} min is on.")


with st.sidebar:
    if auto:
        auto_refresh(snap.as_of.timestamp(), minutes)
    st.caption(f"Feeds downloaded {local(snap.as_of)} (Austin time).")
    st.caption("City of Austin open data, public domain. Read-only: nothing is ever sent to a device.")
    with st.expander("Sources"):
        for name, info in snap.manifest["files"].items():
            st.markdown(f"[{name}]({info['source']}) · {info['rows']:,} rows")

alerts = ft.field_alerts(snap)
alerts.sort(key=lambda a: (net.SEVERITY_RANK[a["severity"]], a["asset"]))
health = ft.asset_health(snap, alerts)
reach = ft.reachability(snap.log, snap.as_of)

st.title("Lamar Boulevard ITS Operations")
st.caption(f"Austin, Texas · {len(snap.signals)} signals · {len(snap.signs)} message signs · "
           f"{len(ft.RADAR_SITES)} radar count sites · real public data as of {local(snap.as_of)}")

tab_map, tab_vms, tab_net, tab_count = st.tabs(
    ["Corridor Map & Health", "Message Signs (NTCIP 1203)", "Cabinet Switch & Security", "Count Station Analytics"]
)

# --------------------------------------------------------------------------- tab 1

assets = []
for s in snap.signals:
    lon, lat = s["location"]["coordinates"]
    assets.append((ft.signal_key(s), s["location_name"].strip(), "Signal", lat, lon, health[ft.signal_key(s)]))
for s in snap.signs:
    lon, lat = s["location"]["coordinates"]
    assets.append((ft.sign_key(s), s["location_name"].strip(), "Message sign", lat, lon, health[ft.sign_key(s)]))
for sid, (name, lat, lon) in ft.RADAR_SITES.items():
    assets.append((f"CS-{sid}", name, "Radar count site", lat, lon, "archive"))

with tab_map:
    probes = int(reach["probes"].sum())
    answered = (reach["online_pct"] * reach["probes"]).sum() / probes if probes else None
    recent = snap.log[(snap.log["timestamp"] >= snap.as_of - pd.Timedelta(days=ft.RECENT_DAYS))
                      & (snap.log["status_desc"] == "online")]
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Probes answered (7 d)", "n/a" if answered is None else f"{answered:.1f}%",
              help="Share of the city's communication checks to cameras, detectors and signs that got a reply.")
    k2.metric("Active alerts", len(alerts))
    k3.metric("Mean daily volume (2019)", f"{aadt['aadt'].sum():,.0f}",
              help="Sum of the six station AADT values. One vehicle can pass several stations.")
    k4.metric("Median probe response (7 d)", "n/a" if recent.empty else f"{recent['delay'].median():.0f} ms",
              help="Network response time of answered probes. This is not a fiber latency measurement.")

    fig = go.Figure()
    for level, (color, label) in STATUS.items():
        group = [a for a in assets if a[5] == level]
        if not group:
            continue
        details = ["<br>".join(x["detail"] for x in alerts if x["asset"] == a[0]) or label for a in group]
        fig.add_trace(go.Scattermap(
            lat=[a[3] for a in group], lon=[a[4] for a in group], mode="markers", name=label,
            marker=dict(size=17 if level != "archive" else 12, color=color),
            customdata=[[a[0], a[2], a[1], info] for a, info in zip(group, details)],
            hovertemplate="<b>%{customdata[0]}</b> · %{customdata[1]}<br>%{customdata[2]}<br>"
                          "%{customdata[3]}<extra></extra>",
        ))
    signs = [a for a in assets if a[2] == "Message sign"]
    fig.add_trace(go.Scattermap(
        lat=[a[3] for a in signs], lon=[a[4] for a in signs], mode="markers", name="White centre = message sign",
        marker=dict(size=7, color="#ffffff"), hoverinfo="skip",
    ))
    style_figure(fig, height=620, map=dict(style="carto-darkmatter",
                                           center=dict(lat=30.2800, lon=-97.758), zoom=11.9))
    fig.update_layout(margin=dict(l=0, r=0, t=36, b=0))
    show(fig, "corridor_map")

    st.subheader("Active alerts")
    if alerts:
        st.dataframe(pd.DataFrame(alerts).rename(columns=str.title), hide_index=True, width="stretch")
    else:
        st.success("The city feeds report no faults on this corridor.")

    st.subheader("Signal cabinets (south to north)")
    cameras = {c["atd_location_id"]: c for c in snap.cameras}
    rows = []
    for s in snap.signals:
        key = ft.signal_key(s)
        camera = cameras.get(s["atd_location_id"], {})
        here = reach[reach["location_id"] == s["atd_location_id"]]
        detectors = [d for d in snap.detectors if d.get("signal_id") == s["signal_id"]]
        rows.append({
            "ID": key, "Location": s["location_name"].strip(), "Status": STATUS[health[key]][1],
            "Detectors OK": f"{sum(d.get('detector_status') == 'OK' for d in detectors)}/{len(detectors)}",
            "Probes answered %": None if here.empty else
            round((here["online_pct"] * here["probes"]).sum() / here["probes"].sum(), 1),
            "Camera image": camera.get("screenshot_address"),
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                 column_config={"Camera image": st.column_config.LinkColumn(display_text="open")})

# --------------------------------------------------------------------------- tab 2

with tab_vms:
    by_id = {s["dms_id"]: s for s in snap.signs}
    dms_id = st.selectbox("Sign", list(by_id),
                          format_func=lambda i: f"DMS-{i} — {by_id[i]['location_name'].strip()}")
    sign = by_id[dms_id]
    log = snap.log[(snap.log["location_id"] == sign["atd_location_id"])
                   & (snap.log["device_type"] == "digital_message_sign")].sort_values("timestamp")

    message = (sign.get("dms_message") or "").strip()
    st.subheader("Reported by the city")
    r1, r2, r3, r4 = st.columns(4)
    r1.metric("Asset status", (sign.get("dms_status") or "unknown").replace("_", " ").title())
    r2.metric("Direction", (sign.get("dms_direction") or "unknown").title())
    r3.metric("Last probe", log["status_desc"].iloc[-1] if len(log) else "none")
    r4.metric("Answered (30 d)", f"{100 * (log['status_desc'] == 'online').mean():.0f}%" if len(log) else "n/a",
              help=f"{len(log)} probes")
    if message:
        st.code(message, language=None)
    else:
        st.info("The feed reports no active message for this sign (blank).")
    if sign.get("message_time"):
        st.caption(f"Message field last changed {local(sign['message_time'])}. The feed updates hourly.")

    if len(log):
        daily = log.assign(day=log["timestamp"].dt.tz_convert(ft.LOCAL_TZ).dt.date,
                           online=log["status_desc"] == "online").groupby("day")["online"].mean() * 100
        # Markers, not bars: a day at 0% must stay visible.
        fig = go.Figure(go.Scatter(x=list(daily.index), y=daily.values, mode="markers",
                                   marker=dict(color=SERIES[0], size=9),
                                   hovertemplate="%{x}<br>%{y:.0f}% answered<extra></extra>"))
        style_figure(fig, height=230, title=dict(text="Probes answered per day (%)", font=dict(size=15)))
        fig.update_yaxes(range=[-8, 108], tickvals=[0, 25, 50, 75, 100])
        show(fig, "sign_reach")
    st.caption("Pixel health, supply voltage, cabinet temperature and dimming level are NTCIP 1203 objects "
               "that the city does not publish, so they are not shown.")

    st.divider()
    st.subheader("Compose and preview a message")
    st.warning("Preview only. This app has no write path to any sign.")
    left, right = st.columns([2, 3])
    with left:
        text = st.text_area("Advisory text", key="draft", height=150,
                            help=f"Up to {ft.VMS_MAX_PAGES} pages of {ft.VMS_LINES_PER_PAGE} lines, "
                                 f"{ft.VMS_CHARS_PER_LINE} characters each (assumed sign size). "
                                 "A blank line starts page 2.")
    with right:
        try:
            pages = ft.parse_vms_message(text)
        except ValueError as error:
            st.error(f"Rejected: {error}")
        else:
            sign_face(pages)
            st.code(ft.to_multi_string(text) or "(blank)", language=None)

# --------------------------------------------------------------------------- tab 3

with tab_net:
    st.markdown("No agency publishes cabinet switch state, so nothing is shown until you load an export "
                "from your own switches. The file stays on this computer. Format: see `README.md`. "
                "To try the audit, load `examples/sample_cabinet_switch_audit.json` (a labelled sample, "
                "not a real network).")
    upload = st.file_uploader("Switch export (JSON)", type="json")
    switches = notice = None
    if upload is None:
        st.info("No switch export loaded.")
    else:
        try:
            export = upload.getvalue().decode("utf-8-sig")
            switches = net.load_switch_export(export)
            notice = net.fixture_notice(export)
        except (ValueError, UnicodeDecodeError) as error:
            st.error(f"Could not read the export. {error}")

    if notice:
        st.warning(f"SAMPLE FIXTURE, not a real network. {notice}")
    if switches:
        by_switch = {s.switch_id: s for s in switches}
        switch = by_switch[st.selectbox("Cabinet switch", list(by_switch))]
        poe = net.poe_summary(switch)
        s1, s2, s3, s4 = st.columns(4)
        s1.metric("PoE+ load", "n/a" if poe["used_w"] is None else f"{poe['used_w']:.1f} W",
                  None if poe["utilization_pct"] is None else
                  f"{poe['utilization_pct']}% of {poe['budget_w']:.0f} W", delta_color="off", delta_arrow="off")
        s2.metric("Temperature", "n/a" if switch.temp_c is None else f"{switch.temp_c:.1f} °C")
        s3.metric("Cabinet door", {True: "OPEN", False: "Closed", None: "n/a"}[switch.door_open])
        s4.metric("Management IP", switch.mgmt_ip or "n/a")

        st.subheader("Ports")
        st.dataframe(net.port_table(switch), hide_index=True, width="stretch", column_config={
            "PoE+ %": st.column_config.ProgressColumn("PoE+ % of 30 W", min_value=0, max_value=100,
                                                      format="%.0f%%"),
        })
        left, right = st.columns(2)
        with left:
            st.subheader("VLAN traffic")
            traffic = net.vlan_traffic([switch])
            if traffic.empty:
                st.info("The export has no per-port traffic readings.")
            else:
                fig = go.Figure(go.Bar(
                    x=traffic["mbps"], y=[f"VLAN {r.vlan} · {r.name}" for r in traffic.itertuples()],
                    orientation="h", marker=dict(color=SERIES[0], cornerradius=4),
                    hovertemplate="%{y}<br>%{x:.2f} Mbps<extra></extra>",
                ))
                style_figure(fig, height=260, bargap=0.35)
                fig.update_xaxes(title="Mbps")
                fig.update_yaxes(autorange="reversed", showgrid=False)
                show(fig, "vlan_traffic")
        with right:
            st.subheader("SFP uplinks and RSTP")
            if switch.uplinks:
                st.dataframe(pd.DataFrame([vars(u) for u in switch.uplinks]), hide_index=True, width="stretch")
            else:
                st.info("The export lists no uplinks.")

        st.divider()
        # An audit belongs to the file it ran against.
        if st.session_state.get("audit_file") != upload.file_id:
            st.session_state.audit_file, st.session_state.audit = upload.file_id, None
        if st.button("Run DTS Security Compliance Audit", type="primary"):
            st.session_state.audit = net.run_security_audit(switches, datetime.now(), notice)
        report = st.session_state.get("audit")
        if report:
            summary = report["summary"]
            a1, a2, a3, a4 = st.columns(4)
            a1.metric("Overall", summary["overall"])
            a2.metric("Passed", f"{summary['switches_passed']} / {summary['switches_audited']}")
            a3.metric("Failed", summary["switches_failed"])
            a4.metric("Incomplete", summary["switches_incomplete"])
            if report["findings"]:
                st.dataframe(pd.DataFrame(report["findings"])[net.CSV_FIELDS], hide_index=True, width="stretch")
            for device in report["devices"]:
                if device["not_assessed"]:
                    st.warning(f"{device['switch_id']} not assessed: {', '.join(device['not_assessed'])}")
            stamp = report["generated_at"].replace(":", "").replace("-", "")
            prefix = "SAMPLE_dts_audit" if notice else "dts_audit"
            b1, b2, _ = st.columns([1, 1, 3])
            b1.download_button("Download JSON", net.report_to_json(report), f"{prefix}_{stamp}.json",
                               "application/json", width="stretch")
            b2.download_button("Download CSV", net.report_to_csv(report), f"{prefix}_{stamp}.csv",
                               "text/csv", width="stretch")

# --------------------------------------------------------------------------- tab 4

with tab_count:
    ids = list(ft.RADAR_SITES)
    label = lambda i: f"CS-{i} — {ft.RADAR_SITES[i][0]}"  # noqa: E731
    first, last = counts["timestamp"].min().date(), counts["timestamp"].max().date()
    st.caption(f"City radar counts, {first} to {last}. All four lanes, both directions combined.")

    f1, f2, f3 = st.columns([3, 1, 1])
    chosen = f1.multiselect("Stations", ids, default=ids[:2], format_func=label)
    start = f2.date_input("Start date", datetime(2019, 3, 4).date(), min_value=first, max_value=last)
    days = f3.select_slider("Days shown", options=[1, 3, 7, 14, 28], value=7)
    begin = pd.Timestamp(start)
    window = counts[(counts["timestamp"] >= begin) & (counts["timestamp"] < begin + pd.Timedelta(days=days))]
    grid = pd.date_range(begin, periods=days * ft.INTERVALS_PER_DAY, freq="15min")

    if not chosen:
        st.info("Select at least one station.")
    else:
        for column, title, unit in (("volume", "15-minute volume", "vehicles"),
                                    ("speed_mph", "Average speed", "mph")):
            fig = go.Figure()
            for sid in chosen:
                # Reindex so that missing bins show as gaps instead of straight lines.
                series = window[window["station_id"] == sid].set_index("timestamp")[column].reindex(grid)
                fig.add_trace(go.Scatter(
                    x=grid, y=series, name=f"CS-{sid}", mode="lines", connectgaps=False,
                    line=dict(width=2, color=STATION_COLOR[sid]), hovertemplate=f"%{{y:,}} {unit}",
                ))
            style_figure(fig, height=290, hovermode="x unified", showlegend=True,
                         title=dict(text=f"{title} ({unit})", font=dict(size=15), y=0.97))
            fig.update_layout(legend=dict(x=1, xanchor="right"))
            show(fig, f"series_{column}")

    st.subheader("AADT: 2019 baseline and rolling 12-month")
    summary_rows = []
    fig = go.Figure()
    for row in aadt.itertuples():
        series = rolling[row.station_id]
        valid = series.dropna(subset=["aadt"])
        latest = valid.iloc[-1] if len(valid) else None
        summary_rows.append({
            "ID": f"CS-{row.station_id}", "Station": row.Station,
            "2019 baseline": round(row.aadt), "2019 months": row.months_used,
            "Latest rolling": None if latest is None else round(latest["aadt"]),
            "Window ends": None if latest is None else f"{latest['window_end']:%b %Y}",
            "Months in window": None if latest is None else int(latest["months_used"]),
            "Estimated slots": None if latest is None else int(latest["estimated_slots"]),
            "Change vs 2019 %": None if latest is None else round(100 * (latest["aadt"] / row.aadt - 1), 1),
        })
        fig.add_trace(go.Scatter(
            x=series["window_end"], y=100 * series["aadt"] / row.aadt, name=f"CS-{row.station_id}",
            mode="lines", connectgaps=False, line=dict(width=2, color=STATION_COLOR[row.station_id]),
            customdata=series["aadt"], hovertemplate="%{customdata:,.0f} (%{y:.0f}%)",
        ))
    st.dataframe(pd.DataFrame(summary_rows), hide_index=True, width="stretch")
    fig.add_hline(y=100, line=dict(color=MUTED, width=1, dash="dash"))
    style_figure(fig, height=320, hovermode="x unified",
                 title=dict(text="Rolling AADT as % of each station's 2019 baseline", font=dict(size=15), y=0.97))
    fig.update_layout(legend=dict(x=1, xanchor="right"))
    fig.update_xaxes(title="12-month window ending")
    show(fig, "rolling_aadt")
    st.caption("FHWA-style slot averages: each weekday and 15-minute slot is averaged per month. A rolling "
               f"value needs {ft.MIN_ROLLING_MONTHS} usable months. 'Estimated slots' counts slot averages with "
               "no reading, filled from the same time on other weekdays. The archive has no data from December "
               "2019 to March 2020. Compare 'Window ends' before comparing stations.")
    with st.expander("Data cleaning applied"):
        st.json(quality)

    st.divider()
    left, right = st.columns(2)
    with left:
        st.subheader("Peak-hour factor")
        p1, p2 = st.columns(2)
        station = p1.selectbox("Station", ids, format_func=label, key="phf_station")
        history = counts[counts["station_id"] == station]
        full_days = [d.date() for d in ft.daily_volumes(history).index]
        if not full_days:
            st.info("This station has no complete day.")
        else:
            wanted = datetime(2019, 3, 5).date()
            day = p2.selectbox("Day (complete days only)", full_days,
                               index=full_days.index(wanted) if wanted in full_days else 0)
            result = ft.peak_hour_factor(history[history["timestamp"].dt.date == day])
            m1, m2, m3 = st.columns(3)
            m1.metric("PHF", f"{result['phf']:.3f}")
            m2.metric("Peak hour volume", f"{result['peak_hour_volume']:,}")
            m3.metric("Peak 15 min", f"{result['peak_15min_volume']:,}")
            st.caption(f"Peak hour starts {result['peak_hour_start']:%H:%M}. PHF = V / (4 × V15).")
    with right:
        st.subheader("Manual PHF calculator")
        cols = st.columns(4)
        bins = [cols[i].number_input(f"Q{i + 1} count", min_value=0, value=0, step=10) for i in range(4)]
        st.metric("PHF", f"{sum(bins) / (4 * max(bins)):.3f}" if max(bins) else "enter counts")

    st.subheader("Vehicle classification (light / heavy)")
    shares = 100 * classes.div(classes.sum(axis=1), axis=0)
    fig = go.Figure()
    for color, group in zip(SERIES, shares.columns):
        fig.add_trace(go.Bar(
            y=list(shares.index), x=shares[group], name=group, orientation="h",
            marker=dict(color=color, line=dict(color=SURFACE, width=2)),
            text=[f"{v:.1f}%" for v in shares[group]], textposition="inside",
            hovertemplate="%{y}<br>" + group + ": %{x:.1f}%<extra></extra>",
        ))
    style_figure(fig, height=220, barmode="stack", bargap=0.35)
    fig.update_xaxes(title="Share of detected vehicles (%)", range=[0, 100])
    fig.update_yaxes(autorange="reversed", showgrid=False)
    show(fig, "class_mix")
    st.dataframe(classes, width="stretch")
    st.warning("Read with care. These come from the city's camera detectors (2019) at intersections north of "
               "the radar sites. They flag only light or heavy, not the FHWA 13 classes, the city no longer "
               "maintains the devices, and the heavy share is high for an urban arterial.")
