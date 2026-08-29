"""
Fleet Data MCP Server

Exposes read-only fleet telemetry (device health, utilization, incidents)
to any MCP-compatible client (Claude Code, Claude Desktop, etc.) as a set
of narrow, single-purpose tools.

Data source: a local SQLite database produced by data/generate_telemetry.py
(fully synthetic -- see that file's docstring). Swap `DB_PATH` / the query
layer for a real telemetry store (Postgres, TimescaleDB, a REST API) in
production; the tool contracts below are storage-agnostic by design.

Run:
    python server.py            # stdio transport, for use with Claude Code

Design notes (see README "Design Philosophy" for the full rationale):
  - Each tool does exactly one job with a narrow, explicit input schema.
  - Every tool returns structured JSON (never free-form prose) so callers
    (including eval harnesses like Apex Overlay) can score outputs.
  - Error strings are written for the model to reason about and retry
    from, not raw stack traces.
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from mcp.server.mcpserver import MCPServer

DB_PATH = os.environ.get("FLEET_DB_PATH", os.path.join(os.path.dirname(__file__), "fleet.db"))

mcp = MCPServer("fleet-data-mcp")


def _connect() -> sqlite3.Connection:
    if not os.path.exists(DB_PATH):
        raise FileNotFoundError(
            f"No fleet database found at {DB_PATH}. Generate one with: "
            f"python data/generate_telemetry.py --out {DB_PATH}"
        )
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _err(message: str, hint: str | None = None) -> str:
    payload: dict[str, Any] = {"error": message}
    if hint:
        payload["hint"] = hint
    return json.dumps(payload)


@mcp.tool()
def get_fleet_health_summary(region: str | None = None) -> str:
    """Get an aggregate health summary across the fleet (or one region).

    Returns device counts, average signal quality, average utilization,
    and open-incident counts. Use this first for a fleet-wide overview
    before drilling into specific devices with other tools.

    Args:
        region: Optional region filter, e.g. "WEST", "MIDWEST",
            "NORTHEAST", "SOUTHEAST", "SOUTHWEST", "PACIFIC-NW".
            Omit to summarize the whole fleet.
    """
    try:
        conn = _connect()
    except FileNotFoundError as e:
        return _err(str(e))

    try:
        params: tuple = ()
        region_clause = ""
        if region:
            region_clause = "WHERE d.region = ?"
            params = (region.upper(),)

        row = conn.execute(
            f"""
            SELECT
                COUNT(DISTINCT d.device_id) AS device_count,
                AVG(t.signal_quality_pct) AS avg_signal,
                AVG(t.utilization_pct) AS avg_utilization,
                AVG(t.temperature_c) AS avg_temp
            FROM devices d
            JOIN telemetry_readings t ON t.device_id = d.device_id
            {region_clause}
            """,
            params,
        ).fetchone()

        open_incidents = conn.execute(
            f"""
            SELECT COUNT(*) AS open_count
            FROM incidents i
            JOIN devices d ON d.device_id = i.device_id
            {region_clause + (' AND' if region_clause else 'WHERE')} i.resolved_at IS NULL
            """,
            params,
        ).fetchone()

        if row["device_count"] == 0:
            return _err(
                f"No devices found for region={region!r}.",
                hint="Valid regions: NORTHEAST, SOUTHEAST, MIDWEST, SOUTHWEST, WEST, PACIFIC-NW.",
            )

        return json.dumps(
            {
                "region": region or "ALL",
                "device_count": row["device_count"],
                "avg_signal_quality_pct": round(row["avg_signal"], 2),
                "avg_utilization_pct": round(row["avg_utilization"], 2),
                "avg_temperature_c": round(row["avg_temp"], 2),
                "open_incident_count": open_incidents["open_count"],
            }
        )
    finally:
        conn.close()


@mcp.tool()
def query_device_anomalies(min_utilization_pct: float = 90.0, min_signal_drop_pct: float = 15.0) -> str:
    """Find devices currently showing anomalous telemetry.

    Flags devices whose most recent reading exceeds the utilization
    threshold, or whose signal quality has dropped sharply versus their
    first recorded reading (a proxy for degrading hardware/links).

    Args:
        min_utilization_pct: Utilization threshold (0-100) to flag as high.
        min_signal_drop_pct: Minimum percentage-point drop in signal
            quality (first reading vs. latest) to flag as degrading.
    """
    try:
        conn = _connect()
    except FileNotFoundError as e:
        return _err(str(e))

    try:
        rows = conn.execute(
            """
            WITH latest AS (
                SELECT device_id, signal_quality_pct, utilization_pct, ts,
                       ROW_NUMBER() OVER (PARTITION BY device_id ORDER BY ts DESC) AS rn
                FROM telemetry_readings
            ),
            first AS (
                SELECT device_id, signal_quality_pct AS first_signal,
                       ROW_NUMBER() OVER (PARTITION BY device_id ORDER BY ts ASC) AS rn
                FROM telemetry_readings
            )
            SELECT d.device_id, d.device_type, d.region,
                   l.signal_quality_pct AS current_signal,
                   f.first_signal,
                   l.utilization_pct AS current_utilization,
                   l.ts AS as_of
            FROM latest l
            JOIN first f ON f.device_id = l.device_id AND f.rn = 1
            JOIN devices d ON d.device_id = l.device_id
            WHERE l.rn = 1
              AND (l.utilization_pct >= ? OR (f.first_signal - l.signal_quality_pct) >= ?)
            ORDER BY l.utilization_pct DESC
            LIMIT 50
            """,
            (min_utilization_pct, min_signal_drop_pct),
        ).fetchall()

        anomalies = [
            {
                "device_id": r["device_id"],
                "device_type": r["device_type"],
                "region": r["region"],
                "current_signal_quality_pct": r["current_signal"],
                "signal_drop_pct": round(r["first_signal"] - r["current_signal"], 2),
                "current_utilization_pct": r["current_utilization"],
                "as_of": r["as_of"],
            }
            for r in rows
        ]
        return json.dumps({"anomaly_count": len(anomalies), "anomalies": anomalies})
    finally:
        conn.close()


@mcp.tool()
def forecast_capacity_breach(device_id: str, horizon_days: int = 14) -> str:
    """Estimate when a device will breach 95% utilization, via linear trend.

    Fits a simple linear trend to the device's recent utilization history
    and projects forward. This is a lightweight heuristic (not a
    production forecasting model) intended to demonstrate the tool
    contract -- swap in a real time-series model for production use.

    Args:
        device_id: The device to forecast, e.g. "DEV-00042".
        horizon_days: How many days forward to check for a projected breach.
    """
    try:
        conn = _connect()
    except FileNotFoundError as e:
        return _err(str(e))

    try:
        rows = conn.execute(
            """
            SELECT ts, utilization_pct FROM telemetry_readings
            WHERE device_id = ? ORDER BY ts ASC
            """,
            (device_id,),
        ).fetchall()

        if not rows:
            return _err(
                f"No telemetry found for device_id={device_id!r}.",
                hint="Call query_device_anomalies or get_fleet_health_summary to find valid device IDs.",
            )

        xs = list(range(len(rows)))
        ys = [r["utilization_pct"] for r in rows]
        n = len(xs)
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        den = sum((x - mean_x) ** 2 for x in xs) or 1e-9
        slope = num / den
        intercept = mean_y - slope * mean_x

        current = ys[-1]
        breach_day = None
        for d in range(1, horizon_days + 1):
            projected = intercept + slope * (n - 1 + d)
            if projected >= 95.0:
                breach_day = d
                break

        result = {
            "device_id": device_id,
            "current_utilization_pct": round(current, 2),
            "trend_slope_pct_per_reading": round(slope, 4),
            "horizon_days": horizon_days,
        }
        if breach_day is not None:
            breach_date = (datetime.utcnow() + timedelta(days=breach_day)).date().isoformat()
            result["projected_breach"] = True
            result["projected_breach_date"] = breach_date
            result["days_until_breach"] = breach_day
        else:
            result["projected_breach"] = False

        return json.dumps(result)
    finally:
        conn.close()


@mcp.tool()
def search_incident_history(device_id: str | None = None, severity: str | None = None, limit: int = 20) -> str:
    """Search the incident log, optionally filtered by device and/or severity.

    Args:
        device_id: Optional device ID to filter to, e.g. "DEV-00042".
        severity: Optional severity filter: "LOW", "MEDIUM", "HIGH", or
            "CRITICAL".
        limit: Maximum number of incidents to return (most recent first).
    """
    try:
        conn = _connect()
    except FileNotFoundError as e:
        return _err(str(e))

    try:
        clauses = []
        params: list[Any] = []
        if device_id:
            clauses.append("i.device_id = ?")
            params.append(device_id)
        if severity:
            valid = {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
            if severity.upper() not in valid:
                return _err(f"Invalid severity {severity!r}.", hint=f"Valid values: {sorted(valid)}")
            clauses.append("i.severity = ?")
            params.append(severity.upper())

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))

        rows = conn.execute(
            f"""
            SELECT i.incident_id, i.device_id, d.region, i.incident_type,
                   i.severity, i.opened_at, i.resolved_at, i.summary
            FROM incidents i
            JOIN devices d ON d.device_id = i.device_id
            {where}
            ORDER BY i.opened_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

        incidents = [dict(r) for r in rows]
        return json.dumps({"incident_count": len(incidents), "incidents": incidents})
    finally:
        conn.close()


if __name__ == "__main__":
    mcp.run(transport="stdio")
