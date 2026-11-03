"""
Import weekly quant fund performance data into SQLite database.
Self-contained — no external database server needed.

Usage:
    python scripts/import_weekly_sqlite.py
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import date, datetime
from pathlib import Path

import openpyxl
from nav_corrections import (
    apply_nav_corrections,
    create_correction_schema,
    export_correction_audit,
)

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
DB_PATH = DATA_DIR.parent / "cc_data.sqlite3"
CSV_OUTPUT = DATA_DIR.parent / "merged_weekly_returns.csv"
DB_BACKUP_DIR = DATA_DIR.parent / "backups" / "database"
IMPORT_MANIFEST_PATH = DATA_DIR.parent / "output" / "import_manifest_latest.json"
CANONICAL_SOURCE_ROOT = (
    DATA_DIR.parent / "点睛焱究所" / "4. 周度业绩排名更新及业绩点评" / "周度业绩"
)
BASELINE_PREFIX = "BASELINE-"

STRATEGY_MAP = {
    "量化选股": "stock_long",
    "市场中性": "market_neutral",
    "500指增": "index_500",
    "1000指增": "index_1000",
    "300指增": "index_300",
    "2000指增": "index_2000",
    "A500指增": "index_a500",
}
STRATEGY_CN = {v: k for k, v in STRATEGY_MAP.items()}

# 同一公司不同名称的归一化映射
COMPANY_NAME_NORMALIZE = {
    "嘉石大岩": "大岩资本",
    "海南进化论": "进化论资产",
    "衍盛私募": "衍盛资产",
    "睿凝私募": "睿凝资本",
    "橡木私募": "橡木资产",
    "橡木资本": "橡木资产",
    "海南香农私募": "香农投资",
    "上海弈倍私募": "弈倍投资",
    "牧鑫私募": "牧鑫资产",
    "上海无涯私募": "无涯投资",
    "共青城洺沣私募": "洺沣投资",
    "衍合私募": "衍合投资",
    # 2026-0930 前后点睛将简称切换为工商全称,统一回库内既有名称,避免基金历史断裂
    "上海子午投资": "子午投资",
    "上海正合私募": "正合私募",
    "深圳德远投资": "德远投资",
    "佳期投资": "佳期私募",
}


def create_schema(conn):
    """Create database tables."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS fund_companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            size_category TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS funds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL REFERENCES fund_companies(id),
            name TEXT NOT NULL,
            strategy_type TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(company_id, strategy_type)
        );

        CREATE TABLE IF NOT EXISTS weekly_performances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fund_id INTEGER NOT NULL REFERENCES funds(id),
            week_label TEXT NOT NULL,
            record_date TEXT NOT NULL,
            rank INTEGER,
            weekly_return REAL,
            weekly_excess REAL,
            ytd_return REAL,
            ytd_excess REAL,
            ytd_drawdown REAL,
            ytd_excess_drawdown REAL,
            ann_return REAL,
            ann_vol REAL,
            max_drawdown REAL,
            sharpe REAL,
            size_category TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(fund_id, week_label)
        );

        CREATE INDEX IF NOT EXISTS idx_wp_fund ON weekly_performances(fund_id);
        CREATE INDEX IF NOT EXISTS idx_wp_week ON weekly_performances(week_label);
        CREATE INDEX IF NOT EXISTS idx_wp_strategy ON weekly_performances(record_date);
        CREATE INDEX IF NOT EXISTS idx_fund_strategy ON funds(strategy_type);
    """)
    create_correction_schema(conn)
    conn.commit()


def validate_import_records(all_records):
    """Reject an empty or internally inconsistent import before touching a database."""
    if not all_records:
        raise ValueError(f"No weekly performance records found in {DATA_DIR}")

    record_dates = {rec[3] for rec in all_records}
    years = {item[:4] for item in record_dates}
    if len(years) != 1:
        raise ValueError(
            "A single import may contain only one calendar year; found {}".format(
                ", ".join(sorted(years))))
    strategies = {rec[1] for rec in all_records}
    missing_strategies = sorted(set(STRATEGY_MAP.values()) - strategies)
    if missing_strategies:
        raise ValueError(
            "Import is missing required strategies: {}".format(
                ", ".join(missing_strategies)))


def insert_year_start_baselines(conn, cur):
    """Insert a 1.0 year-start anchor without creating a synthetic weekly return."""
    years = [
        row[0] for row in cur.execute(
            "SELECT DISTINCT substr(record_date, 1, 4) FROM weekly_performances "
            "WHERE week_label NOT LIKE ? ORDER BY 1",
            (f"{BASELINE_PREFIX}%",),
        ).fetchall()
    ]
    if not years:
        return 0
    if len(years) != 1:
        raise ValueError(
            "Cannot create a year-start baseline for mixed years: {}".format(
                ", ".join(years)))

    year = int(years[0])
    baseline_date = f"{year - 1}-12-31"
    week_label = f"{BASELINE_PREFIX}{year}"
    cur.execute("""
        INSERT OR IGNORE INTO weekly_performances (
            fund_id, week_label, record_date, weekly_return, weekly_excess,
            ytd_return, ytd_excess, ytd_drawdown, ytd_excess_drawdown,
            size_category
        )
        SELECT f.id, ?, ?, NULL, NULL, 0.0, 0.0, 0.0, 0.0, NULL
        FROM funds f
        WHERE EXISTS (
            SELECT 1 FROM weekly_performances wp
            WHERE wp.fund_id = f.id AND substr(wp.record_date, 1, 4) = ?
        )
    """, (week_label, baseline_date, str(year)))
    inserted = cur.rowcount
    conn.commit()
    print(f"  Inserted {inserted} year-start baseline records ({baseline_date})")
    return inserted


def default_canonical_source_dir():
    """Return the newest numeric year directory containing quant weekly files."""
    candidates = [
        path / "量化股票" for path in CANONICAL_SOURCE_ROOT.iterdir()
        if path.is_dir() and path.name.isdigit() and (path / "量化股票").is_dir()
    ] if CANONICAL_SOURCE_ROOT.is_dir() else []
    if not candidates:
        raise ValueError(f"No canonical quant weekly source found under {CANONICAL_SOURCE_ROOT}")
    return max(candidates, key=lambda path: int(path.parent.name))


def discover_source_files(source_dir):
    """Select one verified workbook per week and describe the exact inputs."""
    source_dir = Path(source_dir)
    files = sorted(
        path for path in source_dir.glob("*.xlsx")
        if "点睛业绩放送" in path.name and not path.name.startswith("~$")
    )
    if not files:
        raise ValueError(f"No weekly Excel files found in {source_dir}")

    grouped = {}
    file_info = {}
    for path in files:
        match = re.search(r"[（(](\d{4})-(\d{4})[）)]", path.name)
        if not match:
            raise ValueError(f"Cannot parse week label from {path.name}")
        week_label = f"{match.group(1)}-{match.group(2)}"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        grouped.setdefault(week_label, []).append(path)
        file_info[path] = {"name": path.name, "sha256": digest, "week_label": week_label}

    selected = []
    duplicates = []
    for week_label, paths in sorted(grouped.items()):
        hashes = {file_info[path]["sha256"] for path in paths}
        if len(hashes) > 1:
            raise ValueError(
                f"Conflicting workbooks found for {week_label}: "
                + ", ".join(path.name for path in paths))
        selected.append(paths[0])
        if len(paths) > 1:
            duplicates.append({
                "week_label": week_label,
                "selected": paths[0].name,
                "identical_copies": [path.name for path in paths[1:]],
            })

    manifest = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_dir": str(source_dir.resolve()),
        "selected_file_count": len(selected),
        "week_count": len(grouped),
        "files": [file_info[path] for path in selected],
        "duplicates": duplicates,
    }
    return selected, manifest


def write_import_manifest(manifest, all_records):
    record_dates = sorted({rec[3] for rec in all_records})
    manifest = dict(manifest)
    manifest["record_count"] = len(all_records)
    manifest["record_date_min"] = record_dates[0]
    manifest["record_date_max"] = record_dates[-1]
    IMPORT_MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=".import_manifest-", suffix=".json",
        dir=IMPORT_MANIFEST_PATH.parent, delete=False)
    temp_path = Path(handle.name)
    try:
        with handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, IMPORT_MANIFEST_PATH)
    except Exception:
        if temp_path.exists():
            temp_path.unlink()
        raise
    return manifest


def parse_all_files(files):
    """Parse all weekly Excel files."""
    all_records = []
    company_set = {}      # name -> size_category
    fund_set = {}         # (company_name, strategy) -> None

    print(f"Parsing {len(files)} weekly files...")

    for fpath in files:
        fname = fpath.name
        wb = openpyxl.load_workbook(fpath, read_only=True, data_only=True)

        # Extract week label from filename (handles mixed Chinese/ASCII parens)
        match = re.search(r'[（(](\d{4})-(\d{4})[）)]', fname)
        if not match:
            print(f"  WARN: Could not parse date from {fname}")
            wb.close()
            continue
        week_label = f"{match.group(1)}-{match.group(2)}"

        for sheet_name, strategy_key in STRATEGY_MAP.items():
            if sheet_name not in wb.sheetnames:
                wb.close()
                raise ValueError(f"{fname}: missing required sheet {sheet_name}")

            ws = wb[sheet_name]

            # Find header row
            # 常规: B列'序号'; 退化(1012-1016 量化选股 sheet 序号表头误填为 0):
            # C列'策略类型' + D列'基金管理人' 同行出现即认定表头
            header_row = None
            for row in ws.iter_rows(min_row=1, max_row=5, values_only=True):
                if row[1] and '序号' in str(row[1]):
                    header_row = row
                    break
                if len(row) > 3 and row[2] and '策略类型' in str(row[2]) \
                        and row[3] and '基金管理人' in str(row[3]):
                    header_row = row
                    break
            if not header_row:
                wb.close()
                raise ValueError(f"{fname}/{sheet_name}: header row not found")

            headers = [str(h) if h else '' for h in header_row]
            col_map = {}
            for i, h in enumerate(headers):
                h = h.strip()
                if '序号' in h:
                    col_map['rank'] = i
                elif '策略类型' in h:
                    col_map['strategy'] = i
                elif '基金管理人' in h:
                    col_map['company'] = i
                elif '管理规模' in h:
                    col_map['size'] = i
                elif '净值日期' in h:
                    col_map['date'] = i
                elif '近一周收益率' in h:
                    col_map['weekly_return'] = i
                elif '近一周超额' in h:
                    col_map['weekly_excess'] = i
                elif '今年以来收益率' in h and '年化' not in h:
                    col_map['ytd_return'] = i
                elif '今年以来超额' in h and '动态回撤' not in h:
                    col_map['ytd_excess'] = i
                elif '今年以来动态回撤' in h and '超额' not in h:
                    col_map['ytd_drawdown'] = i
                elif '成立以来年化收益率' in h:
                    col_map['ann_return'] = i
                elif '成立以来年化波动率' in h:
                    col_map['ann_vol'] = i
                elif '成立以来动态回撤' in h:
                    col_map['max_drawdown'] = i
                elif '成立以来夏普比率' in h or '夏普比率' in h:
                    col_map['sharpe'] = i
            if 'rank' not in col_map and 'strategy' in col_map:
                # 序号表头缺失时，序号列固定在策略类型左侧
                col_map['rank'] = col_map['strategy'] - 1

            required_columns = {"rank", "company", "date", "weekly_return", "ytd_return"}
            missing_columns = sorted(required_columns - set(col_map))
            if missing_columns:
                wb.close()
                raise ValueError(
                    f"{fname}/{sheet_name}: missing required columns "
                    + ", ".join(missing_columns))

            for row in ws.iter_rows(min_row=4, values_only=True):
                rank_val = row[col_map.get('rank', 1)] if len(row) > col_map.get('rank', 1) else None
                if rank_val is None:
                    break
                if not isinstance(rank_val, (int, float)):
                    break

                company_name = str(row[col_map['company']]).strip() if row[col_map['company']] else None
                if not company_name or company_name in ('None', ''):
                    break

                # 归一化公司名称 (e.g. 嘉石大岩→大岩资本, 海南进化论→进化论资产)
                company_name = COMPANY_NAME_NORMALIZE.get(company_name, company_name)

                def sf(val):
                    if val is None:
                        return None
                    try:
                        return float(val)
                    except (TypeError, ValueError):
                        return None

                date_val = row[col_map.get('date')]
                if isinstance(date_val, datetime):
                    record_date = date_val.date().isoformat()
                elif isinstance(date_val, date):
                    record_date = date_val.isoformat()
                elif isinstance(date_val, str):
                    record_date = date_val.strip()
                else:
                    record_date = None

                if not record_date:
                    continue

                size_cat = str(row[col_map.get('size', 4)]).strip() if col_map.get('size') and row[col_map.get('size')] else '未知'

                company_set[company_name] = size_cat
                fund_set[(company_name, strategy_key)] = None

                # Helper: safely get value from row by column name
                def get_val(key):
                    idx = col_map.get(key)
                    return sf(row[idx]) if idx is not None and idx < len(row) else None

                all_records.append((
                    company_name,
                    strategy_key,
                    week_label,
                    record_date,
                    int(rank_val),
                    get_val('weekly_return'),
                    get_val('weekly_excess'),
                    get_val('ytd_return'),
                    get_val('ytd_excess'),
                    get_val('ytd_drawdown'),
                    None,  # ytd_excess_drawdown — computed later from ytd_excess
                    get_val('ann_return'),
                    get_val('ann_vol'),
                    get_val('max_drawdown'),
                    get_val('sharpe'),
                    size_cat,
                ))

        wb.close()

    print(f"  Parsed {len(all_records)} total performance records")
    print(f"  Found {len(company_set)} unique companies")
    print(f"  Found {len(fund_set)} unique fund products")
    return all_records, company_set, fund_set


def import_to_db(conn, all_records, company_set, fund_set):
    """Import parsed data into SQLite."""
    cur = conn.cursor()

    # Companies
    print("\nImporting companies...")
    company_ids = {}
    for name, size_cat in company_set.items():
        cur.execute(
            "INSERT OR IGNORE INTO fund_companies (name, size_category) VALUES (?, ?)",
            (name, size_cat)
        )
        cur.execute("SELECT id FROM fund_companies WHERE name = ?", (name,))
        company_ids[name] = cur.fetchone()[0]
    conn.commit()
    print(f"  {len(company_ids)} companies")

    # Funds
    print("Importing fund products...")
    fund_ids = {}
    for (company_name, strategy) in fund_set:
        cid = company_ids.get(company_name)
        if not cid:
            continue
        label = STRATEGY_CN.get(strategy, strategy)
        fund_name = f"{company_name}-{label}"
        cur.execute(
            "INSERT OR IGNORE INTO funds (company_id, name, strategy_type) VALUES (?, ?, ?)",
            (cid, fund_name, strategy)
        )
        cur.execute(
            "SELECT id FROM funds WHERE company_id = ? AND strategy_type = ?",
            (cid, strategy)
        )
        fund_ids[(company_name, strategy)] = cur.fetchone()[0]
    conn.commit()
    print(f"  {len(fund_ids)} fund products")

    # Weekly performances
    print("Importing weekly performance records...")
    inserted = 0
    updated = 0
    skipped = 0

    for rec in all_records:
        company_name, strategy_key, week_label, record_date, rank, \
            weekly_return, weekly_excess, ytd_return, ytd_excess, \
            ytd_drawdown, ytd_excess_drawdown, ann_return, ann_vol, max_drawdown, sharpe, size_cat = rec

        fund_id = fund_ids.get((company_name, strategy_key))
        if not fund_id:
            skipped += 1
            continue

        # Preserve original Excel fields before applying user-approved NAV repairs.
        cur.execute("""
            INSERT INTO weekly_performance_sources
                (fund_id, week_label, ytd_return, ytd_excess, ytd_drawdown)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(fund_id, week_label) DO UPDATE SET
                ytd_return=excluded.ytd_return,
                ytd_excess=excluded.ytd_excess,
                ytd_drawdown=excluded.ytd_drawdown
        """, (fund_id, week_label, ytd_return, ytd_excess, ytd_drawdown))

        cur.execute(
            "SELECT id FROM weekly_performances WHERE fund_id = ? AND week_label = ?",
            (fund_id, week_label)
        )
        existing = cur.fetchone()

        if existing:
            cur.execute("""
                UPDATE weekly_performances SET
                    rank=?, weekly_return=?, weekly_excess=?, ytd_return=?,
                    ytd_excess=?, ytd_drawdown=?, ytd_excess_drawdown=?,
                    ann_return=?, ann_vol=?,
                    max_drawdown=?, sharpe=?, size_category=?, record_date=?
                WHERE fund_id=? AND week_label=?
            """, (rank, weekly_return, weekly_excess, ytd_return, ytd_excess,
                  ytd_drawdown, ytd_excess_drawdown, ann_return, ann_vol,
                  max_drawdown, sharpe,
                  size_cat, record_date, fund_id, week_label))
            updated += 1
        else:
            cur.execute("""
                INSERT INTO weekly_performances
                    (fund_id, week_label, record_date, rank, weekly_return,
                     weekly_excess, ytd_return, ytd_excess, ytd_drawdown,
                     ytd_excess_drawdown, ann_return, ann_vol, max_drawdown,
                     sharpe, size_category)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (fund_id, week_label, record_date, rank, weekly_return,
                  weekly_excess, ytd_return, ytd_excess, ytd_drawdown,
                  ytd_excess_drawdown, ann_return, ann_vol, max_drawdown,
                  sharpe, size_cat))
            inserted += 1

    conn.commit()
    print(f"  {inserted} inserted, {updated} updated, {skipped} skipped")

    # Fill excess for market neutral (benchmark = 0, so excess = absolute return)
    cur.execute("""
        UPDATE weekly_performances
        SET weekly_excess = COALESCE(weekly_excess, weekly_return),
            ytd_excess = COALESCE(ytd_excess, ytd_return)
        WHERE fund_id IN (SELECT id FROM funds WHERE strategy_type = 'market_neutral')
    """)
    conn.commit()
    if cur.rowcount > 0:
        print(f"  Filled excess for {cur.rowcount} market neutral records (benchmark=0)")

    # Anchor every YTD series at the previous calendar year-end. The baseline
    # carries no weekly return and is excluded from weekly/report statistics.
    insert_year_start_baselines(conn, cur)

    apply_nav_corrections(conn)

    # Compute excess for 量化选股 using 中证1000 as benchmark
    compute_stock_long_excess(conn, cur)

    # Compute ytd_excess_drawdown for ALL strategies from ytd_excess
    compute_excess_drawdown(conn, cur)


