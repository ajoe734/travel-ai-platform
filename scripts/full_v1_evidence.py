"""FV1-ACCEPT 離線缺件清單。執行 python3 scripts/full_v1_evidence.py SHA rows.json。

rows.json 是陣列。每列含 id、candidate_sha、case（完整 pytest nodeid）、
entry、environment、data_source、expected（矩陣原文）、observed、status、
receipt（相對於清單的 JSON 路徑）。未執行與外部待驗可先只填 id 和 status。
收據以 candidate_sha、run_id（可追查的執行識別）、log（既有 pytest -v
輸出文字，不含 CI 時間前綴）封裝，可供多列共用。保留原始執行紀錄，不需重跑或改寫。
059 另需供應商測試或正式環境收據的 account_scope 和 operations。

退出 0 僅表示同版逐列證據齊備，1 表示有缺件，2 表示輸入無法解析。
離線工具不驗證收據來源真偽或判讀業務語意。原卡仍須獨審觀察結果、
資料庫、模擬呼叫次數與外部操作證據，不能以此清單判定發布。
"""
import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md"
INDEX = ROOT / "docs/verification/full-v1-traceability.json"
STATUSES = ("passed", "failed", "skipped", "not_run", "external_pending")
RESULT = re.compile(
    r"^(?P<case>\S+?\.py::.+?) +(?P<result>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)"
    r"(?: +\(.*\))?(?: +\[ *\d+%\])? *$"
)


def present(value):
    return isinstance(value, str) and bool(value.strip())


def read_matrix(path=MATRIX, index=INDEX):
    matrix = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) < 2 or not cells[1].startswith("V1-AT-"):
            continue
        key = cells[1]
        if len(cells) != 9 or key in matrix or not cells[3] or not cells[4]:
            raise ValueError(f"矩陣重複或欄位不完整 {key}")
        matrix[key] = {"features": cells[2].split("、"), "expected": cells[4]}
    if set(matrix) != {f"V1-AT-{n:03}" for n in range(1, 61)}:
        raise ValueError("矩陣編號缺漏或未知")
    # #23 的索引在基準 dev 尚未合併。存在時沿用歸屬，不能用它推定通過。
    if index.exists():
        owners = json.loads(index.read_text(encoding="utf-8"))["acceptance"]
        if not isinstance(owners, dict) or owners.keys() != matrix.keys():
            raise ValueError("歸屬索引編號不符")
        for key, spec in matrix.items():
            owner = owners[key]
            if not isinstance(owner, dict) or owner.get("features") != spec["features"]:
                raise ValueError(f"歸屬索引功能群不符 {key}")
            tasks = owner.get("tasks")
            if not isinstance(tasks, list) or not tasks or not all(map(present, tasks)):
                raise ValueError(f"歸屬索引缺少任務 {key}")
            spec["tasks"] = tasks
    return matrix


def read_receipt(path, sha):
    if not path.is_file():
        raise ValueError("receipt_missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not present(data.get("run_id")):
        raise ValueError("invalid_receipt")
    if data.get("candidate_sha") != sha:
        raise ValueError("receipt_sha_mismatch")
    if not present(data.get("log")):
        raise ValueError("missing_log")
    results = defaultdict(list)
    for line in data["log"].splitlines():
        match = RESULT.fullmatch(line.strip())
        if match:
            results[match["case"]].append(match["result"])
    return data, results


def check_row(row, spec, sha, directory, cache):
    status = row.get("status")
    if status not in STATUSES:
        return "not_run", ["invalid_status"]
    if status in ("not_run", "external_pending"):
        return status, [status]

    issues = [f"missing_{field}" for field in
              ("case", "entry", "environment", "data_source", "expected", "receipt")
              if not present(row.get(field))]
    if row.get("candidate_sha") != sha:
        issues.append("candidate_sha_mismatch")
    if row.get("expected") != spec["expected"]:
        issues.append("expected_mismatch")
    if issues:
        return "not_run", issues

    try:
        path = (directory / row["receipt"]).resolve()
        if not path.is_relative_to(directory) or Path(row["receipt"]).is_absolute():
            return "not_run", ["invalid_receipt_path"]
        if path not in cache:
            cache[path] = read_receipt(path, sha)
        receipt, results = cache[path]
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError):
        return "not_run", ["unreadable_receipt"]
    except ValueError as exc:
        return "not_run", [str(exc)]

    for field in ("environment", "data_source", "entry"):
        if field in receipt and receipt[field] != row[field]:
            return "not_run", [f"{field}_mismatch"]
    outcomes = results.get(row["case"], [])
    if len(outcomes) != 1:
        return "not_run", ["ambiguous_result" if outcomes else "missing_result"]
    actual = {"PASSED": "passed", "SKIPPED": "skipped", "XFAIL": "skipped"}.get(
        outcomes[0], "failed")
    if actual != "skipped" and not present(row.get("observed")):
        issues.append("missing_observed")
    if actual != status:
        issues.append("status_mismatch")
        if actual == "passed":
            return status, issues
    if actual != "passed":
        return actual, issues + [actual]
    if issues:
        return "not_run", issues
    if row["id"] == "V1-AT-059":
        operations = receipt.get("operations")
        if (row["environment"] not in ("supplier_test", "production")
                or receipt.get("environment") != row["environment"]
                or not present(receipt.get("account_scope"))
                or not isinstance(operations, list) or not operations
                or not all(map(present, operations))):
            return "external_pending", ["missing_external_scope"]
    return "passed", []


def audit(rows, sha, directory, matrix):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("需完整候選 SHA")
    if not isinstance(rows, list):
        raise ValueError("清單需為 JSON 陣列")
    grouped = defaultdict(list)
    cases = Counter()
    errors = []
    for position, row in enumerate(rows, 1):
        key = row.get("id") if isinstance(row, dict) else None
        if not present(key) or key not in matrix:
            errors.append({"row": position, "unknown_id": key})
            continue
        grouped[key].append(row)
        if present(row.get("case")) and row.get("status") in ("passed", "failed", "skipped"):
            cases[row["case"]] += 1

    cache = {}
    counts = dict.fromkeys(STATUSES, 0)
    gaps = []
    directory = directory.resolve()
    for key, spec in matrix.items():
        claims = grouped[key]
        if len(claims) != 1:
            status, issues = "not_run", ["duplicate_id" if claims else "missing_id"]
        else:
            row = claims[0]
            status, issues = check_row(row, spec, sha, directory, cache)
            if present(row.get("case")) and cases[row["case"]] > 1:
                status = "not_run"
                issues.append("duplicate_case")
        counts[status] += 1
        if issues:
            gaps.append({"id": key, **spec, "status": status, "issues": issues})
    return {"candidate_sha": sha, "complete": not errors and not gaps,
            "counts": counts, "gaps": gaps, "errors": errors}


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sha")
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        rows = json.loads(args.manifest.read_text(encoding="utf-8"))
        report = audit(rows, args.sha, args.manifest.parent, read_matrix())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
