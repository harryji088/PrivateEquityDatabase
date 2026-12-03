"""Import validated 火富牛 manager snapshots into the local SQLite database."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent


def import_batch(conn: sqlite3.Connection, batch: list[dict], fetched_at: str) -> None:
    prepared = []
    seen = set()
    for item in batch:
        code = item["registration_no"]
        responses = item["responses"]
        profile = responses["company_info"]["data"]
        scale = responses["company_scale"]["data"]
        strategy_indices = responses["get_company_strategy_index"]["data"]
        if (
            item["errors"]
            or code in seen
            or not re.fullmatch(r"P[0-9]+", code)
            or profile["登记编号"] != code
            or not profile["全称"].strip()
            or not isinstance(scale, list)
            or not isinstance(strategy_indices, list)
        ):
            raise ValueError(f"管理人数据不完整或登记编号不一致：{code}")
        seen.add(code)
        history = []
        for row in scale:
            month = row["日期"]
            datetime.strptime(month, "%Y-%m")
            count_text = row["运作中产品数"]
            count = int(count_text.removesuffix("只")) if count_text else None
            history.append((month, row["管理规模"], count))
        payloads = tuple(json.dumps(value, ensure_ascii=False, sort_keys=True)
                         for value in (profile, scale, strategy_indices))
        prepared.append((code, item["alias"], profile, payloads, history))

    with conn:
        for code, alias, profile, payloads, history in prepared:
            conn.execute(
                "INSERT INTO managers(registration_no, tracking_name) VALUES (?, ?) "
                "ON CONFLICT(registration_no) DO NOTHING",
                (code, alias),
            )
            snapshot_id = conn.execute(
                "INSERT INTO manager_snapshots("
                "registration_no, source, fetched_at, full_name, founded_on, "
                "profile_json, scale_json, strategy_indices_json) "
                "VALUES (?, '火富牛', ?, ?, ?, ?, ?, ?)",
                (code, fetched_at, profile["全称"], profile.get("成立日期"), *payloads),
            ).lastrowid
            conn.executemany(
                "INSERT INTO manager_scale_history VALUES (?, ?, ?, ?)",
                [(snapshot_id, *row) for row in history],
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--db", type=Path, default=ROOT / "private_fund.sqlite3")
    args = parser.parse_args()
    batch = json.loads(args.batch.read_text(encoding="utf-8"))
    fetched_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
    with closing(sqlite3.connect(args.db)) as conn:
        conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        import_batch(conn, batch, fetched_at)
    print(f"已入库 {len(batch)} 家管理人")


if __name__ == "__main__":
    main()
