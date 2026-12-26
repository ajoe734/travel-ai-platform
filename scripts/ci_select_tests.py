#!/usr/bin/env python3
"""依變更清單選出受影響的非資料庫 pytest 測試檔；無法可靠判斷時跑現行完整非資料庫測試。

    python3 scripts/ci_select_tests.py --base <提交> [--head HEAD] [--run [pytest 參數 ...]]

標準輸出是 JSON：mode（selected 或 full）、逐項變更、pytest_args 與每個選中檔的理由。--run 另外執行
pytest 並沿用它的退出碼，選案 JSON 改寫到標準錯誤，其後的參數原樣交給 pytest。mode 為 full 時執行的
就是現行完整命令 `pytest tests --ignore=tests/db`。

PR 執行檢出的是合併提交，base 用 HEAD^1，checkout 需要 fetch-depth: 2。差異直接比較兩個版本的檔案樹，
不找 merge-base，因此 base 應為已通過完整檢查的提交。

擴為完整測試（full_reasons 說明原因）：取不到差異、差異是空的、刪除、改名（視為刪除舊路徑加新增
新路徑）、型別變更、符號連結與子模組、共用依賴、Python 語法錯誤，以及不在隔離區又查不到測試會用到的路徑。
拒絕執行（退出碼 2，標準輸出空白）：讀不到 Git 版本、head 不是目前檢出的提交、已追蹤檔案有未提交的修改。

影響範圍由靜態引用推得：Python import（含函式內）、套件 __init__.py、模組名稱，以及程式與 JSON 內的路徑字串。
會列舉不明目錄、以 git 列檔或動態載入不明模組的測試，讀取範圍無法由字串得知，每次都選。
人工讀過原始碼才放寬的引用只有 RUNTIME_LISTINGS 與 TEXT_ONLY 兩張清單。
執行期才由外部資料組出的路徑仍可能看不到，所以本工具只決定快速檢查跑哪些測試，不取代完整檢查。
"""

from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import subprocess
import sys
from collections import deque
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
FULL_ARGS = ["tests", "--ignore=tests/db"]
SELF = "scripts/ci_select_tests.py"

# 影響全部測試的檔案。conftest.py 與測試目錄的 __init__.py 會改變收集方式，另在 shared_reason 判斷。
SHARED = {SELF, ".github/workflows/repository-validation.yml", "db/requirements.txt", ".gitignore", ".gitattributes",
          "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "setup.py"}
# 非資料庫 pytest 不會執行的區域。仍先查引用，有測試讀取就選該測試，查不到才視為不影響。
ISOLATED = ("docs/", "support/unblock/", "tools/development-orchestrator/", "tests/db/", "tests/full_v1_browser/",
            ".github/")

WILD = "\0"  # 路徑中無法靜態得知的一段
ENUMERATE = {"glob", "rglob", "iterdir", "walk", "scandir", "listdir"}
GIT_LISTING = {"ls-files", "ls-tree", "archive"}
# 逐一讀過原始碼、確認只列舉執行期暫存或證據目錄的運算式。運算式一改就不再相符，回到每次都選。
RUNTIME_LISTINGS = {
    ("tests/voice_evidence_test.py", "path.parent"),  # bundle(tmp_path) 寫出的清單所在目錄
    ("services/application/__main__.py", "root_dir"),  # 呼叫端傳入的靜態目錄，預設值 clients/full_v1 已由字串登記
    ("scripts/ragflow_live_measurement.py", "directory"),  # find_secret_leaks 檢查的證據目錄
    ("scripts/ragflow_live_measurement.py", "self.root"),  # State 的執行期狀態目錄
    ("scripts/ragflow_live_measurement.py", "state.evidence"),
}
SCRIPT_SUFFIXES = (".mjs", ".cjs", ".js", ".html", ".sh")
# 逐一讀過原始碼、確認只把 .py 當文字解析而不執行的引用，不再追該檔的 import。它本身有變更時照選。
TEXT_ONLY = {
    ("scripts/verify_travel_voice.py", "services/voice/gateway_store.py"),  # voice_gate_in 以 git 取出後 ast.parse
    ("tests/voice_evidence_test.py", "services/voice/gateway_store.py"),  # read_text 後寫入隔離儲存庫
}


class Refused(Exception):
    """無法確認要測的版本，不得產生選案。"""


class Change(NamedTuple):
    status: str
    path: str
    mode: str


class Ref(NamedTuple):
    # repo：由 __file__ 推得的庫內路徑。literal：單獨字串。temp：暫存目錄。
    # float：前段不明。前段若是庫內某個目錄，該目錄已在算出它的地方登記；其餘情形是儲存庫根目錄。
    kind: str
    text: str


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} 失敗")
    return result.stdout.decode("utf-8", "surrogateescape")