def compute_stock_long_excess(conn, cur):
    """Compute excess returns for 量化选股 (stock_long) using 中证1000 benchmark.

    Geometric excess（自洽；基准波动时不会像算术差复利那样高估超额）:
        weekly_excess = (1 + fund_weekly_return) / (1 + benchmark_weekly_return) - 1
        ytd_excess    = (1 + fund_ytd_return)   / (1 + benchmark_cum_from_1231)  - 1
    benchmark_cum_from_1231 = NAV(当周) / NAV(20251231) - 1
    """
    import json
    import os

    benchmark_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "benchmark_nav.json"
    )
    if not os.path.exists(benchmark_path):
        # Try relative to CWD
        benchmark_path = "benchmark_nav.json"
    if not os.path.exists(benchmark_path):
        print("  [SKIP] benchmark_nav.json not found, cannot compute stock_long excess")
        return

    with open(benchmark_path) as f:
        bench_data = json.load(f)

    zz1000 = bench_data.get("中证1000")
    if not zz1000:
        print("  [SKIP] 中证1000 not found in benchmark data")
        return

    # Build date -> NAV lookup
    b_map = dict(zip(zz1000["dates"], zz1000["navs"]))

    # Get all weeks sorted by record_date
    cur.execute("""
        SELECT DISTINCT week_label, record_date
        FROM weekly_performances
        ORDER BY record_date
    """)
    weeks = cur.fetchall()

    # Compute benchmark weekly returns
    # For week_i: return = NAV(record_date_i) / NAV(record_date_{i-1}) - 1
    # For the first week: return = NAV(record_date_0) / NAV(first_available_date) - 1
    bench_weekly = {}  # week_label -> benchmark weekly return
    prev_nav = None
    for wl, rd in weeks:
        rd_str = rd.replace("-", "")
        nav = b_map.get(rd_str)
        if nav is None:
            continue
        if prev_nav is None:
            # First week: anchor at year-start baseline (2025-12-31) so the
            # benchmark covers 12-31 -> 0109, matching the fund's ytd basis
            # (the first week's weekly_return IS the ytd_return from 12-31).
            first_nav = b_map.get("20251231")
            if first_nav and first_nav != 0:
                bench_weekly[wl] = nav / first_nav - 1.0
        else:
            bench_weekly[wl] = nav / prev_nav - 1.0
        prev_nav = nav

    # Benchmark cumulative return from year-start (2025-12-31) baseline,
    # used for the geometric ytd_excess (= fund ytd vs benchmark ytd).
    base_nav = b_map.get("20251231")
    bench_cum = {}  # week_label -> benchmark cumulative return from 12-31
    if base_nav and base_nav != 0:
        for wl, rd in weeks:
            rd_str = rd.replace("-", "")
            nav = b_map.get(rd_str)
            if nav is not None:
                bench_cum[wl] = nav / base_nav - 1.0

    # Get stock_long fund IDs
    cur.execute("SELECT id FROM funds WHERE strategy_type = 'stock_long'")
    stock_long_ids = [r[0] for r in cur.fetchall()]

    if not stock_long_ids:
        print("  [SKIP] No stock_long funds found")
        return

    updated = 0
    for fid in stock_long_ids:
        # Get all weekly data for this fund, ordered by date
        cur.execute("""
            SELECT week_label, weekly_return, ytd_return
            FROM weekly_performances
            WHERE fund_id = ?
            ORDER BY record_date
        """, (fid,))
        fund_weeks = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

        for wl, rd in weeks:
            if wl not in fund_weeks:
                continue
            weekly_ret, ytd_ret = fund_weeks[wl]
            bench_ret = bench_weekly.get(wl)
            bench_c = bench_cum.get(wl)

            weekly_excess = None
            ytd_excess = None
            # Single-week geometric excess
            if weekly_ret is not None and bench_ret is not None and (1.0 + bench_ret) != 0:
                weekly_excess = (1.0 + weekly_ret) / (1.0 + bench_ret) - 1.0
            # Cumulative geometric excess — self-consistent: equals
            # (1+fund_ytd)/(1+bench_ytd) - 1 directly, not a weekly-compounded
            # estimate (which diverges when ∏(1+weekly_return) != 1+ytd_return).
            if ytd_ret is not None and bench_c is not None and (1.0 + bench_c) != 0:
                ytd_excess = (1.0 + ytd_ret) / (1.0 + bench_c) - 1.0

            if weekly_excess is not None or ytd_excess is not None:
                cur.execute("""
                    UPDATE weekly_performances
                    SET weekly_excess = ?, ytd_excess = ?
                    WHERE fund_id = ? AND week_label = ?
                """, (None if weekly_excess is None else round(weekly_excess, 10),
                      None if ytd_excess is None else round(ytd_excess, 10),
                      fid, wl))
                updated += 1

    conn.commit()
    print(f"  Computed excess for {updated} stock_long records (benchmark=中证1000, geometric)")


