#!/usr/bin/env python3
"""Unit and CLI tests for validate_design_receipt.py (FV1-INTERACTION-DESIGN-DEV-3).

Uses Python standard library only. All synthetic local export files and modified
baseline copies are created strictly inside temporary directories and never written
to the repository.
"""
from __future__ import annotations

import ast
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any
import unittest


MODULE_PATH = Path(__file__).resolve().with_name("validate_design_receipt.py")
SPEC = importlib.util.spec_from_file_location("validate_design_receipt", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
vdr = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = vdr
SPEC.loader.exec_module(vdr)

SHA_A = "ae6c5ea5da62aac33df26197f71d30ed118afe64"
SHA_B = "558808041457e301c2a23748c1a8cfc4164f5c04"
SPEC_VERSION = "Design Specification 1.0"
SAMPLE_VERSION = "sample-2026-12-15-v1"
PRODUCED_DATE = "2026-12-21"


def _error_codes(report: dict[str, Any]) -> set[str]:
    return {err["code"] for err in report["errors"]}


def _write_temp_export(root: Path, rel_path: str, content: str = "synthetic export placeholder\n") -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_complete_synthetic_receipt(
    baseline: vdr.SpecBaseline,
    temp_root: Path,
) -> dict[str, Any]:
    """Build a valid complete synthetic receipt using one-to-many deliverables."""
    _write_temp_export(temp_root, "exports/core-frames.txt", "synthetic core frames UI-01..UI-12 & J-01..J-08\n")
    _write_temp_export(temp_root, "exports/ops-frames.txt", "synthetic ops frames UI-13..UI-23 & J-09..J-16\n")

    deliverables = [
        {
            "id": "D-CORE",
            "title": "Synthetic core merchant & traveler flows",
            "kind": "local_export",
            "path": "exports/core-frames.txt",
            "source_commit": SHA_A,
            "spec_version": SPEC_VERSION,
            "sample_data_version": SAMPLE_VERSION,
            "produced_date": PRODUCED_DATE,
            "states": ["normal", "exception", "empty", "loading"],
            "requirements": list(baseline.ui_ids[:12]) + list(baseline.journey_ids[:8]),
        },
        {
            "id": "D-OPS",
            "title": "Synthetic operations & governance flows",
            "kind": "local_export",
            "path": "exports/ops-frames.txt",
            "source_commit": SHA_A,
            "spec_version": SPEC_VERSION,
            "sample_data_version": SAMPLE_VERSION,
            "produced_date": PRODUCED_DATE,
            "states": ["normal", "partial", "unknown", "revoked"],
            "requirements": list(baseline.ui_ids[12:]) + list(baseline.journey_ids[8:]),
        },
        {
            "id": "D-EXT-PROTO",
            "title": "Synthetic external interactive link registration",
            "kind": "external_link",
            "url": "https://example.invalid/google-design/synthetic-v1",
            "access_conditions": "僅限具專案授權帳號於瀏覽器檢閱（合成範例，未連線驗證）",
            "source_commit": SHA_A,
            "spec_version": SPEC_VERSION,
            "sample_data_version": SAMPLE_VERSION,
            "produced_date": PRODUCED_DATE,
            "states": ["desktop-1440", "narrow-390", "keyboard-focus-annotated"],
            "requirements": ["UI-01", "UI-12", "J-03"],
        },
    ]

    ui_items = []
    for idx, ui_id in enumerate(baseline.ui_ids):
        refs = ["D-CORE"] if idx < 12 else ["D-OPS"]
        if ui_id in {"UI-01", "UI-12"}:
            refs.append("D-EXT-PROTO")
        ui_items.append(
            {
                "id": ui_id,
                "status": "covered",
                "review_status": "reviewed",
                "deliverable_ids": refs,
                "states_covered": ["normal", "exception"],
            }
        )

    journey_items = []
    for idx, j_id in enumerate(baseline.journey_ids):
        refs = ["D-CORE"] if idx < 8 else ["D-OPS"]
        if j_id == "J-03":
            refs.append("D-EXT-PROTO")
        journey_items.append(
            {
                "id": j_id,
                "status": "covered",
                "review_status": "reviewed",
                "deliverable_ids": refs,
                "states_covered": ["happy-path", "exception-branch", "return"],
            }
        )

    return {
        "delivery_state": "complete",
        "synthetic": True,
        "source_commit": SHA_A,
        "spec_version": SPEC_VERSION,
        "tool": {
            "name": "Synthetic Design Tool",
            "version": "1.0.0-synthetic",
            "version_available": True,
        },
        "produced_date": PRODUCED_DATE,
        "sample_data_version": SAMPLE_VERSION,
        "viewports": {
            "desktop": {"width": 1440, "height": 900},
            "narrow": {"width": 390, "height": 844},
            "reflow_rules": [
                "桌面雙欄／側邊詳情於 <=768px 改為單欄垂直堆疊",
                "手機決策卡完整保留原因、證據摘要、選項與返回按鈕，不以縮小桌面圖代替",
            ],
        },
        "differences": [
            {"summary": "合成正例：以 3 個多對一成果涵蓋 UI-01..23 與 J-01..16，未連線驗證外部連結"}
        ],
        "changes_this_round": ["建立離線合成正例清單以驗證檢查器契約"],
        "review": {
            "status": "reviewed",
            "reviewer": "Synthetic Reviewer",
            "reviewed_date": PRODUCED_DATE,
            "actual_scope": "僅核對離線合成清單結構，不含實機或真實 Google 設計審查",
            "conclusion": "合成結構通過；真實交付仍待補",
        },
        "deliverables": deliverables,
        "requirements": {
            "ui": ui_items,
            "journeys": journey_items,
        },
    }


def _make_partial_synthetic_receipt(
    baseline: vdr.SpecBaseline,
    temp_root: Path,
) -> dict[str, Any]:
    """Build a valid partial synthetic receipt: 1 shared deliverable -> 2 UIs with distinct states."""
    _write_temp_export(temp_root, "exports/shared-ui-01-02.txt", "synthetic shared frame for UI-01 and UI-02\n")

    ui_items = []
    for ui_id in baseline.ui_ids:
        if ui_id == "UI-01":
            ui_items.append(
                {
                    "id": ui_id,
                    "status": "covered",
                    "review_status": "reviewed",
                    "deliverable_ids": ["D-SHARED"],
                    "states_covered": ["normal", "store-switch", "session-expired"],
                }
            )
        elif ui_id == "UI-02":
            ui_items.append(
                {
                    "id": ui_id,
                    "status": "partial",
                    "review_status": "pending",
                    "deliverable_ids": ["D-SHARED"],
                    "states_covered": ["normal"],
                    "gap": "缺少讀取失敗與能力缺口例外狀態畫面",
                }
            )
        else:
            ui_items.append(
                {
                    "id": ui_id,
                    "status": "gap",
                    "review_status": "pending",
                    "deliverable_ids": [],
                    "gap": "尚未取得對應 Google 設計畫面",
                }
            )

    journey_items = [
        {
            "id": j_id,
            "status": "gap",
            "review_status": "pending",
            "deliverable_ids": [],
            "gap": "尚未產出完整旅程狀態與轉移畫面",
        }
        for j_id in baseline.journey_ids
    ]

    return {
        "delivery_state": "partial",
        "synthetic": True,
        "source_commit": SHA_A,
        "spec_version": SPEC_VERSION,
        "tool": {
            "name": "Synthetic Design Tool",
            "version": None,
            "version_available": False,
            "version_unavailable_reason": "工具未公開精確版本號",
        },
        "produced_date": PRODUCED_DATE,
        "sample_data_version": SAMPLE_VERSION,
        "viewports": {
            "desktop": {"width": 1280, "height": 800},
            "narrow": {"width": 390, "height": 844},
            "reflow_rules": "單欄重排，保留主要決策與返回焦點順序",
        },
        "differences": ["僅交付 UI-01 完整與 UI-02 部分狀態，其餘明列缺口"],
        "changes_this_round": "驗證單一成果對應多項需求並保留逐項狀態",
        "review": {
            "status": "partial",
            "reviewer": "Synthetic Reviewer",
            "reviewed_date": PRODUCED_DATE,
            "actual_scope": "僅檢視 D-SHARED（UI-01、UI-02 部分）",
            "conclusion": "部分交付有效，仍有明確缺口待補",
        },
        "deliverables": [
            {
                "id": "D-SHARED",
                "title": "Shared onboarding & scope frame",
                "kind": "local_export",
                "path": "exports/shared-ui-01-02.txt",
                "source_commit": SHA_A,
                "spec_version": SPEC_VERSION,
                "sample_data_version": SAMPLE_VERSION,
                "states": ["normal", "store-switch", "session-expired"],
                "requirements": ["UI-01", "UI-02"],
            }
        ],
        "requirements": {
            "ui": ui_items,
            "journeys": journey_items,
        },
    }


def _make_honest_pending_receipt(baseline: vdr.SpecBaseline, *, minimal: bool = False) -> dict[str, Any]:
    if minimal:
        return {
            "delivery_state": "pending",
            "synthetic": True,
            "review": {"status": "pending"},
            "deliverables": [],
            "requirements": {"ui": [], "journeys": []},
        }
    return {
        "delivery_state": "pending",
        "synthetic": True,
        "source_commit": SHA_A,
        "spec_version": SPEC_VERSION,
        "review": {"status": "pending"},
        "deliverables": [],
        "requirements": {
            "ui": [
                {
                    "id": ui_id,
                    "status": "pending",
                    "review_status": "pending",
                    "deliverable_ids": [],
                    "notes": "待 Google 產出／待設計審查",
                }
                for ui_id in baseline.ui_ids
            ],
            "journeys": [
                {
                    "id": j_id,
                    "status": "pending",
                    "review_status": "pending",
                    "deliverable_ids": [],
                    "notes": "待 Google 產出／待設計審查",
                }
                for j_id in baseline.journey_ids
            ],
        },
    }


class TestValidateDesignReceipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.baseline = vdr.load_baseline()

    # 1. Baseline & offline invariants.
    def test_loads_spec_and_review_baseline_from_repo(self) -> None:
        self.assertEqual(self.baseline.spec_version, "Design Specification 1.0")
        self.assertEqual(self.baseline.spec_date, "2026-12-15")
        self.assertEqual(len(self.baseline.ui_ids), 23)
        self.assertEqual(self.baseline.ui_ids[0], "UI-01")
        self.assertEqual(self.baseline.ui_ids[-1], "UI-23")
        self.assertEqual(len(self.baseline.journey_ids), 16)
        self.assertEqual(self.baseline.journey_ids[0], "J-01")
        self.assertEqual(self.baseline.journey_ids[-1], "J-16")
        self.assertEqual(len(self.baseline.journey_ui_map), 16)
        self.assertIn("UI-11", self.baseline.journey_ui_map["J-15"])
        self.assertNotIn("UI-11", self.baseline.journey_ui_map["J-14"])

    def test_detects_spec_and_review_baseline_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            spec_copy = tmp_dir / "spec.md"
            review_copy = tmp_dir / "review.md"
            spec_copy.write_text(vdr.DEFAULT_SPEC_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            review_text = vdr.DEFAULT_REVIEW_PATH.read_text(encoding="utf-8")
            drifted = "\n".join(
                line for line in review_text.splitlines() if not line.startswith("| UI-23 |")
            )
            review_copy.write_text(drifted, encoding="utf-8")
            with self.assertRaises(vdr.BaselineError) as ctx:
                vdr.load_baseline(spec_copy, review_copy)
            self.assertIn("UI-23", str(ctx.exception))

    def test_validator_imports_are_offline_stdlib_only(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        forbidden = {"socket", "http", "ssl", "ftplib", "smtplib", "urllib.request"}
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
        for mod in imported_modules:
            top = mod.partition(".")[0]
            self.assertIn(top, sys.stdlib_module_names, f"Non-stdlib import: {mod}")
            self.assertNotIn(mod, forbidden, f"Forbidden network import: {mod}")
            self.assertNotIn(top, {"socket", "http", "ssl", "ftplib", "smtplib"}, f"Forbidden network module: {mod}")

    # 2. Counterexample 1: Duplicate UI/J masking missing ID & unknown IDs.
    def test_counterexample_duplicate_ui_masking_missing_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            # Replace UI-23 with a duplicate UI-01 so row count stays 23.
            receipt["requirements"]["ui"][-1] = copy.deepcopy(receipt["requirements"]["ui"][0])
            # Also align D-OPS declaration so the test isolates duplicate/missing behavior.
            receipt["deliverables"][1]["requirements"] = [
                r for r in receipt["deliverables"][1]["requirements"] if r != "UI-23"
            ]

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            codes = _error_codes(report)
            self.assertIn("DUPLICATE_REQUIREMENT_ID", codes)
            self.assertIn("MISSING_REQUIREMENT_ID", codes)
            ui_cov = report["coverage"]["ui"]
            self.assertEqual(ui_cov["covered"], 22)
            self.assertEqual(ui_cov["unique_seen"], 22)
            self.assertEqual(ui_cov["duplicate_ids"], ["UI-01"])
            self.assertEqual(ui_cov["missing_ids"], ["UI-23"])

    def test_counterexample_duplicate_journey_and_unknown_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["requirements"]["journeys"][-1] = copy.deepcopy(receipt["requirements"]["journeys"][0])
            receipt["requirements"]["ui"].append(
                {
                    "id": "UI-24",
                    "status": "covered",
                    "review_status": "reviewed",
                    "deliverable_ids": ["D-OPS"],
                    "states_covered": ["normal"],
                }
            )
            receipt["requirements"]["journeys"].append(
                {
                    "id": "J-17",
                    "status": "covered",
                    "review_status": "reviewed",
                    "deliverable_ids": ["D-OPS"],
                    "states_covered": ["happy-path"],
                }
            )

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            codes = _error_codes(report)
            self.assertIn("DUPLICATE_REQUIREMENT_ID", codes)
            self.assertIn("MISSING_REQUIREMENT_ID", codes)
            self.assertIn("UNKNOWN_REQUIREMENT_ID", codes)
            self.assertEqual(report["coverage"]["journeys"]["duplicate_ids"], ["J-01"])
            self.assertEqual(report["coverage"]["journeys"]["missing_ids"], ["J-16"])
            self.assertEqual(report["coverage"]["journeys"]["unknown_ids"], ["J-17"])
            self.assertEqual(report["coverage"]["ui"]["unknown_ids"], ["UI-24"])
            self.assertEqual(report["coverage"]["journeys"]["covered"], 15)

    # 3. Counterexample 2: Cross-SHA splicing & mixed input versions.
    def test_counterexample_cross_sha_splicing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["deliverables"][1]["source_commit"] = SHA_B
            receipt["requirements"]["ui"][0]["source_commit"] = SHA_B
            receipt["deliverables"][1]["spec_version"] = "Design Specification 0.9"
            receipt["deliverables"][1]["sample_data_version"] = "sample-other-v9"

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            codes = _error_codes(report)
            self.assertIn("MIXED_SOURCE_COMMIT", codes)
            self.assertIn("MIXED_SPEC_VERSION", codes)
            self.assertIn("MIXED_SAMPLE_DATA_VERSION", codes)
            self.assertEqual(report["provenance"]["distinct_source_commits"], sorted([SHA_A, SHA_B]))

    # 4. Counterexample 3: Missing mobile/narrow viewport & reflow rules.
    def test_counterexample_missing_narrow_viewport(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            del receipt["viewports"]["narrow"]

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            codes = _error_codes(report)
            self.assertIn("MISSING_NARROW_VIEWPORT", codes)
            self.assertIn("CANNOT_MARK_VERIFIED_WITH_GAPS", codes)

    def test_rejects_invalid_viewport_dimensions_reflow_and_scaled_desktop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["viewports"]["desktop"]["width"] = True  # bool is subclass of int
            receipt["viewports"]["narrow"] = {"width": 1280, "height": 720}
            receipt["viewports"]["reflow_rules"] = "TBD"
            receipt["viewports"]["mobile_scaled_desktop_only"] = True

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            codes = _error_codes(report)
            self.assertIn("INVALID_VIEWPORT", codes)
            self.assertIn("PLACEHOLDER_VALUE", codes)
            self.assertIn("MOBILE_SCALED_DESKTOP_ONLY", codes)

            # Also verify narrow >= desktop check when desktop is a valid integer.
            receipt["viewports"]["desktop"] = {"width": 1024, "height": 768}
            receipt["viewports"]["narrow"] = {"width": 768, "height": 1024}
            receipt["viewports"]["reflow_rules"] = "單欄重排"
            receipt["viewports"]["mobile_scaled_desktop_only"] = False
            ok_report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(ok_report["status"], "VALID_COMPLETE")

            receipt["viewports"]["desktop"] = {"width": 1200, "height": 800}
            receipt["viewports"]["narrow"] = {"width": 1200, "height": 800}
            bad_report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertIn("INVALID_VIEWPORT", _error_codes(bad_report))

    def test_rejects_non_boolean_mobile_scaled_desktop_only_type_confusion(self) -> None:
        # FV1-INTERACTION-DESIGN-DEV-9: viewports.mobile_scaled_desktop_only must be
        # validated with isinstance(..., bool), not an `is True` check alone, or any
        # non-boolean truthy/falsy value (string "true"/"false", 1, 0, None, {}, [])
        # silently passes through as VALID_COMPLETE instead of being rejected.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            non_boolean_values = ["true", "false", 1, 0, None, {}, []]
            for bad_value in non_boolean_values:
                with self.subTest(value=bad_value):
                    receipt = _make_complete_synthetic_receipt(self.baseline, root)
                    receipt["viewports"]["mobile_scaled_desktop_only"] = bad_value
                    report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                    self.assertEqual(report["status"], "REJECTED")
                    codes = _error_codes(report)
                    self.assertIn("INVALID_MOBILE_SCALED_DESKTOP_ONLY_FLAG", codes)
                    self.assertNotIn("MOBILE_SCALED_DESKTOP_ONLY", codes)
                    located = [
                        err
                        for err in report["errors"]
                        if err["code"] == "INVALID_MOBILE_SCALED_DESKTOP_ONLY_FLAG"
                    ]
                    self.assertEqual(len(located), 1)
                    self.assertEqual(located[0]["location"], "viewports.mobile_scaled_desktop_only")
                    self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                    self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])

                    # Drive the same value through the formal CLI entry point
                    # (subprocess over stdin, not just the direct function call)
                    # so the type-confusion rejection is proven for the path
                    # Codex/CI actually invokes, not only the library function.
                    cli_report = self._stdin_report(receipt, root, 1)
                    self.assertEqual(cli_report["status"], "REJECTED")
                    cli_codes = _error_codes(cli_report)
                    self.assertIn("INVALID_MOBILE_SCALED_DESKTOP_ONLY_FLAG", cli_codes)
                    self.assertNotIn("MOBILE_SCALED_DESKTOP_ONLY", cli_codes)

            # Boolean True must still be rejected via the dedicated MOBILE_SCALED_DESKTOP_ONLY
            # code (not the type-confusion code), and boolean False must still pass.
            true_receipt = _make_complete_synthetic_receipt(self.baseline, root)
            true_receipt["viewports"]["mobile_scaled_desktop_only"] = True
            true_report = vdr.validate_receipt(true_receipt, self.baseline, repo_root=root)
            self.assertEqual(true_report["status"], "REJECTED")
            true_codes = _error_codes(true_report)
            self.assertIn("MOBILE_SCALED_DESKTOP_ONLY", true_codes)
            self.assertNotIn("INVALID_MOBILE_SCALED_DESKTOP_ONLY_FLAG", true_codes)
            true_cli_codes = _error_codes(self._stdin_report(true_receipt, root, 1))
            self.assertIn("MOBILE_SCALED_DESKTOP_ONLY", true_cli_codes)
            self.assertNotIn("INVALID_MOBILE_SCALED_DESKTOP_ONLY_FLAG", true_cli_codes)

            false_receipt = _make_complete_synthetic_receipt(self.baseline, root)
            false_receipt["viewports"]["mobile_scaled_desktop_only"] = False
            false_report = vdr.validate_receipt(false_receipt, self.baseline, repo_root=root)
            self.assertEqual(false_report["status"], "VALID_COMPLETE")
            self.assertEqual(false_report["errors"], [])
            self.assertEqual(self._stdin_report(false_receipt, root, 0)["status"], "VALID_COMPLETE")

            # The field stays optional: omitting it entirely must not be treated as
            # an explicit non-boolean value, and pending receipts must keep their
            # original contract (no viewports section required at all).
            omitted_receipt = _make_complete_synthetic_receipt(self.baseline, root)
            self.assertNotIn("mobile_scaled_desktop_only", omitted_receipt["viewports"])
            omitted_report = vdr.validate_receipt(omitted_receipt, self.baseline, repo_root=root)
            self.assertEqual(omitted_report["status"], "VALID_COMPLETE")
            self.assertEqual(omitted_report["errors"], [])
            self.assertEqual(self._stdin_report(omitted_receipt, root, 0)["status"], "VALID_COMPLETE")

            pending_receipt = _make_honest_pending_receipt(self.baseline, minimal=True)
            pending_report = vdr.validate_receipt(pending_receipt, self.baseline, repo_root=root)
            self.assertEqual(pending_report["status"], "PENDING")
            self.assertEqual(pending_report["errors"], [])
            self.assertFalse(pending_report["acceptance_boundaries"]["v1_at_047_credited"])
            self.assertFalse(pending_report["acceptance_boundaries"]["v1_at_060_credited"])

    # 5. Counterexample 4: No deliverables yet.
    def test_counterexample_no_deliverables_honest_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for minimal in (False, True):
                with self.subTest(minimal=minimal):
                    receipt = _make_honest_pending_receipt(self.baseline, minimal=minimal)
                    report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                    self.assertEqual(report["status"], "PENDING")
                    self.assertEqual(report["exit_code"], 2)
                    self.assertEqual(report["errors"], [])
                    self.assertEqual(report["coverage"]["ui"]["pending"], 23)
                    self.assertEqual(report["coverage"]["journeys"]["pending"], 16)
                    self.assertEqual(len(report["gaps"]), 39)
                    self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                    self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])

    def test_counterexample_no_deliverables_claiming_complete_or_reviewed_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["deliverables"] = []
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            self.assertEqual(report["exit_code"], 1)
            codes = _error_codes(report)
            self.assertIn("EMPTY_DELIVERABLES_FOR_NON_PENDING", codes)
            self.assertIn("CANNOT_MARK_VERIFIED_WITH_GAPS", codes)

            pending_reviewed = _make_honest_pending_receipt(self.baseline)
            pending_reviewed["review"] = {
                "status": "reviewed",
                "reviewer": "Synthetic Reviewer",
                "reviewed_date": PRODUCED_DATE,
                "actual_scope": "無成果",
                "conclusion": "不應允許",
            }
            report2 = vdr.validate_receipt(pending_reviewed, self.baseline, repo_root=root)
            self.assertEqual(report2["status"], "REJECTED")
            self.assertIn("CANNOT_MARK_VERIFIED_WITH_GAPS", _error_codes(report2))

    # 6. Metadata, local export, external link, review & 047/060 guardrails.
    def test_rejects_missing_or_placeholder_metadata_and_accepts_unavailable_tool_version_with_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["tool"] = {"name": "ToolX", "version": None, "version_available": False}
            receipt["produced_date"] = "2026-02-30"
            receipt["sample_data_version"] = "待填"
            receipt["changes_this_round"] = ""
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            codes = _error_codes(report)
            self.assertIn("MISSING_VERSION_UNAVAILABLE_REASON", codes)
            self.assertIn("INVALID_PRODUCED_DATE", codes)
            self.assertIn("PLACEHOLDER_VALUE", codes)
            self.assertIn("MISSING_CHANGES_THIS_ROUND", codes)

            # Fix fields with valid version_unavailable_reason.
            receipt["tool"] = {
                "name": "ToolX",
                "version": None,
                "version_available": False,
                "version_unavailable_reason": "網頁版設計工具未提供版本編號",
            }
            receipt["produced_date"] = PRODUCED_DATE
            receipt["sample_data_version"] = SAMPLE_VERSION
            receipt["changes_this_round"] = "已完成補齊"
            ok_report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(ok_report["status"], "VALID_COMPLETE")

    def test_local_export_must_exist_non_empty_and_within_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            # Empty file.
            (root / "exports/core-frames.txt").write_text("", encoding="utf-8")
            # Missing file.
            (root / "exports/ops-frames.txt").unlink()
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            codes = _error_codes(report)
            self.assertIn("EMPTY_LOCAL_DELIVERABLE_FILE", codes)
            self.assertIn("MISSING_LOCAL_DELIVERABLE_FILE", codes)

            # Path traversal escape.
            receipt["deliverables"][0]["path"] = "../escape.txt"
            receipt["deliverables"][1]["path"] = "/etc/hosts"
            report2 = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report2["status"], "REJECTED")
            self.assertIn("DELIVERABLE_PATH_ESCAPES_ROOT", _error_codes(report2))

    def test_local_export_path_resolution_failure_is_rejected_not_raised(self) -> None:
        # FV1-INTERACTION-DESIGN-DEV-11: an embedded NUL byte makes Path.resolve()
        # raise ValueError. The validator must reject it as a structured finding,
        # both as a direct function call and through the CLI, without a traceback,
        # and must not echo the raw offending field value anywhere in the report
        # (Codex reopen: the value previously leaked into error details/message).
        marker = "PRIVATE_TEST_MARKER"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["deliverables"][0]["path"] = f"exports/{marker}\x00.txt"

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            codes = _error_codes(report)
            self.assertIn("INVALID_LOCAL_DELIVERABLE_PATH", codes)
            finding = next(e for e in report["errors"] if e["code"] == "INVALID_LOCAL_DELIVERABLE_PATH")
            self.assertEqual(finding["location"], "deliverables[0].path")
            self.assertNotIn("ValueError", finding["message"])
            self.assertNotIn("embedded null byte", finding["message"])
            self.assertNotIn(marker, json.dumps(report, ensure_ascii=False))

            proc = subprocess.run(
                [sys.executable, str(MODULE_PATH), "-", "--json", "--repo-root", str(root)],
                input=json.dumps(receipt), capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertNotIn("Traceback", proc.stderr + proc.stdout)
            self.assertNotIn(marker, proc.stdout)
            cli_report = json.loads(proc.stdout)
            self.assertEqual(cli_report["status"], "REJECTED")
            cli_codes = _error_codes(cli_report)
            self.assertIn("INVALID_LOCAL_DELIVERABLE_PATH", cli_codes)

            # The second deliverable's valid non-empty export is unaffected.
            self.assertNotIn("MISSING_LOCAL_DELIVERABLE_FILE", codes)
            self.assertNotIn("EMPTY_LOCAL_DELIVERABLE_FILE", codes)

    def test_local_export_path_with_unencodable_surrogate_is_rejected_not_raised(self) -> None:
        # FV1-INTERACTION-DESIGN-DEV-11 Codex reopen: a lone UTF-16 surrogate code
        # point (e.g. from a JSON escape such as \ud800 with no matching low
        # surrogate) makes Path.resolve() raise UnicodeEncodeError. The validator
        # must reject it as a structured finding without the raw value leaking into
        # the report, and the CLI must still emit a parseable JSON report instead of
        # crashing with UnicodeEncodeError while printing it.
        marker = "PRIVATE_TEST_MARKER"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["deliverables"][0]["path"] = f"exports/{marker}\ud800.txt"

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            finding = next(e for e in report["errors"] if e["code"] == "INVALID_LOCAL_DELIVERABLE_PATH")
            self.assertEqual(finding["location"], "deliverables[0].path")
            self.assertNotIn(marker, json.dumps(report, ensure_ascii=False))

            proc = subprocess.run(
                [sys.executable, str(MODULE_PATH), "-", "--json", "--repo-root", str(root)],
                input=json.dumps(receipt), capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertNotIn("Traceback", proc.stderr + proc.stdout)
            self.assertTrue(proc.stdout, "CLI must still emit a structured JSON report")
            self.assertNotIn(marker, proc.stdout)
            cli_report = json.loads(proc.stdout)
            self.assertEqual(cli_report["status"], "REJECTED")
            self.assertIn("INVALID_LOCAL_DELIVERABLE_PATH", _error_codes(cli_report))

    def test_external_link_requires_access_conditions_and_forbids_online_or_047_060_claims(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            ext = receipt["deliverables"][2]
            ext["url"] = "ftp://invalid.example/file"
            ext["access_conditions"] = "待提供"
            ext["reachability_verified"] = True
            receipt["v1_at_047_credited"] = True
            receipt["external_acceptance_claims"] = {"V1-AT-060": "passed"}

            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            codes = _error_codes(report)
            self.assertIn("INVALID_EXTERNAL_URL", codes)
            self.assertIn("PLACEHOLDER_VALUE", codes)
            self.assertIn("FORBIDDEN_EXTERNAL_ACCESS_ASSUMPTION", codes)
            self.assertIn("FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM", codes)
            self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
            self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])
            self.assertFalse(report["acceptance_boundaries"]["external_links_reachability_verified"])

    def test_rejects_non_boolean_acceptance_and_access_claim_flags_type_confusion(self) -> None:
        # FV1-INTERACTION-DESIGN-DEV-10: v1_at_047_credited / v1_at_060_credited (root),
        # external_acceptance_claims.<target>.credited (nested), and external_link
        # reachability_verified / claims_accessible_offline must all be validated with
        # isinstance(..., bool), not `value is True` alone. Previously, non-boolean
        # values such as the digit 1 or the string "true" passed through silently
        # (neither flagged as invalid nor as a forbidden claim) instead of being
        # structurally rejected with a located, dedicated error code.
        non_boolean_values = ["true", "false", 1, 0, None, {}, []]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Root-level v1_at_047_credited / v1_at_060_credited.
            for key in ("v1_at_047_credited", "v1_at_060_credited"):
                for bad_value in non_boolean_values:
                    with self.subTest(field=key, value=bad_value):
                        receipt = _make_complete_synthetic_receipt(self.baseline, root)
                        receipt[key] = bad_value
                        report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                        self.assertEqual(report["status"], "REJECTED")
                        codes = _error_codes(report)
                        self.assertIn("INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG", codes)
                        self.assertNotIn("FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM", codes)
                        located = [
                            err
                            for err in report["errors"]
                            if err["code"] == "INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG"
                        ]
                        self.assertEqual(len(located), 1)
                        self.assertEqual(located[0]["location"], key)
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
                        self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])

                        cli_codes = _error_codes(self._stdin_report(receipt, root, 1))
                        self.assertIn("INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG", cli_codes)
                        self.assertNotIn("FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM", cli_codes)

                # Boolean True must still hit the dedicated forbidden code (not the
                # type-confusion code); False and an omitted key keep the original
                # optional-field contract (no error, VALID_COMPLETE unaffected).
                true_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                true_receipt[key] = True
                true_report = vdr.validate_receipt(true_receipt, self.baseline, repo_root=root)
                self.assertEqual(true_report["status"], "REJECTED")
                true_codes = _error_codes(true_report)
                self.assertIn("FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM", true_codes)
                self.assertNotIn("INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG", true_codes)
                true_cli_codes = _error_codes(self._stdin_report(true_receipt, root, 1))
                self.assertIn("FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM", true_cli_codes)

                false_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                false_receipt[key] = False
                false_report = vdr.validate_receipt(false_receipt, self.baseline, repo_root=root)
                self.assertEqual(false_report["status"], "VALID_COMPLETE")
                self.assertEqual(false_report["errors"], [])
                self.assertEqual(self._stdin_report(false_receipt, root, 0)["status"], "VALID_COMPLETE")

                omitted_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                self.assertNotIn(key, omitted_receipt)
                omitted_report = vdr.validate_receipt(omitted_receipt, self.baseline, repo_root=root)
                self.assertEqual(omitted_report["status"], "VALID_COMPLETE")
                self.assertEqual(omitted_report["errors"], [])

            # 2. Nested external_acceptance_claims.<target>.credited.
            for target in ("V1-AT-047", "V1-AT-060"):
                for bad_value in non_boolean_values:
                    with self.subTest(target=target, value=bad_value):
                        receipt = _make_complete_synthetic_receipt(self.baseline, root)
                        receipt["external_acceptance_claims"] = {
                            target: {"status": "pending", "credited": bad_value}
                        }
                        report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                        self.assertEqual(report["status"], "REJECTED")
                        codes = _error_codes(report)
                        self.assertIn("INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG", codes)
                        self.assertNotIn("FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM", codes)
                        located = [
                            err
                            for err in report["errors"]
                            if err["code"] == "INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG"
                            and err["location"] == f"external_acceptance_claims.{target}.credited"
                        ]
                        self.assertEqual(len(located), 1)

                # Nested True must still hit forbidden; nested False/omitted with a
                # benign pending status keep passing (legal text status not regressed).
                true_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                true_receipt["external_acceptance_claims"] = {
                    target: {"status": "pending", "credited": True}
                }
                true_report = vdr.validate_receipt(true_receipt, self.baseline, repo_root=root)
                self.assertEqual(true_report["status"], "REJECTED")
                true_codes = _error_codes(true_report)
                self.assertIn("FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM", true_codes)
                self.assertNotIn("INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG", true_codes)

                false_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                false_receipt["external_acceptance_claims"] = {
                    target: {"status": "pending", "credited": False}
                }
                false_report = vdr.validate_receipt(false_receipt, self.baseline, repo_root=root)
                self.assertEqual(false_report["status"], "VALID_COMPLETE")
                self.assertEqual(false_report["errors"], [])

                omitted_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                omitted_receipt["external_acceptance_claims"] = {target: {"status": "pending"}}
                omitted_report = vdr.validate_receipt(omitted_receipt, self.baseline, repo_root=root)
                self.assertEqual(omitted_report["status"], "VALID_COMPLETE")
                self.assertEqual(omitted_report["errors"], [])

            # 3. External link deliverable's reachability_verified / claims_accessible_offline.
            for flag_key in ("reachability_verified", "claims_accessible_offline"):
                for bad_value in non_boolean_values:
                    with self.subTest(flag=flag_key, value=bad_value):
                        receipt = _make_complete_synthetic_receipt(self.baseline, root)
                        receipt["deliverables"][2][flag_key] = bad_value
                        report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                        self.assertEqual(report["status"], "REJECTED")
                        codes = _error_codes(report)
                        self.assertIn("INVALID_EXTERNAL_ACCESS_FLAG", codes)
                        self.assertNotIn("FORBIDDEN_EXTERNAL_ACCESS_ASSUMPTION", codes)
                        located = [
                            err for err in report["errors"] if err["code"] == "INVALID_EXTERNAL_ACCESS_FLAG"
                        ]
                        self.assertEqual(len(located), 1)
                        self.assertEqual(located[0]["location"], f"deliverables[2].{flag_key}")

                # True must still hit the existing forbidden-assumption code; False and
                # an omitted key keep passing (partial/complete deliveries not regressed).
                true_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                true_receipt["deliverables"][2][flag_key] = True
                true_report = vdr.validate_receipt(true_receipt, self.baseline, repo_root=root)
                self.assertEqual(true_report["status"], "REJECTED")
                true_codes = _error_codes(true_report)
                self.assertIn("FORBIDDEN_EXTERNAL_ACCESS_ASSUMPTION", true_codes)
                self.assertNotIn("INVALID_EXTERNAL_ACCESS_FLAG", true_codes)

                false_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                false_receipt["deliverables"][2][flag_key] = False
                false_report = vdr.validate_receipt(false_receipt, self.baseline, repo_root=root)
                self.assertEqual(false_report["status"], "VALID_COMPLETE")
                self.assertEqual(false_report["errors"], [])

                omitted_receipt = _make_complete_synthetic_receipt(self.baseline, root)
                self.assertNotIn(flag_key, omitted_receipt["deliverables"][2])
                omitted_report = vdr.validate_receipt(omitted_receipt, self.baseline, repo_root=root)
                self.assertEqual(omitted_report["status"], "VALID_COMPLETE")
                self.assertEqual(omitted_report["errors"], [])

    def test_external_url_rejects_missing_host_invalid_port_and_malformed_ipv6(self) -> None:
        bad_urls = [
            "https://:443/x",
            "https://example.org:99999/x",
            "https://[bad/x",
        ]
        for bad_url in bad_urls:
            with self.subTest(bad_url=bad_url), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["url"] = bad_url
                report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                self.assertEqual(report["status"], "REJECTED")
                self.assertIn("INVALID_EXTERNAL_URL", _error_codes(report))

    def test_external_url_malformed_values_do_not_raise_through_validate_receipt(self) -> None:
        malformed_urls = [
            "https://example.org:abc/x",  # non-numeric port
            "https://@/x",  # blank host
            "https://[::1/x",  # malformed IPv6 (missing closing bracket)
        ]
        for malformed_url in malformed_urls:
            with self.subTest(malformed_url=malformed_url), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["url"] = malformed_url
                report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                self.assertEqual(report["status"], "REJECTED")
                self.assertIn("INVALID_EXTERNAL_URL", _error_codes(report))

    def test_external_url_preserves_valid_http_https_port_and_bracketed_ipv6(self) -> None:
        good_urls = [
            "http://example.org/x",
            "https://example.org:8443/x",
            "https://[2001:db8::1]:8080/x",
        ]
        for good_url in good_urls:
            with self.subTest(good_url=good_url), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["url"] = good_url
                report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                self.assertEqual(report["status"], "VALID_COMPLETE")
                self.assertNotIn("INVALID_EXTERNAL_URL", _error_codes(report))

    def test_external_url_rejects_raw_control_del_and_lone_surrogate_chars(self) -> None:
        # FV1-INTERACTION-DESIGN-DEV-12: urlsplit() performs no character-class
        # validation, so a raw C0 control, DEL, or lone UTF-16 surrogate embedded in
        # the host or path previously slipped through _is_valid_external_url() as
        # "valid" and was then echoed verbatim into errors/external_links, which
        # crashed --json report serialisation downstream on the lone surrogate.
        bad_urls = [
            "https://evil.com/\x00after",  # NUL in path
            "https://ev\x00il.com/after",  # NUL in host
            "https://evil.com/path\x1bafter",  # ESC in path
            "https://evil.com/path\x7fafter",  # DEL in path
            "https://evil.com/\ud800after",  # lone high surrogate
            "https://evil.com/\udfffafter",  # lone low surrogate
        ]
        for bad_url in bad_urls:
            with self.subTest(bad_url=repr(bad_url)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["url"] = bad_url
                report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

                self.assertEqual(report["status"], "REJECTED")
                located = [
                    err for err in report["errors"] if err["code"] == "INVALID_EXTERNAL_URL"
                ]
                self.assertEqual(len(located), 1)
                self.assertEqual(located[0]["location"], "deliverables[2].url")
                # The raw (possibly dangerous) value must never be echoed back.
                self.assertNotIn("url", located[0].get("details", {}))
                self.assertNotIn(bad_url, located[0]["message"])

                self.assertEqual(len(report["external_links"]), 1)
                self.assertIsNone(report["external_links"][0]["url"])

                # Serialising with the same options as --json must not raise
                # UnicodeEncodeError (the original bug for the lone-surrogate case).
                json.dumps(report, ensure_ascii=False).encode("utf-8")

    def test_external_url_cli_rejects_control_and_surrogate_without_crash_or_echo(self) -> None:
        bad_urls = [
            "https://evil.com/\x00after",
            "https://evil.com/path\x1bafter",
            "https://evil.com/\ud800after",
        ]
        for bad_url in bad_urls:
            with self.subTest(bad_url=repr(bad_url)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["url"] = bad_url

                for extra_args in (["--json"], []):
                    proc = subprocess.run(
                        [sys.executable, str(MODULE_PATH), "-", "--repo-root", str(root), *extra_args],
                        input=json.dumps(receipt),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stdout + proc.stderr)
                    self.assertNotIn("UnicodeEncodeError", proc.stdout + proc.stderr)
                    self.assertTrue(proc.stdout, "CLI must still emit a structured report")

                proc_json = subprocess.run(
                    [sys.executable, str(MODULE_PATH), "-", "--repo-root", str(root), "--json"],
                    input=json.dumps(receipt),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                cli_report = json.loads(proc_json.stdout)
                self.assertEqual(cli_report["status"], "REJECTED")
                self.assertIn("INVALID_EXTERNAL_URL", _error_codes(cli_report))
                self.assertIsNone(cli_report["external_links"][0]["url"])

    def test_external_url_percent_encoded_and_plain_unicode_values_remain_valid(self) -> None:
        # Regression guard: percent-encoded literal text (not a raw control byte) and
        # ordinary non-ASCII Unicode in the path must keep their original VALID verdict.
        good_urls = [
            "https://example.org/path%00%1b%7f",
            "https://example.org/路徑/design",
        ]
        for good_url in good_urls:
            with self.subTest(good_url=good_url), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["url"] = good_url
                report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                self.assertEqual(report["status"], "VALID_COMPLETE")
                self.assertNotIn("INVALID_EXTERNAL_URL", _error_codes(report))
                self.assertEqual(report["external_links"][0]["url"], good_url)

    def test_access_conditions_rejects_lone_surrogate_without_crash_or_echo(self) -> None:
        # FV1-INTERACTION-DESIGN-DEV-13: access_conditions passed _check_required_text
        # (merely non-empty, non-placeholder) and was then echoed verbatim into
        # report["external_links"], so a lone UTF-16 surrogate code point (e.g. from a
        # JSON `\ud800` escape with no matching low surrogate) slipped through as
        # "valid" and crashed report serialisation downstream with UnicodeEncodeError.
        bad_values = [
            "合成存取條件\ud800孤立高代理碼",
            "合成存取條件\udfff孤立低代理碼",
        ]
        for bad_value in bad_values:
            with self.subTest(bad_value=repr(bad_value)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["access_conditions"] = bad_value
                report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

                self.assertEqual(report["status"], "REJECTED")
                located = [
                    err
                    for err in report["errors"]
                    if err["code"] == "INVALID_EXTERNAL_ACCESS_CONDITIONS"
                ]
                self.assertEqual(len(located), 1)
                self.assertEqual(located[0]["location"], "deliverables[2].access_conditions")
                # The raw (unencodable) value must never be echoed back.
                self.assertNotIn("access_conditions", located[0].get("details", {}))
                self.assertNotIn(bad_value, located[0]["message"])

                self.assertEqual(len(report["external_links"]), 1)
                self.assertIsNone(report["external_links"][0]["access_conditions"])

                # Serialising with the same options as --json must not raise
                # UnicodeEncodeError (the original bug for the lone-surrogate case).
                json.dumps(report, ensure_ascii=False).encode("utf-8")
                vdr.format_report_text(report).encode("utf-8")

    def test_access_conditions_cli_rejects_lone_surrogate_without_crash_in_text_and_json(
        self,
    ) -> None:
        bad_values = [
            "合成存取條件\ud800孤立高代理碼",
            "合成存取條件\udfff孤立低代理碼",
        ]
        for bad_value in bad_values:
            with self.subTest(bad_value=repr(bad_value)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["access_conditions"] = bad_value

                for extra_args in (["--json"], []):
                    proc = subprocess.run(
                        [sys.executable, str(MODULE_PATH), "-", "--repo-root", str(root), *extra_args],
                        input=json.dumps(receipt),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stdout + proc.stderr)
                    self.assertNotIn("UnicodeEncodeError", proc.stdout + proc.stderr)
                    self.assertTrue(proc.stdout, "CLI must still emit a structured report")

                proc_json = subprocess.run(
                    [sys.executable, str(MODULE_PATH), "-", "--repo-root", str(root), "--json"],
                    input=json.dumps(receipt),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                cli_report = json.loads(proc_json.stdout)
                self.assertEqual(cli_report["status"], "REJECTED")
                self.assertIn("INVALID_EXTERNAL_ACCESS_CONDITIONS", _error_codes(cli_report))
                self.assertIsNone(cli_report["external_links"][0]["access_conditions"])

    def test_access_conditions_legit_traditional_chinese_and_non_bmp_remain_valid(self) -> None:
        # Regression guard: legitimate Traditional Chinese text and an ordinary
        # non-BMP code point (a single valid code point in a Python str, not a raw
        # surrogate half) must keep their original VALID verdict and be echoed as-is.
        good_values = [
            "僅限具專案授權帳號於瀏覽器檢閱（合成範例，未連線驗證）",
            "僅限授權帳號 🎉 檢閱（含非 BMP 表情符號）",
        ]
        for good_value in good_values:
            with self.subTest(good_value=good_value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = _make_complete_synthetic_receipt(self.baseline, root)
                receipt["deliverables"][2]["access_conditions"] = good_value
                report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                self.assertEqual(report["status"], "VALID_COMPLETE")
                self.assertNotIn("INVALID_EXTERNAL_ACCESS_CONDITIONS", _error_codes(report))
                self.assertEqual(report["external_links"][0]["access_conditions"], good_value)

    def test_other_report_text_fields_with_lone_surrogate_do_not_crash_report(self) -> None:
        # FV1-INTERACTION-DESIGN-DEV-13 acceptance: a text field that is *not*
        # individually validated for character class (unlike url/access_conditions)
        # but is still echoed into the report's error details must not crash report
        # serialisation either. root-level spec_version mismatch echoes the raw
        # `actual` value into error["details"]; it must come back sanitised, not
        # raise UnicodeEncodeError, and not silently swap the mismatch verdict.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            receipt["spec_version"] = "合成版本\ud800孤立代理碼"
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            self.assertEqual(report["status"], "REJECTED")
            self.assertIn("SPEC_VERSION_MISMATCH", _error_codes(report))
            mismatch = [e for e in report["errors"] if e["code"] == "SPEC_VERSION_MISMATCH"]
            self.assertEqual(len(mismatch), 1)
            self.assertNotIn("\ud800", mismatch[0]["details"]["actual"])

            json.dumps(report, ensure_ascii=False).encode("utf-8")
            vdr.format_report_text(report).encode("utf-8")

    def test_rejects_verified_status_with_gaps_and_journey_missing_mapped_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_partial_synthetic_receipt(self.baseline, root)
            # Dishonestly mark a gap UI as reviewed and top-level review as reviewed.
            receipt["requirements"]["ui"][2]["review_status"] = "reviewed"
            receipt["review"]["status"] = "reviewed"
            # Mark J-01 covered even though UI-16/18/19/20 are gaps.
            receipt["requirements"]["journeys"][0] = {
                "id": "J-01",
                "status": "covered",
                "review_status": "reviewed",
                "deliverable_ids": ["D-SHARED"],
                "states_covered": ["happy-path"],
            }
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
            self.assertEqual(report["status"], "REJECTED")
            codes = _error_codes(report)
            self.assertIn("CANNOT_MARK_VERIFIED_WITH_GAPS", codes)
            self.assertIn("JOURNEY_REQUIRED_UI_MISSING", codes)

    # 7. Complete synthetic positive & partial delivery (one-to-many deliverables).
    def test_valid_complete_synthetic_receipt_with_one_to_many_deliverables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            self.assertEqual(report["status"], "VALID_COMPLETE")
            self.assertEqual(report["exit_code"], 0)
            self.assertTrue(report["synthetic"])
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["gaps"], [])
            self.assertEqual(report["coverage"]["ui"]["covered"], 23)
            self.assertEqual(report["coverage"]["journeys"]["covered"], 16)
            self.assertEqual(report["deliverables_summary"]["count"], 3)
            self.assertEqual(report["deliverables_summary"]["local_export_count"], 2)
            self.assertEqual(report["deliverables_summary"]["external_link_count"], 1)
            self.assertEqual(len(report["external_links"]), 1)
            self.assertFalse(report["external_links"][0]["reachability_verified"])
            self.assertFalse(report["acceptance_boundaries"]["network_access_performed"])
            self.assertFalse(report["acceptance_boundaries"]["external_links_reachability_verified"])
            self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
            self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])
            self.assertTrue(report["acceptance_boundaries"]["real_device_and_design_review_required"])

    def test_valid_partial_synthetic_receipt_preserves_per_item_statuses_and_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_partial_synthetic_receipt(self.baseline, root)
            report = vdr.validate_receipt(receipt, self.baseline, repo_root=root)

            self.assertEqual(report["status"], "PARTIAL")
            self.assertEqual(report["exit_code"], 3)
            self.assertTrue(report["synthetic"])
            self.assertEqual(report["errors"], [])
            ui_cov = report["coverage"]["ui"]
            j_cov = report["coverage"]["journeys"]
            self.assertEqual(ui_cov["covered"], 1)
            self.assertEqual(ui_cov["partial"], 1)
            self.assertEqual(ui_cov["gap"], 21)
            self.assertEqual(j_cov["gap"], 16)
            self.assertEqual(len(report["gaps"]), 38)
            gap_ids = {g["id"]: g["status"] for g in report["gaps"]}
            self.assertNotIn("UI-01", gap_ids)
            self.assertEqual(gap_ids["UI-02"], "partial")
            self.assertEqual(gap_ids["UI-23"], "gap")
            self.assertEqual(gap_ids["J-16"], "gap")
            self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
            self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])

    def _stdin_report(self, receipt: dict[str, Any], root: Path, expected_exit: int) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, str(MODULE_PATH), "-", "--json", "--repo-root", str(root)],
            input=json.dumps(receipt), capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, expected_exit, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["exit_code"], expected_exit)
        self.assertFalse(report["acceptance_boundaries"]["v1_at_047_credited"])
        self.assertFalse(report["acceptance_boundaries"]["v1_at_060_credited"])
        return report

    def test_explicit_mapping_must_match_both_directions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = _make_complete_synthetic_receipt(self.baseline, root)
            core = receipt["deliverables"][0]
            self.assertEqual(self._stdin_report(receipt, root, 0)["status"], "VALID_COMPLETE")
            core["requirements"].remove("UI-02")
            for report in (self._stdin_report(receipt, root, 1),
                           vdr.validate_receipt(receipt, self.baseline, repo_root=root)):
                self.assertEqual(report["status"], "REJECTED")
                mismatch = next(e for e in report["errors"] if e["code"] == "DELIVERABLE_REQUIREMENT_MISMATCH")
                self.assertEqual(mismatch["details"]["deliverable_id"], "D-CORE")
                self.assertEqual(mismatch["details"]["undeclared_requirements"], ["UI-02"])

            core["requirements"].append("UI-13")
            report = self._stdin_report(receipt, root, 1)
            mismatch = next(e for e in report["errors"] if e["code"] == "DELIVERABLE_REQUIREMENT_MISMATCH")
            self.assertEqual(mismatch["details"]["unreferenced_requirements"], ["UI-13"])
            self.assertEqual(mismatch["details"]["undeclared_requirements"], ["UI-02"])

            del core["requirements"]
            self.assertEqual(self._stdin_report(receipt, root, 0)["status"], "VALID_COMPLETE")

    def test_invalid_enum_containers_are_structured_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path, code in [
                (("delivery_state",), "INVALID_DELIVERY_STATE"),
                (("review", "status"), "INVALID_REVIEW_STATUS"),
                (("deliverables", 0, "kind"), "INVALID_DELIVERABLE_KIND"),
                (("requirements", "ui", 0, "status"), "INVALID_REQUIREMENT_STATUS"),
                (("requirements", "journeys", 0, "review_status"), "INVALID_ITEM_REVIEW_STATUS"),
            ]:
                for value in ([], {}):
                    with self.subTest(path=path, value=value):
                        receipt = _make_complete_synthetic_receipt(self.baseline, root)
                        target = receipt
                        for key in path[:-1]:
                            target = target[key]
                        target[path[-1]] = value
                        cli = self._stdin_report(receipt, root, 1)
                        direct = vdr.validate_receipt(receipt, self.baseline, repo_root=root)
                        for report in (cli, direct):
                            self.assertEqual(report["status"], "REJECTED")
                            self.assertIn(code, _error_codes(report))

    # 8. CLI end-to-end subprocess checks.
    def test_cli_end_to_end_exit_codes_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            dup_ui = _make_complete_synthetic_receipt(self.baseline, root)
            dup_ui["requirements"]["ui"][-1] = copy.deepcopy(dup_ui["requirements"]["ui"][0])
            dup_ui["deliverables"][1]["requirements"] = [
                r for r in dup_ui["deliverables"][1]["requirements"] if r != "UI-23"
            ]

            cross_sha = _make_complete_synthetic_receipt(self.baseline, root)
            cross_sha["deliverables"][0]["source_commit"] = SHA_B

            no_narrow = _make_complete_synthetic_receipt(self.baseline, root)
            del no_narrow["viewports"]["narrow"]

            pending = _make_honest_pending_receipt(self.baseline)
            complete = _make_complete_synthetic_receipt(self.baseline, root)
            partial = _make_partial_synthetic_receipt(self.baseline, root)

            cases = [
                ("dup-ui.json", dup_ui, 1, "REJECTED"),
                ("cross-sha.json", cross_sha, 1, "REJECTED"),
                ("no-narrow.json", no_narrow, 1, "REJECTED"),
                ("pending.json", pending, 2, "PENDING"),
                ("complete.json", complete, 0, "VALID_COMPLETE"),
                ("partial.json", partial, 3, "PARTIAL"),
            ]
            for filename, payload, expected_exit, expected_status in cases:
                with self.subTest(case=filename):
                    receipt_path = root / filename
                    receipt_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

                    proc_json = subprocess.run(
                        [sys.executable, str(MODULE_PATH), str(receipt_path), "--repo-root", str(root), "--json"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc_json.returncode, expected_exit, proc_json.stdout + proc_json.stderr)
                    parsed = json.loads(proc_json.stdout)
                    self.assertEqual(parsed["status"], expected_status)
                    self.assertFalse(parsed["acceptance_boundaries"]["v1_at_047_credited"])
                    self.assertFalse(parsed["acceptance_boundaries"]["v1_at_060_credited"])

                    proc_text = subprocess.run(
                        [sys.executable, str(MODULE_PATH), str(receipt_path), "--repo-root", str(root)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc_text.returncode, expected_exit, proc_text.stdout + proc_text.stderr)
                    self.assertIn(expected_status, proc_text.stdout)
                    self.assertIn("不認列 V1-AT-047／V1-AT-060", proc_text.stdout)


if __name__ == "__main__":
    unittest.main()