def parse_diff(raw):
    """解析 `git diff --raw -z --no-renames`。格式不完整時 ValueError，不略過任何一筆。"""
    fields = raw.split("\0")
    if fields.pop() != "" or len(fields) % 2:
        raise ValueError("差異清單不完整")
    changes = []
    for meta, path in zip(fields[::2], fields[1::2]):
        match = re.fullmatch(r":(\d{6}) (\d{6}) [0-9a-f]+ [0-9a-f]+ ([A-Z])\d*", meta)
        if not match or not path:
            raise ValueError("差異清單不完整")
        changes.append(Change(match[3], path, match[1] if match[3] == "D" else match[2]))
    return sorted(changes, key=lambda change: change.path)


def is_test(path):
    """與 pytest 預設 python_files 及 `tests --ignore=tests/db` 相同的收集範圍。"""
    name = posixpath.basename(path)
    return (path.startswith("tests/") and not path.startswith("tests/db/")
            and (re.fullmatch(r"test_.*\.py|.*_test\.py", name) is not None))


def shared_reason(change):
    path, name = change.path, posixpath.basename(change.path)
    if change.status not in "AM":
        return "刪除、改名或型別變更"
    if change.mode not in ("100644", "100755"):
        return "符號連結或子模組"
    if path in SHARED or name in ("conftest.py", "sitecustomize.py", "usercustomize.py") or path.endswith(".pth"):
        return "共用依賴"
    if path.startswith("tests/") and not path.startswith("tests/db/") and name == "__init__.py":
        return "測試目錄的 __init__.py 會改變收集方式"
    return None


