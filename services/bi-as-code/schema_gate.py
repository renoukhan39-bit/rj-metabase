"""Check Git-managed Metabase native cards using a disposable PostgreSQL catalog."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from pglast import parser
import psycopg
from psycopg import sql
import yaml


class Invalid(ValueError):
    """Safe error messages. Never include the contents of a query or manifest."""


def require(condition, reason):
    if not condition:
        raise Invalid(reason)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(type(key) is str and key not in result, "invalid_or_duplicate_key")
        result[key] = value
    return result


class ManifestLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        require(not self.check_event(yaml.AliasEvent), "yaml_alias")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        return unique(self.construct_pairs(node, deep=True))


def read(raw, suffix):
    require(0 < len(raw) <= 1024 * 1024, "invalid_document_size")
    try:
        if suffix == ".json":
            return json.loads(raw, object_pairs_hook=unique)
        require(suffix in (".yaml", ".yml"), "invalid_extension")
        loader = ManifestLoader(raw)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
    except Invalid:
        raise
    except (ValueError, OverflowError, yaml.YAMLError, RecursionError) as exc:
        raise Invalid("invalid_document") from exc


def load(path):
    require(not path.is_symlink() and path.is_file(), "regular_file_required")
    with path.open("rb") as stream:
        return read(stream.read(1024 * 1024 + 1), path.suffix)


def identifier(value):
    return (
        type(value) is str
        and re.fullmatch("[a-z][a-z0-9_]{0,62}", value)
        and not value.startswith(("pg_", "sql_"))
        and value != "information_schema"
    )


def numeric_id(value):
    return type(value) is int and 0 < value < 2**63


TYPES = {
    "smallint",
    "integer",
    "bigint",
    "numeric",
    "real",
    "double precision",
    "boolean",
    "text",
    "varchar",
    "uuid",
    "date",
    "timestamp",
    "timestamptz",
    "jsonb",
}


def validate(doc):
    require(
        type(doc) is dict and set(doc) == {"version", "workspace", "database_id", "tables", "cards"},
        "invalid_fields",
    )
    require(type(doc["version"]) is int and doc["version"] == 1, "invalid_version")
    require(identifier(doc["workspace"]) and numeric_id(doc["database_id"]), "invalid_scope")
    tables = doc["tables"]
    require(type(tables) is dict and 1 <= len(tables) <= 100, "invalid_tables")
    for name, columns in tables.items():
        require(identifier(name) and type(columns) is dict and 1 <= len(columns) <= 256, "invalid_table")
        for key, value in columns.items():
            require(identifier(key) and type(value) is str and value in TYPES, "invalid_column")
    cards = doc["cards"]
    require(type(cards) is list and 1 <= len(cards) <= 500, "invalid_cards")
    seen = set()
    for card in cards:
        require(type(card) is dict and set(card) == {"id", "name", "sql"}, "invalid_card_fields")
        require(numeric_id(card["id"]) and card["id"] not in seen, "invalid_or_duplicate_card")
        seen.add(card["id"])
        require(type(card["name"]) is str and 0 < len(card["name"].strip()) <= 256, "invalid_name")
        text = card["sql"]
        require(
            type(text) is str and 0 < len(text.strip()) and len(text) <= 32768 and "\x00" not in text,
            "invalid_sql",
        )
    return dict(doc, cards=sorted(cards, key=lambda card: card["id"]))


def export(schema, cards):
    """Translate Metabase GET /api/card/:id responses. Never trust a card to pick its target."""
    require(type(schema) is dict and "cards" not in schema and type(cards) is list, "invalid_export")
    result = []
    for card in cards:
        require(type(card) is dict and not card.get("archived"), "invalid_saved_question")
        query = card.get("dataset_query")
        require(
            type(query) is dict
            and numeric_id(query.get("database"))
            and query["database"] == schema.get("database_id"),
            "database_mismatch",
        )
        if query.get("type") == "native":
            stage = query.get("native")
            require(type(stage) is dict, "invalid_native_query")
            text = stage.get("query")
        else:
            stages = query.get("stages")
            require(
                query.get("lib/type") == "mbql/query" and type(stages) is list and len(stages) == 1,
                "unsupported_query",
            )
            stage = stages[0]
            require(
                type(stage) is dict and stage.get("lib/type") == "mbql.stage/native", "unsupported_stage"
            )
            text = stage.get("native")
        require(not stage.get("template-tags") and not query.get("parameters"), "unresolved_parameters")
        result.append({"id": card.get("id"), "name": card.get("name"), "sql": text})
    return validate(dict(schema, cards=result))


def serialize(doc, format_name):
    normalized = validate(doc)
    if format_name == "yaml":
        return yaml.safe_dump(normalized, sort_keys=True, allow_unicode=True)
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


FUNCTIONS = {
    "abs",
    "avg",
    "ceil",
    "count",
    "date_part",
    "date_trunc",
    "floor",
    "length",
    "lower",
    "max",
    "min",
    "now",
    "round",
    "sum",
    "upper",
    "row_number",
    "rank",
    "dense_rank",
    "lag",
    "lead",
    "string_agg",
}


def nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from nodes(item)
    elif isinstance(value, dict):
        for key, child in value.items():
            yield key, child
            yield from nodes(child)


def check_statement(query, tables):
    """Require a single read-only PostgreSQL SELECT, including nested statements."""
    try:
        stmts = json.loads(parser.parse_sql_json(query))["stmts"]
        require(len(stmts) == 1 and "SelectStmt" in stmts[0]["stmt"], "select_only")
        tree = list(nodes(stmts[0]["stmt"]))
    except (parser.ParseError, RecursionError, json.JSONDecodeError) as exc:
        raise Invalid("sql_syntax") from exc
    ctes = {node["ctename"] for key, node in tree if key == "CommonTableExpr"}
    require(all(identifier(key) for key in ctes), "invalid_cte")
    for key, node in tree:
        if key.endswith("Stmt") and key != "SelectStmt":
            raise Invalid("select_only")
        if key in {
            "intoClause",
            "lockingClause",
            "RangeFunction",
            "RangeTableFunc",
            "RangeTableSample",
            "ParamRef",
            "SQLValueFunction",
            "CollateClause",
            "A_Star",
            "XmlExpr",
            "recursive",
        }:
            raise Invalid("unsupported_sql")
        if key == "RangeVar":
            require(not node.get("schemaname") and not node.get("catalogname"), "qualified_relation")
            require(node["relname"] in tables or node["relname"] in ctes, "missing_table")
        if key == "FuncCall":
            names = node["funcname"]
            require(len(names) == 1 and names[0]["String"]["sval"] in FUNCTIONS, "unsupported_function")
        if key in {"TypeName", "typeName"}:
            names = [name["String"]["sval"] for name in node.get("names", [])]
            require(
                names[:-1] in ([], ["pg_catalog"])
                and names
                and names[-1] in TYPES | {"int2", "int4", "int8", "float4", "float8", "bool"},
                "unsupported_cast",
            )
        if key == "A_Expr":
            require(len(node.get("name", [])) <= 1, "qualified_operator")


def connect():
    port = os.getenv("RJ_BI_PORT", "")
    password = os.getenv("RJ_BI_PASSWORD", "")
    require(port.isdecimal() and 1024 <= int(port) <= 65535 and password, "disposable_postgres_required")
    return psycopg.connect(
        host="127.0.0.1",
        port=port,
        dbname="postgres",
        user="bi_planner",
        password=password,
        connect_timeout=5,
        autocommit=True,
        prepare_threshold=None,
    )


def catalog(db, tables):
    db.execute("SET search_path TO pg_temp, pg_catalog")
    db.execute("SET statement_timeout = '1500ms'")
    db.execute("SET lock_timeout = '500ms'")
    for name, columns in tables.items():
        fields = sql.SQL(", ").join(
            sql.SQL("{} {}").format(sql.Identifier(col), sql.SQL(kind)) for col, kind in columns.items()
        )
        db.execute(sql.SQL("CREATE TEMP TABLE {} ({})").format(sql.Identifier(name), fields))
    db.execute("SET default_transaction_read_only = on")


def explain(db, statement):
    # EXECUTE is the argument to EXPLAIN. Never request ANALYZE or fetch user data.
    return db.execute(sql.SQL("EXPLAIN (FORMAT JSON, COSTS OFF) EXECUTE {}").format(statement)).fetchone()


def check_card(db, card, tables):
    check_statement(card["sql"], tables)
    statement = sql.Identifier("card_" + str(card["id"]))
    # PREPARE performs PostgreSQL parsing, name binding and type analysis.
    # Only a planner timeout *after* that successful step qualifies for fallback.
    db.execute(sql.SQL("PREPARE {} AS ").format(statement) + sql.SQL(card["sql"]), prepare=True)
    try:
        desc = db.pgconn.describe_prepared(("card_" + str(card["id"])).encode())
        require(desc.status == psycopg.pq.ExecStatus.COMMAND_OK and desc.nfields, "missing_result_metadata")
        signature = [(desc.fname(i).decode(), desc.ftype(i), desc.fmod(i)) for i in range(desc.nfields)]
        shape = sha256(json.dumps(signature).encode()).hexdigest()
        try:
            row = explain(db, statement)
            require(row and row[0] and row[0][0].get("Plan"), "missing_plan")
            return "explain", shape
        except psycopg.errors.QueryCanceled as exc:
            if "statement timeout" not in (exc.diag.message_primary or ""):
                raise
            return "metadata_only", shape
    finally:
        db.execute(sql.SQL("DEALLOCATE {}").format(statement))


def inspect(doc, previous=None):
    normalized = validate(doc)
    result = {
        "workspace": doc["workspace"],
        "database_id": doc["database_id"],
        "sha256": sha256(serialize(normalized, "json").encode()).hexdigest(),
        "passed": [],
        "failed": [],
    }
    previous_shapes = {}
    if previous is not None:
        require(
            previous["workspace"] == doc["workspace"] and previous["database_id"] == doc["database_id"],
            "scope_changed",
        )
        require(not previous["failed"], "broken_baseline")
        previous_shapes = {row["card"]: row["shape"] for row in previous["passed"]}
        for lost in sorted(previous_shapes.keys() - {item["id"] for item in normalized["cards"]}):
            result["failed"].append({"card": lost, "reason": "card_removed"})
    with connect() as db:
        catalog(db, normalized["tables"])
        for card in normalized["cards"]:
            try:
                method, shape = check_card(db, card, normalized["tables"])
                require(previous_shapes.get(card["id"], shape) == shape, "output_contract_changed")
            except Invalid as exc:
                reason = str(exc)
            except psycopg.DataError:
                # A type change can invalidate a saved filter during binding or planning.
                # Report the card and keep checking, without logging its literal.
                reason = "invalid_value"
            except psycopg.ProgrammingError as exc:
                reason = {
                    "42703": "missing_column",
                    "42P01": "missing_table",
                    "42702": "ambiguous_column",
                    "42883": "invalid_function_or_type",
                    "42804": "type_mismatch",
                }.get(exc.sqlstate, "invalid_query")
            else:
                result["passed"].append({"card": card["id"], "method": method, "shape": shape})
                continue
            result["failed"].append({"card": card["id"], "reason": reason})
    return result


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def inventory(revision):
    docs = {}
    listing = git("ls-tree", "-rz", revision, "--", "bi/")
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        mode, kind, blob = meta.split()
        require(kind == b"blob" and mode == b"100644", "regular_file_required")
        name = raw_path.decode("ascii")
        require(re.fullmatch(r"bi/[a-z][a-z0-9_]{0,62}\.(?:json|ya?ml)", name), "invalid_workspace_path")
        path = Path(name)
        require(len(docs) < 50 and path.stem not in docs, "duplicate_or_excess_workspaces")
        require(int(git("cat-file", "-s", blob.decode())) <= 1024 * 1024, "invalid_document_size")
        doc = validate(read(git("cat-file", "blob", blob.decode()), path.suffix))
        require(doc["workspace"] == path.stem, "workspace_mismatch")
        docs[path.stem] = doc
    return docs


def revision(ref):
    value = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    require(re.fullmatch("[0-9a-f]{40}", value), "invalid_revision")
    return value


def compare(base):
    """Use committed objects on both sides, including deletions and renamed manifests."""
    before, after = revision(base), revision("HEAD")
    old, new = inventory(before), inventory(after)
    require(new, "empty_inventory")
    require(old.keys() <= new.keys(), "workspace_removed")
    return {
        "event": "com.strataiq.r37.bi_schema_gate.v1",
        "base": before,
        "revision": after,
        "workspaces": [
            inspect(doc, inspect(old[name]) if name in old else None) for name, doc in sorted(new.items())
        ],
    }


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="mode", required=True)
    for mode in ("export", "format", "check"):
        command = commands.add_parser(mode)
        command.add_argument("document", type=Path)
        if mode == "export":
            command.add_argument("cards", type=Path)
        if mode != "check":
            command.add_argument("--format", choices=("json", "yaml"), default="json")
    commands.add_parser("ci").add_argument("--base", required=True)
    args = cli.parse_args(argv)
    try:
        if args.mode == "ci":
            event = compare(args.base)
        else:
            doc = load(args.document)
            if args.mode != "check":
                if args.mode == "export":
                    doc = export(doc, load(args.cards))
                print(serialize(doc, args.format), end="")
                return 0
            event = {"workspaces": [inspect(doc)]}
    except Invalid as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except (OSError, psycopg.Error, UnicodeError, subprocess.CalledProcessError) as exc:
        print(
            json.dumps({"error": "verification_unavailable", "kind": type(exc).__name__}), file=sys.stderr
        )
        return 2
    print(json.dumps(event, sort_keys=True))
    return int(any(doc["failed"] for doc in event["workspaces"]))


if __name__ == "__main__":
    sys.exit(main())
