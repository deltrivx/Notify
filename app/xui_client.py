"""3X-UI 专用客户端与指令处理器。

通过 3X-UI 原生 REST API（/panel/api/）获取数据，格式化为与原 wecom_bot.py 一致的文本。
"""
from __future__ import annotations

import calendar
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

import config_store


def _human_size(n: float | int | None) -> str:
    """二进制单位（KiB/MiB/GiB），用于节点流量展示。"""
    n = float(n or 0)
    for u in ["B", "K", "M", "G", "T"]:
        if n < 1024:
            return f"{n:.2f}{u}"
        n /= 1024
    return f"{n:.2f}P"


def _human_decimal(n: float | int | None) -> str:
    """十进制单位，与运营商口径一致（KB/MB/GB/TB），用于系统整机套餐统计。"""
    n = float(n or 0)
    for u in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1000:
            return f"{n:.2f} {u}"
        n /= 1000
    return f"{n:.2f} PB"


_baseline_lock = threading.Lock()


def _host_iface_total(iface: str = "eth0") -> int | None:
    """读取宿主机网络命名空间 /proc/net/dev 指定网卡累计收发字节，稳定单调、不受容器重启影响。"""
    target = (iface or "eth0").strip() or "eth0"
    try:
        with open("/proc/net/dev", encoding="utf-8") as f:
            lines = f.read().splitlines()[2:]
        for line in lines:
            name, rest = line.split(":", 1)
            if name.strip() == target:
                fields = rest.split()
                return int(fields[0]) + int(fields[8])
    except Exception:
        return None
    return None


def _counter_delta(curr_total: int, last_total: int | None) -> int:
    """计算累计计数器增量：首次初始化计 0；计数器回退（如宿主机重启清零）计 0 并靠上层对齐基准，防止把全量当增量。"""
    if last_total is None:
        return 0
    last_total = int(last_total)
    if curr_total >= last_total:
        return curr_total - last_total
    return 0




def _get_baseline_path() -> str:
    base_dir = config_store.CONFIG_DIR
    if not os.path.exists(base_dir):
        try:
            os.makedirs(base_dir, exist_ok=True)
        except OSError:
            base_dir = os.path.join(os.path.dirname(__file__), "..", "config")
            os.makedirs(base_dir, exist_ok=True)
    return os.path.join(base_dir, "xui_traffic_baseline.json")


def update_traffic_stats(project: dict) -> dict:
    """从 3X-UI REST API 获取累计流量，并更新持久化基准。"""
    base_url = project.get("source_path", "").strip()
    token = project.get("token", "").strip()
    if not base_url or not token:
        raise ValueError("3X-UI source_path or token not configured")

    iface = str(project.get("iface") or "eth0").strip() or "eth0"
    proc_tot = _host_iface_total(iface)
    if proc_tot is not None:
        curr_total = proc_tot
    else:
        res = _request_api(base_url, "panel/api/server/status", token=token)
        obj = res.get("obj") or {}
        net = obj.get("netTraffic") or {}
        curr_total = int(net.get("sent", 0)) + int(net.get("recv", 0))

    now = time.localtime()
    cur_month = time.strftime("%Y-%m", now)
    cur_day = time.strftime("%Y-%m-%d", now)
    b_path = _get_baseline_path()

    with _baseline_lock:
        data = {}
        if os.path.exists(b_path):
            try:
                with open(b_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}

        month_str = data.get("month_str")
        day_str = data.get("day_str")
        month_used = int(data.get("month_used", 0))
        today_used = int(data.get("today_used", 0))
        last_total = data.get("last_total")

        if last_total is None:
            # 首次初始化
            month_used = int(project.get("initial_month_bytes") or curr_total)
            today_used = int(project.get("initial_today_bytes") or 0)
            last_total = curr_total
            month_str = cur_month
            day_str = cur_day
        else:
            last_total = int(last_total)
            # 跨月重置
            if month_str != cur_month:
                month_used = 0
                month_str = cur_month
            # 跨日重置
            if day_str != cur_day:
                today_used = 0
                day_str = cur_day

            # 计算增量（防容器/采样重置与宿主机重启计数器清零导致全量误算）
            delta = _counter_delta(curr_total, last_total)

            month_used += delta
            today_used += delta
            last_total = curr_total

        data = {
            "month_str": month_str,
            "month_used": month_used,
            "day_str": day_str,
            "today_used": today_used,
            "last_total": last_total,
            "updated_at": int(time.time()),
        }

        os.makedirs(os.path.dirname(b_path), exist_ok=True)
        tmp_path = b_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        try:
            os.chmod(tmp_path, 0o600)
        except Exception:
            pass
        os.replace(tmp_path, b_path)

        return data


