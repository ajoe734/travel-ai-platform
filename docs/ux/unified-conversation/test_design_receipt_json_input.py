#!/usr/bin/env python3
"""Independent CLI raw-JSON-string regression tests for validate_design_receipt.py (FV1-INTERACTION-DESIGN-DEV-4).

Uses Python standard library only. Every duplicate-key counterexample is spliced directly
on raw JSON text so Python dicts never deduplicate or mask duplicate keys before the
formal CLI executes. All temporary files are created strictly inside temporary directories.
"""
from __future__ import annotations

import ast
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
SPEC_VERSION = dev3.SPEC_VERSION
SAMPLE_VERSION = dev3.SAMPLE_VERSION
SECRET_SENTINEL_1 = "SECRET_TOKEN_XYZ_98765"
SECRET_SENTINEL_2 = "SECRET_TOKEN_ABC_54321"


def _splice_once(raw: str, target: str, replacement: str) -> str:
    """Replace the first exact occurrence of target in raw JSON text."""
    assert target in raw, f"Expected target substring not found in raw JSON: {target!r}"
    return raw.replace(target, replacement, 1)


def _splice_after_anchor(raw: str, anchor: str, target: str, replacement: str) -> str:
    """Replace the first occurrence of target appearing after anchor in raw JSON text."""
    anchor_pos = raw.find(anchor)
    assert anchor_pos != -1, f"Anchor not found in raw JSON: {anchor!r}"
    target_pos = raw.find(target, anchor_pos)
    assert target_pos != -1, f"Target {target!r} not found after anchor {anchor!r}"
    return raw[:target_pos] + replacement + raw[target_pos + len(target):]


def _run_cli_raw(
    raw_bytes: bytes,
    repo_root: Path,
    *,
    mode: str,
    json_output: bool = True,
    filename: str = "receipt.json",
) -> subprocess.CompletedProcess[bytes]:
    """Invoke the formal validator CLI on raw bytes via file path or stdin ('-')."""
    if mode == "file":
        receipt_path = repo_root / filename
        receipt_path.write_bytes(raw_bytes)
        cmd = [sys.executable, str(MODULE_PATH), str(receipt_path), "--repo-root", str(repo_root)]
        stdin_bytes: bytes | None = None
    elif mode == "stdin":
        cmd = [sys.executable, str(MODULE_PATH), "-", "--repo-root", str(repo_root)]
        stdin_bytes = raw_bytes
    else:
        raise ValueError(f"Unsupported mode: {mode}")
    if json_output:
        cmd.append("--json")
    return subprocess.run(cmd, input=stdin_bytes, capture_output=True, check=False)


