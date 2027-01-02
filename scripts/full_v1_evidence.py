"""FV1-ACCEPT 離線缺件清單。執行 python3 scripts/full_v1_evidence.py SHA rows.json。

rows.json 是陣列。每列含 id、candidate_sha、case（完整 pytest nodeid）、
entry、environment、data_source、expected（矩陣原文）、observed、status、
receipt（相對於清單的 JSON 路徑）。未執行與外部待驗可先只填 id 和 status。
receipt 若為 .log/.txt 的 CI 原始紀錄，改由紀錄內 actions/checkout 的
`git log -1 --format=%H` 取得檢出版本（去時間前綴；缺少、多個不同或無法判定即不認列），
並要求該列帶 run_id、run_attempt、job 綁定；原始檔不改寫，報告附 sha256。
相同原始位元組即使分存多檔也須綁定同一執行，否則所有矛盾列均不認列。
收據以 candidate_sha、run_id（可追查的執行識別）、log（既有 pytest -v
輸出文字，不含 CI 時間前綴）封裝，可供多列共用。保留原始執行紀錄，不需重跑或改寫。
清單可省略執行識別。任一方明列的 run_id、job 須為非空白字串，
run_attempt 須為正整數或無前導零的正整數字串。雙方明列時須逐欄相符。
每份 JSON 的 log 對應單一工作。收據省略 run_attempt 或 job 時，
原始位元組摘要相同的收據（即使分存不同路徑）之清單列明列的有效值須逐欄一致。
059 另需供應商測試或正式環境收據的 非空 account_scope。
operations 陣列必須恰含 read、write、verify、transfer 各一次，順序不限。
缺項逐一列為 missing_operation_<名稱>，重複、未知或格式錯誤亦保留 external_pending。
047 需 device_test 或 production 的實機資料來源。清單與收據的 data_source
必須（去除首尾空白、壓縮空白及不分大小寫後）完全等於 physical device、physical
mobile device、physical phone device、physical device interaction、實機或實機操作；
兩者必須一致。以及收據的
external_evidence: ["mobile_device"]；060 同樣需實機環境與
external_evidence: ["physical_keyboard", "zoom", "no_audio"]。同一收據可
同時保存兩列的外證；缺項或模擬成功均保留 external_pending。
歸屬索引、清單與 JSON 收據的每個物件內欄位名稱須唯一。重複時拒絕該份輸入。
三者均拒絕未加引號的 NaN、Infinity、-Infinity，包含巢狀欄位。
所有 JSON 鍵與字串值均拒絕未配對的 Unicode 代理碼，合法代理對照常解析。

報告 rows 依 V1 矩陣及 unified_conversation.acceptance 列出每項 status、issues，
並保留 spec_source；核對一致的執行另附 evidence（不含日誌）。
evidence.raw_sha256 核對收據原始位元組，同行 manifest_row_sha256 核對清單申報。
後者取上述 10 欄及 run_id、run_attempt、job 中實際存在的原值，依鍵排序，
以 json.dumps 的 ensure_ascii=True、separators=(",", ":") 編碼成 UTF-8 再算 SHA-256。
退出 0 僅表示同版逐列證據齊備，1 表示有缺件，2 表示輸入無法解析。
離線工具不驗證收據來源真偽或判讀業務語意。原卡仍須獨審觀察結果、
資料庫、模擬呼叫次數與外部操作證據，不能以此清單判定發布。
"""
import argparse
import ast
import hashlib
import json
import math
import re
import shlex
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md"
INDEX = ROOT / "docs/verification/full-v1-traceability.json"
DEFAULT_TEMPLATE = ROOT / "docs/verification/full-v1-evidence/release-541bb21/rows.json"
DEFAULT_SCENARIOS = ROOT / "docs/verification/full-v1-evidence/cross-channel/scenarios.json"
DEFAULT_REPO = "ajoe734/travel-ai-platform"
DEFAULT_WORKFLOW = "repository-validation.yml"
# 這些事件的 head_sha 是分支 head，實際檢出的卻是與 base 合併後的提交或 base。
PR_EVENTS = (
    "pull_request",
    "pull_request_target",
    "pull_request_review",
    "pull_request_review_comment",
)
EXTERNAL_ONLY_IDS = frozenset({"V1-AT-047", "V1-AT-059", "V1-AT-060"})
EXTERNAL_OPERATIONS = ("read", "write", "verify", "transfer")
DEVICE_EVIDENCE = {
    "V1-AT-047": ("mobile_device",),
    "V1-AT-060": ("physical_keyboard", "zoom", "no_audio"),
}
DEVICE_ENVIRONMENTS = ("device_test", "production")
PHYSICAL_DEVICE_SOURCES = frozenset({
    "physical device",
    "physical mobile device",
    "physical phone device",
    "physical device interaction",
    "實機",
    "實機操作",
})
STATUSES = ("passed", "failed", "skipped", "not_run", "external_pending")
PYTEST_RESULT = re.compile(r"(?<!\S)(?P<result>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?=$|\s)")
PYTEST_PROGRESS = re.compile(r"\s+\[\s*\d+%\]\s*$")
PREFIX = re.compile(r"^(?:\ufeff)?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
RUN_GROUP = re.compile(r"^##\[group\]Run\s+", re.IGNORECASE)
CHECKOUT_GROUP = re.compile(r"actions/checkout(?=@|\s|$)", re.IGNORECASE)
GIT_CMD = re.compile(r"^\[command\](?:/\S+/)?git\s+")
CHECKOUT_QUERY = re.compile(r"(?:-C\s+\.\s+)?log -1 --format=(?:%H|'%H')")
FULL_SHA = re.compile(r"(?P<quote>'?)(?P<sha>[0-9a-f]{40})(?P=quote)")
RAW_SUFFIXES = (".log", ".txt")
BINDING_FIELDS = ("run_id", "run_attempt", "job")
MANIFEST_FIELDS = ("id", "candidate_sha", "case", "entry", "environment", "data_source",
                   "expected", "observed", "status", "receipt", *BINDING_FIELDS)


def manifest_row_sha256(row):
    claim = {key: row[key] for key in MANIFEST_FIELDS if key in row}
    encoded = json.dumps(claim, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def present(value):
    return isinstance(value, str) and bool(value.strip())


def is_physical_device_source(value):
    """只接受完整、正向且可稽核的實機來源聲明。"""
    return present(value) and " ".join(value.split()).casefold() in PHYSICAL_DEVICE_SOURCES


def read_matrix(path=MATRIX, index=INDEX, *, require_index=False):
    matrix = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) < 2 or not cells[1].startswith("V1-AT-"):
            continue
        key = cells[1]
        if len(cells) != 9 or key in matrix or not cells[3] or not cells[4]:
            raise ValueError(f"矩陣重複或欄位不完整 {key}")
        matrix[key] = {"features": cells[2].split("、"), "expected": cells[4]}
    v1_ids = {f"V1-AT-{n:03}" for n in range(1, 61)}
    if set(matrix) != v1_ids:
        raise ValueError("矩陣編號缺漏或未知")
    for spec in matrix.values():
        spec["spec_source"] = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
    # 裸矩陣讀取可不帶歸屬索引，供既有歸屬相容性檢查使用；正式入口
    # 則必須同時讀取 V1 與 UCV 的完整索引，不能把前 60 項當成完整驗收。
    if require_index and not index.exists():
        raise ValueError("正式驗收缺少跨渠道驗收索引")
    if index.exists():
        document = parse_evidence_json(index.read_bytes())
        owners = document["acceptance"]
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
        try:
            conversation = document["unified_conversation"]["acceptance"]
        except (KeyError, TypeError) as exc:
            raise ValueError("缺少跨渠道驗收索引") from exc
        ucv_ids = {f"UCV-AT-{n:03}" for n in range(1, 13)}
        if not isinstance(conversation, dict) or set(conversation) != ucv_ids:
            raise ValueError("跨渠道驗收編號缺漏或未知")
        source = f"{str(index.relative_to(ROOT)) if index.is_relative_to(ROOT) else index}:unified_conversation.acceptance"
        for key in sorted(conversation):
            spec = conversation[key]
            if (not isinstance(spec, dict)
                    or not isinstance(spec.get("features"), list)
                    or not spec["features"] or not all(map(present, spec["features"]))
                    or not present(spec.get("scenario"))
                    or not present(spec.get("expected"))
                    or not isinstance(spec.get("definitions"), list)
                    or not spec["definitions"] or not all(map(present, spec["definitions"]))):
                raise ValueError(f"跨渠道驗收欄位不完整 {key}")
            matrix[key] = {"features": spec["features"], "scenario": spec["scenario"],
                           "expected": spec["expected"], "definitions": spec["definitions"],
                           "spec_source": source}
    if require_index and set(matrix) != v1_ids | ucv_ids:
        raise ValueError("正式驗收編號缺漏或未知")
    return matrix


def checkout_query(line):
    """回傳 True（可核實）、False（不支援的 log）或 None（其他命令）。"""
    git = GIT_CMD.match(line)
    if not git:
        return None
    args = line[git.end():]
    if CHECKOUT_QUERY.fullmatch(args):
        return True
    # 只讀至子命令，避免把 fetch 的分支名或 config 的值 log 當作查詢。
    tokens = shlex.shlex(args, posix=True)
    tokens.whitespace_split = True
    tokens.commenters = ""
    try:
        for token in tokens:
            if token in ("-C", "-c", "--git-dir", "--work-tree", "--namespace",
                         "--super-prefix", "--config-env"):
                next(tokens, None)
            elif not token.startswith("-"):
                return False if token == "log" else None
    except ValueError:
        # 全域選項引號不完整，無法可靠切分後續查詢。
        if "log" in args.split():
            return False
    return None


def parse_ci_log(text):
    """解析 GitHub Actions 原始紀錄：去時間前綴與 ANSI，逐次判定 checkout 步驟。

    每個 `##[group]Run actions/checkout` 開始一個檢出步驟，範圍到下一個 `##[group]Run ` 步驟
    （含其他檢出）或檔尾；`Checking out the ref` 等子群組先結束、之後才輸出
    `git log -1 --format=%H` 的原格式亦屬同一步驟。步驟內每個 git log 命令都須緊接完整 40 位 SHA，
    步驟內沒有任何 git log 命令或輸出不完整者記為 None（無法核實，呼叫端拒絕）。
    步驟外的一般 git log 不算。回傳的文字自首次有效檢出之後起，保留其後各同版區段的結果（異版由呼叫端拒絕）。
    回傳 (文字, 依序出現的檢出 SHA，無法核實者為 None)。"""
    lines = [ANSI.sub("", PREFIX.sub("", line, count=1)).rstrip("\r")
             for line in text.splitlines()]
    checkouts = []
    first_end = None
    number = 0
    while number < len(lines):
        header = lines[number].strip()
        run = RUN_GROUP.match(header)
        head = run and CHECKOUT_GROUP.match(header, run.end())
        if not head:
            number += 1
            continue
        # 先辨識 action，再驗證 ref，避免格式錯誤的檢出被當成其他步驟。
        bad_ref = not re.fullmatch(r"@\S+", header[head.end():])
        end = next((i for i in range(number + 1, len(lines))
                    if RUN_GROUP.match(lines[i].strip())), len(lines))
        step_found = []
        pos = number + 1
        while pos < end:
            line = lines[pos].strip()
            query = checkout_query(line)
            if query is not None:
                # 不支援的參數也算一次檢出嘗試，不能沿用同一步驟的其他 SHA。
                if not query:
                    step_found.append(None)
                    pos += 1
                    continue
                nxt = pos + 1
                while nxt < end and not lines[nxt].strip():
                    nxt += 1
                found = FULL_SHA.fullmatch(lines[nxt].strip()) if nxt < end else None
                step_found.append(found["sha"] if found else None)
                if first_end is None and not bad_ref:
                    first_end = nxt if found else pos
                pos = nxt + 1 if found else pos + 1
            else:
                pos += 1
        checkouts.extend([None] if bad_ref else step_found or [None])
        number = end
    if first_end is None:
        return "\n".join(lines), checkouts
    return "\n".join(lines[first_end + 1:]), checkouts


def normalize_binding_field(field, value):
    if field != "run_attempt":
        return value.strip() if present(value) else None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    attempt = str(value).strip()
    return attempt if re.fullmatch(r"[1-9][0-9]*", attempt, re.ASCII) else None


def normalize_binding(row):
    return {field: normalize_binding_field(field, row.get(field)) for field in BINDING_FIELDS}


def read_raw_receipt(raw, binding):
    log, checkouts = parse_ci_log(raw.decode("utf-8"))
    if not checkouts:
        raise ValueError("missing_checkout_sha")
    if None in checkouts or len(set(checkouts)) != 1:
        raise ValueError("ambiguous_checkout_sha")
    data = dict(candidate_sha=checkouts[0], log=log,
                checkout_count=len(checkouts), **binding)
    return data


def parse_evidence_json(raw):
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate_json_field")
            obj[key] = value
        return obj

    def reject_constant(_token):
        raise ValueError("invalid_json_constant")

    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                              parse_constant=reject_constant)
    except RecursionError:
        raise ValueError("invalid_json_depth") from None
    # 原始 UTF-8 合法仍可能含跳脫的孤立代理碼。解析後合法代理對已合為單一字元。
    # 指數溢位的數字字面量（如 1e999）屬合法 JSON 數字語法，不會呼叫
    # parse_constant，需在解析後統一檢查非有限浮點值，與顯式常數同一分類。
    pending = [document]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("invalid_json_unicode") from None
        elif isinstance(value, float) and not math.isfinite(value):
            raise ValueError("invalid_json_constant")
    return document