def compute_excess_drawdown(conn, cur):
    """Compute ytd_excess_drawdown from ytd_excess for ALL funds.

    excess_nav[i]  = 1.0 + ytd_excess[i]
    peak[i]        = max(excess_nav[0..i])
    drawdown[i]    = (excess_nav[i] - peak[i]) / peak[i]
    """
    cur.execute("SELECT id FROM funds")
    fund_ids = [r[0] for r in cur.fetchall()]

    updated = 0
    for fid in fund_ids:
        cur.execute("""
            SELECT week_label, ytd_excess
            FROM weekly_performances
            WHERE fund_id = ? AND ytd_excess IS NOT NULL
            ORDER BY record_date
        """, (fid,))
        rows = cur.fetchall()
        if not rows:
            continue

        peak_excess_nav = -float("inf")
        for wl, ytd_ex in rows:
            excess_nav = 1.0 + ytd_ex
            if excess_nav > peak_excess_nav:
                peak_excess_nav = excess_nav
            if peak_excess_nav != 0:
                dd = (excess_nav - peak_excess_nav) / peak_excess_nav
            else:
                dd = 0.0

            cur.execute("""
                UPDATE weekly_performances
                SET ytd_excess_drawdown = ?
                WHERE fund_id = ? AND week_label = ?
            """, (round(dd, 10), fid, wl))
            updated += 1

    conn.commit()
    print(f"  Computed ytd_excess_drawdown for {updated} records across {len(fund_ids)} funds")


