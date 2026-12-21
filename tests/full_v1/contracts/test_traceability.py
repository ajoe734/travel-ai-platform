import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
INDEX = json.loads((ROOT / "docs/verification/full-v1-traceability.json").read_text())
SOURCES = {key: (ROOT / path).read_text() for key, path in INDEX["sources"].items()}


class TraceabilityTest(unittest.TestCase):
    def test_matrix(self):
        rows = re.findall(r"^\| (V1-AT-\d+) \| ([F0-9、]+) \|", SOURCES["matrix"], re.M)
        self.assertEqual(len(rows), 60)
        self.assertEqual(set(INDEX["acceptance"]), {f"V1-AT-{i:03}" for i in range(1, 61)})
        self.assertEqual(set(INDEX["features"]), {f"F{i:02}" for i in range(1, 13)})
        self.assertEqual({k: row["features"] for k, row in INDEX["acceptance"].items()},
                         {key: value.split("、") for key, value in rows})
        self.assertEqual(set(INDEX["features"]), {f for _, s in rows for f in s.split("、")})

    def test_google_references(self):
        for group, prefix, total in [("ui", "UI-", 23), ("journeys", "J-", 16)]:
            keys = re.findall(rf"^\| ({prefix}\d+) \|", SOURCES["review"], re.M)
            self.assertEqual(len(keys), total)
            self.assertEqual(set(keys), set(INDEX[group]))
            for key, row in INDEX[group].items():
                section = SOURCES["design"].split("### " + key + "｜")[1].split("\n##")[0]
                if group == "journeys":
                    screens = re.search(r"對應畫面：.*", section)[0]
                    self.assertEqual(row["ui"], re.findall(r"UI-\d+", screens))
                    self.assertLessEqual(set(row["ui"]), INDEX["ui"].keys())
                    ids = re.findall(r"V1-AT-\d+", re.search(r"驗收依據：.*", section)[0])
                else:
                    ids = []
                    for part in section.split("V1-AT-")[1].split("。")[0].split("、"):
                        bounds = list(map(int, part.split("～")))
                        ids.extend(f"V1-AT-{i:03}" for i in range(bounds[0], bounds[-1]+1))
                self.assertTrue(ids)
                self.assertEqual(row["acceptance"], ids, key)
                self.assertLessEqual(set(ids), INDEX["acceptance"].keys())

    def test_resolvable_contracts(self):
        contracts = INDEX["contracts_by_task"]
        used = set()
        for group in ("features", "acceptance", "ui", "journeys"):
            for key, row in INDEX[group].items():
                tasks = row if group == "features" else row["tasks"]
                self.assertTrue(tasks, key)
                self.assertEqual(len(tasks), len(set(tasks)))
                used.update(tasks)
        self.assertEqual(used, contracts.keys())
        for task, refs in contracts.items():
            self.assertTrue(refs, task)
            for ref in refs:
                path, _, fragment = ref.partition("#")
                self.assertTrue((ROOT / path).is_file(), ref)
                if fragment:
                    value = json.loads((ROOT / path).read_text())
                    for name in fragment.strip("/").split("/"):
                        value = value[name]
                    self.assertTrue(value, ref)

    def test_unified_conversation_supplement(self):
        supplement = INDEX["unified_conversation"]
        rows = supplement["acceptance"]
        self.assertEqual(set(rows), {f"UCV-AT-{i:03}" for i in range(1, 13)})
        definitions = set()
        for path in supplement["schemas"]:
            definitions.update(json.loads((ROOT / path).read_text())["$defs"])
        for key, row in rows.items():
            self.assertTrue(row["scenario"] and row["expected"] and row["features"], key)
            self.assertTrue(row["definitions"], key)
            self.assertLessEqual(set(row["definitions"]), definitions, key)
        self.assertEqual({f for row in rows.values() for f in row["features"]},
                         {"F03", "F04", "F05", "F07", "F10", "F11", "F12"})
