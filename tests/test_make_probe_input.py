# -*- coding: utf-8 -*-
"""make_probe_input 类型清洗回归测试（2026-12-08 事故）。

事故复盘：20 页新源的 ruleExplore / ruleReview 写成 list，Rust 侧
`serde_json::from_str::<Vec<SourceRec>>` 整批失败 → fallback 到空书源 →
50/50 builder error，但 workflow 绿灯。

覆盖：
- 规则字段 list → 丢弃，不再炸整批
- String 字段 dict/list/bool/number → 紧凑 JSON 字符串（对齐 Gson）
- lastUpdateTime / respondTime 数字字符串 → int
- bool / int 字段字符串 → 原生类型，非法容器 → 丢弃
- 用今天 artifact 的 5 条真实脏样本做回归
- main() 集成：写出的数组每一条都能通过校验
- validate 能抓到未清洗的脏字段（防止校验本身失效）

运行：python -m unittest tests.test_make_probe_input -v
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import make_probe_input as mpi


def base_source(**overrides):
    src = {
        "bookSourceName": "测试源",
        "bookSourceUrl": "https://test.example",
        "searchUrl": "https://test.example/search?q={{key}}",
        "ruleSearch": {"bookList": "div.item", "name": "a@text", "bookUrl": "a@href"},
    }
    src.update(overrides)
    return src


class SanitizeTests(unittest.TestCase):

    def test_validate_catches_dirty_rule_list(self):
        """校验本身必须能抓到脏 list，否则后续防御都是摆设。"""
        dirty = base_source(ruleExplore=[{"bookList": "li"}], ruleReview=["x"])
        problems = mpi.validate_probe_source(dirty)
        self.assertTrue(any("ruleExplore" in p for p in problems), problems)
        self.assertTrue(any("ruleReview" in p for p in problems), problems)

    def test_rule_lists_dropped(self):
        dirty = base_source(ruleExplore=[{"bookList": "li"}], ruleReview=["x"])
        clean, changes = mpi.sanitize_source_for_rust(dirty)
        self.assertNotIn("ruleExplore", clean)
        self.assertNotIn("ruleReview", clean)
        self.assertEqual(mpi.validate_probe_source(clean), [])
        self.assertIn("ruleExplore:list→drop", changes)

    def test_valid_rule_dict_preserved(self):
        rule = {"bookList": "ul li", "name": "a@text"}
        clean, changes = mpi.sanitize_source_for_rust(base_source(ruleExplore=rule))
        self.assertEqual(clean["ruleExplore"], rule)
        self.assertEqual(changes, [])

    def test_validate_catches_rule_subfield_list(self):
        """Rust 规则结构每个子字段都是 Option<String>，list 必炸整批。"""
        dirty = base_source(ruleContent={
            "content": "div.content@html",
            "replaceRegex": [["<script.*?</script>", ""], ["记住本书.*?小说", ""]],
        })
        problems = mpi.validate_probe_source(dirty)
        self.assertTrue(any("ruleContent.replaceRegex" in p for p in problems), problems)

    def test_rule_subfield_non_string_normalized(self):
        replacement = [["<script.*?</script>", ""], ["记住本书.*?小说", ""]]
        dirty = base_source(ruleContent={"content": "div.content@html",
                                          "replaceRegex": replacement})
        clean, changes = mpi.sanitize_source_for_rust(dirty)
        self.assertIsInstance(clean["ruleContent"]["replaceRegex"], str)
        self.assertEqual(json.loads(clean["ruleContent"]["replaceRegex"]), replacement)
        self.assertEqual(mpi.validate_probe_source(clean), [])
        self.assertIn("ruleContent:子字段→str", changes)

    def test_header_dict_to_compact_json_string(self):
        clean, changes = mpi.sanitize_source_for_rust(
            base_source(header={"User-Agent": "Mozilla/5.0", "Cookie": "a=1"}))
        self.assertIsInstance(clean["header"], str)
        self.assertEqual(json.loads(clean["header"]),
                         {"User-Agent": "Mozilla/5.0", "Cookie": "a=1"})
        self.assertIn("header:dict→str", changes)
        self.assertEqual(mpi.validate_probe_source(clean), [])

    def test_timestamp_strings_to_int(self):
        clean, changes = mpi.sanitize_source_for_rust(base_source(
            lastUpdateTime="1765200000000", respondTime="123"))
        self.assertEqual(clean["lastUpdateTime"], 1765200000000)
        self.assertEqual(clean["respondTime"], 123)
        self.assertEqual(mpi.validate_probe_source(clean), [])

    def test_bool_and_int_strings_normalized(self):
        clean, changes = mpi.sanitize_source_for_rust(base_source(
            enabled="true", customOrder="7", weight="3",
            singleUrl={"bad": 1}))
        self.assertIs(clean["enabled"], True)
        self.assertEqual(clean["customOrder"], 7)
        self.assertEqual(clean["weight"], 3)
        self.assertNotIn("singleUrl", clean)
        self.assertEqual(mpi.validate_probe_source(clean), [])

    def test_real_artifact_dirty_samples(self):
        """2026-12-08 run 47992058549 的 5 条真实脏样本（精简到问题字段）。"""
        samples = [
            ("5421c4ce91d5b1e8", "笔下文学", {"ruleExplore": [{"bookList": "class.hot_sale"}]}),
            ("77c1a4bc5c4cfe8d", "爱丽丝书屋", {"ruleExplore": [{"bookList": "ul#list li"}]}),
            ("9ae430dede42b8bb", "test", {"ruleExplore": [{"bookList": "div"}]}),
            ("5343bb604221583e", "UU看书", {"ruleExplore": [{"name": "a@text"}]}),
            ("b005dd342a8fb747", "八叉书库", {"ruleReview": ["a@text", "b@text"]}),
            # 12-08 手动触发后新暴露：藏在规则 dict 内部的 list，拖垮整批 50 条
            ("39a7ff093c5ff738", "规则内嵌list源", {"ruleContent": {
                "content": "div.content@html",
                "replaceRegex": [["<script.*?</script>", ""], ["记住本书.*?小说", ""]],
            }}),
        ]
        for sid, name, extra in samples:
            with self.subTest(sid=sid):
                clean, _ = mpi.sanitize_source_for_rust(base_source(bookSourceName=name, **extra))
                self.assertEqual(clean.get("bookSourceName"), name)
                self.assertEqual(mpi.validate_probe_source(clean), [])

    def test_source_not_mutated(self):
        dirty = base_source(ruleExplore=[{"bookList": "li"}], header={"a": "1"})
        mpi.sanitize_source_for_rust(dirty)
        self.assertIsInstance(dirty["ruleExplore"], list)
        self.assertIsInstance(dirty["header"], dict)


class MainIntegrationTests(unittest.TestCase):

    def setUp(self):
        # 类型清洗集成测试不该依赖网络：根域可达性门禁在 test_entry_guard 单独覆盖。
        self._reach_patch = mock.patch.object(mpi, "root_reachable", return_value=(True, "ok"))
        self._reach_patch.start()
        self.addCleanup(self._reach_patch.stop)

    def test_main_writes_clean_array(self):
        """端到端：targets.jsonl → probe_input.json，脏字段被清洗，数组格式保持。"""
        with tempfile.TemporaryDirectory() as td:
            run_id = "test-clean"
            rd = os.path.join(td, run_id)
            os.makedirs(rd)
            targets = [
                {"source_id": "aaa", "content_hash": "h1", "is_new": True,
                 "source": base_source(ruleExplore=[{"bookList": "li"}],
                                       header={"User-Agent": "UA"},
                                       lastUpdateTime="1765200000000")},
                {"source_id": "bbb", "content_hash": "h2", "is_new": False,
                 "source": base_source(bookSourceName="干净源")},
                {"source_id": "ccc", "content_hash": "h3", "source": {}},
            ]
            with open(os.path.join(rd, "targets.jsonl"), "w", encoding="utf-8") as f:
                for t in targets:
                    f.write(json.dumps(t, ensure_ascii=False) + "\n")

            with mock.patch.dict(os.environ, {"LEGADO_SY_RUNS_DIR": td}), \
                 mock.patch.object(sys, "argv", ["make_probe_input.py", run_id]):
                mpi.main()

            with open(os.path.join(rd, "probe_input.json"), encoding="utf-8") as f:
                rows = json.load(f)
            self.assertIsInstance(rows, list)
            self.assertEqual([r["source_id"] for r in rows], ["aaa", "bbb"])
            for r in rows:
                self.assertEqual(mpi.validate_probe_source(r["source"]), [], r["source_id"])
            self.assertIsInstance(rows[0]["source"]["header"], str)
            self.assertEqual(rows[0]["source"]["lastUpdateTime"], 1765200000000)
            self.assertNotIn("ruleExplore", rows[0]["source"])
            self.assertTrue(rows[0]["is_new"])


if __name__ == "__main__":
    unittest.main()
