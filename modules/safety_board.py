#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""传媒大学站 · 安全台账看板（2026-10-29 新机重建）

四段结构（口径见技能 station-safety-ledger-board，勿自行改）：
  一、餐箱消毒   台账 570332 → 本月已上传·待检核明细（骑手姓名｜上传时间｜上传人｜检核人｜检核状态）
  二、骑手测压   接口 queryKnightBloodPressureFsRecord → 本月已测·血压不合格明细
                 （骑手姓名｜测量时间｜血压等级｜高压｜低压｜脉搏）
  三、三级教育卡 台账 511900 + 新骑手窗口 → 12 列窗口表 + 未上传表 + 已上传待审核表
  （装备点亮段未渲染：2026-11-01 按用户要求从工作台安全台账下线）

数据通道（全部只读，复用现有 9223 业务 Chrome，不开新浏览器）：
  · Aeolus xtop  → 钉钉Webhook/aeolus_probe.py 的 Aeolus（CDP 127.0.0.1:9223）
  · 在册名册      → https://knight.ele.me/aeolus/knights_info?team_id=…（同一 CDP fetch）

守卫（技能明确要求，勿删）：
  1) 台账空页重试 3 次；仍空 → SystemExit，**拒绝覆盖**看板（宁可保留上一版也不写假数据）
  2) 应做人群 POP 为空但名册非空 → 带 SAF_POP_RETRY=1 整脚本重跑一次；仍空 → exit(1) 不覆盖
  3) 消毒「本月已上传」为 0 且 POP>0 → 视为漏拉，exit(1) 不覆盖

输出：~/Desktop/传媒大学站-安全台账看板.html（固定文件名，不带日期）
      + cp -f 到 ~/配送运营助手/data/safety.html（工作台 iframe 用）
不发任何钉钉消息、不改 cron。

降级说明（本机缺数据时的行为，页面里都写明了）：
  · 无 ~/dispatch-scripts/station_newbie_window.json → 第三段窗口名单退化为「在职天数 ≤7 天推算」，
    课程列/是否有效完成培训无数据（显示 —）；同时**不做**「本商绑定未满 7 天」的 POP 剔除
    （平台口径里该规则靠这份快照的 first 字段，缺了只能不剔除 → 待传名单可能比平台多几人）。
  · 装备点亮段已下线（2026-11-01 用户要求），equip_light.json 相关代码保留但不再上页面。
  · 60 秒测压实时读 live_safety_cy.json（由 safety_cy_live.py + launchd 写）；本机没有该脚本时，
    页面自动降级为灰字「实时刷新不可用」，静态值仍有效。

调试：SAF_DIAG=1 打印近 14 天首单日期（用于人工核对「绑定未满 7 天」名单，不参与计算）。

