# municipal-its-cabinet-telemetry-hub

Operations dashboard prototype for municipal ITS field equipment, built on **real City of
Austin open data** for Lamar Boulevard, plus a cabinet switch security audit that runs on
**your own** switch export.

The dashboard simulates nothing. Where nothing real exists, it says so and shows nothing.
The one exception to "real data" in this repository is a labelled
[sample switch file](examples/sample_cabinet_switch_audit.json) for trying the audit.

> Independent prototype. Not affiliated with or endorsed by the City of Austin.

![Corridor map and device health on the Lamar Boulevard dashboard](docs/dashboard.png)

## Architecture

```
  data.austintexas.gov (public domain)              Your switches
  +-----------------------------------+             +---------------------+
  | signals, flash status, cameras,   |             | collector of your   |
  | detectors, message signs,         |             | choice (not part of |
  | device probe log, radar counts,   |             | this repository)    |
  | camera vehicle counts             |             +----------+----------+
  +-----------------+-----------------+                        |
                    | HTTPS, read-only                         | JSON export
                    v                                          v
        src/data_sources.py                    src/cabinet_switch_security.py
          data/ + manifest.json                  strict import, audit rules,
                    |                            JSON / CSV compliance report
                    v                                          |
        src/field_telemetry.py                                 |
          reachability, alerts, AADT, PHF                      |
                    +----------------------+-------------------+
                                           v
                              app/dashboard.py (Streamlit, localhost)
              Map & health | Message signs | Switch & security | Counts
```

## Quick start

Needs Python 3.10 or newer. A data snapshot is included, so the app starts without
downloading anything (the map background tiles do need internet).

**Windows (PowerShell)**

```powershell
.\run.ps1            # create .venv, install, launch the dashboard
.\run.ps1 test       # run the tests
.\run.ps1 refresh    # download the latest city feeds
```

If script execution is blocked: `powershell -ExecutionPolicy Bypass -File .\run.ps1`

**Linux / macOS**

```bash
make run             # or: ./run.sh
make test            # or: ./run.sh test
make refresh         # or: ./run.sh refresh
```