def build_time_series(conn):
    """Build merged time series and export results."""
    cur = conn.cursor()

    # Get all weeks
    cur.execute("""
        SELECT DISTINCT week_label FROM weekly_performances
        WHERE week_label NOT LIKE 'BASELINE-%'
        ORDER BY week_label
    """)
    week_labels = [r[0] for r in cur.fetchall()]
    print(f"\nTotal weeks: {len(week_labels)}")
    print("Week labels:", ", ".join(week_labels))

    # ── Summary by strategy ──
    print("\n" + "=" * 90)
    print("STRATEGY SUMMARY")
    print("=" * 90)

    cur.execute("""
        SELECT
            f.strategy_type,
            COUNT(DISTINCT f.id) as fund_count,
            COUNT(DISTINCT wp.week_label) as weeks,
            COUNT(*) as total_records,
            ROUND(AVG(wp.weekly_return) * 100, 2) as avg_wk_ret_pct,
            ROUND(AVG(wp.weekly_return) * 100 * 52, 2) as ann_ret_pct,
            ROUND(AVG(wp.ann_return) * 100, 2) as avg_ann_ret_pct,
            ROUND(AVG(wp.sharpe), 2) as avg_sharpe,
            COUNT(DISTINCT wp.week_label || '-' || CAST(wp.fund_id AS TEXT)) as checksum
        FROM weekly_performances wp
        JOIN funds f ON f.id = wp.fund_id
        WHERE wp.week_label NOT LIKE 'BASELINE-%'
        GROUP BY f.strategy_type
        ORDER BY fund_count DESC
    """)

    print(f"  {'Strategy':<20s} {'Funds':>6s} {'Weeks':>6s} {'Records':>8s} {'Avg WkRet':>10s} {'Ann Est':>10s} {'Avg Sharpe':>10s}")
    print("  " + "-" * 80)
    for row in cur.fetchall():
        strategy, fc, wks, recs, awr, aer, aar, ash, _ = row
        label = STRATEGY_CN.get(strategy, strategy)
        print(f"  {label:<20s} {fc:>6d} {wks:>6d} {recs:>8d} {awr:>8.2f}% {aer:>8.2f}% {ash:>8.2f}")

    # ── Top funds by coverage ──
    print("\n" + "=" * 90)
    print("TOP 25 FUNDS BY COVERAGE (most consistent across weeks)")
    print("=" * 90)

    cur.execute("""
        SELECT f.name, fc.name, f.strategy_type,
               COUNT(DISTINCT wp.week_label) as wks,
               ROUND(AVG(wp.weekly_return) * 100, 2) as avg_ret,
               ROUND(AVG(wp.sharpe), 2) as avg_sh
        FROM weekly_performances wp
        JOIN funds f ON f.id = wp.fund_id
        JOIN fund_companies fc ON fc.id = f.company_id
        WHERE wp.week_label NOT LIKE 'BASELINE-%'
        GROUP BY f.id
        ORDER BY wks DESC, avg_ret DESC
        LIMIT 25
    """)

    print(f"  {'Fund Name':<40s} {'Company':<15s} {'Strategy':<12s} {'Weeks':>5s} {'Avg Ret%':>9s} {'Avg Sharpe':>10s}")
    print("  " + "-" * 100)
    for row in cur.fetchall():
        fname, cname, strat, wks, avg_ret, avg_sh = row
        label = STRATEGY_CN.get(strat, strat)
        print(f"  {fname:<40s} {cname:<15s} {label:<12s} {wks:>5d} {avg_ret:>7.2f}% {avg_sh:>8.2f}")

    # ── Sample time series: 量化选股 Top 8 ──
    print("\n" + "=" * 90)
    print("TIME SERIES: 量化选股 — Weekly Returns for Top 8 Coverage Funds")
    print("=" * 90)

    cur.execute("""
        SELECT f.id, f.name, fc.name
        FROM weekly_performances wp
        JOIN funds f ON f.id = wp.fund_id
        JOIN fund_companies fc ON fc.id = f.company_id
        WHERE f.strategy_type = 'stock_long'
          AND wp.week_label NOT LIKE 'BASELINE-%'
        GROUP BY f.id
        ORDER BY COUNT(DISTINCT wp.week_label) DESC
        LIMIT 8
    """)
    top_funds = cur.fetchall()

    # Print header
    header = f"  {'Fund':38s}"
    for wl in week_labels:
        header += f" {wl:>10s}"
    print(header)
    print("  " + "-" * (40 + 11 * len(week_labels)))

    for fid, fname, cname in top_funds:
        cur.execute("""
            SELECT week_label, weekly_return FROM weekly_performances
            WHERE fund_id = ? ORDER BY record_date
        """, (fid,))
        returns = {r[0]: r[1] for r in cur.fetchall()}

        series = ""
        for wl in week_labels:
            ret = returns.get(wl)
            if ret is not None:
                series += f" {ret*100:>+8.2f}%"
            else:
                series += f" {'·':>10s}"

        print(f"  {fname:<38s}{series}")

    # ── Time series for 市场中性 ──
    print("\n" + "=" * 90)
    print("TIME SERIES: 市场中性 — Weekly Returns for Top 8 Coverage Funds")
    print("=" * 90)

    cur.execute("""
        SELECT f.id, f.name, fc.name
        FROM weekly_performances wp
        JOIN funds f ON f.id = wp.fund_id
        JOIN fund_companies fc ON fc.id = f.company_id
        WHERE f.strategy_type = 'market_neutral'
          AND wp.week_label NOT LIKE 'BASELINE-%'
        GROUP BY f.id
        ORDER BY COUNT(DISTINCT wp.week_label) DESC
        LIMIT 8
    """)
    top_funds = cur.fetchall()

    print(header)
    print("  " + "-" * (40 + 11 * len(week_labels)))

    for fid, fname, cname in top_funds:
        cur.execute("""
            SELECT week_label, weekly_return FROM weekly_performances
            WHERE fund_id = ? ORDER BY record_date
        """, (fid,))
        returns = {r[0]: r[1] for r in cur.fetchall()}

        series = ""
        for wl in week_labels:
            ret = returns.get(wl)
            if ret is not None:
                series += f" {ret*100:>+8.2f}%"
            else:
                series += f" {'·':>10s}"

        print(f"  {fname:<38s}{series}")

    # ── Export merged CSV ──
    print(f"\nExporting merged time series to CSV: {CSV_OUTPUT}")
    cur.execute("""
        SELECT
            f.name, fc.name, f.strategy_type, wp.week_label,
            wp.record_date, wp.weekly_return, wp.weekly_excess,
            wp.ytd_return, wp.ann_return, wp.sharpe, wp.size_category
        FROM weekly_performances wp
        JOIN funds f ON f.id = wp.fund_id
        JOIN fund_companies fc ON fc.id = f.company_id
        WHERE wp.week_label NOT LIKE 'BASELINE-%'
        ORDER BY f.strategy_type, f.name, wp.record_date
    """)

    with open(CSV_OUTPUT, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow([
            'fund_name', 'company', 'strategy_type', 'week_label',
            'record_date', 'weekly_return', 'weekly_excess',
            'ytd_return', 'ann_return', 'sharpe', 'size_category'
        ])
        writer.writerows(cur.fetchall())

    # Count rows
    with open(CSV_OUTPUT) as f:
        row_count = sum(1 for _ in f) - 1
    print(f"  {row_count} rows exported")


def validate_database(conn):
    """Run the checks required before a staged database can be published."""
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"SQLite integrity check failed: {integrity}")
    foreign_key_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    if foreign_key_errors:
        raise RuntimeError(
            f"SQLite foreign key check failed: {foreign_key_errors[:5]}")
    if conn.execute("SELECT COUNT(*) FROM weekly_performances").fetchone()[0] == 0:
        raise RuntimeError("Staged database contains no weekly performance records")


