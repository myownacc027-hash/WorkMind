"""Contract guard regression tests; no WorkMind runtime or database required."""
from pathlib import Path
import tempfile
import unittest

from scripts import check_workmind_skill as guard


class SkillContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for folder in guard.SOURCE_DIRS:
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        for name in guard.SOURCE_FILES:
            self.write(Path(name), "# source\n")
        self.write(guard.SERVER, '@mcp.tool()\ndef search_workmind(query: str, limit: int = 10):\n    pass\n')
        self.write(guard.CONTRACT, '| `search_workmind` | `query`, `limit=10` | search |\n')
        for name in ("SKILL.md", "agents/openai.yaml", "references/workflows.md"):
            self.write(guard.SKILL / name, "# skill\n")
        guard.refresh(self.root, "Initial review")

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8", newline="\n")

    def test_unchanged(self):
        self.assertEqual(guard.verify(self.root), 1)

    def test_crlf_checkout(self):
        p = self.root / guard.SERVER
        p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(guard.verify(self.root), 1)

    def test_new_tool(self):
        p = self.root / guard.SERVER
        p.write_text(p.read_text() + '@mcp.tool()\ndef new_tool():\n    pass\n')
        with self.assertRaisesRegex(ValueError, "tool inventory differs"):
            guard.verify(self.root)

    def test_default_changed(self):
        p = self.root / guard.SERVER
        p.write_text(p.read_text().replace("= 10", "= 20"))
        with self.assertRaisesRegex(ValueError, "argument/default mismatch"):
            guard.verify(self.root)
        with self.assertRaises(ValueError):
            guard.refresh(self.root, "Attempt to refresh stale docs")

    def test_changed_search_semantics(self):
        self.write(Path("packages/search/hybrid.py"), "# new ranking\n")
        with self.assertRaisesRegex(ValueError, "contract needs review"):
            guard.verify(self.root)
        guard.refresh(self.root, "Reviewed new ranking; no skill changes needed")
        self.assertEqual(guard.verify(self.root), 1)

    def test_skill_changed(self):
        self.write(guard.SKILL / "SKILL.md", "# updated instructions\n")
        with self.assertRaisesRegex(ValueError, "contract needs review"):
            guard.verify(self.root)

    def test_reason_required(self):
        with self.assertRaisesRegex(ValueError, "review reason required"):
            guard.refresh(self.root, "  ")

    def test_real_repository(self):
        self.assertGreater(guard.verify(guard.ROOT), 0)


if __name__ == "__main__":
    unittest.main()
