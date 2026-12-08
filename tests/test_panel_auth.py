#!/usr/bin/env python3
"""Panel Basic 认证单元测试（不依赖网络）。"""
import base64
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

os.environ["PANEL_USER"] = "deltrivx"
os.environ["PANEL_PASS"] = "p@ss:word"

import main  # noqa: E402


def hdr(user, pwd):
    return "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


check(main.auth_enabled() is True, "认证应开启")
check(main.check_basic_auth(hdr("deltrivx", "p@ss:word")) is True, "正确凭据应通过")
check(main.check_basic_auth(hdr("deltrivx", "wrong")) is False, "错误密码应拒绝")
check(main.check_basic_auth(hdr("other", "p@ss:word")) is False, "错误用户名应拒绝")
check(main.check_basic_auth("") is False, "空头应拒绝")
check(main.check_basic_auth("Bearer abc") is False, "非 Basic 头应拒绝")
check(main.check_basic_auth("Basic !!!notbase64") is False, "非法 base64 应拒绝")
check(main.auth_exempt("/health") is True, "健康检查免认证")
check(main.auth_exempt("/cb/istoreos") is True, "企微回调免认证")
check(main.auth_exempt("/notify") is True, "中转推送免认证")
check(main.auth_exempt("/") is False, "面板首页需认证")
check(main.auth_exempt("/api/config") is False, "配置接口需认证")

# 未配置账号密码时应关闭认证（向后兼容）
main.PANEL_USER, main.PANEL_PASS = "", ""
check(main.auth_enabled() is False, "空账号应关闭认证")
check(main.check_basic_auth("") is True, "关闭认证时放行")

print("OK panel auth tests passed")
