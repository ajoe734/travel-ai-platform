#!/usr/bin/env python3
"""依變更清單選出受影響的非資料庫 pytest 測試檔；無法可靠判斷時跑現行完整非資料庫測試。

    python3 scripts/ci_select_tests.py --base <提交> [--head HEAD] [--parallel-selected] [--run [pytest 參數 ...]]

標準輸出是 JSON：mode（selected 或 full）、逐項變更、pytest_args 與每個選中檔的理由。--run 另外執行
pytest 並沿用它的退出碼，選案 JSON 改寫到標準錯誤，其後的參數原樣交給 pytest。mode 為 full 時，
測試範圍與 `make test` 的 pytest 步驟相同，包含 tests/ 以外的 GitHub bus 測試。
逐檔選案也必跑 tests/full_v1/inventory/ 下的清冊驗收，和受影響的測試合併後只跑一次。
--parallel-selected 只將已選出的測試檔交錯分給兩個 pytest 程序。兩組都等到結束，任一組失敗就傳回失敗碼。
快速和完整命令都以 -p 載入本檔，拒絕缺檔、重複案例或 pytest 再次過濾掉已選案例。

PR 執行檢出的是合併提交，base 用 HEAD^1，checkout 需要 fetch-depth: 2。差異直接比較兩個版本的檔案樹，
不找 merge-base，因此 base 應為已通過完整檢查的提交。

擴為完整測試（full_reasons 說明原因）：取不到差異、差異是空的、刪除、改名（視為刪除舊路徑加新增
新路徑）、型別變更、符號連結與子模組、共用依賴、Python 語法錯誤，以及不在隔離區又查不到測試會用到的路徑。
拒絕執行（退出碼 2，標準輸出空白）：讀不到 Git 版本、head 不是目前檢出的提交、已追蹤檔案有未提交的修改。

影響範圍由靜態引用推得：Python import（含函式內）、套件 __init__.py、模組名稱，以及程式與 JSON 內的路徑字串。
會列舉儲存庫根目錄或不明目錄、以 git 列檔或動態載入不明模組的測試，讀取範圍無法由字串得知，每次都選。
前段目錄不明但結尾已知的路徑，視為可能讀取每一個同名檔案或目錄。
人工讀過原始碼才放寬的只有 RUNTIME_LISTINGS、LIMITED_ARGUMENTS、TEMPORARY_ONLY 與 TEXT_ONLY 四張清單。
只由常數組成的字串與路徑運算會直接算出結果。匯入的模組在已知位置找不到時，任何目錄的同名模組都算；
測試或它用到的程式改了 sys.path 或工作目錄時，那些目錄裡的同名模組也算，即使根目錄已經有一個。
執行 eval、exec，以算不出來的名稱載入模組、執行 python -m 與 python -c，或以子程序執行整批測試，也每次都選。
字串內的 Python 程式碼以同一套規則分析。
以名稱取得測試函式時，名稱算得出來就追那個函式，算不出來而且測試模組有交給別的函式時，就追該測試檔的全部函式。
讀檔、執行腳本與外部程式的位置由 Trace 跨檔案追蹤來源。能算出範圍、位於暫存目錄，或檔名整段來自程式或 JSON
內的字串時才算已知；由環境變數等外部資料決定、由片段拼成、來源太複雜，或外部程式會走訪目前目錄時，每次都選。
仍可能看不到的引用：第三方套件或外部程式依自己的設定讀取的檔案，例如命令列以外的設定檔與外掛，以及
用 WALKING 與 FILE_ARGUMENT 沒有列出的程式或函式讀檔。所以本工具只決定快速檢查跑哪些測試，不取代完整檢查。
"""

from __future__ import annotations

import argparse
import ast
import functools
import hashlib
import itertools
import json
import operator
import posixpath
import re
import shlex
import subprocess
import sys
import textwrap
import warnings
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
BUS_TEST = "tools/development-orchestrator/test_github_bus.py"
FULL_ARGS = ["tests", BUS_TEST, "--ignore=tests/db"]
SELF = "scripts/ci_select_tests.py"

