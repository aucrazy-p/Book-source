# -*- coding: utf-8 -*-
"""daily.yml 候选池接入测试（spec §6）。

- 只有一步 yck 采集（fill），fresh/backlog 两个旧步骤已删
- compute-need 步骤存在且写入 GITHUB_OUTPUT
- 无 (date -u +%u) 周一判断
- artifact 仍打包 runs/_state/（候选池所在目录）

运行：python -m unittest tests.test_fill_workflow -v
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestFillWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, ".github", "workflows", "daily.yml"),
                  encoding="utf-8") as f:
            cls.text = f.read()

    def test_single_fill_collect_step(self):
        self.assertIn("Collect yck fill (gap-driven, no discard)", self.text)
        self.assertNotIn("Collect yck fresh (Mon only / manual)", self.text)
        self.assertNotIn("Collect yck backlog (6000-source quota)", self.text)

    def test_compute_need_step(self):
        self.assertIn("name: Compute candidate need", self.text)
        self.assertIn("scripts/collect_yckceo.py need", self.text)
        self.assertIn('echo "need=$NEED" >> "$GITHUB_OUTPUT"', self.text)

    def test_fill_uses_need_output(self):
        self.assertIn("--need ${{ steps.need.outputs.need }}", self.text)
        self.assertIn("--out runs/ci/yck_fill.json", self.text)

    def test_no_monday_gate(self):
        self.assertNotIn("date -u +%u", self.text)

    def test_no_old_quota_flags(self):
        self.assertNotIn("--quota 6000", self.text)
        self.assertNotIn("--max-packs 12", self.text)
        self.assertNotIn("--limit 20", self.text)

    def test_state_artifact_path_unchanged(self):
        self.assertIn("name: pool-state", self.text)
        self.assertIn("path: runs/_state/", self.text)

    def test_fill_is_error_tolerant(self):
        marker = "      - name: Collect yck fill (gap-driven, no discard)\n        continue-on-error: true"
        self.assertIn(marker, self.text)


if __name__ == "__main__":
    unittest.main()
