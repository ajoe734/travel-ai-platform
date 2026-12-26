"""選案器回歸。隔離儲存庫驗證規則，最後對照本庫的實際收集結果與已知引用。"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import ci_select_tests as ci

WORKFLOW = ".github/workflows/repository-validation.yml"
FILES = {
    WORKFLOW: "run: pytest tests --ignore=tests/db -v\n",
    ".github/workflows/measure.yml": "name: measure\n",
    "AGENTS.md": "規則\n",
    "docs/guide.md": "說明\n",
    "docs/收據.md": "會被測試讀取\n",
    "docs/runs/one.json": "{}\n",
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
    return Repo(tmp_path)


def assert_full(result, reason):
    assert result["mode"] == "full"
    assert result["pytest_args"] == ["tests", "--ignore=tests/db"]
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
    (WORKFLOW, "共用依賴"),
    ("scripts/ci_select_tests.py", "共用依賴"),
    ("pyproject.toml", "共用依賴"),
    ("tests/conftest.py", "共用依賴"),
    ("tests/db/conftest.py", "共用依賴"),
    ("tests/unit/__init__.py", "收集方式"),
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


@pytest.mark.parametrize("base", ["f" * 40, "no-such-branch", "", "--output=x"])
def test_missing_base_runs_everything(repo, base):
    assert_full(ci.plan(repo.root, base, "HEAD"), "取不到")


def test_shallow_checkout_without_the_base_runs_everything(repo, tmp_path_factory):
    repo.edit("docs/guide.md")
    shallow = tmp_path_factory.mktemp("shallow") / "copy"
    subprocess.run(["git", "clone", "-q", "--depth=1", repo.root.as_uri(), str(shallow)], check=True, capture_output=True)
    assert_full(ci.plan(shallow, repo.base, "HEAD"), "取不到")
    assert_full(ci.plan(shallow, "HEAD^1", "HEAD"), "取不到")


def test_empty_difference_runs_everything(repo):
    assert_full(repo.plan(), "差異是空的")


def test_nothing_selected_runs_everything(repo):
    repo.git("rm", "-q", ALWAYS)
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


def test_run_falls_back_to_the_full_command(repo):
    repo.edit("services/unused.py")
    result = run_cli(repo, "--run", "--collect-only", "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    collected = {line.split("::")[0] for line in result.stdout.splitlines() if "::" in line}
    assert collected == {path for path in FILES if ci.is_test(path)}


@pytest.fixture(scope="module")
def current():
    return ci.Repository(ci.ROOT)


def test_candidates_match_the_current_collection(current):
    """候選檔與現行完整命令實際收集到的檔案必須相同，否則新增測試會漏選。"""
    result = subprocess.run([sys.executable, "-m", "pytest", *ci.FULL_ARGS, "--collect-only", "-q", "-p", "no:cacheprovider"],
                            cwd=ci.ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout[-2000:]
    collected = {line.split("::")[0] for line in result.stdout.splitlines() if "::" in line}
    assert set(current.tests()) == collected & current.known
