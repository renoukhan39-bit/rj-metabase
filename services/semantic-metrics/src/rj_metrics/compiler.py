"""Compile one reviewed simple metric to a native RJ Metabase metric card."""

from dataclasses import dataclass
import re
from uuid import uuid4

AGGREGATIONS = {
    "sum": "sum",
    "average": "avg",
    "min": "min",
    "max": "max",
    "count": "count",
    "count_distinct": "distinct",
}
NUMBERS = {"type/Integer", "type/BigInteger", "type/Float", "type/Decimal", "type/Number"}


class MetricError(ValueError):
    """Safe to display to the operator."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value):
        raise MetricError("Expected a lower-case identifier of up to 63 characters")
    return value


@dataclass(frozen=True)
class Scope:
    workspace: str
    database: int
    table: int
    collection: int

    def __post_init__(self):
        identifier(self.workspace)
        for value in (self.database, self.table, self.collection):
            if type(value) is not int or value < 1:
                raise MetricError("Database, table and collection IDs must be positive integers")


@dataclass(frozen=True)
class Metric:
    name: str
    label: str
    table: str
    agg: str
    column: str | None
    filters: dict


def _clause(op, *args):
    return [op, {"lib/uuid": str(uuid4())}, *args]


def compile_metric(metric, scope, table):
    """Bind exact warehouse fields and let the installed Clojure driver generate dialect SQL."""
    if (table["id"], table["db_id"], table["name"]) != (scope.table, scope.database, metric.table):
        raise MetricError("Source table does not match the workspace binding")

    def field(name, types=None):
        matches = [f for f in table["fields"] if f["name"] == name]
        if len(matches) != 1:
            raise MetricError(f"Missing or ambiguous field {name}")
        f = matches[0]
        if (
            f.get("visibility_type") != "normal"
            or f.get("active") is not True
            or f.get("table_id") != scope.table
            or type(f["id"]) is not int
            or f["id"] < 1
            or (types and f["base_type"] not in types)
        ):
            raise MetricError(f"Incompatible or unavailable field {name}")
        return _clause("field", f["id"])

    agg = _clause(AGGREGATIONS[metric.agg])
    if metric.column:
        types = None if metric.agg in {"count", "count_distinct"} else NUMBERS
        agg.append(field(metric.column, types))
    stage = {
        "lib/type": "mbql.stage/mbql",
        "source-table": scope.table,
        "aggregation": [agg],
        "filters": [
            _clause("=", field(k, {"type/Text"}), v)
            for k, v in [("tenant_id", scope.workspace), *sorted(metric.filters.items())]
        ],
    }
    return {
        "name": metric.label,
        "type": "metric",
        "display": "scalar",
        "visualization_settings": {},
        "collection_id": scope.collection,
        "dataset_query": {"database": scope.database, "lib/type": "mbql/query", "stages": [stage]},
    }
