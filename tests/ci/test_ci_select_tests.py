"""選案器回歸。隔離儲存庫驗證規則，最後對照本庫的實際收集結果與已知引用。"""
import ast
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

from scripts import ci_select_tests as ci

WORKFLOW = ".github/workflows/repository-validation.yml"
INVENTORY = "tests/full_v1/inventory/test_inventory.py"
BUS = "tools/development-orchestrator/test_github_bus.py"
FILES = {
    WORKFLOW: "run: make test\n",
    ".github/workflows/measure.yml": "name: measure\n",
    "AGENTS.md": "規則\n",
    "docs/guide.md": "說明\n",
    "docs/收據.md": "會被測試讀取\n",
    "db/requirements.txt": "pytest\n",
    "db/migrations/0001_base.up.sql": "SELECT 1;\n",
    "specs/shared/order.schema.json": "{}\n",
    "specs/kinds/hotel.schema.json": "{}\n",
    "deploy/unread.json": "{}\n",
    "services/__init__.py": "",
    "services/money.py": "def add(a, b):\n    return a + b\n",
    "services/orders/__init__.py": "from services.orders.model import Order\n",
    "services/orders/model.py": "from services import money\n\nclass Order:\n    total = money.add(1, 2)\n",
    "services/orders/late.py": "VALUE = 1\n",
    "services/orders/schema.py": (
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\nSPECS = ROOT / 'specs'\n"
        "ORDER = (SPECS / 'shared' / 'order.schema.json').read_text()\n"
        "def kind(name):\n    return (SPECS / 'kinds' / f'{name}.schema.json').read_text()\n"),
    "services/unused.py": "VALUE = 1\n",
    "clients/app.mjs": "import { label } from './label.mjs';\nexport default label;\n",
    "clients/label.mjs": "export const label = 'x';\n",
    "scripts/tool.py": "import json\nprint(json.dumps({}))\n",
    "tools/development-orchestrator/common.py": "READY = True\n",
    "tools/development-orchestrator/github_bus.py": "from common import READY\n",
    BUS: "import github_bus\ndef test_ready(): assert github_bus.READY\n",
    "tools/development-orchestrator/run.py": "print('run')\n",
    "tests/helpers.py": "from services.orders.schema import ORDER\n",
    "tests/test_money.py": "from services.money import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    "tests/test_order.py": "from services.orders import Order\n\ndef test_total():\n    assert Order.total == 3\n",
    "tests/late_test.py": (
        "def test_late(monkeypatch):\n    from services.orders import late\n"
        "    monkeypatch.setattr('services.orders.late.VALUE', 2)\n    assert late.VALUE == 2\n"),
    "tests/unit/test_schema.py": "from tests.helpers import ORDER\n\ndef test_schema():\n    assert ORDER\n",
    "tests/unit/test_client.py": (
        "import subprocess\n\ndef test_client():\n"
        "    subprocess.run(['node', 'clients/app.mjs'], check=True)\n"),
    "tests/unit/test_tool.py": (
        "import subprocess, sys\nPROBE = 'import services.money; print(1)'\n\ndef test_tool():\n"
        "    subprocess.run([sys.executable, 'scripts/tool.py'], check=True)\n"
        "    subprocess.run([sys.executable, '-c', PROBE], check=True)\n"),
    "tests/unit/test_receipt.py": (
        "from pathlib import Path\n\ndef test_receipt():\n"
        "    assert (Path(__file__).parents[2] / 'docs' / '收據.md').read_text()\n"),
    "tests/unit/test_migrations.py": (
        "from pathlib import Path\nHERE = Path(__file__).resolve()\n\ndef test_all():\n"
        "    assert list((HERE.parents[2] / 'db/migrations').glob('*.sql'))\n"),
    "tests/unit/test_measure.py": "WORKFLOW = '.github/workflows/measure.yml'\n\ndef test_name():\n    assert WORKFLOW\n",
    "tests/unit/test_hygiene.py": (
        "import subprocess\n\ndef test_listing():\n"
        "    assert subprocess.check_output(['git', 'ls-files'])\n"),
    "tests/db/conftest.py": "",
    "tests/db/test_store.py": "from services.money import add\n\ndef test_store():\n    assert add(1, 1) == 2\n",
}
ALWAYS = "tests/unit/test_hygiene.py"  # 以 git 列檔，讀取範圍不明
IDENTITY = ("-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false")


class Repo:
    def __init__(self, root):
        self.root = root
        self.git("init", "-q")
        for path, text in FILES.items():
            self.write(path, text)
        self.base = self.commit()

    def git(self, *args):
        return subprocess.run(["git", *IDENTITY, *args], cwd=self.root, check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def edit(self, *paths):
        """在既有檔尾加一行不影響語意的內容，或建立新檔。"""
        for path in paths:
            old = (self.root / path).read_text(encoding="utf-8") if (self.root / path).exists() else ""
            self.write(path, old + "\n")
        self.commit()

    def plan(self, base=None, head="HEAD"):
        return ci.plan(self.root, base or self.base, head)

    def chosen(self, *paths):
        self.edit(*paths)
        result = self.plan()
        assert result["mode"] == "selected", result["full_reasons"]
        assert result["pytest_args"] == list(result["tests"]) == sorted(result["tests"])
        assert all(result["tests"].values()), "每個選中的檔案都要有理由"
        assert ALWAYS in result["tests"]
        return {Path(path).name for path in result["tests"]} - {Path(ALWAYS).name}


@pytest.fixture
def repo(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Repo(Path(directory))


def assert_full(result, reason):
    assert result["mode"] == "full"
    assert result["pytest_args"] == ["tests", BUS, "--ignore=tests/db"]
    assert result["tests"] == {}
    assert any(reason in item for item in result["full_reasons"]), result["full_reasons"]


@pytest.mark.parametrize("changed, expected", [
    # 產品：跨模組與套件 __init__.py 的間接引用、函式內 import、模組名稱字串、-c 探針
    ("services/money.py", {"test_money.py", "test_order.py", "late_test.py", "test_schema.py", "test_tool.py"}),
    ("services/orders/model.py", {"test_order.py", "late_test.py", "test_schema.py"}),
    ("services/orders/late.py", {"late_test.py"}),
    # 契約資料：逐段組出的路徑、檔名只有一部分已知、經由共用測試輔助檔
    ("specs/shared/order.schema.json", {"test_schema.py"}),
    ("specs/kinds/hotel.schema.json", {"test_schema.py"}),
    ("tests/helpers.py", {"test_schema.py"}),
    # 列舉目錄才讀到的檔案，包含新增的
    ("db/migrations/0001_base.up.sql", {"test_migrations.py"}),
    ("db/migrations/0002_more.up.sql", {"test_migrations.py"}),
    # 前端：Node 程式再引用的模組
    ("clients/label.mjs", {"test_client.py"}),
    # 純工具
    ("scripts/tool.py", {"test_tool.py"}),
    ("tools/development-orchestrator/run.py", set()),
    ("tools/development-orchestrator/github_bus.py", {"test_github_bus.py"}),
    ("tools/development-orchestrator/common.py", {"test_github_bus.py"}),
    (BUS, {"test_github_bus.py"}),
    # 文件：沒有測試讀取的不選，有讀取的照選
    ("docs/guide.md", set()),
    ("AGENTS.md", set()),
    ("docs/收據.md", {"test_receipt.py"}),
    # 只有資料庫測試改變
    ("tests/db/test_store.py", set()),
    (".github/workflows/measure.yml", {"test_measure.py"}),
])
def test_known_boundary_selects_only_the_tests_that_use_it(repo, changed, expected):
    assert repo.chosen(changed) == expected


def test_mixed_change_is_the_union_with_a_reason_for_every_path(repo):
    changed = ["docs/guide.md", "docs/收據.md", "scripts/tool.py", "services/money.py", "tools/development-orchestrator/run.py"]
    assert repo.chosen(*changed) == {
        "test_money.py", "test_order.py", "late_test.py", "test_schema.py", "test_tool.py", "test_receipt.py"}
    result = repo.plan()
    assert result["changes"] == [f"M {path}" for path in sorted(changed)]
    assert result["tests"]["tests/unit/test_tool.py"] == [
        "引用：tests/unit/test_tool.py -> scripts/tool.py", "引用：tests/unit/test_tool.py -> services/money.py"]
    assert result["tests"]["tests/test_order.py"] == [
        "引用：tests/test_order.py -> services/orders/__init__.py -> services/orders/model.py -> services/money.py"]
    assert result["tests"][ALWAYS] == [f"每次都選：{ALWAYS}:4 以 git ls-files 列出檔案"]


def test_same_change_gives_the_same_plan(repo):
    repo.edit("services/money.py", "docs/收據.md")
    first = repo.plan()
    assert first == repo.plan() == repo.plan(head=first["head"])


@pytest.mark.parametrize("path", ["tests/test_new.py", "tests/brand/new/area/new_test.py"])
def test_added_test_is_always_selected(repo, path):
    repo.write(path, "def test_new():\n    assert True\n")
    assert repo.chosen(path, "docs/guide.md") == {Path(path).name}
    assert repo.plan()["tests"][path] == [f"測試檔本身有變更：{path}"]


def test_helper_import_ignores_test_functions_that_are_not_used(repo):
    """從另一個測試檔匯入輔助函式，不必承擔那個檔案裡其他測試的依賴；匯入測試函式本身就要。"""
    repo.write("tests/test_base.py", "def build():\n    return 1\n\ndef test_late():\n"
                                     "    from services.orders.late import VALUE\n    assert VALUE\n")
    repo.write("tests/test_uses_helper.py", "from tests.test_base import build\n\ndef test_x():\n    assert build()\n")
    repo.write("tests/test_uses_case.py", "from tests.test_base import test_late\n")
    repo.write("tests/test_uses_module.py", "import tests.test_base as base\n\ndef test_x():\n    base.test_late()\n")
    repo.write("tests/test_uses_star.py", "from tests.test_base import *\n")
    repo.base = repo.commit()
    assert repo.chosen("services/orders/late.py") == {
        "late_test.py", "test_base.py", "test_uses_case.py", "test_uses_module.py", "test_uses_star.py"}
    repo.base = repo.commit()
    assert "test_uses_helper.py" in repo.chosen("tests/test_base.py")


@pytest.mark.parametrize("body", [
    'sys.path.insert(0, "scripts"); import loader; assert loader',
    'sys.path.insert(0, str(Path(__file__).parents[1] / "scripts")); from loader import late; assert late',
    'sys.path.insert(0, "scripts"); assert importlib.import_module("loader")',
    """subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'scripts'); import loader"], check=True)""",
])
def test_import_through_a_directory_added_at_run_time(repo, body):
    repo.write("scripts/loader.py", "from services.orders import late\n")
    reader(repo, body)
    assert repo.chosen("services/orders/late.py") == {"late_test.py", "test_reader.py"}


@pytest.mark.parametrize("body", [
    'subprocess.run(["cp", "-r", "docs", "/tmp/copy"], check=True)',
    'subprocess.run(["ls"], cwd="docs", check=True)',
    'command = ["ls", "docs"]; subprocess.run(command, check=True)',
    'subprocess.run("grep -r x docs", shell=True, check=True)',
    'os.system("ls docs")',
])
def test_directory_given_to_another_program_selects_the_reader(repo, body):
    reader(repo, body)
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}
    repo.base = repo.commit()
    assert repo.chosen("AGENTS.md") == set()


UTIL = "from pathlib import Path\nimport pytest\nVALUES = []\n\ndef register(value):\n    VALUES.append(value)\n    return lambda fn: fn\n"


@pytest.mark.parametrize("case", [
    '@register(Path("docs/guide.md").read_text())\ndef test_registered():\n    pass\n',
    '@pytest.mark.parametrize("x", [register(Path("docs/guide.md").read_text())])\ndef test_registered(x):\n    pass\n',
    'def test_registered(x=register(Path("docs/guide.md").read_text())):\n    pass\n',
    'def test_registered(*, x=register(Path("docs/guide.md").read_text())):\n    pass\n',
    'def test_registered() -> register(Path("docs/guide.md").read_text()):\n    pass\n',
    'def test_registered(x: register(Path("docs/guide.md").read_text()) = 1):\n    pass\n',
    'async def test_registered(x=register(Path("docs/guide.md").read_text())):\n    pass\n',
    # 裝飾器可能在匯入時就執行函式本體
    'def run(fn):\n    register(fn())\n    return fn\n\n@run\ndef test_registered():\n    return Path("docs/guide.md").read_text()\n',
], ids=["decorator", "mark", "default", "keyword-default", "returns", "annotation", "async", "runs-body"])
def test_work_done_while_defining_a_test_reaches_the_importers(repo, case):
    repo.write("tests/test_util.py", f"{UTIL}\n{case}")
    repo.write("tests/test_other.py", "from test_util import VALUES\n\ndef test_other():\n    assert VALUES[0]\n")
    repo.base = repo.commit()
    assert repo.chosen("docs/guide.md") == {"test_util.py", "test_other.py"}


@pytest.mark.parametrize("body", [
    'from helper import util\n\ndef test_other():\n    util.test_late()\n',
    'import test_util\n\ndef test_other():\n    getattr(test_util, "test_late")()\n',
    'import test_util\n\ndef test_other():\n    [run() for name, run in vars(test_util).items() if name[:4] == "test"]\n',
    'import test_util\n\ndef test_other():\n    [getattr(test_util, name)() for name in dir(test_util) if name[:4] == "test"]\n',
], ids=["through-helper", "getattr", "vars", "dir"])
def test_test_function_run_by_another_test_reaches_it(repo, body):
    repo.write("tests/test_util.py", 'def test_late():\n    assert open("docs/guide.md").read()\n')
    repo.write("helper.py", "from tests import test_util as util\n")
    repo.write("tests/test_other.py", body)
    repo.base = repo.commit()
    assert repo.chosen("docs/guide.md") == {"test_util.py", "test_other.py"}


def test_import_through_a_directory_pytest_adds_to_the_path(repo):
    """正式模組可經由 pytest 放進 sys.path 的 tests/ 載入測試替身，只由根目錄查找會漏掉。"""
    repo.write("tests/doubles/memory.py", "VALUE = 1\n")
    repo.write("services/money.py", "def add(a, b):\n    from doubles.memory import VALUE\n    return a + b * VALUE\n")
    repo.base = repo.commit()
    assert "test_money.py" in repo.chosen("tests/doubles/memory.py")


def test_receipt_json_follows_file_names_but_not_recorded_cases(repo):
    repo.write("docs/runs/one.json", json.dumps({
        "log": "docs/runs/one.txt", "case": "tests/db/test_store.py::test_store", "command": "pytest tests/db -v"}))
    repo.write("docs/runs/one.txt", "passed\n")
    repo.write("tests/unit/test_receipt.py", "import json\nfrom pathlib import Path\nROOT = Path(__file__).parents[2]\n\n"
               "def test_receipt():\n    row = json.loads((ROOT / 'docs/runs/one.json').read_text())\n"
               "    assert (ROOT / row['log']).read_text()\n")
    repo.base = repo.commit()
    assert repo.chosen("docs/runs/one.txt") == {"test_receipt.py"}
    repo.base = repo.commit()
    assert repo.chosen("tests/db/test_store.py") == set()


def test_new_file_that_shadows_an_import_selects_the_importer(repo):
    repo.write("tests/unit/test_client.py", "import calendar\n\ndef test_x():\n    assert calendar\n")
    repo.base = repo.commit()
    # pytest 把測試所在目錄放在 sys.path 最前面，同名新檔會蓋過標準函式庫
    assert repo.chosen("tests/unit/calendar.py") == {"test_client.py"}


@pytest.mark.parametrize("path, reason", [
    ("services/unused.py", "影響範圍不明"),
    ("deploy/unread.json", "影響範圍不明"),
    ("brand/new/thing.bin", "影響範圍不明"),
    ("tests/orphan_helper.py", "影響範圍不明"),
    ("db/requirements.txt", "共用依賴"),
    ("Makefile", "共用依賴"),
    ("docs/architecture/oss-inventory/environment.lock", "共用依賴"),
    (WORKFLOW, "共用依賴"),
    ("scripts/ci_select_tests.py", "共用依賴"),
    ("pyproject.toml", "共用依賴"),
    ("tests/conftest.py", "共用依賴"),
    ("tests/db/conftest.py", "共用依賴"),
    ("tests/unit/__init__.py", "收集方式"),
    ("tools/development-orchestrator/__init__.py", "收集方式"),
])
def test_unknown_path_and_shared_dependency_run_everything(repo, path, reason):
    repo.edit(path, "tests/test_money.py")
    assert_full(repo.plan(), f"{path}：")
    assert_full(repo.plan(), reason)


@pytest.mark.parametrize("path", ["services/orders/late.py", "tests/test_money.py", "docs/guide.md"])
def test_deletion_runs_everything(repo, path):
    repo.git("rm", "-q", path)
    repo.commit()
    assert_full(repo.plan(), f"{path}：刪除")


@pytest.mark.parametrize("old, new", [("services/orders/late.py", "services/orders/later.py"),
                                      ("docs/guide.md", "docs/guide-2.md")])
def test_rename_reports_both_paths_and_runs_everything(repo, old, new):
    repo.git("config", "diff.renames", "copies")
    repo.git("mv", old, new)
    repo.commit()
    result = repo.plan()
    assert sorted(result["changes"]) == sorted([f"D {old}", f"A {new}"])
    assert_full(result, f"{old}：刪除")


def test_symlink_runs_everything(repo):
    (repo.root / "docs/link.md").symlink_to("guide.md")
    repo.commit()
    assert_full(repo.plan(), "docs/link.md：符號連結")


def test_syntax_error_runs_everything(repo):
    repo.write("services/money.py", "def add(:\n")
    repo.commit()
    assert_full(repo.plan(), "無法分析引用")


def test_dynamic_import_and_unknown_directory_are_always_selected(repo):
    repo.write("tests/test_plugin.py", "import importlib\n\ndef test_x(name='json'):\n    importlib.import_module(name)\n")
    repo.write("tests/test_walk.py", "import os\n\ndef test_x(where='.'):\n    os.listdir(where)\n")
    repo.base = repo.commit()
    assert repo.chosen("docs/guide.md") == {"test_plugin.py", "test_walk.py"}


def reader(repo, body, head="import glob, importlib, os, subprocess, sys\nfrom pathlib import Path\nimport pytest\n"):
    """新增一個只在測試函式內讀取的測試檔。該檔執行期間才讀，收集階段的對照看不到。"""
    repo.write("tests/test_reader.py", f"{head}\ndef test_reader():\n    {body}\n")
    repo.base = repo.commit()


@pytest.mark.parametrize("body", [
    'assert all(p.read_text() for p in Path(".").rglob("*.md"))',
    'assert all(open(p).read() for p in glob.glob("**/*.md", recursive=True))',
    'assert list(Path("./docs/..").rglob("*.md"))',
    'assert list(Path("docs").glob("../*/*.md"))',
    'assert glob.glob("*/guide.md")',
    'assert glob.glob("*.md", root_dir="docs")',
    'assert list(glob.iglob("**/*.md", recursive=True))',
    'assert glob.glob(os.path.join(os.path.dirname(__file__), "..", "**", "*.md"), recursive=True)',
    'assert glob.glob(str(Path(__file__).parents[1] / "**" / "*.md"), recursive=True)',
    'assert glob.glob(f"{Path(__file__).parents[1]}/**/*.md", recursive=True)',
    'assert list(os.walk("."))',
    'assert os.listdir("..")',
    'assert [list((Path(__file__).parents[1] / name).iterdir()) for name in ("docs",)]',
    'assert [os.listdir(f"{name}/") for name in ("docs",)]',
    'assert [p for name in ("docs",) for p in Path(name).iterdir()]',
    'from glob import glob as find; assert find("**/*.md", recursive=True)',
    'from os import walk; walker = walk; assert list(walker("."))',
    'walker = os.walk; assert list(walker("."))',
    'walker = Path(".").rglob; assert list(walker("*.md"))',
    'assert [list(names) for names in map(os.listdir, ["docs"])]',
    'import pkgutil; assert not list(pkgutil.walk_packages(["."]))',
    'import tarfile; tarfile.main(["-c", "/tmp/x.tar", "docs"])',
    'import zipfile; zipfile.main(["-c", "/tmp/x.zip", "docs"])',
    'import zipfile; zipfile.PyZipFile("/tmp/x.zip", "w").writepy("docs")',
    'from shutil import make_archive as pack; pack("/tmp/x", "tar", ".")',
])
def test_listing_from_the_root_or_an_unknown_start_is_always_selected(repo, body):
    reader(repo, body)
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}
    assert "列舉範圍不明的目錄" in repo.plan()["tests"]["tests/test_reader.py"][-1]


