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


def string_field(spec, schema, label):
    """Follow local Malli references only. Never fetch external schemas."""
    seen = set()
    components = spec.get("components", {}).get("schemas", {})
    while isinstance(schema, dict) and "$ref" in schema:
        ref = schema["$ref"]
        prefix = "#/components/schemas/"
        if (
            not isinstance(ref, str)
            or not ref.startswith(prefix)
            or not ref[len(prefix) :]
            or "/" in ref[len(prefix) :]
            or ref in seen
            or set(schema) - {"$ref", "title", "description"}
        ):
            raise ValueError(f"Invalid or circular schema reference for {label}")
        seen.add(ref)
        schema = components.get(ref[len(prefix) :].replace("~1", "/").replace("~0", "~"))
    if not isinstance(schema, dict) or schema.get("type") != "string" or schema.get("nullable"):
        raise ValueError(f"Missing or non-string schema for {label}")
    return bool(seen)


def verify_contract(spec):
    referenced = []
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
                if set(schema.get("required", [])) != fields:
                    raise ValueError(f"Required JSON fields changed for {label}")
                for field in sorted(fields):
                    field_label = f"{label} {field}"
                    if string_field(spec, schema["properties"].get(field), field_label):
                        referenced.append(field_label)
    return referenced


def verify_dashboard(value, name, dashboard_id=None):
    if not isinstance(value, dict) or type(value.get("id")) is not int or value["id"] <= 0:
        raise ValueError("Expected an assigned dashboard ID")
    if value.get("name") != name or (dashboard_id is not None and value["id"] != dashboard_id):
        raise ValueError("Dashboard readback does not match the write")