def is_pytest_nodeid(case):
    """pytest -v 的 nodeid 結構；參數 ID 原樣保留，包括其中的 `]`。"""
    if "[" in case:
        base, _parameter = case.split("[", 1)
        if not case.endswith("]"):
            return False
    else:
        base = case
    parts = base.split("::")
    return (
        len(parts) >= 2
        and parts[0].endswith(".py")
        and not any(character.isspace() for character in base)
        and all(part.isidentifier() for part in parts[1:])
    )


def is_pytest_result_tail(tail):
    """只接受 pytest 的空白／單一 reason 括號，以及最多一次行尾進度。"""
    tail = PYTEST_PROGRESS.sub("", tail)
    stripped = tail.strip()
    return not stripped or (
        tail[:1].isspace() and stripped.startswith("(") and stripped.endswith(")")
    )


def parse_pytest_result(line):
    """讀取一行 pytest -v 結果，不把參數 ID 或略過原因內的結果詞當成結果。

    pytest 將可包含空白、結果詞與不平衡括號的參數 ID 原樣輸出；SKIPPED/XFAIL
    的原因也可含結果詞、括號或百分比。列舉每一個結果詞，僅接受其前綴恰為
    pytest nodeid 的唯一切分，避免將 ID／原因中的詞誤認為結果。
    """
    text = line.strip()
    outcomes = []
    for match in PYTEST_RESULT.finditer(text):
        case = text[:match.start()].rstrip()
        if is_pytest_nodeid(case) and is_pytest_result_tail(text[match.end():]):
            outcomes.append((case, match["result"]))
    return outcomes[0] if len(outcomes) == 1 else None