def test_enumerator_taken_by_name_is_always_selected(repo):
    reader(repo, 'assert list(getattr(Path("."), "rglob")("*.md"))')
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}
    assert "以名稱取得列舉或載入函式" in repo.plan()["tests"]["tests/test_reader.py"][-1]


def test_module_or_variable_sharing_an_enumerator_name_is_not_a_listing(repo):
    reader(repo, 'import ast; walk = [glob.escape("x")]; assert walk and list(ast.walk(ast.parse("1"))) and ast.walk')
    assert repo.chosen("docs/guide.md") == set()


@pytest.mark.parametrize("body", [
    'assert list(Path("docs").rglob("*.md"))',
    'assert glob.glob("docs/*.md")',
    'assert glob.glob("docs/**/*.md", recursive=True)',
    'assert glob.glob(str(Path(__file__).parents[1] / "docs" / "*.md"))',
    'assert glob.glob(os.path.join("docs", "*.md"))',
    'assert os.listdir(Path("docs", "."))',
    'assert list(Path("docs/none.txt").parent.iterdir())',
])
def test_listing_a_known_directory_selects_only_for_that_directory(repo, body):
    reader(repo, body)
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}
    repo.base = repo.commit()
    assert repo.chosen("AGENTS.md") == set()


@pytest.mark.parametrize("body", [
    'assert Path("docs", "guide.md").read_text()',
    'assert Path("docs").joinpath("guide.md").read_text()',
    'assert Path(Path("docs"), "guide.md").read_text()',
    'assert Path(Path(__file__).parents[1], "docs", "guide.md").read_text()',
    'assert Path(*("docs", "guide.md")).read_text()',
    'assert Path("docs", *["guide.md"]).read_text()',
    'assert [Path(Path(__file__).parents[1], "docs", stem + ".md").read_text() for stem in ("guide",)]',
    'assert open(os.path.join("docs", "guide.md")).read()',
    'assert open("/".join(["docs", "guide.md"])).read()',
    'assert [Path(folder, "guide.md").read_text() for folder in ("docs",)]',
    'assert [Path(folder, name).read_text() for folder, name in [("docs", "guide.md")]]',
    'assert [open(f"{folder}/guide.md").read() for folder in ("docs",)]',
    'assert [open("%s/guide.md" % folder).read() for folder in ("docs",)]',
    'assert open("{}/guide.md".format("docs")).read()',
    'assert Path("docs/收據.md").with_name("guide.md").read_text()',
    'assert Path("docs/guide.txt").with_suffix(".md").read_text()',
    'assert open("docs/guide" + ".md").read()',
    'assert open("docs" + os.sep + "guide" + ".md").read()',
    'assert open(str(Path(__file__).parents[1] / "docs" / "guide") + ".md").read()',
    'assert open(b"docs/guide.md").read()',
    'assert open(os.path.join(os.path.dirname(__file__), os.pardir, "docs", "guide.md")).read()',
    'assert open("%(folder)s/guide.md" % {"folder": "docs"}).read()',
    'assert open("{0}/{1:s}.md".format("docs", "guide")).read()',
    'assert open("%s/%s.md" % ("docs", "guide")).read()',
    'assert open("docs/guide.txt".replace(".txt", ".md")).read()',
    'assert open("{folder}/{name}.md".format(folder="docs", name="guide")).read()',
    'assert open("%(folder)s/%(name)s.md" % {"folder": "docs", "name": "guide"}).read()',
    'assert open("docs/guide.txt".removesuffix("txt") + "md").read()',
    'assert open("DOCS/GUIDE.MD".lower()).read()',
    'assert open("/".join(["docs", ".".join(["guide", "md"])])).read()',
    'assert open("docs/guide.md|x".split("|")[0]).read()',
    'assert open("docs/guide.mdx"[:-1]).read()',
    'assert open(f"docs/{\'GUIDE\'.lower():s}.md").read()',
    'assert open(b"docs/guide.txt".decode().replace("txt", "md")).read()',
    'parts = ("docs", "guide"); assert open("/".join(parts) + ".md").read()',
    'assert Path("docs/x.md").with_stem("guide").read_text()',
    'assert open(os.path.splitext("docs/guide.txt")[0] + ".md").read()',
    'assert open("docs/" + os.path.basename("x/GUIDE.md").lower()).read()',
    'assert open("docs/" + Path("x/guide.txt").stem + ".md").read()',
    'assert str(Path(__file__).parents[1] / "docs" / min([open("docs/guide.md").read()]))',
    'assert (Path(__file__).parents[1] / ("a" + open("docs/guide.md").read())).name',
])
def test_path_built_from_constants_selects_the_reader(repo, body):
    reader(repo, body)
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}


def test_list_that_may_have_been_changed_is_not_treated_as_a_constant(repo):
    reader(repo, 'parts = ["late"]; parts.insert(0, "services.orders"); assert importlib.import_module(".".join(parts))')
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}
    assert "動態載入不明模組" in repo.plan()["tests"]["tests/test_reader.py"][-1]


@pytest.mark.parametrize("name", ["user guide.md", "a,b (1)+c.md", "[id]@2~x&y'.md", "100%.md", "{name}.md", "說明（一）、二.md",
                                  "LICENSE-MIT", "READ ME", ".profile"])
@pytest.mark.parametrize("body", [
    "assert open({path!r}).read()",
    "assert Path({path!r}).read_text()",
    "assert Path('docs', {name!r}).read_text()",
    "assert [(Path(top) / {name!r}).read_text() for top in ('docs',)]",
    "subprocess.run(['cat', {path!r}], check=True)",
])
def test_file_name_with_spaces_or_punctuation_selects_only_its_reader(repo, name, body):
    repo.write(f"docs/{name}", "說明\n")
    repo.write("tests/test_guide.py", "def test_guide():\n    assert open('docs/guide.md').read()\n")
    reader(repo, body.format(path=f"docs/{name}", name=name))
    assert repo.chosen(f"docs/{name}") == {"test_reader.py"}
    repo.base = repo.commit()
    assert repo.chosen("docs/guide.md") == {"test_guide.py"}