# 影響全部測試的檔案。conftest.py 與測試目錄的 __init__.py 會改變收集方式，另在 shared_reason 判斷。
SHARED = {SELF, ".github/workflows/repository-validation.yml", "db/requirements.txt", ".gitignore", ".gitattributes",
          "Makefile", "docs/architecture/oss-inventory/environment.lock",
          "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "setup.py"}
# 先查測試本身及其引用（含派工器模擬）。以下區域未被引用的其餘檔案不影響非資料庫測試。
ISOLATED = ("docs/", "support/unblock/", "tools/development-orchestrator/", "tests/db/", "tests/full_v1_browser/",
            ".github/")

WILD = "\0"  # 路徑中無法靜態得知的一段
TOKEN = rf"[\w./\-{WILD}]+"  # 內嵌在指令或文字中的路徑。含其他字元的檔名另由完整字串與 Repository.odd 比對
PATH_PARTS = {"name", "stem", "suffix", "parent", "parents", "parts"}
PATHS = ("Path", "PosixPath", "PurePath", "PurePosixPath")
ENUMERATE = {"glob", "iglob", "rglob", "iterdir", "walk", "fwalk", "scandir", "listdir", "copytree"}
WALKERS = {"make_archive", "dircmp", "cmpfiles", "walk_packages", "iter_modules", "glob0", "glob1", "create_archive",
           "compile_dir", "compile_path", "copy_tree", "discover", "writepy"}  # 不分析參數，一律視為範圍不明
OS_PARTS = {"pardir": "..", "curdir": ".", "sep": "/"}
GIT_LISTING = {"ls-files", "ls-tree", "archive", "grep"}
NAMESPACE = {"globals", "vars", "dir", "getmembers", "getmembers_static", "__dict__", "*"}  # 不指名就取得模組內所有函式
UNNAMED = "?"  # 以算不出來的名稱取得屬性，可能是模組內任何一個函式
GETTERS = {"getattr", "getattr_static", "attrgetter", "methodcaller", "__getattribute__"}  # 以名稱取得屬性
RUNNERS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "system", "popen",
           "create_subprocess_shell", "create_subprocess_exec", "posix_spawn", "posix_spawnp",
           *(kind + end for kind in ("exec", "spawn") for end in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe"))}
OPERATORS = {ast.Add: operator.add, ast.Mod: operator.mod, ast.Div: operator.truediv}
OS_PATH = {"join", "split", "splitext", "basename", "dirname", "normpath"}  # 只處理文字的 os.path 函式
LOADERS = {"import_module", "__import__", "importorskip", "run_module", "resolve_name", "find_spec", "locate", "safeimport",
           "find_loader", "loadTestsFromName", "loadTestsFromNames"}
EVALUATE = {"eval", "exec"}  # 執行的程式碼不分析，一律視為會載入不明模組
SNIPPETS = {"timeit", "runsource", "runcode"}  # 執行第一個參數的程式碼，常數由 _code 分析
SPECIAL = ENUMERATE | WALKERS | LOADERS | EVALUATE
LIBRARIES = {"os", "glob", "shutil", "pkgutil", "importlib", "runpy", "builtins"}  # 有上列函式的標準模組
ANY = "*"  # 取用字典時算不出來的名稱
TRACE_LIMIT = 40_000  # 一個測試檔最多追蹤的步數，超過就每次都選。以步數而不是時間計算，結果才能重現
# Trace 可以證明的來源：範圍已登記的位置、暫存目錄、JSON 內的字串、對不到庫內檔案的文字、取出一部分也不會是檔名的編號。
KNOWN, TEMP, JSON, PLAIN, NUMBER = "known", "temp", "json", "plain", "number"
OUTSIDE = {"environ", "environb", "getenv", "getenvb", "argv", "stdin", "input", "urlopen"}  # 內容由外部決定
VARIABLE = "\1"  # shell 指令中由環境變數決定的部分
WALKING = {"find", "grep", "egrep", "fgrep", "rg", "ag", "ack", "ls", "tree", "du", "tar", "zip", "cp", "rsync", "diff",
           "cat"}  # 會讀取檔案的常用程式
WRAPPERS = {"env", "sudo", "time", "timeout", "nice", "nohup", "exec", "command", "xargs", "do", "then", "else",
            "if", "while", "!", "stdbuf"}
QUIET = {"git", "echo", "cd", "printf", "export", "psql", "kill", "test", "[", "set", "local", "return", "exit",
         "case", ":", "mkdir"}  # 參數不是要讀的檔案
NAMELESS = {"int", "float", "bool", "len", "UUID", "uuid4", "uuid5", "digest", "hexdigest", "isoformat"}  # 結果不會是檔案位置
KEEPS = {*PATHS, "str", "fspath", "abspath", "realpath", "normpath", "resolve", "absolute", "expanduser", "as_posix", "encode", "decode",
         "strip", "lstrip", "rstrip", "list", "tuple", "set", "frozenset", "sorted", "reversed", "iter", "next", "enumerate", "zip", "min",
         "max", "filter", "chain", "product", "items", "values", "keys", "get", "pop", "popitem", "copy", "deepcopy", "cast", "files",
         "SimpleNamespace", "reader", "DictReader", "joinpath", "commonpath"}  # 回傳值就是原本的內容，不會改寫文字
FILLS = {"append", "appendleft", "extend", "extendleft", "insert", "add", "update", "setdefault", "put", "put_nowait"}  # 放進容器
SPECIAL_METHODS = {"__call__", "__getitem__", "__getattr__", "__iter__", "__next__", "__enter__", "__str__", "__fspath__", "__format__",
                   "__add__", "__radd__", "__truediv__", "__rtruediv__", "__missing__"}  # 不必寫出名稱就會執行，結果可能是檔案位置
TEMPORARY = {"mkdtemp", "mkstemp", "mktemp", "gettempdir", "TemporaryDirectory", "NamedTemporaryFile", "TemporaryFile"}
FIXTURES = {"tmp_path", "tmpdir", "tmp_path_factory", "tmpdir_factory"}
CUTS = {"replace", "removeprefix", "removesuffix", "split", "rsplit", "partition", "rpartition", "splitlines", "format", "join",
        "lower", "upper", "with_suffix", "with_stem", "splitext", "basename", "group", "groups", "translate", "relative_to"}
READERS = {"read_text", "read_bytes"}
METHODS = {*READERS, "open", "stat", "lstat", "exists", "is_file", "is_dir"}  # 路徑物件自己的方法
# 讀取、複製或執行檔案的函式，以及檔案位置是第幾個參數。
FILE_ARGUMENT = {**dict.fromkeys((*READERS, "open", "FileIO", "copyfile", "copy", "copy2", "move", "link", "symlink", "ZipFile",
                                  "TarFile", "getline", "getsize", "stat", "lstat", "cmp", "parse", "loadtxt", "genfromtxt",
                                  "read_csv", "run_path", "exists", "isfile", "isdir", "is_file", "is_dir", "read", "write", "input", "connect"), 0),
                 "spec_from_file_location": 1, "SourceFileLoader": 1, "load_source": 1}
SWITCH = r"-[bBdEiIOPqRsSuvx]*m"  # python 的 -m，可與其他單字母選項及模組名稱連寫
CODE = SWITCH[:-1] + "c"  # python 的 -c，寫法同上
TESTERS = ("pytest", "py.test", "unittest")
# shell 指令換到哪個目錄。
CHANGE_DIRECTORY = re.compile(r"(?:^|[\s;&|({`'\"])(?:(?:cd|pushd)\s|env\s(?:[^;&|\n]*?\s)?(?:-C|--chdir[=\s]))\s*(?:-[-\w]*\s+)*['\"]?([^\s;&|)'\"]+)")
# 文字內的程式碼或指令載入了算不出名稱的模組。整段不是合法 Python 時（例如內嵌在 shell 指令）用它判斷。
DYNAMIC = re.compile(rf"\b(?:{'|'.join(sorted(LOADERS))})\((?!\s*(['\"])[\w.:]+\1\s*\))|\b(?:eval|exec)\("
                     rf"|\bimport\s+[\w., ]*{WILD}|\bfrom\s+[\w.]*{WILD}[\w.{WILD}]*\s+import\b")
# 前端程式讀取或載入的不是固定檔名，或執行另一個程式。
UNKNOWN_READ = re.compile(
    r"\b(?:(?:readFile|createReadStream)(?:Sync)?|import|require)\((?!\s*(?:new URL\(\s*)?(['\"`])[^'\"`$]*\1\s*[,)])"
    r"|\b(?<!\.)(?:spawn|execFile|exec|fork)(?:Sync)?\(")
# 逐一讀過原始碼、確認只列舉執行期暫存或證據目錄的運算式。運算式一改就不再相符，回到每次都選。
RUNTIME_LISTINGS = {
    ("tests/voice_evidence_test.py", "path.parent"),  # bundle(tmp_path) 寫出的清單所在目錄
    ("services/application/__main__.py", "root_dir"),  # 呼叫端傳入的靜態目錄，預設值 clients/full_v1 已由字串登記
    ("scripts/ragflow_live_measurement.py", "directory"),  # find_secret_leaks 檢查的證據目錄
    ("scripts/ragflow_live_measurement.py", "self.root"),  # State 的執行期狀態目錄
    ("scripts/ragflow_live_measurement.py", "state.evidence"),
}
# 逐一讀過原始碼、確認傳給外部程式前已限定為固定選項的參數，不可能是檔案位置。
LIMITED_ARGUMENTS = {
    ("scripts/run_full_v1.py", "cfg['store']"),  # phone_acceptance_configuration 以 require 限定為 north 或 south
}
# 讀過全文、確認自己只走訪與讀取執行期暫存目錄的檔案，以及當時內容的 SHA-256。內容一改就不再相符，回到每次都選。
# 它的 import 與指名的檔案照追，本身有變更時照常處理。
TEMPORARY_ONLY = {
    # 記錄測試在 pytest 暫存目錄內建立的 Git 倉庫。包裝 subprocess 只轉交原參數，指令在呼叫端分析
    "tests/conftest.py": "8d562fe6d885c1200b10a15c4734eb67a5c1aedcc494703129368b0466cb30ec",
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
    """與 FULL_ARGS 及 pytest 預設的測試檔命名規則使用相同收集範圍。"""
    if path == BUS_TEST:
        return True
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
    if name == "__init__.py" and ((path.startswith("tests/") and not path.startswith("tests/db/"))
                                  or posixpath.dirname(path) in ancestors(BUS_TEST)):
        return "測試目錄的 __init__.py 會改變收集方式"
    return None


class Module:
    """一個檔案的直接引用。

    edges 是指名使用的檔案，可能被執行，會再往下追。reads 是以目錄或萬用樣式帶到、或由 JSON 資料提到的檔案，
    只視為被讀取。opaque 是無法得知讀取範圍的原因。

    測試檔常被其他測試當成輔助模組匯入。whole=False 只看匯入時會執行或可被呼叫的部分，略去模組層 test_*
    函式的本體。cases 是那些函式的名稱，words 是本檔用到的識別字，供 reach 判斷是否有人真的用到它們。
    code 是本檔某個字串內的 Python 程式碼（ast），以同一套規則分析後由 _code 併回本檔。
    """

    def __init__(self, repo, path, whole=True, code=None):
        self.repo, self.path = repo, path
        self.edges, self.reads, self.opaque = set(), set(), None
        self.named, self.words, self.cases = set(), set(), set()
        self.listers = set()  # 由標準函式庫直接匯入的列舉函式名稱
        self.known = {}  # 常數運算式的結果，算不出來為 None
        self.called = set()  # 直接呼叫的函式節點，用來分辨列舉與載入函式是被呼叫還是被當成值傳走
        self.codes, self.at = set(), None  # 已分析的字串內程式碼，以及目前走訪的節點
        self.handed = set()  # 以模組物件取得的檔案，可能交給別的函式再取出其中的測試函式
        self.shadows = {}  # {目錄: 該目錄加入 sys.path 時會改為載入的檔案}
        self.bases = set()  # 本檔加入 sys.path 的目錄，或執行的程式所在目錄。不明時為 WILD
        self.flows = []  # 供 Trace 追蹤讀檔位置的來源
        self.adds, self.tar = None, False  # 以 add 加入不明目錄的位置，以及是否用到 tarfile。兩者可能在不同檔案
        if code is not None:
            self._bind(list(ast.walk(code)))
            self._visit(code)
            self.flows.append(Flow(self, code))
            return
        text = repo.text(path)
        if path.endswith(".py"):
            self.tar = "tarfile" in text
            tree = ast.parse(text, filename=path)
            if is_test(path):
                self.cases = {node.name for node in tree.body if is_case(node)}
            if not whole:
                tree.body = [part for node in tree.body for part in (defining(node) if is_case(node) else [node])]
            self._bind(list(ast.walk(tree)))
            self._visit(tree)
            self.flows.append(Flow(self, tree))
            for parent in ancestors(path):
                self._add(repo.existing(posixpath.join(parent, "__init__.py")))
            if path in TEMPORARY_ONLY and repo.digest(path) == TEMPORARY_ONLY[path]:
                self.opaque, self.adds, self.flows = None, None, []
        elif path.endswith(".json"):
            for word in re.findall(r'"(?:[^"\\]|\\.)*"', text):
                word = json.loads(word, strict=False)
                # 收據內的 pytest 案例名稱與指令、說明文字是紀錄，不是要讀的檔案。整段就是路徑時才算。
                if re.search(r"\s", word):
                    self._whole(word)
                elif "::" not in word:
                    self._literal(word)
            self.reads, self.edges = self.reads | self.edges, set()
        elif path.endswith(SCRIPT_SUFFIXES):
            for match in re.finditer(r"'([^'\n]+)'|\"([^\"\n]+)\"|`([^`]+)`", text):
                self._literal(re.sub(r"\$\{[^}]*\}", WILD, match[1] or match[2] or match[3]))
            if path.endswith(".sh"):  # shell 的路徑通常不加引號
                self._literal(re.sub(r"\$\{[^}]*\}|\$\w+", WILD, text))
            if listing := re.search(r"\b(?:readdir|opendir|glob)(?:Sync)?\(|\bls-files\b|\bfind\s+[./$\"]", text):
                self.opaque = f"{path}:{text.count(chr(10), 0, listing.start()) + 1} 列舉範圍不明的目錄"
            elif path.endswith(".sh") and walks(text):
                self.opaque = f"{path} {WALK.reason}"
            elif not path.endswith(".sh") and (reading := UNKNOWN_READ.search(text)):
                self.opaque = f"{path}:{text.count(chr(10), 0, reading.start()) + 1} 檔案位置不是固定的文字"
        self.bases.update(posixpath.dirname(name) for name in self.named if name.endswith(".py"))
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
        fixed = set()  # 只用來取固定名稱屬性的節點，其餘用法都可能把物件交給別的函式
        for node in nodes:
            if isinstance(node, ast.Attribute):
                fixed.add(node.value)
            elif (isinstance(node, ast.Call) and called(node) in ("getattr", "setattr", "delattr", "hasattr")
                    and len(node.args) > 1 and isinstance(node.args[1], ast.Constant)):
                fixed.add(node.args[0])
        self.loose = {node.id for node in nodes if isinstance(node, ast.Name) and node not in fixed}
        self.parts = {}  # 每個名稱被指定或加入過的所有內容，用來看出分段組成的指令
        for node in nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    self.parts.setdefault(getattr(target, "id", None), []).append(node.value)
            elif isinstance(node, ast.AugAssign):
                self.parts.setdefault(getattr(node.target, "id", None), []).append(node.value)
            elif isinstance(node, ast.Call) and called(node) in ("append", "extend", "insert"):
                self.parts.setdefault(getattr(getattr(node.func, "value", None), "id", None), []).extend(node.args)

    def _leaves(self, node, seen=()):
        """指令的各個參數，展開清單、相加、* 與變數。"""
        if isinstance(node, (ast.List, ast.Tuple)):
            inner = node.elts
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and self._constant(node) is None:
            inner = [node.left, node.right]
        elif isinstance(node, ast.Starred):
            inner = [node.value]
        elif isinstance(node, ast.Name) and node.id in self.parts and node.id not in seen:
            inner, seen = self.parts[node.id], (*seen, node.id)
        else:
            return [node]
        return [leaf for part in inner for leaf in self._leaves(part, seen)]

    def _value(self, node, seen=()):
        """把路徑運算式折成 Ref，不明時回傳 None。"""
        constant = self._constant(node)
        if (text := str(constant) if isinstance(constant, PurePosixPath) else string(constant)) is not None:
            return Ref("literal", text)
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
            if name in (*PATHS, "str", "fspath", "abspath", "realpath") and len(node.args) == 1:
                return self._value(node.args[0], seen)
            if name in ("resolve", "absolute", "as_posix") and isinstance(node.func, ast.Attribute):
                return self._value(node.func.value, seen)
            if name == "dirname" and node.args:
                return up(self._value(node.args[0], seen), 1)
            if name in ("with_name", "with_stem", "with_suffix") and isinstance(node.func, ast.Attribute):
                return join(up(self._value(node.func.value, seen), 1), None)
            if is_join(node):
                parts = ([node.func.value] if name == "joinpath" else []) + node.args
                value = self._value(parts[0], seen)
                for part in parts[1:]:
                    value = join(value, self._value(part, seen))
                return value
        return None

    def _constant(self, node):
        """只由常數組成的運算式直接算出結果，不明時回傳 None。"""
        if node not in self.known:
            self.known[node] = None  # 名稱互相引用時視為不明
            try:
                self.known[node] = self._compute(node)
            except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
                pass
        return self.known[node]

    def _compute(self, node):
        def known(part):
            if (value := self._constant(part)) is None:
                raise ValueError
            return value

        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            value = self._constant(self.names[node.id])
            return None if isinstance(value, (list, dict)) else value  # 內容可能在別處被修改
        if isinstance(node, ast.Attribute):
            if node.attr in OS_PARTS:
                return OS_PARTS[node.attr]
            owner = known(node.value)
            return getattr(owner, node.attr) if isinstance(owner, PurePosixPath) and node.attr in PATH_PARTS else None
        if isinstance(node, (ast.Tuple, ast.List)):
            return (tuple if isinstance(node, ast.Tuple) else list)(map(known, node.elts))
        if isinstance(node, ast.Dict):
            return {known(key): known(value) for key, value in zip(node.keys, node.values)}
        if isinstance(node, ast.JoinedStr):
            return "".join(map(known, node.values))
        if isinstance(node, ast.FormattedValue):
            convert = {115: str, 114: repr, 97: ascii}.get(node.conversion, lambda value: value)
            return format(convert(known(node.value)), known(node.format_spec) if node.format_spec else "")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -known(node.operand)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            left, right = known(node.left), known(node.right)
            return left * right if isinstance(left, str) and isinstance(right, int) and right < 1000 else None
        if isinstance(node, ast.BinOp):
            return OPERATORS[type(node.op)](known(node.left), known(node.right))
        if isinstance(node, ast.Subscript):
            if isinstance(node.slice, ast.Slice):
                ends = node.slice.lower, node.slice.upper, node.slice.step
                return known(node.value)[slice(*(end and known(end) for end in ends))]
            return known(node.value)[known(node.slice)]
        if isinstance(node, ast.Call):
            name, owner = called(node), node.func.value if isinstance(node.func, ast.Attribute) else None
            if name in PATHS:
                function = PurePosixPath
            elif name in ("str", "fspath"):
                function = str
            elif name in OS_PATH and getattr(owner, "attr", getattr(owner, "id", None)) in ("path", "posixpath"):
                function = getattr(posixpath, name)
            elif owner is not None and isinstance(value := known(owner), (str, bytes, PurePosixPath)):
                function = getattr(value, name)
            else:
                return None
            return function(*map(known, node.args), **{item.arg: known(item.value) for item in node.keywords})
        return None

    def _visit(self, node):
        if isinstance(node, ast.expr):
            self.at = node
            # 測試函式可能以名稱取得，名稱可以由常數算出，也可以交給另一個檔案去取。
            self.words.update(re.findall(r"\btest\w*", string(self._constant(node)) or ""))
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys" and alias.asname:
                    self.bases.add(WILD)  # 看不出是否改了 sys.path
                self._import(alias.name, None if "." in alias.name and not alias.asname else alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            self._import_from(node)
        elif isinstance(node, ast.Constant):
            if string(node.value) is not None:
                self._literal(string(node.value))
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
                self._unresolved(node)
                return
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            value = self._value(node)
            if value is not None and value.kind != "literal":
                self._path(value)
            if value is not None and value.kind in ("literal", "float"):  # 前段不明的也可能是指令
                self._literal(value.text)
        elif isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
            value = self._value(node)
            if value is not None:
                self._path(value)  # 相對路徑以工作目錄起算，pytest 由儲存庫根目錄執行
                if value.kind == "repo":
                    self._unresolved(node)
                    return
                if value.kind == "literal":
                    self._literal(value.text)
            if (isinstance(node, ast.Subscript) and string(self._constant(node.slice)) in SPECIAL
                    and re.search(r"\bvars\(|__$", ast.unparse(node.value))):
                self._unknown(node, "以名稱取得列舉或載入函式")
            if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Store):
                self.called.add(node.value)
            if self._search(node) and node not in self.called:
                self.bases.add(WILD)
            if isinstance(node, ast.Call):
                self._call(node)
            elif isinstance(node, ast.Attribute):
                self._loader(node, node.attr)
        elif isinstance(node, ast.Compare):
            self.called.update(node.comparators)  # 只檢查 sys.path 有沒有某個目錄
        elif isinstance(node, ast.Name):
            self._loader(node, node.id)
        elif isinstance(node, (ast.List, ast.Tuple)):
            self._switch(node, node.elts)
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

    def _unresolved(self, node):
        """路徑本身已登記，只再看組成它的運算式中算不出來的部分。"""
        for child in ast.iter_child_nodes(node):
            if isinstance(node, ast.Call) and child is node.func:
                child = getattr(child, "value", child)
            if isinstance(child, ast.expr) and self._value(child) is None:
                self._visit(child)
            else:
                self._unresolved(child)

    def _import(self, name, bound=None):
        found = self._module(name)
        if self._escapes(bound):
            self.handed.update(found)

    def _module(self, name):
        found = self.repo.imported(name, self.path)
        self._add(found)
        self._shadow(name)
        return found

    def _shadow(self, name):
        for base, paths in self.repo.elsewhere(name).items():
            self.shadows.setdefault(base, set()).update(paths)

    def _escapes(self, bound):
        """以 bound 這個名稱匯入的模組是否可能被別的函式取出不指名的屬性。沒有單一名稱時一律視為可能。"""
        return bound is None or bound in self.loose or not self.words.isdisjoint({*NAMESPACE, "__getattribute__"})

    def _import_from(self, node):
        base = node.module or ""
        if node.level:
            package = posixpath.dirname(self.path)
            for _ in range(node.level - 1):
                package = posixpath.dirname(package)
            base = ".".join(part for part in (package.replace("/", "."), base) if part)
        self._module(base)
        for alias in node.names:
            found = self._module(f"{base}.{alias.name}")
            if self._escapes(alias.asname or alias.name):
                self.handed.update(path for path in found if posixpath.basename(path) == alias.name + ".py")
            if node.module == "sys" and alias.name in ("path", "*"):
                self.bases.add(WILD)
            if node.module in ("os", "glob", "shutil") and alias.name in ENUMERATE:
                self.listers.add(alias.name)
            if alias.asname:
                self._loader(node, alias.name)

    def _unknown(self, node, reason):
        self.opaque = self.opaque or f"{self.path}{f':{node.lineno}' if node else ''} {reason}"

    def _loader(self, node, name):
        """列舉或載入函式被改名或當成值傳走時，看不到它的參數。"""
        if name == "__builtins__" or name in LOADERS and node not in self.called or name in EVALUATE:
            self._unknown(node, "動態載入不明模組")
        if name in GETTERS and node not in self.called:
            self.words.add(UNNAMED)
        if name == "add" and node not in self.called:
            self.adds = self.adds or f"{self.path}:{node.lineno} 以 tarfile 加入範圍不明的目錄"
        if name in WALKERS and node not in self.called:
            self._unknown(node, "列舉範圍不明的目錄")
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
        if name in RUNNERS:
            # 目錄名稱單獨當成參數，例如 cwd="docs" 與 ["cp", "-r", "docs", ...]。
            args = [*node.args, *(item.value for item in node.keywords)]
            words = [self._constant(leaf) for arg in args for leaf in self._leaves(arg)]
            for word in [part for word in words for part in (word if isinstance(word, (list, tuple)) else [word])
                         if isinstance(part, str)]:
                for token in [] if word in self.repo.known else map(posixpath.normpath, re.findall(TOKEN, word)):
                    if token in self.repo.under:
                        self.reads.update(self.repo.under[token])
                        self.bases.add(token)  # 可能是 cwd，python -c 與 -m 會由那裡載入模組
            for item in node.keywords:
                if item.arg is None:
                    self.bases.add(WILD)  # cwd 可能在展開的字典裡
                if (item.arg == "cwd" and "git" not in words[:1] and ast.unparse(item.value) != "None"
                        and (self.path, ast.unparse(item.value)) not in RUNTIME_LISTINGS):
                    self._base(self._value(item.value))
        self._listing(node, constants(leaf for arg in node.args for leaf in getattr(arg, "elts", [arg])))
        self._switch(node, node.args)
        stdin = next((item.value for item in node.keywords if item.arg == "input"), None)
        if name in RUNNERS and node.args and stdin is not None and self._value(stdin) is None:
            command = self._leaves(node.args[0])
            if self._python(command[:1]) and not any(  # 沒有腳本、-c 或 -m 時執行標準輸入的程式碼
                    text is None or not text.startswith("-") or re.match(f"{SWITCH}|{CODE}", text)
                    for text in map(self._text, command[1:])):
                self._unknown(node, "執行內容不明的程式碼")
        if name in SNIPPETS and node.args and self._value(node.args[0]) is None:
            self._unknown(node, "執行內容不明的程式碼")
        if name == "main" and isinstance(node.func, ast.Attribute):
            if (owner := getattr(node.func.value, "id", None)) == "pytest":
                self._tests(node, [self._text(leaf) for arg in node.args for leaf in self._leaves(arg)])
            elif owner in ("tarfile", "zipfile"):
                self._unknown(node, "列舉範圍不明的目錄")
        if name in ("add", "chdir", "move"):  # 處理整個目錄。add 也是集合的方法，不明的參數要等 reach 確認用到 tarfile
            target = next(iter([*node.args, *(item.value for item in node.keywords if item.arg == "name")]), None)
            value = self._value(target) if target is not None else None
            if name == "chdir":
                self._base(value)
            if not (value and self._path(value)) and name == "add":
                self.adds = self.adds or f"{self.path}:{node.lineno} 以 tarfile 加入範圍不明的目錄"
        owner = getattr(node.func, "value", None)
        if name in ("syspath_prepend", "addsitedir") or name in ("insert", "append") and self._search(owner):
            self._base(self._value(node.args[-1]) if node.args else None)
        if name in ("insert", "append", "pop", "remove"):
            self.called.add(owner)
        if name in GETTERS:
            self._getter(node, name)
        target = node.args[0] if node.args else None
        if name == "EntryPoint":
            target = next((item.value for item in node.keywords if item.arg == "value"), node.args[1] if node.args[1:] else None)
        # monkeypatch 的 setattr 與 delattr 省略物件時，第一個參數是完整名稱。
        by_name = isinstance(node.func, ast.Attribute) and (name, len(node.args)) in (("setattr", 2), ("delattr", 1))
        if (name in LOADERS or name == "EntryPoint" or by_name
                or name == "patch" and ast.unparse(node.func) in ("patch", "mock.patch", "unittest.mock.patch")):
            # 相對名稱與 __import__ 的 fromlist 還取決於其他參數。
            value = self._value(target) if target is not None else None
            if name in ("resolve_name", "EntryPoint") and value is not None:  # 冒號之後是模組內的名稱
                module, _, attribute = value.text.partition(":")
                value = value._replace(text=module)
                if WILD in attribute:
                    self.words.add(UNNAMED)
            if value is not None and value.kind == "literal" and WILD not in value.text:
                self._import(value.text)
            if (value is None or value.kind != "literal" or WILD in value.text or value.text.startswith(".")
                    or name == "__import__" and (len(node.args) > 1 or node.keywords)):
                self._unknown(node, "動態載入不明模組")
        if name in ENUMERATE:
            self._enumerate(node, name)
        if name in WALKERS:
            self._unknown(node, "列舉範圍不明的目錄")

    def _search(self, node):
        """是否為 sys.path。"""
        return isinstance(node, ast.Attribute) and node.attr == "path" and getattr(node.value, "id", None) == "sys"

    def _base(self, value):
        """登記加入 sys.path 或成為工作目錄的位置。儲存庫根目錄一律會查找，暫存目錄不含庫內檔案。"""
        path = posixpath.normpath(value.text) if value and value.kind in ("repo", "literal") else WILD
        if value is None or value.kind != "temp":
            self.bases.add("" if path == "." else path if path in self.repo.under else WILD)

    def _getter(self, node, name):
        """以名稱取得屬性。名稱算不出來時，可能取得模組內任何測試函式，或標準模組與路徑的列舉函式。"""
        owner = node.func.value if name == "__getattribute__" else node.args[0] if node.args else None
        names = node.args if name in ("attrgetter", "methodcaller", "__getattribute__") else node.args[1:2]
        known = {part for item in names for part in (string(self._constant(item)) or UNNAMED).split(".")}
        if UNNAMED in known or not names:
            if not (isinstance(owner, ast.Name) and owner.id == "self" and "self" not in self.parts):  # 物件自己的欄位不會是模組內的函式
                self.words.add(UNNAMED)
            value = self._value(owner) if owner is not None else None
            if getattr(owner, "id", None) in LIBRARIES or value is not None and value.kind != "temp":
                known |= SPECIAL
        if "path" in known and getattr(owner, "id", None) == "sys":
            self.bases.add(WILD)
        if "add" in known:
            self.adds = self.adds or f"{self.path}:{node.lineno} 以 tarfile 加入範圍不明的目錄"
        if not SPECIAL.isdisjoint(known):
            self._unknown(node, "以名稱取得列舉或載入函式")

    def _text(self, node):
        """參數的文字，算不出來的部分以 WILD 表示。整個不明時回傳 None，確定是檔案位置時回傳空字串。"""
        value = self._value(node)
        return None if value is None or value.kind == "float" else value.text if value.kind == "literal" else ""

    def _python(self, items):
        return any("python" in (self._text(item) or "") or "executable" in ast.unparse(item) for item in items)

    def _tests(self, node, words):
        """以子程序執行測試。沒有指明測試檔，或指定了整個目錄時，會用到那些測試的所有依賴。"""
        targets = [word for before, word in zip(["", *words], words)
                   if word is None or not (word.startswith("-") or re.fullmatch(r"-[pkmcoWnr]", before or ""))]
        if not targets or any(word is None or word.startswith(WILD) or word == "." or word.strip("/") in self.repo.under
                              for word in targets):
            self._unknown(node, "執行範圍不明的測試")

    def _switch(self, node, items):
        """參數清單中的 python -m 或 -c 之後是算不出來的內容。-m 也是 git 與 add_argument 的選項。"""
        words = [string(self._constant(item)) for item in items]
        if "git" in words or "commit" in words or isinstance(node, ast.Call) and called(node) == "add_argument":
            return
        for before, word in zip(words, words[1:]):
            if word and re.fullmatch(SWITCH, before or ""):
                self._shadow(word)
        if len(words) > 1 and None not in words and "python" not in " ".join(words):
            return  # 全由常數組成又沒有直譯器，例如旗標名稱的清單
        python = self._python(items)
        for index, word in enumerate(map(self._text, items)):
            after = items[index + 1] if index + 1 < len(items) else None
            if word and re.fullmatch(SWITCH, word) and (after is None or words[index + 1] is None):
                self._unknown(node, "動態載入不明模組")
            if python and word and (code := re.fullmatch(f"{CODE}(.*)", word, re.S)):
                if code[1].startswith(WILD) or not code[1] and (after is None or self._value(after) is None):
                    self._unknown(node, "執行內容不明的程式碼")
                self._literal(code[1])
            if word in TESTERS and (index == 0 or re.fullmatch(SWITCH, words[index - 1] or "")) or (
                    word and re.fullmatch(f"{SWITCH}(?:{'|'.join(TESTERS)})", word)):
                self._tests(node, [self._text(leaf) for item in items[index + 1:] for leaf in self._leaves(item)])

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

    def _whole(self, text):
        """整段字串就是含空格或標點的路徑。回傳是否找到。"""
        if "\n" in text or re.fullmatch(TOKEN, text):
            return False
        result = self.repo.literal(text, self.path)
        self._found(result)
        return any(result) and WILD not in text

    def _literal(self, text):
        if "PYTHONPATH" in text:
            self.bases.add(WILD)
        for target in CHANGE_DIRECTORY.findall(text):
            if re.search(f"[{WILD}$`]", target):
                self.bases.add(WILD)
            else:  # 前面可能已經換過目錄，結尾相同的都算
                self.bases.update(path for path in self.repo.under if f"/{path}".endswith("/" + posixpath.normpath(target).strip("/")))
        if self._whole(text):
            return
        for name, paths in self.repo.odd.items():
            if name in text or name in text.replace("\\", ""):  # shell 以反斜線跳脫空格
                self._found(([], paths) if name not in self.repo.by_name else (paths, []))
        if self.path.endswith(".py"):
            text = re.sub(r"%(?:\(\w+\))?[-.\d]*[sdr]|\{\w*(?:![rsa])?(?::[^{}\s]*)?\}", WILD, text)  # 執行時才填入的格式欄位
            if WILD in text:
                self._whole(text)
        # 內嵌程式碼的 import 與 python -m，例如 python -c 的探針。
        for match in re.finditer(r"\bfrom\s+([\w.]+)\s+import\s+\(?([\w,\s]+)|\bimport\s+([\w., ]+)"
                                 rf"|(?:(?:(?<=\s)|^)(?:{SWITCH}|-p)\s*['\"]?|\b(?:{'|'.join(LOADERS)})\(\s*['\"])"
                                 r"([A-Za-z_][\w.]*)", text):
            names = [part.split()[0] for part in (match[2] or match[3] or match[4]).split(",") if part.split()]
            for name in [match[1], *(f"{match[1]}.{name}" for name in names)] if match[1] else names:
                self._module(name)
        if self.path.endswith((".py", ".sh")):
            commands = [part for part in re.split(r"[|;&\n]", text) if not re.search(r"\bgit\b", part)]
            if any(re.search(rf"(?:(?<=\s)|^){SWITCH}\s*['\"]?[\w.]*[{WILD}$`]|(?:python[\d.]*|^{WILD})\s+-c\s*['\"]?[{WILD}$`]",
                             part) for part in commands):
                self._unknown(self.at, "動態載入不明模組")
            for part in commands:
                if run := re.search(rf"(?:(?:^|\s){SWITCH}\s*(?:{'|'.join(TESTERS)})|^\s*pytest)(?=\s)(.*)", part):
                    self._tests(self.at, run[1].split())
        if self.path.endswith((".py", ".sh")) and ("(" in text or WILD in text):
            self._code(text)
        if self.path.endswith(".py") and re.fullmatch(r"\w+", text):
            # 單段名稱可能是模組（import_module、importorskip、-m、pytest_plugins）或沒有副檔名的檔案。
            found = self.repo.module(text, self.path)
            self._add(found)
            self.handed.update(found)
        if self.path.endswith(".py") and (entry := re.fullmatch(r"([A-Za-z_][\w.]*):[A-Za-z_][\w.]*", text)):
            self._literal(entry[1])  # 進入點寫法，模組在冒號之前
        if self.path.endswith(".py") and re.fullmatch(r"[\w.\-]+", text):
            self._found((self.repo.ending(text), []))
        for token in re.findall(TOKEN, text):
            token = token.rstrip(".")
            if "/" in token or re.search(r"\w\.\w", token):
                self._found(self.repo.literal(token, self.path))

    def _code(self, text):
        """字串內的 Python 程式碼，例如 python -c 的探針。"""
        if text in self.codes:
            return
        self.codes.add(text)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(textwrap.dedent(text) if self.path.endswith(".py") else WILD)
        except (SyntaxError, ValueError):
            if DYNAMIC.search(text):
                self._unknown(self.at, "動態載入不明模組")
            if "sys.path" in text:
                self.bases.add(WILD)
            return
        for node in ast.walk(tree):
            node.lineno = self.at.lineno
        inner = Module(self.repo, self.path, code=tree)
        self.edges |= inner.edges
        self.reads |= inner.reads
        self.named |= inner.named
        self.words |= inner.words
        self.handed |= inner.handed
        self.flows += inner.flows
        self.bases |= inner.bases
        for base, paths in inner.shadows.items():
            self.shadows.setdefault(base, set()).update(paths)
        self.opaque, self.adds = self.opaque or inner.opaque, self.adds or inner.adds


class Unknown(NamedTuple):
    """證明不了讀取範圍的來源。同時有好幾種時取 level 最高的。"""
    level: int  # 3 以上確定是檔案位置或外部資料。以下可能只是普通文字，直接拿去開檔才算，當成外部程式的參數不算
    reason: str


PIECE = Unknown(0, "檔案位置由片段拼成")
WALK = Unknown(3, "執行的外部程式會走訪範圍不明的目錄")
RAW = Unknown(2, "檔案位置由另一個檔案的內容決定")  # 確定不是 JSON
CONTENT = Unknown(1, "檔案位置由另一個檔案的內容決定")  # JSON 以外的格式不會登記其中的字串
OUTPUT = Unknown(2, "檔案位置由外部程式的輸出決定")
GIT = Unknown(1, "檔案位置由 Git 的輸出決定")  # 列檔另由 Module._listing 判斷，其餘多為提交編號
OUTER = Unknown(4, "檔案位置由外部資料決定")


class Param(NamedTuple):
    function: ast.AST
    name: str


class Imported(NamedTuple):
    name: str  # 原名，匯入整個模組時為空字串
    inside: bool  # 是否為庫內模組


class Keyed(NamedTuple):
    """以固定名稱放進字典的內容。"""
    name: str
    value: ast.AST


class Part(NamedTuple):
    """拆開多個值時的第幾個。"""
    value: ast.AST
    index: int


class Scope:
    def __init__(self, parent=None, function=None):
        self.parent, self.function, self.names = parent, function, {}

    def find(self, name):
        scope = self
        while scope is not None:
            if name in scope.names:
                return scope.names[name]
            scope = scope.parent
        return None


class Flow:
    """一段程式內的資料來源：名稱在哪裡被指定、函式由哪裡呼叫，以及在哪裡讀檔或執行外部程式。由 Trace 跨檔案追蹤。"""

    def __init__(self, module, tree):
        self.module, self.repo, self.top = module, module.repo, Scope()
        self.scopes, self.refs = {}, {}
        self.keys = {}  # 函式節點的呼叫名稱。__init__ 以類別名稱呼叫
        self.functions, self.returns, self.fields = {}, {}, {}  # 同名函式、各函式的回傳值、類別的欄位
        self.methods, self.fixtures, self.special = set(), set(), {}  # 特殊方法以類別名稱登記
        self.patched = {}  # 由別處改寫的模組變數
        self.keyed, self.defaults = {}, {}  # 字典中以固定名稱存放的內容、命令列參數的預設值
        self.calls, self.passed, self.values = {}, {}, {}  # 同名的呼叫、當成參數傳給別的呼叫、同名屬性被指定的內容
        self.dynamic = []  # 以不明的名稱取得函式後的呼叫
        self.loose, self.indirect = {}, []  # 存進變數或容器的函式名稱，以及呼叫對象不是固定名稱的呼叫
        self.sinks = []  # (種類, 節點)
        self.commands = set()  # 直接交給 subprocess 等函式的指令
        self.aliases = {}  # 改名後的讀檔函式
        self.pending = []  # 等所有名稱都登記後才處理的呼叫
        self._walk(tree, self.top, None)
        for call in self.pending:
            self._called(*call)
        for name, original in self.aliases.items():
            for call in self.calls.get(name, ()):
                self.sinks.append(("file", call, [*call.args, *(item.value for item in call.keywords)][:2]))

    def ref(self, node):
        if node not in self.refs:
            self.refs[node] = self.module._value(node)
        return self.refs[node]

    def library(self, node):
        """呼叫的是標準函式庫或第三方模組的函式。"""
        owner = node.func.value if isinstance(node.func, ast.Attribute) else node.func
        while isinstance(owner, ast.Attribute):
            owner = owner.value
        if not isinstance(owner, ast.Name):
            return False
        found = self.scopes[node].find(owner.id)
        return bool(found) and all(isinstance(item, Imported) and not item.inside for item in found)

    def _bind(self, target, value, scope, whole=False):
        if isinstance(target, ast.Name):
            scope.names.setdefault(target.id, []).append(value)
            if getattr(value, "attr", getattr(value, "id", None)) in FILE_ARGUMENT:
                self.aliases[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            pairs = value.elts if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts) else ()
            for index, item in enumerate(target.elts):
                part = Part(value, index) if whole and isinstance(value, ast.Call) else value
                self._bind(item, pairs[index] if pairs else part, scope)
        elif isinstance(target, ast.Starred):
            self._bind(target.value, value, scope)
        else:
            self._fill(target, value, scope)

    def _fill(self, owner, value, scope):
        """把內容放進既有的物件：屬性、字典或清單。"""
        while isinstance(owner, ast.Subscript) or isinstance(owner, ast.Call) and called(owner) in ("setdefault", "get"):
            key = owner.slice if isinstance(owner, ast.Subscript) else owner.args[0]
            owner = owner.value if isinstance(owner, ast.Subscript) else getattr(owner.func, "value", None)
            if (name := string(self.module._constant(key))) is not None:
                value = Keyed(name, value)
        if isinstance(owner, ast.Attribute):
            self.values.setdefault(owner.attr, []).append(value)
            if any(isinstance(item, Imported) for item in scope.find(_root_name(owner)) or ()):
                self.patched.setdefault(owner.attr, []).append(value)
        elif isinstance(owner, ast.Call) and called(owner) in ("globals", "vars", "locals") and isinstance(value, Keyed):
            self.patched.setdefault(value.name, []).append(value.value)
        elif isinstance(owner, ast.Name):
            found = scope.find(owner.id)
            (scope.names.setdefault(owner.id, []) if found is None else found).append(value)
        elif isinstance(value, Keyed):  # 不知道放進哪個字典
            self.keyed.setdefault(value.name, []).append(value.value)

    def _walk(self, node, scope, parent):
        self.scopes[node] = scope
        inner = scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            name = getattr(node, "name", None)
            if name is None and isinstance(parent, ast.Assign):
                name = getattr(parent.targets[0], "id", None)
            owner = scope.function if isinstance(scope.function, ast.ClassDef) else None
            self.keys[node] = owner.name if owner and name == "__init__" else name
            self.functions.setdefault(self.keys[node], []).append(node)
            if any("fixture" in ast.unparse(item) for item in getattr(node, "decorator_list", ())):
                self.fixtures.add(node)
            if owner and name != "__init__":
                self.methods.add(node)
            if owner and name in SPECIAL_METHODS:
                self.special.setdefault(owner.name, []).append(node)
            inner = Scope(scope.parent if owner else scope, node)
            for arg in ast.walk(node.args):
                if isinstance(arg, ast.arg):
                    inner.names[arg.arg] = [Param(node, arg.arg)]
            if isinstance(node, ast.Lambda):
                if not isinstance(parent, (ast.Call, ast.keyword, ast.Assign)):
                    self.loose[node] = [node]
                self.returns.setdefault(node, []).append(node.body)
            for part in [*getattr(node, "decorator_list", ()), *node.args.defaults, *filter(None, node.args.kw_defaults)]:
                self._walk(part, scope, node)
        elif isinstance(node, ast.ClassDef):
            inner = Scope(scope, node)
            self.fields[node.name] = [item.target.id for item in node.body
                                      if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)]
            for item in node.body:
                for target in getattr(item, "targets", [getattr(item, "target", None)]):
                    if isinstance(target, ast.Name) and getattr(item, "value", None) is not None:
                        self.values.setdefault(target.id, []).append(item.value)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                module = alias.name if isinstance(node, ast.Import) else node.module or ""
                inside = bool(getattr(node, "level", 0) or self.repo.imported(module, self.module.path))
                name = "" if isinstance(node, ast.Import) else alias.name
                self._bind(ast.Name(alias.asname or alias.name.split(".")[0]), Imported(name, inside), scope)
                if alias.asname and name in FILE_ARGUMENT:
                    self.aliases[alias.asname] = node
        elif isinstance(node, ast.Global):
            for name in node.names:
                scope.names[name] = self.top.names.setdefault(name, [])
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            for target in getattr(node, "targets", None) or [node.target]:
                if node.value is not None:
                    self._bind(target, node.value, scope, True)
        elif isinstance(node, ast.AugAssign):
            joined = ast.copy_location(ast.BinOp(node.target, node.op, node.value), node)
            self.scopes[joined] = scope
            self._fill(node.target, joined, scope)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            self._bind(node.target, node.iter, scope)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            self._bind(node.optional_vars, node.context_expr, scope)
        elif isinstance(node, ast.Match):
            for part in ast.walk(node):
                if name := getattr(part, "rest", None) or isinstance(part, (ast.MatchAs, ast.MatchStar)) and part.name:
                    scope.names.setdefault(name, []).append(node.subject)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            scope.names.setdefault(node.name, []).append(PIECE)  # 錯誤訊息可能含有檔案位置
        elif isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)) and node.value is not None:
            self.returns.setdefault(scope.function, []).append(node.value)
        elif isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            if posixpath.basename(self.module._text(node.elts[0]) or "") in WALKING:
                self.sinks.append(("text", node, None))
        elif isinstance(node, (ast.Constant, ast.JoinedStr)) and isinstance(
                parent, (ast.Call, ast.keyword, ast.Assign, ast.Return, ast.List, ast.Tuple)):
            if (self.module._text(node) or "").partition(" ")[0] in WALKING and " " in self.module._text(node):
                self.sinks.append(("text", node, ()))
        elif isinstance(node, ast.Call):
            self.pending.append((node, scope, parent))
        elif isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            if not isinstance(parent, (ast.Call, ast.Attribute, ast.keyword)):  # Lambda 沒有名稱，以節點本身登記
                self.loose.setdefault(getattr(node, "attr", getattr(node, "id", None)), []).append(node)
            if (getattr(node, "attr", None) in READERS and not (isinstance(parent, ast.Call) and parent.func is node)
                    and getattr(node.value, "id", None) not in PATHS):
                self.sinks.append(("file", node, [node.value]))
        done = set()  # 裝飾器與預設參數已在函式之外的範圍走過
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            done = {*getattr(node, "decorator_list", ()), *node.args.defaults, *node.args.kw_defaults}
        done |= {getattr(node, "annotation", None), getattr(node, "returns", None)}  # 型別註記不是使用
        for child in ast.iter_child_nodes(node):
            for part in ast.iter_child_nodes(child) if isinstance(child, ast.arguments) else [child]:
                if part not in done:
                    self._walk(part, inner, node)

    def _called(self, node, scope, parent):
        name, owner = called(node), getattr(node.func, "value", None)
        found = scope.find(node.func.id) if isinstance(node.func, ast.Name) else None
        renamed = False
        for item in found or ():
            if isinstance(item, Imported) and item.name:
                name = item.name
            elif isinstance(item, ast.Attribute) and item.attr in RUNNERS:
                name, renamed = item.attr, True
        for item in [node.func, *(found or ())]:  # getattr(模組, "名稱")(...)，或先存進變數再呼叫
            if isinstance(item, ast.Call) and called(item) == "getattr" and len(item.args) > 1:
                name = string(self.module._constant(item.args[1]))
                if name is None:
                    self.dynamic.append(node)
        self.calls.setdefault(name, []).append(node)
        if name is None or found and not all(isinstance(item, Imported) for item in found):
            self.indirect.append(node)
        given = [*node.args, *(item.value for item in node.keywords)]
        if isinstance(node.func, ast.Lambda):
            self.passed.setdefault(node.func, []).append(node)
        if name == "getattr" and len(node.args) > 1 and string(self.module._constant(node.args[1])) in FILE_ARGUMENT:
            outer = parent if isinstance(parent, ast.Call) and parent.func is node else ast.Call(node, [], [])
            self.sinks.append(("file", node, [node.args[0], *outer.args, *(item.value for item in outer.keywords)]))
        for item in given:
            self.passed.setdefault(item if isinstance(item, ast.Lambda) else getattr(item, "attr", getattr(item, "id", None)),
                                   []).append(node)
        if name in FILLS and owner is not None:
            key = string(self.module._constant(node.args[0])) if name == "setdefault" and len(node.args) > 1 else None
            for item in [Keyed(key, node.args[1])] if key is not None else node.args[name == "setdefault":]:
                self._fill(owner, item, scope)
            for item in node.keywords if name == "update" else ():
                self._fill(owner, Keyed(item.arg, item.value) if item.arg else item.value, scope)
        if name == "setattr" and len(node.args) > 1:
            attribute = string(self.module._constant(node.args[-2]))
            for table in (self.values, self.patched):
                table.setdefault((attribute or "").rpartition(".")[2], []).append(node.args[-1])
        if name and (name[0].isupper() or name == "replace"):
            for item in node.keywords:
                self.values.setdefault(item.arg, []).append(item.value)
        if name in ("fixture", "parametrize"):  # 以 request.param 取用
            self.values.setdefault("param", []).extend(
                [item.value for item in node.keywords if item.arg == "params"]
                + (node.args[1:2] if any(item.arg == "indirect" for item in node.keywords) else []))
        if name == "add_argument":
            for item in node.keywords:
                if item.arg == "default":
                    for flag in constants(node.args):
                        self.defaults.setdefault(flag.lstrip("-").replace("-", "_"), []).append(item.value)
        if name in RUNNERS and given and (self.library(node) or renamed or name not in ("run", "call")):
            self.sinks.append(("command", node, None))
            for item in given:
                for part in ast.walk(item):
                    self.commands.update(inner for value in [part, *self.module.parts.get(getattr(part, "id", None), ())]
                                         if not isinstance(value, ast.Dict) for inner in ast.walk(value))
        targets = self._targets(node, name, owner)
        if targets:
            self.sinks.append(("file", node, targets))
        for item in node.args:  # 例如 map(open, paths)
            if (getattr(item, "id", None) == "open"
                    or getattr(item, "attr", None) in FILE_ARGUMENT and getattr(getattr(item, "value", None), "id", None) in PATHS):
                self.sinks.append(("file", node, [other for other in given if other is not item]))

    def _targets(self, node, name, owner):
        """讀取或執行的檔案位置。"""
        if name not in FILE_ARGUMENT:
            return []
        method = owner is not None and not self.library(node) and getattr(owner, "id", None) not in (*PATHS, *LIBRARIES)
        if method:
            if name == "write" and "ZipFile" in self.module.words:
                return node.args[:1]
            if name == "read" and not self.module.words.isdisjoint({"configparser", "ConfigParser", "RawConfigParser"}):
                return node.args
            return [owner] if name in METHODS and not (name == "open" and self._writes(node.args[:1], node)) else []
        if owner is None and name not in ("open", "run_path", *READERS) and not self.library(node):
            return []  # 沒有匯入的同名函式不是標準函式庫的
        library = getattr(owner, "id", None)
        if library == "ast" or name == "connect" and library != "sqlite3" or name == "open" and "O_WRONLY" in ast.unparse(node):
            return []
        if name == "open" and self._writes(node.args[1:2], node):
            return []
        count = FILE_ARGUMENT[name]
        named = [item.value for item in node.keywords
                 if item.arg in ("file", "path", "path_name", "location", "filename", "src", "name")]
        if any(isinstance(item, ast.Starred) for item in node.args):
            return node.args
        return (node.args[count:count + (2 if name == "cmp" else 1)] or named)

    def _writes(self, mode, node):
        mode = [*mode, *(item.value for item in node.keywords if item.arg == "mode")]
        return bool(mode) and not set("r+").intersection(string(self.module._constant(mode[0])) or "r")