def read_receipt(path, sha, binding=None):
    if not path.is_file():
        raise ValueError("receipt_missing")
    is_raw = path.suffix.lower() in RAW_SUFFIXES
    raw = path.read_bytes()
    data = read_raw_receipt(raw, binding or {}) if is_raw else parse_evidence_json(raw)
    if not isinstance(data, dict) or not present(data.get("run_id")):
        raise ValueError("invalid_receipt")
    if data.get("candidate_sha") != sha:
        raise ValueError("receipt_sha_mismatch")
    if not present(data.get("log")):
        raise ValueError("missing_log")
    data["raw_sha256"] = hashlib.sha256(raw).hexdigest()
    results = defaultdict(list)
    for line in data["log"].splitlines():
        outcome = parse_pytest_result(line)
        if outcome:
            case, result = outcome
            results[case].append(result)
    return data, results, is_raw


def prepare_receipt(row, sha, directory, cache, bindings, json_claims):
    """原始日誌與 JSON 都依原始位元組摘要收集缺省執行識別。"""
    if row.get("status") not in ("passed", "failed", "skipped") or not present(row.get("receipt")):
        return None, []
    try:
        path = (directory / row["receipt"]).resolve()
        if not path.is_relative_to(directory) or Path(row["receipt"]).is_absolute():
            return None, ["invalid_receipt_path"]
        binding = None
        if path.suffix.lower() in RAW_SUFFIXES:
            binding = normalize_binding(row)
            missing = [f"missing_{field}" for field, value in binding.items() if value is None]
            if missing:
                return None, missing
        if path not in cache:
            cache[path] = read_receipt(path, sha, binding)
        if binding is not None:
            digest = cache[path][0]["raw_sha256"]
            bindings[digest].add(tuple(binding[f] for f in BINDING_FIELDS))
        else:
            receipt = cache[path][0]
            digest = receipt["raw_sha256"]
            for field in BINDING_FIELDS:
                if field in row and field not in receipt:
                    value = normalize_binding_field(field, row[field])
                    if value is not None:
                        json_claims[digest, field].add(value)
        return path, []
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError):
        return None, ["unreadable_receipt"]
    except ValueError as exc:
        return None, [str(exc)]


def check_row(row, spec, sha, prepared, cache, bindings, json_claims, directory):
    status = row.get("status")
    if status not in STATUSES:
        return "not_run", ["invalid_status"], None
    if status in ("not_run", "external_pending"):
        return status, [status], None

    issues = [f"missing_{field}" for field in
              ("case", "entry", "environment", "data_source", "expected", "receipt")
              if not present(row.get(field))]
    if row.get("candidate_sha") != sha:
        issues.append("candidate_sha_mismatch")
    if row.get("expected") != spec["expected"]:
        issues.append("expected_mismatch")
    if issues:
        return "not_run", issues, None

    path, receipt_issues = prepared
    if receipt_issues:
        return "not_run", receipt_issues, None
    receipt, results, is_raw = cache[path]
    if is_raw and len(bindings[receipt["raw_sha256"]]) > 1:
        return "not_run", ["conflicting_receipt_binding"], None

    if not is_raw:
        for field in BINDING_FIELDS:
            values = [normalize_binding_field(field, source[field])
                      for source in (row, receipt) if field in source]
            if None in values or len(set(values)) > 1:
                issues.append(f"{field}_mismatch")
            elif field in row and len(json_claims.get((receipt["raw_sha256"], field), ())) > 1:
                issues.append(f"conflicting_{field}")
        if issues:
            return "not_run", issues, None

    for field in ("environment", "data_source", "entry"):
        if field in receipt and receipt[field] != row[field]:
            return "not_run", [f"{field}_mismatch"], None
    outcomes = results.get(row["case"], [])
    if len(outcomes) != 1:
        return "not_run", ["ambiguous_result" if outcomes else "missing_result"], None
    actual = {"PASSED": "passed", "SKIPPED": "skipped", "XFAIL": "skipped"}.get(
        outcomes[0], "failed")
    if actual != "skipped" and not present(row.get("observed")):
        issues.append("missing_observed")
    if actual != status:
        issues.append("status_mismatch")
        if actual == "passed":
            return status, issues, None
    if actual != "passed" and issues:
        return actual, issues + [actual], None
    if issues:
        return "not_run", issues, None
    if actual == "passed" and row["id"] == "V1-AT-059":
        if (row["environment"] not in ("supplier_test", "production")
                or receipt.get("environment") != row["environment"]
                or not present(receipt.get("account_scope"))):
            issues.append("missing_external_scope")
        operations = receipt.get("operations")
        valid_list = isinstance(operations, list)
        if not valid_list:
            operations = []
        counts = Counter(op for op in operations if op in EXTERNAL_OPERATIONS)
        issues.extend(f"missing_operation_{op}" for op in EXTERNAL_OPERATIONS if not counts[op])
        issues.extend(f"duplicate_operation_{op}" for op in EXTERNAL_OPERATIONS if counts[op] > 1)
        if not valid_list:
            issues.append("invalid_operations")
        elif sum(counts.values()) != len(operations):
            issues.append("invalid_operation")
        if issues:
            return "external_pending", issues, None

    if actual == "passed" and row["id"] in DEVICE_EVIDENCE:
        if (row["environment"] not in DEVICE_ENVIRONMENTS
                or receipt.get("environment") != row["environment"]):
            issues.append("missing_external_device_environment")
        # 自由文字「不是 mock」或包含「實機」的敘述不足以證明實機；清單與
        # 收據都必須使用 PHYSICAL_DEVICE_SOURCES 的完整、正向來源聲明。
        if not (is_physical_device_source(row["data_source"])
                and is_physical_device_source(receipt.get("data_source"))):
            issues.append("missing_external_device_source")
        evidence = receipt.get("external_evidence")
        valid_list = isinstance(evidence, list)
        if not valid_list:
            evidence = []
        required = DEVICE_EVIDENCE[row["id"]]
        allowed = {item for values in DEVICE_EVIDENCE.values() for item in values}
        counts = Counter(item for item in evidence if isinstance(item, str) and item in required)
        issues.extend(f"missing_external_evidence_{item}" for item in required if not counts[item])
        issues.extend(f"duplicate_external_evidence_{item}" for item in required if counts[item] > 1)
        if not valid_list:
            issues.append("invalid_external_evidence")
        elif any(not isinstance(item, str) or item not in allowed for item in evidence):
            issues.append("invalid_external_evidence")
        if issues:
            return "external_pending", issues, None

    source = {"receipt": str(path.relative_to(directory)), "candidate_sha": receipt["candidate_sha"],
              "raw_sha256": receipt["raw_sha256"]}
    for field in BINDING_FIELDS:
        if field in receipt or field in row:
            source[field] = normalize_binding_field(field, receipt.get(field, row.get(field)))
    if is_raw:
        source["checkout_count"] = receipt["checkout_count"]
    return actual, [] if actual == "passed" else [actual], source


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

    directory = directory.resolve()
    cache = {}
    bindings = defaultdict(set)
    json_claims = defaultdict(set)
    prepared = {}
    for key, claims in grouped.items():
        for row in claims:
            source = prepare_receipt(row, sha, directory, cache, bindings, json_claims)
            if len(claims) == 1:
                prepared[key] = source
    results = []
    raw_receipts = {}
    for key, spec in matrix.items():
        claims = grouped[key]
        source = None
        if len(claims) != 1:
            status, issues = "not_run", ["duplicate_id" if claims else "missing_id"]
        else:
            row = claims[0]
            status, issues, source = check_row(
                row, spec, sha, prepared[key], cache, bindings, json_claims, directory)
            if present(row.get("case")) and cases[row["case"]] > 1:
                status, source = "not_run", None
                issues.append("duplicate_case")
        result = {"id": key, **spec, "status": status, "issues": issues}
        results.append(result)
        if source is not None:
            result["manifest_row_sha256"] = manifest_row_sha256(row)
            result["evidence"] = {**source, "case": row["case"]}
            if "checkout_count" in source:
                entry = raw_receipts.setdefault(source["receipt"], {**source, "cases": []})
                entry["cases"].append({"id": key, "case": row["case"]})

    counts = Counter(dict.fromkeys(STATUSES, 0))
    counts.update(result["status"] for result in results)
    gaps = [{k: v for k, v in result.items() if k != "evidence"}
            for result in results if result["issues"]]
    return {"candidate_sha": sha, "complete": not errors and not gaps, "rows": results,
            "counts": dict(counts), "gaps": gaps, "errors": errors,
            "raw_receipts": list(raw_receipts.values())}