@pytest.mark.parametrize("body", [
    """subprocess.run("cat 'docs/my runs/user guide.md'", shell=True, check=True)""",
    """subprocess.run(r"cat docs/my\\ runs/user\\ guide.md", shell=True, check=True)""",
    'assert [open(f"docs/my runs/{name} guide.md").read() for name in ("user",)]',
    'assert [open("docs/my runs/%s guide.md" % name).read() for name in ("user",)]',
    'assert list(Path("docs/my runs").iterdir())',
    'assert [open("docs/my runs/" + name).read() for name in os.listdir("docs/my runs")]',
    'subprocess.run(["ls", "docs/my runs"], check=True)',
    'subprocess.run("ls \'docs/my runs\'", shell=True, check=True)',
    'subprocess.run(["node", "clients/read.mjs"], check=True)',
    'import json; assert open(json.load(open("docs/index.json"))["file"]).read()',
])
def test_path_with_spaces_inside_a_command_or_another_file_selects_the_reader(repo, body):
    path = "docs/my runs/user guide.md"
    repo.write(path, "說明\n")
    repo.write("docs/index.json", json.dumps({"file": path}))
    repo.write("clients/read.mjs", f"import fs from 'node:fs';\nfs.readFileSync('{path}');\n")
    reader(repo, body)
    assert repo.chosen(path) == {"test_reader.py"}


@pytest.mark.parametrize("body", [
    'assert [open(f"docs/user {name}.md").read() for name in ("guide",)]',
    'assert [open("docs/user %s.md" % name).read() for name in ("guide",)]',
    'assert [open("docs/user {}.md".format(name)).read() for name in ("guide",)]',
    'assert [open("docs/user " + name + ".md").read() for name in ("guide",)]',
])
def test_partly_known_file_name_with_spaces_selects_the_reader(repo, body):
    repo.write("docs/user guide.md", "說明\n")
    reader(repo, body)
    assert repo.chosen("docs/user guide.md") == {"test_reader.py"}


def test_json_with_escaped_characters_selects_the_reader(repo):
    repo.write("docs/index.json", json.dumps({"file": "docs/收據.md"}))
    reader(repo, 'import json; assert open(json.load(open("docs/index.json"))["file"]).read()')
    assert repo.chosen("docs/收據.md") == {"test_receipt.py", "test_reader.py"}


def test_unquoted_path_in_a_shell_script_selects_the_reader(repo):
    repo.write("scripts/show.sh", "#!/bin/sh\ncat docs/guide.md\n")
    reader(repo, 'subprocess.run(["sh", "scripts/show.sh"], check=True)')
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}


@pytest.mark.parametrize("body", [
    'assert [list((Path(top) / "runs").iterdir()) for top in ("docs",)]',
    'assert [os.listdir(os.path.join(top, "runs")) for top in ("docs",)]',
    'assert [os.listdir(f"{top}/runs") for top in ("docs",)]',
    'assert [(Path(top) / "runs" / name).read_text() for top, name in [("docs", "1" + ".txt")]]',
])
def test_known_directory_below_an_unknown_start_selects_the_reader(repo, body):
    repo.write("docs/runs/0.txt", "x\n")
    reader(repo, body)
    assert repo.chosen("docs/runs/1.txt") == {"test_reader.py"}
    repo.base = repo.commit()
    assert repo.chosen("docs/guide.md") == set()


@pytest.mark.parametrize("body", [
    'command = ["git", "ls-files"]; assert subprocess.check_output(command)',
    'assert subprocess.check_output("git -c core.quotepath=off ls-files", shell=True)',
    'assert subprocess.check_output(["git", "ls-files", "docs/", "*.sql"])',
    'subprocess.run(["node", "clients/list.mjs"], check=True)',
])
def test_listing_through_another_program_is_always_selected(repo, body):
    repo.write("clients/list.mjs", "import fs from 'node:fs';\nfs.readdirSync(process.cwd());\n")
    reader(repo, body)
    assert repo.chosen("db/migrations/0001_base.up.sql") == {"test_migrations.py", "test_reader.py"}
    assert repo.plan()["tests"]["tests/test_reader.py"][-1].startswith("每次都選：")


def test_every_reader_is_selected_when_another_test_names_the_file_directly(repo):
    """不在隔離區的檔案只要有一個直接引用者，就不會落入「查不到引用」的擴測，漏掉其他讀取者便沒有補救。"""
    schema = "specs/shared/order.schema.json"
    repo.write("tests/test_tree.py", "from pathlib import Path\n\ndef test_tree():\n"
                                     "    assert all(p.read_text() for p in Path('.').rglob('*.json'))\n")
    repo.write("tests/test_glob.py", "import glob\n\ndef test_glob():\n"
                                     "    assert all(open(p).read() for p in glob.glob('**/*.json', recursive=True))\n")
    reader(repo, 'assert Path("specs", "shared", "order.schema.json").read_text()')
    assert repo.chosen(schema) == {"test_schema.py", "test_tree.py", "test_glob.py", "test_reader.py"}
    assert repo.plan()["tests"]["tests/test_reader.py"] == [f"引用：tests/test_reader.py -> {schema}"]
    repo.base = repo.commit()
    assert repo.chosen("docs/收據.md") == {"test_receipt.py", "test_tree.py", "test_glob.py"}


@pytest.mark.parametrize("body", [
    'assert importlib.import_module("helper").VALUE',
    'assert __import__("helper").VALUE',
    'name = "helper"; assert importlib.import_module(name).VALUE',
    'load = importlib.import_module; assert load("helper").VALUE',
    'assert pytest.importorskip("helper").VALUE',
    'subprocess.run([sys.executable, "-m", "helper"], check=True)',
    'subprocess.run(f"{sys.executable} -m helper", shell=True, check=True)',
    'subprocess.run([sys.executable, "-c", "import json, helper"], check=True)',
    """subprocess.run([sys.executable, "-c", "__import__('helper')"], check=True)""",
    'assert importlib.import_module("hel{}".format("per")).VALUE',
    'assert __import__("helper_v2".replace("_v2", "")).VALUE',
    'assert importlib.import_module("hel" + "per").VALUE',
    'assert importlib.import_module("hel%s" % "per").VALUE',
    'assert importlib.import_module("".join(["hel", "per"])).VALUE',
    'name = "HELPER".lower(); assert pytest.importorskip(name).VALUE',
    'subprocess.run([sys.executable, "-m", "hel{}".format("per")], check=True)',
    'subprocess.run([sys.executable, "-mpytest", "-phelper"], check=True)',
    'subprocess.run("pytest -p helper", shell=True, check=True)',
])
def test_constant_module_name_selects_the_importer(repo, body):
    repo.write("helper.py", "VALUE = 1\n")
    repo.write("tests/test_direct.py", "import helper\n\ndef test_direct():\n    assert helper.VALUE\n")
    reader(repo, body)
    repo.write("helper.py", "VALUE = 0\n")
    assert repo.chosen("helper.py") == {"test_direct.py", "test_reader.py"}


@pytest.mark.parametrize("body", [
    'assert [importlib.import_module(name) for name in sys.argv]',
    'assert [__import__(name) for name in sys.argv]',
    'assert [pytest.importorskip(name) for name in sys.argv]',
    'load = importlib.import_module; assert [load(name) for name in sys.argv]',
    'assert [importlib.import_module("services.{}.late".format(name)) for name in ("orders",)]',
    'assert [importlib.import_module("services.x.late".replace("x", name)) for name in ("orders",)]',
    'assert importlib.import_module(".late", package="services.orders").VALUE',
    'assert __import__("services.orders", fromlist=["late"]).late.VALUE',
])
def test_module_name_that_cannot_be_resolved_is_always_selected(repo, body):
    reader(repo, body)
    assert "test_reader.py" in repo.chosen("services/orders/late.py")
    repo.base = repo.commit()
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}
    assert "動態載入不明模組" in repo.plan()["tests"]["tests/test_reader.py"][-1]


@pytest.mark.parametrize("name, changed", [("services.orders.late", "services/orders/late.py"), ("helper", "helper.py")])
def test_entry_point_notation_selects_the_module(repo, name, changed):
    """模組與物件以冒號相連的名稱常交給第三方套件載入，看不到載入的呼叫。"""
    repo.write("helper.py", "VALUE = 1\n")
    repo.write("tests/late_test.py", "def test_late():\n    import helper\n    from services.orders import late\n"
                                     "    assert helper.VALUE == late.VALUE\n")
    reader(repo, f'from some_server import serve; serve("{name}:VALUE")')
    assert repo.chosen(changed) == {"late_test.py", "test_reader.py"}


HELPER = "VALUE = {}\nif __name__ == '__main__':\n    assert VALUE == 1\n"
# 每種寫法各用一個檔案。放在一起時，其中一種讓匯入者必選，就看不出其他寫法有沒有被追到。
READS = {
    "reads.py": """def read(path):
    return open(path).read()

def rest(*args, **words):
    return read(*args, **words)

def lines(path):
    yield read(path)
""",
    "joins.py": """def both(folder, name):
    return open(f"{folder}/{name}.md").read()
""",
    "outside.py": """import os
DEFAULT = os.environ.get("GUIDE", "")

def guide():
    return os.environ["GUIDE"]
""",
    "tables.py": """import os

def read(path):
    return open(path).read()

def guide():
    return os.environ["GUIDE"]

TABLE = {"read": read, "guide": guide}
""",
    "shells.py": """import subprocess

def execute(command, cwd=None):
    subprocess.run(command, cwd=cwd, shell=isinstance(command, str), check=True)
""",
    "readers.py": """class Reader:
    def __init__(self, path):
        self.path = path

    @property
    def text(self):
        return open(self.path).read()
""",
    "properties.py": """import os

class Place:
    @property
    def path(self):
        return os.environ["GUIDE"]

def make():
    return Place()
""",
    "records.py": """from dataclasses import dataclass

@dataclass
class Record:
    path: str

    def text(self):
        return open(self.path).read()
""",
    "pairs.py": """from typing import NamedTuple

class Pair(NamedTuple):
    name: str
    path: str
""",
    "sources.py": """import os

class Source:
    def __call__(self):
        return os.environ["GUIDE"]

    def __getitem__(self, name):
        return os.environ[name]

    def __iter__(self):
        yield os.environ["GUIDE"]

    def __str__(self):
        return os.environ["GUIDE"]

    def __enter__(self):
        return os.environ["GUIDE"]

    def __exit__(self, *error):
        pass
""",
    "splits.py": """import os

class Place:
    def split(self):
        return {"file": os.environ["GUIDE"]}

    def get(self, name):
        return os.environ["GUIDE"]

    def digest(self):
        return os.environ["GUIDE"]
""",
    "laters.py": """LATER = None

def later():
    return open(LATER).read()
""",
}
HIDDEN = {}  # {寫法: (編號, 變更檔)}，由 hidden_cases 登記


def hidden_cases(changed, bodies):
    """登記一組只能由寫法看出引用的讀取者。changed 是它在執行時才會用到的檔案。"""
    for body in bodies:
        HIDDEN[body] = len(HIDDEN), changed
    return pytest.mark.parametrize("body", bodies)


@pytest.fixture(scope="module")
def hidden(tmp_path_factory):
    """把 HIDDEN 每個寫法寫成一個測試檔，用 pytest 實際執行，再依序只變更 helper.py 與 docs/guide.md 各選一次。

    helper.py 已有 test_util.py 直接引用，docs/ 在隔離區，都不會因為查不到引用而擴測，漏選就沒有補救。
    回傳 {寫法: 選案理由}，漏選時是空清單。每個寫法都先確認變更前通過、變更後失敗，才算真的有引用。
    執行期才知道的名稱由環境變數傳入。
    """
    with TemporaryDirectory(dir=tmp_path_factory.mktemp("hidden")) as directory:
        return _hidden_plans(Repo(Path(directory)))


def _hidden_plans(repo):
    repo.write("helper.py", HELPER.format(1))
    repo.write("runner.py", "def run(module, name):\n    return getattr(module, name)()\n")
    repo.write("lister.py", "def every(module):\n    return [value() for name, value in vars(module).items() if name[:5] == 'test_']\n")
    repo.write("scripts/module.sh", 'python3 -m "$1"\n')
    repo.write("scripts/code.sh", """python3 -c "assert __import__('hel' + 'per').VALUE == 1"\n""")
    repo.write("deploy/guides.txt", "docs/guide.md\n")
    repo.write("deploy/scripts.txt", "helper.py\n")
    for path, text in READS.items():
        repo.write(path, text)
    repo.write("scripts/show.py", "import argparse\nparser = argparse.ArgumentParser()\nparser.add_argument('file')\n"
                                  "assert open(parser.parse_args().file).read() == '說明\\n'\n")
    repo.write("scripts/grep.sh", 'grep -q 說明 "$FOLDER/$FILE"\n')
    repo.write("scripts/walk.sh", "grep -rq --include='*.md' 說明 .\n")
    repo.write("packer.py", "def pack(archive, name):\n    archive.add(name)\n")
    repo.write("tests/test_util.py", "def test_late():\n    import helper\n    assert helper.VALUE == 1\n")
    paths = {body: f"tests/test_hidden_{number}.py" for body, (number, _) in HIDDEN.items()}
    for body, path in paths.items():
        repo.write(path, "import importlib, io, operator, os, pkgutil, subprocess, sys, tarfile\n"
                         f"from pathlib import Path\nimport pytest\n\ndef test_hidden():\n    {body}\n")

    def outcomes(word):
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-v", "--tb=short", *paths.values()],
            cwd=repo.root, capture_output=True, text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "MODULE": "helper", "CASE": "test_late", "FOLDER": "docs", "FILE": "guide.md",
                 "CODE": "import helper; assert helper.VALUE == 1", "EXPR": "__import__('helper').VALUE",
                 "GUIDE": "docs/guide.md", "GUIDES": "docs/guide.md\n", "CONFIG": '{"file": "docs/guide.md"}', "GET": "read"})
        wrong = [body for body, path in paths.items() if f"{path}::test_hidden {word}" not in result.stdout]
        assert not wrong, f"不是 {word}：{wrong}\n{result.stdout[-6000:]}{result.stderr[-2000:]}"

    repo.base = repo.commit()
    outcomes("PASSED")
    plans = {}
    for changed, text in [("helper.py", HELPER.format(222)), ("docs/guide.md", "changed text\n")]:
        base = repo.git("rev-parse", "HEAD")
        repo.write(changed, text)
        repo.commit()
        plans[changed] = repo.plan(base)
        assert plans[changed]["mode"] == "selected", plans[changed]["full_reasons"]
    outcomes("FAILED")
    return {body: plans[changed]["tests"].get(paths[body], []) for body, (_, changed) in HIDDEN.items()}


