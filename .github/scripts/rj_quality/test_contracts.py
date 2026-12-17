"""Exercise the stored API spec and break the consumer contract one field at a time."""

from copy import deepcopy
import json
from pathlib import Path
import unittest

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
