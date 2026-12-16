import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import scripts.full_v1_inventory as inventory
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


@unittest.skipUnless(shutil.which("git"), "Git is required for the tracked-source fixture")
class RepositoryInventoryGateTest(unittest.TestCase):
    """Run the actual CLI against isolated Git fixtures, without installing packages."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="inventory-gate-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "docs/architecture/oss-inventory"
        self.data.mkdir(parents=True)
        (self.root / "db").mkdir()
        (self.root / "services").mkdir()
        (self.root / "scripts").mkdir()
        self.command = [sys.executable, str(self.root / "scripts/full_v1_inventory.py")]
        shutil.copyfile(inventory.__file__, self.command[1])

        # Synthetic metadata only. The imported package is never loaded.
        (self.root / "db/requirements.txt").write_text("jsonschema==4.23.0\n", encoding="utf-8")
        (self.data / "environment.lock").write_text("jsonschema==4.23.0\n", encoding="utf-8")
        self.bom = {"components": [{
            "name": "jsonschema", "version": "4.23.0",
            "licenses": [{"license": {"name": "synthetic-fixture-only"}}],
        }]}
        self.write_bom()
        self.source = self.root / "services/example.py"
        self.source.write_text("from jsonschema import validate\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "add", "--all"], cwd=self.root, check=True, capture_output=True)

    def write_bom(self):
        (self.data / "python.cdx.json").write_text(json.dumps(self.bom), encoding="utf-8")

    def run_inventory(self):
        return subprocess.run(self.command, cwd=self.root, capture_output=True, text=True)

    def test_consistent_tracked_repository_passes(self):
        result = self.run_inventory()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("jsonschema services/example.py", result.stdout)

    def test_new_import_in_tracked_product_source_is_rejected(self):
        self.source.write_text("import jsonschema\nimport unlisted_fixture_package\n", encoding="utf-8")
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unlisted_fixture_package", result.stderr)

    def test_direct_requirement_version_drift_is_rejected(self):
        (self.root / "db/requirements.txt").write_text("jsonschema==4.24.0\n", encoding="utf-8")
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("直接依賴、快照版本或 SBOM 不一致", result.stderr)

    def test_lock_or_sbom_version_drift_is_rejected(self):
        for changed_file in ("environment.lock", "python.cdx.json"):
            with self.subTest(changed_file=changed_file):
                (self.data / "environment.lock").write_text("jsonschema==4.23.0\n", encoding="utf-8")
                self.bom["components"][0]["version"] = "4.23.0"
                self.write_bom()
                if changed_file == "environment.lock":
                    (self.data / changed_file).write_text("jsonschema==4.24.0\n", encoding="utf-8")
                else:
                    self.bom["components"][0]["version"] = "4.24.0"
                    self.write_bom()
                result = self.run_inventory()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("直接依賴、快照版本或 SBOM 不一致", result.stderr)