class Module:
    """一個檔案的直接引用。

    edges 是指名使用的檔案，可能被執行，會再往下追。reads 是以目錄或萬用樣式帶到、或由 JSON 資料提到的檔案，
    只視為被讀取。opaque 是無法得知讀取範圍的原因。

    測試檔常被其他測試當成輔助模組匯入。whole=False 只看匯入時會執行或可被呼叫的部分，不含模組層的
    test_* 函式。cases 是那些函式的名稱，words 是本檔用到的識別字，供 reach 判斷匯入者是否真的用到它們。
    """

    def __init__(self, repo, path, whole=True):
        self.repo, self.path = repo, path
        self.edges, self.reads, self.opaque = set(), set(), None
        self.named, self.words, self.cases = set(), set(), set()
        text = repo.text(path)
        if path.endswith(".py"):
            tree = ast.parse(text, filename=path)
            if is_test(path):
                self.cases = {node.name for node in tree.body if is_case(node)}
            if not whole:
                tree.body = [node for node in tree.body if not is_case(node)]
            self._bind(list(ast.walk(tree)))
            self._visit(tree)
            for parent in ancestors(path):
                self._add(repo.existing(posixpath.join(parent, "__init__.py")))
        elif path.endswith(".json"):
            for word in re.findall(r'"((?:[^"\\]|\\.)*)"', text):
                # 收據內的 pytest 案例名稱與指令、說明文字是紀錄，不是要讀的檔案。
                if "::" not in word and not re.search(r"\s|\\[nt]", word):
                    self._literal(word)
            self.reads, self.edges = self.reads | self.edges, set()
        elif path.endswith(SCRIPT_SUFFIXES):
            for match in re.finditer(r"'([^'\n]+)'|\"([^\"\n]+)\"|`([^`]+)`", text):
                self._literal(re.sub(r"\$\{[^}]*\}", WILD, match[1] or match[2] or match[3]))
        self.edges.discard(path)
        self.reads -= self.edges | {path}

    def _add(self, paths):
        self.edges.update(paths)

    def _bind(self, nodes):
        """收集識別字，以及整個檔案只綁定一次的名稱的值。綁定多次或作為參數的名稱視為不明。"""
        targets, values = {}, {}
        for node in nodes:
            if isinstance(node, ast.Name):
                self.words.add(node.id)
                if isinstance(node.ctx, ast.Store):
                    targets[node.id] = None if node.id in targets else node
            elif isinstance(node, ast.Attribute):
                self.words.add(node.attr)
            elif isinstance(node, ast.alias):
                self.words.add(node.name)
            elif isinstance(node, ast.arg):
                targets[node.arg] = None
            elif isinstance(node, ast.Assign) and len(node.targets) == 1:
                values[node.targets[0]] = node.value
            elif isinstance(node, ast.AnnAssign):
                values[node.target] = node.value
        self.names = {name: values.get(target) for name, target in targets.items()}

    def _value(self, node, seen=()):
        """把路徑運算式折成 Ref，不明時回傳 None。"""
        if isinstance(node, ast.Constant):
            return Ref("literal", node.value) if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            if node.id == "__file__":
                return Ref("repo", self.path)
            if node.id == "tmp_path":
                return Ref("temp", "")
            value = self.names.get(node.id)
            return self._value(value, (*seen, node.id)) if value is not None and node.id not in seen else None
        if isinstance(node, ast.JoinedStr):
            parts = [self._value(part.value if isinstance(part, ast.FormattedValue) else part, seen)
                     for part in node.values]
            if parts and parts[0] and parts[0].kind != "literal":
                return Ref(parts[0].kind, parts[0].text + "".join(p.text if p else WILD for p in parts[1:]))
            return Ref("literal", "".join(p.text if p and p.kind == "literal" else WILD for p in parts))
        if isinstance(node, ast.BinOp):
            left, right = self._value(node.left, seen), self._value(node.right, seen)
            if isinstance(node.op, ast.Div):
                return join(left, right)
            if isinstance(node.op, ast.Add) and (left or right):
                return Ref(left.kind if left else "float", (left.text if left else WILD) + (right.text if right else WILD))
            return None
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return up(self._value(node.value, seen), 1)
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int)):
            return up(self._value(node.value.value, seen), node.slice.value + 1)
        if isinstance(node, ast.Call):
            name = called(node)
            if name in ("Path", "PurePath", "PurePosixPath", "str", "fspath", "abspath", "realpath") and len(node.args) == 1:
                return self._value(node.args[0], seen)
            if name in ("resolve", "absolute", "as_posix") and isinstance(node.func, ast.Attribute):
                return self._value(node.func.value, seen)
            if name == "dirname" and node.args:
                return up(self._value(node.args[0], seen), 1)
            if name in ("with_name", "with_suffix") and isinstance(node.func, ast.Attribute):
                return join(up(self._value(node.func.value, seen), 1), None)
            if is_join(node):
                parts = ([node.func.value] if name == "joinpath" else []) + node.args
                value = self._value(parts[0], seen)
                for part in parts[1:]:
                    value = join(value, self._value(part, seen))
                return value
        return None

    def _visit(self, node):
        if isinstance(node, ast.Import):
            for alias in node.names:
                self._add(self.repo.module(alias.name, self.path))
        elif isinstance(node, ast.ImportFrom):
            self._import_from(node)
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                self._literal(node.value)
            return
        elif isinstance(node, ast.JoinedStr):
            value = self._value(node)
            self._literal(value.text) if value.kind == "literal" else self._path(value)
            self._formatted(node)
            return
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) or is_join(node):
            value = self._value(node)
            if value is not None and value.kind != "literal":
                self._path(value)
                for leaf in leaves(node):
                    if isinstance(leaf, ast.JoinedStr):
                        self._formatted(leaf)
                    elif not isinstance(leaf, ast.Constant) and self._value(leaf) is None:
                        self._visit(leaf)
                return
        elif isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
            value = self._value(node)
            if value is not None and value.kind == "repo":
                self._path(value)
                return
            if isinstance(node, ast.Call):
                self._call(node)
                if called(node) == "Path" and value is not None:
                    self._path(value)  # 相對於工作目錄，pytest 由儲存庫根目錄執行
        body = getattr(node, "body", None)
        docstring = body[0] if (isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                                and ast.get_docstring(node, clean=False) is not None) else None
        for child in ast.iter_child_nodes(node):
            if child is not docstring:
                self._visit(child)

    def _formatted(self, node):
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                self._visit(part.value)

    def _import_from(self, node):
        base = node.module or ""
        if node.level:
            package = posixpath.dirname(self.path)
            for _ in range(node.level - 1):
                package = posixpath.dirname(package)
            base = ".".join(part for part in (package.replace("/", "."), base) if part)
        self._add(self.repo.module(base, self.path))
        for alias in node.names:
            self._add(self.repo.module(f"{base}.{alias.name}", self.path))

    def _call(self, node):
        name = called(node)
        # git 列檔若在同一呼叫中指定庫內目錄，範圍已由該字串登記。
        words = [leaf.value for arg in node.args for leaf in getattr(arg, "elts", [arg])
                 if isinstance(leaf, ast.Constant) and isinstance(leaf.value, str)]
        for listing in GIT_LISTING.intersection(words):
            if not any("/" in word and word.strip("/") in self.repo.under for word in words):
                self.opaque = self.opaque or f"{self.path}:{node.lineno} 以 git {listing} 列出檔案"
        if name in ("import_module", "__import__") and not (node.args and isinstance(node.args[0], ast.Constant)):
            self.opaque = self.opaque or f"{self.path}:{node.lineno} 動態載入不明模組"
        if name not in ENUMERATE:
            return
        owner = node.func.value if isinstance(node.func, ast.Attribute) else None
        if isinstance(owner, ast.Name) and owner.id == "ast":
            return
        target = (node.args[0] if node.args else None) if owner is None or (
            isinstance(owner, ast.Name) and owner.id in ("os", "glob")) else owner
        value = self._value(target) if target is not None else None
        if value is None and target is not None and (self.path, ast.unparse(target)) in RUNTIME_LISTINGS:
            return
        if value is None or value.kind == "repo" and value.text.strip(WILD + "/") == "":
            self.opaque = self.opaque or f"{self.path}:{node.lineno} 列舉範圍不明的目錄"
        else:
            self._path(value._replace(kind="repo") if value.kind == "literal" else value)

    def _path(self, ref):
        self._found(self.repo.match(ref))

    def _found(self, result):
        named, listed = result
        text_only = {path for path in named if (self.path, path) in TEXT_ONLY}
        named = set(named) - text_only
        self.reads.update(text_only)
        self.edges.update(named)
        self.named.update(named)
        self.reads.update(listed)

    def _literal(self, text):
        # 內嵌程式碼的 import，例如 python -c 的探針。
        for match in re.finditer(r"\bfrom\s+([\w.]+)\s+import\s+([\w, ]+)|\bimport\s+([\w.]+)", text):
            for name in ([match[3]] if match[3] else [match[1]] + [
                    f"{match[1]}.{part.split()[0]}" for part in match[2].split(",") if part.split()]):
                self._add(self.repo.module(name, self.path))
        for token in re.findall(rf"[\w./\-{WILD}]+", text):
            token = token.rstrip(".")
            if "/" in token or re.search(r"\w\.\w", token):
                self._found(self.repo.literal(token, self.path))


