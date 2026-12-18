"""Read a saved native question from the freshly built application and check migrations."""

import json
import os
import subprocess

from schema_gate import export, inspect, read, serialize


def warehouse(statement):
    return subprocess.check_output(
        [
            "docker",
            "exec",
            "-i",
            "warehouse",
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            "customer",
        ],
        text=True,
        input=statement,
    ).strip()


def columns():
    return json.loads(
        warehouse("""
        SELECT json_object_agg(column_name, data_type)
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'subscriptions';
    """)
    )


def verify(request, admin):
    if not __debug__ or os.getenv("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Use a fresh disposable CI warehouse with assertions enabled")
    warehouse("""
        CREATE TABLE subscriptions (tenant_id text, annual_cents bigint, status text);
        INSERT INTO subscriptions VALUES
          ('north', 250, 'active'), ('north', 401, 'active'),
          ('north', 299, 'inactive'), ('south', 540, 'active');
    """)
    database = request(
        "database",
        {
            "name": "BI schema fixture",
            "engine": "postgres",
            "details": {
                "host": "warehouse",
                "port": 5432,
                "dbname": "customer",
                "user": "postgres",
                "password": os.environ["RJ_BI_SOURCE_PASSWORD"],
            },
        },
        session=admin,
    )["id"]
    query = (
        "SELECT tenant_id, SUM(annual_cents) AS arr_cents FROM subscriptions "
        "WHERE status = 'active' GROUP BY tenant_id ORDER BY tenant_id"
    )
    card = request(
        "card",
        {
            "name": "Yearly subscriptions",
            "display": "table",
            "visualization_settings": {},
            "dataset_query": {"type": "native", "database": database, "native": {"query": query}},
        },
        session=admin,
    )["id"]
    path = f"card/{card}"
    request(path, expected=401)
    saved = request(path, session=admin)
    assert saved["id"] == card
    schema = {
        "version": 1,
        "workspace": "north",
        "database_id": database,
        "tables": {"subscriptions": columns()},
    }
    published = read(serialize(export(schema, [saved]), "yaml").encode(), ".yaml")
    assert published["cards"][0]["sql"] == query
    result = request(path + "/query", {"parameters": [], "ignore_cache": True}, session=admin, expected=202)
    assert result["status"] == "completed"
    assert result["data"]["rows"] == [["north", 651], ["south", 540]]
    baseline = inspect(published)
    assert baseline["failed"] == [] and baseline["passed"][0]["method"] == "explain"
    warehouse("ALTER TABLE subscriptions RENAME COLUMN annual_cents TO renamed_cents;")
    schema["tables"]["subscriptions"] = columns()
    broken = inspect(export(schema, [saved]), baseline)
    assert broken["failed"] == [{"card": card, "reason": "missing_column"}]
    warehouse(
        "ALTER TABLE subscriptions RENAME COLUMN renamed_cents TO annual_cents; ALTER TABLE subscriptions ADD COLUMN notes text;"
    )
    schema["tables"]["subscriptions"] = columns()
    compatible = inspect(export(schema, [saved]), baseline)
    assert compatible["failed"] == [] and compatible["passed"] == baseline["passed"]
    print(
        "::notice::BI schema check verified a saved native card, its totals, a breaking rename and a compatible migration"
    )