class Trace:
    """在一個測試檔走到的所有程式之間追蹤路徑的來源，證明不了讀取範圍時說明原因。

    一個位置可以證明的條件：能算出範圍、位於暫存目錄，或檔名整段來自程式或 JSON 內的字串，那些字串已在出現的地方登記。
    由外部資料得到，或目錄與檔名都由片段拼成時，就證明不了。
    """

    def __init__(self, repo, flows, handed):
        self.programs = [(flow, node) for flow in flows for kind, node, _ in flow.sinks if kind == "command"
                         and flow.module._python([leaf for item in node.args[:1] for leaf in flow.module._leaves(item)][:1])]
        self.handed = handed  # 可能以模組物件交給別的函式的檔案
        self.repo, self.flows, self.states, self.tables = repo, flows, {}, {}
        self.steps = 0
        self.settled = False  # 所有來源都算完，仍為 None 的就是沒有任何來源
        self.queue, self.waiting, self.users, self.current = deque(), set(), {}, None  # 待重算的項目與每一項的使用者
        self.path = ()  # 正在追蹤的是字典中以這個名稱取出的內容，不是全部的內容。ANY 是名稱不明，只排除字典的鍵

    def reason(self):
        for flow in self.flows:
            for kind, node, targets in flow.sinks:
                if kind == "text":  # 交給別的函式執行的指令，不知道會在哪個目錄執行
                    text = [flow.module._text(item) for item in node.elts] if targets is None else flow.module._text(node)
                    state = WALK if node not in flow.commands and walks(text) else None
                else:
                    state = self._settle(flow, node, targets)
                if isinstance(state, Unknown):
                    return f"{flow.module.path}:{node.lineno} {state.reason}"
        return None

    def _settle(self, flow, node, targets):
        """算出一個讀檔位置的來源。來源只會由可以證明變成不明，所以算到不再改變時，結果與計算順序無關。"""
        self.settled = False
        while True:
            self.current, self.path = None, ()
            state = self.command(flow, node) if targets is None else self.each(flow, targets)
            if isinstance(state, Unknown) or self.settled and not self.queue:
                return state
            self.settled = not self.queue
            while self.queue:
                self.steps += 1
                if self.steps > TRACE_LIMIT:
                    return PIECE._replace(reason="檔案位置的來源太複雜，追蹤不完")
                self.current = key = self.queue.popleft()
                self.waiting.discard(key)
                self.path = key[2]
                if (value := self.merge([self.states[key], self._origin(*key[:2])])) != self.states[key]:
                    self.states[key] = value
                    self.queue.extend(user for user in self.users[key] if user not in self.waiting)
                    self.waiting.update(self.users[key])

    def named(self, table, name):
        """所有檔案中登記在同一個名稱下的項目，連同所在的程式。"""
        if (table, name) not in self.tables:
            self.tables[table, name] = [(flow, item) for flow in self.flows
                                        for item in (flow.top.names if table == "top" else getattr(flow, table)).get(name, ())]
        return self.tables[table, name]

    @staticmethod
    def merge(states):
        states = {state for state in states if state}
        if unknown := [state for state in states if isinstance(state, Unknown)]:
            return max(unknown)
        states = states - {NUMBER} or states
        return states.pop() if len(states) == 1 else TEMP if states == {PLAIN, TEMP} else KNOWN if states else None

    def origin(self, flow, node):
        """目前已知的來源，還沒算出時為 None。值改變時會重算正在計算的這一項。"""
        key = flow, node, self.path
        if key not in self.states:
            self.states[key], self.users[key] = None, {}
            self.queue.append(key)
            self.waiting.add(key)
        if self.current is not None:
            self.users[key][self.current] = None  # 以字典保留順序，結果才能重現
        return self.states[key]

    def each(self, flow, nodes):
        return self.merge([self.origin(flow, node) for node in nodes if node is not None])

    def _origin(self, flow, node):
        if isinstance(node, Unknown):
            return node
        if isinstance(node, Param):
            return self._param(flow, node)
        if isinstance(node, Imported):
            return self._imported(flow, node)
        if isinstance(node, Keyed):
            return self._entries(flow, [(node.name, node.value)])
        if isinstance(node, Part):
            targets = self._targets(flow, node.value)
            values = [(other, value) for other, function in targets for value in other.returns.get(function, ())]
            if not values or not all(isinstance(value, ast.Tuple) and len(value.elts) > node.index for _, value in values):
                return self.origin(flow, node.value)
            return self.merge([self.origin(other, value.elts[node.index]) for other, value in values])
        if isinstance(node, ast.Dict):
            return self._entries(flow, [(string(flow.module._constant(key)) if key is not None else None, value)
                                        for key, value in zip(node.keys, node.values)], [key for key in node.keys if key is not None])
        if isinstance(node, (ast.Constant, ast.Compare)):
            return None if self._keyed() else self._literal(getattr(node, "value", None))  # 常數裡面沒有以名稱存放的內容
        if isinstance(node, ast.Lambda):
            return KNOWN
        ref = flow.ref(node) if isinstance(node, ast.expr) else None
        if ref is not None and ref.kind == "temp":
            return TEMP
        if ref is not None and (WILD not in ref.text or self.repo.match(ref) is not None):
            if ref.kind == "literal" and WILD not in ref.text:
                return self._literal(ref.text)
            if ref.kind == "repo" or ref.kind == "literal" and not ref.text.startswith(WILD):
                return KNOWN
            state = self._parts(flow, node, ref)
            return state if state in (None, TEMP) else KNOWN
        return self._parts(flow, node, ref)

    def _literal(self, value):
        """固定的值。對不到任何庫內檔案或目錄時就不是庫內的位置。"""
        if value is None:
            return None
        text = string(value)
        found = self.repo.match(Ref("literal", text)) if text is not None else ()
        return KNOWN if found is None or any(found) else PLAIN

    def _parts(self, flow, node, ref):
        if isinstance(node, ast.Name):
            found = flow.scopes[node].find(node.id) if node in flow.scopes else None
            patched = [self.origin(*item) for item in self.named("patched", node.id)] if found in (None, flow.top.names.get(node.id)) else []
            if found is None and not patched:
                return OUTER if node.id in OUTSIDE else KNOWN
            return self.merge([self.each(flow, found or ()), *patched])
        if isinstance(node, ast.Attribute):
            return self._attribute(flow, node)
        if isinstance(node, ast.Subscript):
            state = self._item(flow, node.value, node.slice)
            listed = _root_name(node.value) in ("sys", "args", "argv") or isinstance(node.value, (ast.List, ast.Tuple))
            return self._cut(state) if isinstance(node.slice, ast.Slice) and not listed else state
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) or is_join(node):
            parts = [node.left, node.right] if isinstance(node, ast.BinOp) else [
                *([node.func.value] if called(node) == "joinpath" else []), *node.args]
            return self._join([self.origin(flow, part) for part in parts])
        if isinstance(node, ast.JoinedStr):
            return self._text(flow, [part.value if isinstance(part, ast.FormattedValue) else part for part in node.values], ref)
        if isinstance(node, ast.BinOp):
            listed = isinstance(node.op, ast.BitOr) or any(
                isinstance(part, (ast.List, ast.Tuple, ast.ListComp)) for part in (node.left, node.right))
            return self.each(flow, [node.left, node.right]) if listed else self._text(flow, [node.left, node.right], ref)
        if isinstance(node, ast.Call):
            return self._call(flow, node, ref)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self._whole(flow, [node.elt])
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return self._whole(flow, node.elts)
        if isinstance(node, ast.DictComp):
            return self._entries(flow, [(None, node.value)], [node.key])
        if isinstance(node, ast.IfExp):
            return self.each(flow, [node.body, node.orelse])
        return self.each(flow, [child for child in ast.iter_child_nodes(node) if isinstance(child, ast.expr)])

    def _keyed(self):
        """正在追蹤字典中某個已知名稱的內容。固定的值與文字裡面沒有這種內容。"""
        return self.path not in ((), (ANY,))

    def _whole(self, flow, nodes):
        """不是字典的物件，名稱不明的取用要看它全部的內容。"""
        path, self.path = self.path, self.path[self.path[:1] == (ANY,):]
        state = self.each(flow, nodes)
        self.path = path
        return state

    def _entries(self, flow, pairs, keys=()):
        """字典的內容。名稱算不出來的項目，取任何一項時都要算進去。"""
        if not self.path:
            return self.each(flow, [*keys, *(value for _, value in pairs)])
        states = [self.each(flow, [value for name, value in pairs if name is None])]
        name, *rest = path = self.path
        self.path = tuple(rest)
        states.append(self.each(flow, [value for key, value in pairs if key is not None and name in (key, ANY)]))
        self.path = path
        return self.merge(states)

    def _item(self, flow, owner, key):
        """以固定名稱從字典取出的內容。"""
        path, name = self.path, string(flow.module._constant(key))
        if name is not None or not isinstance(key, ast.Slice):
            self.path = (name,) if name is not None else (ANY, *path)[:2]  # 更深的不再區分，視為取出全部內容
        state = self.origin(flow, owner)
        self.path = path
        loose = [] if name is None else [self.origin(*item) for item in self.named("keyed", name)]
        return self.merge([state, *loose])

    def _cut(self, state):
        """只取路徑的一部分，或接上別的文字。文字裡面沒有以名稱存放的內容。"""
        return state if state in (None, TEMP, NUMBER) or isinstance(state, Unknown) else None if self._keyed() else PIECE

    def _content(self, flow, node):
        """檔案的內容當成檔案位置。暫存檔的內容由測試寫入，其中的字串已在寫入處登記。"""
        state = self.origin(flow, node) if node is not None else None
        if state is None or isinstance(state, Unknown):
            return state
        found = self.repo.match(ref) if (ref := flow.ref(node)) else None
        if state == TEMP:
            return KNOWN
        return RAW if found and any(not path.endswith(".json") for part in found for path in part) else CONTENT

    def _join(self, states):
        if None in (states[0], states[-1]):  # 還沒算出
            return None
        return TEMP if TEMP in (states[0], states[-1]) else PLAIN if states[0] in (PLAIN, NUMBER) else self.merge(states)

    def _text(self, flow, parts, ref):
        states = [self.origin(flow, part) for part in parts]
        if states[0] in (None, TEMP) or len(parts) == 1:
            return states[0]
        if isinstance(state := self.merge(states), Unknown):
            return state
        text = ref.text if ref else ""
        if self._keyed():
            return None
        if isinstance(parts[-2], ast.Constant) and str(parts[-2].value).endswith("/") and not isinstance(parts[-1], ast.Constant):
            return KNOWN  # 檔名整段來自別處
        return PIECE._replace(level=3) if "/" in text or re.search(r"\.\w+$", text) else PIECE

    def _attribute(self, flow, node):
        if node.attr == "argv" and not is_test(flow.module.path):
            return self._argv(flow.module.path)
        if node.attr in OUTSIDE:
            return OUTER
        if node.attr == "__file__":
            return KNOWN
        if node.attr in ("name", "stem", "suffix", "parts") and flow.ref(node.value):
            return self._cut(self.origin(flow, node.value))
        bound = flow.scopes[node].find(getattr(node.value, "id", None)) or () if node in flow.scopes else ()
        preset = self.named("defaults", node.attr)
        if node.attr in ("parent", "parents", "stdout", "stderr") or self._namespace(flow, node.value):
            return self.merge([self.origin(flow, node.value), *(self.origin(*item) for item in preset)])
        found = list(self.named("values", node.attr))
        if any(isinstance(item, Imported) for item in bound):
            found += [(other, value) for other, value in self.named("top", node.attr) if not isinstance(value, Imported)]
        for other, function in self.named("functions", node.attr):
            if function in other.methods and function.decorator_list:  # property
                found += [(other, value) for value in other.returns.get(function, ())]
        for _, name, index in self.fields(node.attr):
            found += [(other, call.args[index]) for other, call in self.named("calls", name) if len(call.args) > index]
        return self.merge([self.origin(*item) for item in found or [(flow, node.value), *preset]])

    def _namespace(self, flow, node):
        if ("parsed", node) not in self.tables:
            self.tables["parsed", node] = self._parsed(flow, node)
        return self.tables["parsed", node]

    def _parsed(self, flow, node, depth=4):
        """是否為 argparse 的結果，可以經由參數傳給別的函式。它的屬性只來自命令列與預設值，和別的物件同名的屬性無關。"""
        if isinstance(node, ast.Call):
            return called(node) in ("parse_args", "parse_known_args")
        found = flow.scopes[node].find(node.id) if isinstance(node, ast.Name) and depth else None
        for item in found or ():
            if isinstance(item, Param):
                function, name = item
                names = [arg.arg for arg in function.args.args]
                calls = [(other, call) for other, call in self.named("calls", flow.keys[function])
                         if self._reaches(other, call.func, flow, function) and fits(call, function)]
                if name not in names or not calls or not all(
                        self._parsed(other, value, depth - 1) for other, call in calls
                        for value in call.args[names.index(name):names.index(name) + 1] or [None]):
                    return False
            elif not self._parsed(flow, item, depth - 1):
                return False
        return bool(found)

    def fields(self, name):
        """有這個欄位的類別，以及它是第幾個欄位。"""
        if ("fields", name) not in self.tables:
            self.tables["fields", name] = [(flow, owner, names.index(name)) for flow in self.flows
                                           for owner, names in flow.fields.items() if name in names]
        return self.tables["fields", name]

    def _argv(self, script):
        """腳本的命令列參數，由執行它的指令決定。每個參數本身另由 command 檢查，這裡只看是否可能是庫內的位置。"""
        states, (path, self.path) = [], (self.path, ())
        for flow, node in self.programs:
            leaves = [leaf for item in node.args for leaf in flow.module._leaves(item)]
            refs = [flow.ref(leaf) for leaf in leaves]
            if any(ref and ref.text in self.repo.known and ref.text != script for ref in refs[1:2]):
                continue
            for state in [self.origin(flow, leaf) for leaf in leaves[2:]]:
                states.append(NUMBER if state == GIT else KNOWN if isinstance(state, Unknown) else state)
        self.path = path
        return self.merge(states)

    def _imported(self, flow, item):
        if not item.name or not item.inside:
            return (self._argv(flow.module.path) if item.name == "argv" and not is_test(flow.module.path)
                    else OUTER if item.name in OUTSIDE else KNOWN)
        return self.merge([self.origin(other, value) for other, value in self.named("top", item.name)
                           if not isinstance(value, Imported)])

    def _reaches(self, flow, node, other, function):
        """這個名稱或屬性是否可能是另一處的同名函式。"""
        if node is function:
            return True
        if isinstance(node, ast.Name):
            found = flow.scopes[node].find(node.id)
            if flow is other and found is None:
                return function not in other.methods
            return any(item.inside if isinstance(item, Imported) else item is function or isinstance(item, ast.Call)
                       and called(item) == "getattr" for item in found or ())
        if function in other.methods or other.module.path in self.handed or not isinstance(node, ast.Attribute):
            return True
        # 模組沒有交給別人時，只能由匯入的名稱取用。
        return any(isinstance(item, Imported) for item in flow.scopes[node].find(_root_name(node.value)) or ())

    def _targets(self, flow, node):
        """呼叫可能執行的庫內函式。"""
        name = called(node)
        if isinstance(node.func, ast.Call) and called(node.func) == "getattr" and len(node.func.args) > 1:
            name = string(flow.module._constant(node.func.args[1]))
        for item in (flow.scopes[node].find(node.func.id) or ()) if isinstance(node.func, ast.Name) else ():
            name = item.name if isinstance(item, Imported) and item.name else name
        return [] if flow.library(node) else [
            (other, function) for other, function in self.named("functions", name)
            if name not in other.fields and self._reaches(flow, node.func, other, function) and fits(node, function)]

    def _returned(self, targets):
        return self.merge([self.origin(other, value) for other, function in targets for value in other.returns.get(function, ())])

    def _indirect(self, dynamic):
        """不以名稱呼叫時可能執行的函式：曾存進變數、容器或當成參數的，以及以不明名稱由模組取得的。"""
        if ("indirect", dynamic) not in self.tables:
            self.tables["indirect", dynamic] = [
                (flow, function) for flow in self.flows for function, key in flow.keys.items()
                if dynamic and flow.module.path in self.handed or any(
                    self._reaches(other, item, flow, function) for other, item in self.named("loose", key or function)) or any(
                    self._reaches(other, item, flow, function) for other, call in self.named("passed", key or function)
                    for item in [call.func, *call.args, *(word.value for word in call.keywords)]
                    if getattr(item, "attr", getattr(item, "id", item)) == (key or function))]
        return self.tables["indirect", dynamic]

    def _call(self, flow, node, ref):
        name, owner = called(node) or "", getattr(node.func, "value", None)
        found = flow.scopes[node].find(node.func.id) if isinstance(node.func, ast.Name) else None
        for item in found or ():
            if isinstance(item, Imported) and item.name:
                name = item.name
        given = [*node.args, *(item.value for item in node.keywords)]
        targets = self._targets(flow, node)
        state = self._standard(flow, node, name, owner, given)
        if state is not NotImplemented:  # 庫內也有同名函式時，兩種都可能
            return self.merge([state, self._returned(targets)])
        if targets:
            return self._returned(targets)
        if isinstance(node.func, ast.Name) and found and not any(isinstance(item, Imported) for item in found) or not name:
            targets = self._indirect(any(node in other.dynamic for other in self.flows))
            return self.merge([self._returned(targets), self.origin(flow, node.func), self.each(flow, given)])
        if objects := self.named("special", name):  # 建立的物件之後可能以特殊方法產生檔案位置
            return self.merge([self._returned(objects), self._whole(flow, given)])
        copied = name in ("copy", "deepcopy", "MappingProxyType")
        state = self.each(flow, [owner, *given]) if copied else self._whole(flow, [owner, *given])
        # 不認得的標準函式庫或第三方函式可能把文字換成另一個檔名，例如解碼。
        text = name in ("chr", "bytes", "bytearray", "reduce", "accumulate") or flow.library(node) and name not in KEEPS and any(
            self.origin(flow, item) == PLAIN for item in given)
        return self._cut(state) if text and not self._keyed() else state

    def _standard(self, flow, node, name, owner, given):
        """以名稱辨認標準函式庫函式與內建型別方法的結果。不認得時回傳 NotImplemented。"""
        if name in TEMPORARY:
            return TEMP
        if name in NAMELESS:
            return NUMBER
        if name in OUTSIDE and not (name == "input" and owner is not None) or name == "expandvars":
            return OUTER
        if name == "get" and owner is not None and node.args:
            return self.merge([self._item(flow, owner, node.args[0]), self.each(flow, node.args[1:])])
        library = flow.library(node)
        if name in RUNNERS and library:
            words = constants(leaf for item in node.args[:1] for leaf in flow.module._leaves(item))
            if words[:1] != ["git"]:
                return OUTPUT
            key = flow.keys.get(flow.scopes[node].function)  # 包成函式時，其餘參數在呼叫端
            words += [word for _, call in self.named("calls", key) for word in constants(call.args)] if key else []
            if any(word.startswith("--show-") for word in words):
                return OUTPUT  # 儲存庫的位置
            return NUMBER if "rev-parse" in words else GIT
        if name in ENUMERATE:
            state = self.each(flow, [owner, *node.args])
            return TEMP if self.each(flow, [node.args[0] if library and node.args else owner]) == TEMP else state and KNOWN
        if name in ("load", "loads") and library:
            state = self.each(flow, given)
            return state if isinstance(state, Unknown) and state.level > CONTENT.level and state.reason != PIECE.reason else state and JSON
        if name in ("read_text", "read_bytes", "read", "readline", "readlines") and not library:
            return self._content(flow, owner)
        if name in ("with_name",) and given:
            return self._join([self.origin(flow, owner), self.each(flow, given)])
        if owner is not None and not library and (name in CUTS or name.endswith("strip") and given):
            if self._keyed():
                return None  # 結果是文字，裡面沒有以名稱存放的內容
            state, extra = self._cut(self.origin(flow, owner)), self.each(flow, given)
            return max(extra, state) if isinstance(state, Unknown) and isinstance(extra, Unknown) else state
        if name in ("parse_args", "parse_known_args"):
            return self.each(flow, given) if given else self._argv(flow.module.path)
        if name == "open" and getattr(owner, "id", None) != "os":
            return self._content(flow, node.args[0] if (owner is None or library) and node.args else owner)
        if name == "dict":
            return self.merge([self.each(flow, node.args), self._entries(flow, [(item.arg, item.value) for item in node.keywords])])
        return NotImplemented

    def _param(self, flow, param):
        node, name = param
        if name in FIXTURES:
            return TEMP
        args, key = node.args, flow.keys[node]
        names = [arg.arg for arg in [*args.posonlyargs, *args.args]]
        defaults = dict(zip(names[::-1], args.defaults[::-1]))
        defaults.update((arg.arg, value) for arg, value in zip(args.kwonlyargs, args.kw_defaults) if value is not None)
        states = [self.origin(flow, defaults[name])] if name in defaults else []
        method = names[:1] in (["self"], ["cls"])
        if method and name == names[0]:
            return None
        index = names.index(name) - method if name in names else None
        marks = [item for item in getattr(node, "decorator_list", ()) if isinstance(item, ast.Call)]
        states += [self.each(flow, item.args[1:2]) for item in marks if called(item) == "parametrize" and item.args
                   and name in re.findall(r"\w+", " ".join(constants(ast.walk(item.args[0]))))]
        if node in flow.fixtures or key and key.startswith("test"):
            states += [self.origin(other, value) for other, function in self.named("functions", name)
                       if function in other.fixtures for value in other.returns.get(function, ())]
        if node in flow.fixtures:
            return self.merge(states) if states else PLAIN  # pytest 或外掛提供的物件
        for other, call in self.named("calls", key) if key else ():
            if not other.library(call) and self._reaches(other, call.func, flow, node) and fits(call, node):
                states.append(self._given(other, call, name, index, names, args))
        for other, call in self.named("passed", key or node):
            items = [*call.args, *(word.value for word in call.keywords)]
            used = [item for item in [call.func, *items] if getattr(item, "attr", getattr(item, "id", item)) == (key or node)
                    and self._reaches(other, item, flow, node)]
            states += [self.origin(other, item) for item in items if used and item not in used]
        loose = any(self._reaches(other, item, flow, node) for other, item in self.named("loose", key or node))
        for other in self.flows:
            for call in other.indirect if loose else other.dynamic if flow.module.path in self.handed else ():
                states.append(self._given(other, call, name, index, names, args))
        return self.merge(states) if states else KNOWN  # 看不到誰呼叫

    def _given(self, flow, call, name, index, names, args):
        """呼叫時交給某個參數的內容。"""
        words = [item.value for item in call.keywords if item.arg in (name, None)
                 or args.kwarg and args.kwarg.arg == name and item.arg not in names]
        if index is None:
            rest = call.args[len(names):] if args.vararg and args.vararg.arg == name else []
            return self.each(flow, [*rest, *words])
        starred = [item for item in call.args if isinstance(item, ast.Starred)]
        return self.each(flow, [*(starred or call.args[index:index + 1]), *words])

    def _word(self, flow, node):
        """指令的一個參數。庫內路徑由儲存庫根目錄起算，不明時回傳 None。"""
        if isinstance(node, ast.Call) and called(node) in ("getcwd", "cwd"):
            return "."
        ref = flow.ref(node)
        return flow.module._text(node) if ref is None or ref.kind == "literal" else "/tmp" if ref.kind == "temp" else ref.text or "."

    def command(self, flow, node):
        """外部程式讀取的檔案。在暫存目錄或已登記的目錄執行時，走訪目前目錄不會超出範圍。"""
        module, name = flow.module, called(node)
        cwd = next((item.value for item in node.keywords if item.arg == "cwd"), None)
        ref = flow.ref(cwd) if cwd is not None else None
        away = self.origin(flow, cwd) if cwd is not None else KNOWN
        if away is None and not self.settled:
            return None
        closed = away == TEMP or ref is not None and self.repo.match(ref) is not None
        given = node.args[name.startswith(("spawn", "posix_spawn")):] or [item.value for item in node.keywords if item.arg == "args"]
        if name in ("run", "Popen", "call", "check_call", "check_output"):
            given = given[:1]
        leaves = [leaf for item in given for leaf in module._leaves(item)]
        if len(leaves) == 1:
            leaf = leaves[0]
            if isinstance(leaf, ast.Call) and called(leaf) == "split":
                leaf = leaf.args[0] if flow.library(leaf) and leaf.args else getattr(leaf.func, "value", leaf)
            text = module._text(leaf)
            state = self.origin(flow, leaf)
            if re.match(r"\s*git\s", text or ""):
                return None
            if isinstance(state, Unknown) and state.level > PIECE.level and state != OUTPUT:
                return state
            return WALK if text and walks(text, closed) else None
        words = [self._word(flow, leaf) for leaf in leaves]
        python = module._python(leaves[:1])
        if (words and posixpath.basename(words[0] or "") in WALKING - {"cat"} and not closed
                and any(word is None and self.origin(flow, leaf) not in (TEMP, None if not self.settled else TEMP)
                        for word, leaf in zip(words, leaves))):
            return WALK
        if walks(["python" if python else words[0], *words[1:]] if words else [], closed):
            return WALK
        if words and posixpath.basename(words[0] or "") == "git":
            return None
        stdin = next((item.value for item in node.keywords if item.arg == "input"), None)
        if "xargs" in words and stdin is not None and isinstance(state := self.origin(flow, stdin), Unknown):
            return state
        script = python
        for before, word, leaf in zip(["", *words], words, leaves):
            if (module.path, ast.unparse(leaf)) in LIMITED_ARGUMENTS:
                continue
            state = self.origin(flow, leaf)
            if re.fullmatch(f"{CODE}|{SWITCH}", before or ""):  # 由 Module._switch 判斷
                script = False
                continue
            if re.fullmatch(r"--(?:[a-z]+-)*(?:port|host|timeout)", before or ""):  # 這些選項的值不是檔案
                continue
            first = script and leaf is not leaves[0] and not (word or "").startswith("-")
            script = script and not first
            if isinstance(state, Unknown) and (first or state.level > OUTPUT.level):
                return state
        return None