class TestDesignReceiptJsonInput(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.baseline = vdr.load_baseline()

    def _base_complete_raw(self, root: Path) -> str:
        receipt = dev3._make_complete_synthetic_receipt(self.baseline, root)
        return json.dumps(receipt, ensure_ascii=False)

    def _assert_rejected_duplicate(
        self,
        raw_text: str,
        root: Path,
        expected_location: str,
        *,
        expected_occurrences: int = 2,
        forbidden_substrings: tuple[str, ...] = (),
        tag: str = "dup.json",
    ) -> dict[str, dict[str, Any]]:
        """Run CLI via file & stdin (both --json and text) and assert duplicate-key rejection."""
        raw_bytes = raw_text.encode("utf-8")
        json_reports: dict[str, dict[str, Any]] = {}
        for mode in ("file", "stdin"):
            with self.subTest(case=tag, mode=mode, output="json"):
                proc = _run_cli_raw(raw_bytes, root, mode=mode, json_output=True, filename=tag)
                stdout = proc.stdout.decode("utf-8")
                stderr = proc.stderr.decode("utf-8")
                self.assertEqual(proc.returncode, 1, stdout + stderr)
                report = json.loads(stdout)
                self.assertEqual(report["status"], "REJECTED")
                self.assertEqual(report["exit_code"], 1)
                self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])
                dup_errors = [e for e in report["errors"] if e["code"] == "DUPLICATE_JSON_KEY"]
                self.assertTrue(dup_errors, f"Expected DUPLICATE_JSON_KEY in {report['errors']}")
                matching = [e for e in dup_errors if e["location"] == expected_location]
                self.assertTrue(
                    matching,
                    f"Expected duplicate location {expected_location!r}, got {[e['location'] for e in dup_errors]}",
                )
                self.assertEqual(matching[0]["details"]["occurrences"], expected_occurrences)
                for secret in forbidden_substrings:
                    self.assertNotIn(secret, stdout)
                    self.assertNotIn(secret, stderr)
                json_reports[mode] = report

            with self.subTest(case=tag, mode=mode, output="text"):
                proc_text = _run_cli_raw(raw_bytes, root, mode=mode, json_output=False, filename=tag)
                stdout_text = proc_text.stdout.decode("utf-8")
                stderr_text = proc_text.stderr.decode("utf-8")
                self.assertEqual(proc_text.returncode, 1, stdout_text + stderr_text)
                self.assertIn("REJECTED", stdout_text)
                self.assertIn("DUPLICATE_JSON_KEY", stdout_text)
                self.assertIn(expected_location, stdout_text)
                self.assertIn("不認列 V1-AT-047／V1-AT-060", stdout_text)
                for secret in forbidden_substrings:
                    self.assertNotIn(secret, stdout_text)
                    self.assertNotIn(secret, stderr_text)

        return json_reports

    def test_repro_root_source_commit_conflict_both_orders_file_and_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self._base_complete_raw(root)
            target = f'"source_commit": "{SHA_A}"'
            conflict_before = _splice_once(raw, target, f'"source_commit": "{SHA_B}", {target}')
            conflict_after = _splice_once(raw, target, f'{target}, "source_commit": "{SHA_B}"')

            self.assertEqual(conflict_before.count('"source_commit":'), raw.count('"source_commit":') + 1)
            self.assertEqual(conflict_after.count('"source_commit":'), raw.count('"source_commit":') + 1)

            reports_before = self._assert_rejected_duplicate(
                conflict_before,
                root,
                "source_commit",
                forbidden_substrings=(SHA_A, SHA_B),
                tag="conflict_before.json",
            )
            reports_after = self._assert_rejected_duplicate(
                conflict_after,
                root,
                "source_commit",
                forbidden_substrings=(SHA_A, SHA_B),
                tag="conflict_after.json",
            )

            self.assertEqual(reports_before["file"], reports_after["file"])
            self.assertEqual(reports_before["stdin"], reports_after["stdin"])
            self.assertEqual(reports_before["file"], reports_before["stdin"])

    def test_duplicate_keys_same_value_different_value_and_escaped_names_file_and_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self._base_complete_raw(root)

            sha_target = f'"source_commit": "{SHA_A}"'
            spec_target = f'"spec_version": "{SPEC_VERSION}"'
            narrow_target = '"narrow": {"width": 390, "height": 844}'

            cases = [
                (
                    "root_same_sha.json",
                    _splice_once(raw, sha_target, f'"source_commit": "{SHA_A}", {sha_target}'),
                    "source_commit",
                ),
                (
                    "root_diff_spec_version.json",
                    _splice_once(raw, spec_target, f'"spec_version": "Design Specification 0.9", {spec_target}'),
                    "spec_version",
                ),
                (
                    "root_escaped_before.json",
                    _splice_once(raw, sha_target, f'"source\\u005fcommit": "{SHA_B}", {sha_target}'),
                    "source_commit",
                ),
                (
                    "root_escaped_after.json",
                    _splice_once(raw, sha_target, f'{sha_target}, "source\\u005fcommit": "{SHA_B}"'),
                    "source_commit",
                ),
                (
                    "root_both_escaped.json",
                    _splice_once(
                        raw,
                        sha_target,
                        f'"\\u0073ource_commit": "{SHA_B}", "source_\\u0063ommit": "{SHA_A}"',
                    ),
                    "source_commit",
                ),
                (
                    "nested_escaped_narrow_width.json",
                    _splice_once(raw, narrow_target, '"narrow": {"wid\\u0074h": 1280, "width": 390, "height": 844}'),
                    "viewports.narrow.width",
                ),
            ]
            for tag, payload, expected_loc in cases:
                self._assert_rejected_duplicate(payload, root, expected_loc, tag=tag)

    def test_nested_provenance_duplicate_keys_deliverables_and_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self._base_complete_raw(root)

            sha_target = f'"source_commit": "{SHA_A}"'
            spec_target = f'"spec_version": "{SPEC_VERSION}"'
            sample_target = f'"sample_data_version": "{SAMPLE_VERSION}"'

            d0_before = _splice_after_anchor(
                raw, '"id": "D-CORE"', sha_target, f'"source_commit": "{SHA_B}", {sha_target}'
            )
            d0_after = _splice_after_anchor(
                raw, '"id": "D-CORE"', sha_target, f'{sha_target}, "source_commit": "{SHA_B}"'
            )
            r_before = self._assert_rejected_duplicate(
                d0_before, root, "deliverables[0].source_commit", forbidden_substrings=(SHA_A, SHA_B), tag="d0_sha_b.json"
            )
            r_after = self._assert_rejected_duplicate(
                d0_after, root, "deliverables[0].source_commit", forbidden_substrings=(SHA_A, SHA_B), tag="d0_sha_a.json"
            )
            self.assertEqual(r_before["file"], r_after["file"])

            self._assert_rejected_duplicate(
                _splice_after_anchor(raw, '"id": "D-CORE"', sha_target, f'"source_commit": "{SHA_A}", {sha_target}'),
                root,
                "deliverables[0].source_commit",
                tag="d0_sha_same.json",
            )
            self._assert_rejected_duplicate(
                _splice_after_anchor(
                    raw, '"id": "D-CORE"', spec_target, f'"spec_version": "Design Specification 0.9", {spec_target}'
                ),
                root,
                "deliverables[0].spec_version",
                tag="d0_spec.json",
            )
            self._assert_rejected_duplicate(
                _splice_after_anchor(
                    raw, '"id": "D-CORE"', sample_target, f'"sample_data_version": "sample-old", {sample_target}'
                ),
                root,
                "deliverables[0].sample_data_version",
                tag="d0_sample.json",
            )
            ui0_dup = _splice_after_anchor(
                raw,
                '"ui": [{"id": "UI-01"',
                '"status": "covered"',
                f'"source_commit": "{SHA_B}", "source_commit": "{SHA_A}", "status": "covered"',
            )
            self._assert_rejected_duplicate(
                ui0_dup, root, "requirements.ui[0].source_commit", forbidden_substrings=(SHA_A, SHA_B), tag="ui0_sha.json"
            )

    def test_nested_viewport_duplicate_keys_dimensions_reflow_and_mobile_scaled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self._base_complete_raw(root)

            narrow_target = '"narrow": {"width": 390, "height": 844}'
            desktop_target = '"desktop": {"width": 1440, "height": 900}'
            reflow_anchor = '"reflow_rules": ['

            narrow_before = _splice_once(raw, narrow_target, '"narrow": {"width": 1280, "width": 390, "height": 844}')
            narrow_after = _splice_once(raw, narrow_target, '"narrow": {"width": 390, "width": 1280, "height": 844}')
            rb = self._assert_rejected_duplicate(narrow_before, root, "viewports.narrow.width", tag="narrow_b.json")
            ra = self._assert_rejected_duplicate(narrow_after, root, "viewports.narrow.width", tag="narrow_a.json")
            self.assertEqual(rb["file"], ra["file"])

            desktop_before = _splice_once(
                raw, desktop_target, '"desktop": {"width": true, "width": 1440, "height": 900}'
            )
            desktop_after = _splice_once(
                raw, desktop_target, '"desktop": {"width": 1440, "width": true, "height": 900}'
            )
            db = self._assert_rejected_duplicate(desktop_before, root, "viewports.desktop.width", tag="desktop_b.json")
            da = self._assert_rejected_duplicate(desktop_after, root, "viewports.desktop.width", tag="desktop_a.json")
            self.assertEqual(db["file"], da["file"])

            scaled_before = _splice_once(
                raw,
                reflow_anchor,
                '"mobile_scaled_desktop_only": true, "mobile_scaled_desktop_only": false, "reflow_rules": [',
            )
            scaled_after = _splice_once(
                raw,
                reflow_anchor,
                '"mobile_scaled_desktop_only": false, "mobile_scaled_desktop_only": true, "reflow_rules": [',
            )
            sb = self._assert_rejected_duplicate(
                scaled_before, root, "viewports.mobile_scaled_desktop_only", tag="scaled_b.json"
            )
            sa = self._assert_rejected_duplicate(
                scaled_after, root, "viewports.mobile_scaled_desktop_only", tag="scaled_a.json"
            )
            self.assertEqual(sb["file"], sa["file"])

            reflow_dup = _splice_once(raw, reflow_anchor, '"reflow_rules": "TBD", "reflow_rules": [')
            self._assert_rejected_duplicate(reflow_dup, root, "viewports.reflow_rules", tag="reflow_dup.json")

    def test_acceptance_claims_duplicate_keys_root_and_nested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self._base_complete_raw(root)
            anchor = '"delivery_state": "complete"'

            root_047_before = _splice_once(
                raw, anchor, f'{anchor}, "v1_at_047_credited": true, "v1_at_047_credited": false'
            )
            root_047_after = _splice_once(
                raw, anchor, f'{anchor}, "v1_at_047_credited": false, "v1_at_047_credited": true'
            )
            r0 = self._assert_rejected_duplicate(root_047_before, root, "v1_at_047_credited", tag="c047_b.json")
            r1 = self._assert_rejected_duplicate(root_047_after, root, "v1_at_047_credited", tag="c047_a.json")
            self.assertEqual(r0["file"], r1["file"])

            root_060_escaped = _splice_once(
                raw, anchor, f'{anchor}, "v1_at_060_\\u0063redited": true, "v1_at_060_credited": false'
            )
            self._assert_rejected_duplicate(root_060_escaped, root, "v1_at_060_credited", tag="c060_esc.json")

            nested_047_before = _splice_once(
                raw,
                anchor,
                f'{anchor}, "external_acceptance_claims": {{"V1-AT-047": "passed", "V1-AT-047": "pending"}}',
            )
            nested_047_after = _splice_once(
                raw,
                anchor,
                f'{anchor}, "external_acceptance_claims": {{"V1-AT-047": "pending", "V1-AT-047": "passed"}}',
            )
            n0 = self._assert_rejected_duplicate(
                nested_047_before, root, "external_acceptance_claims.V1-AT-047", tag="n047_b.json"
            )
            n1 = self._assert_rejected_duplicate(
                nested_047_after, root, "external_acceptance_claims.V1-AT-047", tag="n047_a.json"
            )
            self.assertEqual(n0["file"], n1["file"])

            nested_060_obj = _splice_once(
                raw,
                anchor,
                f'{anchor}, "external_acceptance_claims": {{'
                '"V1-AT-060": {"status": "passed", "credited": true}, '
                '"V1-AT-060": {"status": "pending", "credited": false}}',
            )
            self._assert_rejected_duplicate(
                nested_060_obj, root, "external_acceptance_claims.V1-AT-060", tag="n060_obj.json"
            )

            reach_dup = _splice_after_anchor(
                raw,
                '"id": "D-EXT-PROTO"',
                '"kind": "external_link"',
                '"kind": "external_link", "reachability_verified": true, "reachability_verified": false',
            )
            self._assert_rejected_duplicate(
                reach_dup, root, "deliverables[2].reachability_verified", tag="ext_reach.json"
            )

    def test_nested_duplicate_inside_shadowed_duplicate_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self._base_complete_raw(root)
            shadowed_viewports = (
                '"viewports": {'
                '"narrow": {"width": 390, "height": 844}, '
                '"narrow": {"width": 360, "height": 800}'
                '}, "viewports": {'
            )
            payload = _splice_once(raw, '"viewports": {', shadowed_viewports)
            reports = self._assert_rejected_duplicate(payload, root, "viewports", tag="shadowed.json")
            dup_locations = {
                e["location"] for e in reports["file"]["errors"] if e["code"] == "DUPLICATE_JSON_KEY"
            }
            self.assertIn("viewports", dup_locations)
            self.assertIn("viewports.narrow", dup_locations)

    def test_valid_complete_partial_and_pending_via_file_and_stdin_preserve_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                ("complete.json", dev3._make_complete_synthetic_receipt(self.baseline, root), 0, "VALID_COMPLETE"),
                ("partial.json", dev3._make_partial_synthetic_receipt(self.baseline, root), 3, "PARTIAL"),
                ("pending_full.json", dev3._make_honest_pending_receipt(self.baseline, minimal=False), 2, "PENDING"),
                ("pending_min.json", dev3._make_honest_pending_receipt(self.baseline, minimal=True), 2, "PENDING"),
            ]
            for filename, payload, expected_exit, expected_status in cases:
                raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                for mode in ("file", "stdin"):
                    with self.subTest(case=filename, mode=mode, output="json"):
                        proc = _run_cli_raw(raw_bytes, root, mode=mode, json_output=True, filename=filename)
                        stdout = proc.stdout.decode("utf-8")
                        stderr = proc.stderr.decode("utf-8")
                        self.assertEqual(proc.returncode, expected_exit, stdout + stderr)
                        report = json.loads(stdout)
                        self.assertEqual(report["status"], expected_status)
                        self.assertEqual(report["exit_code"], expected_exit)
                        self.assertEqual(report["errors"], [])
                        self.assertTrue(report["acceptance_boundaries"]["offline_receipt_check_only"])
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])

                    with self.subTest(case=filename, mode=mode, output="text"):
                        proc_text = _run_cli_raw(raw_bytes, root, mode=mode, json_output=False, filename=filename)
                        stdout_text = proc_text.stdout.decode("utf-8")
                        stderr_text = proc_text.stderr.decode("utf-8")
                        self.assertEqual(proc_text.returncode, expected_exit, stdout_text + stderr_text)
                        self.assertIn(expected_status, stdout_text)
                        self.assertIn("不認列 V1-AT-047／V1-AT-060", stdout_text)

    def test_malformed_json_nonstandard_constants_invalid_utf8_and_no_sensitive_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_cases = [
                ("truncated.json", f'{{"api_key": "{SECRET_SENTINEL_1}"'.encode("utf-8"), "INVALID_RECEIPT_INPUT"),
                (
                    "trailing_garbage.json",
                    f'{{"delivery_state": "pending"}} {{"leak": "{SECRET_SENTINEL_1}"}}'.encode("utf-8"),
                    "INVALID_RECEIPT_INPUT",
                ),
                ("empty.json", b"", "INVALID_RECEIPT_INPUT"),
                ("nan.json", f'{{"delivery_state": "pending", "bad": NaN, "s": "{SECRET_SENTINEL_1}"}}'.encode("utf-8"), "INVALID_RECEIPT_INPUT"),
                ("infinity.json", b'{"delivery_state": "pending", "bad": Infinity}', "INVALID_RECEIPT_INPUT"),
                ("neg_infinity.json", b'{"delivery_state": "pending", "bad": -Infinity}', "INVALID_RECEIPT_INPUT"),
                ("invalid_utf8.json", f'{{"secret": "'.encode("utf-8") + b"\xff\xfe" + f'{SECRET_SENTINEL_1}"}}'.encode("utf-8"), "INVALID_RECEIPT_INPUT"),
                (
                    "dup_secret.json",
                    f'{{"api_key": "{SECRET_SENTINEL_1}", "api_key": "{SECRET_SENTINEL_2}"}}'.encode("utf-8"),
                    "DUPLICATE_JSON_KEY",
                ),
            ]
            for filename, raw_bytes, expected_code in raw_cases:
                for mode in ("file", "stdin"):
                    with self.subTest(case=filename, mode=mode, output="json"):
                        proc = _run_cli_raw(raw_bytes, root, mode=mode, json_output=True, filename=filename)
                        stdout = proc.stdout.decode("utf-8")
                        stderr = proc.stderr.decode("utf-8")
                        self.assertEqual(proc.returncode, 1, stdout + stderr)
                        report = json.loads(stdout)
                        self.assertEqual(report["status"], "REJECTED")
                        self.assertEqual(report["exit_code"], 1)
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])
                        codes = {e["code"] for e in report["errors"]}
                        self.assertIn(expected_code, codes)
                        for secret in (SECRET_SENTINEL_1, SECRET_SENTINEL_2):
                            self.assertNotIn(secret, stdout)
                            self.assertNotIn(secret, stderr)

                    with self.subTest(case=filename, mode=mode, output="text"):
                        proc_text = _run_cli_raw(raw_bytes, root, mode=mode, json_output=False, filename=filename)
                        stdout_text = proc_text.stdout.decode("utf-8")
                        stderr_text = proc_text.stderr.decode("utf-8")
                        self.assertEqual(proc_text.returncode, 1, stdout_text + stderr_text)
                        self.assertIn("REJECTED", stdout_text)
                        for secret in (SECRET_SENTINEL_1, SECRET_SENTINEL_2):
                            self.assertNotIn(secret, stdout_text)
                            self.assertNotIn(secret, stderr_text)

            # Non-existent file path also returns parseable REJECTED JSON with exit 1.
            missing_path = root / "does-not-exist.json"
            proc_missing = subprocess.run(
                [sys.executable, str(MODULE_PATH), str(missing_path), "--repo-root", str(root), "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_missing.returncode, 1, proc_missing.stdout + proc_missing.stderr)
            missing_report = json.loads(proc_missing.stdout)
            self.assertEqual(missing_report["status"], "REJECTED")
            self.assertEqual(missing_report["exit_code"], 1)
            self.assertIn("INVALID_RECEIPT_INPUT", {e["code"] for e in missing_report["errors"]})

    def test_single_strict_json_parser_entry_point_no_loose_json_loads(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        loads_calls: list[tuple[str | None, ast.Call]] = []

        for node in tree.body:
            func_name = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "json"
                    and sub.func.attr == "loads"
                ):
                    loads_calls.append((func_name, sub))

        self.assertEqual(len(loads_calls), 1, f"Expected exactly 1 json.loads call, found: {loads_calls}")
        owner_func, call_node = loads_calls[0]
        self.assertEqual(owner_func, "parse_receipt_json")
        kw_names = {kw.arg for kw in call_node.keywords}
        self.assertIn("object_pairs_hook", kw_names)
        self.assertIn("parse_constant", kw_names)

        # Direct API sanity checks.
        self.assertEqual(vdr.parse_receipt_json('{"a": 1, "b": {"c": 2}}'), {"a": 1, "b": {"c": 2}})
        with self.assertRaises(vdr.ReceiptJsonError) as dup_ctx:
            vdr.parse_receipt_json('{"a": 1, "a": 2}')
        self.assertEqual(dup_ctx.exception.errors[0]["code"], "DUPLICATE_JSON_KEY")
        with self.assertRaises(vdr.ReceiptJsonError) as bad_ctx:
            vdr.parse_receipt_json('{"a": ')
        self.assertEqual(bad_ctx.exception.errors[0]["code"], "INVALID_RECEIPT_INPUT")

    def _run_cli_modes(
        self,
        raw_bytes: bytes,
        root: Path,
        *,
        filename: str,
        json_output: bool,
    ) -> list[tuple[str, subprocess.CompletedProcess[bytes]]]:
        """Run CLI across file path, stdin ('-'), and /dev/stdin (when available)."""
        results = [
            ("file", _run_cli_raw(raw_bytes, root, mode="file", json_output=json_output, filename=filename)),
            ("stdin", _run_cli_raw(raw_bytes, root, mode="stdin", json_output=json_output, filename=filename)),
        ]
        if Path("/dev/stdin").exists():
            cmd = [sys.executable, str(MODULE_PATH), "/dev/stdin", "--repo-root", str(root)]
            if json_output:
                cmd.append("--json")
            results.append(
                (
                    "dev_stdin",
                    subprocess.run(cmd, input=raw_bytes, capture_output=True, check=False),
                )
            )
        return results

    def test_integer_digit_limit_rejected_cleanly_file_and_stdin(self) -> None:
        oversized_int = "9" * 5000
        payloads = [
            ("int_limit_dup.json", f'{{"source_commit":1,"source_commit":{oversized_int}}}'),
            ("int_limit_single.json", f'{{"delivery_state":"pending","oversized":{oversized_int}}}'),
        ]
        limit_before = sys.get_int_max_str_digits()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for filename, raw_text in payloads:
                raw_bytes = raw_text.encode("utf-8")
                for mode, proc in self._run_cli_modes(raw_bytes, root, filename=filename, json_output=True):
                    with self.subTest(case=filename, mode=mode, output="json"):
                        stdout = proc.stdout.decode("utf-8")
                        stderr = proc.stderr.decode("utf-8")
                        self.assertEqual(proc.returncode, 1, stdout + stderr)
                        self.assertEqual(stderr, "")
                        self.assertNotIn("Traceback", stdout + stderr)
                        self.assertNotIn("99999999", stdout + stderr)
                        report = json.loads(stdout)
                        self.assertEqual(report["status"], "REJECTED")
                        self.assertEqual(report["exit_code"], 1)
                        self.assertIn("INVALID_RECEIPT_INPUT", {e["code"] for e in report["errors"]})
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])

                for mode, proc_text in self._run_cli_modes(raw_bytes, root, filename=filename, json_output=False):
                    with self.subTest(case=filename, mode=mode, output="text"):
                        stdout_text = proc_text.stdout.decode("utf-8")
                        stderr_text = proc_text.stderr.decode("utf-8")
                        self.assertEqual(proc_text.returncode, 1, stdout_text + stderr_text)
                        self.assertEqual(stderr_text, "")
                        self.assertNotIn("Traceback", stdout_text + stderr_text)
                        self.assertNotIn("99999999", stdout_text + stderr_text)
                        self.assertIn("REJECTED", stdout_text)
                        self.assertIn("INVALID_RECEIPT_INPUT", stdout_text)
                        self.assertIn("不認列 V1-AT-047／V1-AT-060", stdout_text)

                with self.subTest(case=filename, mode="direct_api"):
                    with self.assertRaises(vdr.ReceiptJsonError) as ctx:
                        vdr.parse_receipt_json(raw_text)
                    self.assertEqual(ctx.exception.errors[0]["code"], "INVALID_RECEIPT_INPUT")
                    self.assertNotIn("99999999", str(ctx.exception))

        self.assertEqual(sys.get_int_max_str_digits(), limit_before)

    def test_unknown_duplicate_keys_and_ancestor_paths_redacted_while_preserving_known_fields(self) -> None:
        email_a = "example-person@example.invalid"
        email_b = "other-person@example.invalid"
        redacted = vdr.REDACTED_KEY_PLACEHOLDER
        cases = [
            (
                "email_root.json",
                f'{{"{email_a}":0,"{email_a}":1}}',
                {f"$[{redacted}]"},
                (email_a, "example-person", "example.invalid"),
            ),
            (
                "email_nested_width.json",
                f'{{"{email_a}":{{"width":0,"width":1}}}}',
                {f"$[{redacted}][{redacted}]"},
                (email_a, "example-person", "example.invalid"),
            ),
            (
                "email_escaped_root.json",
                '{"example-person\\u0040example.invalid":0,"example-person@example.invalid":1}',
                {f"$[{redacted}]"},
                (email_a, "example-person", "example.invalid"),
            ),
            (
                "email_under_viewports.json",
                f'{{"viewports":{{"{email_a}":0,"{email_a}":1}}}}',
                {f"viewports[{redacted}]"},
                (email_a, "example-person", "example.invalid"),
            ),
            (
                "email_under_viewports_nested.json",
                f'{{"viewports":{{"{email_a}":{{"width":0,"width":1}}}}}}',
                {f"viewports[{redacted}][{redacted}]"},
                (email_a, "example-person", "example.invalid"),
            ),
            (
                "secret_unknown_root.json",
                f'{{"{SECRET_SENTINEL_1}":0,"{SECRET_SENTINEL_1}":1}}',
                {f"$[{redacted}]"},
                (SECRET_SENTINEL_1,),
            ),
            (
                "email_nested_and_shadowed_ancestor.json",
                f'{{"{email_a}":{{"{email_b}":0,"{email_b}":1}},"{email_a}":{{}}}}',
                {f"$[{redacted}]", f"$[{redacted}][{redacted}]"},
                (email_a, email_b, "example-person", "other-person", "example.invalid"),
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for filename, raw_text, expected_locs, forbidden in cases:
                raw_bytes = raw_text.encode("utf-8")
                for mode, proc in self._run_cli_modes(raw_bytes, root, filename=filename, json_output=True):
                    with self.subTest(case=filename, mode=mode, output="json"):
                        stdout = proc.stdout.decode("utf-8")
                        stderr = proc.stderr.decode("utf-8")
                        self.assertEqual(proc.returncode, 1, stdout + stderr)
                        self.assertEqual(stderr, "")
                        self.assertNotIn("Traceback", stdout + stderr)
                        report = json.loads(stdout)
                        self.assertEqual(report["status"], "REJECTED")
                        self.assertEqual(report["exit_code"], 1)
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])
                        dup_errors = [e for e in report["errors"] if e["code"] == "DUPLICATE_JSON_KEY"]
                        self.assertEqual({e["location"] for e in dup_errors}, expected_locs)
                        for err in dup_errors:
                            self.assertEqual(err["details"]["key"], redacted)
                            self.assertTrue(err["details"]["key_redacted"])
                            self.assertEqual(err["details"]["occurrences"], 2)
                        for sensitive in forbidden:
                            self.assertNotIn(sensitive, stdout)
                            self.assertNotIn(sensitive, stderr)

                for mode, proc_text in self._run_cli_modes(raw_bytes, root, filename=filename, json_output=False):
                    with self.subTest(case=filename, mode=mode, output="text"):
                        stdout_text = proc_text.stdout.decode("utf-8")
                        stderr_text = proc_text.stderr.decode("utf-8")
                        self.assertEqual(proc_text.returncode, 1, stdout_text + stderr_text)
                        self.assertEqual(stderr_text, "")
                        self.assertNotIn("Traceback", stdout_text + stderr_text)
                        self.assertIn("REJECTED", stdout_text)
                        self.assertIn("DUPLICATE_JSON_KEY", stdout_text)
                        for loc in expected_locs:
                            self.assertIn(loc, stdout_text)
                        self.assertIn("不認列 V1-AT-047／V1-AT-060", stdout_text)
                        for sensitive in forbidden:
                            self.assertNotIn(sensitive, stdout_text)
                            self.assertNotIn(sensitive, stderr_text)

            # Known contract fields retain exact locations and are not marked redacted.
            known_cases = [
                ("known_root.json", f'{{"source_commit":"{SHA_A}","source_commit":"{SHA_B}"}}', "source_commit", "source_commit"),
                ("known_nested.json", '{"viewports":{"narrow":{"width":390,"width":400}}}', "viewports.narrow.width", "width"),
            ]
            for filename, raw_text, expected_loc, expected_key in known_cases:
                raw_bytes = raw_text.encode("utf-8")
                proc = _run_cli_raw(raw_bytes, root, mode="stdin", json_output=True, filename=filename)
                stdout = proc.stdout.decode("utf-8")
                stderr = proc.stderr.decode("utf-8")
                self.assertEqual(proc.returncode, 1, stdout + stderr)
                self.assertEqual(stderr, "")
                report = json.loads(stdout)
                dup_errors = [e for e in report["errors"] if e["code"] == "DUPLICATE_JSON_KEY"]
                self.assertEqual(len(dup_errors), 1)
                self.assertEqual(dup_errors[0]["location"], expected_loc)
                self.assertEqual(dup_errors[0]["details"]["key"], expected_key)
                self.assertNotIn("key_redacted", dup_errors[0]["details"])


if __name__ == "__main__":
    unittest.main()
