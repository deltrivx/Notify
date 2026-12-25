"""Notify 主入口。

职责：
  1. 管理界面（:8188）—— 真正的交互面板（填表单保存，保存后热重载生效）
  2. 为每个项目起一个指令服务线程（监听各自 port，处理 POST /exec）
  3. 提供 /notify，把通知转发到中转服务（RELAY_HOST:RELAY_PORT/notify）

所有数据源只读，不写回原容器。
"""
from __future__ import annotations

import base64
import html as _html
import io
import json
import os
import re as _re
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import yaml
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

import config_store
import projects
import ui
import wecom_crypto
import xui_client

app = FastAPI(title="Notify")

MANAGE_PORT = int(os.environ.get("MANAGE_PORT", "8188"))

# ── 管理面板登录（HTTP Basic）────────────────────────────────────────────
# PANEL_USER / PANEL_PASS 任一为空则不启用认证（保持旧行为，向后兼容）。
PANEL_USER = os.environ.get("PANEL_USER", "").strip()
PANEL_PASS = os.environ.get("PANEL_PASS", "")

# 免认证路径：健康检查、企微回调（自身有签名/AES 校验）、中转推送（自身有 relay token）
_AUTH_EXEMPT_PATHS = {"/health", "/notify"}
_AUTH_EXEMPT_PREFIXES = ("/cb/", "/bot")


def auth_enabled() -> bool:
    return bool(PANEL_USER and PANEL_PASS)


def auth_exempt(path: str) -> bool:
    return path in _AUTH_EXEMPT_PATHS or path.startswith(_AUTH_EXEMPT_PREFIXES)


def check_basic_auth(header: str) -> bool:
    """校验 Authorization 头是否为合法的 Basic 凭据（常量时间比较）。"""
    if not auth_enabled():
        return True
    if not header or header[:6].lower() != "basic ":
        return False
    try:
        raw = base64.b64decode(header[6:].strip()).decode("utf-8")
    except Exception:  # noqa: BLE001
        return False
    user, _, pwd = raw.partition(":")
    return constant_time_eq(user, PANEL_USER) and constant_time_eq(pwd, PANEL_PASS)


# 运行中的项目指令服务（热重载用：停止旧的、按新配置重启，不重启容器
_servers: dict = {}
_servers_lock = threading.Lock()


def cfg():
    return config_store.load()


def constant_time_eq(a: str, b: str) -> bool:
    if len(a) != len(b):
        return False
    r = 0
    for x, y in zip(a, b):
        r |= ord(x) ^ ord(y)
    return r == 0


def _parse_yaml_map(text: str) -> dict:
    """把 YAML 文本框内容解析成 dict（空则返回 {}）。"""
    t = (text or "").strip()
    if not t:
        return {}
    try:
        data = yaml.safe_load(t)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _stop_all_servers() -> None:
    """停止所有项目指令服务（热重载用）。

    先 shutdown() 让 serve_forever 线程退出，再 server_close() 释放监听 socket。
    配合 allow_reuse_address，端口可立即重新绑定。
    """
    with _servers_lock:
        for name, srv in list(_servers.items()):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        _servers.clear()


# ────────────────────────── 项目指令服务 ──────────────────────────


class ExecHandler(BaseHTTPRequestHandler):
    """处理 VPS 经 frp 隧道转来的指令：POST /exec"""

    project: dict = {}
    token: str = ""

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    def _send(self, code: int, text: str):
        # VPS 侧各 cb 用 json.loads(...) 后取 result 字段。
        # 之前直接返回纯文本(text/plain)，VPS json.loads 会抛异常 -> 走进 except，
        # 企微最终收到的是「指令执行失败」。必须返回 JSON 才能对齐现有链路。
        payload = json.dumps({"ok": code == 200, "result": text}, ensure_ascii=False)
        body = payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            self._send(400, "bad request")
            return

        # 必须用 self（绑定子类注入的 token），不能引用基类 ExecHandler.token
        # —— 基类默认是空串，会导致「正确 token 也被拒」
        if not constant_time_eq(str(data.get("token", "")), self.token):
            self._send(403, "forbidden")
            return

        cmd = str(data.get("cmd", "") or "help").strip()
        try:
            # 同理，用 self.project 而非基类空 dict
            out = projects.run_query(self.project, cmd)
        except Exception as exc:  # noqa: BLE001
            out = f"执行失败: {exc}"
        self._send(200, out)

    def do_GET(self):  # noqa: N802
        self._send(200, "notify exec endpoint")


def start_project_server(project: dict, token: str):
    """启动一个项目的指令服务并记录到 _servers（热重载用）。"""
    port = project.get("port")
    if not port:
        return None

    name = project.get("name", "?")
    with _servers_lock:
        if name in _servers:
            return _servers[name]

    handler = type(
        "BoundExecHandler",
        (ExecHandler,),
        {"project": project, "token": token},
    )
    try:
        # allow_reuse_address：避免重启时 TIME_WAIT 导致端口占用失败
        HTTPServer.allow_reuse_address = True
        srv = HTTPServer(("0.0.0.0", int(port)), handler)
    except OSError as exc:
        print(f"[notify] 项目 {name} 端口 {port} 启动失败: {exc}", flush=True)
        return None
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    with _servers_lock:
        _servers[name] = srv
    print(f"[notify] 项目 {name} 监听 :{port}", flush=True)
    return srv


def apply_config() -> None:
    """按当前配置重启所有项目服务（热重载）。"""
    c = cfg()
    gtoken = str(c.get("global", {}).get("relay_push_token", "") or "")
    enabled = bool(c.get("global", {}).get("enable_cmd", True))
    _stop_all_servers()
    if not enabled:
        print("[notify] 交互总开关关闭，不起项目指令服务", flush=True)
        return
    for project in c.get("projects", []):
        issues = projects.validate(project)
        if issues:
            print(
                "[notify] 跳过项目 %s: %s" % (project.get("name"), "; ".join(issues)),
                flush=True,
            )
            continue
        # 项目级 token 覆盖全局（不同项目可能用不同令牌）
        token = str(project.get("token") or gtoken)
        start_project_server(project, token)


# ────────────────────────── 管理面板 ──────────────────────────


@app.middleware("http")
async def panel_auth_middleware(request: Request, call_next):
    """管理面板与 /api/* 需 Basic 认证；回调与健康检查放行。"""
    if not auth_enabled() or auth_exempt(request.url.path):
        return await call_next(request)
    if check_basic_auth(request.headers.get("authorization", "")):
        return await call_next(request)
    return Response(
        "需要登录：请提供管理面板用户名与密码。\n",
        status_code=401,
        media_type="text/plain; charset=utf-8",
        headers={"WWW-Authenticate": 'Basic realm="Notify", charset="UTF-8"'},
    )