def _root_name(node):
    while isinstance(node, ast.Attribute):
        node = node.value
    return getattr(node, "id", None)


@functools.cache
def fits(call, function):
    """參數個數是否符合。同名但參數對不上的函式不會是呼叫對象。"""
    args = function.args
    names = [arg.arg for arg in [*args.posonlyargs, *args.args]]
    method = names[:1] in (["self"], ["cls"])
    words = {item.arg for item in call.keywords}
    if None in words or any(isinstance(item, ast.Starred) for item in call.args):
        return True
    required = names[method:len(names) - len(args.defaults)][len(call.args):]
    return (len(call.args) <= len(names) or args.vararg is not None) and words.issuperset(required) and (
        args.kwarg is not None or words <= {*names, *(arg.arg for arg in args.kwonlyargs)})


def walks(command, closed=False):
    """指令是否會自行走訪目前目錄，或讀取由環境變數決定的檔案。command 是 shell 文字或參數清單，不明的參數為 None。"""
    if isinstance(command, str):
        local = {*re.findall(r"\b(\w+)=", command), *re.findall(r"\bfor\s+(\w+)\s+in\b", command), *"0123456789@*#?!$-"}
        text = re.sub(r"(?m)^\s*#.*$", "", command)
        text = re.sub(r"'[^']*'", lambda match: re.sub(r"[$*?\[;|&]", "_", match[0]), text)
        text = re.sub(r'"[^"]*"', lambda match: re.sub(r"[*?\[;|&]", "_", match[0]), text)
        text = re.sub(r"\$(?:\{(\w+|[@*#?!$-])[^}]*\}|(\w+|[@*#?!$-]))",
                      lambda match: "_" if (match[1] or match[2]) in local else VARIABLE, text)
        parts = []
        for part in re.split(r"\$\(|[|;&\n`(){}]+", text):
            try:
                parts.append(shlex.split(part, comments=True))
            except ValueError:
                parts.append(part.split())
        if VARIABLE in text and re.search(r"\bxargs\b", text):
            return True
        return any(walks(words, closed) if not closed or VARIABLE in " ".join(words) else False for words in parts)
    words = list(command)
    while words and words[0] and (posixpath.basename(words[0]) in WRAPPERS or re.match(r"\w+=|-|\d", words[0])):
        words.pop(0)
    if not words or not words[0]:
        return False
    program, rest = posixpath.basename(words[0]), words[1:]
    if program in ("sh", "bash", "dash", "zsh") and "-c" in rest[:-1]:
        return walks(rest[rest.index("-c") + 1] or "", closed)
    if re.search(r"[*?\[]", program):  # case 的樣式
        return False
    if program not in QUIET and any(
            VARIABLE in word and _loose(word) for word in rest if word):
        return True
    if closed or program in QUIET or "python" in program:
        return False
    if program == "find":
        starts = list(itertools.takewhile(lambda word: not (word or "").startswith(("-", "(", "!")),
                                          itertools.dropwhile(lambda word: word in ("-H", "-L", "-P"), rest)))
        return not starts or any(map(_root, starts))
    named = {"-e", "-f", "--regexp", "--file"}.intersection(filter(None, rest))
    operands = [word for before, word in zip(["", *rest], rest) if not (word or "").startswith("-") and before not in named]
    if program in ("grep", "egrep", "fgrep", "rg", "ag", "ack"):
        operands = operands[0 if named else 1:]
        if not operands and (program in ("rg", "ag", "ack") or any(
                re.match(r"-[a-zA-Z]*[rR]|--(?:dereference-)?recursive|--directories=recurse", word or "") for word in rest)):
            return True
    if program in ("ls", "tree", "du", "dir") and not operands:
        return True
    return any(map(_root, operands))