def extract_log_lines(log_text, target_cases):
    """保留所有命中 target_cases 的 pytest 結果行，不去重、不濾除失敗或略過。"""
    matched = []
    for line in log_text.splitlines():
        outcome = parse_pytest_result(line)
        if outcome and outcome[0] in target_cases:
            matched.append(line.rstrip())
    return "\n".join(matched)


def build_receipt_from_raw(raw_bytes, sha, binding, target_cases):
    """由原始 CI 日誌建立精簡 JSON 收據，沿用 read_raw_receipt 的檢出 SHA 嚴格驗證。"""
    data = read_raw_receipt(raw_bytes, binding)
    if data.get("candidate_sha") != sha:
        raise ValueError("receipt_sha_mismatch")
    results = defaultdict(list)
    for line in data["log"].splitlines():
        outcome = parse_pytest_result(line)
        if outcome:
            case, result = outcome
            results[case].append(result)
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    receipt = {
        "candidate_sha": sha,
        "run_id": binding["run_id"],
        "job": binding["job"],
        "run_attempt": int(binding["run_attempt"]),
        "original_log_sha256": raw_sha256,
        "log": extract_log_lines(data["log"], target_cases),
    }
    return receipt, results, raw_sha256


def _write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _gh_api(endpoint, *, raw=False):
    cmd = ["gh", "api"]
    if raw:
        cmd.append("--allow-escape-sequences")
    cmd.append(endpoint)
    result = subprocess.run(cmd, capture_output=True, check=False)
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip() or f"gh api {endpoint} failed"
        raise ValueError(detail)
    return result.stdout if raw else json.loads(result.stdout.decode("utf-8"))


def _positive_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        raw = value.strip()
        if re.fullmatch(r"[1-9][0-9]*", raw, re.ASCII):
            return int(raw)
    return None


def _api_positive_int(value):
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


MAX_GITHUB_API_PAGES = 20
GITHUB_API_PER_PAGE = 100


def _api_non_negative_int(value):
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _is_pr_event(event):
    return present(event) and event.strip().casefold() in PR_EVENTS


def _fetch_paginated_github_items(base_endpoint, *, list_key, context):
    sep = "&" if "?" in base_endpoint else "?"
    first_endpoint = f"{base_endpoint}{sep}per_page={GITHUB_API_PER_PAGE}"
    doc = _gh_api(first_endpoint)
    if not isinstance(doc, dict) or not isinstance(doc.get(list_key), list):
        raise ValueError(f"{context} 回應無效")
    items = list(doc[list_key])
    if "total_count" not in doc:
        if len(items) >= GITHUB_API_PER_PAGE:
            raise ValueError(
                f"{context} 缺少 total_count 且已達單頁上限 {GITHUB_API_PER_PAGE}，無法確認清單完整"
            )
        return {"total_count": len(items), list_key: items}
    total_count = _api_non_negative_int(doc.get("total_count"))
    if total_count is None:
        raise ValueError(f"{context} 的 total_count 無效（total_count={doc.get('total_count')}）")
    if len(items) > total_count:
        raise ValueError(f"{context} 清單筆數超過 total_count（collected={len(items)}, total_count={total_count}）")
    seen_ids = {
        item_id for item in items
        if isinstance(item, dict) and (item_id := _api_positive_int(item.get("id"))) is not None
    }
    page = 1
    while len(items) < total_count:
        page += 1
        if page > MAX_GITHUB_API_PAGES:
            raise ValueError(
                f"{context} 清單不完整：超過分頁上限 {MAX_GITHUB_API_PAGES}"
                f"（collected={len(items)}, total_count={total_count}）"
            )
        next_doc = _gh_api(f"{first_endpoint}&page={page}")
        if not isinstance(next_doc, dict) or not isinstance(next_doc.get(list_key), list):
            raise ValueError(f"{context} 第 {page} 頁回應無效")
        if "total_count" in next_doc:
            next_total = _api_non_negative_int(next_doc.get("total_count"))
            if next_total != total_count:
                raise ValueError(
                    f"{context} 分頁期間 total_count 變動（expected={total_count}, actual={next_doc.get('total_count')}）"
                )
        page_items = next_doc[list_key]
        if not page_items:
            break
        for item in page_items:
            if isinstance(item, dict):
                item_id = _api_positive_int(item.get("id"))
                if item_id is not None:
                    if item_id in seen_ids:
                        raise ValueError(f"{context} 分頁出現重複項目 id={item_id}")
                    seen_ids.add(item_id)
        items.extend(page_items)
        if len(items) > total_count:
            raise ValueError(
                f"{context} 清單筆數超過 total_count（collected={len(items)}, total_count={total_count}）"
            )
    if len(items) != total_count:
        raise ValueError(f"{context} 清單不完整（collected={len(items)}, total_count={total_count}）")
    return {"total_count": total_count, list_key: items}


def _parse_repo(repo):
    if not present(repo):
        raise ValueError("缺少 repo 或 workflow")
    raw = repo.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw):
        raise ValueError(f"無效的 repo: {repo}")
    owner, name = raw.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise ValueError(f"無效的 repo: {repo}")
    return raw


def _is_valid_workflow_filename(filename):
    if not isinstance(filename, str) or not filename or filename != filename.strip():
        return False
    if any(ch in filename for ch in ("/", "\\", "?", "#")) or ".." in filename:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or (ch.isspace() and ch != " ") for ch in filename):
        return False
    if not filename.lower().endswith((".yml", ".yaml")):
        return False
    stem = filename.rsplit(".", 1)[0]
    return bool(stem) and bool(stem.strip())


def _parse_workflow_identifier(workflow):
    if isinstance(workflow, bool):
        raise ValueError(f"無效的 workflow 識別: {workflow}")
    if isinstance(workflow, int):
        if workflow <= 0:
            raise ValueError(f"無效的 workflow 識別: {workflow}")
        return {"api_ref": str(workflow), "expected_id": workflow, "expected_path": None}
    if isinstance(workflow, str):
        if not workflow.strip():
            raise ValueError("缺少 repo 或 workflow")
        if workflow != workflow.strip():
            raise ValueError(f"無效的 workflow 識別: {workflow}")
        if re.fullmatch(r"[1-9][0-9]*", workflow, re.ASCII):
            return {"api_ref": workflow, "expected_id": int(workflow), "expected_path": None}
        prefix = ".github/workflows/"
        filename = workflow[len(prefix):] if workflow.startswith(prefix) else workflow
        if not _is_valid_workflow_filename(filename):
            raise ValueError(f"無效的 workflow 識別: {workflow}")
        return {
            "api_ref": quote(filename, safe=""),
            "expected_id": None,
            "expected_path": f"{prefix}{filename}",
        }
    raise ValueError(f"無效的 workflow 識別: {workflow}")


