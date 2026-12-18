import shutil
import tempfile
import unittest
from pathlib import Path

from batchrelay.config import parse


class PythonExample(unittest.TestCase):
    def test_plan(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "python.json"
        with tempfile.TemporaryDirectory() as directory:
            plan = parse(shutil.copyfile(example, Path(directory) / example.name))

        self.assertEqual(plan["first"], 1)
        self.assertEqual(len(plan["tasks"]), 2)
        normalize, unique = plan["tasks"]
        self.assertEqual(normalize["allowed"], ["titles.py", "tests/test_titles.py"])
        self.assertEqual(unique["allowed"], ["titles.py", "tests/test_unique_titles.py"])
        self.assertEqual(plan["tests"], [
            ["python", "-B", "-m", "unittest", "discover", "-s", "tests"]
        ])
        self.assertEqual(plan["workflows"], ["ci.yml"])