def _root(word):
    """是否為儲存庫根目錄、上層目錄，或由那裡展開的萬用字元。"""
    if word is None:
        return False  # 不明的參數由 Trace.command 追蹤來源
    return re.match(r"\.{0,2}/*(?:\.{1,2}/*)*$", word) is not None or re.match(r"[^/]*[*?\[]", word.removeprefix("./")) is not None


def _loose(word):
    return "/" not in word.removeprefix("./").partition(VARIABLE)[0] and not re.search(r"\w", word.rpartition(VARIABLE)[2].partition("/")[2])


def ancestors(path):
    """由檔案所在目錄往上到儲存庫根目錄，根目錄為空字串。"""
    while path:
        path = posixpath.dirname(path)
        yield path


def is_case(node):
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")


def defining(node):
    """匯入測試檔時，定義 test_* 函式就會執行的部分。裝飾器可能直接執行函式，只有 pytest.mark 確定不會。"""
    if not all(ast.unparse(item).startswith("pytest.mark.") for item in node.decorator_list):
        return [node]
    args = node.args
    notes = [arg.annotation for arg in ast.walk(args) if isinstance(arg, ast.arg)]
    parts = [*node.decorator_list, *args.defaults, *args.kw_defaults, *notes, node.returns]
    return [ast.copy_location(ast.Expr(part), part) for part in parts if part is not None]


