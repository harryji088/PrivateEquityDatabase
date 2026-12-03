"""Import a 火富牛 MCP manager due diligence batch."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LABEL_KEYS = {
    "company_shareholder": "股东名称",
    "company_manager": "name_cn",
    "company_risk_sincerity": "tip",
    "company_risk_tip": "tip",
    "company_senior": "name",
    "company_senior_list": "name",
    "company_detail": "fund_name",
}
RISK_AND_TEAM = {"company_shareholder", "company_manager", "company_risk_sincerity", "company_risk_tip"}
PROFILE_SUPPLEMENT = {"company_senior", "company_senior_list", "company_detail"}


def import_batch(conn: sqlite3.Connection, batch: list[dict], fetched_at: str) -> None:
    with conn:
        for item in batch:
            code = item["registration_no"]
            responses = item["responses"]
            endpoints = responses.keys() - {"company_info"}
            if item["errors"] or endpoints not in (RISK_AND_TEAM, PROFILE_SUPPLEMENT):
                raise ValueError(f"尽调查询结果不完整：{code}")
            if "company_info" in responses:
                profile = conn.execute(
                    "SELECT profile_json FROM manager_snapshots WHERE registration_no=? "
                    "AND source='火富牛' ORDER BY fetched_at DESC, id DESC LIMIT 1",
                    (code,),
                ).fetchone()
                if not profile or json.loads(profile[0]) != responses["company_info"].get("data"):
                    raise ValueError(f"管理人基本资料有变化，请先导入管理人资料快照：{code}")
            for endpoint, response in responses.items():
                if endpoint == "company_info":
                    continue
                data = response.get("data")
                records = data.get("list") if isinstance(data, dict) else data
                if response.get("error") == "未查询到数据" or data == {"error": "未查询到数据"}:
                    records = []
                if not isinstance(records, list) or not all(
                    isinstance(record, dict) for record in records
                ):
                    raise ValueError(f"无法识别尽调查询响应：{code} / {endpoint}")

                status = "returned" if records else "not_found"
                raw = json.dumps(response, ensure_ascii=False, sort_keys=True)
                cursor = conn.execute(
                    "INSERT INTO manager_due_diligence_checks "
                    "(registration_no, source, fetched_at, endpoint, status, response_json) "
                    "VALUES (?, '火富牛 MCP', ?, ?, ?, ?) "
                    "ON CONFLICT (registration_no, source, endpoint, fetched_at) DO NOTHING",
                    (code, fetched_at, endpoint, status, raw),
                )
                if not cursor.rowcount:
                    prior = conn.execute(
                        "SELECT response_json FROM manager_due_diligence_checks "
                        "WHERE registration_no=? AND source='火富牛 MCP' "
                        "AND fetched_at=? AND endpoint=?",
                        (code, fetched_at, endpoint),
                    ).fetchone()
                    if prior != (raw,):
                        raise ValueError(f"同一采集时间的尽调响应冲突：{code} / {endpoint}")
                    continue

                conn.executemany(
                    "INSERT INTO manager_due_diligence_records VALUES (?, ?, ?, ?)",
                    [
                        (
                            cursor.lastrowid,
                            index,
                            record.get(LABEL_KEYS[endpoint]),
                            json.dumps(record, ensure_ascii=False, sort_keys=True),
                        )
                        for index, record in enumerate(records, 1)
                    ],
                )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--fetched-at", required=True, type=datetime.fromisoformat)
    parser.add_argument("--db", type=Path, default=ROOT / "private_fund.sqlite3")
    args = parser.parse_args()
    if args.fetched_at.tzinfo is None:
        parser.error("--fetched-at must include a time zone")
    fetched_at = args.fetched_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    batch = json.loads(args.batch.read_text(encoding="utf-8"))
    with closing(sqlite3.connect(args.db)) as conn:
        conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        import_batch(conn, batch, fetched_at)


if __name__ == "__main__":
    main()
