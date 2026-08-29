"""
Synthetic fleet telemetry generator.

Produces a realistic (but fully synthetic) SQLite dataset modeling a
network/device fleet: device inventory, time-series health readings,
capacity utilization, and an incident log. Shaped after patterns common
in enterprise fleet/platform telemetry (device health, signal quality,
capacity trending, incident correlation) -- no real company data is
used or referenced anywhere in this generator or its output.

Usage:
    python data/generate_telemetry.py --out fleet.db --devices 250 --days 30
"""
import argparse
import random
import sqlite3
from datetime import datetime, timedelta

from faker import Faker

fake = Faker()
Faker.seed(42)
random.seed(42)

REGIONS = ["NORTHEAST", "SOUTHEAST", "MIDWEST", "SOUTHWEST", "WEST", "PACIFIC-NW"]
DEVICE_TYPES = ["EDGE-ROUTER", "CELL-SITE", "AGGREGATION-SWITCH", "CORE-NODE", "SMALL-CELL"]
INCIDENT_TYPES = [
    "SIGNAL_DEGRADATION",
    "CAPACITY_BREACH",
    "HARDWARE_FAULT",
    "POWER_FLUCTUATION",
    "LINK_FLAP",
    "THERMAL_WARNING",
]
SEVERITIES = ["LOW", "MEDIUM", "HIGH", "CRITICAL"]


def build_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE devices (
            device_id TEXT PRIMARY KEY,
            device_type TEXT NOT NULL,
            region TEXT NOT NULL,
            site_name TEXT NOT NULL,
            install_date TEXT NOT NULL,
            rated_capacity_mbps INTEGER NOT NULL
        );

        CREATE TABLE telemetry_readings (
            reading_id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL REFERENCES devices(device_id),
            ts TEXT NOT NULL,
            signal_quality_pct REAL NOT NULL,
            utilization_pct REAL NOT NULL,
            temperature_c REAL NOT NULL,
            packet_loss_pct REAL NOT NULL
        );

        CREATE TABLE incidents (
            incident_id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL REFERENCES devices(device_id),
            incident_type TEXT NOT NULL,
            severity TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            resolved_at TEXT,
            summary TEXT NOT NULL
        );

        CREATE INDEX idx_readings_device_ts ON telemetry_readings(device_id, ts);
        CREATE INDEX idx_incidents_device ON incidents(device_id);
        """
    )



INCIDENT_SUMMARY_TEMPLATES = [
    "{device_type} in {region} reported {incident_type_lower} during routine polling.",
    "Automated monitoring flagged {incident_type_lower} on {device_type} ({region}).",
    "Field technician dispatched after {incident_type_lower} alert on {device_type}.",
    "{incident_type_lower} detected; correlated with nearby weather/load event in {region}.",
]


def _incident_summary(device_type: str, region: str) -> str:
    incident_type_lower = random.choice(INCIDENT_TYPES).replace("_", " ").lower()
    template = random.choice(INCIDENT_SUMMARY_TEMPLATES)
    return template.format(device_type=device_type, region=region, incident_type_lower=incident_type_lower)


def generate(conn: sqlite3.Connection, n_devices: int, n_days: int) -> None:
    devices = []
    for i in range(n_devices):
        device_id = f"DEV-{i:05d}"
        devices.append(
            (
                device_id,
                random.choice(DEVICE_TYPES),
                random.choice(REGIONS),
                fake.city() + " " + random.choice(["Central", "North", "South", "Metro"]),
                fake.date_between(start_date="-6y", end_date="-30d").isoformat(),
                random.choice([100, 250, 500, 1000, 2500]),
            )
        )
    conn.executemany(
        "INSERT INTO devices VALUES (?, ?, ?, ?, ?, ?)", devices
    )

    now = datetime.utcnow()
    readings = []
    incidents = []
    incident_id_hint = 0

    for device_id, device_type, region, *_ in devices:
        # A subset of devices run "hot" (degrading trend) to create
        # realistic anomaly patterns for the eval/demo to surface.
        is_degrading = random.random() < 0.12
        base_signal = random.uniform(88, 99)
        base_util = random.uniform(20, 55)

        for day in range(n_days):
            ts = (now - timedelta(days=n_days - day)).replace(
                hour=random.randint(0, 23), minute=random.randint(0, 59)
            )
            drift = (day / n_days) * random.uniform(15, 30) if is_degrading else 0
            signal = max(40.0, base_signal - drift + random.gauss(0, 1.5))
            util = min(99.5, base_util + drift * 1.3 + random.gauss(0, 3))
            temp = 35 + (util / 100) * 25 + random.gauss(0, 2)
            loss = max(0.0, (100 - signal) * 0.08 + random.gauss(0, 0.2))

            readings.append((device_id, ts.isoformat(), round(signal, 2), round(util, 2), round(temp, 2), round(max(loss, 0), 3)))

            if is_degrading and util > 90 and random.random() < 0.3:
                incident_id_hint += 1
                opened = ts
                resolved = opened + timedelta(hours=random.randint(1, 48)) if random.random() < 0.7 else None
                incidents.append(
                    (
                        device_id,
                        random.choice(["CAPACITY_BREACH", "SIGNAL_DEGRADATION", "THERMAL_WARNING"]),
                        random.choice(["MEDIUM", "HIGH", "CRITICAL"]),
                        opened.isoformat(),
                        resolved.isoformat() if resolved else None,
                        f"{device_type} in {region} exceeded safe operating threshold.",
                    )
                )

        if random.random() < 0.05:
            opened = now - timedelta(days=random.randint(0, n_days))
            resolved = opened + timedelta(hours=random.randint(1, 24)) if random.random() < 0.6 else None
            incidents.append(
                (
                    device_id,
                    random.choice(INCIDENT_TYPES),
                    random.choice(SEVERITIES),
                    opened.isoformat(),
                    resolved.isoformat() if resolved else None,
                    _incident_summary(device_type, region),
                )
            )

    conn.executemany(
        "INSERT INTO telemetry_readings (device_id, ts, signal_quality_pct, utilization_pct, temperature_c, packet_loss_pct) VALUES (?, ?, ?, ?, ?, ?)",
        readings,
    )
    conn.executemany(
        "INSERT INTO incidents (device_id, incident_type, severity, opened_at, resolved_at, summary) VALUES (?, ?, ?, ?, ?, ?)",
        incidents,
    )
    conn.commit()
    print(f"Generated {len(devices)} devices, {len(readings)} readings, {len(incidents)} incidents.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="fleet.db", help="Output SQLite file path")
    parser.add_argument("--devices", type=int, default=250, help="Number of devices to simulate")
    parser.add_argument("--days", type=int, default=30, help="Number of days of telemetry history")
    args = parser.parse_args()

    conn = sqlite3.connect(args.out)
    build_schema(conn)
    generate(conn, args.devices, args.days)
    conn.close()


if __name__ == "__main__":
    main()