@hidden_cases("helper.py", [
    'subprocess.run([sys.executable, "-mhelper"], check=True)',
    'subprocess.run([sys.executable, "-Bmhelper"], check=True)',
    'subprocess.run([sys.executable, "-Bm", "helper"], check=True)',
    'subprocess.run([sys.executable, "-mhel" + "per"], check=True)',
    'subprocess.run([sys.executable, "-m" + "helper"], check=True)',
    'subprocess.run(f"{sys.executable} -mhelper", shell=True, check=True)',
    'subprocess.run(f"{sys.executable} -Bm helper", shell=True, check=True)',
    """subprocess.run(f"{sys.executable} -m 'helper'", shell=True, check=True)""",
    'assert os.system(sys.executable + " -mhelper") == 0',
    'assert os.system("cd . && python3 -Bsmhelper") == 0',
    'assert os.spawnl(os.P_WAIT, sys.executable, "python", "-mhelper") == 0',
])
def test_module_run_with_the_switch_and_name_joined(hidden, body):
    assert [reason.partition(" -> ")[2] for reason in hidden[body]] == ["helper.py"]


@hidden_cases("helper.py", [
    'name = os.environ["MODULE"]; subprocess.run([sys.executable, "-m", name], check=True)',
    'name = os.environ["MODULE"]; subprocess.run([sys.executable, "-m" + name], check=True)',
    'name = os.environ["MODULE"]; subprocess.run([sys.executable, f"-Bm{name}"], check=True)',
    'name = os.environ["MODULE"]; subprocess.run(f"{sys.executable} -m {name}", shell=True, check=True)',
    'name = os.environ["MODULE"]; subprocess.run([sys.executable, "-m", *[name]], check=True)',
    'name = os.environ["MODULE"]; subprocess.run([sys.executable, "-m"] + [name], check=True)',
    'cmd = [sys.executable]; cmd.append("-m"); cmd.append(os.environ["MODULE"]); subprocess.run(cmd, check=True)',
    'subprocess.run((sys.executable + " -m " + os.environ["MODULE"]).split(), check=True)',
    """subprocess.run('python3 -m "$MODULE"', shell=True, check=True)""",
    'subprocess.run(["sh", "scripts/module.sh", os.environ["MODULE"]], check=True)',
])
def test_module_run_by_an_unknown_name_is_always_selected(hidden, body):
    assert "動態載入不明模組" in hidden[body][-1]


@hidden_cases("helper.py", [
    'assert pkgutil.resolve_name("helper:VALUE") == 1',
    'assert pkgutil.resolve_name("helper.VALUE") == 1',
    'assert pkgutil.resolve_name("helper").VALUE == 1',
    'assert pkgutil.resolve_name("hel" + "per:VALUE") == 1',
    'name = "VALUE"; assert pkgutil.resolve_name(f"helper:{name}") == 1',
    'from pkgutil import resolve_name; assert resolve_name("helper:VALUE") == 1',
    'from pkgutil import resolve_name as find; assert find("helper:VALUE") == 1',
    'pkgutil.resolve_name("test_util:test_late")()',
    'pkgutil.resolve_name("test_util:" + "test_" + "late")()',
    'name = os.environ["CASE"][5:]; pkgutil.resolve_name(f"test_util:test_{name}")()',
    'name = os.environ["MODULE"]; assert pkgutil.resolve_name(name).VALUE == 1',
    'name = os.environ["MODULE"]; assert pkgutil.resolve_name(f"{name}:VALUE") == 1',
    'assert pkgutil.resolve_name(name="helper:VALUE") == 1',
    'import pydoc; assert pydoc.locate("hel" + "per.VALUE") == 1',
    'import pydoc; assert pydoc.locate(os.environ["MODULE"]).VALUE == 1',
    'from unittest import mock; name = os.environ["MODULE"]; p = mock.patch(name + ".VALUE", 0); p.start(); old = p.temp_original; p.stop(); assert old == 1',
    'from importlib.metadata import EntryPoint; assert EntryPoint("a", "helper:VALUE", "g").load() == 1',
    'from importlib.metadata import EntryPoint; assert EntryPoint("a", "hel" + "per:VALUE", "g").load() == 1',
    'from importlib.metadata import EntryPoint; assert EntryPoint("a", os.environ["MODULE"], "g").load().VALUE == 1',
    'from importlib.metadata import EntryPoint; assert EntryPoint(name="a", group="g", value=os.environ["MODULE"]).load().VALUE == 1',
    'from pytest import MonkeyPatch; name = os.environ["MODULE"]; p = MonkeyPatch(); p.setattr(name + ".VALUE", 0); old = p._setattr[0][2]; p.undo(); assert old == 1',
    'import unittest; name = os.environ["MODULE"]; load = unittest.defaultTestLoader.loadTestsFromName; load(name); assert sys.modules[name].VALUE == 1',
])
def test_object_loaded_by_its_full_name(hidden, body):
    assert hidden[body]


def test_object_name_known_only_after_the_colon_follows_the_module(repo):
    """模組已知時只追那個模組，不必每次都選。"""
    reader(repo, 'import pkgutil; assert [pkgutil.resolve_name(f"services.orders.late:{name}") for name in ("VALUE",)]')
    assert repo.chosen("services/orders/late.py") == {"late_test.py", "test_reader.py"}
    repo.base = repo.commit()
    assert repo.chosen("docs/guide.md") == set()


@hidden_cases("helper.py", [
    'import test_util; getattr(test_util, "te" + "st_late")()',
    'import test_util; name = "late"; getattr(test_util, f"test_{name}")()',
    'import test_util; getattr(test_util, "test_{}".format("late"))()',
    'import test_util; name = os.environ["CASE"]; getattr(test_util, name)()',
    'import test_util; name = os.environ["CASE"][5:]; getattr(test_util, "test_" + name)()',
    'import test_util; [getattr(test_util, name)() for name in ("test_" + "late",)]',
    'import test_util; get = getattr; get(test_util, "te" + "st_late")()',
    'import test_util; list(map(getattr, [test_util], ["te" + "st_late"]))[0]()',
    'import test_util; get = getattr; get(test_util, os.environ["CASE"])()',
    'import test_util; operator.attrgetter("te" + "st_late")(test_util)()',
    'import test_util; name = os.environ["CASE"]; operator.attrgetter(name)(test_util)()',
    'import test_util; operator.methodcaller("te" + "st_late")(test_util)',
    'import test_util; test_util.__getattribute__("te" + "st_late")()',
    'import test_util; import runner; runner.run(test_util, "te" + "st_late")',
    'import test_util; import runner; runner.run(test_util, os.environ["CASE"])',
    'import test_util; import lister; lister.every(test_util)',
    'from tests import test_util as util; getattr(util, os.environ["CASE"])()',
    'import test_util; module = test_util; getattr(module, os.environ["CASE"])()',
    'import test_util; self = test_util; getattr(self, os.environ["CASE"])()',
    'getattr(importlib.import_module("test_util"), os.environ["CASE"])()',
    'subprocess.run([sys.executable, "-c", "import sys; sys.path[:0] = [\'tests\']; import test_util; test_util.test_late()"], check=True)',
])
def test_test_function_taken_by_a_computed_name(hidden, body):
    assert hidden[body]


def test_known_attribute_name_does_not_reach_other_test_functions(repo):
    """取得的名稱算得出來且不是測試函式時，不必承擔那個檔案其他測試的依賴。"""
    repo.write("tests/test_util.py", "def build():\n    return 1\n\ndef test_late():\n"
                                     "    from services.orders.late import VALUE\n    assert VALUE\n")
    reader(repo, 'import test_util; assert getattr(test_util, "bui" + "ld")()')
    assert repo.chosen("services/orders/late.py") == {"late_test.py", "test_util.py"}


def test_test_module_that_is_never_handed_over_keeps_its_other_functions_out(repo):
    """別處有不明的 getattr，但測試模組只用來取固定名稱時，那個 getattr 取不到它的測試函式。"""
    repo.write("tests/test_util.py", "LIMIT = 1\n\ndef test_late():\n    from services.orders.late import VALUE\n    assert VALUE\n")
    repo.write("runner.py", "def field(record, name):\n    return getattr(record, name)\n")
    body = "import runner, test_util; assert runner.field(test_util.LIMIT, 'real'); setattr(test_util, 'LIMIT', 2)"
    reader(repo, body)
    assert repo.chosen("services/orders/late.py") == {"late_test.py", "test_util.py"}
    reader(repo, body + "; runner.field(test_util, 'LIMIT')")
    repo.base = repo.commit()
    assert repo.chosen("services/orders/late.py") == {"late_test.py", "test_util.py", "test_reader.py"}


@pytest.mark.parametrize("body", [
    'assert list(getattr(Path("."), "rg" + "lob")("*.md"))',
    'assert [getattr(os, name)(".") for name in ("listdir",)]',
    'assert [getattr(Path("."), name)("*.md") for name in ("rglob",)]',
    'assert vars(os)["list" + "dir"](".")',
])
def test_enumerator_taken_by_a_computed_name_is_always_selected(repo, body):
    reader(repo, body)
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}


ARCHIVE = ('with tarfile.open(fileobj=io.BytesIO(), mode="w") as t: {}; '
           'assert sum(m.size for m in t.getmembers()) == 7 + len("會被測試讀取\\n".encode())')


@hidden_cases("docs/guide.md", [ARCHIVE.format(add) for add in (
    't.add("docs")',
    't.add(name="docs")',
    't.add("do" + "cs")',
    't.add("./docs/")',
    't.add(str(Path("docs")))',
    't.add(Path(__file__).parents[1] / "docs")',
    '[t.add(name) for name in ("docs",)]',
    'add = t.add; add("docs")',
    'list(map(t.add, ["docs"]))',
    'os.chdir("docs"); t.add("."); os.chdir("..")',
    'import packer; packer.pack(t, "docs")',
    'import packer; packer.pack(t, os.environ["FOLDER"])',
    't.add(arcname="x", name="docs")',
    'tarfile.TarFile.add(t, "docs")',
    'getattr(t, "add")("docs")',
    'getattr(t, "ad" + "d")("docs")',
)])
def test_directory_added_to_an_archive_selects_the_reader(hidden, body):
    assert hidden[body]


def test_archive_of_a_known_directory_selects_only_for_that_directory(repo):
    reader(repo, 'import io, tarfile; tarfile.open(fileobj=io.BytesIO(), mode="w").add("docs"); seen = set(); seen.add')
    repo.write("tests/test_packed.py", "import io, tarfile\n\ndef test_packed(tmp_path):\n"
                                       "    tarfile.open(fileobj=io.BytesIO(), mode='w').add(tmp_path / 'x')\n")
    repo.base = repo.commit()
    assert repo.chosen("db/migrations/0001_base.up.sql") == {"test_migrations.py", "test_reader.py"}