@app.get("/health")
def health():
    return {"ok": True, "service": "notify"}


@app.get("/", response_class=HTMLResponse)
def index():
    """真正的交互面板：表单 + 项目卡片，不是 API 说明。"""
    return ui.render(cfg())


@app.get("/api/config")
def api_config():
    c = cfg()
    safe = json.loads(json.dumps(c))
    tok = safe.get("global", {}).get("relay_push_token", "")
    safe["global"]["relay_push_token"] = f"<set:{len(tok)}>" if tok else "<unset>"
    return safe


@app.post("/api/global")
async def api_global(request: Request):
    """保存全局设置并热重载（令牌留空=保持不变）。"""
    body = await _json_or_form(request)
    c = cfg()
    g = c.setdefault("global", {})
    for key in ("relay_host", "wecom_corpid", "wecom_agentid", "min_importance",
                "language", "timezone"):
        if key in body and str(body[key]).strip():
            g[key] = str(body[key]).strip()
    # 令牌类：留空 或 纯星号 = 保持不变（面板用 *** 表示已配置，不能把星号当成真值存进去）
    for key in ("relay_push_token", "wecom_secret"):
        if key in body:
            raw = str(body.get(key) or "").strip()
            if raw and not raw.startswith("<set:") and set(raw) != {"*"}:
                g[key] = raw
    if "relay_port" in body:
        raw = str(body["relay_port"]).strip()
        if raw.isdigit():
            g["relay_port"] = int(raw)
    for key in ("enable_notify", "enable_cmd"):
        if key in body:
            raw = str(body[key]).strip().lower()
            g[key] = raw in ("1", "true", "yes", "on")
    config_store.save(c)
    apply_config()  # 热重载
    return {"ok": True, "reloaded": True}


@app.post("/api/projects")
async def api_projects_add(request: Request):
    """新增/更新项目（按 name 幂等）并热重载。"""
    body = await _json_or_form(request)
    name = str(body.get("name", "")).strip()
    if not name:
        return JSONResponse({"ok": False, "error": "缺少项目名"}, status_code=400)

    port_raw = str(body.get("port") or "").strip()
    # 命令：优先用 YAML 文本框；无则给默认
    cmds = _parse_yaml_map(body.get("commands_yaml", ""))
    if not cmds:
        cmds = {"状态": "查询", "帮助": "列出指令", "help": "列出指令"}
    project = {
        "name": name,
        "kind": str(body.get("kind", "") or "").strip() or "custom",
        "source_type": str(body.get("source_type", "") or "none").strip(),
        "source_path": str(body.get("source_path", "") or "").strip(),
        "commands": cmds,
    }
    qs = _parse_yaml_map(body.get("queries_yaml", ""))
    if qs:
        project["queries"] = qs
    tok_raw = str(body.get("token") or "").strip()
    # 面板用 *** 表示「已配置、保持不变」，不能把星号当真值存进去
    if tok_raw and set(tok_raw) != {"*"}:
        project["token"] = tok_raw
    project["port"] = int(port_raw) if port_raw.isdigit() else None

    issues = projects.validate(project)
    if issues:
        return JSONResponse({"ok": False, "error": "; ".join(issues)}, status_code=400)

    c = cfg()
    # 保留原有项目级令牌（若本次留空）
    old = next((p for p in c.get("projects", []) if p.get("name") == name), None)
    if old and not tok_raw and old.get("token"):
        project["token"] = old["token"]
    if old:
        for _k in ("sub_url", "sub_url_general", "enter_agent_card", "report_card", "daily_sys_report", "updater_url", "updater_token"):
            if _k not in project and old.get(_k) is not None:
                project[_k] = old[_k]

    config_store.upsert_project(c, project)
    config_store.save(c)
    apply_config()
    return {"ok": True, "project": name, "reloaded": True}


@app.post("/api/projects/delete")
async def api_projects_del(request: Request):
    body = await _json_or_form(request)
    name = str(body.get("name", "")).strip()
    if not name:
        return JSONResponse({"ok": False, "error": "缺少项目名"}, status_code=400)
    c = cfg()
    config_store.remove_project(c, name)
    config_store.save(c)
    apply_config()
    return {"ok": True, "removed": name, "reloaded": True}


@app.post("/api/test")
async def api_test(request: Request):
    """在不改动配置的前提下试跑一条指令（验证数据源与 SQL 是否可用）。"""
    body = await _json_or_form(request)
    name = str(body.get("name", "")).strip()
    if not name:
        return JSONResponse({"ok": False, "error": "缺少项目名"}, status_code=400)
    c = cfg()
    p = next((x for x in c.get("projects", []) if x.get("name") == name), None)
    if not p:
        return JSONResponse({"ok": False, "error": "项目不存在"}, status_code=404)
    cmd = str(body.get("test_cmd") or "help").strip() or "help"
    # 用表单里的临时值构造（不落库）便于调试
    tmp = dict(p)
    for k in ("source_type", "source_path"):
        if body.get(k):
            tmp[k] = str(body[k]).strip()
    cmds = _parse_yaml_map(body.get("commands_yaml", ""))
    if cmds:
        tmp["commands"] = cmds
    qs = _parse_yaml_map(body.get("queries_yaml", ""))
    if qs:
        tmp["queries"] = qs
    return {"ok": True, "result": projects.run_query(tmp, cmd)}


@app.post("/api/reload")
async def api_reload():
    apply_config()
    return {"ok": True, "reloaded": True}


# ────────────────────────── 企业微信出站发信 ──────────────────────────

_wecom_tokens: dict = {}
_wecom_tokens_lock = threading.Lock()


async def get_wecom_token(corpid: str, secret: str, proxy: str = "") -> str:
    now = time.time()
    key = f"{corpid}:{secret}"
    with _wecom_tokens_lock:
        tinfo = _wecom_tokens.get(key)
        if tinfo and tinfo.get("exp", 0) > now + 120:
            return tinfo.get("token", "")

    base_url = (proxy or "https://qyapi.weixin.qq.com").rstrip("/")
    url = f"{base_url}/cgi-bin/gettoken?corpid={urllib.parse.quote(corpid)}&corpsecret={urllib.parse.quote(secret)}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url)
        data = resp.json()

    if data.get("errcode") != 0 or not data.get("access_token"):
        raise RuntimeError(f"gettoken 失败: {data}")

    token = data["access_token"]
    exp = now + int(data.get("expires_in", 7200))
    with _wecom_tokens_lock:
        _wecom_tokens[key] = {"token": token, "exp": exp}
    return token


