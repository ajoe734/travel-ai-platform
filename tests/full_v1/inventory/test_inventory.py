import unittest

from scripts.full_v1_inventory import external_imports, pins, verify


class InventoryTest(unittest.TestCase):
    def test_imports_include_nested_and_alias_but_ignore_relative_and_stdlib(self):
        source = """
import os, psycopg as pg
from . import local
from connectors.base import Connector
def check():
    from jsonschema.validators import validate
"""
        self.assertEqual(external_imports(source), {"psycopg", "jsonschema"})

    def test_binary_extra_must_be_installed_at_requested_version(self):
        required = pins("psycopg[binary]==3.2.3 # CI")
        locked = pins("psycopg==3.2.3\npsycopg-binary==3.2.2")
        bom = {"components": [
            {"name": name, "version": version, "licenses": [{"license": {"name": "example"}}]}
            for name, version in locked.items()
        ]}
        with self.assertRaises(ValueError):
            verify(required, locked, bom)
        locked["psycopg-binary"] = "3.2.3"
        with self.assertRaises(ValueError):
            verify(required, locked, bom)
        bom["components"][1]["version"] = "3.2.3"
        verify(required, locked, bom)
        del bom["components"][0]["licenses"]
        with self.assertRaises(ValueError):
            verify(required, locked, bom)

    def test_unresolved_range_is_not_a_snapshot(self):
        with self.assertRaises(ValueError):
            pins("new-package>=1")
