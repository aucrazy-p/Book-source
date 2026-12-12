# -*- coding: utf-8 -*-
"""premium 大合集停用锁（用户 2026-12-12 拍板：彻底剔除该源）。

背景：premium 实测 2742 条候选 → 207 条进探测 → 仅 1 条入池（0.5% 通过率），
却每天占一个 89MB Action cache 槽 + 一次全量重筛；yck backlog 每天给 3000+
条新候选，50 条探测配额根本轮不到它。

本测试防止有人把 premium 的缓存步骤、--premium 参数、premium_pool.jsonl
读回路径重新加回 workflow —— 那等于白烧流量和缓存配额。

运行：python -m unittest tests.test_premium_cache_key -v
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "daily.yml")
COLLECT = os.path.join(ROOT, "scripts", "collect_yiove.py")


class TestPremiumDisabled(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(WORKFLOW, encoding="utf-8") as f:
            cls.workflow = f.read()
        with open(COLLECT, encoding="utf-8") as f:
            cls.collect = f.read()

    def test_no_premium_cache_key(self):
        self.assertNotIn("key=premium-", self.workflow,
                         "premium 缓存 key 已停用，不得再加回 workflow")

    def test_no_premium_restore_step(self):
        self.assertNotIn("Restore premium pool from cache", self.workflow,
                         "premium 缓存恢复步骤已删除，不得再加回 workflow")

    def test_no_premium_flag_in_collect_command(self):
        """只看实际命令，注释里提到 --premium 不算（历史说明可能保留字样）。"""
        for line in self.workflow.splitlines():
            if line.strip().startswith("python3 scripts/collect_yiove.py"):
                self.assertNotIn("--premium", line, "采集命令不得再传 --premium")

    def test_collect_ignores_premium_flag(self):
        """即使有人手动传 --premium，collect() 也只打日志、不读大合集。"""
        self.assertIn("已停用", self.collect)
        self.assertNotIn("load_premium_pool(premium_path)", self.collect,
                         "premium 调用点已断开，不得恢复读取 premium_pool.jsonl")


if __name__ == "__main__":
    unittest.main()