def _record_ddns(text: str) -> None:
    """把 DDNS-GO webhook 推送的内容落库，供交互查询。"""
    import re as _re
    import sqlite3
    path = os.path.join(os.environ.get("DATA_DIR", "/data"), "ddns.db")
    conn = sqlite3.connect(path, timeout=5)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ddns_records ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, content TEXT,"
            " domain TEXT, ip TEXT, result TEXT)"
        )
        for col in ("domain", "ip", "result"):
            try:
                conn.execute("ALTER TABLE ddns_records ADD COLUMN %s TEXT" % col)
            except Exception:  # noqa: BLE001
                pass

        def _g(key):
            m = _re.search(key + r"\s*[:：]?\s*(\S+)", text, _re.I)
            return m.group(1).strip() if m else ""

        conn.execute(
            "INSERT INTO ddns_records (ts, content, domain, ip, result) VALUES (?, ?, ?, ?, ?)",
            (time.strftime("%Y-%m-%d %H:%M:%S"), text, _g("域名"), _g("IPv6"), _g("结果")),
        )
        conn.execute(
            "DELETE FROM ddns_records WHERE id NOT IN "
            "(SELECT id FROM ddns_records ORDER BY id DESC LIMIT 200)"
        )
        conn.commit()
    finally:
        conn.close()


async def send_wecom_text(corpid: str, secret: str, agentid: int, touser: str, text: str, proxy: str = "") -> dict:
    token = await get_wecom_token(corpid, secret, proxy)
    base_url = (proxy or "https://qyapi.weixin.qq.com").rstrip("/")
    url = f"{base_url}/cgi-bin/message/send?access_token={token}"
    payload = {
        "touser": touser,
        "msgtype": "text",
        "agentid": agentid,
        "text": {"content": text},
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, json=payload)
        return resp.json()


# ── 企业微信富交互：按钮交互卡片 / 图片消息 / 卡片更新 ──────────────────────
def _default_card_buttons() -> list[dict]:
    """默认按钮（key 对应 xui_client 支持的查询指令）。"""
    return [
        {"text": "查流量", "style": 1, "key": "流量"},
        {"text": "客户端", "style": 1, "key": "客户端用量"},
        {"text": "二维码", "style": 2, "key": "二维码"},
    ]


def _split_text_for_wecom(text: str, max_bytes: int = 1900) -> list[str]:
    """按 UTF-8 字节上限按行分段（尽量让正常报告一条发完）。"""
    raw = str(text or "")
    if len(raw.encode("utf-8")) <= max_bytes:
        return [raw]
    out: list[str] = []
    cur = ""
    for line in raw.splitlines():
        cand = (cur + "\n" + line) if cur else line
        if len(cand.encode("utf-8")) > max_bytes:
            if cur:
                out.append(cur)
            while len(line.encode("utf-8")) > max_bytes:
                part = line.encode("utf-8")[:max_bytes]
                while True:
                    try:
                        s_part = part.decode("utf-8")
                        break
                    except UnicodeDecodeError:
                        part = part[:-1]
                out.append(s_part)
                line = line[len(s_part):]
            cur = line
        else:
            cur = cand
    if cur:
        out.append(cur)
    return out or [raw]


async def send_wecom_card(
    corpid: str,
    secret: str,
    agentid: int,
    touser: str,
    title: str,
    body_text: str,
    buttons: list[dict] | None = None,
    proxy: str = "",
    source_desc: str = "3X-UI",
    also_full_text: bool = True,
) -> dict:
    """发送按钮交互型模板卡片（button_interaction）。失败自动回退纯文本，保证消息不丢。"""
    body_clean = str(body_text or "").strip()
    # sub_title_text 官方建议不超过 112 字
    summary = body_clean if len(body_clean) <= 108 else body_clean[:106] + "…"
    card: dict = {
        "card_type": "button_interaction",
        "source": {"desc": source_desc, "desc_color": 1},
        "main_title": {"title": str(title or "3X-UI 通知")[:32]},
        "task_id": f"t{int(time.time())}{uuid.uuid4().hex[:10]}",
        "button_list": (buttons if buttons is not None else _default_card_buttons())[:6],
    }
    if summary:
        card["sub_title_text"] = summary
    elif card["main_title"].get("title"):
        pass

    payload = {
        "touser": touser,
        "msgtype": "template_card",
        "agentid": agentid,
        "template_card": card,
    }
    res: dict = {}
    try:
        token = await get_wecom_token(corpid, secret, proxy)
        base_url = (proxy or "https://qyapi.weixin.qq.com").rstrip("/")
        url = f"{base_url}/cgi-bin/message/send?access_token={token}"
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(url, json=payload)
            res = resp.json()
    except Exception as exc:  # noqa: BLE001
        print(f"[notify] 卡片发送异常，回退纯文本: {exc}", flush=True)
        res = {"errcode": -1, "errmsg": str(exc)}

    if res.get("errcode") != 0:
        print(f"[notify] 卡片发送失败回退纯文本: {res}", flush=True)
        return await send_wecom_text(corpid, secret, agentid, touser, body_clean or str(title), proxy)

    # 卡片正文为摘要时，补发完整详情文本（不改变按钮卡片的可读性）
    if also_full_text and body_clean and len(body_clean) > 108:
        await send_wecom_text(corpid, secret, agentid, touser, body_clean, proxy)
    return res


async def update_wecom_card_button(
    corpid: str,
    secret: str,
    agentid: int,
    touser: str,
    response_code: str,
    replace_name: str = "已处理 ✓",
    proxy: str = "",
) -> dict:
    """用回调 ResponseCode 将卡片按钮更新为不可点击/提示文案（一次性 code）。"""
    if not response_code:
        return {"errcode": -1, "errmsg": "no response_code"}
    token = await get_wecom_token(corpid, secret, proxy)
    base_url = (proxy or "https://qyapi.weixin.qq.com").rstrip("/")
    url = f"{base_url}/cgi-bin/message/update_template_card?access_token={token}"
    payload: dict = {
        "agentid": agentid,
        "response_code": response_code,
        "button": {"replace_name": str(replace_name)[:16]},
    }
    if touser and touser != "@all":
        payload["userids"] = [touser]
        payload["atall"] = 0
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json=payload)
        return resp.json()


