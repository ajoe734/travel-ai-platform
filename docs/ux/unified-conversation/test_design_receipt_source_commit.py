#!/usr/bin/env python3
"""Regression tests for strict per-layer source_commit SHA validation (FV1-INTERACTION-DESIGN-DEV-6).

Reproduces the pre-fix bug where `_is_valid_sha` used `re.match` against
`^[0-9a-f]{40}$`, so a value with a single trailing LF (e.g. `"<sha>\n"`) was
wrongly accepted because `$` matches just before a trailing newline. Confirms
the fix (`re.fullmatch`) rejects a trailing-LF SHA at the root `source_commit`,
every `deliverables[i].source_commit`, and every
`requirements.ui[i].source_commit` / `requirements.journeys[i].source_commit`,
individually and simultaneously, while a fully legitimate synthetic receipt
still passes and other already-rejected malformed SHA shapes (wrong length,
case mismatch, surrounding whitespace, mixed case) and honest pending receipts
keep their prior judgment.

Uses Python standard library only. Reuses `_make_complete_synthetic_receipt`
and related fixtures from `test_validate_design_receipt.py` so the synthetic
sample stays identical to the one the DEV-3/DEV-4 suite already exercises.
All temporary files are created strictly inside temporary directories and
never written to the repository.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any
import unittest


MODULE_PATH = Path(__file__).resolve().with_name("validate_design_receipt.py")
DEV3_TEST_PATH = Path(__file__).resolve().with_name("test_validate_design_receipt.py")

_VDR_SPEC = importlib.util.spec_from_file_location("validate_design_receipt", MODULE_PATH)
assert _VDR_SPEC is not None and _VDR_SPEC.loader is not None
vdr = importlib.util.module_from_spec(_VDR_SPEC)
sys.modules[_VDR_SPEC.name] = vdr
_VDR_SPEC.loader.exec_module(vdr)

_DEV3_SPEC = importlib.util.spec_from_file_location("test_validate_design_receipt", DEV3_TEST_PATH)
assert _DEV3_SPEC is not None and _DEV3_SPEC.loader is not None
dev3 = importlib.util.module_from_spec(_DEV3_SPEC)
sys.modules[_DEV3_SPEC.name] = dev3
_DEV3_SPEC.loader.exec_module(dev3)

SHA_A = dev3.SHA_A
SHA_B = dev3.SHA_B


def _error_codes(report: dict[str, Any]) -> set[str]:
    return {err["code"] for err in report["errors"]}


def _errors_at(report: dict[str, Any], location: str) -> list[dict[str, Any]]:
    return [err for err in report["errors"] if err["location"] == location]


def _run_cli(receipt: dict[str, Any], root: Path, *, filename: str, json_output: bool) -> subprocess.CompletedProcess[str]:
    receipt_path = root / filename
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
    cmd = [sys.executable, str(MODULE_PATH), str(receipt_path), "--repo-root", str(root)]
    if json_output:
        cmd.append("--json")
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


class TestDesignReceiptSourceCommit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.baseline = vdr.load_baseline()

    # 1. Baseline safety net: the legitimate synthetic receipt is unaffected.
    def test_valid_complete_receipt_still_valid_and_not_externally_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            self.assertEqual(report["status"], "VALID_COMPLETE")
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["errors"], [])
            self.assertFalse(report["acceptance_boundaries"]["network_access_performed"])
            self.assertFalse(report["acceptance_boundaries"]["external_links_reachability_verified"])
            self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
            self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])
            self.assertTrue(report["acceptance_boundaries"]["real_device_and_design_review_required"])

    # 2. Root-layer source_commit trailing LF.
    def test_root_source_commit_trailing_newline_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
            receipt["source_commit"] = SHA_A + "\n"
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            self.assertIn("INVALID_SOURCE_COMMIT", _error_codes(report))
            matching = _errors_at(report, "source_commit")
            self.assertTrue(matching, report["errors"])
            self.assertEqual(matching[0]["code"], "INVALID_SOURCE_COMMIT")
            self.assertEqual(matching[0]["details"]["value"], SHA_A + "\n")

    # 3. Deliverable-layer source_commit trailing LF, one deliverable at a time.
    def test_each_deliverable_source_commit_trailing_newline_rejected_individually(self) -> None:
        with tempfile.TemporaryDirectory() as probe_tmp:
            deliverable_count = len(
                dev3._make_complete_synthetic_receipt(self.baseline, Path(probe_tmp))["deliverables"]
            )
        self.assertGreaterEqual(deliverable_count, 1)

        for idx in range(deliverable_count):
            with self.subTest(deliverable_index=idx):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
                    receipt["deliverables"][idx]["source_commit"] = SHA_A + "\n"
                    report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

                    self.assertEqual(report["status"], "REJECTED")
                    self.assertEqual(report["exit_code"], 1)
                    loc = f"deliverables[{idx}].source_commit"
                    matching = _errors_at(report, loc)
                    self.assertTrue(matching, f"Expected error at {loc}, got {report['errors']}")
                    self.assertEqual(matching[0]["code"], "INVALID_SOURCE_COMMIT")
                    # Every other deliverable/root source_commit stays legitimate -> no spillover.
                    other_locs = {f"deliverables[{j}].source_commit" for j in range(deliverable_count) if j != idx}
                    for other_loc in other_locs:
                        self.assertEqual(_errors_at(report, other_loc), [])
                    self.assertEqual(_errors_at(report, "source_commit"), [])

    # 4. Requirement-layer (ui & journeys) optional source_commit trailing LF.
    def test_requirement_item_source_commit_trailing_newline_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
            receipt["requirements"]["ui"][0]["source_commit"] = SHA_A + "\n"
            receipt["requirements"]["journeys"][0]["source_commit"] = SHA_A + "\n"
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            for loc in ("requirements.ui[0].source_commit", "requirements.journeys[0].source_commit"):
                matching = _errors_at(report, loc)
                self.assertTrue(matching, f"Expected error at {loc}, got {report['errors']}")
                self.assertEqual(matching[0]["code"], "INVALID_SOURCE_COMMIT")
            # Items without an explicit source_commit remain unaffected.
            self.assertEqual(_errors_at(report, "requirements.ui[1].source_commit"), [])
            self.assertEqual(_errors_at(report, "requirements.journeys[1].source_commit"), [])

    # 5. All layers simultaneously.
    def test_all_layers_trailing_newline_simultaneously_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
            receipt["source_commit"] = SHA_A + "\n"
            for deliverable in receipt["deliverables"]:
                deliverable["source_commit"] = SHA_A + "\n"
            receipt["requirements"]["ui"][0]["source_commit"] = SHA_A + "\n"
            receipt["requirements"]["journeys"][0]["source_commit"] = SHA_A + "\n"
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            expected_locs = {"source_commit"}
            expected_locs.update(f"deliverables[{i}].source_commit" for i in range(len(receipt["deliverables"])))
            expected_locs.add("requirements.ui[0].source_commit")
            expected_locs.add("requirements.journeys[0].source_commit")
            for loc in expected_locs:
                matching = _errors_at(report, loc)
                self.assertTrue(matching, f"Expected error at {loc}, got {report['errors']}")
                self.assertEqual(matching[0]["code"], "INVALID_SOURCE_COMMIT")
            self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
            self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])

    # 6. Other malformed SHA shapes stay rejected; legitimate pending stays legitimate.
    def test_other_malformed_sha_shapes_still_rejected(self) -> None:
        malformed = {
            "too_short": SHA_A[:-1],
            "too_long": SHA_A + "a",
            "uppercase": SHA_A.upper(),
            "leading_space": " " + SHA_A,
            "trailing_space": SHA_A + " ",
            "mixed_case": SHA_A[:20] + SHA_A[20:].upper(),
            "double_trailing_newline": SHA_A + "\n\n",
            "crlf": SHA_A + "\r\n",
        }
        for case_name, bad_sha in malformed.items():
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
                    receipt["source_commit"] = bad_sha
                    report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

                    self.assertEqual(report["status"], "REJECTED", case_name)
                    self.assertIn("INVALID_SOURCE_COMMIT", _error_codes(report), case_name)

    def test_honest_pending_receipt_without_source_commit_keeps_prior_judgment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for minimal in (True, False):
                with self.subTest(minimal=minimal):
                    receipt = dev3._make_honest_pending_receipt(self.baseline, minimal=minimal)
                    report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                    self.assertEqual(report["status"], "PENDING")
                    self.assertEqual(report["exit_code"], 2)
                    self.assertEqual(_error_codes(report) & {"INVALID_SOURCE_COMMIT"}, set())

    def test_valid_sha_still_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
            receipt["source_commit"] = SHA_B
            for deliverable in receipt["deliverables"]:
                deliverable["source_commit"] = SHA_B
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "VALID_COMPLETE")
            self.assertEqual(_error_codes(report) & {"INVALID_SOURCE_COMMIT"}, set())

    # 7. Formal CLI parity with the direct validate_receipt entry point.
    def test_cli_and_direct_entry_agree_on_trailing_newline_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
            receipt["source_commit"] = SHA_A + "\n"
            direct_report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            proc_json = _run_cli(receipt, root, filename="root-lf.json", json_output=True)
            self.assertEqual(proc_json.returncode, 1, proc_json.stdout + proc_json.stderr)
            cli_report = json.loads(proc_json.stdout)
            self.assertEqual(cli_report["status"], direct_report["status"])
            self.assertEqual(cli_report["exit_code"], direct_report["exit_code"])
            self.assertEqual(_error_codes(cli_report), _error_codes(direct_report))
            self.assertEqual(_errors_at(cli_report, "source_commit"), _errors_at(direct_report, "source_commit"))

            proc_text = _run_cli(receipt, root, filename="root-lf.json", json_output=False)
            self.assertEqual(proc_text.returncode, 1, proc_text.stdout + proc_text.stderr)
            self.assertIn("REJECTED", proc_text.stdout)
            self.assertIn("INVALID_SOURCE_COMMIT", proc_text.stdout)

            # Confirm a fully legitimate receipt still agrees between CLI and direct entry.
            clean_receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
            direct_clean = vdr.validate_receipt(clean_receipt, self.baseline, repo_root=root)
            proc_clean = _run_cli(clean_receipt, root, filename="clean.json", json_output=True)
            self.assertEqual(proc_clean.returncode, 0, proc_clean.stdout + proc_clean.stderr)
            cli_clean = json.loads(proc_clean.stdout)
            self.assertEqual(cli_clean["status"], direct_clean["status"])
            self.assertEqual(cli_clean["status"], "VALID_COMPLETE")


if __name__ == "__main__":
    unittest.main()