**Manual**

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app/dashboard.py
```

`python -m src.data_sources --all` also re-downloads the 2017-2021 count archive.

In the sidebar, **Refresh city feeds** downloads the latest status feeds, and
**Auto-refresh** repeats that every 5, 15 or 60 minutes while the page is open. Both
rewrite the live files in `data/`, so Git will show them as changed. The count archive
is historical and is not re-downloaded by either.

## Capabilities

| Capability | Source | Freshness | Limit |
|---|---|---|---|
| Corridor map and health, 8 signals | [Signals](https://data.austintexas.gov/d/p53x-x73x), [signal status](https://data.austintexas.gov/d/5zpr-dehc) | Live feed snapshot | "No fault reported" is not proof of correct operation |
| Camera, detector and sign reachability | [Network device status log](https://data.austintexas.gov/d/pj7k-98z2) | Daily | Probe response time, not fiber latency |
| Cameras and detectors | [Cameras](https://data.austintexas.gov/d/b4k4-adkb), [detectors](https://data.austintexas.gov/d/qpuw-8eeb) | Live feed snapshot | No video bitrate published |
| 4 message signs: status and current text | [Dynamic message signs](https://data.austintexas.gov/d/4r2j-b4rx) | Hourly | No pixel, power, temperature or dimming data |
| MULTI composer and preview | Your text | n/a | Preview only; sign size 3 x 18 is assumed |
| Volume, speed, PHF, 2019 AADT baseline and rolling 12-month AADT at 6 sites | [Radar traffic counts](https://data.austintexas.gov/d/i626-g7ub) | **2017-2021 archive** | City stopped publishing in 2021; two sites stop in 2020 |
| Vehicle classification | [Camera traffic counts](https://data.austintexas.gov/d/sh59-i6y9) | **2019 archive** | Light / heavy only, **not FHWA 13-bin**; other intersections |
| VLAN, PoE+, SFP, RSTP, 802.1X, SNMP, door tamper | Your switch export | When collected | Nothing shown until a file is loaded |

## Method notes

- **AADT**: follows the slot-average formula of the FHWA Traffic Monitoring Guide. Each
  weekday and 15-minute slot is averaged per month, weekdays are weighted by their count
  in the month, and months by their length. No external seasonal factors are applied.
- **Why not whole days only**: from April 2020 no Monday in this archive has all 96
  intervals, and from April 2021 one night-time slot is usually missing. Dropping whole
  days would hide most of the pandemic-era change.
- **Gap filling**: a month is used only with at least 99% of its 672 slots observed. A
  slot with no reading takes that month's average for the same time of day. The count is
  shown as "Estimated slots". These are the only estimated values in the dashboard.
- **Rolling AADT**: the same method over the trailing 12 months, at each month end. A
  window needs at least 8 usable months. The archive has no data from December 2019 to
  March 2020.
- **PHF**: peak hour volume / (4 x busiest 15 minutes), contiguous intervals only.
- **Count cleaning**: off-grid timestamps and intervals without exactly four lane records
  are dropped; speeds above 100 mph are blanked. The dashboard shows how many.
- **Lanes**: radar detectors named `*_in` and `*_out` are treated as separate lanes and
  summed with the others.
- Every file in `data/` has its dataset id, query and retrieval time in
  `data/manifest.json`.

## Try the switch audit with the sample file

Open the **Cabinet Switch & Security** tab and upload
[`examples/sample_cabinet_switch_audit.json`](examples/sample_cabinet_switch_audit.json).

> **This file is a schema fixture, not data.** Every value in it is invented to exercise
> the import parser and the audit rules. It does not describe any City of Austin cabinet
> or any other real network. It uses documentation IP addresses and `SAMPLE-` names.

It holds three switches, one for each outcome: `SAMPLE-SW-PASS`, `SAMPLE-SW-FAIL` and
`SAMPLE-SW-INCOMPLETE`. The dashboard and the downloaded report are both marked as sample
output. It never touches the corridor feeds in `data/`.

## Switch export format

```
{"switches": [ {
    "switch_id": string (required, unique),
    "cabinet_id": string, "mgmt_ip": string,
    "poe_budget_w": number, "temp_c": number,
    "door_open": boolean, "door_work_order": string,
    "telnet_enabled": boolean, "http_enabled": boolean,
    "ports": [ {"name" (required), "role", "vlan", "admin_up", "link_up",
                "expected_mac", "seen_mac", "dot1x_state", "poe_watts", "traffic_mbps"} ],
    "uplinks": [ {"port" (required), "neighbor", "link_up", "tx_dbm", "rx_dbm",
                  "latency_ms", "rstp_role", "rstp_state"} ],
    "snmp_sessions": [ {"source_ip" (required), "version" (required), "security_level"} ]
} ] }
```

- `role`: `signal_controller` (VLAN 10), `vms_controller` (20), `cctv` or
  `radar_detector` (30), `management` (99), `unused`
- `dot1x_state`: `authorized`, `unauthorized`, `idle`
- `version`: `v1`, `v2c`, `v3`; `security_level`: `noAuthNoPriv`, `authNoPriv`, `authPriv`
- `snmp_sessions: []` means "checked, none seen". Leaving the key out means "not checked".

Unknown or mistyped fields are rejected. A control with missing inputs is reported as
**NOT ASSESSED** and the switch cannot pass.

| Rule | Severity | Check |
|---|---|---|
| SEC-001 | critical | 802.1X violation or unexpected MAC |
| SEC-002 | high | SNMPv1 / v2c polling |
| SEC-003 | medium | SNMPv3 without privacy |
| SEC-004 | critical | Door open without a work order |
| SEC-005 | medium | Unused port left enabled |
| SEC-006 | high | Telnet or HTTP management |
| SEC-007 | high | Port on the wrong VLAN |
| OPS-001 / 002 | medium to high | PoE+ budget at 80% / 95%; port above 30 W |
| OPS-003 / 004 / 005 | medium to high | Uplink down, low optical power, high latency |

Thresholds are policy defaults. Set them to your switch and optic datasheets.
The report is an onboarding aid, not a security certification.

## Tests

`pytest` runs against the included real snapshot. Rule and boundary tests also use small
hand-written inputs inside `tests/`, because those cases have to be constructed, and the
sample file is checked against its three documented outcomes. The file upload widget is
not covered by the automated dashboard test.

## Security

The dashboard has no authentication and binds to `localhost`. Do not expose it to a
network. Switch exports describe your security posture: keep them out of version control.

## License

Code: MIT. Data: City of Austin open data, published as public domain.
