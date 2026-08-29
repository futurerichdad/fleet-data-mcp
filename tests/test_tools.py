"""
Unit tests for the fleet-data-mcp tool layer.

Builds a small, deterministic SQLite fixture in a temp file (rather than
relying on the full generated fleet.db) so tests are fast and
independent of dataset size/randomness.
"""
import json
import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def fleet_db(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE devices (
            device_id TEXT PRIMARY KEY, device_type TEXT, region TEXT,
            site_name TEXT, install_date TEXT, rated_capacity_mbps INTEGER
        );
        CREATE TABLE telemetry_readings (
            reading_id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT,
            ts TEXT, signal_quality_pct REAL, utilization_pct REAL,
            temperature_c REAL, packet_loss_pct REAL
        );
        CREATE TABLE incidents (
            incident_id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT,
            incident_type TEXT, severity TEXT, opened_at TEXT,
            resolved_at TEXT, summary TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO devices VALUES ('DEV-00001','EDGE-ROUTER','WEST','Test Site','2020-01-01',500)"
    )
    readings = [
        ("DEV-00001", f"2026-08-{d:02d}T00:00:00", 98.0 - d, 40.0 + d * 2, 40.0, 0.1)
        for d in range(1, 11)
    ]
    conn.executemany(
        "INSERT INTO telemetry_readings (device_id, ts, signal_quality_pct, utilization_pct, temperature_c, packet_loss_pct) VALUES (?, ?, ?, ?, ?, ?)",
        readings,
    )
    conn.execute(
        "INSERT INTO incidents (device_id, incident_type, severity, opened_at, resolved_at, summary) "
        "VALUES ('DEV-00001','CAPACITY_BREACH','HIGH','2026-08-10T00:00:00',NULL,'Test incident')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("FLEET_DB_PATH", path)
    import server
    importlib_reload(server)
    yield server
    os.remove(path)


def importlib_reload(module):
    import importlib
    importlib.reload(module)


def test_get_fleet_health_summary_all(fleet_db):
    result = json.loads(fleet_db.get_fleet_health_summary())
    assert result["device_count"] == 1
    assert result["region"] == "ALL"
    assert "avg_signal_quality_pct" in result


def test_get_fleet_health_summary_invalid_region(fleet_db):
    result = json.loads(fleet_db.get_fleet_health_summary(region="MARS"))
    assert "error" in result
    assert "hint" in result


def test_query_device_anomalies_flags_high_utilization(fleet_db):
    result = json.loads(fleet_db.query_device_anomalies(min_utilization_pct=50.0))
    assert result["anomaly_count"] == 1
    assert result["anomalies"][0]["device_id"] == "DEV-00001"


def test_query_device_anomalies_no_match(fleet_db):
    result = json.loads(fleet_db.query_device_anomalies(min_utilization_pct=999.0, min_signal_drop_pct=999.0))
    assert result["anomaly_count"] == 0


def test_forecast_capacity_breach_unknown_device(fleet_db):
    result = json.loads(fleet_db.forecast_capacity_breach(device_id="DEV-NOPE"))
    assert "error" in result
    assert "hint" in result


def test_forecast_capacity_breach_known_device(fleet_db):
    result = json.loads(fleet_db.forecast_capacity_breach(device_id="DEV-00001", horizon_days=30))
    assert result["device_id"] == "DEV-00001"
    assert "projected_breach" in result


def test_search_incident_history_by_device(fleet_db):
    result = json.loads(fleet_db.search_incident_history(device_id="DEV-00001"))
    assert result["incident_count"] == 1
    assert result["incidents"][0]["severity"] == "HIGH"


def test_search_incident_history_invalid_severity(fleet_db):
    result = json.loads(fleet_db.search_incident_history(severity="APOCALYPTIC"))
    assert "error" in result


def test_missing_database(monkeypatch):
    monkeypatch.setenv("FLEET_DB_PATH", "/tmp/definitely-does-not-exist.db")
    import server
    importlib_reload(server)
    result = json.loads(server.get_fleet_health_summary())
    assert "error" in result
    assert "hint" in result or "Generate one with" in result["error"]
