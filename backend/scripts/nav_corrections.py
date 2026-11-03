"""Reproducible, explicitly scoped NAV repairs without changing source workbooks."""

import json
import math
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "nav_corrections.json"


def create_correction_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS weekly_performance_sources (
            fund_id INTEGER NOT NULL REFERENCES funds(id),
            week_label TEXT NOT NULL,
            ytd_return REAL,
            ytd_excess REAL,
            ytd_drawdown REAL,
            PRIMARY KEY(fund_id, week_label)
        );
        CREATE TABLE IF NOT EXISTS nav_correction_audit (
            fund_id INTEGER NOT NULL REFERENCES funds(id),
            week_label TEXT NOT NULL,
            record_date TEXT NOT NULL,
            previous_date TEXT NOT NULL,
            source_nav REAL NOT NULL,
            corrected_nav REAL NOT NULL,
            method TEXT NOT NULL,
            PRIMARY KEY(fund_id, week_label)
        );
    """)


def load_rules():
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if config.get("gap_policy") != "source_nav_ratio":
        raise ValueError("Unsupported NAV correction gap policy")
    seen = set()
    for rule in config["series"]:
        key = rule["company"], rule["strategy"]
        if key in seen:
            raise ValueError(f"Duplicate NAV correction rule: {key}")
        seen.add(key)
    return config["series"]


def apply_nav_corrections(conn, rules=None):
    """Compound reported weekly returns after each approved start date.

    Always start from immutable source values, including on incremental imports.
    A gap uses the source NAV ratio across the entire gap (never just the last
    weekly return), carrying forward the existing correction factor. Missing
    observations stay missing. The audit distinguishes bridges from weekly steps.
    """
    if rules is None:
        rules = load_rules()
    cur = conn.cursor()
    dates = [r[0] for r in cur.execute(
        "SELECT DISTINCT record_date FROM weekly_performances "
        "WHERE week_label NOT LIKE 'BASELINE-%' ORDER BY record_date")]
    positions = {d: i for i, d in enumerate(dates)}
    corrected = 0
    for rule in rules:
        fund = cur.execute(
            "SELECT f.id FROM funds f JOIN fund_companies c ON c.id=f.company_id "
            "WHERE c.name=? AND f.strategy_type=?",
            (rule["company"], rule["strategy"]),
        ).fetchone()
        if fund is None:
            continue
        fid = fund[0]
        rows = cur.execute("""
            SELECT p.week_label, p.record_date, p.weekly_return,
                   s.ytd_return, s.ytd_excess, s.ytd_drawdown
            FROM weekly_performances p
            JOIN weekly_performance_sources s
              ON s.fund_id=p.fund_id AND s.week_label=p.week_label
            WHERE p.fund_id=? ORDER BY p.record_date
        """, (fid,)).fetchall()
        if not any(row[1] == rule["start_date"] for row in rows):
            raise ValueError(f"NAV correction start date missing: {rule}")
        cur.execute("DELETE FROM nav_correction_audit WHERE fund_id=?", (fid,))
        previous = None
        peak = 1.0
        for wl, rd, weekly_return, source_ytd, source_excess, source_dd in rows:
            if source_ytd is None:
                continue
            source_nav = 1.0 + source_ytd
            if not math.isfinite(source_nav) or source_nav <= 0:
                raise ValueError(f"Invalid source NAV: {fid}/{rd}")
            nav = source_nav
            excess = (source_ytd if rule["strategy"] == "market_neutral"
                      and source_excess is None else source_excess)
            drawdown = source_dd
            if rd >= rule["start_date"]:
                if previous is None:
                    raise ValueError(f"NAV correction has no prior anchor: {fid}/{rd}")
                prev_date, prev_source, prev_nav = previous
                if positions[rd] - positions[prev_date] == 1:
                    if (weekly_return is None or not math.isfinite(weekly_return)
                            or weekly_return <= -1):
                        raise ValueError(f"Missing/invalid weekly return: {fid}/{rd}")
                    nav = prev_nav * (1.0 + weekly_return)
                    method = "weekly_return"
                else:
                    nav = prev_nav * source_nav / prev_source
                    method = "source_nav_ratio_gap"
                if not math.isfinite(nav) or nav <= 0:
                    raise ValueError(f"Invalid corrected NAV: {fid}/{rd}")
                # Keep the original implied benchmark basis. For market-neutral,
                # the benchmark is zero; stock_long is recomputed by the importer.
                if rule["strategy"] == "market_neutral":
                    excess = nav - 1.0
                elif source_excess is not None:
                    excess = (1.0 + source_excess) * nav / source_nav - 1.0
                drawdown = 1.0 - nav / max(peak, nav)
                cur.execute("""
                    INSERT INTO nav_correction_audit VALUES(?,?,?,?,?,?,?)
                """, (fid, wl, rd, prev_date, source_nav, nav, method))
                corrected += 1
            cur.execute("""
                UPDATE weekly_performances
                SET ytd_return=?, ytd_excess=?, ytd_drawdown=?
                WHERE fund_id=? AND week_label=?
            """, (nav - 1.0 if rd >= rule["start_date"] else source_ytd,
                  excess, drawdown, fid, wl))
            peak = max(peak, nav)
            previous = rd, source_nav, nav
    print(f"  Applied audited NAV corrections to {corrected} weekly records")


def export_correction_audit(conn, path):
    cursor = conn.execute("""
        SELECT c.name company, f.strategy_type strategy, a.*
        FROM nav_correction_audit a
        JOIN funds f ON f.id=a.fund_id
        JOIN fund_companies c ON c.id=f.company_id
        ORDER BY c.name, f.strategy_type, a.record_date
    """)
    columns = [item[0] for item in cursor.description]
    rows = [dict(zip(columns, row)) for row in cursor]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