def create_staging_database(full_rebuild):
    """Create a same-filesystem database that can be atomically published."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        prefix=f".{DB_PATH.stem}-", suffix=".sqlite3", dir=DB_PATH.parent, delete=False)
    stage_path = Path(handle.name)
    handle.close()

    stage_conn = sqlite3.connect(str(stage_path))
    stage_conn.execute("PRAGMA foreign_keys=ON")
    if not full_rebuild and DB_PATH.exists():
        source_conn = sqlite3.connect(str(DB_PATH))
        try:
            source_conn.backup(stage_conn)
        finally:
            source_conn.close()
    stage_conn.execute("PRAGMA journal_mode=WAL")
    return stage_path, stage_conn


def publish_database(stage_path):
    """Keep a consistent backup, then atomically replace the production DB."""
    backup_path = None
    if DB_PATH.exists():
        DB_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_path = DB_BACKUP_DIR / f"cc_data_{stamp}.sqlite3"
        source_conn = sqlite3.connect(str(DB_PATH))
        backup_conn = sqlite3.connect(str(backup_path))
        try:
            checkpoint = source_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint and checkpoint[0] != 0:
                raise RuntimeError(
                    "Production database is busy; refusing to replace it while WAL is active")
            source_conn.backup(backup_conn)
        finally:
            backup_conn.close()
            source_conn.close()

    # A staged DB is switched to DELETE mode before this call. Remaining old
    # sidecars indicate that another process still has the production DB open;
    # replacing it in that state would make the visible database ambiguous.
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{DB_PATH}{suffix}")
        if sidecar.exists():
            raise RuntimeError(
                f"Production database is still in use ({sidecar.name}); publish aborted")
    os.replace(stage_path, DB_PATH)
    return backup_path


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Import weekly quant performance into SQLite")
    parser.add_argument("--full", "--rebuild", action="store_true", dest="full_rebuild")
    parser.add_argument(
        "--source-dir", type=Path,
        help="Excel directory; full rebuild defaults to the newest canonical year, "
             "incremental import defaults to data/",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    full_rebuild = args.full_rebuild
    source_dir = args.source_dir
    if source_dir is None:
        staged_files = list(DATA_DIR.glob("*点睛业绩放送*.xlsx"))
        source_dir = (
            default_canonical_source_dir()
            if full_rebuild or not staged_files
            else DATA_DIR
        )
    source_dir = source_dir.resolve()

    print("=" * 60)
    print("  量化私募周度业绩数据导入工具")
    if full_rebuild:
        print("  Mode: FULL rebuild (--full)")
    else:
        print("  Mode: INCREMENTAL (use --full to force rebuild)")
    print("=" * 60)

    # Check existing weeks before import (for incremental reporting)
    existing_weeks = set()
    if not full_rebuild and DB_PATH.exists():
        existing_conn = sqlite3.connect(str(DB_PATH))
        try:
            rows = existing_conn.execute(
                "SELECT DISTINCT week_label FROM weekly_performances "
                "WHERE week_label NOT LIKE 'BASELINE-%'")
            existing_weeks = {r[0] for r in rows.fetchall()}
        except sqlite3.OperationalError:
            pass  # table doesn't exist yet (first run)
        finally:
            existing_conn.close()

    # Parse and validate every input before creating or replacing a database.
    print(f"\nSource directory: {source_dir}")
    source_files, manifest = discover_source_files(source_dir)
    all_records, company_set, fund_set = parse_all_files(source_files)
    validate_import_records(all_records)
    manifest = write_import_manifest(manifest, all_records)
    print(
        "  Input manifest: {} selected files, {} identical duplicate(s), {} to {}".format(
            manifest["selected_file_count"], len(manifest["duplicates"]),
            manifest["record_date_min"], manifest["record_date_max"]))
    print(f"  Manifest saved: {IMPORT_MANIFEST_PATH}")

    # Report new vs existing weeks
    new_weeks = set()
    for rec in all_records:
        new_weeks.add(rec[2])  # week_label is 3rd element
    fresh_weeks = new_weeks - existing_weeks
    if existing_weeks:
        print(f"  Existing weeks in DB: {len(existing_weeks)}")
        print(f"  New weeks to import:  {len(fresh_weeks)}")
        if fresh_weeks:
            print(f"  New: {', '.join(sorted(fresh_weeks))}")
        else:
            print("  ✅ Database is up to date — no new weeks found")
    elif new_weeks:
        print(f"  Weeks to import: {len(new_weeks)}")

    stage_path, conn = create_staging_database(full_rebuild)
    try:
        create_schema(conn)
        import_to_db(conn, all_records, company_set, fund_set)
        validate_database(conn)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()
        conn = None
        backup_path = publish_database(stage_path)
    except Exception:
        if conn is not None:
            conn.close()
        if stage_path.exists():
            stage_path.unlink()
        raise

    print(f"  Published staged database atomically: {DB_PATH}")
    if backup_path:
        print(f"  Previous database backup: {backup_path}")

    # Derived exports are generated only after the database has been published.
    published_conn = sqlite3.connect(str(DB_PATH))
    try:
        export_correction_audit(
            published_conn, DATA_DIR.parent / "output" / "nav_corrections_latest.json")
        build_time_series(published_conn)
    finally:
        published_conn.close()

    print(f"\n{'=' * 60}")
    print(f"  Database: {DB_PATH}")
    print(f"  CSV Export: {CSV_OUTPUT}")
    print("  ✅ All done!")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
