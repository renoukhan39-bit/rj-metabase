"""Plan, publish and query a Git-managed metric through the RJ Metabase APIs."""

import fcntl
import hashlib
import http.client
import json
import math
import os
from urllib.parse import urlsplit
from uuid import uuid4

from .compiler import MetricError, compile_metric, identifier


class Endpoint:
    """Only operator-configured origins. No redirects or response bodies in errors."""

    def __init__(self, url, headers):
        origin = urlsplit(url)
        local = origin.scheme == "http" and origin.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not origin.hostname
            or origin.username is not None
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
            or (not local and origin.scheme != "https")
        ):
            raise MetricError("Provide an HTTPS origin or a loopback HTTP origin")
        self.origin = origin.geturl().rstrip("/")
        self.connect = http.client.HTTPConnection if local else http.client.HTTPSConnection
        self.host = origin.netloc
        self.headers = {"Content-Type": "application/json", **headers}

    def call(self, method, path, data=None):
        client = self.connect(self.host, timeout=30)
        try:
            client.request(method, path, None if data is None else json.dumps(data), self.headers)
            response = client.getresponse()
            if response.status not in (200, 201, 202):
                raise MetricError(f"{method} {path} failed (HTTP {response.status})")
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise MetricError("Oversized response")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise MetricError("Expected a JSON object")
            return result
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeError) as exc:
            raise MetricError(f"{method} {path} unavailable or malformed") from exc
        finally:
            client.close()


def digest(value):
    # Metabase assigns fresh clause UUIDs. They are not part of simple metric semantics.
    def canonical(obj):
        if isinstance(obj, list):
            return [canonical(item) for item in obj]
        if isinstance(obj, dict):
            return {k: canonical(v) for k, v in obj.items() if k != "lib/uuid"}
        return obj

    return hashlib.sha256(json.dumps(canonical(value), sort_keys=True).encode()).hexdigest()


def revision(key, card):
    return digest([key, card["name"], card["collection_id"], card["dataset_query"]])


def scalar(result):
    data = result.get("data")
    rows = data.get("rows") if isinstance(data, dict) else None
    if (
        result.get("status") != "completed"
        or type(result.get("row_count")) is not int
        or result["row_count"] != 1
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], list)
        or len(rows[0]) != 1
    ):
        raise MetricError("Expected one completed scalar result")
    value = rows[0][0]
    if value is None or type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    raise MetricError("Expected a numeric result or null")


