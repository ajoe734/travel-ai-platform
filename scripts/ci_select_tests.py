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
會列舉儲存庫根目錄或不明目錄、以 git 列檔或動態載入不明模組的測試，讀取範圍無法由字串得知，每次都選。
前段目錄不明但結尾已知的路徑，視為可能讀取每一個同名檔案或目錄。
人工讀過原始碼才放寬的引用只有 RUNTIME_LISTINGS 與 TEXT_ONLY 兩張清單。
仍可能看不到的引用：執行期才由外部資料組出的路徑、目錄與檔名都由變數得出的路徑，
以及 shell 萬用字元、find、tar 等外部程式自行走訪的檔案。所以本工具只決定快速檢查跑哪些測試，不取代完整檢查。
"""

from __future__ import annotations

import argparse
import ast
import itertools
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
PATHS = ("Path", "PosixPath", "PurePath", "PurePosixPath")
ENUMERATE = {"glob", "iglob", "rglob", "iterdir", "walk", "fwalk", "scandir", "listdir", "copytree"}
WALKERS = {"make_archive", "dircmp", "cmpfiles", "walk_packages", "iter_modules", "glob0", "glob1"}  # 不分析參數，一律視為範圍不明
OS_PARTS = {"pardir": "..", "curdir": ".", "sep": "/"}
GIT_LISTING = {"ls-files", "ls-tree", "archive", "grep"}
LOADERS = {"import_module", "__import__", "importorskip", "run_module"}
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
        self.listers = set()  # 由標準函式庫直接匯入的列舉函式名稱
        self.called = set()  # 直接呼叫的函式節點，用來分辨列舉與載入函式是被呼叫還是被當成值傳走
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
            if listing := re.search(r"\b(?:readdir|opendir|glob)(?:Sync)?\(|\bls-files\b|\bfind\s+[./$\"]", text):
                self.opaque = f"{path}:{text.count(chr(10), 0, listing.start()) + 1} 列舉範圍不明的目錄"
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
            return Ref("literal", string(node)) if string(node) is not None else None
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
            if isinstance(node.op, ast.Mod) and left:
                return self._filled(str.__mod__, left, getattr(node.right, "elts", [node.right]), seen)
            return None
        if isinstance(node, ast.Attribute) and node.attr in OS_PARTS:
            return Ref("literal", OS_PARTS[node.attr])
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return up(self._value(node.value, seen), 1)
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int)):
            return up(self._value(node.value.value, seen), node.slice.value + 1)
        if isinstance(node, ast.Call):
            name = called(node)
            if name in (*PATHS, "str", "fspath", "abspath", "realpath") and len(node.args) == 1:
                return self._value(node.args[0], seen)
            if name in ("resolve", "absolute", "as_posix") and isinstance(node.func, ast.Attribute):
                return self._value(node.func.value, seen)
            if name == "dirname" and node.args:
                return up(self._value(node.args[0], seen), 1)
            if name in ("format", "replace") and isinstance(node.func, ast.Attribute) and not node.keywords:
                return self._filled(getattr(str, name), self._value(node.func.value, seen), node.args, seen)
            if name in ("with_name", "with_suffix") and isinstance(node.func, ast.Attribute):
                return join(up(self._value(node.func.value, seen), 1), None)
            if is_join(node):
                parts = ([node.func.value] if name == "joinpath" else []) + node.args
                value = self._value(parts[0], seen)
                for part in parts[1:]:
                    value = join(value, self._value(part, seen))
                return value
        return None

    def _filled(self, function, template, args, seen):
        """參數全是已知字串的 %、format 與 replace 直接算出結果，否則回傳 None，由樣式本身的字串登記。"""
        values = [self._value(arg, seen) for arg in args]
        if not template or any(value is None or value.kind != "literal" for value in [template, *values]):
            return None
        words = [value.text for value in values]
        try:
            return Ref("literal", function(template.text, tuple(words)) if function is str.__mod__ else function(template.text, *words))
        except (ValueError, TypeError, LookupError, AttributeError):
            return None

    def _visit(self, node):
        if isinstance(node, ast.Import):
            for alias in node.names:
                self._add(self.repo.module(alias.name, self.path))
        elif isinstance(node, ast.ImportFrom):
            self._import_from(node)
        elif isinstance(node, ast.Constant):
            if string(node) is not None:
                self._literal(string(node))
            return
        elif isinstance(node, ast.JoinedStr):
            value = self._value(node)
            self._literal(value.text) if value.kind == "literal" else self._path(value)
            self._formatted(node)
            return
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) or is_join(node):
            value = self._value(node)
            if value is not None:
                self._path(value)
            if value is not None and value.kind != "literal":
                for leaf in leaves(node):
                    if isinstance(leaf, ast.JoinedStr):
                        self._formatted(leaf)
                    elif not isinstance(leaf, ast.Constant) and self._value(leaf) is None:
                        self._visit(leaf)
                return
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            value = self._value(node)
            if value is not None:
                self._literal(value.text) if value.kind == "literal" else self._path(value)
        elif isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
            value = self._value(node)
            if value is not None and value.kind == "repo":
                self._path(value)
                return
            if value is not None:
                self._path(value)  # 相對路徑以工作目錄起算，pytest 由儲存庫根目錄執行
            if isinstance(node, ast.Call):
                self._call(node)
            elif isinstance(node, ast.Attribute):
                self._loader(node, node.attr)
        elif isinstance(node, ast.Name):
            self._loader(node, node.id)
        elif isinstance(node, (ast.List, ast.Tuple)):
            words = constants(node.elts)
            if "git" in words:
                self._listing(node, words)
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
            if node.module in ("os", "glob", "shutil") and alias.name in ENUMERATE:
                self.listers.add(alias.name)
            if alias.asname:
                self._loader(node, alias.name)

    def _unknown(self, node, reason):
        self.opaque = self.opaque or f"{self.path}:{node.lineno} {reason}"

    def _loader(self, node, name):
        """列舉或載入函式被改名或當成值傳走時，看不到它的參數。"""
        if name in LOADERS and node not in self.called:
            self._unknown(node, "動態載入不明模組")
        # glob、walk 等也是常見的模組名或變數名，單獨的名稱只看確實由標準函式庫匯入的。
        if (name in ENUMERATE and node not in self.called and (not isinstance(node, ast.Name) or name in self.listers)
                and not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "ast")):
            self._unknown(node, "列舉範圍不明的目錄")

    def _listing(self, node, words):
        # git 列檔若在同一呼叫中只指定庫內目錄，範圍已由該字串登記。另有萬用樣式時仍是整個儲存庫。
        shell = [part for word in words for command in re.findall(r"\bgit\s([^|;&]*)", word) for part in command.split()]
        for listing in sorted(GIT_LISTING.intersection(words + shell)):
            if (not any("/" in word and word.strip("/") in self.repo.under for word in words)
                    or any("*" in word for word in words)):
                self._unknown(node, f"以 git {listing} 列出檔案")

    def _call(self, node):
        name = called(node)
        self.called.add(node.func)
        self._listing(node, constants(leaf for arg in node.args for leaf in getattr(arg, "elts", [arg])))
        if name in LOADERS:
            # 名稱是常數時，_literal 已登記該模組。相對名稱與 __import__ 的 fromlist 還取決於其他參數。
            value = self._value(node.args[0]) if node.args else None
            if (value is None or value.kind != "literal" or WILD in value.text or value.text.startswith(".")
                    or name == "__import__" and (len(node.args) > 1 or node.keywords)):
                self._unknown(node, "動態載入不明模組")
        if name in ENUMERATE:
            self._enumerate(node, name)
        if name in WALKERS:
            self._unknown(node, "列舉範圍不明的目錄")
        if name == "getattr" and ENUMERATE.union(LOADERS).intersection(constants(node.args[1:2])):
            self._unknown(node, "以 getattr 取得列舉或載入函式")

    def _enumerate(self, node, name):
        owner = node.func.value if isinstance(node.func, ast.Attribute) else None
        if isinstance(owner, ast.Name) and owner.id == "ast":
            return
        function = owner is None or isinstance(owner, ast.Name) and owner.id in ("os", "glob", "shutil")
        target = (node.args[0] if node.args else None) if function else owner
        value = self._value(target) if target is not None else None
        if value is None and target is not None and (self.path, ast.unparse(target)) in RUNTIME_LISTINGS:
            return
        if function and value is not None and name in ("glob", "iglob"):
            # 萬用字元之前的固定目錄才是列舉範圍。
            fixed = itertools.takewhile(lambda part: not re.search(r"[*?\[]", part), value.text.split("/"))
            value = value._replace(text="/".join(fixed))
        outside = (any(keyword.arg in ("root_dir", "dir_fd") for keyword in node.keywords)
                   or not function and any(".." in word for word in constants(node.args)))
        if value is None or outside or not self._path(value):
            self._unknown(node, "列舉範圍不明的目錄")

    def _path(self, ref):
        """登記路徑。無法界定範圍時回傳 False。"""
        found = self.repo.match(ref)
        self._found(found or ([], []))
        return found is not None

    def _found(self, result):
        named, listed = result
        text_only = {path for path in named if (self.path, path) in TEXT_ONLY}
        named = set(named) - text_only
        self.reads.update(text_only)
        self.edges.update(named)
        self.named.update(named)
        self.reads.update(listed)

    def _literal(self, text):
        if self.path.endswith(".py"):
            text = re.sub(r"%(?:\(\w+\))?[-.\d]*[sdr]|\{\w*(?:![rsa])?(?::[^{}\s]*)?\}", WILD, text)  # 執行時才填入的格式欄位
        # 內嵌程式碼的 import 與 python -m，例如 python -c 的探針。
        for match in re.finditer(r"\bfrom\s+([\w.]+)\s+import\s+\(?([\w,\s]+)|\bimport\s+([\w., ]+)"
                                 r"|(?:\s-m\s+|\b(?:import_module|__import__)\(\s*['\"])([\w.]+)", text):
            names = [part.split()[0] for part in (match[2] or match[3] or match[4]).split(",") if part.split()]
            for name in [match[1], *(f"{match[1]}.{name}" for name in names)] if match[1] else names:
                self._add(self.repo.module(name, self.path))
        if self.path.endswith(".py") and re.fullmatch(r"\w+", text):
            # 單段名稱可能是模組（import_module、importorskip、-m、pytest_plugins）或沒有副檔名的檔案。
            self._add(self.repo.module(text, self.path))
            self._found((self.repo.ending(text), []))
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


def string(node):
    """常數節點的文字。路徑也可以寫成 bytes。"""
    value = node.value
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value if isinstance(value, str) else None


def constants(nodes):
    return [node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def is_join(node):
    if not isinstance(node, ast.Call) or not node.args:
        return False
    return (called(node) == "joinpath" or called(node) in PATHS and len(node.args) > 1
            or called(node) == "join" and isinstance(node.func, ast.Attribute)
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
        self.modules, self.matches, self.names, self.from_tests = {}, {}, {}, {}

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
        key = name, posixpath.dirname(source)
        if key not in self.names:
            parts = [part for part in name.split(".") if part]
            near = next(filter(None, (self._module(base, parts) for base in ["", *ancestors(source)])), [])
            if name not in self.from_tests:
                self.from_tests[name] = {path for base in self.test_paths for path in self._module(base, parts)}
            self.names[key] = self.from_tests[name].union(near)
        return self.names[key]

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
            return self.match(Ref("literal", relative)) or ([], [])
        named = set(self.existing(relative, path))
        if source.endswith(".py") or path.endswith((".py", *SCRIPT_SUFFIXES)):
            named.update(self.ending(path))
        listed = [*self.under.get(path, ()), *self.under.get(relative, ())] if "/" in token else []
        if not listed and re.fullmatch(r"\w+(\.\w+)+", token):
            named.update(self.module(token, source))
        return named, listed

    def ending(self, path):
        """前段目錄不明，但結尾的檔名已知：每一個同名檔案都可能被讀取。"""
        path = re.sub(r"^(\.{0,2}/)+", "", path)
        return [item for item in self.by_name.get(posixpath.basename(path), ()) if f"/{item}".endswith(f"/{path}")]

    def match(self, ref):
        """由儲存庫根目錄比對路徑樣式，分成指名的檔案與所在目錄被提到的檔案。前段不明時比對任何一層目錄。

        樣式是儲存庫根目錄、在庫外或沒有已知的路徑段時回傳 None，表示無法界定範圍。
        """
        if ref.kind == "temp":
            return [], []
        text, anywhere = ref.text.replace(WILD, "\1").strip("/"), ref.kind == "float"
        if ref.kind != "repo" and "/" not in text.partition("\1")[0] and "\1" in text:
            # 例如 f"{key}.json"：不完整的第一段不提供資訊，由其後的路徑段比對。
            text, anywhere = text.rpartition("\1")[2].partition("/")[2], True
        text = posixpath.normpath(text) if text else ""
        if not re.search(r"\w", text) or text.startswith(".."):
            return None
        if not anywhere and "\1" not in text:
            return self.existing(text), self.under.get(text, [])
        if (text, anywhere) not in self.matches:
            parts = re.split("\1+", text)
            pattern = re.compile(("(?:.*/)?" if anywhere else "") + ".*".join(map(re.escape, parts)) + "(/.*)?", re.S)
            longest = max(parts, key=len)  # 先用子字串排除大部分檔案
            found = [match for path in self.files if longest in path and (match := pattern.fullmatch(path))]
            self.matches[text, anywhere] = ([match[0] for match in found if match[1] is None],
                                            [match[0] for match in found if match[1] is not None])
        return self.matches[text, anywhere]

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
