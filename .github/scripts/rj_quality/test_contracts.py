"""Exercise the stored API spec and break the consumer contract one field at a time."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from smoke import diagnostic, request

from contracts import OPERATIONS, verify_contract, verify_dashboard


class ContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = json.loads(Path("resources/openapi/openapi.json").read_text())
        verify_contract(spec)
        cls.sample = {"openapi": spec["openapi"], "paths": {key: spec["paths"][key] for key in OPERATIONS}}

    def test_dropping_a_method_or_a_failure_class_breaks_the_contract(self):
        for path, methods in OPERATIONS.items():
            for method in methods:
                for key in ("operationId", "responses"):
                    spec = deepcopy(self.sample)
                    del spec["paths"][path][method][key]
                    with self.subTest(path=path, method=method, key=key), self.assertRaises(ValueError):
                        verify_contract(spec)

    def test_old_clients_need_the_same_fields_and_path_parameters(self):
        for change in ("omit", "change", "add", "optional-id"):
            spec = deepcopy(self.sample)
            login = spec["paths"]["/api/session"]["post"]["requestBody"]["content"]["application/json"][
                "schema"
            ]
            if change == "omit":
                login["required"].remove("password")
            elif change == "change":
                login["properties"]["password"]["type"] = "integer"
            elif change == "add":
                login["required"].append("workspace")
            else:
                params = spec["paths"]["/api/dashboard/{id}"]["put"]["parameters"]
                next(p for p in params if p["name"] == "id")["required"] = False
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_contract(spec)

    def test_dashboard_name_can_be_a_registered_malli_string(self):
        spec = deepcopy(self.sample)
        body = spec["paths"]["/api/dashboard"]["post"]["requestBody"]["content"]["application/json"][
            "schema"
        ]
        name = body["properties"]["name"]
        body["properties"]["name"] = {"$ref": "#/components/schemas/dashboard.name"}
        spec["components"] = {
            "schemas": {
                "dashboard.name": {"$ref": "#/components/schemas/nonblank"},
                "nonblank": name,
            }
        }
        self.assertIn("POST /api/dashboard name", verify_contract(spec))
        body["required"] = []
        with self.assertRaisesRegex(ValueError, "Required JSON fields"):
            verify_contract(spec)

    def test_bad_or_external_type_references_must_not_count_as_strings(self):
        for target in (
            {"type": "integer"},
            {"type": ["string", "null"]},
            {},
            {"$ref": "#/components/schemas/dashboard.name"},
            {"$ref": "#/components/schemas/not-found"},
            {"$ref": "https://example.invalid/not-a-schema"},
            {"$ref": "#/components/schemas/nonblank", "type": "boolean"},
        ):
            spec = deepcopy(self.sample)
            body = spec["paths"]["/api/dashboard"]["post"]["requestBody"]["content"]["application/json"][
                "schema"
            ]
            spec["components"] = {
                "schemas": {"nonblank": body["properties"]["name"], "dashboard.name": target}
            }
            body["properties"]["name"] = {"$ref": "#/components/schemas/dashboard.name"}
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(ValueError, "POST /api/dashboard name"),
            ):
                verify_contract(spec)

    def test_reject_wrong_resource_stale_data_and_boolean_ids(self):
        verify_dashboard({"id": 42, "name": "after"}, "after", 42)
        for dashboard in (
            None,
            {},
            {"id": True, "name": "after"},
            {"id": 42, "name": "before"},
            {"id": 43, "name": "after"},
            {"id": "42", "name": "after"},
        ):
            with self.subTest(dashboard=dashboard), self.assertRaises(ValueError):
                verify_dashboard(dashboard, "after", 42)

    def test_smoke_error_reports_only_the_contract_and_status(self):
        try:
            with patch("smoke.urlopen", side_effect=HTTPError("private", 503, "private", {}, None)):
                request("docs/openapi.json", session="private-session")
        except AssertionError as error:
            message = diagnostic(error)
            self.assertIn("docs/openapi.json returned 503, expected 200", message)
            self.assertNotIn("private", message)
        else:
            self.fail("An unavailable specification must fail the smoke check")
        try:
            verify_contract({"openapi": "3.1.0", "paths": {"/unrelated": {}}})
        except ValueError as error:
            self.assertIn("POST /api/session", diagnostic(error))
        else:
            self.fail("An incomplete specification must fail the contract check")