class Publisher:
    def __init__(self, mb, scope, r22=None):
        self.mb = mb
        self.scope = scope
        self.r22 = r22

    def authorize(self, name, permission):
        key = f"{self.scope.workspace}/{identifier(name)}"
        if self.r22:
            user = self.mb.call("GET", "/api/user/current")["id"]
            if type(user) is not int or user < 1:
                raise MetricError("Expected a Metabase user")
            decision = self.r22.call(
                "POST",
                "/v1/permissions/check",
                {
                    "consistency": {"fullyConsistent": True},
                    "resource": {"objectType": "metric", "objectId": key},
                    "permission": permission,
                    "subject": {
                        "object": {"objectType": "user", "objectId": f"{self.scope.workspace}/{user}"}
                    },
                },
            )
            if decision.get("permissionship") != "PERMISSIONSHIP_HAS_PERMISSION":
                raise MetricError("Metric permission denied")
        return key

    def current(self, key):
        # POST /card assigns its own ID. Recover it even after a lost create response.
        prefix = f"RJ metric v1 {key} "
        found = []
        offset = 0
        while True:
            page = self.mb.call(
                "GET",
                f"/api/collection/{self.scope.collection}/items?models=metric&limit=100&offset={offset}",
            )
            if (
                page["offset"] != offset
                or type(page["total"]) is not int
                or not isinstance(page["data"], list)
            ):
                raise MetricError("Invalid collection page")
            for item in page["data"]:
                if (item.get("description") or "").startswith(prefix):
                    found.append(item["id"])
            offset += len(page["data"])
            if offset == page["total"]:
                break
            if not page["data"] or offset > page["total"]:
                raise MetricError("Incomplete collection listing")
        if not found:
            return None
        if len(found) != 1 or type(found[0]) is not int or found[0] < 1:
            raise MetricError("Ambiguous managed metric")
        card = self.mb.call("GET", f"/api/card/{found[0]}")
        query = card["dataset_query"]
        if (
            card["id"] != found[0]
            or card["type"] != "metric"
            or card["archived"]
            or card["collection_id"] != self.scope.collection
            or query["database"] != self.scope.database
            or len(query["stages"]) != 1
            or query["stages"][0]["source-table"] != self.scope.table
            or card["description"] != prefix + revision(key, card)
        ):
            raise MetricError("Managed metric changed outside this deployment or belongs to another source")
        return card

    def query(self, name):
        key = self.authorize(name, "view")
        card = self.current(key)
        if not card:
            raise MetricError("No published metric in this workspace")
        response = self.mb.call(
            "POST",
            "/api/metric/dataset",
            {
                "definition": {"expression": ["metric", {"lib/uuid": str(uuid4())}, card["id"]]},
            },
        )
        return {"metric": key, "card_id": card["id"], "value": scalar(response)}

    def plan(self, metric):
        return self._publish(metric, None, None)

    def apply(self, metric, approval, state):
        """Serialize cooperating writers on a shared private directory."""
        if not approval:
            raise MetricError("Approval required")
        fd = os.open(state, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return self._publish(metric, approval, state)
        finally:
            os.close(fd)

    def _publish(self, metric, approval, state):
        key = self.authorize(metric.name, "publish")
        if self.mb.call("GET", f"/api/collection/{self.scope.collection}").get("can_write") is not True:
            raise MetricError("Metric collection write permission required")
        table = self.mb.call("GET", f"/api/table/{self.scope.table}/query_metadata")
        candidate = compile_metric(metric, self.scope, table)
        target = revision(key, candidate)
        candidate["description"] = f"RJ metric v1 {key} {target}"
        value = scalar(self.mb.call("POST", "/api/dataset", candidate["dataset_query"]))
        old = self.current(key)
        previous = [old["id"], old["description"]] if old else None
        token = digest([self.mb.origin, previous, target])
        result = {"metric": key, "revision": target, "value": value, "card_id": old and old["id"]}
        if state is not None:
            pin = state / digest([self.mb.origin, self.scope.collection, key])
            if pin.exists() and (not old or pin.read_text() != old["description"]):
                raise MetricError(
                    "Last write unconfirmed or metric missing. Reconcile the collection and state file "
                    + pin.name
                )
        if old and old["description"] == candidate["description"]:
            return {**result, "action": "unchanged"}
        action = "update" if old else "create"
        if approval is None:
            return {**result, "action": action, "approve": token}
        if token != approval:
            raise MetricError("Plan changed or not approved. Review a fresh plan")
        # Pin the expected server state *before* the request. If the connection
        # fails, only a confirmed commit can be retried without reconciliation.
        with pin.open("w") as handle:
            handle.write(candidate["description"])
            handle.flush()
            os.fsync(handle.fileno())
        if old:
            # Preserve any independently configured display/visualization settings.
            changes = {k: candidate[k] for k in ("name", "description", "dataset_query")}
            written = self.mb.call("PUT", f"/api/card/{old['id']}", changes)
        else:
            written = self.mb.call("POST", "/api/card", candidate)
        saved = self.current(key)
        if (
            not saved
            or saved["id"] != written["id"]
            or (old and saved["id"] != old["id"])
            or saved["description"] != candidate["description"]
        ):
            raise MetricError(
                "Could not verify the published revision. Check the collection before retrying"
            )
        return {**result, "card_id": saved["id"], "action": action}
