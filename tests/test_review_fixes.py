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
            # Cookie 目录已改为基于脚本目录的常量（不再依赖 CWD），
            # 测试改为 patch 该常量指向临时目录
            cookie_dir = os.path.join(d, "cookies")
            with patch.object(rainyun, "COOKIE_DIR", cookie_dir):
                rainyun.save_cookies(driver, "user@example.com")
                files = os.listdir(cookie_dir)
                # 不应残留 .tmp 临时文件
                self.assertFalse([f for f in files if f.endswith(".tmp")], f"残留临时文件: {files}")
                target = [f for f in files if f.endswith(".json")][0]
                with open(os.path.join(cookie_dir, target), encoding="utf-8") as f:
                    data = json.load(f)   # 必须是完整可解析的 JSON
                self.assertEqual(data[0]["name"], "session")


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


class RewardPatternTests(unittest.TestCase):
    """缺陷：原正则 (?<!\\d)500 会把「1,500 积分」误判为目标奖励。"""

    def test_matches_500_points(self):
        import re as _re
        for text in ("500积分", "500 积分", "500分", "返回500积分"):
            with self.subTest(text=text):
                self.assertTrue(rainyun.REWARD_PATTERN.search(_re.sub(r"\s+", "", text)))

    def test_rejects_other_tiers(self):
        import re as _re
        for text in ("1,500 积分", "1500积分", "1500 积分", "2500积分", "抽奖券 × 1"):
            with self.subTest(text=text):
                self.assertFalse(rainyun.REWARD_PATTERN.search(_re.sub(r"\s+", "", text)))

    def test_decimal_tier_rejected(self):
        import re as _re
        self.assertFalse(rainyun.REWARD_PATTERN.search(_re.sub(r"\s+", "", "1.500积分")))


class SingleOptionNoFallbackTests(unittest.TestCase):
    """缺陷：唯一选项不匹配时原实现会回退点击它——若该选项是抽奖券，等于替用户放弃积分。"""

    def test_no_first_button_fallback_in_source(self):
        src = open(rainyun.__file__, encoding="utf-8").read()
        self.assertNotIn("按该选项处理", src,
                         "不得保留「仅一个选项就按它处理」的回退")
        self.assertNotIn("len(buttons) == 1", src,
                         "不得按选项数量回退点击")


class BlockedNotRetryableTests(unittest.TestCase):
    """缺陷：需绑定/实名属于不可重试错误，原实现仍会重试 3 轮空耗运行时长。"""

    def test_blocked_returns_not_retryable(self):
        src = open(rainyun.__file__, encoding="utf-8").read()
        self.assertIn("'retryable': False", src, "blocked 分支应标记 retryable=False")

    def test_run_all_accounts_honours_retryable_flag(self):
        src = open(rainyun.__file__, encoding="utf-8").read()
        self.assertIn("result.get('retryable') is False", src,
                      "run_all_accounts 应识别不可重试标记")


class AccountIndexTests(unittest.TestCase):
    """需求：部分账号未绑定时，可只跑指定账号验证链路。"""

    def test_default_zero_means_all(self):
        os.environ.pop("CHECKIN_ACCOUNT_INDEX", None)
        self.assertEqual(rainyun._safe_int_env("CHECKIN_ACCOUNT_INDEX", 0, min_value=0), 0)

    def test_negative_falls_back_to_all(self):
        os.environ["CHECKIN_ACCOUNT_INDEX"] = "-1"
        try:
            self.assertEqual(
                rainyun._safe_int_env("CHECKIN_ACCOUNT_INDEX", 0, min_value=0), 0)
        finally:
            os.environ.pop("CHECKIN_ACCOUNT_INDEX", None)

    def test_valid_index_parsed(self):
        os.environ["CHECKIN_ACCOUNT_INDEX"] = "2"
        try:
            self.assertEqual(
                rainyun._safe_int_env("CHECKIN_ACCOUNT_INDEX", 0, min_value=0), 2)
        finally:
            os.environ.pop("CHECKIN_ACCOUNT_INDEX", None)

    def test_empty_string_from_schedule_means_all(self):
        # 定时触发时 workflow 的 inputs.account_index 为空字符串
        os.environ["CHECKIN_ACCOUNT_INDEX"] = ""
        try:
            self.assertEqual(
                rainyun._safe_int_env("CHECKIN_ACCOUNT_INDEX", 0, min_value=0), 0)
        finally:
            os.environ.pop("CHECKIN_ACCOUNT_INDEX", None)


class CapTriggerTimeoutTests(unittest.TestCase):
    """缺陷：click_cap_trigger 的失败分支引用了未定义的 last_state，
    点击循环超时会抛 NameError，把「Cap 组件未出现」伪装成脚本异常，
    且丢失原有诊断输出。"""

    def test_timeout_returns_false_without_nameerror(self):
        driver = MagicMock()
        driver.find_elements.return_value = []   # 页面上根本没有 cap-widget
        logger = MagicMock()

        # wait_seconds 取极小值，快速走完点击循环进入失败分支
        result = rainyun.click_cap_trigger(driver, 0.2, logger)

        self.assertFalse(result)
        warnings = [str(c) for c in logger.warning.call_args_list]
        self.assertTrue(
            any("未点击到 Cap" in w for w in warnings),
            f"应输出「未点击到 Cap」诊断而不是抛异常，实际告警: {warnings}")


