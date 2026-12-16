"""Read the versioned, simple-metric subset of MetricFlow YAML."""

import yaml

from .compiler import AGGREGATIONS, Metric, MetricError, identifier

MAX_BYTES = 32 * 1024


class _Loader(yaml.BaseLoader):
    """All scalars are strings, including e.g. 'on', 'no' and leading zeros."""

    depth = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        if event.anchor or event.tag:
            raise MetricError("YAML anchors, aliases and tags are unsupported")
        if self.depth >= 12:
            raise MetricError("Definition nested too deeply")
        self.depth += 1
        node = super().compose_node(parent, index)
        self.depth -= 1
        return node

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise MetricError("Duplicate YAML key")
        return result


def _keys(obj, *required, optional=()):
    if not isinstance(obj, dict) or not set(required) <= obj.keys() <= set(required) | set(optional):
        raise MetricError(f"Expected keys {', '.join(required)} and only supported options")
    return obj


def _one(items, key):
    if not isinstance(items, list) or len(items) != 1:
        raise MetricError(f"Expected one entry in {key}")
    return items[0]


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or not value.isprintable():
        raise MetricError("Expected non-blank text of at most 200 printable characters")
    return value


def parse_metric(source):
    """Read a bounded subset of MetricFlow YAML. Never interpret SQL, Jinja or aliases."""
    if len(source.encode()) > MAX_BYTES:
        raise MetricError("Metric definition exceeds 32 KiB")
    try:
        doc = yaml.load(source, Loader=_Loader)
    except (yaml.YAMLError, RecursionError, TypeError) as exc:
        raise MetricError("Invalid YAML") from exc
    _keys(doc, "version", "semantic_models", "metrics")
    if doc["version"] != "1":
        raise MetricError("Expected version 1")
    model = _keys(_one(doc["semantic_models"], "semantic_models"), "name", "measures")
    measure = _keys(_one(model["measures"], "measures"), "name", "agg", optional=("expr",))
    metric = _keys(
        _one(doc["metrics"], "metrics"), "name", "label", "type", "type_params", optional=("filter",)
    )
    params = _keys(metric["type_params"], "measure")
    if metric["type"] != "simple" or params["measure"] != identifier(measure["name"]):
        raise MetricError("A simple metric must reference the declared measure")
    agg = identifier(measure["agg"])
    if agg not in AGGREGATIONS:
        raise MetricError("Unsupported aggregation")
    column = identifier(measure["expr"]) if "expr" in measure else None
    if column is None and agg != "count":
        raise MetricError("This aggregation needs an expr column")
    filters = metric.get("filter", {})
    if not isinstance(filters, dict) or len(filters) > 8 or "tenant_id" in filters:
        raise MetricError("Expected up to eight filters excluding tenant_id")
    return Metric(
        identifier(metric["name"]),
        _text(metric["label"]),
        identifier(model["name"]),
        agg,
        column,
        {identifier(k): _text(v) for k, v in filters.items()},
    )
