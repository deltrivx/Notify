"""3X-UI 模块测试。"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import projects, xui_client  # noqa: E402


class MockXUIHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if "panel/api/clients/lastOnline" in self.path:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps({"success": True, "obj": {"alice": int(time.time() * 1000)}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        if "panel/api/server/status" in self.path:
            body = json.dumps({
                "success": True,
                "obj": {
                    "panelVersion": "3.10.2",
                    "uptime": 864000,
                    "netTraffic": {"sent": 1000000000, "recv": 2000000000}
                }
            }).encode("utf-8")
        elif "panel/api/inbounds/list" in self.path:
            body = json.dumps({
                "success": True,
                "obj": [
                    {"remark": "vless-reality", "protocol": "vless", "port": 443, "up": 1024 * 1024 * 100, "down": 1024 * 1024 * 500, "total": 0, "enable": True, "clientStats": [{"email": "u1"}], "settings": '{"clients":[{"id":"secret-uuid-1234"}]}'},
                    {"remark": "hy2", "protocol": "hysteria2", "port": 8443, "up": 1024 * 1024 * 50, "down": 1024 * 1024 * 150, "total": 1024 * 1024 * 1024, "enable": False, "clientStats": []},
                ]
            }).encode("utf-8")
        elif "panel/api/clients/list" in self.path:
            body = json.dumps({
                "success": True,
                "obj": [
                    {
                        "email": "alice", "enable": True, "uuid": "secret-uuid-1234", "password": "top-secret-pw",
                        "subId": "sub-secret-999", "privateKey": "private-key-xyz",
                        "traffic": {"up": 1024 * 1024 * 10, "down": 1024 * 1024 * 20, "total": 1024 * 1024 * 1024 * 10, "expiryTime": 0},
                    }
                ]
            }).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestXUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), MockXUIHandler)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_xui_commands(self):
        proj = {
            "name": "3x-ui",
            "kind": "3x-ui",
            "source_type": "http",
            "source_path": f"http://127.0.0.1:{self.port}/deltrivx/",
            "token": "mock-token",
            "commands": {
                "状态": "面板运行状态",
                "流量": "各入站代理流量",
                "面板": "版本与入站数",
                "help": "本帮助",
            }
        }

        # 测试 help
        out = projects.run_query(proj, "help")
        self.assertIn("【3X-UI 可用指令】", out)

        # 测试 状态
        out = projects.run_query(proj, "状态")
        self.assertIn("【3X-UI 状态】", out)
        self.assertIn("10天", out)

        # 测试 流量
        out = projects.run_query(proj, "流量")
        self.assertIn("【3X-UI 流量】", out)
        self.assertIn("vless-reality", out)
        self.assertIn("[停用]", out)

        # 测试 面板
        out = projects.run_query(proj, "面板")
        self.assertIn("【3X-UI 面板】", out)
        self.assertIn("3.10.2", out)
        self.assertIn("入站数量：2", out)

        # 测试 系统流量 指令
        out = projects.run_query(proj, "系统流量")
        self.assertIn("【VPS 系统流量】", out)
        self.assertIn("本月已用", out)
        self.assertIn("2.93 TB", out)

        # 测试 客户端用量（含严格脱敏校验）
        out = projects.run_query(proj, "客户端用量")
        self.assertIn("【3X-UI 客户端用量】", out)
        self.assertIn("alice", out)
        for leak in ("secret-uuid-1234", "top-secret-pw", "sub-secret-999", "private-key-xyz"):
            self.assertNotIn(leak, out)

        # 测试 入站详情（含严格脱敏校验）
        out = projects.run_query(proj, "入站详情")
        self.assertIn("【3X-UI 入站详情】", out)
        self.assertIn("vless :443", out)
        self.assertIn("停用", out)
        self.assertNotIn("secret-uuid-1234", out)

        # 测试 流量排行（应排序正确且无敏感字段）
        out = projects.run_query(proj, "流量排行")
        self.assertIn("【3X-UI 流量排行】", out)
        self.assertLess(out.index("vless-reality"), out.index("hy2"))
        self.assertNotIn("secret-uuid-1234", out)

        # 测试 在线活动（含 lastOnline 映射且无敏感字段）
        out = projects.run_query(proj, "在线活动")
        self.assertIn("【3X-UI 在线活动】", out)
        self.assertIn("alice", out)
        for leak in ("secret-uuid-1234", "top-secret-pw", "sub-secret-999"):
            self.assertNotIn(leak, out)


if __name__ == "__main__":
    unittest.main()