async def send_wecom_image_bytes(
    corpid: str,
    secret: str,
    agentid: int,
    touser: str,
    png_bytes: bytes,
    filename: str = "qr.png",
    proxy: str = "",
) -> dict:
    """上传临时图片素材并发送图片消息。"""
    token = await get_wecom_token(corpid, secret, proxy)
    base_url = (proxy or "https://qyapi.weixin.qq.com").rstrip("/")
    upload_url = f"{base_url}/cgi-bin/media/upload?access_token={token}&type=image"
    async with httpx.AsyncClient(timeout=25.0) as client:
        up = await client.post(
            upload_url,
            files={"media": (filename, png_bytes, "image/png")},
        )
        up_data = up.json()
    mid = up_data.get("media_id")
    if up_data.get("errcode", 0) != 0 or not mid:
        raise RuntimeError(f"图片素材上传失败: {up_data}")

    payload = {
        "touser": touser,
        "msgtype": "image",
        "agentid": agentid,
        "image": {"media_id": mid},
    }
    url = f"{base_url}/cgi-bin/message/send?access_token={token}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, json=payload)
        return resp.json()


def make_qr_png_bytes(content: str) -> bytes:
    """使用纯 Python segno 本地生成二维码 PNG，不上传任何外部二维码服务。"""
    import segno

    qr = segno.make(content, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=8, border=4)
    return buf.getvalue()


_CMD_ALIAS = {
    "运行状态": "状态", "查状态": "状态", "运行": "状态",
    "面板信息": "面板", "查流量": "流量", "入站流量": "流量",
    "排行": "流量排行", "用量": "客户端用量", "客户端": "客户端用量",
    "在线": "在线活动", "订阅码": "Clash二维码", "Clash码": "Clash二维码",
    "通用码": "通用二维码", "更新": "检查更新", "检查版本": "检查更新",
    "升级3x-ui": "更新3x-ui", "在线更新": "更新3x-ui",
    "流量校准": "校准流量", "重置流量基准": "校准流量",
}

_update_pending: dict[str, dict] = {}
_update_pending_lock = threading.Lock()
_last_cmd_seen: dict[tuple, float] = {}
_cmd_seen_lock = threading.Lock()


def _normalize_cmd_alias(cmd: str) -> str:
    s = (cmd or "").strip()
    return _CMD_ALIAS.get(s, s)


def _is_duplicate_cmd(user: str, cmd: str, window_sec: float = 3.0) -> bool:
    now = time.time()
    key = (user, cmd)
    with _cmd_seen_lock:
        last = _last_cmd_seen.get(key, 0)
        if last and now - last < window_sec:
            return True
        _last_cmd_seen[key] = now
        if len(_last_cmd_seen) > 500:
            for k in [k for k, v in _last_cmd_seen.items() if now - v > 60]:
                _last_cmd_seen.pop(k, None)
        return False


async def _call_updater(proj: dict, path: str, body: dict, timeout_sec: float) -> dict:
    updater_url = str((proj or {}).get("updater_url", "")).strip().rstrip("/")
    updater_token = str((proj or {}).get("updater_token", "")).strip()
    if not updater_url or not updater_token:
        raise RuntimeError("项目未配置更新代理（updater_url / updater_token）")
    async with httpx.AsyncClient(timeout=timeout_sec) as client:
        r = await client.post(updater_url + path, json=body, headers={"Authorization": f"Bearer {updater_token}"})
        return r.json()