def called(node):
    return getattr(node.func, "attr", getattr(node.func, "id", None))


def string(value):
    """常數的文字，不是文字時回傳 None。路徑也可以寫成 bytes。"""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value if isinstance(value, str) else None


def constants(nodes):
    return [node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def is_join(node):
    if not isinstance(node, ast.Call) or not node.args:
        return False
    return (called(node) == "joinpath" or called(node) in PATHS and len(node.args) > 1
            or called(node) == "join" and isinstance(node.func, ast.Attribute)
            and getattr(node.func.value, "attr", None) == "path")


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
        self.homes = {}  # 每個模組或套件名稱所在的目錄
        for path in self.files:
            for part in [path[:-3], *ancestors(path)][:-1] if path.endswith(".py") else []:
                self.homes.setdefault(posixpath.basename(part), set()).add(posixpath.dirname(part))
        self.odd = {}  # 含空格或標點的檔名與目錄名，以及其下的檔案
        for path in self.files:
            for part in path.split("/"):
                if not re.fullmatch(TOKEN, part):
                    self.odd.setdefault(part, []).append(path)
        self.test_paths = sorted({next(directory for directory in ancestors(path)
                                       if posixpath.join(directory, "__init__.py") not in self.known)
                                  for path in self.tests()} - {""})
        self.modules, self.matches, self.names, self.from_tests, self.reached = {}, {}, {}, {}, {}

    def text(self, path):
        return (self.root / path).read_text(encoding="utf-8", errors="replace")

    def digest(self, path):
        return hashlib.sha256((self.root / path).read_bytes()).hexdigest()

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

    def imported(self, name, source):
        """確定是匯入的模組名稱。module 找不到時，可能由執行期加入 sys.path 的目錄載入，任何一層的同名模組都算。"""
        found = self.module(name, source)
        if found or name.split(".")[0] in {"", *sys.stdlib_module_names, *self.under}:
            return found
        return set().union(*self.elsewhere(name).values())

    def elsewhere(self, name):
        """各個目錄加入 sys.path 時，這個名稱會載入的檔案。可能蓋過 module 找到的同名模組或標準函式庫。"""
        parts = name.split(".")
        return {base: self._module(base, parts) for base in self.homes.get(parts[0], ())}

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
        if test not in self.reached:
            self.reached[test] = self._reach(test)
        return self.reached[test]

    def _reach(self, test):
        parents, opaque, words, handed, adds, tar = {test: None}, None, set(), set(), None, False
        bases = set()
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
            words |= module.words
            handed |= module.handed
            adds, tar = adds or module.adds, tar or module.tar
            bases |= module.bases
            for path in sorted(module.edges):
                parents.setdefault(path, current)
                item = path, not is_test(path) or path in module.named or not NAMESPACE.isdisjoint(module.words)
                if item not in done and (path, True) not in done:
                    done.add(item)
                    queue.append(item)
            for path in sorted(module.reads):
                parents.setdefault(path, current)
            if not queue:  # 測試函式可能經由其他模組被呼叫，名稱要對照所有已走到的檔案
                unnamed = handed if UNNAMED in words or not NAMESPACE.isdisjoint(words) else ()
                used = [(path, True) for path, whole in sorted(done) if not whole and (path, True) not in done
                        and (path in unnamed or not self.load(path, False).cases.isdisjoint(words))]
                for source, whole in sorted(done):
                    for base, paths in self.load(source, whole).shadows.items():
                        if base in bases or WILD in bases:
                            for path in sorted(paths):
                                parents.setdefault(path, source)
                                if not done & {(path, True), (path, False)}:
                                    used.append((path, not is_test(path)))
                done.update(used)
                queue.extend(dict.fromkeys(used))
        opaque = opaque or (adds if tar else None)
        whole = {path for path, whole in done if whole}
        return parents, opaque or Trace(self, [flow for path, full in sorted(done) if full or path not in whole
                                               for flow in self.load(path, full).flows], handed).reason()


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
    # 先判斷是否需要擴測，避免清冊必跑把空選案縮成只驗清冊。
    if not full:
        for test in repo.tests():
            if test.startswith("tests/full_v1/inventory/"):
                selected.setdefault(test, []).append("每次都選：Full V1 OSS 清冊驗收")
        selected = dict(sorted(selected.items()))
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
        "pytest_args": FULL_ARGS.copy() if full else list(selected),
        "tests": {} if full else selected,
    }


