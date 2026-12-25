#!/usr/bin/env python3
"""二维码本地生成测试（segno 纯 Python，无需联网）。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import main  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


png = main.make_qr_png_bytes("https://example.com/sub/clash-test")
check(png[:8] == b"\x89PNG\r\n\x1a\n", "输出应为合法 PNG 文件头")
check(len(png) > 200, "二维码 PNG 内容过小")
print("OK qr png test passed, bytes =", len(png))