def ancestors(path):
    """由檔案所在目錄往上到儲存庫根目錄，根目錄為空字串。"""
    while path:
        path = posixpath.dirname(path)
        yield path


def is_case(node):
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")


def called(node):
    return getattr(node.func, "attr", getattr(node.func, "id", None))


def is_join(node):
    if not isinstance(node, ast.Call) or not node.args:
        return False
    return called(node) == "joinpath" or (called(node) == "join" and isinstance(node.func, ast.Attribute)
                                          and getattr(node.func.value, "attr", None) == "path")


def leaves(node):
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [*leaves(node.left), *leaves(node.right)]
    if is_join(node):
        return [*([node.func.value] if called(node) == "joinpath" else []), *node.args]
    return [node]


def join(left, right):
    if right is not None and right.kind in ("repo", "temp"):
        return right
    tail = right.text if right else WILD
    if left is None:
        return Ref("float", tail)
    return Ref(left.kind, posixpath.join(left.text, tail) if not tail.startswith("/") else left.text + tail)


def up(ref, levels):
    if ref is None or ref.kind == "temp":
        return ref
    text = ref.text
    for _ in range(levels):
        if not text and ref.kind != "repo":
            return None
        text = posixpath.dirname(text)
    return ref._replace(text=text)


class Repository:
    def __init__(self, root):
        self.root = Path(root)
        self.files = sorted(name for name in git(root, "ls-files", "-z").split("\0") if name)
        self.known = set(self.files)
        self.by_name = {}
        for path in self.files:
            self.by_name.setdefault(posixpath.basename(path), []).append(path)
        self.under = {}
        for path in self.files:
            for directory in ancestors(path):
                self.under.setdefault(directory, []).append(path)
        del self.under[""]
        self.test_paths = sorted({next(directory for directory in ancestors(path)
                                       if posixpath.join(directory, "__init__.py") not in self.known)
                                  for path in self.tests()} - {""})
        self.modules, self.matches, self.from_tests = {}, {}, {}

    def text(self, path):
        return (self.root / path).read_text(encoding="utf-8", errors="replace")

    def existing(self, *paths):
        return [path for path in paths if path in self.known]

    def tests(self):
        return [path for path in self.files if is_test(path)]

    def load(self, path, whole=True):
        if (path, whole) not in self.modules:
            self.modules[path, whole] = Module(self, path, whole)
        return self.modules[path, whole]

    def module(self, name, source):
        """模組名稱可能對應的檔案，涵蓋沿途套件的 __init__.py。

        依序由儲存庫根目錄及引用者各層目錄查找。pytest 另把每個測試檔所在目錄放進 sys.path，
        任何模組都可能由那裡載入，所以一併列入。
        """
        parts = [part for part in name.split(".") if part]
        near = next(filter(None, (self._module(base, parts) for base in ["", *ancestors(source)])), [])
        if name not in self.from_tests:
            self.from_tests[name] = {path for base in self.test_paths for path in self._module(base, parts)}
        return self.from_tests[name].union(near)

    def _module(self, base, parts):
        for size in range(len(parts), 0, -1):
            stem = posixpath.join(base, *parts[:size])
            found = self.existing(stem + ".py", stem + "/__init__.py", stem + "/__main__.py")
            if found:
                return found
        return []

    def literal(self, token, source):
        """單獨字串：由儲存庫根目錄（前端為引用者目錄）起算的路徑、程式檔名，或模組名稱。回傳值同 match。"""
        path = posixpath.normpath(token.lstrip("/"))
        # Python 的相對路徑以工作目錄起算，前端模組以引用者所在目錄起算。
        relative = path if source.endswith(".py") else posixpath.normpath(posixpath.join(posixpath.dirname(source), token))
        if WILD in token:
            return self.match(Ref("literal", relative))
        named = set(self.existing(relative, path))
        if path.endswith((".py", *SCRIPT_SUFFIXES)):
            named.update(item for item in self.by_name.get(posixpath.basename(path), ())
                         if item.endswith("/" + path.lstrip("./")))
        listed = [*self.under.get(path, ()), *self.under.get(relative, ())] if "/" in token else []
        if not named and not listed and re.fullmatch(r"\w+(\.\w+)+", token):
            named.update(self.module(token, source))
        return named, listed

    def match(self, ref):
        """由儲存庫根目錄比對路徑樣式，分成指名的檔案與所在目錄被提到的檔案。沒有已知字元時不提供資訊。"""
        text = ref.text.replace(WILD, "\1")
        text = posixpath.normpath(text.strip("/")) if text.strip("/") else ""
        if ref.kind == "temp" or not re.search(r"\w", text) or text.startswith(".."):
            return [], []
        if ref.kind != "repo" and "/" not in text.partition("\1")[0] and "\1" in text:
            return [], []  # 例如 f"{key}.json"，前段的目錄才決定讀哪裡，已在該處登記
        if "\1" not in text:
            code = self.literal(text, "")[0] if ref.kind == "float" and text.endswith((".py", *SCRIPT_SUFFIXES)) else []
            return [*self.existing(text), *code], self.under.get(text, [])
        if text not in self.matches:
            pattern = re.compile(".*".join(re.escape(part) for part in re.split("\1+", text)) + "(/.*)?", re.S)
            found = [match for path in self.files if (match := pattern.fullmatch(path))]
            self.matches[text] = ([match[0] for match in found if match[1] is None],
                                  [match[0] for match in found if match[1] is not None])
        return self.matches[text]

    def reach(self, test):
        """測試檔用到的所有檔案。回傳 {檔案: 引用它的檔案} 與無法得知範圍的原因。"""
        parents, opaque = {test: None}, None
        queue = deque([(test, True)])
        for directory in ancestors(test):
            for path in self.existing(posixpath.join(directory, "conftest.py")):
                parents[path] = test
                queue.append((path, True))
        done = set(queue)
        while queue:
            current, whole = queue.popleft()
            module = self.load(current, whole)
            opaque = opaque or module.opaque
            for path in sorted(module.edges):
                parents.setdefault(path, current)
                item = (path, not is_test(path) or path in module.named or "*" in module.words
                        or not self.load(path, False).cases.isdisjoint(module.words | self.load(path, False).words))
                if item not in done and (path, True) not in done:
                    done.add(item)
                    queue.append(item)
            for path in sorted(module.reads):
                parents.setdefault(path, current)
        return parents, opaque