def _resolve_github_workflow(repo, workflow):
    spec = _parse_workflow_identifier(workflow)
    doc = _gh_api(f"repos/{repo}/actions/workflows/{spec['api_ref']}")
    if not isinstance(doc, dict):
        raise ValueError(f"無法辨識工作流 {workflow}")
    wf_id = _api_positive_int(doc.get("id"))
    wf_path = doc.get("path")
    prefix = ".github/workflows/"
    if (
        wf_id is None
        or not isinstance(wf_path, str)
        or not wf_path.startswith(prefix)
        or not _is_valid_workflow_filename(wf_path[len(prefix):])
    ):
        raise ValueError(f"工作流 {workflow} 缺少有效的正式識別（id={doc.get('id')}, path={wf_path}）")
    if spec["expected_id"] is not None and wf_id != spec["expected_id"]:
        raise ValueError(f"工作流 id 不符指定值（expected={spec['expected_id']}, actual={wf_id}）")
    if spec["expected_path"] is not None and wf_path != spec["expected_path"]:
        raise ValueError(f"工作流 path 不符指定值（expected={spec['expected_path']}, actual={wf_path}）")
    return {"id": wf_id, "path": wf_path, "api_ref": spec["api_ref"]}


def _is_full_hex_sha(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-fA-F]{40}", value, re.ASCII))


def _is_valid_git_ref_name(ref):
    """依 git-check-ref-format 規則檢核單一 git ref 名稱格式。"""
    if not isinstance(ref, str) or not ref or ref == "@":
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ref):
        return False
    if ".." in ref or "//" in ref or "@{" in ref:
        return False
    if any(ch in ref for ch in ("\\", "?", "~", "^", ":", "*", "[")):
        return False
    if ref.startswith("/") or ref.endswith("/") or ref.endswith("."):
        return False
    segments = ref.split("/")
    if any(not seg or seg.startswith(".") or seg.endswith(".lock") for seg in segments):
        return False
    return True


def _extract_valid_branch_or_tag_refs(head_branch):
    """由 head_branch 推導合法的分支／標籤 ref 集合，依 GitHub 限制排除 40 碼十六進位名稱。"""
    if not _is_valid_git_ref_name(head_branch):
        return set()
    if head_branch.startswith("refs/"):
        for ref_prefix in ("refs/heads/", "refs/tags/"):
            if head_branch.startswith(ref_prefix):
                short_name = head_branch[len(ref_prefix):]
                if _is_valid_git_ref_name(short_name) and not _is_full_hex_sha(short_name):
                    return {head_branch}
        return set()
    if _is_full_hex_sha(head_branch):
        return set()
    return {head_branch, f"refs/heads/{head_branch}", f"refs/tags/{head_branch}"}


def _matches_workflow_path(record_path, expected_path, *, head_branch, sha):
    """核對 run/attempt 的 workflow path，接受精確裸路徑或可核實的 @ref（不採寬鬆前綴比對）。"""
    if not isinstance(record_path, str):
        return False
    if record_path == expected_path:
        return True
    prefix = f"{expected_path}@"
    if not record_path.startswith(prefix):
        return False
    ref = record_path[len(prefix):]
    if _is_full_hex_sha(ref):
        return (
            isinstance(sha, str)
            and bool(re.fullmatch(r"[0-9a-f]{40}", sha, re.ASCII))
            and ref == sha
        )
    if not _is_valid_git_ref_name(ref):
        return False
    return ref in _extract_valid_branch_or_tag_refs(head_branch)


def _validate_workflow_run_record(
    record,
    *,
    repo,
    workflow_info,
    sha,
    expected_run_id=None,
    expected_attempt=None,
    require_completed_success=True,
    allow_pr=False,
):
    if not isinstance(record, dict):
        raise ValueError("無效的 run 回應")
    rec_id = _api_positive_int(record.get("id"))
    if rec_id is None or (expected_run_id is not None and rec_id != expected_run_id):
        raise ValueError(f"run id 不符（expected={expected_run_id}, actual={record.get('id')}）")
    rec_attempt = _api_positive_int(record.get("run_attempt"))
    if rec_attempt is None or (expected_attempt is not None and rec_attempt != expected_attempt):
        raise ValueError(
            f"run {rec_id} 的 run_attempt 不符（expected={expected_attempt}, actual={record.get('run_attempt')}）"
        )
    repo_obj = record.get("repository")
    full_name = repo_obj.get("full_name") if isinstance(repo_obj, dict) else None
    if (
        not isinstance(full_name, str)
        or not full_name
        or full_name != full_name.strip()
        or full_name.casefold() != repo.casefold()
    ):
        raise ValueError(f"run {rec_id} 的來源 repository 不符（expected={repo}, actual={full_name}）")
    if (
        _api_positive_int(record.get("workflow_id")) != workflow_info["id"]
        or not _matches_workflow_path(
            record.get("path"),
            workflow_info["path"],
            head_branch=record.get("head_branch"),
            sha=sha,
        )
    ):
        raise ValueError(
            f"run {rec_id} 不屬於指定工作流 {workflow_info['path']}"
            f"（workflow_id={record.get('workflow_id')}, path={record.get('path')}）"
        )
    if record.get("head_sha") != sha:
        raise ValueError(f"run {rec_id} 的 head_sha 不符 {sha}")
    event = record.get("event")
    if not present(event):
        raise ValueError(f"run {rec_id} 缺少有效的 event")
    normalized_event = event.strip().casefold()
    is_pr_event = _is_pr_event(event)
    if is_pr_event and not allow_pr:
        raise ValueError(f"run {rec_id} 是 PR 執行，檢出的不是 {sha}。請改用合併後 dev 的 SHA")
    if not is_pr_event and (
        event != normalized_event or not re.fullmatch(r"[a-z][a-z0-9_]*", event, re.ASCII)
    ):
        raise ValueError(f"run {rec_id} 的 event 格式無效（event={event!r}）")
    if require_completed_success:
        if record.get("status") != "completed":
            raise ValueError(f"run {rec_id} attempt {rec_attempt} 尚未完成（status={record.get('status')}）")
        if record.get("conclusion") != "success":
            raise ValueError(
                f"run {rec_id} attempt {rec_attempt} 未成功完成（conclusion={record.get('conclusion')}）"
            )
    return rec_id, rec_attempt


