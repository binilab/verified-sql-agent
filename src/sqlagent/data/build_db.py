"""Olist 원본 CSV를 읽어 분석용 SQLite DB를 만든다.

적재 단계에서 처리하는 것
- 원본 컬럼명 오타(lenght → length) 수정
- 빈 문자열을 NULL로 변환 (숫자 컬럼에 '' 문자열이 섞여 집계가 틀어지는 것을 방지)
- PK 제약으로 중복 행을 적재 시점에 바로 발견
"""

import argparse
import csv
import sqlite3
from pathlib import Path

from sqlagent.config import DB_PATH, RAW_DATA_DIR

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

RAW_FILES = {
    "customers": "olist_customers_dataset.csv",
    "sellers": "olist_sellers_dataset.csv",
    "products": "olist_products_dataset.csv",
    "category_translation": "product_category_name_translation.csv",
    "orders": "olist_orders_dataset.csv",
    "order_items": "olist_order_items_dataset.csv",
    "order_payments": "olist_order_payments_dataset.csv",
    "order_reviews": "olist_order_reviews_dataset.csv",
}

COLUMN_RENAMES = {
    "product_name_lenght": "product_name_length",
    "product_description_lenght": "product_description_length",
}


def _load_table(conn: sqlite3.Connection, table: str, csv_path: Path) -> int:
    # utf-8-sig: 번역 테이블 CSV 앞에 붙은 BOM 제거
    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = [COLUMN_RENAMES.get(name, name) for name in next(reader)]
        placeholders = ", ".join("?" for _ in header)
        sql = f"INSERT INTO {table} ({', '.join(header)}) VALUES ({placeholders})"
        rows = ([value if value != "" else None for value in row] for row in reader)
        cursor = conn.executemany(sql, rows)
        return cursor.rowcount


def build_database(raw_dir: Path = RAW_DATA_DIR, db_path: Path = DB_PATH) -> dict[str, int]:
    missing = [name for name in RAW_FILES.values() if not (raw_dir / name).exists()]
    if missing:
        raise FileNotFoundError(f"원본 CSV가 없습니다: {', '.join(missing)} (위치: {raw_dir})")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_suffix(".tmp")
    tmp_path.unlink(missing_ok=True)

    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        counts = {
            table: _load_table(conn, table, raw_dir / name) for table, name in RAW_FILES.items()
        }
        conn.commit()
        fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            print(f"[경고] 외래키 불일치 {len(fk_violations)}건")
    finally:
        conn.close()

    # 적재가 끝까지 성공했을 때만 기존 DB를 교체한다.
    tmp_path.replace(db_path)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Olist CSV → SQLite 적재")
    parser.add_argument("--raw-dir", type=Path, default=RAW_DATA_DIR)
    parser.add_argument("--db-path", type=Path, default=DB_PATH)
    args = parser.parse_args()

    counts = build_database(args.raw_dir, args.db_path)
    for table, count in counts.items():
        print(f"{table:<22}{count:>10,}행")
    print(f"완료: {args.db_path}")


if __name__ == "__main__":
    main()
