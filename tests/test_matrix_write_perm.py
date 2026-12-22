# -*- coding: utf-8 -*-
"""matrix.jsonl 跨 uid 写权限回归（2026-12-22，run 50846590408）。

事故：daily.yml 的 chmod -R a+rwX runs 在 docker run 之前执行；容器以 uid 10001
用 File::create 新建 runs/ci/matrix.jsonl（owner=10001/mode 644），探测后的
merge-d1 由 runner 用户 append 写同一文件 → PermissionError exit 1。

修复：docker run 之前由 runner 预创建空 matrix.jsonl 并 chmod a+rw，
容器 File::create 对已存在文件只截断、不改 owner/mode，两侧都能写。

本测试防止回归：workflow 必须保留「预创建 + chmod a+rw matrix.jsonl」且在 docker run 之前。
跨平台文本断言 + Linux 下真实权限位验证；Windows 无 uid 语义，跳过权限位用例。
"""
import json
import os
import stat
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))


class WorkflowPrecreateTests(unittest.TestCase):
    """workflow 文本断言：预创建步骤存在且时序正确。"""

    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows", "daily.yml"),
                  encoding="utf-8") as f:
            self.wf = f.read()

    def test_matrix_precreated_before_docker_run(self):
        lines = self.wf.splitlines()
        precreate_i = next((i for i, l in enumerate(lines)
                            if "runs/ci/matrix.jsonl" in l and l.strip().startswith(": >")), None)
        chmod_i = next((i for i, l in enumerate(lines)
                        if "chmod a+rw runs/ci/matrix.jsonl" in l), None)
        docker_i = next((i for i, l in enumerate(lines) if "docker run" in l), None)
        self.assertIsNotNone(precreate_i, "缺少预创建空 matrix.jsonl 的步骤")
        self.assertIsNotNone(chmod_i, "缺少 chmod a+rw matrix.jsonl 的步骤")
        self.assertIsNotNone(docker_i, "找不到 docker run")
        self.assertLess(precreate_i, chmod_i, "预创建必须在 chmod 之前")
        self.assertLess(chmod_i, docker_i, "chmod matrix 必须在 docker run 之前")


@unittest.skipUnless(sys.platform.startswith("linux"), "uid/权限位语义仅 Linux 可测")
class MatrixPermBitsTests(unittest.TestCase):
    """Linux 下验证权限位机制：预建 chmod 666 后，截断写入+append 都成功。"""

    def test_precreated_matrix_allows_truncate_then_append(self):
        with tempfile.TemporaryDirectory() as td:
            m = os.path.join(td, "matrix.jsonl")
            # runner 预创建并放开权限
            open(m, "w").close()
            os.chmod(m, 0o666)
            # 模拟容器 File::create：截断写入一行（同进程模拟另一 uid，靠 mode 666 放行）
            with open(m, "w", encoding="utf-8") as f:
                f.write(json.dumps({"source_id": "rust_row", "status": "PASSED"}) + "\n")
            # 模拟 runner 事后 merge-d1 append
            with open(m, "a", encoding="utf-8") as f:
                f.write(json.dumps({"source_id": "d1_row", "status": "FAILED"}) + "\n")
            with open(m, encoding="utf-8") as f:
                rows = [json.loads(l) for l in f if l.strip()]
            self.assertEqual([r["source_id"] for r in rows], ["rust_row", "d1_row"])

    def test_without_chmod_append_still_works_for_owner(self):
        """owner 自己建的普通 644 文件，append 本来就成功——证明问题只在跨 uid。"""
        with tempfile.TemporaryDirectory() as td:
            m = os.path.join(td, "matrix.jsonl")
            with open(m, "w", encoding="utf-8") as f:
                f.write("x\n")
            os.chmod(m, 0o644)
            mode = stat.S_IMODE(os.stat(m).st_mode)
            self.assertEqual(mode, 0o644)
            with open(m, "a", encoding="utf-8") as f:
                f.write("y\n")
            self.assertEqual(open(m, encoding="utf-8").read(), "x\ny\n")


if __name__ == "__main__":
    unittest.main()