def _select_attempt_jobs(jobs_doc, *, run_id, run_attempt, sha):
    if not isinstance(jobs_doc, dict) or not isinstance(jobs_doc.get("jobs"), list):
        raise ValueError(f"run {run_id} attempt {run_attempt} 的 jobs 回應無效")
    jobs = jobs_doc["jobs"]
    if "total_count" in jobs_doc:
        total_count = _api_non_negative_int(jobs_doc.get("total_count"))
        if total_count != len(jobs):
            raise ValueError(
                f"run {run_id} attempt {run_attempt} 的 jobs 清單不完整"
                f"（total_count={jobs_doc.get('total_count')}, actual={len(jobs)}）"
            )
    seen_ids = set()
    for job in jobs:
        if not isinstance(job, dict):
            raise ValueError(f"run {run_id} attempt {run_attempt} 工作歸屬不符：job 項目不是物件")
        job_id = _api_positive_int(job.get("id"))
        if job_id is None or job_id in seen_ids:
            raise ValueError(f"run {run_id} attempt {run_attempt} 工作歸屬不符：無效或重複的 job id {job.get('id')}")
        seen_ids.add(job_id)
        if _api_positive_int(job.get("run_id")) != run_id:
            raise ValueError(
                f"run {run_id} attempt {run_attempt} 工作歸屬不符：job {job_id} run_id={job.get('run_id')}"
            )
        if _api_positive_int(job.get("run_attempt")) != run_attempt:
            raise ValueError(
                f"run {run_id} attempt {run_attempt} 工作歸屬不符："
                f"job {job_id} run_attempt={job.get('run_attempt')}"
            )
        if job.get("head_sha") != sha:
            raise ValueError(
                f"run {run_id} attempt {run_attempt} 工作歸屬不符：job {job_id} head_sha={job.get('head_sha')}"
            )
        if not present(job.get("name")):
            raise ValueError(f"run {run_id} attempt {run_attempt} 工作歸屬不符：job {job_id} 缺少 name")

    def pick_job(name, *, required=True):
        named = [job for job in jobs if job["name"] == name]
        if not named:
            if required:
                raise ValueError(f"run {run_id} attempt {run_attempt} 找不到 job: {name}")
            return None
        if len(named) != 1:
            raise ValueError(f"run {run_id} attempt {run_attempt} 有多個同名 job: {name}")
        job = named[0]
        if job.get("status") != "completed":
            raise ValueError(
                f"run {run_id} attempt {run_attempt} 的 job {name} 尚未完成（status={job.get('status')}）"
            )
        if job.get("conclusion") == "success":
            return job
        if not required and job.get("conclusion") == "skipped":
            return None
        raise ValueError(
            f"run {run_id} attempt {run_attempt} 的 job {name} 未成功完成"
            f"（status={job.get('status')}, conclusion={job.get('conclusion')}）"
        )

    unit_job = pick_job("validate", required=True)
    db_job = pick_job("db-repository-tests", required=True)
    migration_job = pick_job("db-migration-lifecycle", required=False)
    selected_ids = [job["id"] for job in (unit_job, db_job, migration_job) if job is not None]
    if len(selected_ids) != len(set(selected_ids)):
        raise ValueError(f"run {run_id} attempt {run_attempt} 選取的 job id 重複")
    return unit_job, db_job, migration_job


def fetch_github_ci_logs(*, sha, repo, workflow, run_id=None, run_attempt=None):
    """唯讀取得指定完整 SHA 的 GitHub Actions 原始日誌。

    自動與明示選取均先核實指定 workflow 的正式識別，再查證指定 attempt 的來源、
    完整 SHA、事件、完成狀態、結論及全部 jobs 歸屬；所有驗證通過後才下載日誌。
    PR 執行沒有直接檢出 head_sha，不能當成該 SHA 的結果，因此不採用。"""
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("需完整候選 SHA")
    repo = _parse_repo(repo)
    _parse_workflow_identifier(workflow)
    explicit_run_id = None
    if run_id is not None:
        explicit_run_id = _positive_int(run_id)
        if explicit_run_id is None:
            raise ValueError("無效的 run_id")
    explicit_attempt = None
    if run_attempt is not None:
        explicit_attempt = _positive_int(run_attempt)
        if explicit_attempt is None:
            raise ValueError("無效的 run_attempt")

    workflow_info = _resolve_github_workflow(repo, workflow)

    attempt_validated = False
    if explicit_run_id is None:
        runs_doc = _fetch_paginated_github_items(
            f"repos/{repo}/actions/workflows/{workflow_info['id']}/runs?head_sha={sha}",
            list_key="workflow_runs",
            context=f"workflow {workflow} runs",
        )
        candidates = []
        for run in runs_doc["workflow_runs"]:
            try:
                _validate_workflow_run_record(
                    run,
                    repo=repo,
                    workflow_info=workflow_info,
                    sha=sha,
                    require_completed_success=(explicit_attempt is None),
                    allow_pr=True,
                )
            except ValueError:
                continue
            candidates.append(run)
        if not candidates:
            raise ValueError(f"找不到 {sha} 成功完成的 {workflow} run")
        candidates = [run for run in candidates if not _is_pr_event(run.get("event"))]
        if not candidates:
            raise ValueError(f"{sha} 只有 PR 執行，檢出的不是這個 SHA。請改用合併後 dev 的 SHA")
        candidates.sort(
            key=lambda run: (
                run.get("event") == "push" and run.get("head_branch") == "dev",
                run.get("event") == "push",
                run.get("created_at") if isinstance(run.get("created_at"), str) else "",
                run.get("id") or 0,
            ),
            reverse=True,
        )
        if explicit_attempt is None:
            selected = candidates[0]
            target_run_id = selected["id"]
            target_attempt = selected["run_attempt"]
        else:
            target_run_id = None
            target_attempt = None
            first_attempt_error = None
            for cand in candidates:
                cand_id = cand["id"]
                try:
                    cand_attempt_info = _gh_api(
                        f"repos/{repo}/actions/runs/{cand_id}/attempts/{explicit_attempt}"
                    )
                    _validate_workflow_run_record(
                        cand_attempt_info,
                        repo=repo,
                        workflow_info=workflow_info,
                        sha=sha,
                        expected_run_id=cand_id,
                        expected_attempt=explicit_attempt,
                        require_completed_success=True,
                        allow_pr=False,
                    )
                except ValueError as exc:
                    if first_attempt_error is None:
                        first_attempt_error = exc
                    continue
                target_run_id = cand_id
                target_attempt = explicit_attempt
                attempt_validated = True
                break
            if not attempt_validated:
                raise first_attempt_error
    elif explicit_attempt is None:
        run_info = _gh_api(f"repos/{repo}/actions/runs/{explicit_run_id}")
        target_run_id, target_attempt = _validate_workflow_run_record(
            run_info,
            repo=repo,
            workflow_info=workflow_info,
            sha=sha,
            expected_run_id=explicit_run_id,
            require_completed_success=True,
            allow_pr=False,
        )
    else:
        target_run_id, target_attempt = explicit_run_id, explicit_attempt

    if not attempt_validated:
        attempt_info = _gh_api(f"repos/{repo}/actions/runs/{target_run_id}/attempts/{target_attempt}")
        _validate_workflow_run_record(
            attempt_info,
            repo=repo,
            workflow_info=workflow_info,
            sha=sha,
            expected_run_id=target_run_id,
            expected_attempt=target_attempt,
            require_completed_success=True,
            allow_pr=False,
        )

    jobs_doc = _fetch_paginated_github_items(
        f"repos/{repo}/actions/runs/{target_run_id}/attempts/{target_attempt}/jobs",
        list_key="jobs",
        context=f"run {target_run_id} attempt {target_attempt} jobs",
    )
    unit_job, db_job, migration_job = _select_attempt_jobs(
        jobs_doc,
        run_id=target_run_id,
        run_attempt=target_attempt,
        sha=sha,
    )

    unit_raw = _gh_api(f"repos/{repo}/actions/jobs/{unit_job['id']}/logs", raw=True)
    db_raw = _gh_api(f"repos/{repo}/actions/jobs/{db_job['id']}/logs", raw=True)
    migration_raw = (
        _gh_api(f"repos/{repo}/actions/jobs/{migration_job['id']}/logs", raw=True)
        if migration_job is not None else None
    )
    return {
        "run_id": str(target_run_id),
        "run_attempt": target_attempt,
        "unit_job": str(unit_job["id"]),
        "unit_raw": unit_raw,
        "db_job": str(db_job["id"]),
        "db_raw": db_raw,
        "migration_job": str(migration_job["id"]) if migration_job is not None else None,
        "migration_raw": migration_raw,
    }