def chain(parents, path):
    found = [path]
    while parents[found[-1]] is not None:
        found.append(parents[found[-1]])
    return found[::-1]


def select(repo, changes):
    """回傳 (full_reasons, {測試檔: 理由清單})。full_reasons 非空就必須跑完整測試。"""
    if not changes:
        return ["差異是空的，無法確認這次要測什麼"], {}
    full = [f"{change.path}：{reason}（{change.status}）" for change in changes if (reason := shared_reason(change))]
    if full:
        return full, {}
    selected, used = {}, set()
    try:
        for test in repo.tests():
            parents, opaque = repo.reach(test)
            hits = [change.path for change in changes if change.path in parents]
            used.update(hits)
            reasons = ["引用：" + " -> ".join(chain(parents, path)) if path != test else f"測試檔本身有變更：{path}"
                       for path in hits]
            if opaque:
                reasons.append(f"每次都選：{opaque}")
            if reasons:
                selected[test] = reasons
    except (SyntaxError, ValueError, OSError, RecursionError) as error:
        return [f"無法分析引用：{error}"], {}
    full = [f"{change.path}：查不到會用到它的測試，影響範圍不明" for change in changes
            if change.path not in used and not isolated(change.path)]
    if not full and not selected:
        full = ["選不到任何測試"]
    return full, selected