def pytest_deselected(items):
    """CI 已選好必要測試，不能讓 -k、--deselect 等選項略過其中一部分。"""
    if items:
        import pytest
        raise pytest.UsageError(f"CI 必要案例遭排除：{items[0].nodeid}（共 {len(items)} 案）")


def pytest_collection_finish(session):
    """核對這個程序實際收到的檔案與案例，沿用同一次 pytest 收集。"""
    if session.testsfailed:
        return  # 保留 pytest 原始的收集錯誤
    import pytest
    requested = set(session.config.args)
    expected = set(Repository(ROOT).tests()) if "tests" in requested else requested
    collected = {item.path.relative_to(ROOT).as_posix() for item in session.items}
    if missing := expected - collected:
        raise pytest.UsageError(f"CI 漏收測試檔：{sorted(missing)}")
    seen = set()
    for item in session.items:
        if item.nodeid in seen:
            raise pytest.UsageError(f"CI 重複收集案例：{item.nodeid}")
        seen.add(item.nodeid)


def run_tests(root, result, options, parallel_selected):
    files = result["pytest_args"]
    expected = FULL_ARGS if result["mode"] == "full" else sorted(result["tests"])
    if not files or files != expected:
        print("拒絕執行：pytest 參數與選案清單不符", file=sys.stderr)
        return 2
    command = [sys.executable, "-m", "pytest", "-p", "scripts.ci_select_tests"]
    if not parallel_selected or result["mode"] != "selected" or len(files) < 2:
        return subprocess.run([*command, *files, *options], cwd=root).returncode

    def run_group(index):
        cache = f"cache_dir=.pytest_cache/ci-{index}"
        return subprocess.run([*command, *files[index::2], "-o", cache, *options], cwd=root).returncode

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(run_group, (0, 1))
    return first or second


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description="選出受影響的非資料庫 pytest 測試檔")
    parser.add_argument("--base", required=True, help="已通過完整檢查的基準提交")
    parser.add_argument("--head", default="HEAD", help="要測的提交，必須是目前檢出的版本")
    parser.add_argument("--parallel-selected", action="store_true", help="只在 selected 模式分兩組並行測試")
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
    return run_tests(root, result, args.run, args.parallel_selected)


if __name__ == "__main__":
    raise SystemExit(main())