@hidden_cases("helper.py", [
    'assert eval("__import__(\'hel\' + \'per\').VALUE") == 1',
    'code = "__import__(\'hel\' + \'per\').VALUE"; assert eval(code) == 1',
    'name = os.environ["MODULE"]; assert eval("__import__(name).VALUE") == 1',
    'name = os.environ["MODULE"]; assert eval(f"__import__({name!r}).VALUE") == 1',
    'space = {}; exec("import hel" + "per as h", space); assert space["h"].VALUE == 1',
    'space = {}; name = os.environ["MODULE"]; exec("import " + name + " as h", space); assert space["h"].VALUE == 1',
    'space = {}; exec(compile("import hel" + "per as h", "x", "exec"), space); assert space["h"].VALUE == 1',
    'run = eval; assert run("__import__(\'hel\' + \'per\').VALUE") == 1',
    'eval(os.environ["CODE"].partition(";")[2].replace("assert", "").replace("helper", "__import__(\'hel\' + \'per\')") + " or 1 / 0")',
    'exec(os.environ["CODE"])',
    'exec(compile(os.environ["CODE"], "x", "exec"))',
    'list(map(exec, [os.environ["CODE"]]))',
    'space = __builtins__; space["ex" + "ec"](os.environ["CODE"])',
    'import builtins; assert builtins.eval("__import__(\'hel\' + \'per\').VALUE") == 1',
    'import builtins; assert getattr(builtins, "ev" + "al")("__import__(\'hel\' + \'per\').VALUE") == 1',
    'import test_util; eval("test_" + "util.test_" + "late()")',
    """subprocess.run([sys.executable, "-c", "assert __import__('hel' + 'per').VALUE == 1"], check=True)""",
    """subprocess.run([sys.executable, "-c", "import importlib as i; assert i.import_module('hel' + 'per').VALUE == 1"], check=True)""",
    """subprocess.run([sys.executable, "-c", "eval(\\"__import__('hel' + 'per').VALUE == 1 or 1 / 0\\")"], check=True)""",
    """subprocess.run(sys.executable + ''' -c "assert __import__('hel' + 'per').VALUE == 1"''', shell=True, check=True)""",
    """name = os.environ["MODULE"]; subprocess.run([sys.executable, "-c", f"import {name} as h; assert h.VALUE == 1"], check=True)""",
    """name = os.environ["MODULE"]; subprocess.run([sys.executable, "-c", f"from {name} import VALUE; assert VALUE == 1"], check=True)""",
    'subprocess.run([sys.executable, "-c", os.environ["CODE"]], check=True)',
    """subprocess.run('python3 -c "$CODE"', shell=True, check=True)""",
    'subprocess.run(["sh", "scripts/code.sh"], check=True)',
    'subprocess.run([sys.executable, "-c" + os.environ["CODE"]], check=True)',
    'subprocess.run([sys.executable, "-Bc", os.environ["CODE"]], check=True)',
    'subprocess.run([sys.executable, "-B", "-c", os.environ["CODE"]], check=True)',
    'subprocess.run(["python3", "-c", os.environ["CODE"]], check=True)',
    'subprocess.run([sys.executable, "-cimport helper; assert helper.VALUE == 1"], check=True)',
    'subprocess.run([sys.executable, "-Bcimport hel" + "per as h; assert h.VALUE == 1"], check=True)',
    'subprocess.run([sys.executable, "-"], input=os.environ["CODE"], text=True, check=True)',
    'subprocess.run([sys.executable], input=os.environ["CODE"], text=True, check=True)',
    'cmd = [sys.executable, "-c"]; cmd.append(os.environ["CODE"]); subprocess.run(cmd, check=True)',
    'import timeit; timeit.timeit(os.environ["CODE"], number=1)',
    'import code; space = {}; code.InteractiveInterpreter(space).runsource(os.environ["CODE"].partition(";")[0]); assert space["helper"].VALUE == 1',
    'run = __builtins__["ev" + "al"]; assert run("__import__(\'hel\' + \'per\').VALUE") == 1',
])
def test_code_run_from_a_string_selects_the_caller(hidden, body):
    assert hidden[body]


@hidden_cases("helper.py", [
    'subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-k", "test_late"], check=True)',
    'subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "tests", "-k", "test_late"], check=True)',
    'subprocess.run([sys.executable, "-mpytest", "-p", "no:cacheprovider", "-ktest_late"], check=True)',
    'subprocess.run(f"{sys.executable} -m pytest -p no:cacheprovider -k test_late tests", shell=True, check=True)',
    'assert pytest.main(["-p", "no:cacheprovider", "-k", "test_late"]) == 0',
])
def test_running_a_whole_test_directory_is_always_selected(hidden, body):
    """子程序執行整批測試時，會用到那些測試的所有依賴。"""
    assert "執行範圍不明的測試" in hidden[body][-1]


@hidden_cases("docs/guide.md", [
    'subprocess.run("grep -q 說明 docs/guide.md".split(), check=True)',
    'subprocess.run("grep -rq 說明 docs".split(), check=True)',
    'cmd = ["grep", "-rq", "說明"]; cmd.append("docs"); subprocess.run(cmd, check=True)',
    'cmd = ["grep", "-rq", "說明"]; cmd += ["docs"]; subprocess.run(cmd, check=True)',
    'cmd = ["grep", "-rq", "說明"]; subprocess.run(cmd + ["docs"], check=True)',
    'cmd = ["grep", "-rq", "說明"]; subprocess.run([*cmd, *["docs"]], check=True)',
    'assert os.spawnlp(os.P_WAIT, "egrep", "egrep", "-rq", "說明", "docs") == 0',
    'os.chdir("docs"); text = open(os.environ["FILE"]).read(); os.chdir(".."); assert text == "說明\\n"',
])
def test_directory_given_to_a_program_selects_the_reader(hidden, body):
    assert hidden[body]


SAYS = ' == "說明\\n"'


@hidden_cases("docs/guide.md", [body.replace("SAYS", SAYS) for body in [
    'assert Path(os.environ["FOLDER"], os.environ["FILE"]).read_text()SAYS',
    'assert open(os.path.join(os.environ["FOLDER"], os.environ["FILE"])).read()SAYS',
    'assert (Path.cwd() / os.environ["FOLDER"] / os.environ["FILE"]).read_text()SAYS',
    'name = os.getenv("GUIDE"); assert open(name).read()SAYS',
    'from os import environ as env; assert open(env.get("GUIDE")).read()SAYS',
    'env = dict(os.environ); assert open(env["GUIDE"]).read()SAYS',
    'c = {"file": os.environ["GUIDE"]}; assert open(c["file"]).read()SAYS',
    'c = {}; c.setdefault("a", {})["b"] = os.environ["GUIDE"]; assert open(c["a"]["b"]).read()SAYS',
    'c = {os.environ["GUIDE"]: 1}; assert [open(name).read() for name in c][0]SAYS',
    'names = []; names.append(os.environ["GUIDE"]); assert open(names[0]).read()SAYS',
    'import json; assert open(json.loads(os.environ["CONFIG"])["file"]).read()SAYS',
    'assert open(open("deploy/guides.txt").read().strip()).read()SAYS',
    'assert [open(line.strip()).read() for line in open("deploy/guides.txt")][0]SAYS',
    'assert open(subprocess.check_output(["printenv", "GUIDE"], text=True).strip()).read()SAYS',
    'assert open(os.path.expandvars("$FOLDER/$FILE")).read()SAYS',
    'assert list(map(open, [os.environ["GUIDE"]]))[0].read()SAYS',
    'show = open; assert show(os.environ["GUIDE"]).read()SAYS',
    'assert Path.read_text(Path(os.environ["GUIDE"]))SAYS',
    'text = Path(os.environ["GUIDE"]).read_text; assert text()SAYS',
    'assert getattr(Path(os.environ["GUIDE"]), "read_text")()SAYS',
    'assert Path(os.environ["GUIDE"]).stat().st_size == 7',
    'assert os.path.getsize(os.environ["GUIDE"]) == 7',
    'import linecache; assert linecache.getline(os.environ["GUIDE"], 1)SAYS',
    'import shutil, tempfile; assert open(shutil.copy(os.environ["GUIDE"], tempfile.mkdtemp())).read()SAYS',
    'subprocess.run(["grep", "-q", "說明", os.environ["GUIDE"]], check=True)',
    'run = subprocess.run; run(["grep", "-q", "說明", os.environ["GUIDE"]], check=True)',
    'subprocess.run(\'grep -q 說明 "$FOLDER/$FILE"\', shell=True, check=True)',
    'subprocess.run(["xargs", "grep", "-q", "說明"], input=os.environ["GUIDES"], text=True, check=True)',
    'assert subprocess.check_output(["xargs", "cat"], input=os.environ["GUIDES"], text=True)SAYS',
    'subprocess.run([sys.executable, "scripts/show.py", os.environ["GUIDE"]], check=True)',
    'subprocess.run(["sh", "scripts/grep.sh"], check=True)',
]])
def test_file_named_by_outside_data_selects_the_reader(hidden, body):
    assert hidden[body]


@hidden_cases("docs/guide.md", [body.replace("SAYS", SAYS) for body in [
    'assert all(Path(f"{folder}/{stem}.md").read_text()SAYS for folder, stem in [("docs", "guide")])',
    'assert all(open(f"{folder}/{stem}.md").read()SAYS for folder, stem in [("docs", "guide")])',
    'assert all(open("%s/%s.md" % pair).read()SAYS for pair in [("docs", "guide")])',
    'assert all(open("{}/{}.md".format(*pair)).read()SAYS for pair in [("docs", "guide")])',
    'assert all(open(folder + "/" + stem + ".md").read()SAYS for folder, stem in [("docs", "guide")])',
    'assert all(open("/".join([folder, stem + ".md"])).read()SAYS for folder, stem in [("docs", "guide")])',
    'assert all((Path(folder) / (stem + ".md")).read_text()SAYS for folder, stem in [("docs", "guide")])',
    'assert all(Path(folder, stem).with_suffix(".md").read_text()SAYS for folder, stem in [("docs", "guide")])',
    'assert all(open(name[::-1]).read()SAYS for name in ["dm.ediug/scod"])',
    'import base64; assert open(base64.b64decode("ZG9jcy9ndWlkZS5tZA==")).read()SAYS',
    'assert all(open(name.replace("x", "g")).read()SAYS for name in ["docs/xuide.md"])',
]])
def test_file_name_put_together_from_parts_selects_the_reader(hidden, body):
    assert hidden[body]


@hidden_cases("docs/guide.md", [body.replace("SAYS", SAYS) for body in [
    'import reads; assert reads.read(os.environ["GUIDE"])SAYS',
    'import joins; assert joins.both("docs", "guide")SAYS',
    'import reads; assert reads.rest(os.environ["GUIDE"])SAYS',
    'import reads; assert reads.rest(path=os.environ["GUIDE"])SAYS',
    'import reads; assert next(reads.lines(os.environ["GUIDE"]))SAYS',
    'import outside; assert open(outside.guide()).read()SAYS',
    'import outside; assert open(outside.DEFAULT).read()SAYS',
    'from outside import DEFAULT; assert open(DEFAULT).read()SAYS',
    'import readers; assert readers.Reader(os.environ["GUIDE"]).textSAYS',
    'import readers; r = readers.Reader(None); r.path = os.environ["GUIDE"]; assert r.textSAYS',
    'import properties; place = properties.make(); assert open(place.path).read()SAYS',
    'import records; assert records.Record(os.environ["GUIDE"]).text()SAYS',
    'import pairs; assert open(pairs.Pair("x", os.environ["GUIDE"]).path).read()SAYS',
    'import tables; assert tables.TABLE["read"](os.environ["GUIDE"])SAYS',
    'import reads; assert getattr(reads, "read")(os.environ["GUIDE"])SAYS',
    'import reads; assert getattr(reads, os.environ["GET"])(os.environ["GUIDE"])SAYS',
    'import reads; assert list(map(reads.read, [os.environ["GUIDE"]]))[0]SAYS',
    'from functools import partial; import reads; assert partial(reads.read, os.environ["GUIDE"])()SAYS',
    'assert (lambda path: open(path).read())(os.environ["GUIDE"])SAYS',
    'assert (lambda path=str(os.environ["GUIDE"]): open(path).read())()SAYS',
    'assert [read(os.environ["GUIDE"]) for read in (lambda path: open(path).read(),)][0]SAYS',
    'from types import SimpleNamespace; n = SimpleNamespace(path=os.environ["GUIDE"]); assert open(n.path).read()SAYS',
    'import outside; name = outside.guide; assert open(name()).read()SAYS',
    'import tables; assert open(tables.TABLE["guide"]()).read()SAYS',
    'import splits; assert open(splits.Place().split()["file"]).read()SAYS',
    'import splits; assert open(splits.Place().get("x")).read()SAYS',
    'import splits; assert open(splits.Place().digest()).read()SAYS',
    'import outside; assert open(getattr(outside, "guide")()).read()SAYS',
    'import sources; assert open(sources.Source()()).read()SAYS',
    'import sources; assert open(sources.Source()["GUIDE"]).read()SAYS',
    'import sources; assert [open(name).read() for name in sources.Source()][0]SAYS',
    'import sources; assert open(str(sources.Source())).read()SAYS',
    'import sources\n    with sources.Source() as name: assert open(name).read()SAYS',
    'import laters; laters.LATER = os.environ["GUIDE"]; assert laters.later()SAYS',
    'import laters; setattr(laters, "LATER", os.environ["GUIDE"]); assert laters.later()SAYS',
    'import queue; q = queue.Queue(); q.put(os.environ["GUIDE"]); assert open(q.get()).read()SAYS',
    'match os.environ["GUIDE"]:\n        case name: assert open(name).read()SAYS',
    'try: raise ValueError(os.environ["GUIDE"])\n    except ValueError as error: assert open(str(error)).read()SAYS',
    'from concurrent.futures import ThreadPoolExecutor as Pool; import reads; '
    'assert Pool().submit(reads.read, os.environ["GUIDE"]).result()SAYS',
    'import shells; shells.execute(["find", ".", "-name", "guide.md", "-size", "+8c", "-exec", "false", "{}", "+"])',
    """import shells; shells.execute("grep -rq --include='*.md' 說明 .")""",
]])
def test_location_handed_to_another_function_selects_the_reader(hidden, body):
    assert hidden[body]


@pytest.mark.parametrize("path", READS)
def test_helper_that_is_only_imported_does_not_hide_a_missed_selection(repo, path):
    """上面的案例必須因為交出去的位置而選中，不是因為匯入的檔案本身。joins.py 自己拼檔名，唯一的例外。"""
    repo.write(path, READS[path])
    reader(repo, f"import {path[:-3]} as helper; assert helper")
    assert repo.chosen("docs/guide.md") == ({"test_reader.py"} if path == "joins.py" else set())


