# -*- coding: utf-8 -*-
"""针对代码审查（Sourcery + 自查）发现缺陷的回归测试。

这些用例覆盖此前从未被真实执行过的分支：
按钮文案的各种取值、数值配置下界、异常日志脱敏、cookie 原子写、页面诊断脱敏。

运行：python -m unittest discover -s tests -v
"""

import json
import logging
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
logging.disable(logging.CRITICAL)

import rainyun  # noqa: E402


class ButtonClassifyTests(unittest.TestCase):
    """缺陷：原实现只在文字精确等于「领取奖励」时点击，其余（含空文本）一律判为已签到，
    且未区分「签到」「已领取」等文案，导致假成功。"""

    def test_claim_keywords_must_be_clickable(self):
        for text in ("领取奖励", "签到", "立即领取奖励", "点击签到"):
            with self.subTest(text=text):
                self.assertEqual(rainyun.classify_checkin_button(text), "claim")

    def test_done_keywords_are_already_signed(self):
        for text in ("已领取", "已签到", "今日已领取"):
            with self.subTest(text=text):
                self.assertEqual(rainyun.classify_checkin_button(text), "done")

    def test_empty_text_is_not_success(self):
        for text in ("", "   ", None):
            with self.subTest(text=text):
                self.assertEqual(rainyun.classify_checkin_button(text), "empty")

    def test_unknown_text_is_not_success(self):
        for text in ("登录", "退出", "查看详情"):
            with self.subTest(text=text):
                self.assertEqual(rainyun.classify_checkin_button(text), "unknown")

    def test_done_takes_precedence_over_claim_substring(self):
        # 「已签到」包含「签到」，必须先判 done，否则会重复点击
        self.assertEqual(rainyun.classify_checkin_button("已签到"), "done")


class NumericLowerBoundTests(unittest.TestCase):
    """缺陷：原实现只防非数字，0 与负数会导致 ThreadPoolExecutor 抛错、
    time.sleep 抛错、负数重试直接跳过所有账号。"""

    def test_nonpositive_workers_falls_back(self):
        self.assertEqual(rainyun._safe_int_value("0", 3, "MAX_WORKERS", min_value=1), 3)
        self.assertEqual(rainyun._safe_int_value("-2", 3, "MAX_WORKERS", min_value=1), 3)

    def test_negative_retries_falls_back(self):
        self.assertEqual(rainyun._safe_int_value("-1", 2, "MAX_RETRIES", min_value=0), 2)

    def test_valid_value_within_bound_kept(self):
        self.assertEqual(rainyun._safe_int_value("2", 3, "MAX_WORKERS", min_value=1), 2)

    def test_zero_allowed_when_min_is_zero(self):
        self.assertEqual(rainyun._safe_int_value("0", 60, "CHECKIN_RETRY_WAIT", min_value=0), 0)

    def test_env_helper_respects_bound(self):
        os.environ["_TEST_BOUND"] = "0"
        try:
            self.assertEqual(rainyun._safe_int_env("_TEST_BOUND", 5, min_value=1), 5)
        finally:
            os.environ.pop("_TEST_BOUND", None)


class CookieAtomicWriteTests(unittest.TestCase):
    """缺陷：save_cookies 用 'w' 直接写目标文件，重复账号并发时可能互相截断 JSON。"""

    def test_no_temp_file_left_and_content_valid(self):
        driver = MagicMock()
        driver.get_cookies.return_value = [{"name": "session", "value": "abc"}]
        with tempfile.TemporaryDirectory() as d:
            cwd = os.getcwd()
            os.chdir(d)
            try:
                rainyun.save_cookies(driver, "user@example.com")
                cookie_dir = os.path.join("temp", "cookies")
                files = os.listdir(cookie_dir)
                # 不应残留 .tmp 临时文件
                self.assertFalse([f for f in files if f.endswith(".tmp")], f"残留临时文件: {files}")
                target = [f for f in files if f.endswith(".json")][0]
                with open(os.path.join(cookie_dir, target), encoding="utf-8") as f:
                    data = json.load(f)   # 必须是完整可解析的 JSON
                self.assertEqual(data[0]["name"], "session")
            finally:
                os.chdir(cwd)


