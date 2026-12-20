"""FV1-EXECUTION 接回點：查核與補償須保留可追溯的操作證據（SD §3）。"""
import pytest

from connectors.fixtures import FIXED_NOW
from connectors.types import Failed, Pending, SideEffectDisposition, Unknown

INVALID_REFS = [None, "", " \t\n　", True, 42, b"ref", ["ref"]]


@pytest.fixture(params=["FAILED", "PENDING"])
def operation(request):
    if request.param == "FAILED":
        return lambda refs: Failed("DECLINED", "已拒絕", False, SideEffectDisposition.NOT_APPLIED,
                                   refs, FIXED_NOW)
    return lambda refs: Pending("ref", "token", "REVIEW", refs, FIXED_NOW)


@pytest.mark.parametrize("refs", ["proof", b"proof", None, [], ["proof"], {"proof"}, {"proof": 1},
                                  *(("proof", ref) for ref in INVALID_REFS)])
def test_operation_rejects_malformed_evidence(operation, refs):
    with pytest.raises(ValueError, match="evidence_refs"):
        operation(refs)


@pytest.mark.parametrize("refs", [(), (" 證據:B　", "proof:A", "proof:A")])
def test_operation_preserves_optional_evidence(operation, refs):
    assert operation(refs).evidence_refs == refs


@pytest.mark.parametrize("ref", INVALID_REFS)
def test_unknown_requires_dispatch_evidence(ref):
    with pytest.raises(ValueError, match="dispatch_evidence_ref"):
        Unknown("token", "RESPONSE_LOST", ref, FIXED_NOW)


@pytest.mark.parametrize("disposition", ["UNKNOWN", None, "", "other", " REVERSED ", 1, []])
def test_failed_rejects_undefined_disposition(disposition):
    with pytest.raises(ValueError, match="side_effect_disposition"):
        Failed("DECLINED", "已拒絕", False, disposition, ("proof",), FIXED_NOW)


@pytest.mark.parametrize("ref", INVALID_REFS)
def test_reversed_requires_compensation_reference(ref):
    with pytest.raises(ValueError, match="compensation_ref"):
        Failed("ROLLED_BACK", "已補償", False, SideEffectDisposition.REVERSED,
               ("original-effect",), FIXED_NOW, compensation_ref=ref)


def test_serialized_reversed_cannot_bypass_compensation_check():
    with pytest.raises(ValueError, match="compensation_ref"):
        Failed("ROLLED_BACK", "已補償", False, "REVERSED", ("original-effect",), FIXED_NOW)


def test_unknown_preserves_opaque_references():
    token, dispatch = " 查核:Ab/01　", " 派送:Ab/01　"
    result = Unknown(token, "RESPONSE_LOST", dispatch, FIXED_NOW)
    assert result.reconciliation_token == token
    assert result.dispatch_evidence_ref == dispatch


@pytest.mark.parametrize("disposition", [SideEffectDisposition.REVERSED, "REVERSED"])
def test_reversed_preserves_original_effect_and_compensation(disposition):
    compensation = " 補償:Ab/01　"
    result = Failed("ROLLED_BACK", "已補償", False, disposition,
                    ("original-effect",), FIXED_NOW, compensation_ref=compensation)
    assert result.side_effect_disposition is disposition
    assert result.evidence_refs == ("original-effect",)
    assert result.compensation_ref == compensation


def test_not_applied_needs_no_compensation():
    result = Failed("DECLINED", "已拒絕", False, SideEffectDisposition.NOT_APPLIED, (), FIXED_NOW)
    assert result.side_effect_disposition is SideEffectDisposition.NOT_APPLIED
    assert result.compensation_ref is None