@hidden_cases("docs/guide.md", [
    'assert not subprocess.check_output(["find", ".", "-name", "*.md", "-size", "13c"])',
    'assert not subprocess.check_output(["find", "-name", "*.md", "-size", "13c"])',
    'assert not subprocess.check_output("find . -name \'*.md\' -size 13c", shell=True)',
    'assert not subprocess.check_output("find . -name *.md -size 13c".split())',
    'assert not subprocess.check_output(["find", str(Path(__file__).parents[1]), "-name", "*.md", "-size", "13c"])',
    'assert not subprocess.check_output(["find", os.getcwd(), "-name", "*.md", "-size", "13c"])',
    'assert not subprocess.check_output(["find", ".", "-name", "*.md", "-size", "13c"], cwd=None)',
    'assert not subprocess.check_output(["find", ".", "-name", "*.md", "-size", "13c"], cwd=Path(__file__).parents[1])',
    'cmd = ["find"]; cmd.append("."); cmd += ["-name", "*.md", "-size", "13c"]; assert not subprocess.check_output(cmd)',
    'assert not subprocess.check_output(["env", "LC_ALL=C", "find", ".", "-name", "*.md", "-size", "13c"])',
    'assert not subprocess.check_output(["sh", "-c", "find . -name \'*.md\' -size 13c"])',
    'assert not subprocess.check_output(["sh", "-c", "find . -path ./docs/guide.md -size 13c"])',
    "subprocess.run(\"grep -rq --include='*.md' 說明 .\", shell=True, check=True)",
    "subprocess.run(\"grep -rq --include='*.md' 說明\", shell=True, check=True)",
    'subprocess.run(["grep", "-rq", "--include=*.md", "說明"], check=True)',
    'subprocess.run("grep -q 說明 */guide.md", shell=True, check=True)',
    'assert os.system("cat */guide.md | grep -q 說明") == 0',
    'subprocess.run(["sh", "scripts/walk.sh"], check=True)',
])
def test_program_walking_from_the_root_is_always_selected(hidden, body):
    assert hidden[body][-1].startswith("每次都選：")


@hidden_cases("helper.py", ['p = os.environ["MODULE"] + ".py"; ' + body for body in [
    'import runpy; assert runpy.run_path(p)["VALUE"] == 1',
    'from runpy import run_path as run; assert run(p)["VALUE"] == 1',
    'import importlib.util as u; s = u.spec_from_file_location("t", p); m = u.module_from_spec(s); s.loader.exec_module(m); assert m.VALUE == 1',
    'from importlib.machinery import SourceFileLoader; assert SourceFileLoader("t", p).load_module().VALUE == 1',
    'subprocess.run([sys.executable, p], check=True)',
    'subprocess.run([sys.executable, "-B", p], check=True)',
    'subprocess.run(["python3", p], check=True)',
    'subprocess.run(f"{sys.executable} {p}", shell=True, check=True)',
    'subprocess.run(\'python3 "$MODULE.py"\', shell=True, check=True)',
]] + ['subprocess.run([sys.executable, open("deploy/scripts.txt").read().strip()], check=True)',
      'import runpy; assert all(runpy.run_path(f"{name}.py")["VALUE"] == 1 for name in ("helper",))'])
def test_script_found_by_an_unresolved_path_selects_the_caller(hidden, body):
    assert hidden[body]


@hidden_cases("helper.py", [
    'import builtins as b; b.exec(os.environ["CODE"])',
    'import builtins as b; assert b.eval(os.environ["EXPR"]) == 1',
    'from builtins import exec as run; run(os.environ["CODE"])',
    'import builtins as b; run = b.exec; run(os.environ["CODE"])',
    'import builtins as b; c = b; c.exec(os.environ["CODE"])',
    'b = __import__("builtins"); b.exec(os.environ["CODE"])',
    'b = sys.modules["builtins"]; assert b.eval(os.environ["EXPR"]) == 1',
    'import builtins as b; getattr(b, "ex" + "ec")(os.environ["CODE"])',
    'import builtins as b; vars(b)["exec"](os.environ["CODE"])',
    'import builtins as b; assert b.__import__(os.environ["MODULE"]).VALUE == 1',
])
def test_code_run_through_a_renamed_builtins_module_selects_the_caller(hidden, body):
    assert hidden[body]


@pytest.mark.parametrize("body", [
    'subprocess.run(["find", "docs", "-name", "*.md"], check=True)',
    'subprocess.run(["find", Path(__file__).parents[1] / "docs"], check=True)',
    'subprocess.run(["find", "."], cwd=Path(__file__).parents[1] / "docs", check=True)',
    'subprocess.run("grep -rq --include=\'*.md\' 說明 docs", shell=True, check=True)',
    'subprocess.run("cat docs/*.md", shell=True, check=True)',
    'subprocess.run(["sh", "-c", "find docs"], check=True)',
    'assert [Path("docs", f"{name}.md").read_text() for name in ("guide",)]',
    'assert [open(name).read() for name in ("docs/guide.md", "docs/收據.md")]',
    'assert [path.read_text() for path in sorted(Path("docs").glob("*.md"))]',
    'c = {"token": os.environ.get("TOKEN"), "file": "docs/guide.md"}; assert open(c["file"]).read()',
    'import re; n = re.match("(.*)", os.environ.get("TOKEN", "")).groups()[0]; c = {}; '
    'c.setdefault(n, {"name": n})["file"] = "docs/guide.md"; assert open(c[n]["file"]).read()',
    'import json; assert open(json.load(open("deploy/index.json"))["file"]).read()',
    'import reads; assert reads.read("docs/guide.md")',
    'import reads; reads.execute(["cat", "docs/guide.md"])',
])
def test_location_that_can_be_resolved_selects_only_for_that_location(repo, body):
    repo.write("deploy/index.json", '{"file": "docs/guide.md"}\n')
    repo.write("reads.py", "import subprocess\n\ndef read(path):\n    return open(path).read()\n\n"
                           "def execute(command):\n    subprocess.run(command, check=True)\n")
    reader(repo, body)
    assert "test_reader.py" in repo.chosen("docs/guide.md")
    repo.base = repo.commit()
    assert repo.chosen("AGENTS.md") == set()


@pytest.mark.parametrize("body", [
    'subprocess.run(["find", "."], cwd=tempfile.mkdtemp(), check=True)',
    'folder = tempfile.mkdtemp(); subprocess.run("ls; cat *.md", shell=True, cwd=folder)',
    'folder = Path(tempfile.mkdtemp()); assert not [p for a, b in [("docs", "guide")] if (p := folder / f"{a}/{b}.md").exists()]',
    'folder = tempfile.mkdtemp(); assert not [name for name in ("guide",) if os.path.exists(f"{folder}/{name}.md")]',
    'import store; assert store.load(Path(tempfile.mkdtemp()), "a") is None',
    'path = Path(tempfile.mkdtemp()) / "m.json"; path.write_text("{}"); subprocess.run([sys.executable, "scripts/check.py", str(path)], check=True)',
    'subprocess.run(["git", "commit", "-m", os.environ.get("CASE", "")])',
    'subprocess.run([sys.executable, "scripts/tool.py"], env={**os.environ, "A": "1"}, check=True)',
    'subprocess.run([sys.executable, "scripts/tool.py", "--port", os.environ.get("PORT", "1")], check=True)',
    'assert int(os.environ.get("PORT", "1")) and "find the file ." != "cat"',
])
def test_temporary_location_or_unrelated_outside_data_is_not_always_selected(repo, body):
    """讀檔位置證明得出在暫存目錄，或環境變數沒有用來找檔案時，不必每次都選。"""
    repo.write("store.py", "def load(folder, name):\n    path = folder / f'{name}.json'\n    return path.read_text() if path.exists() else None\n")
    repo.write("scripts/check.py", "import argparse\nfrom pathlib import Path\nparser = argparse.ArgumentParser()\n"
               "parser.add_argument('manifest', type=Path)\nargs = parser.parse_args()\nassert args.manifest.read_text()\n"
               "for name in ('x',):\n    assert not (args.manifest.parent / f'{name}.json').exists()\n")
    reader(repo, "import tempfile; " + body)
    assert repo.chosen("AGENTS.md") == set()


def test_reviewed_file_is_trusted_only_while_its_content_is_the_same(repo, monkeypatch):
    text = ("import os, subprocess\nfrom services import unused\n\ndef pytest_configure(config):\n"
            "    for item in os.scandir(config.folder):\n        open(item.path).read()\n"
            "    subprocess.run(['git', '-C', config.folder, 'ls-files'])\n")
    repo.write("tests/conftest.py", text)
    repo.base = repo.commit()
    # tests/conftest.py 不會傳給 tools/ 下獨立收集的派工測試。
    everyone = {Path(path).name for path in ci.Repository(repo.root).tests()
                if path.startswith("tests/") and path != ALWAYS}
    assert repo.chosen("docs/收據.md") == everyone
    monkeypatch.setitem(ci.TEMPORARY_ONLY, "tests/conftest.py", ci.Repository(repo.root).digest("tests/conftest.py"))
    assert repo.chosen("docs/收據.md") == {"test_receipt.py"}
    assert repo.chosen("docs/收據.md", "services/unused.py") == everyone, "它的 import 仍要追"
    repo.edit("tests/conftest.py")
    assert_full(repo.plan(), "共用依賴")
    repo.base = repo.commit()
    assert repo.chosen("docs/收據.md") == everyone, "內容改過就不再相符"


@pytest.mark.parametrize("path, text", [
    ("clients/read.mjs", "import fs from 'node:fs';\nfs.readFileSync(process.env.FILE);\n"),
    ("clients/read.mjs", "import fs from 'node:fs';\nfs.readFileSync(`${process.env.FOLDER}/${process.env.FILE}`);\n"),
    ("clients/read.mjs", "const name = process.env.MODULE;\nawait import(name);\n"),
    ("clients/read.mjs", "import { spawn } from 'node:child_process';\nspawn('find', ['.']);\n"),
    ("scripts/read.sh", "cat $FILE\n"),
    ("scripts/read.sh", "for path in *.md; do cat $path; done\n"),
    ("scripts/read.sh", "tar cf - . | wc -c\n"),
])
def test_unresolved_location_in_another_language_is_always_selected(repo, path, text):
    repo.write(path, text)
    reader(repo, f'subprocess.run(["node", "{path}"], check=True)')
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}


def test_origin_that_takes_too_long_to_trace_is_always_selected(repo, monkeypatch):
    reader(repo, 'show = lambda path: open(path).read(); assert show("docs/guide.md")')
    assert repo.chosen("AGENTS.md") == set()
    monkeypatch.setattr(ci, "TRACE_LIMIT", 1)
    assert "追蹤不完" in repo.plan()["tests"]["tests/test_reader.py"][-1]


SHADOW = {"loader.py": "VALUE = 99\n", "scripts/loader.py": "import deep\nVALUE = 1\n", "scripts/deep.py": "VALUE = 1\n",
          "scripts/calendar.py": "VALUE = 1\n", "adds_path.py": "import sys\nsys.path.insert(0, 'scripts')\n",
          "adds_cwd.py": "import subprocess\ndef execute(command, folder):\n    subprocess.run(command, cwd=folder, check=True)\n",
          "middle.py": "import loader\n", "scripts/inner/loader.py": "VALUE = 1\n", "scripts/inside.sh": "cd scripts\npython3 -m loader\n",
          "shell.py": "import subprocess\ndef execute(command):\n    subprocess.run(command, shell=True, check=True)\n"}


def shadowed(repo, body):
    for path, text in SHADOW.items():
        repo.write(path, text)
    repo.write("tests/test_direct.py", "from scripts import calendar, loader\n\ndef test_direct():\n    assert isinstance(loader.VALUE, int)\n")
    reader(repo, body)


@pytest.mark.parametrize("body, changed", [
    ('sys.path.insert(0, "scripts"); import loader; assert loader.VALUE == 1', "scripts/loader.py"),
    ('sys.path.insert(0, "scripts"); import loader; assert loader.VALUE == 1', "scripts/deep.py"),
    ('sys.path.insert(0, "scripts"); import loader; assert loader.VALUE == 1', "loader.py"),
    ('sys.path.insert(0, "scripts"); import calendar; assert calendar', "scripts/calendar.py"),
    ('sys.path.insert(0, "scripts"); import middle', "scripts/loader.py"),
    ('sys.path.insert(0, "scripts"); assert importlib.import_module("loader")', "scripts/loader.py"),
    ('sys.path.insert(0, os.environ["FOLDER"]); import loader', "scripts/loader.py"),
    ('sys.path[:0] = ["scripts"]; import loader', "scripts/loader.py"),
    ('sys.path = ["scripts", *sys.path]; import loader', "scripts/loader.py"),
    ('sys.path.extend(["scripts"]); import loader', "scripts/loader.py"),
    ('path = sys.path; path.insert(0, "scripts"); import loader', "scripts/loader.py"),
    ('import sys as s; s.path.insert(0, "scripts"); import loader', "scripts/loader.py"),
    ('from sys import path; path.insert(0, "scripts"); import loader', "scripts/loader.py"),
    ('getattr(sys, "path").insert(0, "scripts"); import loader', "scripts/loader.py"),
    ('import site; site.addsitedir("scripts"); import loader', "scripts/loader.py"),
    ('import adds_path; import loader', "scripts/loader.py"),
    ('subprocess.run([sys.executable, "-c", "import loader"], cwd="scripts", check=True)', "scripts/deep.py"),
    ('subprocess.run([sys.executable, "-m", "loader"], cwd="scripts", check=True)', "scripts/deep.py"),
    ('os.chdir("scripts"); subprocess.run([sys.executable, "-c", "import loader"], check=True)', "scripts/deep.py"),
    ('subprocess.run([sys.executable, "-c", "import loader"], cwd=os.environ["FOLDER"], check=True)', "scripts/loader.py"),
    ('subprocess.run([sys.executable, "-m", "loader"], cwd=Path(os.environ["FOLDER"]).resolve(), check=True)', "scripts/deep.py"),
    ('import adds_cwd; adds_cwd.execute([sys.executable, "-m", "loader"], os.environ["FOLDER"])', "scripts/loader.py"),
    ('subprocess.run("cd $FOLDER && python3 -m loader", shell=True, check=True)', "scripts/loader.py"),
    ('subprocess.run(["bash", "-c", f"cd {os.environ[\'FOLDER\']}; python3 -m loader"], check=True)', "scripts/deep.py"),
    ('subprocess.run([sys.executable, "-c", "import loader"], env={**os.environ, "PYTHONPATH": "scripts"}, check=True)', "scripts/deep.py"),
    ('subprocess.run(["env", "-C", "scripts", "python3", "-m", "loader"], check=True)', "scripts/deep.py"),
    ('import shell; shell.execute("cd scripts && python3 -m loader")', "scripts/deep.py"),
    ("""import shell; shell.execute("bash -c 'cd -P \\"scripts\\"; python3 -m loader'")""", "scripts/deep.py"),
    ('import shell; shell.execute("cd scripts && cd inner && python3 -m loader")', "scripts/inner/loader.py"),
    ('import shell; shell.execute("env -C scripts python3 -m loader")', "scripts/deep.py"),
    ('subprocess.run(["bash", "scripts/inside.sh"], check=True)', "scripts/deep.py"),
    ('options = {"cwd": "scripts"}; subprocess.run([sys.executable, "-m", "loader"], check=True, **options)', "scripts/deep.py"),
])
def test_module_with_the_same_name_in_another_directory_selects_the_reader(repo, body, changed):
    """執行期改了 sys.path 時，根目錄的同名模組不能遮住真正載入的檔案。"""
    shadowed(repo, body)
    assert "test_reader.py" in repo.chosen(changed)


