"""Import complete company_fund_list pages for operating products."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = "1(正在运作)、2(正常清算)、3(提前清算)、4(延期清算)、5(投顾协议已终止)、6(非正常清算)"
PROFILE_FIELDS = ("established_on", "primary_strategy", "secondary_strategy")


def initialize_schema(db):
    existing = {row[1] for row in db.execute("PRAGMA table_info(products)")}
    if existing:
        for field in PROFILE_FIELDS:
            if field not in existing:
                db.execute(f"ALTER TABLE products ADD COLUMN {field} TEXT")
        view_fields = {row[1] for row in db.execute("PRAGMA table_info(watched_products_by_manager)")}
        if view_fields and not set(PROFILE_FIELDS).issubset(view_fields):
            db.execute("DROP VIEW watched_products_by_manager")
    db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))


def profile_values(row):
    established_on, primary, secondary = (
        (row.get(key) or "").strip() or None for key in ("成立日期", "一级策略", "二级策略")
    )
    return None if established_on == "0000-00-00" else established_on, primary, secondary


def validated_rows(code, pages):
    total = pages[0]["总条数"]
    rows = [row for page in pages for row in page["data"]]
    if len(rows) != total or any(
        page["页码"] != index or page["总条数"] != total or page["总页数"] != len(pages)
        for index, page in enumerate(pages, 1)
    ):
        raise ValueError(f"分页不完整或总条数不一致：{code}")
    seen = {}
    for row in rows:
        filed = row["备案编码"].strip().upper()
        if row[STATE] != 1 or not row["基金全称"].strip():
            raise ValueError(f"产品状态或名称不符合要求：{code} / {filed}")
        if not filed:
            yield None, row
        elif filed not in seen:
            seen[filed] = row
            yield filed, row
        elif seen[filed] != row:
            raise ValueError(f"同一备案编号的产品资料不一致：{code} / {filed}")


def import_batch(db, batch, fetched_at):
    with db:
        for item in batch:
            code = item["registration_no"]
            pages = item["pages"]
            rows = list(validated_rows(code, pages))
            batch_id = db.execute(
                "INSERT INTO manager_product_batches"
                "(registration_no, source, fetched_at, reported_count) "
                "VALUES (?, '火富牛 MCP', ?, ?)",
                (code, fetched_at, pages[0]["总条数"]),
            ).lastrowid
            for position, (reported_filing_no, row) in enumerate(rows, 1):
                name = row["基金全称"]
                reason = None
                if not reported_filing_no:
                    reason = "未返回备案编号"
                elif not row["基金管理人名称"]:
                    reason = "投顾产品，未返回基金管理人" if row["投资顾问"] else "未返回基金管理人"
                filing_no = None if reason else reported_filing_no
                if filing_no:
                    result = db.execute(
                        "INSERT INTO products(filing_no, registration_no, full_name, established_on, "
                        "primary_strategy, secondary_strategy) VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(filing_no) DO UPDATE SET full_name=excluded.full_name, "
                        "established_on=coalesce(products.established_on, excluded.established_on), "
                        "primary_strategy=coalesce(products.primary_strategy, excluded.primary_strategy), "
                        "secondary_strategy=coalesce(products.secondary_strategy, excluded.secondary_strategy) "
                        "WHERE products.registration_no=excluded.registration_no",
                        (filing_no, code, name, *profile_values(row)),
                    )
                    if not result.rowcount:
                        raise ValueError(f"备案编号已关联另一管理人：{filing_no}")

                db.execute(
                    "INSERT INTO manager_product_list_rows("
                    "batch_id, position, filing_no, reported_filing_no, full_name, primary_strategy, "
                    "secondary_strategy, established_on, last_nav_date, last_nav, review_reason, "
                    "source_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        batch_id, position, filing_no, reported_filing_no, name,
                        row["一级策略"], row["二级策略"], row["成立日期"],
                        row["最新净值日期"], row["最新净值"], reason,
                        json.dumps(row, ensure_ascii=False, sort_keys=True),
                    ),
                )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--db", type=Path, default=ROOT / "private_fund.sqlite3")
    args = parser.parse_args()
    fetched_at = datetime.fromtimestamp(args.batch.stat().st_mtime, timezone.utc).isoformat()
    batch = json.loads(args.batch.read_text(encoding="utf-8"))
    with closing(sqlite3.connect(args.db)) as db:
        initialize_schema(db)
        import_batch(db, batch, fetched_at)


if __name__ == "__main__":
    main()
