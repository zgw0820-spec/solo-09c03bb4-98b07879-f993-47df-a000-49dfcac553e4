#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Web 演练台取消流程的端到端测试（Flask test client + 真 make）。

运行：python3 tests/test_web_cancel.py -v

校验：POST /build 起构建 → POST /runs/<id>/cancel 向运行中的 batchcc 发
SIGTERM → 详情 API 最终给出 cancelled_ok、令牌借还账平、outstanding=0、
无残留 GCC；build.log 里能看到 batchcc 的取消清理与 SUMMARY，且 make 收尾
没有 INTERNAL 令牌错误。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class WebCancelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="batchcc-webcancel-")
        os.environ["DRILL_RUNS_DIR"] = cls._tmp.name
        sys.path.insert(0, str(ROOT))
        from web.server import app  # noqa: PLC0415

        app.config["TESTING"] = True
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_cancel_active_build_finishes_cleanly(self):
        resp = self.client.post("/build", data={"jobs": "4"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        run_id = resp.headers["Location"].rsplit("/", 1)[-1]

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            meta = self.client.get(f"/api/runs/{run_id}").get_json()
            if meta["status"] == "running":
                break
            time.sleep(0.1)
        else:
            self.fail("构建没有进入 running 状态")

        # 等到至少一个 batchcc 真正在跑（此时 GCC 已启动）。
        time.sleep(0.8)
        cancel = self.client.post(f"/runs/{run_id}/cancel")
        self.assertEqual(cancel.status_code, 200, cancel.get_data(as_text=True))
        body = cancel.get_json()
        self.assertTrue(body["ok"], body)
        self.assertGreaterEqual(len(body["signalled"]), 1)

        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            meta = self.client.get(f"/api/runs/{run_id}").get_json()
            if meta["status"] == "done":
                break
            time.sleep(0.2)
        else:
            self.fail("取消后构建没有在 40s 内结束")

        self.assertTrue(meta["cancelled"], meta)
        self.assertEqual(meta["verdict"], "cancelled_ok", meta)
        self.assertTrue(meta["borrow_return_ok"])
        self.assertEqual(meta["outstanding_tokens"], 0)
        self.assertEqual(meta["leftover_gcc"], [])
        self.assertTrue(meta["token_sanity_ok"])
        self.assertFalse(meta["cap_violated"])
        for s in meta["summaries"]:
            self.assertTrue(s["cancelled"])
            self.assertEqual(s["borrowed_tokens"], s["returned_tokens"])
            self.assertEqual(s["outstanding_tokens"], 0)
            self.assertLess(s["started"], 12, "取消后不应继续派发全部源文件")

        log = self.client.get(f"/runs/{run_id}/log").get_data(as_text=True)
        self.assertIn("取消清理", log)
        self.assertIn("SUMMARY", log)
        self.assertNotIn("INTERNAL", log)

        page = self.client.get(f"/runs/{run_id}").get_data(as_text=True)
        self.assertIn("cancelBtn", page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
