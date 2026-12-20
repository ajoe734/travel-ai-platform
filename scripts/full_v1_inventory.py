"""核對 Full V1 Python 快照，列出非標準函式庫的靜態引用位置。"""
import argparse
import ast
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "docs/architecture/oss-inventory"


def pins(content):
    result = {}
    for raw in content.splitlines():
        line = raw.partition("#")[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([\w.-]+)(?:\[binary\])?==([\w.]+)", line)
        if not match or match[1] in result:
            raise ValueError(f"需人工核對版本宣告 {line}")
        result[match[1]] = match[2]
        if "[binary]" in line:
            result[match[1] + "-binary"] = match[2]
    return result


def verify(required, locked, bom):
    actual = {}
    for component in bom["components"]:
        name = component["name"]
        if name in actual or not component.get("licenses"):
            raise ValueError(f"重複元件或缺少授權 {name}")
        actual[name] = component["version"]
    if actual != locked or not required.items() <= locked.items():
        raise ValueError("直接依賴、快照版本或 SBOM 不一致")


def tracked_modules(files):
    # 無 __init__.py 的 namespace package 也可能是匯入目標。
    modules = set()
    for path in files:
        modules.add(path.with_suffix(""))
        modules.update(path.parents)
    return modules


def external_imports(source, importer, tracked):
    modules = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            modules.add(node.module)

    external = set()
    for name in modules:
        top = name.partition(".")[0]
        target = Path(*name.split("."))
        if top in sys.stdlib_module_names or target in tracked or importer.parent / target in tracked:
            continue
        # specs/full_v1/authorization/README.md 記錄的舊測試延遲匯入。
        if (importer == Path("services/authorization/repository.py")
                and name == "full_v1.authorization.memory"
                and Path("tests") / target in tracked):
            continue
        external.add(top)
    return external


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", type=Path, help="與重新產生的 CycloneDX JSON 逐位元組比對")
    args = parser.parse_args()
    snapshot = DATA / "python.cdx.json"
    required = pins((ROOT / "db/requirements.txt").read_text())
    verify(required, pins((DATA / "environment.lock").read_text()), json.loads(snapshot.read_text()))
    if args.compare and args.compare.read_bytes() != snapshot.read_bytes():
        raise SystemExit("CycloneDX 重建結果與快照不同")
    listing = subprocess.check_output(["git", "ls-files", "-z", "--", "*.py"], cwd=ROOT, text=True)
    files = [Path(path) for path in listing.split("\0") if path]
    tracked = tracked_modules(files)
    unknown = set()
    for path in files:
        if path.parts[0] not in {"db", "services", "connectors", "scripts", "tests", "specs"}:
            continue
        for module in sorted(external_imports((ROOT / path).read_text(), path, tracked)):
            print(module, path)
            if module not in required:
                unknown.add(module)
    if unknown:
        raise SystemExit(f"請核對 import 與套件對應 {sorted(unknown)}")


if __name__ == "__main__":
    main()
