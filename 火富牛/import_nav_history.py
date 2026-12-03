"""Import historical NAV responses from 火富牛 MCP into SQLite."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENDPOINTS = {"fund_platform_price": "平台", "fund_company_price": "团队"}
NAV_FIELDS = ("单位净值", "累计净值", "复权净值")


def decimal_text(raw):
    if raw is None:
        return None
    text = str(raw).strip()
    if text in ("", "-", "--", "—", "null"):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"无效净值：{text}") from exc
    if not value.is_finite():
        raise ValueError(f"无效净值：{text}")
    return text


def normalize_response(response, start, end):
    data = response.get("data", response) if isinstance(response, dict) else response
    if not isinstance(data, list):
        message = data.get("error") if isinstance(data, dict) else None
        return (
            "restricted" if message == "管理人不展示" else "error",
            message or json.dumps(data, ensure_ascii=False),
            [],
        )

    rows = []
    missing = 0
    for item in data:
        day = date.fromisoformat(item["净值日期"]).isoformat()
        if not start <= day <= end:
            raise ValueError(f"净值日期超出查询范围：{day}")
        values = tuple(decimal_text(item.get(key)) for key in NAV_FIELDS)
        if not any(value is not None for value in values):
            missing += 1
            continue
        rows.append((day, values))
    note = f"{missing} 条未提供任一净值数值" if missing else None
    return "returned" if rows else "no_data", note, rows


def store_rows(db, code, source, query_id, rows):
    for day, values in rows:
        old = db.execute(
            "SELECT unit_nav,cumulative_nav,adjusted_nav FROM product_nav_history "
            "WHERE filing_no=? AND nav_source=? AND nav_date=?",
            (code, source, day),
        ).fetchone()
        if old is None:
            db.execute(
                "INSERT INTO product_nav_history VALUES (?,?,?,?,?,?,?)",
                (code, source, day, *values, query_id),
            )
        elif any(a is not None and b is not None and Decimal(a) != Decimal(b)
                 for a, b in zip(old, values)):
            db.execute(
                "INSERT OR IGNORE INTO product_nav_conflicts VALUES (?,?,?)",
                (query_id, day, json.dumps(values, ensure_ascii=False)),
            )
        elif any(a is None and b is not None for a, b in zip(old, values)):
            merged = tuple(b if a is None else a for a, b in zip(old, values))
            db.execute(
                "UPDATE product_nav_history SET unit_nav=?, cumulative_nav=?, "
                "adjusted_nav=?, query_id=? WHERE filing_no=? AND nav_source=? AND nav_date=?",
                (*merged, query_id, code, source, day),
            )


def import_responses(db, payloads):
    with db:
        for item in payloads:
            code = item["filing_no"]
            start = date.fromisoformat(item["start_date"]).isoformat()
            end = date.fromisoformat(item["end_date"]).isoformat()
            if start > end or not item["responses"] or not item["responses"].keys() <= ENDPOINTS.keys():
                raise ValueError(f"查询范围或来源无效：{code}")
            for endpoint, response in item["responses"].items():
                source = ENDPOINTS[endpoint]
                status, note, rows = normalize_response(response, start, end)
                cursor = db.execute(
                    "INSERT INTO product_nav_queries "
                    "(filing_no,nav_source,start_date,end_date,fetched_at,status,result_rows,message) "
                    "VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT (filing_no,nav_source,start_date,end_date,fetched_at) DO NOTHING",
                    (code, source, start, end, item["fetched_at"], status, len(rows), note),
                )
                if cursor.rowcount:
                    store_rows(db, code, source, cursor.lastrowid, rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--db", type=Path, default=ROOT / "private_fund.sqlite3")
    args = parser.parse_args()
    files = sorted(args.directory.glob("*.json"))
    if not files:
        parser.error("未找到净值查询结果")
    with closing(sqlite3.connect(args.db)) as db:
        db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        import_responses(db, (json.loads(f.read_text(encoding="utf-8")) for f in files))


if __name__ == "__main__":
    main()