用法：cd ~/dispatch-scripts && .venv/bin/python station_safety_board.py
"""
from __future__ import annotations

try:
    import fcntl
except Exception:      # Windows 没有 fcntl：不做单实例锁
    fcntl = None
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone

import websocket

from . import safety_pop          # 应做人群公共口径（停用剔除 + 绑定日期留底）
from . import safety_loc          # 骑手实时状态/位置（消毒·测压待办表用）

TZ = timezone(timedelta(hours=8))
TEAM_ID = 917578376        # 运行时由 realtime_board 按站点改写
SITE_NAME = "本站"          # 运行时改写为站点短名（如 传媒大学站）
HOME = os.path.expanduser("~")
# 2026-10-29 用户定：不再往桌面出图 → 只写工作台 data/ 一份
OUT_HTML = os.environ.get("SAF_OUT") or os.path.join(HOME, "配送运营助手", "data", "safety.html")
WB_HTML = OUT_HTML
_CACHE_DIR = os.environ.get("SAF_CACHE_DIR") or os.path.join(HOME, "dispatch-scripts", ".cache")
EQUIP_JSON = os.path.join(_CACHE_DIR, "equip_light.json")
NEWBIE_JSON = os.path.join(_CACHE_DIR, "station_newbie_window.json")
ORDERS_CACHE = os.path.join(_CACHE_DIR, "orders30d.json")

TPL_DISINFECT = 570332   # 骑士餐箱消毒记录
TPL_EDU = 511900         # UB骑士三级教育培训记录档案

BP_SYS_BAD = 140         # 用户 08-17 口径：高压 ≤140 且 低压 ≤90 为正常
BP_DIA_BAD = 90
POP_MIN_ORDERS = 1       # 近 30 天完单 > 1 单
POP_MIN_DAYS = 7         # 在职 ≥ 7 天


# ---------------------------------------------------------------- 基础工具
def log(*a):
    print(*a, flush=True)


def parse(raw):
    try:
        return json.loads(raw)
    except Exception:
        return None


class RateLimited(RuntimeError):
    """Aeolus 业务限流：result.code=303 / message=请求太频繁（接口级，不是网络错误）。"""


def _raise_if_limited(path, res):
    if not isinstance(res, dict):
        return
    code = res.get("code")
    msg = str(res.get("message") or res.get("msg") or "")
    if code == 303 or "太频繁" in msg:
        raise RateLimited(f"{path} 限流：{msg or 'code=303'}")


class Api:
    """Aeolus 客户端：自己挑 9223 里的 ele.me 标签页（业务 Chrome 可能被别人导航走）。

    选页顺序：aeolus.ele.me → 其它 ele.me 页；都没有就 PUT /json/new 开一个后台标签页再导航，
    不动用户当前标签页。挑中的页若 fetch 报错/返回空，换下一个/新开一个重试一次。
    """

    CDP = "http://127.0.0.1:9223"

    def __init__(self):
        self.ws = None
        self._id = 0
        self.tab_url = ""
        self._connect()

    # ---- 标签页
    def _pages(self):
        try:
            raw = urllib.request.urlopen(f"{self.CDP}/json", timeout=10).read()
            return [t for t in json.loads(raw) if t.get("type") == "page"]
        except Exception as ex:
            raise SystemExit(
                f"✗ 连不上调试 Chrome（{self.CDP}）：{ex}\n"
                "  先起 9223（业务 Chrome 已登录 Aeolus），别改端口。")

    def _connect_tab(self, tab):
        self.ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=25,
                                             suppress_origin=True)
        self._id = 0
        self.tab_url = tab.get("url", "")

    def _new_tab(self):
        req = urllib.request.Request(f"{self.CDP}/json/new", method="PUT")
        tab = json.loads(urllib.request.urlopen(req, timeout=15).read())
        self._render = False
        self._connect_tab(tab)
        self.cdp("Page.enable")
        self.cdp("Page.navigate", {"url": "https://aeolus.ele.me/?targetId=51388"})
        for _ in range(20):
            time.sleep(1)
            url = (self.cdp("Runtime.evaluate", {"expression": "location.href",
                                                 "returnByValue": True})
                   .get("result", {}).get("result", {}).get("value", ""))
            if "ele.me" in url and "aeolus" in url:
                self.tab_url = url
                time.sleep(1)
                return True
        return "ele.me" in url

    def _connect(self):
        pages = self._pages()
        cands = ([t for t in pages if "aeolus.ele.me" in t.get("url", "")]
                 or [t for t in pages if "ele.me" in t.get("url", "")]
                 or [])
        for tab in cands:
            self._connect_tab(tab)
            log(f"  tab: {self.tab_url[:80]}")
            if self._probe():
                return
            log("  ! 该页接口不通，换下一个")
        log("  ! 没有可用 ele.me 标签页 → 后台开一个")
        if self._new_tab() and self._probe():
            log(f"  tab(新): {self.tab_url[:80]}")
            return
        raise SystemExit("✗ 找不到能发 Aeolus 请求的标签页（登录态可能失效，跑 aeolus_guard.py check）")

    def _probe(self):
        try:
            d = self.post("xtop.fs.realTimeAttendance.listCustomTime",
                          {"params": {"request": {}}})
        except RuntimeError:
            return False
        return bool(d.get("code") == 200 or d.get("data"))

    # ---- RPC
    def cdp(self, method, params=None):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            r = json.loads(self.ws.recv())
            if r.get("id") == mid:
                return r

    def _fetch(self, url, body=None):
        if body is None:
            expr = ("(async()=>{try{const r=await fetch(" + json.dumps(url) + ",{credentials:'include'});"
                    "return(await r.text());}catch(e){return 'ERR:'+e.message;}})()")
        else:
            expr = ("(async()=>{try{const r=await fetch(" + json.dumps(url) + ",{method:'POST',"
                    "headers:{'Content-Type':'application/json'},credentials:'include',"
                    "body:" + json.dumps(json.dumps(body)) + "});"
                    "return(await r.text());}catch(e){return 'ERR:'+e.message;}})()")
        r = self.cdp("Runtime.evaluate",
                     {"expression": expr, "awaitPromise": True, "returnByValue": True})
        return r.get("result", {}).get("result", {}).get("value", "")

    def post(self, path, body):
        url = f"https://httpizza.ele.me/xtop/{path}/1.0"
        raw = ""
        for attempt in range(3):
            raw = self._fetch(url, body)
            if isinstance(raw, str) and raw.startswith("ERR"):
                break
            if parse(raw) is not None:
                break
            time.sleep(1.2)
        if isinstance(raw, str) and raw.startswith("ERR"):
            raise RuntimeError(f"{path} 请求失败: {raw[:200]}")
        d = parse(raw)
        if d is None:
            raise RuntimeError(f"{path} 返回非 JSON: {(raw or '')[:200]}")
        res = d.get("result") or d
        _raise_if_limited(path, res)
        return res

    def post_rl(self, path, body, tries=5, base=5, cap=30):
        """限流感知 POST：命中 code=303 按 5/10/20/30s 退避重试，别把它当「空数据」。"""
        for i in range(tries):
            try:
                return self.post(path, body)
            except RateLimited as ex:
                if i == tries - 1:
                    raise
                w = min(cap, base * (2 ** i))
                log(f"  ! {ex} → {w}s 后重试（{i + 1}/{tries - 1}）")
                time.sleep(w)

    def get(self, url):
        raw = ""
        for _ in range(3):
            raw = self._fetch(url)
            if isinstance(raw, str) and raw.startswith("ERR"):
                break
            if parse(raw) is not None:
                break
            time.sleep(1.2)
        if isinstance(raw, str) and raw.startswith("ERR"):
            raise RuntimeError(f"GET {url[:60]} 失败: {raw[:160]}")
        d = parse(raw)
        if d is None:
            raise RuntimeError(f"GET {url[:60]} 返回非 JSON")
        return d


def ms(d, t=dtime.min):
    return int(datetime.combine(d, t, TZ).timestamp() * 1000)


# ---------------------------------------------------------------- 1. 名册
def fetch_roster(api: Api):
    """在册名册：knight.ele.me/aeolus/knights_info（110 人 / 1 页 / page_size=300）。"""
    out, page, total = [], 1, None
    while page <= 10:
        url = (f"https://knight.ele.me/aeolus/knights_info?team_id={TEAM_ID}"
               f"&page_now={page}&page_size=300")
        d = api.get(url)
        if not d:
            break
        data = d.get("data") or {}
        total = data.get("total")
        rows = data.get("knights") or []
        if not rows:
            break
        out.extend(rows)
        if total and len(out) >= int(total):
            break
        page += 1
    roster = {}
    for k in out:
        kid = str(k.get("id"))
        roster[kid] = {
            "id": kid,
            "name": (k.get("knight_name") or "").strip(),
            "mobile": (k.get("mobile") or "").strip(),   # 骑手电话（脱敏接口给全号）
            "available": k.get("available_status"),   # 0=平台停用
            "level": k.get("knight_level") or "",
        }
    return roster


# ---------------------------------------------------------------- 2. 在职天数
def fetch_register_days(api: Api):
    """knightQuery.query → registerDayCount / onlineTime / realOrderNum（近 7 天）。"""
    res = api.post("xtop.lpd.matrix.intervention.knightQuery.query",
                   {"params": {"request": {"teamId": TEAM_ID}}})
    data = res.get("data") or {}
    rows = data.get("datas") or []
    out = {}
    for r in rows:
        kid = str(r.get("knightId"))
        out[kid] = {
            "days": int(r.get("registerDayCount") or 0),
            "online": r.get("onlineTime") or 0,
            "orders7": r.get("realOrderNum") or 0,
        }
    return out


# ---------------------------------------------------------------- 3. 近 30 天完单
def month_segments(d1: date, d2: date):
    segs, cur = [], d1
    while cur <= d2:
        nxt = date(cur.year + (cur.month == 12), (cur.month % 12) + 1, 1)
        end = min(d2, nxt - timedelta(days=1))
        segs.append((cur, end))
        cur = end + timedelta(days=1)
    return segs


def orders_30d(api: Api, days=30):
    """QSRMX 骑手日明细。⚠️ 必须按月切段（跨自然月只回前一个月）+ 空页重试 + (骑手id,日期) 去重。

    返回 (orders{骑手id: 完单量}, meta)。meta['first'] = {骑手id: 本月在本站的最早完单日}，
    用于在没有 station_newbie_window.json 快照时近似判断「当前绑定未满 7 天」。

    2026-11-27 加固：perfDetail 有账号级限流（code=303 请求太频繁），本脚本此前把它当「空数据」
    → POP=0 → 整站重跑 → 更频繁 → 连坐失败。现在：hit 限流按 6/12/24/48/60s 退避、页间 1s
    节奏、整段 0 行再整段重拉 3 次；仍失败由 build() 回落缓存快照。
    """
    today = datetime.now(TZ).date()
    d1, d2 = today - timedelta(days=days), today - timedelta(days=1)   # T+1 数据，今天查今天=0
    orders, detail, first = {}, {}, {}
    pages_total, rows_total = 0, 0
    complete = True
    for seg_d1, seg_d2 in month_segments(d1, d2):
        s, e = ms(seg_d1), ms(seg_d2, dtime.max)
        seg_rows, seg_total = 0, None
        for seg_try in range(3):
            hdr, total, pg, got, empties = None, None, 1, 0, 0
            while pg <= 80:
                if pg > 1:
                    time.sleep(1.0)                    # 页间节流，别把自己限流掉
                try:
                    res = api.post_rl("xtop.performance.fs.opp.perfDetail.queryDetailList",
                                      {"params": {"request": {
                                          "queryParam": {"ds": [s, e], "team_id": [str(TEAM_ID)]},
                                          "planType": "KPI_AGENCY", "tabCode": "QSRMX",
                                          "pageIndex": pg, "pageSize": 100}}})
                except RateLimited:
                    raise        # 限流不再在段内打转，交给上层回落缓存/导出通道
                data = res.get("data") or {}
                if hdr is None:
                    hdr = list((data.get("multiHeaders") or [[]])[0])
                    total = data.get("total")
                body = data.get("data") or []
                if not body:
                    empties += 1
                    if empties > 2:          # 空页重试两次再放弃
                        break
                    time.sleep(2)
                    continue
                empties = 0
                ix = {n: i for i, n in enumerate(hdr)}
                for r in body:
                    c = [x.get("content") if isinstance(x, dict) else x for x in r]
                    try:
                        kid = str(c[ix["骑手id"]]).strip()
                        dt = str(c[ix["日期"]]).strip()
                    except (IndexError, KeyError):
                        continue
                    key = (kid, dt)
                    if key in detail:        # 分页会重复返回同一页 → 去重
                        continue
                    detail[key] = 1
                    orders[kid] = orders.get(kid, 0) + int(float(c[ix["完单量"]] or 0))
                    if kid not in first or dt < first[kid]:
                        first[kid] = dt
                got += len(body)
                rows_total += len(body)
                seg_rows += len(body)
                if total and got >= int(total):
                    break
                pg += 1
            pages_total += pg
            if seg_total is None:
                seg_total = total
            if seg_rows:
                break                        # 本段拿到数据 → 下一段
            if seg_try < 2:
                log(f"  ! 段 {seg_d1}~{seg_d2} 整段 0 行 → 第 {seg_try + 2} 次重拉（等 8s）")
                time.sleep(8)
        if not seg_rows:
            complete = False
        elif seg_total and seg_rows < int(seg_total):
            complete = False
    return orders, {"d1": str(d1), "d2": str(d2), "rows": rows_total, "pages": pages_total,
                    "riders": len(orders), "first": first, "complete": complete,
                    "segments": [f"{a}~{b}" for a, b in month_segments(d1, d2)]}


def orders_30d_export(api: Api, days=30, tries=5):
    """近30天完单（导出通道）：perfDetail.exportDetail 一次拿整段「骑手日明细」xlsx。

    2026-11-27 加：queryDetailList 是账号级限流（code=303 请求太频繁），30 天要 30 次翻页，
    必然被打；导出接口一个月只要 1 个请求（实测整月 2980 行 × 31 列），彻底绕开限流。
    返回与 orders_30d 完全同格式（orders{骑手id:单量}, meta），下游不用改。
    """
    import base64
    import io

    import openpyxl

    today = datetime.now(TZ).date()
    d1, d2 = today - timedelta(days=days), today - timedelta(days=1)
    orders, first = {}, {}
    rows_total = 0
    for seg_d1, seg_d2 in month_segments(d1, d2):
        res = api.post_rl("xtop.performance.fs.opp.perfDetail.exportDetail",
                          {"params": {"request": {
                              "queryParam": {"ds": [ms(seg_d1), ms(seg_d2, dtime.max)],
                                             "team_id": [str(TEAM_ID)]},
                              "planType": "KPI_AGENCY", "tabCode": "QSRMX"}}},
                          tries=tries, base=8, cap=40)
        data = res.get("data") or {}
        b64 = data.get("data")
        if not b64:
            raise RuntimeError(f"exportDetail 未返回文件（{seg_d1}~{seg_d2}）: {str(res)[:160]}")
        wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(b64)), data_only=True)
        ws = wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        hdr = [str(x or "").strip() for x in next(it)]
        ix = {n: i for i, n in enumerate(hdr)}
        try:
            i_kid, i_dt, i_ord = ix["骑手id"], ix["日期"], ix["完单量"]
        except KeyError as ex:
            wb.close()
            raise RuntimeError(f"导出表头缺列 {ex}（{hdr[:14]}）")
        for r in it:
            kid = str(r[i_kid] or "").strip()
            if not kid:
                continue
            try:
                o = int(float(r[i_ord] or 0))
            except (TypeError, ValueError):
                o = 0
            rows_total += 1
            orders[kid] = orders.get(kid, 0) + o
            d = _parse_dt(r[i_dt])
            dts = d.isoformat() if d else str(r[i_dt] or "")
            if dts and (kid not in first or dts < first[kid]):
                first[kid] = dts
        wb.close()
    return orders, {"d1": str(d1), "d2": str(d2), "rows": rows_total, "pages": 0,
                    "riders": len(orders), "first": first, "complete": True, "via": "export",
                    "segments": [f"{a}~{b}" for a, b in month_segments(d1, d2)]}


def save_orders_cache(orders, meta):
    """近30天完单当日快照：限流/接口抽风时兜底，别让整块看板因为一个人群接口停摆。"""
    try:
        os.makedirs(os.path.dirname(ORDERS_CACHE), exist_ok=True)
        tmp = ORDERS_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": int(time.time()), "date": datetime.now(TZ).strftime("%F"),
                       "orders": orders, "first": meta.get("first") or {},
                       "meta": {k: meta.get(k) for k in
                                ("d1", "d2", "rows", "pages", "riders", "segments")}},
                      f, ensure_ascii=False)
        os.replace(tmp, ORDERS_CACHE)
    except OSError as ex:
        log(f"  ! 写近30天完单缓存失败: {ex}")


def load_orders_cache(max_age=18 * 3600):
    """max_age 内的快照 → (orders, meta)；否则 None。允许隔日快照：完单量对「>1 单」判定不敏感，
    接口被限流限到当天都没恢复时，也别让整块看板停摆。"""
    try:
        with open(ORDERS_CACHE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    age = time.time() - float(d.get("ts") or 0)
    if age > max_age:
        return None
    orders = {str(k): int(v) for k, v in (d.get("orders") or {}).items()}
    if not orders:
        return None
    meta = dict(d.get("meta") or {})
    meta.update({"first": d.get("first") or {}, "cached_age": int(age), "cached": True,
                 "cached_date": d.get("date"), "riders": len(orders)})
    return orders, meta


# ---------------------------------------------------------------- 4. 台账
def fetch_book(api: Api, template_id: int, label: str, max_pages=80):
    """queryStandingBook 全量分页。pageIndex 是 1 基页码（返回值里的 pageIndex 是偏移量）。

    ⚠️ 首页也会议回空 → 空页 sleep 1.2s 重试 3 次；仍空 → SystemExit，拒绝覆盖看板。
    """
    recs, pg, total = [], 1, None
    empties = 0
    while pg <= max_pages:
        try:
            res = api.post("xtop.ryze.standing.book.fs.queryStandingBook",
                           {"params": {"request": {"templateId": template_id,
                                                   "pageSize": 200, "pageIndex": pg}}})
        except RuntimeError as ex:
            log(f"  ! {label} 第 {pg} 页异常: {ex}")
            empties += 1
            if empties > 3:
                break
            time.sleep(1.2)
            continue
        data = res.get("data") or {}
        if total is None:
            total = data.get("total")
        body = data.get("data") or []
        if not body:
            empties += 1
            log(f"  ! {label} 第 {pg} 页空（第 {empties} 次），1.2s 后重试")
            if empties > 3:
                break
            time.sleep(1.2)
            continue
        empties = 0
        recs.extend(body)
        if total and len(recs) >= int(total):
            break
        pg += 1
    log(f"  {label}: total={total} 实取 {len(recs)} 条 / {pg} 页")
    return recs, total


CK_TEXT = {1: "待检核", 2: "已检核", 3: "被退", 4: "作废"}


def ck_status(rec):
    cr = rec.get("checkResult")
    if cr == 3:
        reason = (rec.get("auditRefuseReason") or "").strip()
        return "被退" + (f"·{reason}" if reason else "")
    if cr == 2:
        desc = (rec.get("auditStatusDesc") or "").strip()
        return "已检核·" + desc if desc else "已检核"
    return CK_TEXT.get(cr, f"未知({cr})")


def fmt_ts(v):
    """createAt 毫秒 / 字符串 → 'MM-DD HH:MM'。"""
    if v is None:
        return "—"
    try:
        n = int(v)
    except (TypeError, ValueError):
        return str(v)[:16]
    if n > 10 ** 11:
        n = n / 1000
    return datetime.fromtimestamp(n, TZ).strftime("%m-%d %H:%M")


def month_start_ms():
    now = datetime.now(TZ)
    return int(datetime(now.year, now.month, 1, tzinfo=TZ).timestamp() * 1000)


# ---------------------------------------------------------------- 5. 测压
def fetch_bp(api: Api):
    """measureAt 毫秒窗口 + current 翻页；FS 账号自动只回本站。"""
    t0, t1 = month_start_ms(), int(time.time() * 1000)
    recs, cur, page_count = [], 1, None
    while cur <= 40:
        res = api.post("xtop.service.score.app.measureBloodPressure.queryKnightBloodPressureFsRecord",
                       {"params": {"request": {"pageNo": cur, "pageSize": 200, "current": cur,
                                               "measureAt": [t0, t1]}}})
        data = res.get("data") or {}
        if page_count is None:
            page_count = data.get("pageCount") or 1
        body = data.get("data") or []
        if not body:
            break
        recs.extend(body)
        if cur >= int(page_count):
            break
        cur += 1
    return recs, {"total": len(recs), "pages": cur}


# ---------------------------------------------------------------- 6. 装备点亮
LIT_KEYS = {
    "xk": ("夏盔是否点亮", "夏盔", "xk", "summer_helmet", "xia_kui"),
    "dk": ("冬盔是否点亮", "冬盔", "dk", "winter_helmet", "dong_kui"),
    "xz": ("夏装是否点亮", "夏装", "xz", "summer_cloth", "xia_zhuang"),
    "dz": ("冬装是否点亮", "冬装", "dz", "winter_cloth", "dong_zhuang"),
    "cx": ("餐箱是否点亮", "餐箱", "cx", "box", "can_xiang"),
}


def _lit(v):
    if isinstance(v, bool):
        return v
    s = str(v if v is not None else "").strip()
    return s in ("1", "1.0", "是", "Y", "y", "true", "True")


def load_equip():
    """读本地 equip_light.json；不存在/坏 → 返回 (None, 原因)，第四段显示暂无数据。"""
    if not os.path.exists(EQUIP_JSON):
        return None, "暂无数" + "据（T-1 需先跑 equip_light_daily.sh）"
    try:
        with open(EQUIP_JSON, encoding="utf-8") as f:
            d = json.load(f)
    except Exception as ex:
        return None, f"equip_light.json 读取失败（{ex}）"
    riders = d.get("riders") or []
    rows = []
    for r in riders:
        name = ""
        for k in ("骑士姓名", "骑手姓名", "name", "knight_name", "knightName"):
            if r.get(k):
                name = str(r[k]).strip()
                break
        item = {"name": name}
        for col, keys in LIT_KEYS.items():
            val = None
            for k in keys:
                if k in r:
                    val = r[k]
                    break
            item[col] = _lit(val)
        need = r.get("是否需要装备", r.get("need"))
        item["need"] = None if need is None else str(need).strip() in ("是", "1", "True", "true")
        rows.append(item)
    as_of = str(d.get("as_of") or "").strip()
    return {"as_of": as_of, "rows": rows, "raw": d}, None


def equip_expired(as_of):
    """as_of（如 20261028）不等于昨天 → 返回 (是否过期, 天数)。"""
    y = (datetime.now(TZ).date() - timedelta(days=1))
    try:
        d = datetime.strptime(as_of, "%Y%m%d").date()
    except (ValueError, TypeError):
        return True, None
    delta = (y - d).days
    return delta > 0, delta


# ---------------------------------------------------------------- 7. 新骑手窗口
def load_newbie_window(roster, reg):
    """窗口名单：优先 station_newbie_window.json 快照；没有就按在职天数 ≤7 天推算（并在页面标注）。"""
    if os.path.exists(NEWBIE_JSON):
        try:
            with open(NEWBIE_JSON, encoding="utf-8") as f:
                d = json.load(f)
            riders = d.get("riders") or []
            out = []
            for r in riders:
                kid = str(r.get("id") or r.get("knightId") or r.get("骑士id") or "").strip()
                first = r.get("first") or r.get("firstRun") or r.get("首跑日期") or ""
                ddl = r.get("ddl") or r.get("deadline") or r.get("完成培训截止日期") or ""
                out.append({
                    "id": kid,
                    "name": (r.get("name") or r.get("骑士姓名") or roster.get(kid, {}).get("name") or "").strip(),
                    "type": r.get("type") or r.get("新骑手类型") or "—",
                    "first": first,
                    "ddl": ddl,
                    "courses": [r.get(k) or "—" for k in
                                ("c1", "c2", "c3", "c4", "c5", "c6")],
                    "done": r.get("done") or "",
                })
            return out, {"source": "snapshot", "as_of": str(d.get("as_of") or ""),
                         "file": NEWBIE_JSON}
        except Exception as ex:
            log(f"  ! 新骑手快照读取失败（{ex}），退化为在职天数推算")
    out = []
    for kid, info in roster.items():
        days = (reg.get(kid) or {}).get("days") or 0
        if days <= 7:
            first = datetime.now(TZ).date() - timedelta(days=max(days - 1, 0))
            out.append({"id": kid, "name": info["name"], "type": "新入职",
                        "first": str(first), "ddl": str(first + timedelta(days=7)),
                        "courses": ["—"] * 6, "done": ""})
    return out, {"source": "registerDayCount", "as_of": "", "file": ""}


def _parse_dt(s):
    """解析 'YYYY-MM-DD' / 'YYYY/MM/DD' / 'YYYYMMDD' / 'MM-DD'（无年份按今年，落后 >30 天判明年）。"""
    s = str(s or "").strip()
    if not s:
        return None
    today = datetime.now(TZ).date()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    for fmt in ("%m-%d", "%m/%d"):
        try:
            d = datetime.strptime(s[:5], fmt).date().replace(year=today.year)
        except ValueError:
            continue
        if (today - d).days > 30:
            d = d.replace(year=today.year + 1)
        return d
    return None


def days_left(first, ddl):
    """距离截止天数＝截止日 − 今天。ddl 缺失时按 首跑+7 天。
    ⚠️ 快照 JSON 里的 left 会过期，一律不用，只用它的 ddl / first。"""
    today = datetime.now(TZ).date()
    d = _parse_dt(ddl)
    if d is None:
        f = _parse_dt(first)
        d = f + timedelta(days=7) if f else None
    return None if d is None else (d - today).days


# ---------------------------------------------------------------- 计算
def build():
    api = Api()
    now = datetime.now(TZ)
    month_last = (date(now.year + (now.month == 12), (now.month % 12) + 1, 1) - timedelta(days=1))

    log("① 在册名册…")
    roster = fetch_roster(api)
    log(f"  名册 {len(roster)} 人")
    if not roster:
        raise SystemExit("✗ 名册为空（knights_info 拉不到），拒绝覆盖看板")

    log("② 在职天数…")
    reg = fetch_register_days(api)
    log(f"  knightQuery {len(reg)} 人")

    log("③ 近 30 天完单（导出接口，每月 1 个请求）…")
    orders, ometa, err = {}, {}, None
    cached_pre = load_orders_cache()
    try:
        # 有当日快照就少纠缠（限流时最多耗 ~24s），没快照才硬撑（最多 ~2 分钟）
        orders, ometa = orders_30d_export(api, tries=3 if cached_pre else 6)
    except RateLimited as ex:
        err = ex
    except Exception as ex:          # 导出通道异常（权限/格式变化）→ 退回逐页拉取
        log(f"  ! 导出通道不可用（{ex}）→ 退回逐页拉取")
        try:
            orders, ometa = orders_30d(api)
        except (RateLimited, RuntimeError) as ex2:
            err = ex2
    if not orders or not ometa.get("complete", True):
        cached = load_orders_cache()
        if cached and cached[0]:
            log(f"  ! 完单明细不完整（{err or '残页/空'}）→ 回落 {cached[1]['cached_age'] // 60} 分钟前的快照"
                f"（{cached[1].get('cached_date')}）")
            orders, ometa = cached
        elif err:
            raise err
    if orders and ometa.get("complete", True):
        save_orders_cache(orders, ometa)
    log(f"  明细 {ometa.get('rows', 0)} 行 / {ometa.get('pages', 0)} 页 / {ometa['riders']} 人有单 "
        f"· 段 {','.join(ometa.get('segments') or [])}"
        f" · {ometa.get('via') or ('缓存快照' if ometa.get('cached') else '翻页')}")

    # ---- 应做人群：在册 ∩ 近30天完单>1 ∩ 在职≥7天 ∩ 剔除「当前绑定未满7天」的新人
    win, wmeta = load_newbie_window(roster, reg)
    # 2026-12-09：绑定未满 7 天的人要剔出应做人群，但窗口快照只留「还在窗口内」的人，
    #   窗口一空（窗口内骑手全部完成培训）就丢了绑定日期 → 这批人又混回来（公司明细对账发现 4 人）。
    #   所以每天把快照 first 留底，窗口空时用近 30 天首单日兜底。
    safety_pop.sync_window(win)
    safety_pop.seed_from_orders(ometa.get("first") or {})
    bi = safety_pop.info()
    recent_bound = safety_pop.recent(7)
    stopped = {k for k, v in roster.items() if safety_pop.is_stopped(v.get("available"))}
    pop = []
    cand = {k for k, i in roster.items()
            if orders.get(k, 0) > POP_MIN_ORDERS
            and ((reg.get(k) or {}).get("days") or 0) >= POP_MIN_DAYS}
    stopped_in = cand & stopped
    # 2026-12-14 用户定「按公司口径」：平台停用(available_status=0)不等于离职 ——
    #   公司明细里「停用但近 7 天还在跑单」的人照算在职（杨天莹/陈飞洋/苏海威/许树豪/王荣华/罗俊南），
    #   只有「停用 + 近 7 天 0 单 0 在线」才算走人（关东海/曹特/王临博/韩增）。
    stopped_idle = {k for k in stopped_in
                    if not ((reg.get(k) or {}).get("orders7") or 0) > 0
                    and not ((reg.get(k) or {}).get("online") or 0) > 0}
    recent_in = cand & recent_bound
    for kid in cand:
        if kid in stopped_idle:    # 停用且已无活跃 → 公司不算在职，剔
            continue
        if kid in recent_in:       # 当前绑定未满 7 天：平台判「不需要」
            continue
        pop.append(kid)
    pop_set = set(pop)
    log(f"  应做人群 POP={len(pop)}（名册{len(roster)} · 完单>1 {sum(1 for k in roster if orders.get(k,0)>POP_MIN_ORDERS)} "
        f"· 在职≥7 {sum(1 for k in roster if ((reg.get(k) or {}).get('days') or 0)>=POP_MIN_DAYS)} "
        f"· 停用仍活跃保入 {len(stopped_in - stopped_idle)} · 剔停用无活跃 {len(stopped_idle)} "
        f"· 剔除绑定未满7天 {len(recent_in)}｜绑定库 {bi['n']} 条(snapshot {bi['snapshot']})）")
    if os.environ.get("SAF_DIAG") == "1":
        td = now.date()
        for kid, dt in sorted(ometa["first"].items(), key=lambda kv: kv[1], reverse=True)[:14]:
            d = _parse_dt(dt)
            if d and (td - d).days <= 14 and kid in roster:
                log(f"    diag 首单 {dt} ({(td-d).days}天前) {roster[kid]['name']}")

    if not pop_set:
        raise SystemExit("✗ 应做人群 POP=0（近30天完单为空且无当日快照可回落），拒绝覆盖看板")

    log("④ 台账 570332 餐箱消毒…")
    dis_recs, dis_total = fetch_book(api, TPL_DISINFECT, "消毒570332")
    log("⑤ 台账 511900 三级教育卡…")
    edu_recs, edu_total = fetch_book(api, TPL_EDU, "教育卡511900")

    if not dis_recs:
        raise SystemExit("✗ 消毒台账 0 条（首页/整段空），拒绝覆盖看板")
    if not edu_recs:
        raise SystemExit("✗ 三级教育卡台账 0 条，拒绝覆盖看板")

    t0ms = month_start_ms()

    # ---- 消毒：本月上传（createAt 在本月），按人取 max(createAt) 那条定状态
    dis_by = {}
    for r in dis_recs:
        kid = str(r.get("knightInfoId") or "").strip()
        if kid not in roster:
            continue                    # 归站只能 knightInfoId ∩ 名册 id（姓名绝不当键）
        try:
            ca = int(r.get("createAt") or 0)
        except (TypeError, ValueError):
            ca = 0
        if ca < t0ms:
            continue
        dis_by.setdefault(kid, []).append(r)

    dis_upload, dis_pass, dis_pending = set(), set(), []
    for kid, rs in dis_by.items():
        rs.sort(key=lambda x: int(x.get("createAt") or 0), reverse=True)
        dis_upload.add(kid)
        if any(x.get("checkResult") == 2 for x in rs):
            dis_pass.add(kid)
        latest = rs[0]
        if latest.get("checkResult") in (1, 3):
            dis_pending.append({
                "kid": kid,
                "name": roster[kid]["name"],
                "mobile": roster[kid].get("mobile") or "",
                "at": int(latest.get("createAt") or 0),
                "at_s": fmt_ts(latest.get("createAt")),
                "creator": (latest.get("creatorName") or "—").strip() or "—",
                "checker": (latest.get("checkerName") or "—").strip() or "—",
                "status": ck_status(latest),
            })
    dis_pending.sort(key=lambda x: x["at"], reverse=True)
    dis_pending_pop_n = sum(1 for r in dis_pending if r.get("kid") in pop_set)
    dis_pending_out_n = len(dis_pending) - dis_pending_pop_n

    dis_upload_pop = dis_upload & pop_set
    dis_pass_pop = dis_pass & pop_set
    dis_todo = sorted(pop_set - dis_upload, key=lambda k: roster[k]["name"])
    if not dis_upload and pop_set:
        # 拉漏 vs 真·0：同一份全量记录里，全商本月已有上传记录 = 台账通道正常、
        # 本站确实一条没传（2026-12-04 起：月初豁免到期后本站真 0 会天天被误拦停更）
        comp_month = sum(1 for r in dis_recs
                         if int(r.get("createAt") or 0) >= t0ms)
        if comp_month > 0:
            log(f"! 本站本月消毒已上传为 0，但全商本月台账 {comp_month} 条（拉取正常）→ 视为真 0，放行")
        elif datetime.now(TZ).day <= 3:
            # 月初 1–3 号台账本来就是 0 条（全商都没传），属正常，不能当漏拉拦掉整页
            log("! 本月消毒已上传为 0（月初 1–3 号属正常）→ 放行，看板照常重出")
        else:
            raise SystemExit("✗ 本月消毒已上传为 0（POP=%d）→ 视为漏拉，拒绝覆盖看板" % len(pop_set))

    # ---- 测压：本站 stationId，同人取当月末次
    log("⑥ 测压…")
    bp_recs, bpmeta = fetch_bp(api)
    bp_by = {}
    for r in bp_recs:
        if str(r.get("stationId") or "") != str(TEAM_ID):
            continue
        kid = str(r.get("knightId") or "").strip()
        if not kid:
            continue
        prev = bp_by.get(kid)
        if prev is None or int(r.get("measureAt") or 0) > int(prev.get("measureAt") or 0):
            bp_by[kid] = r
    log(f"  测压记录 {bpmeta['total']} 条 / 本站去重 {len(bp_by)} 人")

    bad = []
    for kid, r in bp_by.items():
        if kid not in roster:          # 明细只列在册骑手（离职人不在名册）
            continue
        sys_v = int(r.get("systolic") or 0)
        dia_v = int(r.get("diastolic") or 0)
        if sys_v > BP_SYS_BAD or dia_v > BP_DIA_BAD:
            bad.append({
                "name": (r.get("knightName") or roster.get(kid, {}).get("name") or "").strip(),
                "mobile": (roster.get(kid, {}) or {}).get("mobile") or "",
                "at": int(r.get("measureAt") or 0),
                "at_s": (r.get("measureAtDesc") or "").strip()[:14],
                "lv": r.get("bloodPressureLevelDesc") or "—",
                "sys": sys_v, "dia": dia_v, "pulse": r.get("pulse") or "—",
            })
    bad.sort(key=lambda x: x["at"], reverse=True)
    bad_last_ids = {kid for kid, r in bp_by.items()
                    if int(r.get("systolic") or 0) > BP_SYS_BAD or int(r.get("diastolic") or 0) > BP_DIA_BAD}
    bp_tested_pop = set(bp_by) & pop_set
    bp_normal_pop = bp_tested_pop - bad_last_ids        # 未测 ≠ 正常
    bp_todo = sorted(pop_set - set(bp_by), key=lambda k: roster[k]["name"])

    # ---- 待办名单附「实时状态 + 当前位置」（2026-12-11 用户要求表头：序号｜骑手｜电话｜状态｜当前位置）
    loc_by = {}
    try:
        merged = [{"id": k, "name": roster[k]["name"], "mobile": roster[k].get("mobile") or ""}
                  for k in list(dis_todo) + [x for x in bp_todo if x not in set(dis_todo)]]
        for _row in safety_loc.annotate(merged):
            loc_by[_row["id"]] = _row
        log(f"  实时状态/位置：{len(loc_by)} 人")
    except Exception as ex:                                    # noqa: BLE001
        log(f"  ! 实时位置标注失败（表格状态/位置显示 —）：{type(ex).__name__}: {ex}")

    def _items(kids):
        out = []
        for k in kids:
            lr = loc_by.get(k) or {}
            out.append({"n": roster[k]["name"], "m": roster[k].get("mobile") or "", "id": k,
                        "st": lr.get("st") or "未定位", "st_cls": lr.get("st_cls") or "gy",
                        "addr": lr.get("addr") or "—", "loc_at": lr.get("loc_at") or ""})
        return out

    # ---- 三级教育卡
    edu_by = {}
    for r in edu_recs:
        kid = str(r.get("knightInfoId") or "").strip()
        if kid not in roster:
            continue
        edu_by.setdefault(kid, []).append(r)
    for kid in edu_by:
        edu_by[kid].sort(key=lambda x: (str(x.get("dateInfo") or ""), int(x.get("id") or 0)), reverse=True)

    edu_pending, edu_none = [], []
    for r in win:
        kid = r["id"]
        recs = edu_by.get(kid) or []
        if not recs:
            edu_none.append(r)
            continue
        latest = recs[0]
        if latest.get("checkResult") in (1, 3):
            edu_pending.append({
                "name": r["name"], "at": int(latest.get("createAt") or 0),
                "at_s": fmt_ts(latest.get("createAt")),
                "creator": (latest.get("creatorName") or "—").strip() or "—",
                "checker": (latest.get("checkerName") or "—").strip() or "—",
                "status": ck_status(latest),
            })
    edu_pending.sort(key=lambda x: x["at"], reverse=True)

    # ---- 装备点亮
    equip, equip_err = load_equip()

    m = {
        "now": now, "month_label": f"{now.month} 月", "month_last": str(month_last),
        "roster_n": len(roster), "pop_n": len(pop), "recent_bound": len(recent_in),
        "stopped_n": len(stopped_in - stopped_idle), "stopped_idle_n": len(stopped_idle),
        "orders_meta": ometa, "reg_n": len(reg),
        "dis": {"upload": len(dis_upload_pop), "pass": len(dis_pass_pop),
                "pending_n": len(dis_pending), "todo": [roster[k]["name"] for k in dis_todo],
                "todo_items": _items(dis_todo),
                "all_upload": len(dis_upload), "all_pass": len(dis_pass)},
        "dis_pending_pop_n": dis_pending_pop_n, "dis_pending_out_n": dis_pending_out_n,
        "bp": {"tested": len(bp_tested_pop), "normal": len(bp_normal_pop),
               "bad_n": len(bad), "todo": [roster[k]["name"] for k in bp_todo],
               "todo_items": _items(bp_todo),
               "all_tested": len(bp_by)},
        "win": {"rows": win, "meta": wmeta, "pending": edu_pending, "none": edu_none},
        "equip": equip, "equip_err": equip_err,
        "dis_pending": dis_pending, "bad": bad,
    }
    return m


# ---------------------------------------------------------------- 渲染
def pct(a, b):
    if not b:
        return 100.0
    return min(100.0, a * 100.0 / b)


def rate_txt(a, b):
    return f"{pct(a, b):.0f}%"


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


CSS = """
:root{--ink:#12212f;--ink2:#465a6e;--ink3:#7d8fa2;--line:#e3eaf1;--bg:#f4f7fa;
--teal:#0e9384;--blue:#1f6feb;--amber:#d97706;--red:#dc2626;--green:#15803d}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",Arial,sans-serif}
.wrap{max-width:none;margin:0;padding:18px 34px 40px}
header{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;
background:linear-gradient(120deg,#0f2b45,#123f5c 60%,#0e5a6b);color:#fff;
border-radius:14px;padding:18px 20px;box-shadow:0 6px 18px rgba(15,43,69,.18)}
header h1{margin:0 0 6px;font-size:21px;letter-spacing:.5px}
header .sub{font-size:13px;color:#c9dceb}
header .sub b{color:#fff}
#safcd{background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.22);
border-radius:10px;padding:8px 12px;min-width:210px;text-align:center;flex:0 0 auto}
#safcd .t{font-size:11px;color:#bcd3e6;letter-spacing:.4px}
#safcd .v{font-size:17px;font-weight:700;font-variant-numeric:tabular-nums;margin:2px 0}
#safcd .n{font-size:11px;color:#c9dceb;line-height:1.4}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:14px 0 18px}
.card{background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px 14px 12px;
box-shadow:0 1px 3px rgba(18,33,47,.05)}
.card .k{font-size:12px;color:var(--ink3);letter-spacing:.4px}
.card .v{font-size:27px;font-weight:700;margin:4px 0 2px;font-variant-numeric:tabular-nums}
.card .s{font-size:12px;color:var(--ink2)}
.bar{height:6px;border-radius:4px;background:#eef2f6;overflow:hidden;margin:8px 0 6px}
.bar i{display:block;height:100%;border-radius:4px;background:var(--teal)}
.bar i.warn{background:var(--amber)} .bar i.bad{background:var(--red)}
section{background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 18px 14px;
margin:0 0 14px;box-shadow:0 1px 3px rgba(18,33,47,.05)}
section h2{margin:0 0 4px;font-size:16px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
section h2 .tag{font-size:11px;font-weight:600;color:#fff;background:var(--blue);
border-radius:20px;padding:2px 9px;letter-spacing:.3px}
section h2 .tag.o{background:var(--amber)} section h2 .tag.g{background:var(--teal)}
section h2 .tag.r{background:var(--red)}
section .meta{font-size:12px;color:var(--ink3);margin:0 0 10px}
h3{font-size:13px;margin:16px 0 6px;color:var(--ink2);font-weight:600}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 4px}
.names{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:1px 22px;margin:8px 0 6px}
.names span{display:flex;gap:7px;align-items:baseline;padding:3px 0;font-size:13px;color:var(--ink2);white-space:nowrap}
.names span i{font-style:normal;font-size:11px;color:#9aa9bb;font-variant-numeric:tabular-nums;min-width:23px;text-align:right;flex:none}
.names span a.tel{font-style:normal;font-size:11.5px;color:#8496aa;text-decoration:none;font-variant-numeric:tabular-nums;margin-left:2px}
.names span a.tel:hover{color:#0b62c4;text-decoration:underline}
td.phone a.tel{color:#41576e;text-decoration:none;font-variant-numeric:tabular-nums}
td.phone a.tel:hover{color:#0b62c4;text-decoration:underline}
td.phone span.no{color:#b9c4d0}
.names span.ok{color:#0f766e;font-weight:600}
.chips span{background:#fff7ed;border:1px solid #fed7aa;color:#9a3412;border-radius:6px;
padding:2px 8px;font-size:12.5px}
.chips span.ok{background:#ecfdf5;border-color:#a7f3d0;color:#065f46}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:560px}
table.w12{min-width:1210px}
table.w12 th{white-space:nowrap}
th,td{border-bottom:1px solid var(--line);padding:7px 7px;text-align:center;vertical-align:middle}
th{background:#f7fafc;color:var(--ink2);font-weight:600;font-size:12px;white-space:normal;
line-height:1.3;position:sticky;top:0}
tbody tr:hover{background:#f9fbfd}
td.num,th.num{text-align:center;font-variant-numeric:tabular-nums}
.tblbox{max-height:420px;overflow:auto;border:1px solid var(--line);border-radius:9px}
.strip{display:flex;gap:18px;flex-wrap:wrap;margin:6px 0 10px;padding:9px 14px;border:1px solid var(--line);border-radius:10px}
.strip span{font-size:12.5px;color:var(--ink2);display:flex;align-items:baseline;gap:6px}
.strip b{font-size:18px;font-weight:700;color:var(--ink);font-variant-numeric:tabular-nums}
.strip b.c-n{color:var(--amber)}.strip b.c-w{color:var(--blue)}.strip b.c-o{color:var(--green)}.strip b.c-d{color:var(--teal)}
.edu table{width:100%}
.edu th{font-size:11.5px;color:var(--ink3);font-weight:600;text-align:center;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
.edu td{padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:middle;font-size:13px}
.edu tr:last-child td{border-bottom:0}
.who{text-align:center}
.who b{font-weight:600;color:var(--ink);font-size:13.5px}
.who span{display:block;font-size:11px;color:var(--ink3);font-variant-numeric:tabular-nums;margin-top:2px}
.cg{display:flex;align-items:center;justify-content:center;gap:3px}
.cd{width:13px;height:13px;border-radius:3px;border:1px dashed rgba(120,140,165,.6);display:inline-block}
.cd.on{background:var(--green);border:1px solid var(--green);opacity:.92}
.cd.na{opacity:.35}
.cn{font-size:11.5px;color:var(--ink3);margin-left:6px;font-weight:600;font-variant-numeric:tabular-nums}
.bg{font-size:11.5px;padding:2px 8px;border-radius:999px;border:1px solid;white-space:nowrap}
.bg.bn{color:var(--amber);border-color:rgba(217,119,6,.5);background:rgba(217,119,6,.10)}
.bg.bw{color:var(--blue);border-color:rgba(31,111,235,.5);background:rgba(31,111,235,.10)}
.bg.bo{color:var(--green);border-color:rgba(21,128,61,.5);background:rgba(21,128,61,.10)}
.bg.gy{color:#7d8fa2;border-color:rgba(125,143,162,.45);background:rgba(125,143,162,.10)}
.loc .em{display:block;font-size:11px;color:var(--ink3);font-style:normal;margin-top:2px;font-variant-numeric:tabular-nums}
table.todo{min-width:0}
td.who2 b{font-weight:600;color:var(--ink);font-size:13px}
td.who2 span{display:block;font-size:11px;color:var(--ink3);font-variant-numeric:tabular-nums;margin-top:2px}
.stc .em{display:block;font-size:11px;color:var(--ink3);font-style:normal;margin-top:3px}
.lf.soon{color:var(--amber);font-weight:600}.lf.late{color:var(--red);font-weight:600}
.rc.ok{color:var(--green);font-weight:600}.rc.no{color:var(--red)}
.lg{font-size:11.5px;color:var(--ink3);margin:8px 0 0;line-height:1.7}
.hnote{font-size:12px;color:#7d8fa2;font-weight:400}
table th,table td{text-align:center}
@media(max-width:640px){
 .strip{gap:12px 16px;padding:8px 12px}.strip b{font-size:16px}
 .edu{max-height:none}
 .edu table{min-width:0}
 .edu table,.edu tbody,.edu tr,.edu td{display:block;width:100%}
 .edu thead{display:none}
 .edu tr{border-bottom:1px solid var(--line);padding:11px 12px}
 .edu tr:last-child{border-bottom:0}
 .edu td{border:0;padding:2.5px 0;display:flex;align-items:center;justify-content:space-between;gap:10px;text-align:right}
 .edu td[data-l]:before{content:attr(data-l);color:var(--ink3);font-size:12px;font-weight:400;flex:none;text-align:left}
 .edu td:first-child{padding-bottom:7px;border-bottom:1px dashed rgba(120,140,165,.28);margin-bottom:4px}
 .edu td:first-child:before{content:''}
 .edu .who span{display:inline;margin-left:8px}
 .cg{flex:none}
 /* 待办名单表（序号｜骑手｜电话｜状态｜当前位置）在窄屏压成 5 列不横滚 */
 table.todo{table-layout:fixed;min-width:0}
 table.todo th,table.todo td{padding:6px 2px;font-size:11.5px}
 table.todo th:nth-child(1),table.todo td:nth-child(1){width:26px}
 table.todo th:nth-child(2),table.todo td:nth-child(2){width:54px}
 table.todo th:nth-child(3),table.todo td:nth-child(3){width:86px}
 table.todo th:nth-child(4),table.todo td:nth-child(4){width:48px}
 table.todo td.who2 span{display:none}
 table.todo td.phone a.tel{font-size:11px}
 table.todo .loc{word-break:break-all;line-height:1.45;font-size:11px;text-align:left}
 table.todo .loc .em{font-size:10px}
 table.todo .bg{font-size:10.5px;padding:1px 5px}
}
.empty{color:var(--ink3);font-size:13px;padding:10px 0}
.warn-txt{color:var(--red);font-weight:600}
.mono{font-variant-numeric:tabular-nums}
footer{color:var(--ink3);font-size:12px;line-height:1.7;padding:6px 2px 0}
footer b{color:var(--ink2)}
@media(max-width:900px){.cards{grid-template-columns:repeat(2,1fr)}}
@media(max-width:560px){.wrap{padding:10px}.cards{grid-template-columns:1fr}header{flex-direction:column}}
body.embed header{display:none} body.embed .wrap{padding-top:8px}
/* ── 暗色（工作台 C2 外壳注入 html[data-theme=dark]） ── */
html[data-theme="dark"]{--ink:#e8eefb;--ink2:#a9b8cd;--ink3:#6f7f96;--line:rgba(255,255,255,.10);
--bg:#070b14;--teal:#3ddcff;--blue:#7c5cff;--amber:#ffa53d;--red:#ff4d8d;--green:#22d3a5}
html[data-theme="dark"] body{background:var(--bg);color:var(--ink)}
html[data-theme="dark"] header{background:linear-gradient(120deg,#0a1524,#102033 60%,#0b2a33);
box-shadow:0 6px 18px rgba(0,0,0,.45)}
html[data-theme="dark"] header .sub{color:#93a7c0} html[data-theme="dark"] header .sub b{color:#fff}
html[data-theme="dark"] #safcd{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.14)}
html[data-theme="dark"] .card,html[data-theme="dark"] section{background:rgba(255,255,255,.045);
border-color:rgba(255,255,255,.10);box-shadow:0 14px 34px rgba(0,0,0,.35)}
html[data-theme="dark"] .card .k,html[data-theme="dark"] section .meta{color:var(--ink3)}
html[data-theme="dark"] .bar{background:rgba(255,255,255,.10)}
html[data-theme="dark"] th{background:rgba(255,255,255,.05);color:#a9b8cd}
html[data-theme="dark"] th,html[data-theme="dark"] td{border-bottom-color:rgba(255,255,255,.08)}
html[data-theme="dark"] tbody tr:hover{background:rgba(255,255,255,.035)}
html[data-theme="dark"] .tblbox{border-color:rgba(255,255,255,.10)}
html[data-theme="dark"] .chips span{background:rgba(255,165,61,.12);border-color:rgba(255,165,61,.34);color:#ffc078}
html[data-theme="dark"] .chips span.ok{background:rgba(34,211,165,.12);border-color:rgba(34,211,165,.32);color:#7ff0cd}
html[data-theme="dark"] .empty,html[data-theme="dark"] footer{color:var(--ink3)}
html[data-theme="dark"] h3{color:var(--ink2)}
html[data-theme="dark"] .names span a.tel{color:#8ea3b8}
html[data-theme="dark"] td.phone a.tel{color:#cfe0f2}
html[data-theme="dark"] td.phone span.no{color:#6f8098}
"""

CD_JS = """
(function(){
  var RUNS=[8,9,10,11,12,13,14,15,16,17,18,19,20,21,22];
  var box=document.getElementById('safcd'); if(!box) return;
  var vEl=box.querySelector('.v'), nEl=box.querySelector('.n');
  function pad(n){return (n<10?'0':'')+n;}
  function nextRun(now){
    var d=new Date(now.getTime()), y=d.getFullYear(), m=d.getMonth(), day=d.getDate();
    for(var i=0;i<40;i++){
      var cand=new Date(y,m,day+i);
      if((cand.getDate()!==day&&i===0)) continue;
      var dom=cand.getDate();
      if(dom>28) continue;                       // 每月 29 号起停更
      for(var j=0;j<RUNS.length;j++){
        var t=new Date(cand.getFullYear(),cand.getMonth(),dom,RUNS[j],0,0,0);
        if(t.getTime()>now.getTime()+1000) return t;
      }
    }
    return null;
  }
  function label(t,now){
    var d0=new Date(now.getFullYear(),now.getMonth(),now.getDate());
    var d1=new Date(t.getFullYear(),t.getMonth(),t.getDate());
    var dd=Math.round((d1-d0)/86400000);
    if(dd===0) return '今天'; if(dd===1) return '明天'; if(dd===2) return '后天';
    return (t.getMonth()+1)+'月'+t.getDate()+'日';
  }
  function tick(){
    var now=new Date();
    var t=nextRun(now);
    if(!t){ vEl.textContent='已停更'; nEl.innerHTML='每月 29 号起停更<br>测压每 60 秒实时'; setTimeout(tick,1000); return; }
    var ms=t.getTime()-now.getTime();
    var sec=Math.floor(ms/1000), hh=Math.floor(sec/3600), mm=Math.floor((sec%3600)/60), ss=sec%60;
    var txt = ms>=86400000 ? (Math.floor(sec/86400)+'天'+(hh%24)+'小时'+(mm>0?mm+'分':''))
                           : (hh>0 ? (hh+'小时'+mm+'分'+pad(ss)+'秒') : (mm+'分'+pad(ss)+'秒'));
    vEl.textContent=txt;
    nEl.innerHTML=label(t,now)+' '+pad(t.getHours())+':00 重算 · 消毒 / 教育卡<br>测压每 60 秒实时';
    if(ms<=0){ vEl.textContent='正在重算中…'; nEl.innerHTML='消毒 / 教育卡约 1 分钟后自动刷新';
      setTimeout(function(){location.reload();},70000); return; }
    setTimeout(tick,1000);
  }
  tick();
})();
"""

# 测压 60 秒实时（数据源 live_safety_cy.json，由 safety_cy_live.py + launchd 写；没有就灰字降级）
CY_JS = """
(function(){
  var st=document.getElementById('cy-stamp'); if(!st) return;
  function set(id,txt){var e=document.getElementById(id); if(e) e.textContent=txt;}
  function gray(msg){ st.textContent=msg; st.style.color='#7d8fa2'; }
  function pull(){
    fetch('live_safety_cy.json?t='+Date.now(),{cache:'no-store'})
      .then(function(r){ if(!r.ok) throw new Error('HTTP '+r.status); return r.json(); })
      .then(function(d){
        if(!d || !d.ts_epoch) throw new Error('empty');
        var pop=d.pop_n||0, tested=d.tested_n||0;
        var rate=d.rate!=null?d.rate:(pop?Math.min(100,tested*100/pop):100);
        set('cy-v',(Math.round(rate*10)/10)+'%');
        set('cy-small','本月已测 '+tested+' / 应做 '+pop);
        var bar=document.getElementById('cy-bar');
        if(bar){ bar.style.width=Math.min(100,rate)+'%';
          bar.className = rate>=95?'':(rate>=85?'warn':'bad'); }
        set('cy-n',tested); set('cy-todo',d.todo_n!=null?d.todo_n:(pop-tested));
        var hd=document.getElementById('hd-cy'); if(hd) hd.textContent=Math.round(rate)+'%';
        var h=document.getElementById('cy-h2');
        if(h && h.firstChild && d.todo_n!=null){
          h.firstChild.textContent = h.firstChild.textContent.replace(/（\\d+ 人）/,'（'+d.todo_n+' 人）');
        }
        var tb=document.getElementById('cy-todo-tbody');
        if(tb){
          var items = d.todo_items || (d.todo||[]).map(function(n){return {n:n,m:''};});
          tb.innerHTML = items.length ? items.map(function(x,i){
            var ph = x.m ? '<a class="tel" href="tel:'+x.m+'">'+x.m+'</a>' : '<span class="no">—</span>';
            var loc = (x.addr || '—') + (x.at ? '<em class="em">'+x.at+' 定位</em>' : '');
            return '<tr><td class="num">'+(i+1)+'</td>'
                 + '<td class="who2"><b>'+x.n+'</b><span>'+(x.id||'')+'</span></td>'
                 + '<td class="phone">'+ph+'</td>'
                 + '<td><span class="bg '+(x.st_cls||'gy')+'">'+(x.st||'未定位')+'</span></td>'
                 + '<td class="loc">'+loc+'</td></tr>';
          }).join('') : '<tr><td colspan="5" class="empty">全员已测</td></tr>';
          var th=document.getElementById('cy-todoh2');
          if(th && d.todo_n!=null && th.firstChild){
            var base = th.firstChild.textContent.split('（')[0];
            th.firstChild.textContent = base+'（'+d.todo_n+' 人）';
          }
        }
        var bh=document.getElementById('cy-badh2'), bb=document.getElementById('cy-badbody');
        if(bh && d.bad_n!=null){
          bh.textContent = d.bad_n? ('本月已测·血压不合格（'+d.bad_n+' 人）') : '本月已测·血压不合格（0 人）';
        }
        if(bb && d.bad){
          bb.innerHTML = d.bad.length? d.bad.map(function(r){
            var ph = r.mobile ? '<a class="tel" href="tel:'+r.mobile+'">'+r.mobile+'</a>' : '—';
            return '<tr><td>'+r.name+'</td><td class="phone">'+ph+'</td><td class="mono">'+r.at+'</td><td>'+r.lv+'</td>'+
                   '<td class="num">'+r.sys+'</td><td class="num">'+r.dia+'</td><td class="num">'+r.pulse+'</td></tr>';
          }).join('') : '<tr><td colspan="7" class="empty">无</td></tr>';
        }
        var ts=new Date((d.ts_epoch||0)*1000);
        st.textContent='实时 · 数据 '+('0'+ts.getHours()).slice(-2)+':'+('0'+ts.getMinutes()).slice(-2)+
                       ':'+('0'+ts.getSeconds()).slice(-2)+' 刷新';
        st.style.color='#0e9384';
      })
      .catch(function(){ gray('实时刷新不可用（请在工作台 :8765 里打开；静态值仍有效）'); });
  }
  pull(); setInterval(pull,60000);
})();
"""

EQ_JS = """
(function(){
  var COL={all:['xk','dk','xz','dz','cx'],xia:['xk','xz','cx'],dong:['dk','dz','cx']};
  function apply(view){
    var tbl=document.getElementById('eq-tbl'); if(!tbl) return;
    var keep=COL[view]||COL.all;
    tbl.querySelectorAll('[data-c]').forEach(function(el){
      el.style.display = keep.indexOf(el.getAttribute('data-c'))>=0 ? '' : 'none';
    });
    var rows=tbl.querySelectorAll('tbody tr');
    var shown=0;
    rows.forEach(function(tr){
      var ok = view==='all' || tr.getAttribute('data-'+view)==='0';
      tr.style.display = ok ? '' : 'none'; if(ok) shown++;
    });
    var c=document.getElementById('eq-cnt'); if(c) c.textContent=shown;
    document.querySelectorAll('#eq-pills button').forEach(function(b){
      b.classList.toggle('on', b.getAttribute('data-view')===view);
    });
  }
  document.querySelectorAll('#eq-pills button').forEach(function(b){
    b.onclick=function(){ apply(b.getAttribute('data-view')); };
  });
  apply('all');
})();
"""


def render(m):
    now = m["now"]
    pop = m["pop_n"]
    dis, bp, win, equip = m["dis"], m["bp"], m["win"], m["equip"]

    dis_rate = pct(dis["upload"], pop)
    dis_pass_rate = pct(dis["pass"], pop)
    bp_rate = pct(bp["tested"], pop)
    bp_pass_rate = pct(bp["normal"], pop)

    def bar_cls(r):
        return "" if r >= 98 else ("warn" if r >= 90 else "bad")

    # ---- 装备点亮段：2026-11-01 用户要求从工作台下线（脚本/数据保留，不再渲染）
    eq_section = ""

    # ---- 消毒段
    def tel(m):
        m = (m or "").strip()
        return (f'<a class="tel" href="tel:{m}">{m}</a>' if m else '<span class="no">—</span>')

    def todo_table(items, tbody_id="", empty_txt="—"):
        """待办名单表：序号｜骑手｜电话｜状态｜当前位置（2026-12-11 用户定表头，勿改列序）。"""
        rows = []
        for i, it in enumerate(items, 1):
            loc_em = (f'<em class="em">{esc(it.get("loc_at"))} 定位</em>'
                      if it.get("loc_at") else "")
            rows.append(
                f'<tr><td class="num">{i}</td>'
                f'<td class="who2"><b>{esc(it.get("n"))}</b>'
                f'<span>{esc(str(it.get("id") or ""))}</span></td>'
                f'<td class="phone">{tel(it.get("m"))}</td>'
                f'<td><span class="bg {esc(it.get("st_cls") or "gy")}">'
                f'{esc(it.get("st") or "未定位")}</span></td>'
                f'<td class="loc">{esc(it.get("addr") or "—")}{loc_em}</td></tr>')
        tbid = f' id="{tbody_id}"' if tbody_id else ""
        body = "".join(rows) or f'<tr><td colspan="5" class="empty">{empty_txt}</td></tr>'
        return ('<div class="tblbox"><table class="todo"><thead><tr>'
                '<th class="num">序号</th><th>骑手</th><th>电话</th><th>状态</th><th>当前位置</th>'
                f'</tr></thead><tbody{tbid}>{body}</tbody></table></div>')

    dis_rows = "".join(
        f'<tr><td>{esc(r["name"])}</td><td class="phone">{tel(r.get("mobile"))}</td>'
        f'<td class="mono">{r["at_s"]}</td><td>{esc(r["creator"])}</td>'
        f'<td>{esc(r["checker"])}</td><td>{esc(r["status"])}</td></tr>' for r in m["dis_pending"])
    dis_extra = ""
    if m["dis_pending_out_n"]:
        dis_extra = (f'· 应做人群内 {m["dis_pending_pop_n"]} 人 · 另 {m["dis_pending_out_n"]} 人'
                     f'在应做人群外·新入职已上传')
    dis_section = f"""
 <section>
  <h2>一、餐箱消毒 · 本月待传 <span class="tag o" id="dis-todo-n">{len(dis['todo'])} 人</span>
    <span style="font-size:12px;color:#7d8fa2;font-weight:400">本月截止 {m['month_last']} · 已上传 {dis['upload']}/{pop} · 检核通过 {dis['pass']}</span></h2>
  {'' if m['win']['meta']['source'] == 'snapshot' else '<p class="meta">⚠️ 本机无 station_newbie_window.json 快照 → 未剔除「本商绑定未满 7 天」的回归/改商归属骑手，名单可能比平台多几人（平台口径：近 30 天完单 &gt;1 且当前绑定满 7 天）。</p>'}
  <h3>本月待传名单（{len(dis['todo'])} 人）<span class="hnote">状态 / 位置为最近一次定位，每次整点重算刷新</span></h3>
  {todo_table(dis['todo_items'], empty_txt='全员已上传')}
  <h3>本月已上传 · 待检核（{len(m['dis_pending'])} 人）{dis_extra}</h3>
  <div class="tblbox">
   <table><thead><tr><th>骑手姓名</th><th>电话</th><th>上传时间</th><th>上传人</th><th>检核人</th><th>检核状态</th></tr></thead>
   <tbody>{dis_rows or '<tr><td colspan="6" class="empty">无</td></tr>'}</tbody></table>
  </div>
 </section>
"""

    # ---- 测压段
    bad_rows = "".join(
        f'<tr><td>{esc(r["name"])}</td><td class="phone">{tel(r.get("mobile"))}</td>'
        f'<td class="mono">{esc(r["at_s"])}</td><td>{esc(r["lv"])}</td>'
        f'<td class="num">{r["sys"]}</td><td class="num">{r["dia"]}</td><td class="num">{r["pulse"]}</td></tr>'
        for r in m["bad"])
    cy_section = f"""
 <section>
  <h2 id="cy-h2">二、骑手测压 · 本月未测（{len(bp['todo'])} 人）
    <span style="font-size:12px;color:#7d8fa2;font-weight:400">本月截止 {m['month_last']} ·
      已测 <b id="cy-n">{bp['tested']}</b>/{pop} · 血压正常 {bp['normal']}</span>
    <span id="cy-stamp" style="font-size:11.5px;color:#7d8fa2;margin-left:auto"></span></h2>
  <h3 id="cy-todoh2">本月未测名单（{len(bp['todo'])} 人）<span class="hnote" id="cy-todoh3">状态 / 位置 60 秒刷新</span></h3>
  {todo_table(bp['todo_items'], tbody_id='cy-todo-tbody', empty_txt='全员已测')}
  <h3 id="cy-badh2">本月已测·血压不合格（{len(m['bad'])} 人）</h3>
  <div class="tblbox">
   <table><thead><tr><th>骑手姓名</th><th>电话</th><th>测量时间</th><th>血压等级</th><th class="num">高压</th><th class="num">低压</th><th class="num">脉搏</th></tr></thead>
   <tbody id="cy-badbody">{bad_rows or '<tr><td colspan="7" class="empty">无</td></tr>'}</tbody></table>
  </div>
 </section>
"""

    # ---- 三级教育卡段（2026-12-08 重构：一行一人 + 课程点阵 + 台账状态并入列；删掉重复的未上传名单/空待审核表）
    wmeta = win["meta"]
    src_txt = ("平台「新骑手数据培训数据」快照" if wmeta["source"] == "snapshot"
               else "在职天数 ≤7 天推算（本机无 station_newbie_window.json 快照，课程列不可用）")
    src_span = (f'名单快照 {wmeta["as_of"]}' if wmeta["as_of"] else "名单来源：在职天数推算")
    COURSE_NAMES = ["快乐出发安全回家", "骑行安全回家(一)", "骑行安全回家(二)",
                    "文明配送从我做起(一)", "文明配送从我做起(二)", "预防火灾保护生命"]
    pending_by = {x["name"]: x for x in win["pending"]}
    none_names = {x["name"] for x in win["none"]}
    edu_rows, n_none, n_wait, n_pass, n_done = [], 0, 0, 0, 0
    for r in win["rows"]:
        nm = r["name"]
        courses = [str(c) for c in (r.get("courses") or ["—"] * 6)]
        known = [c for c in courses if c != "—"]
        on = sum(1 for c in known if "已完成" in c)
        dots = "".join(
            '<i class="cd' + (' on' if "已完成" in courses[k] else '') + ('' if courses[k] != '—' else ' na')
            + '" title="' + f'{k+1}. {COURSE_NAMES[k]}：{courses[k]}' + '"></i>'
            for k in range(min(6, len(courses))))
        bar = (f'{on}/{len(known)}' if known else '—')
        left = days_left(r.get("first"), r.get("ddl"))
        left_txt = "—" if left is None else (f"{left} 天" if left >= 0 else f"超期 {abs(left)} 天")
        lcls = " late" if (left is not None and left < 0) else (" soon" if (left is not None and left <= 2) else "")
        if nm in none_names:
            st, n_none = '<span class="bg bn">未上传</span>', n_none + 1
        elif nm in pending_by:
            p_ = pending_by[nm]
            st = f'<span class="bg bw">待审核</span><em class="em">{esc(p_["at_s"])} · {esc(p_["creator"])} 提交</em>'
            n_wait += 1
        else:
            st, n_pass = '<span class="bg bo">已通过</span>', n_pass + 1
        edu_rows.append(
            f'<tr><td><div class="who"><b>{esc(nm)}</b><span>{esc(str(r.get("id") or ""))}</span></div></td>'
            f'<td class="ty" data-l="类型">{esc(r.get("type") or "—")}</td>'
            f'<td class="mono dy" data-l="绑定日期">{esc(str(r.get("first") or "—"))}</td>'
            f'<td class="num lf{lcls}" data-l="剩余">{left_txt}</td>'
            f'<td data-l="课程进度"><div class="cg">{dots}<b class="cn">{bar}</b></div></td>'
            f'<td class="stc" data-l="台账状态">{st}</td></tr>')
    tot = len(win["rows"])
    edu_section = f"""
 <section>
  <h2>三、三级教育卡 · 新骑手（{tot} 人）
    <span class="hnote">{src_span}</span></h2>
  <div class="strip">
    <span><b>{tot}</b>窗口内新骑手</span>
    <span><b class="c-n">{n_none}</b>未上传</span>
    <span><b class="c-w">{n_wait}</b>待审核</span>
    <span><b class="c-o">{n_pass}</b>已通过</span>
  </div>
  <div class="tblbox edu">
   <table><thead><tr><th>骑手</th><th>类型</th><th>绑定日期</th><th class="num">剩余</th>
     <th>课程进度（6 门）</th><th>台账状态</th></tr></thead>
   <tbody>{''.join(edu_rows) or '<tr><td colspan="6" class="empty">窗口内无新骑手</td></tr>'}</tbody></table>
  </div>
 </section>
"""

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{SITE_NAME} · 安全台账看板</title>
<style>{CSS}</style></head>
<body>
<div class="wrap">
 <header>
  <div>
   <h1>{SITE_NAME} · 安全台账看板</h1>
   <div class="sub">应做人群 <b>{pop} 人</b> · 健康合格率 <b id="hd-cy">{bp_pass_rate:.0f}%</b>
     · 食安合格率 <b>{dis_pass_rate:.0f}%</b> · 本月截止 <b>{m['month_last']}</b>
     <br>名册 {m['roster_n']} 人 · 近 30 天({m['orders_meta']['d1']}~{m['orders_meta']['d2']})
     有单 {m['orders_meta']['riders']} 人 · 数据时间 {now.strftime('%Y-%m-%d %H:%M')}</div>
  </div>
  <div id="safcd"><div class="t">距下次整点重算</div><div class="v">—</div>
    <div class="n">每天 8–22 点整点重算 · 消毒 / 教育卡<br>测压每 60 秒实时</div></div>
 </header>

 <div class="cards">
  <div class="card"><div class="k">应做人群（近30天有单 &gt;1 且在职 ≥7 天）</div>
    <div class="v">{pop}</div><div class="s">在册 {m['roster_n']} 人 · 停用仍活跃 {m['stopped_n']} 人 · 剔停用无活跃 {m['stopped_idle_n']} 人 · 剔除绑定未满 7 天 {m['recent_bound']} 人</div>
    <div class="bar"><i style="width:100%"></i></div></div>
  <div class="card"><div class="k">餐箱消毒 · 本月已上传率</div>
    <div class="v">{dis_rate:.0f}%</div><div class="s">已上传 {dis['upload']}/{pop} · 检核通过 {dis['pass']} · 待传 {len(dis['todo'])}</div>
    <div class="bar"><i class="{bar_cls(dis_rate)}" style="width:{min(100, dis_rate):.0f}%"></i></div></div>
  <div class="card"><div class="k">骑手测压 · 本月已测率</div>
    <div class="v" id="cy-v">{bp_rate:.0f}%</div>
    <div class="s" id="cy-small">本月已测 {bp['tested']} / 应做 {pop}</div>
    <div class="bar"><i id="cy-bar" class="{bar_cls(bp_rate)}" style="width:{min(100, bp_rate):.0f}%"></i></div>
    <div class="s">血压正常 {bp['normal']} · 不合格 {len(m['bad'])}</div></div>
 </div>
{dis_section}{cy_section}{edu_section}
 <footer>口径：本站({TEAM_ID})在册 · 近 30 天完单 &gt;1 且绑定满 7 天；消毒/测压每自然月一次、三级教育卡按 7 天窗口；血压 &gt;{BP_SYS_BAD}/{BP_DIA_BAD} 为不合格。数据源 Aeolus 台账 + KPI 明细，每次重算更新。</footer>
</div>
<script>if(/[?&]embed=1/.test(location.search)) document.body.classList.add('embed');</script>
<script>{CD_JS}</script>
<script>{CY_JS}</script>
</body></html>
"""
    return html


# ---------------------------------------------------------------- main
def main():
    t_start = time.time()
    # 单实例锁：整点 cron 与 safwatch 联动重算会同时触发，两个 build 并发只会互相抢接口限流
    os.makedirs(os.path.join(HOME, ".chrome-debug"), exist_ok=True)
    lock = open(os.path.join(HOME, ".chrome-debug", ".safety_board.lock"), "w")
    waited = 0
    while True:
        try:
            if fcntl is not None:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if waited >= 300:
                raise SystemExit("✗ 另一个重算已持锁 > 5 分钟，本次放弃（看板保上一版）")
            if waited == 0:
                log("… 已有全量重算在跑，等它结束（最多 5 分钟）")
            time.sleep(5)
            waited += 5
    log(f"=== 安全台账看板 {datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')} ===")
    m = build()
    html = render(m)

    os.makedirs(os.path.dirname(OUT_HTML), exist_ok=True)
    tmp = OUT_HTML + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
    os.replace(tmp, OUT_HTML)

    size = os.path.getsize(OUT_HTML)
    log(f"已生成: {OUT_HTML}（{size/1024:.1f} KB，{html.count(chr(10))+1} 行）")

    if os.path.abspath(WB_HTML) != os.path.abspath(OUT_HTML):
        os.makedirs(os.path.dirname(WB_HTML), exist_ok=True)
        try:
            shutil.copyfile(OUT_HTML, WB_HTML)
            log(f"已同步: {WB_HTML}")
        except Exception as ex:
            log(f"! 同步工作台失败: {ex}")

    dis, bp = m["dis"], m["bp"]
    log("—— 关键数字 ——")
    log(f"应做人群 {m['pop_n']} 人（名册 {m['roster_n']}）")
    log(f"消毒 已上传 {dis['upload']}/{m['pop_n']}、检核通过 {dis['pass']}/{m['pop_n']}、"
        f"待传 {len(dis['todo'])}、待检核明细 {dis['pending_n']} 人")
    log(f"测压 已测 {bp['tested']}/{m['pop_n']}、血压正常 {bp['normal']}、不合格 {bp['bad_n']} 人")
    log(f"教育卡窗口 {len(m['win']['rows'])} 人 · 未上传 {len(m['win']['none'])} · 待审核 {len(m['win']['pending'])}")
    log(f"耗时 {time.time()-t_start:.1f}s")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as ex:
        import traceback
        traceback.print_exc()
        raise SystemExit(f"✗ 生成失败: {ex}")
