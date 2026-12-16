"""Compile an operator-owned plan. Never interpolate client-supplied SQL."""

import json
import re

IDENT = r"[a-z][a-z0-9_]{0,62}"
TYPES = ("string", "int64", "decimal(18,2)", "date", "bool")
LIMITS = {"memory_mb", "spill_mb", "input_rows", "output_rows", "output_mb"}


def require(condition, message="invalid join plan"):
    if not condition:
        raise ValueError(message)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON key")
    return result


def load(path):
    plan = json.loads(path.read_text(), object_pairs_hook=unique)
    compile_query(plan)
    return plan


def quote(name):
    require(isinstance(name, str) and re.fullmatch(IDENT, name), "invalid identifier")
    return f'"{name}"'


def source_query(source, workspace, rows):
    quote(workspace)
    table = ".".join(quote(part) for part in source["table"].split("."))
    columns = ", ".join(map(quote, source["columns"]))
    # The extra row detects overflow even if the join would discard that row.
    return f"""SELECT {columns} FROM {table} WHERE "tenant_id" = '{workspace}' LIMIT {rows + 1}"""


def compile_query(plan):
    require(set(plan) == {"name", "workspace", "sources", "from", "joins", "select", "limits"})
    quote(plan["name"])
    quote(plan["workspace"])
    limits = plan["limits"]
    require(set(limits) == LIMITS)
    for key, value in limits.items():
        minimum = 0 if key == "spill_mb" else 1
        require(type(value) is int and minimum <= value < 2**63 - 1, "invalid limit")
    sources = plan["sources"]
    require(isinstance(sources, dict) and len(sources) >= 2)
    for alias, source in sources.items():
        quote(alias)
        require(source["kind"] in ("postgres", "clickhouse", "parquet"))
        fields = {"kind", "connection", "columns"}
        if source["kind"] != "parquet":
            fields.add("table")
            require(re.fullmatch(rf"{IDENT}\.{IDENT}", source["table"]), "expected schema.table")
        require(set(source) == fields and re.fullmatch(r"[A-Z][A-Z0-9_]*", source["connection"]))
        require(isinstance(source["columns"], dict) and source["columns"])
        for col, dtype in source["columns"].items():
            quote(col)
            require(dtype in TYPES, "unsupported column type")

    def resolve(ref, allowed):
        alias, name = ref.split(".")
        require(alias in allowed and name in sources[alias]["columns"], "unknown column")
        return f"{quote(alias)}.{quote(name)}", sources[alias]["columns"][name]

    joined = {plan["from"]}
    require(joined <= sources.keys())
    relation = quote(plan["from"])
    for join in plan["joins"]:
        require(set(join) == {"kind", "left", "right"} and join["kind"] in ("inner", "left"))
        left, ltype = resolve(join["left"], joined)
        right, rtype = resolve(join["right"], sources.keys() - joined)
        require(ltype == rtype, "join keys must have the same type")
        alias = join["right"].split(".")[0]
        relation += f" {join['kind'].upper()} JOIN {quote(alias)} ON {left} = {right}"
        joined.add(alias)
    require(joined == sources.keys(), "disconnected source")
    require(isinstance(plan["select"], dict) and plan["select"])
    projections = []
    grouped = False
    for label, expr in plan["select"].items():
        if expr == "count(*)":
            grouped = True
        elif match := re.fullmatch(r"sum\(([^()]+)\)", expr):
            name, dtype = resolve(match[1], joined)
            require(dtype in ("int64", "decimal(18,2)"), "expected numeric column")
            expr = f"sum({name})"
            grouped = True
        else:
            expr, _ = resolve(expr, joined)
        projections.append(f"{expr} AS {quote(label)}")
    group = " GROUP BY ALL" if grouped else ""
    return f"SELECT {', '.join(projections)} FROM {relation}{group} LIMIT {limits['output_rows'] + 1}"
