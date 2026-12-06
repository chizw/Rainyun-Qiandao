# -*- coding: utf-8 -*-
"""基础回归测试：覆盖账号解析、签到按钮定位、通知链路与配置解析。

运行方式（项目根目录）：
    python -m unittest discover -s tests -v

测试不访问真实网络（one() 与通知渠道均使用 mock / 仅 console 渠道），
不会触发真实签到或推送。
"""

import logging
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 抑制被测模块的日志输出，保持测试输出干净
logging.disable(logging.CRITICAL)

import rainyun  # noqa: E402
import ICR  # noqa: E402
import notify  # noqa: E402


class SafeIntTests(unittest.TestCase):
    def test_valid_value(self):
        self.assertEqual(rainyun._safe_int_value("3", 1, "X"), 3)

    def test_invalid_value_falls_back(self):
        self.assertEqual(rainyun._safe_int_value("abc", 2, "X"), 2)

    def test_none_and_empty_fall_back_silently(self):
        self.assertEqual(rainyun._safe_int_value(None, 4, "X"), 4)
        self.assertEqual(rainyun._safe_int_value("", 5, "X"), 5)

    def test_env_helper(self):
        os.environ["_TEST_INT"] = "7"
        try:
            self.assertEqual(rainyun._safe_int_env("_TEST_INT", 1), 7)
        finally:
            os.environ.pop("_TEST_INT")
        self.assertEqual(rainyun._safe_int_env("_TEST_INT_MISSING", 9), 9)


class ParseAccountsTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("RAINYUN_USER", None)
        os.environ.pop("RAINYUN_PASS", None)

    def tearDown(self):
        os.environ.pop("RAINYUN_USER", None)
        os.environ.pop("RAINYUN_PASS", None)

    def set(self, u, p):
        os.environ["RAINYUN_USER"] = u
        os.environ["RAINYUN_PASS"] = p

    def test_normal_multi_accounts(self):
        self.set("a@a.com\nb@b.com", "p1\np2")
        self.assertEqual(rainyun.parse_accounts(), [("a@a.com", "p1"), ("b@b.com", "p2")])

    def test_mismatch_truncates_to_matched_pairs(self):
        self.set("a@a.com\nb@b.com\nc@c.com", "p1\np2")
        self.assertEqual(rainyun.parse_accounts(), [("a@a.com", "p1"), ("b@b.com", "p2")])

    def test_empty_config_raises_instead_of_fake_credentials(self):
        # 修复点：原实现回退到假凭据 username/password 登录，掩盖配置错误
        self.set("", "")
        with self.assertRaises(ValueError):
            rainyun.parse_accounts()

    def test_duplicate_usernames_kept_separately(self):
        # results 层已改用 index 作键，重复用户名不应再被覆盖
        self.set("same@a.com\nsame@a.com", "p1\np2")
        accounts = rainyun.parse_accounts()
        self.assertEqual(len(accounts), 2)
        self.assertEqual(accounts[1][1], "p2")


class ConvertPositionsTests(unittest.TestCase):
    def test_center_coordinates(self):
        matches = [{"bg_rect": (10, 20, 4, 6)}]
        self.assertEqual(ICR.convert_matches_to_positions(matches), [(12.0, 23.0)])

    def test_empty(self):
        self.assertEqual(ICR.convert_matches_to_positions([]), [])


class FakeElement:
    def __init__(self, text):
        self.text = text

    def is_displayed(self):
        return True


class FakeDriver:
    """按选择器文本关键字返回元素的最小 mock。raise_on 使匹配的选择器抛异常。"""

    def __init__(self, texts=(), raise_on=None):
        self.texts = list(texts)
        self.raise_on = raise_on

    def find_elements(self, by, selector):
        if self.raise_on and self.raise_on in selector:
            raise RuntimeError("模拟非法选择器")
        for text in self.texts:
            if text in selector:
                return [FakeElement(text)]
        return []


class FindEarnElementTests(unittest.TestCase):
    def test_find_by_text_a(self):
        element = rainyun.find_earn_element(FakeDriver(["领取奖励"]))
        self.assertIsNotNone(element)
        self.assertEqual(element.text, "领取奖励")

    def test_find_by_text_button(self):
        element = rainyun.find_earn_element(FakeDriver(["签到"]))
        self.assertIsNotNone(element)

    def test_no_match_returns_none(self):
        self.assertIsNone(rainyun.find_earn_element(FakeDriver([])))

    def test_selector_exception_is_swallowed(self):
        self.assertIsNone(rainyun.find_earn_element(FakeDriver(["领取奖励"], raise_on="领取奖励")))


class NotifySendTests(unittest.TestCase):
    def setUp(self):
        self._saved = notify.push_config

    def tearDown(self):
        notify.push_config = self._saved

    def test_no_channel_returns_failed(self):
        notify.push_config = {}
        self.assertEqual(notify.send("t", "c"), "failed")

    def test_console_channel_returns_ok(self):
        notify.push_config = {"CONSOLE": "1"}
        self.assertEqual(notify.send("t", "内容"), "ok")

    def test_empty_content_returns_failed(self):
        notify.push_config = {"CONSOLE": "1"}
        self.assertEqual(notify.send("t", ""), "failed")