class PageHintsRedactionTests(unittest.TestCase):
    """缺陷：dump_page_hints 记录原始 HTML 片段，可能把已登录页面的账号数据写进日志。"""

    def test_raw_text_not_logged(self):
        html = '<html><body><div id="app" class="main">张三的账号 zhangsan@example.com 积分 12345</div></body></html>'

        class FakeDriver:
            current_url = "https://app.rainyun.com/account/reward/earn"
            page_source = html

        # 本模块顶部全局禁用了日志，assertLogs 需要临时放开
        logging.disable(logging.NOTSET)
        try:
            with self.assertLogs("rainyun", level="WARNING") as cm:
                rainyun.dump_page_hints(FakeDriver())
            joined = "\n".join(cm.output)
        finally:
            logging.disable(logging.CRITICAL)
        # 结构性信息应保留
        self.assertIn("app", joined)
        # 敏感文本不得出现
        self.assertNotIn("张三", joined)
        self.assertNotIn("zhangsan@example.com", joined)
        self.assertNotIn("12345", joined)


class ChannelErrorLogRedactionTests(unittest.TestCase):
    """缺陷：_run_channel 打印完整异常消息，requests 异常常含 URL，
    而 serverJ 的 URL 内嵌 PUSH_KEY，会把凭据写进日志。"""

    def test_exception_message_not_printed(self):
        import notify

        def failing_channel(title, content):
            raise RuntimeError(
                "HTTPSConnectionPool: url: /SCT_SECRET_TOKEN_HERE.send failed"
            )

        saved = notify.push_config
        try:
            notify.push_config = {"CONSOLE": "1"}
            with patch.object(notify, "add_notify_function", return_value=[failing_channel]):
                # notify 模块自定义了 print（线程安全版），必须 patch 模块属性而非 builtins
                with patch.object(notify, "print") as mock_print:
                    result = notify.send("t", "c")
            self.assertEqual(result, "failed", "渠道失败时 send 应返回 failed")
            printed = " ".join(str(a) for call in mock_print.call_args_list for a in call.args)
            self.assertNotIn("SCT_SECRET_TOKEN_HERE", printed,
                             "异常消息中的凭据不得出现在日志")
            self.assertIn("failing_channel", printed, "应保留渠道名以便定位")
            self.assertIn("RuntimeError", printed, "应保留异常类型以便定位")
        finally:
            notify.push_config = saved


class SendSkipSemanticsTests(unittest.TestCase):
    """缺陷：SKIP_PUSH_TITLE 命中时 send() 返回 False，被调用方当成投递失败，
    从而触发工作流兜底通知——本该跳过的通知反而被发出，运行还被标记失败。"""

    def test_skipped_is_distinguishable_from_failed(self):
        import notify

        saved = notify.push_config
        os.environ["SKIP_PUSH_TITLE"] = "雨云签到"
        try:
            notify.push_config = {"CONSOLE": "1"}
            result = notify.send("雨云签到", "内容")
            self.assertEqual(result, "skipped", "故意跳过应返回独立状态而非 False")
        finally:
            notify.push_config = saved
            os.environ.pop("SKIP_PUSH_TITLE", None)

    def test_no_channel_is_failure(self):
        import notify

        saved = notify.push_config
        try:
            notify.push_config = {}
            self.assertEqual(notify.send("t", "c"), "failed")
        finally:
            notify.push_config = saved

    def test_success_returns_ok(self):
        import notify

        saved = notify.push_config
        try:
            notify.push_config = {"CONSOLE": "1"}
            self.assertEqual(notify.send("t", "内容"), "ok")
        finally:
            notify.push_config = saved


class LoginButtonSelectorTests(unittest.TestCase):
    """缺陷：登录按钮只用一个绝对路径 XPath，与签到按钮同类脆弱，改版即登录失败。"""

    def test_form_submit_button_preferred(self):
        class FakeEl:
            def is_displayed(self):
                return True

        class FakeDriver:
            def __init__(self):
                self.queries = []

            def find_elements(self, by, selector):
                self.queries.append(selector)
                if "submit" in selector:
                    return [FakeEl()]
                return []

        d = FakeDriver()
        el = rainyun.find_login_button(d)
        self.assertIsNotNone(el)
        self.assertTrue(d.queries[0].endswith("submit']") or "submit" in d.queries[0],
                        f"首个选择器应为 form button[type=submit]，实际: {d.queries[:1]}")

    def test_falls_back_to_text_match(self):
        class FakeEl:
            def is_displayed(self):
                return True

        class FakeDriver:
            def find_elements(self, by, selector):
                if "登录" in selector:
                    return [FakeEl()]
                return []

        self.assertIsNotNone(rainyun.find_login_button(FakeDriver()))

    def test_returns_none_when_nothing_matches(self):
        class FakeDriver:
            def find_elements(self, by, selector):
                return []

        self.assertIsNone(rainyun.find_login_button(FakeDriver()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