def isolated(path):
    return path.startswith(ISOLATED) or path.endswith(".md")


def plan(root, base, head):
    try:
        head_sha = git(root, "rev-parse", "--verify", "--end-of-options", head + "^{commit}").strip()
        if git(root, "rev-parse", "HEAD").strip() != head_sha:
            raise Refused(f"head {head_sha} 不是目前檢出的提交")
        if git(root, "status", "--porcelain", "--untracked-files=no"):
            raise Refused("已追蹤檔案有未提交的修改，選案會與實際執行的內容不符")
    except ValueError as error:
        raise Refused(f"讀不到 Git 版本：{error}") from None
    changes, base_sha = [], None
    try:
        base_sha = git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
        changes = parse_diff(git(root, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--no-ext-diff",
                                 "--ignore-submodules=none", base_sha, head_sha))
    except ValueError as error:
        full, selected = [f"取不到 {base} 與 head 的差異：{error}"], {}
    else:
        full, selected = select(Repository(root), changes)
    return {
        "mode": "full" if full else "selected",
        "base": base_sha, "head": head_sha,
        "changes": [f"{change.status} {change.path}" for change in changes],
        "full_reasons": full,
        "pytest_args": FULL_ARGS if full else list(selected),
        "tests": {} if full else selected,
    }


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description="選出受影響的非資料庫 pytest 測試檔")
    parser.add_argument("--base", required=True, help="已通過完整檢查的基準提交")
    parser.add_argument("--head", default="HEAD", help="要測的提交，必須是目前檢出的版本")
    parser.add_argument("--run", nargs=argparse.REMAINDER, metavar="PYTEST_ARG", help="執行選中的測試，其後參數交給 pytest")
    args = parser.parse_args(argv)
    try:
        result = plan(root, args.base, args.head)
    except Refused as error:
        print(f"拒絕選案：{error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stdout if args.run is None else sys.stderr)
    if args.run is None:
        return 0
    sys.stderr.flush()
    return subprocess.run([sys.executable, "-m", "pytest", *result["pytest_args"], *args.run], cwd=root).returncode


if __name__ == "__main__":
    raise SystemExit(main())