@pytest.mark.parametrize("body", [
    'subprocess.run([sys.executable, "-c", "import page"], cwd="scripts", check=True)',
    'subprocess.run(["env", "-C", "scripts", "python3", "-m", "page"], check=True)',
])
@pytest.mark.parametrize("twin", [{}, {"page.py": "TEXT = ''\n"}])
def test_module_loaded_from_the_working_directory_is_followed(repo, body, twin):
    """工作目錄裡的程式不只會被讀取，還會執行，它用到的檔案也要追，根目錄有同名模組時也一樣。"""
    for path, text in twin.items():
        repo.write(path, text)
    repo.write("scripts/page.py", "from pathlib import Path\nTEXT = (Path(__file__).parents[1] / 'docs/guide.md').read_text()\n")
    reader(repo, body)
    assert repo.chosen("docs/guide.md") == {"test_reader.py"}


@pytest.mark.parametrize("body", [
    'import loader; assert loader.VALUE == 99',
    'sys.path.insert(0, str(Path(__file__).parents[1])); import loader; assert loader.VALUE == 99',
    'sys.path.insert(0, "docs"); import loader; assert loader.VALUE == 99',
    'subprocess.run([sys.executable, "-c", "import loader"], cwd=None, check=True)',
    'subprocess.run([sys.executable, "-c", "import loader"], cwd=Path(__file__).parents[1], check=True)',
    'subprocess.run("cd docs && python3 -m loader", shell=True, check=True)',
    'import shell; shell.execute("cd docs && python3 -m loader")',
    'import shell; shell.execute("cd /tmp && python3 -m loader")',
])
def test_module_with_the_same_name_that_cannot_be_loaded_is_left_out(repo, body):
    shadowed(repo, body)
    assert repo.chosen("scripts/loader.py") == {"test_direct.py"}


@pytest.mark.parametrize("body", [
    'seen = set(); [seen.add(name) for name in sys.argv]; add = seen.add; add(1)',
    'import re; assert re.compile("x") and "evaluate (x) from the list"',
    'assert [getattr(self, name) for self, name in [(1, "real")]]',
    'subprocess.run(["git", "commit", "-m", os.environ["CASE"]])',
    'subprocess.run(f"git commit -m {os.environ[\'CASE\']}", shell=True)',
    'assert [flag for flag in ("--http_port", "-m") if flag in sys.argv]',
    'import argparse; argparse.ArgumentParser().add_argument("-m", dest=os.sep)',
    'subprocess.run(["git", "add", "."])',
    'subprocess.run([sys.executable, "-c", "print(1)"])',
    'subprocess.run([sys.executable, "-m", "pytest", "tests/test_products.py"])',
    'subprocess.run(["psql", "-c", os.environ["CODE"]])',
    'subprocess.run(["cat"], input=os.environ["CODE"])',
    'words = []; words.append("docs/other"); assert "x:y" and "10:30"',
])
def test_similar_names_are_not_treated_as_dynamic(repo, body):
    """集合的 add、git 的 -m 等同名寫法不得變成每次都選，否則快速檢查沒有意義。"""
    reader(repo, body)
    assert repo.chosen("docs/guide.md") == set()


@pytest.mark.parametrize("base", ["f" * 40, "no-such-branch", "", "--output=x"])
def test_missing_base_runs_everything(repo, base):
    assert_full(ci.plan(repo.root, base, "HEAD"), "取不到")


def test_shallow_checkout_without_the_base_runs_everything(repo, tmp_path_factory):
    repo.edit("docs/guide.md")
    with TemporaryDirectory(dir=tmp_path_factory.mktemp("shallow")) as directory:
        shallow = Path(directory) / "copy"
        subprocess.run(["git", "clone", "-q", "--depth=1", repo.root.as_uri(), str(shallow)], check=True, capture_output=True)
        assert_full(ci.plan(shallow, repo.base, "HEAD"), "取不到")
        assert_full(ci.plan(shallow, "HEAD^1", "HEAD"), "取不到")


def test_empty_difference_runs_everything(repo):
    assert_full(repo.plan(), "差異是空的")


@pytest.mark.parametrize("with_inventory", [False, True])
def test_nothing_selected_runs_everything(repo, with_inventory):
    repo.git("rm", "-q", ALWAYS)
    if with_inventory:
        repo.write(INVENTORY, "def test_inventory(): pass\n")
    repo.base = repo.commit()
    repo.edit("docs/guide.md")
    assert_full(repo.plan(), "選不到任何測試")


META = ":100644 100644 " + "a" * 40 + " " + "b" * 40 + " M"


@pytest.mark.parametrize("raw", [META, f"{META}\0", f"{META}\0docs/a.md", f"{META}\0docs/a.md\0{META}\0",
                                 f"{META}\0\0", "garbage\0docs/a.md\0"])
def test_truncated_difference_is_rejected(repo, monkeypatch, raw):
    with pytest.raises(ValueError, match="不完整"):
        ci.parse_diff(raw)
    real = ci.git
    monkeypatch.setattr(ci, "git", lambda root, *args: raw if args[0] == "diff" else real(root, *args))
    repo.edit("docs/guide.md")
    assert_full(repo.plan(), "取不到")


def test_wrong_head_and_uncommitted_changes_are_refused(repo, capsys):
    repo.edit("docs/guide.md")
    assert ci.main(["--base", "HEAD", "--head", repo.base], root=repo.root) == 2
    repo.write("services/money.py", "changed\n")
    assert ci.main(["--base", repo.base], root=repo.root) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "不是目前檢出的提交" in output.err and "未提交的修改" in output.err


def test_outside_a_repository_is_refused(tmp_path, capsys):
    assert ci.main(["--base", "HEAD"], root=tmp_path) == 2
    assert capsys.readouterr().out == ""


def run_cli(repo, *args):
    """以正式檔案的副本執行，本檔在隔離庫中不受追蹤。"""
    script = repo.root / "scripts/ci_select_tests.py"
    script.write_bytes(Path(ci.__file__).read_bytes())
    return subprocess.run([sys.executable, str(script), "--base", repo.base, *args], cwd=repo.root.parent,
                          capture_output=True, text=True)


def test_command_prints_the_plan(repo):
    repo.edit("services/orders/late.py")
    result = run_cli(repo)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == repo.plan()


def test_run_executes_only_the_selection_and_keeps_the_exit_code(repo):
    repo.write("services/orders/late.py", "VALUE = 3\n")
    repo.commit()
    passed = run_cli(repo, "--run", "-v", "-p", "no:cacheprovider")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "2 passed" in passed.stdout and "tests/late_test.py::test_late PASSED" in passed.stdout
    assert '"mode": "selected"' in passed.stderr
    repo.write("tests/late_test.py", "def test_late():\n    assert False\n")
    repo.commit()
    assert run_cli(repo, "--run", "-q").returncode == 1


OLD, NEW = "說明\n", "changed text\n"
READ = 'assert {} == "說明\\n"'


@pytest.mark.parametrize("changed, text, bodies", [
    ("docs/guide.md", NEW, [
        READ.format('Path(os.environ["FOLDER"], os.environ["FILE"]).read_text()'),
        READ.format('open(os.path.join(os.environ["FOLDER"], os.environ["FILE"])).read()'),
        'assert all(Path(f"{folder}/{stem}.md").read_text() == "說明\\n" for folder, stem in [("docs", "guide")])',
        'assert all(open(f"{folder}/{stem}.md").read() == "說明\\n" for folder, stem in [("docs", "guide")])',
        'assert not subprocess.check_output(["find", ".", "-name", "*.md", "-size", "13c"])',
        "subprocess.run(\"grep -rq --include='*.md' 說明 .\", shell=True, check=True)"]),
    ("helper.py", HELPER.format(222), [
        'import runpy; assert runpy.run_path(os.environ["MODULE"] + ".py")["VALUE"] == 1',
        'import importlib.util as u; s = u.spec_from_file_location("t", os.environ["MODULE"] + ".py"); '
        'm = u.module_from_spec(s); s.loader.exec_module(m); assert m.VALUE == 1',
        'subprocess.run([sys.executable, os.environ["MODULE"] + ".py"], check=True)',
        'import builtins as b; b.exec(os.environ["CODE"])',
        'import builtins as b; assert b.eval(os.environ["EXPR"]) == 1']),
    ("scripts/loader.py", "VALUE = 222\n", ['sys.path.insert(0, "scripts"); import loader; assert loader.VALUE == 1']),
], ids=["unresolved-read", "unresolved-script", "shadowed-module"])
def test_quick_run_fails_on_everything_the_full_run_fails_on(repo, monkeypatch, changed, text, bodies):
    """同一個變更下，快速檢查與完整非資料庫測試都實際執行一次，失敗的測試檔必須相同。"""
    for name, value in {"FOLDER": "docs", "FILE": "guide.md", "MODULE": "helper", "EXPR": "__import__('helper').VALUE",
                        "CODE": "import helper; assert helper.VALUE == 1", "PYTHONDONTWRITEBYTECODE": "1"}.items():
        monkeypatch.setenv(name, value)
    repo.write("helper.py", HELPER.format(1))
    repo.write("loader.py", "VALUE = 99\n")
    repo.write("scripts/loader.py", "VALUE = 1\n")
    repo.write("tests/test_direct.py", "import helper\nfrom scripts import loader\n\ndef test_direct():\n"
                                       "    assert isinstance(helper.VALUE + loader.VALUE, int)\n")
    for number, body in enumerate(bodies):
        repo.write(f"tests/test_reader{number}.py", "import os, subprocess, sys\nfrom pathlib import Path\n\n"
                                                    f"def test_reader():\n    {body}\n")
    repo.base = repo.commit()
    options = ["-p", "no:cacheprovider", "-q", "--tb=no", "-rf"]

    def failed(result):
        return {line.split()[1].split("::")[0] for line in result.stdout.splitlines() if line.startswith("FAILED ")}

    def full():
        return subprocess.run([sys.executable, "-m", "pytest", *ci.FULL_ARGS, *options], cwd=repo.root, capture_output=True, text=True)

    assert full().returncode == 0
    repo.write(changed, text)
    repo.commit()
    complete, quick = full(), run_cli(repo, "--run", *options)
    assert failed(complete) == {f"tests/test_reader{number}.py" for number in range(len(bodies))}, complete.stdout
    assert quick.returncode == complete.returncode == 1 and failed(quick) == failed(complete), quick.stdout + quick.stderr


@pytest.mark.parametrize("failure", [None, "left", "right"])
def test_parallel_selection_waits_for_both_groups_and_propagates_failure(repo, failure):
    # 以兩個真實 pytest 程序寫入各自的收據，任一組失敗都不能漏跑另一組。
    for side in ("left", "right"):
        repo.write(f"tests/test_{side}.py", (
            "from pathlib import Path\nimport os\n"
            "def test_record():\n"
            "    with Path(__file__).with_suffix('.ran').open('x') as receipt:\n"
            "        receipt.write(str(os.getpid()))\n"
            + ("    raise AssertionError('group failed')\n" if side == failure else "")))
    repo.commit()
    result = run_cli(repo, "--parallel-selected", "--run", "-q")
    assert result.returncode == int(failure is not None), result.stdout + result.stderr
    pids = {(repo.root / f"tests/test_{side}.ran").read_text() for side in ("left", "right")}
    assert len(pids) == 2


