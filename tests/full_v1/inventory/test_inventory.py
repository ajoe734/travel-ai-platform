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
        tracked = inventory.tracked_modules([Path("connectors/base.py")])
        self.assertEqual(external_imports(source, Path("services/example.py"), tracked),
                         {"psycopg", "jsonschema"})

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

    def test_production_cannot_import_tests_package_while_tests_can(self):
        tracked = inventory.tracked_modules([
            Path("services/authorization/repository.py"),
            Path("tests/full_v1/authorization/memory.py"),
        ])
        explicit = "from tests.full_v1.authorization.memory import InMemoryAuthorizationRepository\n"
        implicit = "from full_v1.authorization.memory import InMemoryAuthorizationRepository\n"
        self.assertEqual(
            external_imports(explicit, Path("services/authorization/repository.py"), tracked),
            {"tests"},
        )
        self.assertEqual(
            external_imports(implicit, Path("services/authorization/repository.py"), tracked),
            {"full_v1"},
        )
        self.assertEqual(
            external_imports(explicit, Path("tests/authorization_service_test.py"), tracked),
            set(),
        )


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

    def track(self, path, content=""):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", "--", path], cwd=self.root, check=True)

    def test_tracked_sibling_and_repository_namespace(self):
        self.track("tests/ui/accessibility_assertions.py")
        self.track("specs/full_v1/shared/validation.py")
        self.track("tests/ui/test_page.py", "import accessibility_assertions as checks\n"
                   "from specs.full_v1.shared.validation import validate\n")
        result = self.run_inventory()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_other_directory_and_untracked_sibling_do_not_hide_imports(self):
        self.track("tests/ui/helper.py")
        (self.source.parent / "untracked.py").touch()
        self.source.write_text("import helper, untracked\n")
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("['helper', 'untracked']", result.stderr)

    def test_unknown_submodule_in_repository_namespace_is_rejected(self):
        self.track("specs/full_v1/shared/validation.py")
        self.source.write_text("import specs.vendor, services.missing\n")
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("['services', 'specs']", result.stderr)

    def test_no_implicit_test_directory_in_production_imports(self):
        implicit = "from full_v1.authorization.memory import InMemoryAuthorizationRepository\n"
        explicit = "from tests.full_v1.authorization.memory import InMemoryAuthorizationRepository\n"
        self.track("services/authorization/repository.py", implicit)
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("full_v1", result.stderr)
        self.track("tests/full_v1/authorization/memory.py")
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("full_v1", result.stderr)
        self.track("services/authorization/repository.py", explicit)
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tests", result.stderr)
        self.track("services/authorization/repository.py", "")
        self.track("tests/use_memory.py", explicit)
        result = self.run_inventory()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.source.write_text(implicit)
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("full_v1", result.stderr)
        self.source.write_text(explicit)
        result = self.run_inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tests", result.stderr)

    def test_measurement_sdk_is_scoped_to_its_importer_and_pin(self):
        importer = "scripts/evidence_judge_measurement.py"
        pin = "tests/fixtures/ragflow_live/judge-model.json"
        package = {"name": "openai", "version": "1.2.3", "license": "synthetic", "sha256": "a" * 64}
        source = "def build():\n    from openai import OpenAI\n"

        def track_pin(*packages):
            self.track(pin, json.dumps({"sdk": {"packages": list(packages)}}))

        self.track(importer, source)
        self.assertIn("['openai']", self.run_inventory().stderr)
        track_pin(package, {**package, "name": "httpx2"})
        result = self.run_inventory()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"openai {importer}", result.stdout)

        invalid = [[], [package, package]]
        invalid += [[{**package, **change}] for change in (
            {"name": "other"}, {"version": ">=1.2"}, {"version": ""}, {"sha256": "a" * 63}, {"license": ""})]
        dependency = {**package, "name": "httpx2"}
        invalid += [[package, {key: value for key, value in dependency.items() if key != missing}]
                    for missing in ("version", "sha256", "license")]
        for packages in invalid:
            with self.subTest(packages=packages):
                track_pin(*packages)
                result = self.run_inventory()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("['openai']", result.stderr)

        track_pin(package)
        self.track(importer, source + "    import httpx2\n")
        self.assertIn("['httpx2']", self.run_inventory().stderr)
        self.track(importer, source)
        for other in ("services/other.py", "scripts/other.py", "tests/evidence_judge_measurement.py"):
            with self.subTest(other=other):
                self.track(other, source)
                result = self.run_inventory()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("['openai']", result.stderr)
                self.track(other)
