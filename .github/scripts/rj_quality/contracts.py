"""Contract used by the production role, dashboard, question and alert journeys."""

# These operations are consumed by the browser and the deployed service clients.
OPERATIONS = {
    "/api/session": ("post",),
    "/api/user/current": ("get",),
    "/api/dashboard": ("post",),
    "/api/dashboard/{id}": ("get", "put"),
    "/api/card/{card-id}/query": ("post",),
    "/api/notification": ("get", "post"),
}
REQUIRED_STRINGS = {"/api/session": {"username", "password"}, "/api/dashboard": {"name"}}


def verify_contract(spec):
    if not spec.get("openapi", "").startswith("3.") or not spec.get("paths"):
        raise ValueError("Expected an OpenAPI 3 document containing operations")
    for path, methods in OPERATIONS.items():
        for method in methods:
            op = spec["paths"].get(path, {}).get(method, {})
            label = f"{method.upper()} {path}"
            if not op.get("operationId") or not {"2XX", "4XX", "5XX"} <= op.get("responses", {}).keys():
                raise ValueError(f"Missing operation or response classes for {label}")
            required = {(p["in"], p["name"]) for p in op.get("parameters", []) if p.get("required")}
            expected = {("path", part[1:-1]) for part in path.split("/") if part.startswith("{")}
            if required != expected:
                raise ValueError(f"Required parameters changed for {label}")
            if path in REQUIRED_STRINGS:
                fields = REQUIRED_STRINGS[path]
                schema = op["requestBody"]["content"]["application/json"]["schema"]
                if set(schema.get("required", [])) != fields or any(
                    schema["properties"].get(field, {}).get("type") != "string" for field in fields
                ):
                    raise ValueError(f"Required JSON fields changed for {label}")


def verify_dashboard(value, name, dashboard_id=None):
    if not isinstance(value, dict) or type(value.get("id")) is not int or value["id"] <= 0:
        raise ValueError("Expected an assigned dashboard ID")
    if value.get("name") != name or (dashboard_id is not None and value["id"] != dashboard_id):
        raise ValueError("Dashboard readback does not match the write")
