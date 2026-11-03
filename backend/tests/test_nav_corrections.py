import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from import_weekly_sqlite import create_schema  # noqa: E402
from nav_corrections import apply_nav_corrections  # noqa: E402


def make_database(strategy="index_500"):
    conn = sqlite3.connect(":memory:")
    create_schema(conn)
    conn.execute("INSERT INTO fund_companies(id,name) VALUES(1,'测试')")
    conn.execute(
        "INSERT INTO funds(id,company_id,name,strategy_type) VALUES(1,1,'测试',?)",
        (strategy,))
    return conn


def add_source(conn, day, ytd, weekly, excess=0.05, fid=1):
    label = day
    conn.execute(
        "INSERT INTO weekly_performances(fund_id,week_label,record_date,"
        "ytd_return,weekly_return,ytd_excess,ytd_drawdown) VALUES(?,?,?,?,?,?,?)",
        (fid, label, day, ytd, weekly, excess, 0.1))
    conn.execute(
        "INSERT INTO weekly_performance_sources VALUES(?,?,?,?,?)",
        (fid, label, ytd, excess, 0.1))


def rules(strategy="index_500"):
    return [{"company": "测试", "strategy": strategy, "start_date": "2026-01-16"}]


def test_repair_compounds_forward_preserves_benchmark_and_is_idempotent():
    conn = make_database()
    add_source(conn, "2026-01-09", 0.1, 0.1)
    add_source(conn, "2026-01-16", -0.2, 0.02)
    add_source(conn, "2026-01-23", -0.18, -0.03)
    source = conn.execute("SELECT * FROM weekly_performance_sources").fetchall()
    apply_nav_corrections(conn, rules())
    rows = conn.execute(
        "SELECT record_date,ytd_return,ytd_excess,ytd_drawdown "
        "FROM weekly_performances ORDER BY record_date").fetchall()
    assert rows[0][1] == pytest.approx(0.1)
    assert rows[1][1] == pytest.approx(1.1 * 1.02 - 1)
    nav = 1.1 * 1.02 * 0.97
    assert rows[2][1] == pytest.approx(nav - 1)
    assert rows[2][2] == pytest.approx(1.05 * nav / 0.82 - 1)
    assert rows[2][3] == pytest.approx(0.03)
    apply_nav_corrections(conn, rules())
    assert rows == conn.execute(
        "SELECT record_date,ytd_return,ytd_excess,ytd_drawdown "
        "FROM weekly_performances ORDER BY record_date").fetchall()
    assert source == conn.execute("SELECT * FROM weekly_performance_sources").fetchall()
    assert conn.execute("SELECT count(*) FROM nav_correction_audit").fetchone()[0] == 2


def test_gap_bridges_entire_source_interval_without_inventing_observations():
    conn = make_database()
    conn.execute("INSERT INTO funds(id,company_id,name,strategy_type) "
                 "VALUES(2,1,'其他','stock_long')")
    add_source(conn, "2026-01-09", 0.1, 0.1)
    add_source(conn, "2026-01-16", -0.2, 0.02)
    add_source(conn, "2026-01-23", 0.0, 0.0, fid=2)
    add_source(conn, "2026-01-30", -0.12, 0.03)
    add_source(conn, "2026-02-06", -0.1, 0.01)
    apply_nav_corrections(conn, rules())
    nav = 1.1 * 1.02 * (0.88 / 0.8)
    assert conn.execute("SELECT ytd_return FROM weekly_performances "
                        "WHERE fund_id=1 AND record_date='2026-01-30'").fetchone()[0] == pytest.approx(nav - 1)
    assert conn.execute("SELECT ytd_return FROM weekly_performances "
                        "WHERE fund_id=1 AND record_date='2026-02-06'").fetchone()[0] == pytest.approx(nav * 1.01 - 1)
    assert conn.execute("SELECT method FROM nav_correction_audit "
                        "WHERE record_date='2026-01-30'").fetchone()[0] == "source_nav_ratio_gap"
    assert conn.execute("SELECT count(*) FROM weekly_performances "
                        "WHERE fund_id=1 AND record_date='2026-01-23'").fetchone()[0] == 0


def test_incremental_source_update_rebuilds_chain_and_new_tail():
    conn = make_database("market_neutral")
    add_source(conn, "2026-01-09", 0.1, 0.1, excess=None)
    add_source(conn, "2026-01-16", -0.2, 0.02, excess=None)
    apply_nav_corrections(conn, rules("market_neutral"))
    conn.execute("UPDATE weekly_performances SET weekly_return=0.03 "
                 "WHERE record_date='2026-01-16'")
    add_source(conn, "2026-01-23", -0.18, 0.01, excess=None)
    apply_nav_corrections(conn, rules("market_neutral"))
    ret, excess = conn.execute("SELECT ytd_return,ytd_excess FROM weekly_performances "
                               "WHERE record_date='2026-01-23'").fetchone()
    assert ret == pytest.approx(1.1 * 1.03 * 1.01 - 1)
    assert excess == ret


@pytest.mark.parametrize("weekly", [None, float("inf"), -1.0])
def test_invalid_weekly_return_rejected(weekly):
    conn = make_database()
    add_source(conn, "2026-01-09", 0.1, 0.1)
    add_source(conn, "2026-01-16", -0.2, weekly)
    with pytest.raises(ValueError, match="weekly return"):
        apply_nav_corrections(conn, rules())
