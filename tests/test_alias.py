#!/usr/bin/env python3
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import main

def check(cond, msg):
    if not cond:
        raise AssertionError(msg)

check(main._normalize_cmd_alias("查流量") == "流量", "alias1")
check(main._normalize_cmd_alias("订阅码") == "Clash二维码", "alias2")
check(main._normalize_cmd_alias("更新") == "检查更新", "alias3")
check(main._normalize_cmd_alias("确认更新") == "确认更新", "alias4")
check(main._is_duplicate_cmd("u_test", "流量", 3.0) is False, "first")
check(main._is_duplicate_cmd("u_test", "流量", 3.0) is True, "second dup")
check(main._is_duplicate_cmd("u_test", "面板", 3.0) is False, "diff cmd")
check(main._is_duplicate_cmd("u_test2", "流量", 3.0) is False, "diff user")
print("OK alias & debounce tests passed")
