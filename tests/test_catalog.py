import sqlite3


def _db_columns(db_path) -> dict[str, list[str]]:
    conn = sqlite3.connect(db_path)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    columns = {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in tables}
    conn.close()
    return columns


def test_catalog_covers_every_table_and_column(catalog, mini_db_path):
    # 스키마를 바꾸고 카탈로그를 안 고치면 LLM이 모르는 컬럼이 생기므로 테스트로 강제한다.
    db_columns = _db_columns(mini_db_path)
    assert set(catalog.tables) == set(db_columns)
    for table, columns in db_columns.items():
        assert list(catalog.tables[table].columns) == columns, table


def test_grain_and_relationship_columns_exist(catalog):
    for table in catalog.tables.values():
        assert set(table.grain) <= set(table.columns), table.name
        assert table.kind in {"fact", "dimension"}, table.name

    for pair in catalog.relationships:
        for ref in pair:
            table, column = ref.split(".")
            assert column in catalog.tables[table].columns, ref


def test_render_schema_includes_types_and_rules(catalog):
    text = catalog.render_schema({"orders": {"order_id": "TEXT"}})
    assert "- order_id TEXT: 주문 ID" in text
    assert "orders.customer_id = customers.customer_id" in text

    rules = catalog.render_business_rules()
    assert "customer_unique_id" in rules
    assert "매출 (GMV)" in rules