def get_sys_traffic_report(project: dict) -> str:
    """生成与原 sys_traffic_report.py 格式一致的系统流量播报文本。"""
    stats = update_traffic_stats(project)
    used = stats.get("month_used", 0)
    today = stats.get("today_used", 0)

    # 配额计算（十进制 1000^4，老脚本口径）
    quota_tb = float(project.get("monthly_quota_tb") or 2.93)
    quota = quota_tb * (1000 ** 4)
    iface = str(project.get("iface") or "eth0")

    now = time.localtime()
    pct = (used / quota * 100) if quota > 0 else 0.0
    left = max(0.0, quota - used)

    dim = calendar.monthrange(now.tm_year, now.tm_mon)[1]
    dom = now.tm_mday
    days_left = dim - dom + 1
    avg = used / dom if dom > 0 else used
    proj = avg * dim

    lines = [
        f"【VPS 系统流量】{time.strftime('%Y-%m-%d')}",
        f"网卡：{iface}",
        f"本月已用：{_human_decimal(used)} / {_human_decimal(quota)}（{pct:.1f}%）",
        f"剩余：{_human_decimal(left)}",
        f"今日：{_human_decimal(today)}",
        f"日均：{_human_decimal(avg)} ｜ 本月剩余 {days_left} 天",
        f"预计月末：{_human_decimal(proj)}",
    ]
    if pct >= 90:
        lines.append(f"⚠️ 已用 {pct:.1f}%，接近套餐上限！")
    elif pct >= 75:
        lines.append(f"注意：已用 {pct:.1f}%")
    if avg * days_left > left:
        lines.append("⚠️ 按当前日均，剩余天数内将超出套餐")
    return "\n".join(lines)


def _request_api(base_url: str, path: str, token: str = "", method: str = "GET", data: dict | None = None, timeout: int = 10) -> dict[str, Any]:
    """向 3X-UI REST API 发起请求。"""
    url = urllib.parse.urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
    headers = {
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw)


