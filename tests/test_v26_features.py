# -*- coding: utf-8 -*-
"""v2.6 新增逻辑的回归测试：按钮状态、通知去重、签到状态、IP 拦截探测。

不访问真实网络与浏览器：网络调用全部 mock，状态文件写入临时目录。
运行方式（项目根目录）：
    python -m unittest discover -s tests -v
"""

import logging
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.disable(logging.CRITICAL)

import rainyun  # noqa: E402

try:
    import requests  # noqa: F401
    HAS_REQUESTS = True
except ImportError:  # 本地未装依赖时跳过网络相关用例，CI 会安装完整依赖
    HAS_REQUESTS = False


class ButtonStateTests(unittest.TestCase):
    """2026-11 新版文案必须被正确归类，否则会误点或误判为已签到。"""

    def test_new_ui_claim(self):
        self.assertEqual(rainyun.classify_checkin_button("去签到"), "claim")

    def test_new_ui_done(self):
        self.assertEqual(rainyun.classify_checkin_button("已完成"), "done")

    def test_done_with_title(self):
        self.assertEqual(rainyun.classify_checkin_button("每日签到 已完成"), "done")

    def test_claim_with_title(self):
        self.assertEqual(rainyun.classify_checkin_button("每日签到 去签到"), "claim")

    def test_blocked_takes_precedence_over_claim(self):
        # 「需绑定」含「签到」二字，必须早于 claim 判定，否则会误点击并超时
        self.assertEqual(rainyun.classify_checkin_button("每日签到 需绑定"), "blocked")

    def test_blocked_variants(self):
        for text in ("需实名", "未绑定", "去实名", "待实名", "需认证"):
            self.assertEqual(rainyun.classify_checkin_button(text), "blocked",
                             f"{text} 应判为 blocked")


class SkipNotifyTests(unittest.TestCase):
    """多时段补跑不能重复推送，但真实签到与失败必须推送。"""

    def test_real_checkin_notifies(self):
        results = [{'status': True, 'already_done': False}]
        skip, _ = rainyun.should_skip_notify(results, 0, 1)
        self.assertFalse(skip)

    def test_all_already_done_skips(self):
        results = [{'status': True, 'already_done': True}]
        skip, reason = rainyun.should_skip_notify(results, 0, 1)
        self.assertTrue(skip)
        self.assertIn("今日已签到", reason)

    def test_partial_already_done_notifies(self):
        results = [{'status': True, 'already_done': True},
                   {'status': True, 'already_done': False}]
        skip, _ = rainyun.should_skip_notify(results, 0, 2)
        self.assertFalse(skip)

    def test_failure_still_notifies(self):
        results = [{'status': True, 'already_done': True},
                   {'status': False, 'already_done': False}]
        skip, _ = rainyun.should_skip_notify(results, 1, 2)
        self.assertFalse(skip)

    def test_none_result_does_not_crash(self):
        skip, _ = rainyun.should_skip_notify([None], 1, 1)
        self.assertFalse(skip)

    def test_notify_disabled(self):
        skip, reason = rainyun.should_skip_notify([], 0, 1, notify_enabled=False)
        self.assertTrue(skip)
        self.assertIn("NOTIFY_ENABLED", reason)

    def test_only_failure_mode(self):
        skip, reason = rainyun.should_skip_notify(
            [{'status': True, 'already_done': False}], 0, 1, notify_only_failure=True)
        self.assertTrue(skip)
        self.assertIn("NOTIFY_ONLY_FAILURE", reason)


class CheckinStateTests(unittest.TestCase):
    """跨运行去重依赖的日期格式与写入行为。"""

    def test_beijing_today_format(self):
        self.assertRegex(rainyun.beijing_today(), r"^\d{4}-\d{2}-\d{2}$")

    def test_write_and_read_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "state", "checkin-state.txt")
            self.assertTrue(rainyun.write_checkin_state("2026-12-07", target))
            with open(target, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "2026-12-07")

    def test_write_to_invalid_path_returns_false(self):
        # 以已存在的文件充当目录，写入必然失败，但不得抛异常
        with tempfile.NamedTemporaryFile() as handle:
            target = os.path.join(handle.name, "sub", "state.txt")
            self.assertFalse(rainyun.write_checkin_state("2026-12-07", target))


@unittest.skipUnless(HAS_REQUESTS, "未安装 requests，跳过网络探测用例")
class BlockedProbeTests(unittest.TestCase):
    """IP 拦截探测：只有连接类异常才判为拦截，其余按可直连处理。"""

    def setUp(self):
        # 每个用例重置缓存，避免相互影响
        rainyun._BLOCKED_CACHE['blocked'] = None
        rainyun._BLOCKED_CACHE['expire_at'] = 0

    def test_ok_status_means_reachable(self):
        resp = type("FakeResponse", (), {"status_code": 200})()
        with patch("requests.get", return_value=resp):
            self.assertFalse(rainyun.check_rainyun_blocked())

    def test_connection_error_means_blocked(self):
        import requests
        with patch("requests.get", side_effect=requests.ConnectionError("refused")):
            self.assertTrue(rainyun.check_rainyun_blocked())

    def test_other_exception_treated_as_reachable(self):
        with patch("requests.get", side_effect=ValueError("weird")):
            self.assertFalse(rainyun.check_rainyun_blocked())

    def test_server_error_treated_as_reachable(self):
        # 5xx 属服务端临时错误，不能据此判定 IP 被拦截
        resp = type("FakeResponse", (), {"status_code": 503})()
        with patch("requests.get", return_value=resp):
            self.assertFalse(rainyun.check_rainyun_blocked())

    def test_forbidden_means_blocked(self):
        resp = type("FakeResponse", (), {"status_code": 403})()
        with patch("requests.get", return_value=resp):
            self.assertTrue(rainyun.check_rainyun_blocked())

    def test_blocked_result_is_cached(self):
        import requests
        with patch("requests.get", side_effect=requests.ConnectionError("refused")):
            rainyun.check_rainyun_blocked()
        # 第二次命中缓存，不应再次发起请求
        with patch("requests.get", side_effect=AssertionError("不应重复探测")):
            self.assertTrue(rainyun.check_rainyun_blocked())


if __name__ == "__main__":
    unittest.main()