async def _dispatch_callback_reply(
    corpid: str,
    secret: str,
    agentid: int,
    from_user: str,
    proxy: str,
    proj: dict,
    cmd: str,
    response_code: str = "",
    is_card_event: bool = False,
    is_enter: bool = False,
) -> None:
    """异步回调回复统一处理：普通文本、卡片按钮事件、二维码图片、订阅链接、进入应用状态卡。"""
    cmd_clean = _normalize_cmd_alias(cmd or "")
    if not is_enter and cmd_clean not in ("确认更新", "取消更新"):
        if _is_duplicate_cmd(from_user, cmd_clean):
            print(f"[notify] 防抖忽略 3 秒内重复指令: {cmd_clean}", flush=True)
            return
    # 原卡片先反馈按钮状态（不阻断结果推送）
    if response_code:
        try:
            ur = await update_wecom_card_button(corpid, secret, agentid, from_user, response_code, "已响应 ✓", proxy)
            if ur.get("errcode") != 0:
                print(f"[notify] 更新卡片按钮返回: {ur}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] 更新卡片按钮异常: {exc}", flush=True)

    is_clash_qr = cmd_clean in ("二维码", "Clash二维码", "Clash码", "订阅二维码", "qr", "QR")
    is_gen_qr = cmd_clean in ("通用二维码", "通用码", "general-qr")
    if is_clash_qr or is_gen_qr:
        if is_clash_qr:
            sub_url = str((proj or {}).get("sub_url", "")).strip()
            caption = "↑ Clash / Mihomo 订阅二维码（适用 Clash Verge、Stash、OpenClash 等）"
            fname = "clash-sub-qr.png"
        else:
            sub_url = str((proj or {}).get("sub_url_general", "")).strip() or str((proj or {}).get("sub_url", "")).strip()
            caption = "↑ 通用 base64 订阅二维码（适用 v2rayNG 等；纯 Clash 客户端请扫 Clash 码）"
            fname = "general-sub-qr.png"
        if not sub_url:
            await send_wecom_text(corpid, secret, agentid, from_user, "未配置订阅链接（项目 sub_url）。", proxy)
            return
        try:
            png = make_qr_png_bytes(sub_url)
            ir = await send_wecom_image_bytes(corpid, secret, agentid, from_user, png, fname, proxy)
            print(f"[notify] {'Clash' if is_clash_qr else '通用'}二维码发送结果: {ir}", flush=True)
            await send_wecom_text(corpid, secret, agentid, from_user, caption, proxy)
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] 二维码发送失败回退文本: {exc}", flush=True)
            await send_wecom_text(corpid, secret, agentid, from_user, f"二维码生成/发送失败，备用订阅链接：\n{sub_url}", proxy)
        return

    if cmd_clean in ("订阅链接", "sub", "订阅"):
        sub_url = str((proj or {}).get("sub_url", "")).strip()
        sub_general = str((proj or {}).get("sub_url_general", "")).strip()
        if not sub_url and not sub_general:
            await send_wecom_text(corpid, secret, agentid, from_user, "未配置订阅链接（项目 sub_url）。", proxy)
            return
        parts = ["【3X-UI 订阅地址】"]
        if sub_url:
            parts.append(f"Clash / Mihomo / OpenClash 专用：\n{sub_url}")
        if sub_general:
            parts.append(f"通用 base64（v2rayNG 等，勿填 Clash）：\n{sub_general}")
        out_sub = "\n\n".join(parts)
        print("[notify] reply 订阅链接 -> 已发送订阅地址", flush=True)
        await send_wecom_text(corpid, secret, agentid, from_user, out_sub, proxy)
        return

    if cmd_clean in ("更新3x-ui", "更新面板"):
        try:
            vdata = await _call_updater(proj, "/version", {}, 25)
            if not vdata.get("ok"):
                await send_wecom_text(corpid, secret, agentid, from_user, f"查询更新失败：{vdata.get('error')}", proxy)
                return
            cur = str(vdata.get("current_version"))
            lat = str(vdata.get("latest_version"))
            if not vdata.get("update_available"):
                await send_wecom_text(corpid, secret, agentid, from_user, f"【3X-UI 更新】\n当前已是最新版本（{cur}），无需更新。\n最新版本：{lat}", proxy)
                return
            with _update_pending_lock:
                _update_pending[from_user] = {"version": lat, "expire": time.time() + 60}
            msg = (
                "⚠️ 3x-ui 更新确认\n"
                f"当前版本：{cur}\n目标版本：{lat}\n"
                "更新期间代理会短暂中断约 10～20 秒，已开启自动备份，失败会自动回滚。\n"
                "请在 60 秒内发送「确认更新」执行，或发送「取消更新」放弃。"
            )
            await send_wecom_text(corpid, secret, agentid, from_user, msg, proxy)
        except Exception as exc:  # noqa: BLE001
            await send_wecom_text(corpid, secret, agentid, from_user, f"更新检查异常：{exc}", proxy)
        return

    if cmd_clean == "确认更新":
        with _update_pending_lock:
            pend = _update_pending.pop(from_user, None)
        if not pend or pend.get("expire", 0) < time.time():
            await send_wecom_text(corpid, secret, agentid, from_user, "没有待确认的更新任务（或已超过 60 秒），请先发送「更新3x-ui」。", proxy)
            return
        target = str(pend["version"])
        await send_wecom_text(corpid, secret, agentid, from_user, f"开始更新 3x-ui 到 {target}，请稍候（备份、拉镜像、重建与健康检查中）…", proxy)
        try:
            res_u = await _call_updater(proj, "/update", {"version": target}, 360)
        except Exception as exc:  # noqa: BLE001
            await send_wecom_text(corpid, secret, agentid, from_user, f"更新请求异常：{exc}", proxy)
            return
        if res_u.get("ok"):
            msg = (
                "✅ 3x-ui 更新完成！\n"
                f"{res_u.get('from_version')} → {res_u.get('to_version')}\n"
                f"耗时：{res_u.get('duration_sec')} 秒\n"
                "面板、订阅与 Xray 已恢复健康运行。"
            )
        elif res_u.get("rolled_back"):
            msg = f"❌ 3x-ui 更新失败（已自动回滚）\n原因：{res_u.get('error')}"
        else:
            msg = f"❌ 3x-ui 更新未执行成功\n原因：{res_u.get('error')}"
        await send_wecom_text(corpid, secret, agentid, from_user, msg, proxy)
        return

    if cmd_clean == "取消更新":
        with _update_pending_lock:
            removed = _update_pending.pop(from_user, None)
        msg = "已取消本次 3x-ui 更新。" if removed else "当前没有待确认的更新任务。"
        await send_wecom_text(corpid, secret, agentid, from_user, msg, proxy)
        return

    if cmd_clean == "校准流量":
        if not proj:
            await send_wecom_text(corpid, secret, agentid, from_user, "未找到关联的项目实例。", proxy)
            return
        try:
            out_c = xui_client.recalibrate_baseline(proj)
        except Exception as exc:  # noqa: BLE001
            out_c = f"流量校准失败：{exc}"
        print("[notify] reply 校准流量", flush=True)
        await send_wecom_text(corpid, secret, agentid, from_user, out_c, proxy)
        return

    if not proj:
        out = "未找到关联的项目实例"
    else:
        out = projects.run_query(proj, cmd_clean or "帮助")
        out = _apply_template(proj, out)
    print("[notify] reply " + str(cmd_clean) + " -> " + out.replace(chr(10), " | ")[:240], flush=True)

    if is_enter or (is_card_event and len(out) <= 108 and out.startswith("【3X-UI 状态】")):
        title = "3X-UI 运行概览" if is_enter else cmd_clean[:30]
        await send_wecom_card(corpid, secret, agentid, from_user, title, out, _default_card_buttons(), proxy, also_full_text=False)
    else:
        await send_wecom_text(corpid, secret, agentid, from_user, out, proxy)


def _find_app_config(app_name: str) -> dict:
    c = cfg()
    return c.get("global", {}).get("wecom", {}).get("apps", {}).get(app_name, {})


def _find_project_for_app(app_name: str) -> dict:
    c = cfg()
    for p in c.get("projects", []):
        if p.get("app") == app_name or p.get("name") == app_name:
            return p
    return {}


# ────────────────────────── 企微回调路由 ──────────────────────────


@app.get("/cb/{app_name}")
async def wecom_callback_verify(app_name: str, request: Request):
    """企微接收消息 URL 验证（GET echostr）。"""
    params = request.query_params
    msg_signature = params.get("msg_signature", "")
    timestamp = params.get("timestamp", "")
    nonce = params.get("nonce", "")
    echostr = params.get("echostr", "")

    app_conf = _find_app_config(app_name)
    token = app_conf.get("token", "")
    aes_key = app_conf.get("aes_key", "")

    if not (token and aes_key):
        return PlainTextResponse("app not configured", status_code=404)

    if not wecom_crypto.verify_signature(token, timestamp, nonce, echostr, msg_signature):
        return PlainTextResponse("signature mismatch", status_code=403)

    try:
        plain_text, _ = wecom_crypto.decrypt_message(aes_key, echostr)
        return PlainTextResponse(plain_text)
    except Exception as exc:
        return PlainTextResponse(f"decrypt failed: {exc}", status_code=400)