class RunCheckinBranchTests(unittest.TestCase):
    """缺陷：run_checkin（核心签到流程）此前没有任何直接测试，
    last_state 未定义这类问题只能靠静态检查或有真实运行时才暴露。

    这里用 mock 覆盖三个关键分支：入口未定位 / 需绑定（不可重试） / 今日已签到。
    """

    EARN_URL = "https://app.rainyun.com/account/reward/earn"

    def _fake_modules(self):
        from selenium.common import TimeoutException
        return {
            'webdriver': MagicMock(),
            'ActionChains': MagicMock(),
            'Options': MagicMock(),
            'Service': MagicMock(),
            'WebDriver': MagicMock(),
            'By': MagicMock(),
            'EC': MagicMock(),
            'WebDriverWait': MagicMock(),
            'TimeoutException': TimeoutException,
        }

    def _run(self, driver, locate_return):
        with patch.object(rainyun, "import_selenium_modules",
                          return_value=self._fake_modules()), \
             patch.object(rainyun, "init_selenium", return_value=driver), \
             patch.object(rainyun, "check_rainyun_blocked", return_value=False), \
             patch.object(rainyun, "load_cookies", return_value=False), \
             patch.object(rainyun, "locate_checkin_task", return_value=locate_return), \
             patch.object(rainyun, "dump_page_hints"), \
             patch.object(rainyun, "read_points", return_value=1000), \
             patch.object(rainyun.time, "sleep", return_value=None):
            return rainyun.run_checkin("user", "pwd")

    def _driver(self):
        driver = MagicMock()
        driver.current_url = self.EARN_URL
        return driver

    def test_earn_element_missing_returns_failure(self):
        result = self._run(self._driver(), (None, False))
        self.assertFalse(result['status'])
        self.assertIn("未找到签到按钮", result['msg'])
        # 页面结构变化属可重试（下次可能恢复），不能误标为不可重试
        self.assertNotEqual(result.get('retryable'), False)

    def test_blocked_entry_is_not_retryable(self):
        earn = MagicMock()
        earn.text = "每日签到 需绑定微信"
        result = self._run(self._driver(), (earn, True))
        self.assertFalse(result['status'])
        self.assertIs(result.get('retryable'), False,
                      "需绑定/需实名属于不可重试错误")
        self.assertIn("绑定", result['msg'])

    def test_already_done_returns_success_with_flag(self):
        earn = MagicMock()
        earn.text = "每日签到 已完成"
        result = self._run(self._driver(), (earn, True))
        self.assertTrue(result['status'], f"已完成应视为成功，实际: {result}")
        self.assertTrue(result['already_done'],
                        "已完成必须标记 already_done，否则通知会谎报新领取")
        # 已完成不应触发点击
        earn.click.assert_not_called()


class ServerJChannelTests(unittest.TestCase):
    """缺陷：21 个通知渠道中 serverJ 仅被「日志脱敏」用例间接引用，
    URL 构造分支与业务失败路径均无测试；而非 JSON 响应（限流页/网关错误）
    此前只会表现为 JSONDecodeError，无法判断原因。"""

    def _mock_post(self, url_sink, status=200, json_value=None, text="", json_raises=False):
        def fake_post(url, data=None, timeout=None):
            url_sink.append(url)
            resp = MagicMock()
            resp.status_code = status
            resp.text = text
            if json_raises:
                resp.json.side_effect = ValueError("Expecting value")
            else:
                resp.json.return_value = json_value
            return resp
        return fake_post

    def test_sctp_prefixed_key_uses_ft07_endpoint(self):
        import notify
        urls = []
        with patch.object(notify.requests, "post",
                          side_effect=self._mock_post(urls, json_value={"errno": 0})), \
             patch.dict(notify.push_config, {"PUSH_KEY": "sctp1234tabcdef"}, clear=False):
            notify.serverJ("t", "c")
        self.assertEqual(len(urls), 1)
        self.assertIn("1234.push.ft07.com", urls[0])

    def test_plain_key_uses_sctapi_endpoint(self):
        import notify
        urls = []
        with patch.object(notify.requests, "post",
                          side_effect=self._mock_post(urls, json_value={"errno": 0})), \
             patch.dict(notify.push_config, {"PUSH_KEY": "SCTabcdefg"}, clear=False):
            notify.serverJ("t", "c")
        self.assertIn("sctapi.ftqq.com", urls[0])

    def test_business_error_raises_with_status_and_message(self):
        import notify
        urls = []
        with patch.object(notify.requests, "post",
                          side_effect=self._mock_post(
                              urls, json_value={"errno": 40001, "code": 40001,
                                                "message": "额度已用尽"})), \
             patch.dict(notify.push_config, {"PUSH_KEY": "SCTabcdefg"}, clear=False):
            with self.assertRaises(RuntimeError) as ctx:
                notify.serverJ("t", "c")
        message = str(ctx.exception)
        self.assertIn("额度已用尽", message)
        self.assertIn("HTTP 200", message, "业务失败应带 HTTP 状态码，便于区分限流与网关错误")

    def test_non_json_response_reports_status_without_leaking_key(self):
        import notify
        key = "SCTsecretKeyValue123456"
        urls = []
        with patch.object(notify.requests, "post",
                          side_effect=self._mock_post(
                              urls, status=502, text="<html>502 Bad Gateway</html>",
                              json_raises=True)), \
             patch.dict(notify.push_config, {"PUSH_KEY": key}, clear=False):
            with self.assertRaises(RuntimeError) as ctx:
                notify.serverJ("t", "c")
        message = str(ctx.exception)
        self.assertIn("502", message, "非 JSON 响应必须报出 HTTP 状态码")
        self.assertNotIn(key, message, "绝不能把内嵌 PUSH_KEY 的 URL 写进异常信息")

    def test_missing_key_raises_instead_of_silent_return(self):
        """配置缺失曾用 return 结束，会被 _run_channel 计为发送成功。"""
        import notify
        with patch.dict(notify.push_config, {"PUSH_KEY": ""}, clear=False):
            with self.assertRaises(ValueError):
                notify.serverJ("t", "c")


if __name__ == "__main__":
    unittest.main(verbosity=2)