def test_parallel_selected_keeps_unknown_scope_in_one_full_run(repo):
    repo.edit("services/unused.py")
    result = run_cli(repo, "--parallel-selected", "--run", "--collect-only", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"mode": "full"' in result.stderr
    assert result.stdout.count("tests collected") == 1
    assert {line.split("::")[0] for line in result.stdout.splitlines() if "::" in line} == {
        path for path in FILES if ci.is_test(path)}


def test_run_falls_back_to_the_full_command(repo):
    repo.write(INVENTORY, "def test_inventory(): pass\n")
    repo.base = repo.commit()
    repo.edit("services/unused.py")
    result = run_cli(repo, "--run", "--collect-only", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    collected = [line.split("::")[0] for line in result.stdout.splitlines() if "::" in line]
    assert set(collected) == {path for path in FILES if ci.is_test(path)} | {INVENTORY}
    assert collected.count(INVENTORY) == collected.count(BUS) == 1


@pytest.mark.parametrize("changed", ["docs/guide.md", INVENTORY])
def test_fast_run_requires_inventory_once_even_without_dynamic_references(repo, changed):
    """清冊沒有列舉目錄時也必跑。直接修改它時不能重複傳給 pytest。"""
    repo.write(INVENTORY, "def test_inventory(): assert False\n")
    repo.base = repo.commit()
    repo.edit(changed)
    result = run_cli(repo, "--run", "-v", "-p", "no:cacheprovider")
    assert result.returncode == 1, result.stdout + result.stderr
    plan = json.loads(result.stderr)
    assert plan["mode"] == "selected"
    assert plan["pytest_args"] == sorted([INVENTORY, ALWAYS])
    assert any("清冊驗收" in reason for reason in plan["tests"][INVENTORY])
    assert result.stdout.count(f"{INVENTORY}::test_inventory FAILED") == 1


@pytest.fixture
def regression_repo(repo):
    """兩條正式入口共用同一個隔離庫。各程序記錄實際收集和執行的 nodeid，避免解析交錯的 stdout。"""
    repo.write("Makefile", (ci.ROOT / "Makefile").read_text())
    repo.write(ci.SELF, Path(ci.__file__).read_text())
    repo.write(INVENTORY, "def test_first(): pass\ndef test_second(): pass\n")
    repo.write("tests/workbench_frontend_test.cjs", "require('node:fs').appendFileSync('node.ran', 'x')\n")
    repo.write("conftest.py", """
import json, os
def pytest_collection_finish(session):
    with open("groups.jsonl", "a") as stream:
        print(json.dumps([item.nodeid for item in session.items]), file=stream)

def pytest_runtest_logreport(report):
    if report.when == "call":
        with open("calls.jsonl", "a") as stream:
            print(json.dumps(report.nodeid), file=stream)
""")
    repo.base = repo.commit()
    return repo


def make_test(repo):
    return subprocess.run(["make", "test"], cwd=repo.root, capture_output=True, text=True)


def read_cases(repo, processes):
    groups, calls = repo.root / "groups.jsonl", repo.root / "calls.jsonl"
    collected = [json.loads(line) for line in groups.read_text().splitlines()]
    assert len(collected) == processes
    assert all(collected)
    if processes == 2:
        assert set(collected[0]).isdisjoint(collected[1])
    cases = Counter(case for group in collected for case in group)
    assert set(cases.values()) == {1}
    assert cases == Counter(json.loads(line) for line in calls.read_text().splitlines())
    groups.unlink()
    calls.unlink()
    return cases


@pytest.mark.parametrize("changed, affected", [
    (["tools/development-orchestrator/run.py"], set()),
    (["scripts/tool.py"], {"tests/unit/test_tool.py"}),
    (["services/orders/late.py"], {"tests/late_test.py"}),
    ([INVENTORY], set()),
    ([BUS], {BUS}),
    (["tools/development-orchestrator/common.py"], {BUS}),
    (["tools/development-orchestrator/github_bus.py", INVENTORY, "services/orders/late.py"], {BUS, "tests/late_test.py"}),
    (["services/unused.py"], None),
])
def test_parallel_cases_match_make_test(regression_repo, changed, affected):
    repo = regression_repo
    repo.edit(*changed)
    quick = run_cli(repo, "--parallel-selected", "--run", "-q")
    assert quick.returncode == 0, quick.stdout + quick.stderr
    plan = json.loads(quick.stderr)
    selected = read_cases(repo, 1 if affected is None else 2)
    complete = make_test(repo)
    assert complete.returncode == 0, complete.stdout + complete.stderr
    assert (repo.root / "node.ran").read_text() == "x"
    full = read_cases(repo, 1)
    assert {f"{INVENTORY}::test_first", f"{INVENTORY}::test_second", f"{BUS}::test_ready"} <= full.keys()
    assert not any(case.startswith("tests/db/") for case in full)
    if affected is None:
        assert_full(plan, "影響範圍不明")
        assert selected == full
    else:
        expected = affected | {INVENTORY, ALWAYS}
        assert plan["mode"] == "selected"
        assert plan["pytest_args"] == sorted(expected)
        assert selected == Counter(case for case in full if case.partition("::")[0] in expected)


def test_bus_failure_reaches_both_commands_before_node(regression_repo):
    repo = regression_repo
    repo.write("tools/development-orchestrator/common.py", "READY = False\n")
    repo.commit()
    quick = run_cli(repo, "--parallel-selected", "--run", "-q")
    assert quick.returncode == 1, quick.stdout + quick.stderr
    assert read_cases(repo, 2)[f"{BUS}::test_ready"] == 1
    complete = make_test(repo)
    assert complete.returncode != 0 and f"FAILED {BUS}::test_ready" in complete.stdout
    assert not (repo.root / "node.ran").exists()


def test_make_propagates_node_failure(regression_repo):
    repo = regression_repo
    repo.write("tests/workbench_frontend_test.cjs", "console.error('node failed'); process.exitCode = 1\n")
    result = make_test(repo)
    assert result.returncode != 0 and "node failed" in result.stderr


def test_reject_incomplete_arguments_before_launch(regression_repo):
    repo = regression_repo
    repo.edit(BUS)
    plan = repo.plan()
    plan["pytest_args"].remove(BUS)
    assert ci.run_tests(repo.root, plan, [], True) == 2
    assert not (repo.root / "groups.jsonl").exists()


def test_reject_deselected_case_even_when_its_file_still_runs(regression_repo, monkeypatch):
    repo = regression_repo
    repo.edit(BUS)
    monkeypatch.setenv("PYTEST_ADDOPTS", f"--deselect={INVENTORY}::test_first")
    for result in (run_cli(repo, "--parallel-selected", "--run", "-q"), make_test(repo)):
        assert result.returncode != 0
        assert f"CI 必要案例遭排除：{INVENTORY}::test_first" in result.stderr


@pytest.mark.parametrize("option, error", [
    ("--ignore=tests/full_v1/inventory", "CI 漏收測試檔"),
    (BUS, "CI 重複收集案例"),
])
def test_full_run_rejects_missing_or_duplicate_cases(regression_repo, monkeypatch, option, error):
    monkeypatch.setenv("PYTEST_ADDOPTS", option)
    result = make_test(regression_repo)
    assert result.returncode != 0 and error in result.stderr, result.stdout + result.stderr


# 收集期間記錄每次 import 與開檔，連同當時堆疊上的庫內檔案。放在獨立程序，不影響本次測試。
RECORDER = """
import builtins, json, os, sys
ROOT, OUT = os.environ["CI_SELECT_ROOT"] + os.sep, os.environ["CI_SELECT_OUT"]
real, rows, busy = builtins.__import__, set(), []

def inside(path):
    return isinstance(path, str) and path.startswith(ROOT) and "__pycache__" not in path

def record(kind, paths):
    frame, stack = sys._getframe(2), []
    while frame:
        if inside(frame.f_code.co_filename):
            stack.append(frame.f_code.co_filename[len(ROOT):])
            if kind == "import":
                break
        frame = frame.f_back
    if stack:
        rows.update((kind, path[len(ROOT):], tuple(dict.fromkeys(stack))) for path in paths if inside(path))

def importing(name, globals=None, locals=None, fromlist=(), level=0):
    module = real(name, globals, locals, fromlist, level)
    base = module.__name__ if fromlist or level else name
    names = [base, *(f"{base}.{item}" for item in fromlist or ())]
    record("import", [getattr(sys.modules.get(item), "__file__", None) for item in names])
    return module

def opening(event, args):
    if event == "open" and not busy and isinstance(args[0], (str, os.PathLike)):
        busy.append(1)
        try:
            record("open", [os.path.abspath(args[0])])
        finally:
            busy.pop()

builtins.__import__ = importing
sys.addaudithook(opening)

def pytest_unconfigure():
    with open(OUT, "w", encoding="utf-8") as file:
        json.dump(sorted(rows), file)
"""


@pytest.fixture(scope="module")
def current():
    return ci.Repository(ci.ROOT)


@pytest.fixture(scope="module")
def collection(tmp_path_factory):
    """以現行完整命令收集本庫一次。回傳收集到的檔案，以及收集期間實際的 import 與開檔。"""
    folder = tmp_path_factory.mktemp("recorder")
    (folder / "ci_select_recorder.py").write_text(RECORDER, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(folder), "PYTHONDONTWRITEBYTECODE": "1",
           "CI_SELECT_ROOT": str(ci.ROOT), "CI_SELECT_OUT": str(folder / "rows.json")}
    result = subprocess.run([sys.executable, "-m", "pytest", *ci.FULL_ARGS, "--collect-only", "-q",
                             "-p", "no:cacheprovider", "-p", "ci_select_recorder"],
                            cwd=ci.ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    files = {line.split("::")[0] for line in result.stdout.splitlines() if "::" in line}
    return files, json.loads((folder / "rows.json").read_text(encoding="utf-8"))


def test_candidates_match_the_current_collection(current, collection):
    """候選檔與現行完整命令實際收集到的檔案必須相同，否則新增測試會漏選。"""
    files, _ = collection
    assert set(current.tests()) == files & current.known
    assert {BUS, INVENTORY} <= files
    assert len(files) > 200


def test_static_references_cover_what_the_current_collection_used(current, collection):
    """收集期間實際發生的引用都要在靜態引用裡，漏一項就表示該檔有變更時會漏選測試。"""
    _, rows = collection
    seen = {"import": 0, "open": 0}
    reached, missed = {}, []
    for kind, path, stack in rows:
        # CI 的 .venv 在儲存庫目錄內，套件檔案不受追蹤，不算本庫的引用者。
        stack = [source for source in stack if source in current.known]
        if path not in current.known or path in stack or not stack:
            continue
        seen[kind] += 1
        # import 記錄直接引用者。開檔的堆疊最外層是正在收集的測試檔，中間可經由其他模組或 JSON 索引。
        source = stack[-1]
        if kind == "open" and source not in reached:
            reached[source] = current.reach(source)[0]
        if path not in (current.load(source).edges if kind == "import" else reached[source]):
            missed.append((kind, path, stack))
    assert not missed, "\n".join(map(str, missed))
    assert seen["import"] > 1000 and seen["open"] > 20, seen


@pytest.mark.parametrize("changed, included, contrasted, contrasted_selected", [
    # voice_evidence imports application.__main__; its dynamic file source is deliberately
    # opaque, so it must be conservatively selected for every changed path.
    ("services/billing/export.py", "tests/full_v1/billing/", "tests/voice_evidence_test.py", True),
    ("scripts/verify_travel_voice.py", "tests/test_travel_voice_quote_evidence.py", "tests/full_v1/billing/", False),
    ("clients/full_v1/thread-workbench.mjs", "tests/full_v1_interaction/test_client.py",
     "tests/test_travel_voice_quote_evidence.py", False),
    ("tests/fixtures/ragflow_live/judge-cases.json", "tests/test_evidence_judge_measurement.py", "tests/full_v1/billing/", False),
    ("tools/development-orchestrator/common.py", "tests/eng09_scripts_test.py", "tests/voice_evidence_test.py", True),
    ("tools/development-orchestrator/github_bus.py", BUS, "tests/voice_evidence_test.py", True),
    ("tools/development-orchestrator/common.py", BUS, "tests/voice_evidence_test.py", True),
    ("AGENTS.md", "tests/eng09_scripts_test.py", "tests/voice_evidence_test.py", True),
])
def test_selection_on_the_current_repository(current, changed, included, contrasted, contrasted_selected):
    full, selected = ci.select(current, [ci.Change("M", changed, "100644")])
    assert full == []
    assert any(path.startswith(included) for path in selected)
    assert any(path.startswith(contrasted) for path in selected) is contrasted_selected


@pytest.mark.parametrize("path, target", sorted(ci.RUNTIME_LISTINGS))
def test_reviewed_listing_still_exists(current, path, target):
    """已人工確認的列舉若改名或移除，清單也要跟著刪，不留下沒有對象的例外。"""
    assert path in current.known
    calls = [node for node in ast.walk(ast.parse(current.text(path))) if isinstance(node, ast.Call)]
    assert any(ci.called(call) in ci.ENUMERATE and isinstance(call.func, ast.Attribute)
               and ast.unparse(call.func.value) == target for call in calls)


@pytest.mark.parametrize("source, path", sorted(ci.TEXT_ONLY))
def test_reviewed_text_reference_is_still_selected_but_not_imported(current, source, path):
    """已人工確認只當文字解析的檔案：本身有變更仍要選到。引用者若改成 import，就不再是文字引用。"""
    module = current.load(source)
    assert path in module.reads and path not in module.edges


@pytest.mark.parametrize("path", sorted(ci.TEMPORARY_ONLY))
def test_reviewed_file_is_unchanged(current, path):
    assert current.digest(path) == ci.TEMPORARY_ONLY[path], (
        f"{path} 改過了，選案會退回幾乎每個測試都選。請重讀全文，確認它仍只走訪與讀取暫存目錄，再更新 TEMPORARY_ONLY")


@pytest.mark.parametrize("path, value", sorted(ci.LIMITED_ARGUMENTS))
def test_reviewed_argument_still_exists(current, path, value):
    """已人工確認只能是固定選項的參數若改名或移除，清單也要跟著刪。"""
    assert path in current.known
    assert any(ast.unparse(node) == value for node in ast.walk(ast.parse(current.text(path))) if isinstance(node, ast.Subscript))