def _apply_template(project: dict, text: str) -> str:
    """Wrap query result into the standard notification style."""
    if str(project.get("template", "")).strip().lower() not in {"telegram", "std", "wecom"}:
        return text
    import datetime as _dt

    src = str(text).splitlines()
    title = str(project.get("name", "")).strip() or "NOTIFY"
    body = src
    if src and src[0].startswith("【") and src[0].endswith("】"):
        title = src[0][1:-1].strip() or title
        body = src[1:]
    try:
        from zoneinfo import ZoneInfo

        now = _dt.datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:  # noqa: BLE001
        now = _dt.datetime.now()
    out = ["【" + title + "】", "----", now.strftime("%Y-%m-%d %H:%M")]
    for line in body:
        line = line.strip()
        if line:
            out.append("    " + line)
    return chr(10).join(out)


@app.post("/cb/{app_name}")
async def wecom_callback_message(app_name: str, request: Request):
    """企微接收消息与事件回调（POST 加密 XML）。"""
    params = request.query_params
    msg_signature = params.get("msg_signature", "")
    timestamp = params.get("timestamp", "")
    nonce = params.get("nonce", "")

    app_conf = _find_app_config(app_name)
    token = app_conf.get("token", "")
    aes_key = app_conf.get("aes_key", "")
    corpid = cfg().get("global", {}).get("wecom_corpid") or app_conf.get("corpid", "")
    secret = app_conf.get("secret", "")
    agentid = int(app_conf.get("agentid", 0))
    proxy = cfg().get("global", {}).get("wecom", {}).get("proxy", "")

    if not (token and aes_key):
        return PlainTextResponse("app not configured", status_code=404)

    raw_body = await request.body()
    try:
        root = ET.fromstring(raw_body.decode("utf-8"))
        encrypt_b64 = root.findtext("Encrypt") or ""
    except Exception:
        encrypt_b64 = ""

    if not encrypt_b64:
        return PlainTextResponse("missing Encrypt", status_code=400)

    if not wecom_crypto.verify_signature(token, timestamp, nonce, encrypt_b64, msg_signature):
        return PlainTextResponse("signature mismatch", status_code=403)

    try:
        plain_xml, _ = wecom_crypto.decrypt_message(aes_key, encrypt_b64)
    except Exception as exc:
        return PlainTextResponse(f"decrypt failed: {exc}", status_code=400)

    # 异步处理消息并直接回给企微 success 避免超时
    def process_and_reply(xml_str: str):
        try:
            mroot = ET.fromstring(xml_str)
            from_user = (mroot.findtext("FromUserName") or "").strip()
            msg_type = (mroot.findtext("MsgType") or "").strip()
            content = (mroot.findtext("Content") or "").strip()
            event = (mroot.findtext("Event") or "").strip().lower()
            event_key = (mroot.findtext("EventKey") or "").strip()
            response_code = (mroot.findtext("ResponseCode") or "").strip()

            proj = _find_project_for_app(app_name)
            is_card_event = False
            is_enter = False

            if msg_type == "event":
                if event == "click":
                    cmd = event_key or "帮助"
                elif event == "template_card_event":
                    cmd = event_key or "帮助"
                    is_card_event = True
                elif event == "subscribe":
                    cmd = "帮助"
                elif event == "enter_agent":
                    # 项目配置 enter_agent_card=true 时进入应用推送状态卡片，否则保持安静
                    if proj and proj.get("enter_agent_card"):
                        is_enter = True
                        cmd = "状态"
                    else:
                        return
                else:
                    return
            elif msg_type == "text":
                cmd = content
            else:
                return

            if not from_user:
                return

            # 异步出站推回企微（支持卡片更新与富媒体）
            import asyncio
            asyncio.run(_dispatch_callback_reply(
                corpid, secret, agentid, from_user, proxy, proj, cmd,
                response_code=response_code, is_card_event=is_card_event, is_enter=is_enter,
            ))
        except Exception as exc:
            print(f"[notify] callback process error: {exc}", flush=True)

    threading.Thread(target=process_and_reply, args=(plain_xml,), daemon=True).start()
    return PlainTextResponse("success")


# ── Telegram Bot API 兼容层（3X-UI 通知 → 企业微信）────────────────────────
# 3X-UI 只支持 Telegram 机器人与 Discord/SMTP，没有通用 webhook。
# 这里实现 Bot API 的最小兼容子集，把 3X-UI 的 tgBotAPIServer 指向本服务，
# 通知即可落地到企业微信自建应用。
_TG_METHODS_NOOP = {
    "setMyCommands",
    "deleteMyCommands",
    "setWebhook",
    "deleteWebhook",
    "getWebhookInfo",
    "setChatMenuButton",
    "getChat",
}


def _tg_strip_html(text: str) -> str:
    """把 Telegram 的 HTML 富文本转成企微纯文本。"""
    if not text:
        return ""
    s = _re.sub(r"(?i)<br\s*/?>", "\n", text)
    s = _re.sub(r"(?i)</(p|div|pre|li)>", "\n", s)
    s = _re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s)
    return s.strip()


_TG_REPORT_HINTS = ("Scheduled Reports", "System Load", "3X-UI Version", "Xray Version", "Uptime")

_TG_LABELS = (
    ("Scheduled Reports:", "定时报告："),
    ("Exhausted Inbounds count:", "流量耗尽的入站数量："),
    ("Exhausted Clients count:", "流量耗尽的客户端数量："),
    ("Date&Time:", "日期时间："),
    ("3X-UI Version:", "3X-UI 版本："),
    ("Xray Version:", "Xray 版本："),
    ("System Load:", "系统负载："),
    ("Online Clients:", "在线客户端："),
    ("Deplete Soon:", "即将耗尽："),
    ("Refreshed On:", "刷新时间："),
    ("Uptime:", "运行时长："),
    ("Host:", "主机："),
    ("IPv4:", "IPv4 地址："),
    ("IPv6:", "IPv6 地址："),
    ("RAM:", "内存："),
    ("Traffic:", "流量："),
    ("Status:", "状态："),
    ("Disabled:", "已禁用："),
    ("TCP:", "TCP 连接："),
    ("UDP:", "UDP 连接："),
)

_TG_WORDS = (
    (r"@daily\b", "每日"),
    (r"@weekly\b", "每周"),
    (r"@monthly\b", "每月"),
    (r"@hourly\b", "每小时"),
    (r"\brunning\b", "运行中"),
    (r"\bstopped\b", "已停止"),
    (r"\bunknown\b", "未知"),
    (r"(\d+)\s*Days?", r"\1 天"),
    (r"(\d+)\s*Hours?", r"\1 小时"),
    (r"(\d+)\s*Minutes?", r"\1 分钟"),
    (r"(\d+)\s*Seconds?", r"\1 秒"),
    (r"\bGB\b", "GB"),
)