def query_3xui(project: dict, command: str) -> str:
    """处理 3X-UI 项目指令（状态、流量、面板、系统流量、更新、帮助等）。"""
    cmd = (command or "").strip()
    if cmd == "ping":
        return "pong"

    if cmd in ("help", "帮助", "?"):
        return (
            "【3X-UI 可用指令】\n"
            "• 状态 — 面板与 Xray 运行状态\n"
            "• 面板 — 版本与入站数量\n"
            "• 流量 — 各入站流量用量\n"
            "• 流量排行 — 各入站按已用流量排序\n"
            "• 系统流量 — VPS 网卡套餐流量\n"
            "• 客户端用量 — 各账号用量/配额/到期\n"
            "• 在线活动 — 账号在线状态与最近上线\n"
            "• 入站详情 — 协议端口与启用状态\n"
            "• Clash二维码 — Clash 订阅二维码\n"
            "• 通用二维码 — 通用 base64 订阅二维码\n"
            "• 订阅链接 — 发送订阅链接文本\n"
            "• 检查更新 — 检查 3x-ui 新版本\n"
            "• 更新3x-ui — 在线更新面板（需二次确认）\n"
            "• 校准流量 — 重新对齐网卡流量基准\n"
            "• help — 本帮助"
        )

    if cmd in ("检查更新", "更新检查", "checkupdate", "版本检查"):
        return get_update_status_text(project)

    base_url = project.get("source_path", "").strip()
    if not base_url or "RELAY_HOST" in base_url:
        return "请先配置 3X-UI 面板访问地址（source_path）"

    token = project.get("token", "").strip()

    try:
        if cmd in ("状态", "status"):
            # 查 server status
            try:
                res = _request_api(base_url, "panel/api/server/status", token=token)
                obj = res.get("obj") or {}
                uptime = obj.get("uptime") or "?"
                if isinstance(uptime, (int, float)):
                    days = int(uptime // 86400)
                    hours = int((uptime % 86400) // 3600)
                    mins = int((uptime % 3600) // 60)
                    up_str = f"{days}天{hours}时{mins}分" if days else f"{hours}时{mins}分"
                else:
                    up_str = str(uptime)
                xray_st = obj.get("xray", {}).get("state") or "running"
                return f"【3X-UI 状态】\n面板：运行中\nXray：{xray_st}\n运行时间：{up_str}"
            except Exception:
                # 备选：如果直接请求根目录或 API 失败，至少返回探活
                return "【3X-UI 状态】\n面板：运行中"

        if cmd in ("流量", "traffic", "节点流量"):
            # 查 inbounds list
            res = _request_api(base_url, "panel/api/inbounds/list", token=token)
            inbounds = res.get("obj") or []
            lines = ["【3X-UI 流量】"]
            for ib in inbounds:
                r = ib.get("remark") or ib.get("tag") or "?"
                up = ib.get("up") or 0
                dn = ib.get("down") or 0
                tot = ib.get("total") or 0
                en = ib.get("enable", True)
                used = up + dn
                cap = f"{_human_size(used)}/{_human_size(tot)}" if (tot and tot > 0) else f"{_human_size(used)}/不限"
                lines.append(f"• {r}: {cap}{'' if en else ' [停用]'}")
            return "\n".join(lines)

        if cmd in ("面板", "panel"):
            res = _request_api(base_url, "panel/api/server/status", token=token)
            obj = res.get("obj") or {}
            v = obj.get("panelVersion") or obj.get("version") or "?"
            xray_v = obj.get("xray", {}).get("version")
            v_str = f"{v} (Xray {xray_v})" if xray_v else v
            # 获取入站数
            try:
                ires = _request_api(base_url, "panel/api/inbounds/list", token=token)
                n = len(ires.get("obj") or [])
            except Exception:
                n = "?"
            return f"【3X-UI 面板】\n版本：{v_str}\n入站数量：{n}"

        if cmd in ("系统流量", "sys", "vps流量", "systraffic"):
            return get_sys_traffic_report(project)

        if cmd in ("流量排行", "排行", "rank"):
            res = _request_api(base_url, "panel/api/inbounds/list", token=token)
            inbounds = res.get("obj") or []
            rows = []
            for ib in inbounds:
                # 白名单字段
                name = str(ib.get("remark") or ib.get("tag") or "?")[:40]
                up = int(ib.get("up") or 0)
                dn = int(ib.get("down") or 0)
                en = bool(ib.get("enable", True))
                rows.append((up + dn, up, dn, name, en))
            rows.sort(key=lambda x: x[0], reverse=True)
            if not rows:
                return "【3X-UI 流量排行】\n暂无入站数据"
            lines = ["【3X-UI 流量排行】（按累计已用排序）"]
            for i, (used, up, dn, name, en) in enumerate(rows[:15], 1):
                lines.append(f"{i}. {name}" + ("" if en else " [停用]"))
                lines.append(f"   合计 {_human_size(used)}（↑{_human_size(up)} ↓{_human_size(dn)}）")
            return "\n".join(lines)

        if cmd in ("在线活动", "在线与最近活动", "最近活动", "online"):
            # 最后上线时间映射（email -> ms 时间戳）
            last_map = {}
            try:
                lres = _request_api(base_url, "panel/api/clients/lastOnline", token=token, method="POST", data={})
                obj = lres.get("obj")
                if isinstance(obj, dict):
                    last_map = obj
            except Exception:
                last_map = {}

            cres = _request_api(base_url, "panel/api/clients/list", token=token)
            clients = cres.get("obj") or []
            entries = []
            seen = set()
            now_ms = int(time.time() * 1000)
            for c in clients:
                email = str(c.get("email") or "(未命名)")[:40]
                seen.add(email)
                en = bool(c.get("enable", True))
                tr = c.get("traffic") if isinstance(c.get("traffic"), dict) else {}
                ts = int(last_map.get(c.get("email")) or tr.get("lastOnline") or 0)
                entries.append((ts, email, en))
            for k, v in last_map.items():
                em = str(k)[:40]
                if em not in seen:
                    try:
                        entries.append((int(v or 0), em, True))
                    except Exception:
                        pass
            if not entries:
                return "【3X-UI 在线活动】\n暂无客户端活动记录"

            def _ts(e):
                return e[0]
            entries.sort(key=_ts, reverse=True)
            lines = ["【3X-UI 在线活动】（5 分钟内有活动视为在线）"]
            for ts, email, en in entries[:30]:
                online = ts > 0 and (now_ms - ts) <= 5 * 60 * 1000
                tag = "🟢 在线" if online else "⚪ 离线"
                tstr = time.strftime("%m-%d %H:%M", time.localtime(ts / 1000)) if ts > 0 else "无上线记录"
                en_str = "" if en else "（已停用）"
                lines.append(f"{tag} {email}{en_str} · 最近 {tstr}")
            return "\n".join(lines)

        if cmd in ("客户端用量", "用户用量", "账号用量", "clients"):
            res = _request_api(base_url, "panel/api/clients/list", token=token)
            clients = res.get("obj") or []
            if not clients:
                return "【3X-UI 客户端用量】\n暂无客户端记录"
            lines = ["【3X-UI 客户端用量】"]
            for c in clients[:50]:
                # 严格白名单：绝不输出 uuid/password/privateKey/subId 等凭据字段
                name = str(c.get("email") or c.get("comment") or "(未命名)")[:40]
                en = bool(c.get("enable", True))
                tr = c.get("traffic") if isinstance(c.get("traffic"), dict) else {}
                up = int(tr.get("up") or 0)
                dn = int(tr.get("down") or 0)
                tot = int(tr.get("total") or c.get("totalGB") or 0)
                exp_ms = int(tr.get("expiryTime") or c.get("expiryTime") or 0)
                used_str = f"{_human_size(up + dn)}"
                cap_str = f"{_human_size(tot)}" if tot > 0 else "不限"
                if exp_ms > 0:
                    exp_str = time.strftime("%Y-%m-%d", time.localtime(exp_ms / 1000))
                else:
                    exp_str = "永久/未开始"
                lines.append(f"◆ {name}（{'启用' if en else '停用'}）")
                lines.append(f"  已用 {used_str} / {cap_str}（↑{_human_size(up)} ↓{_human_size(dn)}）")
                lines.append(f"  到期 {exp_str}")
            return "\n".join(lines)

        if cmd in ("入站详情", "节点详情", "inbound"):
            res = _request_api(base_url, "panel/api/inbounds/list", token=token)
            inbounds = res.get("obj") or []
            if not inbounds:
                return "【3X-UI 入站详情】\n暂无入站"
            lines = ["【3X-UI 入站详情】"]
            for i, ib in enumerate(inbounds[:50], 1):
                # 严格白名单：只读取展示字段，不读取 settings/streamSettings
                name = str(ib.get("remark") or f"inbound-{ib.get('id', i)}")[:40]
                proto = str(ib.get("protocol") or "?")
                port = int(ib.get("port") or 0)
                en = bool(ib.get("enable", True))
                cs = ib.get("clientStats")
                ncli = len(cs) if isinstance(cs, list) else 0
                lines.append(f"{i}. {name}")
                lines.append(f"   {proto} :{port} · {'启用' if en else '停用'} · 客户端 {ncli} 个")
            return "\n".join(lines)

        if cmd in ("更新", "检测更新", "update"):
            return "【3X-UI 更新】已由 VPS 定时任务自动维护，无需手动触发。"

        return f"未识别指令: {cmd}，发送 help 查看可用指令。"

    except Exception as exc:
        return f"查询 3X-UI 失败: {exc}"


def recalibrate_baseline(project: dict) -> str:
    """将流量基准对齐到当前网卡计数器，本月/今日从当前时刻重新累计，消除切换网络模式或重启引起的跳变。"""
    base_url = project.get("source_path", "").strip()
    token = project.get("token", "").strip()
    iface = str(project.get("iface") or "eth0").strip() or "eth0"
    proc_tot = _host_iface_total(iface)
    if proc_tot is not None:
        curr_total = proc_tot
    else:
        res = _request_api(base_url, "panel/api/server/status", token=token)
        net = (res.get("obj") or {}).get("netTraffic") or {}
        curr_total = int(net.get("sent", 0)) + int(net.get("recv", 0))

    now = time.localtime()
    data = {
        "month_str": time.strftime("%Y-%m", now),
        "month_used": 0,
        "day_str": time.strftime("%Y-%m-%d", now),
        "today_used": 0,
        "last_total": curr_total,
        "updated_at": int(time.time()),
    }
    b_path = _get_baseline_path()
    os.makedirs(os.path.dirname(b_path), exist_ok=True)
    tmp = b_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, b_path)

    quota_tb = float(project.get("monthly_quota_tb") or 2.93)
    return (
        "【流量基准已校准】\n"
        "网卡计数已对齐当前值，本月与今日流量从当前时刻重新累计。\n"
        f"当前套餐上限：{quota_tb:.2f} TB"
    )


def get_update_status_text(project: dict) -> str:
    """通过宿主机安全更新代理对比当前 compose 版本与 GitHub 最新 Release。"""
    updater_url = str(project.get("updater_url", "")).strip().rstrip("/")
    updater_token = str(project.get("updater_token", "")).strip()
    if updater_url and updater_token:
        req = urllib.request.Request(
            updater_url + "/version",
            data=b"{}",
            method="POST",
            headers={"Authorization": f"Bearer {updater_token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode("utf-8"))
        if not d.get("ok"):
            raise RuntimeError(str(d.get("error") or "更新代理返回异常"))
        cur = str(d.get("current_version") or "?")
        lat = str(d.get("latest_version") or "?")
        avail = bool(d.get("update_available"))
    else:
        req = urllib.request.Request(
            "https://api.github.com/repos/MHSanaei/3x-ui/releases/latest",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "notify"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read().decode("utf-8"))
        lat = str(d.get("tag_name") or "?")
        base_url = project.get("source_path", "").strip()
        token = project.get("token", "").strip()
        st = _request_api(base_url, "panel/api/server/status", token=token).get("obj") or {}
        pv = str(st.get("panelVersion") or "?")
        cur = pv if pv.startswith("v") else f"v{pv}"
        avail = (cur != lat)

    status_line = "🆕 有新版本可更新" if avail else "✅ 已是最新版本"
    lines = ["【3X-UI 版本检查】", f"当前版本：{cur}", f"最新版本：{lat}", f"状态：{status_line}"]
    if avail:
        lines.append("提示：发送「更新3x-ui」升级（60 秒内二次确认后执行，自动备份、失败回滚）")
    else:
        lines.append("提示：有新版本时可发送「更新3x-ui」升级")
    return "\n".join(lines)
