# -*- coding: utf-8 -*-
"""D1 拦截失败记录回归（2026-12-21）。

事故：D1 根域门禁拦掉的源在 make_probe_input 就 continue，不进 matrix，
06_pool 淘汰判定看不见 → 坏源因"没被探测"躲过淘汰，永久留在池内/sources.json。

本测试覆盖：
- D1 拦截写出 d1_skipped.jsonl 且字段正确（FAILED/search_ok=false/ROOT_UNREACHABLE）
- merge_d1 把记录补进 matrix（按 source_id 去重，幂等）
- _recheck 读 FAILED 行累计 fail_streak，达阈值移出池
- 新候选的 FAILED 行不被 _merge_new 入池

运行：python -m unittest tests.test_d1_failure_record -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import make_probe_input as mpi

_spec = importlib.util.spec_from_file_location(
    "pool_mod_d1", os.path.join(ROOT, "scripts", "06_pool.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


def source(name="测试源", url="http://www.example.com"):
    return {
        "bookSourceName": name,
        "bookSourceUrl": url,
        "searchUrl": url + "/s?q={{key}}",
        "ruleSearch": {"bookList": "div.item", "name": "a@text", "bookUrl": "a@href"},
    }


class D1RecordTests(unittest.TestCase):
    """D1 拦截时写失败记录。"""

    def test_main_writes_d1_skipped_on_root_unreachable(self):
        with tempfile.TemporaryDirectory() as td:
            d = os.path.join(td, "runs", "ci")
            os.makedirs(d, exist_ok=True)
            t = {"source_id": "sid_bad", "is_new": False,
                 "source": source("坏源", "http://bad.example.com")}
            with open(os.path.join(d, "targets.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(t) + "\n")
            # mock 根域探测为不可达 + run_dir 指向临时目录 + argv，走真实 main。
            with mock.patch.object(mpi, "root_reachable", return_value=(False, "error:URLError")), \
                 mock.patch.object(mpi, "run_dir", return_value=d), \
                 mock.patch.object(sys, "argv", ["make_probe_input.py", "ci"]):
                mpi.main()
            with open(os.path.join(d, "d1_skipped.jsonl"), encoding="utf-8") as f:
                recs = [json.loads(l) for l in f]
            self.assertEqual(len(recs), 1, recs)
            r = recs[0]
            self.assertEqual(r["source_id"], "sid_bad")
            self.assertEqual(r["status"], "FAILED")
            self.assertIs(r["search_ok"], False)
            self.assertEqual(r["fail_stage"], "ROOT_UNREACHABLE")
            self.assertIn("URLError", r["fail_reason"])
            # 不能进 probe_input（Rust 不该探它）
            with open(os.path.join(d, "probe_input.json"), encoding="utf-8") as f:
                inp = json.load(f)
            self.assertEqual(inp, [])


class MergeD1Tests(unittest.TestCase):
    """merge_d1 补 matrix，按 id 去重，幂等。"""

    def test_merge_adds_missing_and_dedups(self):
        with tempfile.TemporaryDirectory() as td:
            d = os.path.join(td, "runs", "ci")
            os.makedirs(d, exist_ok=True)
            mpath = os.path.join(d, "matrix.jsonl")
            # matrix 已有 sid1（Rust 探过），缺 sid2/sid3
            with open(mpath, "w", encoding="utf-8") as f:
                f.write(json.dumps({"source_id": "sid1", "status": "PASSED"}) + "\n")
            d1 = [
                {"source_id": "sid1", "status": "FAILED", "fail_stage": "ROOT_UNREACHABLE"},
                {"source_id": "sid2", "status": "FAILED", "fail_stage": "ROOT_UNREACHABLE"},
                {"source_id": "sid3", "status": "FAILED", "fail_stage": "ROOT_UNREACHABLE"},
            ]
            P_LIB = mpi
            P_LIB.dump_jsonl(os.path.join(d, "d1_skipped.jsonl"), d1)
            with mock.patch.object(mpi, "run_dir", return_value=d):
                n = mpi.merge_d1("ci")
            self.assertEqual(n, 2)  # 只补 sid2/sid3，sid1 已存在跳过
            with open(mpath, encoding="utf-8") as f:
                rows = [json.loads(l) for l in f]
            self.assertEqual(len(rows), 3)
            self.assertEqual({r["source_id"] for r in rows}, {"sid1", "sid2", "sid3"})
            # 幂等：再跑一次不再新增
            with mock.patch.object(mpi, "run_dir", return_value=d):
                n2 = mpi.merge_d1("ci")
            self.assertEqual(n2, 0)
            with open(mpath, encoding="utf-8") as f:
                rows2 = [json.loads(l) for l in f]
            self.assertEqual(len(rows2), 3)

    def test_merge_no_d1_file_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            d = os.path.join(td, "runs", "ci")
            os.makedirs(d, exist_ok=True)
            with mock.patch.object(mpi, "run_dir", return_value=d):
                self.assertEqual(mpi.merge_d1("ci"), 0)


class RecheckTests(unittest.TestCase):
    """_recheck 用 FAILED 行累计 fail_streak，达阈值移出池。"""

    def _pool_entry(self, sid):
        return {"source_id": sid, "bookSourceName": sid, "domain": sid + ".com",
                "fail_streak": 0, "blocked_streak": 0, "history": [],
                "source": source(sid, "http://" + sid + ".com")}

    def test_failed_row_accumulates_and_evicts_at_limit(self):
        st = {"pool": [self._pool_entry("sid_bad")], "retired": {}, "round": 1}
        row = {"source_id": "sid_bad", "status": "FAILED", "search_ok": False,
               "fail_stage": "ROOT_UNREACHABLE"}
        # 第一轮：fail_streak=1，不淘汰（FAIL_LIMIT=2）
        gone = P._recheck(st, [row], fail_limit=2, blocked_limit=3)
        self.assertEqual(gone, [])
        self.assertEqual(st["pool"][0]["fail_streak"], 1)
        # 第二轮（另一轮次）：fail_streak=2，淘汰
        st["round"] = 2
        gone = P._recheck(st, [row], fail_limit=2, blocked_limit=3)
        self.assertEqual(len(gone), 1)
        self.assertEqual(st["pool"], [])
        self.assertIn("sid_bad", st["retired"])
        self.assertIn("fail_streak>=2", st["retired"]["sid_bad"]["reason"])

    def test_root_unreachable_row_does_not_enter_pool(self):
        """新候选的 D1 FAILED 行不能被 _merge_new 当合格源入池。"""
        st = {"pool": [], "retired": {}, "round": 1, "size": 66}
        row = {"source_id": "sid_bad", "status": "FAILED", "search_ok": False,
               "risk_level": "clean", "fail_stage": "ROOT_UNREACHABLE",
               "content_hash": "h"}
        by_id = {"sid_bad": {"source_id": "sid_bad",
                             "source": source("坏源", "http://bad.example.com")}}
        added = P._merge_new(st, [row], by_id, 66)
        self.assertEqual(added, 0)
        self.assertEqual(st["pool"], [])


if __name__ == "__main__":
    unittest.main()