def _tg_localize(text: str) -> str:
    """把 3X-UI 原生英文推送本地化为中文（仅命中已知报告/状态模板）。"""
    if not text:
        return ""
    if not any(h in text for h in _TG_REPORT_HINTS):
        return text
    s = text
    for en, zh in _TG_LABELS:
        s = s.replace(en, zh)
    for pat, rep in _TG_WORDS:
        s = _re.sub(pat, rep, s)
    s = _re.sub(r"：[ \t]+", "：", s)
    return s


def _tg_resolve_app(token: str) -> tuple[str, dict, dict]:
    """按 bot token 选择企微应用配置。

    约定：token 形如 `<数字>:<35 位随机串>`（Telegram 令牌格式），
    前缀数字用于匹配应用的 agentid；也可用 global.wecom.bot_apps 显式映射
    （键为 agentid 或完整 token，值为应用名）。
    """
    agent_id = token.split(":", 1)[0] if ":" in token else token
    wecom = (cfg().get("global", {}) or {}).get("wecom", {}) or {}
    apps = wecom.get("apps", {}) or {}
    mapping = wecom.get("bot_apps", {}) or {}
    name = str(mapping.get(agent_id) or mapping.get(token) or "")
    if name in apps:
        return name, apps[name], wecom
    for app_name, conf in apps.items():
        if str((conf or {}).get("agentid", "")).strip() == agent_id:
            return app_name, conf, wecom
    fallback = str(wecom.get("bot_fallback_app") or "baota")
    return fallback, apps.get(fallback, {}), wecom