class NotifyOneTests(unittest.TestCase):
    def test_one_success(self):
        with patch("notify.requests.get") as mock_get:
            mock_get.return_value.json.return_value = {"hitokoto": "hi", "from": "来源"}
            self.assertEqual(notify.one(), "hi    ----来源")
            # 修复点：one() 必须带 timeout，避免第三方服务挂起阻塞整个通知
            _, kwargs = mock_get.call_args
            self.assertIn("timeout", kwargs)

    def test_one_network_failure_returns_empty(self):
        with patch("notify.requests.get", side_effect=Exception("network down")):
            self.assertEqual(notify.one(), "")


class UnloadIdentityRegressionTests(unittest.TestCase):
    """回归保护：unload 后 TimeoutException 类身份必须保持一致。

    selenium.common.exceptions 不在卸载列表中，实测重新导入后仍是同一对象；
    若未来有人把该子模块加入卸载列表，except TimeoutException 将静默失效。
    """

    def test_timeout_exception_identity_preserved(self):
        modules_before = rainyun.import_selenium_modules()
        timeout_before = modules_before["TimeoutException"]
        rainyun.unload_selenium_modules()
        modules_after = rainyun.import_selenium_modules()
        self.assertIs(timeout_before, modules_after["TimeoutException"])


class MaskUsernameTests(unittest.TestCase):
    """回归：短用户名不得在日志中完整暴露（原实现 ≤6 字符直接回显全文）。"""

    def test_short_username_not_fully_exposed(self):
        self.assertEqual(rainyun.mask_username("ab"), "a***")
        self.assertEqual(rainyun.mask_username("abc"), "a***")
        self.assertEqual(rainyun.mask_username("abcdef"), "a***")

    def test_long_username_masks_middle(self):
        self.assertEqual(rainyun.mask_username("abcdefg"), "abc***efg")
        self.assertEqual(rainyun.mask_username("longuser@example.com"), "lon***com")

    def test_empty(self):
        self.assertEqual(rainyun.mask_username(""), "***")


class GetUrlFromStyleTests(unittest.TestCase):
    def test_normal_style(self):
        self.assertEqual(
            rainyun.get_url_from_style('background-image: url("https://x/y.jpg");'),
            "https://x/y.jpg",
        )

    def test_missing_url_raises_clear_error(self):
        with self.assertRaises(RuntimeError):
            rainyun.get_url_from_style("width: 100px; height: 50px;")

    def test_none_style_raises(self):
        with self.assertRaises(RuntimeError):
            rainyun.get_url_from_style(None)


class DownloadImageBytesTests(unittest.TestCase):
    def test_returns_bytes_on_success(self):
        with patch("requests.get") as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.content = b"\x89PNG-fake"
            self.assertEqual(rainyun.download_image_bytes("https://x/y.jpg"), b"\x89PNG-fake")
            _, kwargs = mock_get.call_args
            self.assertIn("timeout", kwargs)

    def test_returns_none_on_non_200(self):
        with patch("requests.get") as mock_get:
            mock_get.return_value.status_code = 404
            self.assertIsNone(rainyun.download_image_bytes("https://x/y.jpg"))

    def test_returns_none_on_network_error(self):
        with patch("requests.get", side_effect=Exception("boom")):
            self.assertIsNone(rainyun.download_image_bytes("https://x/y.jpg"))


class LoadImageTests(unittest.TestCase):
    def test_valid_bytes(self):
        import cv2
        import numpy as np
        ok, buf = cv2.imencode(".png", np.zeros((10, 12, 3), np.uint8))
        self.assertTrue(ok)
        img = ICR.load_image(buf.tobytes())
        self.assertEqual(img.shape, (10, 12, 3))

    def test_corrupted_bytes_raise_clear_error(self):
        # 原实现返回 None，下游在 None.shape 上报误导性 AttributeError
        with self.assertRaises(ValueError):
            ICR.load_image(b"not-an-image")

    def test_missing_path_raises_clear_error(self):
        with self.assertRaises(ValueError):
            ICR.load_image("definitely/not/exist.jpg")


class ConcurrencySharedPathRegressionTests(unittest.TestCase):
    """回归：验证码图片不得再写入共享固定路径，也不得清空整个 temp 目录。"""

    def test_no_shared_captcha_file_or_temp_wipe(self):
        src = open(rainyun.__file__, encoding="utf-8").read()
        self.assertNotIn('os.listdir("temp")', src)
        self.assertNotIn('"temp/captcha.jpg"', src)
        self.assertNotIn('"temp/sprite.jpg"', src)
        self.assertNotIn("download_image(img1_url", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