def _parse_case_ast_from_git(rev, case, *, repo_root=ROOT, tree_cache=None):
    """從指定 git 提交解析單一 pytest 案例函式（支援類別方法），回傳 (ast_dump, error)。"""
    base_case = case.split("[", 1)[0]
    parts = base_case.split("::")
    path, names = parts[0], parts[1:]
    if not path or not names or any(not name for name in names):
        return None, "invalid_case_nodeid"

    cache_key = (rev, path)
    if tree_cache is not None and cache_key in tree_cache:
        tree, err = tree_cache[cache_key]
    else:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{rev}:{path}"],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            tree, err = None, "git_show_failed"
        else:
            try:
                source = proc.stdout.decode("utf-8")
                tree, err = ast.parse(source), None
            except UnicodeDecodeError:
                tree, err = None, "decode_error"
            except (SyntaxError, RecursionError, MemoryError):
                tree, err = None, "syntax_error"
        if tree_cache is not None:
            tree_cache[cache_key] = (tree, err)

    if err is not None:
        return None, err

    node = tree
    for name in names:
        matches = [
            child for child in getattr(node, "body", [])
            if getattr(child, "name", None) == name
        ]
        if len(matches) != 1:
            return None, f"symbol_not_unique_or_missing:{name}"
        node = matches[0]
    return ast.dump(node), None


def compare_case_function_ast(source_sha, target_sha, case, *, repo_root=ROOT, tree_cache=None):
    """比對模板來源 SHA 與目標 SHA 的主案例函式 AST，回傳 (status, detail)。"""
    if (not isinstance(source_sha, str) or not re.fullmatch("[0-9a-f]{40}", source_sha)
            or not isinstance(target_sha, str) or not re.fullmatch("[0-9a-f]{40}", target_sha)):
        return "uncomparable", "missing_or_invalid_sha"
    src_dump, src_err = _parse_case_ast_from_git(
        source_sha, case, repo_root=repo_root, tree_cache=tree_cache
    )
    if src_err is not None:
        return "uncomparable", f"source:{src_err}"
    dst_dump, dst_err = _parse_case_ast_from_git(
        target_sha, case, repo_root=repo_root, tree_cache=tree_cache
    )
    if dst_err is not None:
        return "uncomparable", f"target:{dst_err}"
    if src_dump == dst_dump:
        return "unchanged", None
    return "changed", "ast_differs"


def collect_evidence(*, sha, template_path, output_dir, unit_raw, db_raw, run_id, run_attempt,
                     unit_job, db_job, repo=None, scenarios_path=None, migration_raw=None,
                     migration_job=None, rehearsal=False, template_sha=None, repo_root=ROOT):
    """對指定完整 SHA 依 72 列模板彙整收據並以未修改的 audit() 嚴格稽核。"""
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("需完整候選 SHA")
    norm_run_id = normalize_binding_field("run_id", run_id)
    norm_attempt = normalize_binding_field("run_attempt", run_attempt)
    norm_unit_job = normalize_binding_field("job", unit_job)
    norm_db_job = normalize_binding_field("job", db_job)
    if any(value is None for value in (norm_run_id, norm_attempt, norm_unit_job, norm_db_job)):
        raise ValueError("run_id、run_attempt、unit_job 與 db_job 均須為有效值")
    if norm_unit_job == norm_db_job:
        raise ValueError("unit_job 與 db_job 不得相同")

    matrix = read_matrix(require_index=True)
    template_rows = parse_evidence_json(Path(template_path).read_bytes())
    if not isinstance(template_rows, list) or len(template_rows) != len(matrix):
        raise ValueError("模板須包含完整 72 列")

    seen_ids = set()
    seen_cases = set()
    unit_cases = set()
    db_cases = set()
    for row in template_rows:
        if not isinstance(row, dict):
            raise ValueError("模板列須為物件")
        row_id = row.get("id")
        if not present(row_id) or row_id not in matrix or row_id in seen_ids:
            raise ValueError(f"模板編號無效或重複: {row_id}")
        seen_ids.add(row_id)
        case = row.get("case")
        if not present(case) or case in seen_cases:
            raise ValueError(f"模板案例無效或重複: {case}")
        seen_cases.add(case)
        receipt_name = row.get("receipt")
        if receipt_name == "unit.json":
            unit_cases.add(case)
        elif receipt_name == "db.json":
            db_cases.add(case)
        else:
            raise ValueError(f"模板收據檔名須為 unit.json 或 db.json: {row_id}")
        if row.get("expected") != matrix[row_id]["expected"]:
            raise ValueError(f"模板 expected 與現行矩陣不符: {row_id}")
    if seen_ids != set(matrix):
        raise ValueError("模板編號未完整涵蓋 72 列")

    unit_binding = {"run_id": norm_run_id, "run_attempt": norm_attempt, "job": norm_unit_job}
    db_binding = {"run_id": norm_run_id, "run_attempt": norm_attempt, "job": norm_db_job}

    scenarios = None
    scenario_case_list = []
    if scenarios_path is not None and Path(scenarios_path).exists():
        scenarios = parse_evidence_json(Path(scenarios_path).read_bytes())
        if not isinstance(scenarios, list):
            raise ValueError("scenarios 清單須為 JSON 陣列")
        # 先解析原始日誌中的完整結果，將每個情境案例歸入對應 job 的目標集合。
        unit_probe = read_raw_receipt(unit_raw, unit_binding)
        db_probe = read_raw_receipt(db_raw, db_binding)
        if unit_probe.get("candidate_sha") != sha or db_probe.get("candidate_sha") != sha:
            raise ValueError("receipt_sha_mismatch")
        unit_present = {
            outcome[0]
            for line in unit_probe["log"].splitlines()
            if (outcome := parse_pytest_result(line)) is not None
        }
        db_present = {
            outcome[0]
            for line in db_probe["log"].splitlines()
            if (outcome := parse_pytest_result(line)) is not None
        }
        for entry in scenarios:
            if not isinstance(entry, dict) or not isinstance(entry.get("cases"), list):
                raise ValueError("scenarios 項目缺少 cases 陣列")
            for case in entry["cases"]:
                if not present(case):
                    raise ValueError("scenarios 案例名稱不得為空")
                scenario_case_list.append(case)
                if case in unit_present:
                    unit_cases.add(case)
                elif case in db_present:
                    db_cases.add(case)
                else:
                    db_cases.add(case)

    unit_receipt, unit_results, unit_sha256 = build_receipt_from_raw(unit_raw, sha, unit_binding, unit_cases)
    db_receipt, db_results, db_sha256 = build_receipt_from_raw(db_raw, sha, db_binding, db_cases)

    migration_info = None
    if migration_raw is not None:
        norm_migration_job = normalize_binding_field("job", migration_job)
        if norm_migration_job is None:
            raise ValueError("提供 migration 日誌時須指定有效的 migration_job")
        migration_binding = {"run_id": norm_run_id, "run_attempt": norm_attempt, "job": norm_migration_job}
        migration_data = read_raw_receipt(migration_raw, migration_binding)
        if migration_data.get("candidate_sha") != sha:
            raise ValueError("receipt_sha_mismatch")
        migration_info = {
            "job": norm_migration_job,
            "original_log_sha256": hashlib.sha256(migration_raw).hexdigest(),
        }

    if template_sha is not None:
        if not isinstance(template_sha, str) or not re.fullmatch("[0-9a-f]{40}", template_sha):
            raise ValueError("template_sha 須為完整 40 碼小寫十六進位 SHA")
        template_source_sha = template_sha
    else:
        candidate_shas = {row.get("candidate_sha") for row in template_rows}
        only_sha = next(iter(candidate_shas)) if len(candidate_shas) == 1 else None
        template_source_sha = (
            only_sha
            if isinstance(only_sha, str) and re.fullmatch("[0-9a-f]{40}", only_sha)
            else None
        )

    ast_tree_cache = {}
    ast_unchanged_count = 0
    ast_changed = []
    ast_uncomparable = []
    observed_not_reused = []

    rows = []
    synthetic_external_pending = {}
    for template in template_rows:
        receipt_name = template["receipt"]
        job_id = norm_unit_job if receipt_name == "unit.json" else norm_db_job
        results_map = unit_results if receipt_name == "unit.json" else db_results
        case = template["case"]
        outcomes = list(results_map.get(case, []))
        row_id = template["id"]
        if row_id in EXTERNAL_ONLY_IDS:
            status = "external_pending"
            synthetic_external_pending[row_id] = outcomes
        elif outcomes == ["PASSED"]:
            status = "passed"
        elif outcomes in (["SKIPPED"], ["XFAIL"]):
            status = "skipped"
        elif len(outcomes) == 1 and outcomes[0] in ("FAILED", "ERROR", "XPASS"):
            status = "failed"
        else:
            status = "not_run"

        ast_status, ast_detail = compare_case_function_ast(
            template_source_sha, sha, case, repo_root=repo_root, tree_cache=ast_tree_cache
        )
        if ast_status == "unchanged":
            ast_unchanged_count += 1
        elif ast_status == "changed":
            ast_changed.append({"id": row_id, "case": case, "reason": ast_detail})
        else:
            ast_uncomparable.append({"id": row_id, "case": case, "reason": ast_detail})

        if status != "passed":
            observed = ""
            observed_not_reused.append({
                "id": row_id,
                "case": case,
                "status": status,
                "reason": f"non_passed_status:{status}",
            })
        elif template.get("status") != "passed":
            observed = ""
            observed_not_reused.append({
                "id": row_id,
                "case": case,
                "status": status,
                "reason": f"template_status_not_passed:{template.get('status')}",
            })
        elif ast_status != "unchanged":
            observed = ""
            observed_not_reused.append({
                "id": row_id,
                "case": case,
                "status": status,
                "reason": f"case_ast_{ast_status}:{ast_detail}",
            })
        else:
            observed = template["observed"]

        row = {
            "id": row_id,
            "candidate_sha": sha,
            "case": case,
            "entry": template["entry"],
            "environment": template["environment"],
            "data_source": template["data_source"],
            "expected": template["expected"],
            "observed": observed,
            "status": status,
            "receipt": receipt_name,
            "run_id": norm_run_id,
            "run_attempt": int(norm_attempt),
            "job": job_id,
        }
        if "command" in template and present(template.get("command")):
            row["command"] = template["command"]
        if present(repo):
            row["artifact"] = f"https://github.com/{repo.strip()}/actions/runs/{norm_run_id}/job/{job_id}"
        rows.append(row)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(out_dir / "unit.json", unit_receipt)
    _write_json(out_dir / "db.json", db_receipt)
    _write_json(out_dir / "rows.json", rows)

    loaded_rows = parse_evidence_json((out_dir / "rows.json").read_bytes())
    report = audit(loaded_rows, sha, out_dir, matrix)

    scenario_failures = []
    if scenarios is not None:
        unique_scenario_cases = list(dict.fromkeys(scenario_case_list))
        for case in unique_scenario_cases:
            combined = list(unit_results.get(case, [])) + list(db_results.get(case, []))
            if combined != ["PASSED"]:
                scenario_failures.append({"case": case, "outcomes": combined})
        scenario_checked = len(unique_scenario_cases)
    else:
        scenario_checked = 0

    jobs_summary = {
        "validate": {"job": norm_unit_job, "receipt": "unit.json", "original_log_sha256": unit_sha256},
        "db-repository-tests": {"job": norm_db_job, "receipt": "db.json", "original_log_sha256": db_sha256},
    }
    if migration_info is not None:
        jobs_summary["db-migration-lifecycle"] = migration_info

    summary = {
        "mode": "rehearsal" if rehearsal else "candidate_collection",
        "not_formal_acceptance": True,
        "candidate_sha": sha,
        "run_id": norm_run_id,
        "run_attempt": int(norm_attempt),
        "jobs": jobs_summary,
        "audit_complete": report["complete"],
        "audit_counts": report["counts"],
        "audit_gap_ids": [gap["id"] for gap in report["gaps"]],
        "audit_error_count": len(report["errors"]),
        "template_source_sha": template_source_sha,
        "case_ast_comparison": {
            "unchanged_count": ast_unchanged_count,
            "changed": ast_changed,
            "uncomparable": ast_uncomparable,
        },
        "observed_not_reused": observed_not_reused,
        "synthetic_external_pending_cases": synthetic_external_pending,
        "scenario_cases_checked": scenario_checked,
        "scenario_failures": scenario_failures,
    }
    _write_json(out_dir / "audit-report.json", report)
    _write_json(out_dir / "collection-summary.json", summary)
    return report, summary