@app.api_route("/bot{token}/{method}", methods=["GET", "POST"])
async def telegram_bot_api(token: str, method: str, request: Request):
    """Telegram Bot API 兼容端点（只需支持 3X-UI 用到的方法）。"""
    if method == "getMe":
        digits = token.split(":", 1)[0]
        try:
            bot_id = int(digits)
        except Exception:  # noqa: BLE001
            bot_id = 1
        return {
            "ok": True,
            "result": {
                "id": bot_id,
                "is_bot": True,
                "first_name": "Notify",
                "username": "notify_bot",
                "can_join_groups": False,
                "can_read_all_group_messages": False,
                "supports_inline_queries": False,
            },
        }

    payload = await _json_or_form(request)

    if method == "getUpdates":
        # 不接收入站指令，但要按长轮询语义挂住，避免 3X-UI 侧空转。
        import asyncio

        try:
            wait = int(str(payload.get("timeout") or request.query_params.get("timeout") or 0))
        except Exception:  # noqa: BLE001
            wait = 0
        await asyncio.sleep(min(max(wait, 0), 25) or 2)
        return {"ok": True, "result": []}

    if method in _TG_METHODS_NOOP:
        return {"ok": True, "result": True}

    if method != "sendMessage":
        return {"ok": True, "result": True}

    chat_id = str(payload.get("chat_id") or "").strip()
    text = _tg_localize(_tg_strip_html(str(payload.get("text") or "")))
    if not text:
        return {"ok": False, "error_code": 400, "description": "message text is empty"}

    app_name, app_conf, wecom = _tg_resolve_app(token)
    g = cfg().get("global", {}) or {}
    corpid = g.get("wecom_corpid") or app_conf.get("corpid", "")
    secret = app_conf.get("secret", "")
    proxy = wecom.get("proxy", "")
    to_user = str(app_conf.get("admins") or "@all").strip()
    try:
        agentid = int(str(app_conf.get("agentid") or 0))
    except Exception:  # noqa: BLE001
        agentid = 0

    # 应用未配齐（如 AgentId 待补）时回落到可用的应用，保证通知不丢
    if not (secret and agentid):
        fb = str(wecom.get("bot_fallback_app") or "baota")
        fb_conf = (wecom.get("apps", {}) or {}).get(fb, {}) or {}
        if fb_conf.get("secret") and fb_conf.get("agentid"):
            app_name, app_conf = fb, fb_conf
            secret = fb_conf.get("secret", "")
            try:
                agentid = int(str(fb_conf.get("agentid") or 0))
            except Exception:  # noqa: BLE001
                agentid = 0
            to_user = str(fb_conf.get("admins") or to_user or "@all").strip()

    if not (corpid and secret and agentid):
        return {"ok": False, "error_code": 500, "description": "企业微信应用未配置完整"}

    try:
        # 原生播报与告警原文直发纯文本（一条完整消息；仅在超过企微 2000 字节上限时按行分段）
        chunks = _split_text_for_wecom(text, max_bytes=1900)
        for i, ch in enumerate(chunks):
            res = await send_wecom_text(corpid, secret, agentid, to_user, ch, proxy)
            if res.get("errcode") != 0:
                break
        # B5 可选开关：report_card=true 时，原生报告文本之外额外附一张快捷查询卡片（默认关闭）
        proj_rep = _find_project_for_app(app_name)
        if proj_rep.get("report_card") and ("定时报告" in text or "Scheduled Reports" in text):
            try:
                await send_wecom_card(
                    corpid, secret, agentid, to_user, "报告快捷查询",
                    "点击查看实时流量、客户端与订阅码", _default_card_buttons(), proxy, also_full_text=False,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[notify] 报告附加卡片失败（原生文本已发）: {exc}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[notify] tg->wecom 推送异常: {exc}", flush=True)
        return {"ok": False, "error_code": 502, "description": f"推送企业微信失败: {exc}"}

    ok = res.get("errcode") == 0
    print(f"[notify] tg->wecom app={app_name} chat={chat_id} ok={ok} resp={res}", flush=True)
    if not ok:
        return {
            "ok": False,
            "error_code": 500,
            "description": str(res.get("errmsg") or res),
        }

    try:
        chat_num = int(chat_id)
    except Exception:  # noqa: BLE001
        chat_num = 0
    return {
        "ok": True,
        "result": {
            "message_id": int(time.time()) % 1000000,
            "date": int(time.time()),
            "text": text,
            "chat": {"id": chat_num, "type": "private"},
            "from": {"id": 1, "is_bot": True, "first_name": "Notify", "username": "notify_bot"},
        },
    }


@app.post("/notify")

async def api_notify(request: Request):
    """接收通知请求。
    1. 若指定 app / target 指定了某个企微应用，直接推送到企微（支持 3X-UI 或 VPS 告警直推）；
    2. 否则按既有逻辑转发到中转服务。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}

    target_app = str(body.get("app") or body.get("project") or "").strip()
    if target_app in ("ddnsgo", "ddns-go") or body.get("persist"):
        try:
            _txt = str(body.get("content") or body.get("title") or "").strip()
            if _txt:
                _record_ddns(_txt)
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] ddns 记录写入失败: {exc}", flush=True)
    title = str(body.get("title", "")).strip()
    content = str(body.get("content", "")).strip()
    importance = str(body.get("importance", "normal")).strip()

    text = f"【{title}】\n{content}" if title else content

    # 如果指定了企微应用（如 app="3x-ui"），直接经由 Notify 本地的 send_wecom_text 直推企微
    if target_app:
        app_conf = _find_app_config(target_app)
        if app_conf:
            corpid = cfg().get("global", {}).get("wecom_corpid") or app_conf.get("corpid", "")
            secret = app_conf.get("secret", "")
            agentid = int(app_conf.get("agentid", 0))
            proxy = cfg().get("global", {}).get("wecom", {}).get("proxy", "")
            to_user = str(body.get("touser") or app_conf.get("admins") or "@all").strip()
            if corpid and secret and agentid:
                try:
                    res = await send_wecom_text(corpid, secret, agentid, to_user, text, proxy)
                    return {"ok": res.get("errcode") == 0, "result": res}
                except Exception as exc:  # noqa: BLE001
                    return JSONResponse({"ok": False, "error": f"推送到企微失败: {exc}"}, status_code=502)

    c = cfg()
    g = c.get("global", {})
    host = str(g.get("relay_host", "")).strip()
    if not host or host == "RELAY_HOST":
        return JSONResponse(
            {"ok": False, "error": "未配置中转地址（当前为占位符 RELAY_HOST）"},
            status_code=400,
        )

    token = str(g.get("relay_push_token", "")).strip()
    payload = {
        "token": token,
        "title": title,
        "content": content,
        "importance": importance,
    }
    url = "http://%s:%s/notify" % (host, int(g.get("relay_port", 8181)))
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=payload)
        return {"ok": resp.status_code < 400, "status": resp.status_code}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


async def _json_or_form(request: Request) -> dict:
    """同时接受 JSON 与表单提交（面板用 JSON，脚本/旧调用可能用表单）"""
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    try:
        form = await request.form()
        out = {}
        for k in form.keys():
            out[k] = form.get(k)

        # checkbox 未勾选时表单不带该键，显式补 false（面板 JS 已补，这里兜底）
        for k in ("enable_notify", "enable_cmd"):
            if k not in out:
                out[k] = "false"
    except Exception:  # noqa: BLE001
        return {}

    return out


_last_daily_push_date = ""
_daily_push_fail_count = 0
_next_retry_time = 0.0


def _traffic_scheduler_loop() -> None:
    global _last_daily_push_date, _daily_push_fail_count, _next_retry_time
    while True:
        try:
            time.sleep(30)
            c = cfg()
            p_3xui = next(
                (p for p in c.get("projects", []) if p.get("kind") == "3x-ui" or p.get("app") == "3x-ui" or p.get("name") in ("3x-ui", "3X-UI")),
                None,
            )
            if not p_3xui or not p_3xui.get("daily_sys_report"):
                # 默认关闭 Notify 自制的 VPS 网卡播报，仅使用 3x-ui 原生每日报告（项目显式设 daily_sys_report=true 才开启）
                continue

            # 1. 后台平滑更新流量计数基准
            try:
                xui_client.update_traffic_stats(p_3xui)
            except Exception:
                pass

            # 2. 每日 00:00 播报检查与重试机制（当天未成功推送，且到达触发/重试窗口）
            now = time.localtime()
            now_ts = time.time()
            today_str = time.strftime("%Y-%m-%d", now)

            # 新的一天重置重试计数器
            if _last_daily_push_date and _last_daily_push_date != today_str:
                _daily_push_fail_count = 0
                _next_retry_time = 0.0

            is_scheduled_window = (now.tm_hour == 0 and now.tm_min <= 5)
            is_retry_ready = (_daily_push_fail_count in (1, 2) and now_ts >= _next_retry_time)

            if _last_daily_push_date != today_str and (is_scheduled_window or is_retry_ready):
                app_conf = _find_app_config("3x-ui")
                corpid = c.get("global", {}).get("wecom_corpid") or app_conf.get("corpid", "")
                sec_val = app_conf.get("secret", "")
                agentid = int(app_conf.get("agentid", 1000006))
                proxy = c.get("global", {}).get("wecom", {}).get("proxy", "")
                admins = str(app_conf.get("admins") or "@all").strip()

                if corpid and sec_val and agentid:
                    report_text = xui_client.get_sys_traffic_report(p_3xui)
                    import asyncio
                    daily_btns = [
                        {"text": "系统流量", "style": 1, "key": "系统流量"},
                        {"text": "入站详情", "style": 1, "key": "入站详情"},
                        {"text": "查流量", "style": 1, "key": "流量"},
                    ]
                    res = asyncio.run(send_wecom_card(corpid, sec_val, agentid, admins, f"VPS 流量播报 {today_str}", report_text, daily_btns, proxy))
                    if res.get("errcode") == 0:
                        _last_daily_push_date = today_str
                        _daily_push_fail_count = 0
                        _next_retry_time = 0.0
                        print(f"[notify] 每日系统流量播报成功推送到 1000006 ({today_str})", flush=True)
                    else:
                        raise RuntimeError(f"企微接口返回错误: {res}")
        except Exception as exc:  # noqa: BLE001
            _daily_push_fail_count += 1
            # 失败后每隔 10 分钟重试一次，最多重试 2 次（共尝试 3 次）
            _next_retry_time = time.time() + 600
            print(f"[notify] scheduler error (attempt {_daily_push_fail_count}/3): {exc}", flush=True)
            if _daily_push_fail_count == 3:
                print(f"[notify] 每日流量播报连续 3 次失败，今日不再自动重试: {exc}", flush=True)


def main() -> None:
    import uvicorn

    apply_config()
    threading.Thread(target=_traffic_scheduler_loop, daemon=True).start()
    print(f"[notify] 管理面板监听 :{MANAGE_PORT}（认证：{'开启' if auth_enabled() else '关闭'}）", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=MANAGE_PORT, log_level="info")


if __name__ == "__main__":
    main()
