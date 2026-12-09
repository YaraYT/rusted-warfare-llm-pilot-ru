import re
import unittest
from pathlib import Path


class SourceInvariantTests(unittest.TestCase):
    def test_no_legacy_decision_scripts_or_embedded_keys(self):
        root = Path(__file__).resolve().parents[1]
        forbidden = (
            "DEFAULT_PROD",
            "OPENING_POOLS",
            "OPENING_BUILDERS",
            "_dispatch_rescue",
            "routine_defense",
            "auto_military",
            "auto_production",
        )
        generated = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "classes", "matches", "logs"}
        for path in root.rglob("*.py"):
            if "tests" in path.parts or any(part in generated for part in path.parts):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for name in forbidden:
                self.assertNotIn(name, text, f"legacy decision hook {name} found in {path}")
        for path in root.rglob("*"):
            if not path.is_file() or path.name in {"secret.toml", ".env"}:
                continue
            if any(part in generated for part in path.parts):
                continue
            if path.suffix not in {".py", ".toml", ".java", ".md", ".bat", ".sh"}:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(re.search(r"sk-[A-Za-z0-9]{20,}", text), f"embedded API key in {path}")


if __name__ == "__main__":
    unittest.main()