def collect_main(argv):
    parser = argparse.ArgumentParser(
        prog="full_v1_evidence.py collect",
        description="對指定完整 SHA 彙整 72 列收據並執行嚴格稽核（不放寬任何條件）。",
    )
    parser.add_argument("--sha", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    parser.add_argument("--template-sha", default=None)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--scenarios", type=Path, default=DEFAULT_SCENARIOS)
    parser.add_argument("--no-scenarios", action="store_true")
    parser.add_argument("--rehearsal", action="store_true")
    parser.add_argument("--from-github", action="store_true")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    parser.add_argument("--run-id")
    parser.add_argument("--run-attempt")
    parser.add_argument("--unit-log", type=Path)
    parser.add_argument("--db-log", type=Path)
    parser.add_argument("--unit-job")
    parser.add_argument("--db-job")
    parser.add_argument("--migration-log", type=Path)
    parser.add_argument("--migration-job")
    args = parser.parse_args(argv)

    try:
        scenarios_path = None if args.no_scenarios else args.scenarios
        if args.from_github:
            if any(path is not None for path in (args.unit_log, args.db_log, args.migration_log)):
                raise ValueError("--from-github 不可與本機日誌參數混用")
            fetched = fetch_github_ci_logs(
                sha=args.sha,
                repo=args.repo,
                workflow=args.workflow,
                run_id=args.run_id,
                run_attempt=args.run_attempt,
            )
            report, summary = collect_evidence(
                sha=args.sha,
                template_path=args.template,
                output_dir=args.output_dir,
                unit_raw=fetched["unit_raw"],
                db_raw=fetched["db_raw"],
                run_id=fetched["run_id"],
                run_attempt=fetched["run_attempt"],
                unit_job=fetched["unit_job"],
                db_job=fetched["db_job"],
                repo=args.repo,
                scenarios_path=scenarios_path,
                migration_raw=fetched["migration_raw"],
                migration_job=fetched["migration_job"],
                rehearsal=args.rehearsal,
                template_sha=args.template_sha,
                repo_root=args.repo_root,
            )
        else:
            missing = [
                name for name, value in (
                    ("--unit-log", args.unit_log),
                    ("--db-log", args.db_log),
                    ("--run-id", args.run_id),
                    ("--run-attempt", args.run_attempt),
                    ("--unit-job", args.unit_job),
                    ("--db-job", args.db_job),
                ) if value is None
            ]
            if missing:
                raise ValueError(f"離線模式缺少必要參數: {', '.join(missing)}")
            migration_raw = args.migration_log.read_bytes() if args.migration_log is not None else None
            report, summary = collect_evidence(
                sha=args.sha,
                template_path=args.template,
                output_dir=args.output_dir,
                unit_raw=args.unit_log.read_bytes(),
                db_raw=args.db_log.read_bytes(),
                run_id=args.run_id,
                run_attempt=args.run_attempt,
                unit_job=args.unit_job,
                db_job=args.db_job,
                repo=args.repo,
                scenarios_path=scenarios_path,
                migration_raw=migration_raw,
                migration_job=args.migration_job,
                rehearsal=args.rehearsal,
                template_sha=args.template_sha,
                repo_root=args.repo_root,
            )
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["complete"] else 1


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "collect":
        return collect_main(sys.argv[2:])
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sha")
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        rows = parse_evidence_json(args.manifest.read_bytes())
        report = audit(rows, args.sha, args.manifest.parent, read_matrix(require_index=True))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
