#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""骑手实时状态 + 当前位置（安全台账看板「消毒 / 测压」待办表用）

数据源
  · 实时状态 + 经纬度：xtop.lpdcs.skyeye.knight.maplist
      → knightList[].workStatus / knightCurrentLocation{latitude,longitude,updatedAt}
      ⚠️ 必须带 x-city-id / x-user-id / x-shard 头；qcore.Q.maplist() 已封装。
  · 地址：高德逆地理 restapi.amap.com/v3/geocode/regeo（batch=true，一次 ≤20 点）。

缓存
  · .cache/regeo.json：同一骑手位移 < ~200m 且 6 小时内复用地址，避免 60 秒任务反复打高德。

口径
  · 状态取 workStatus：1 上线 / 2 小休中 / 3 下线中 / 4 申请小休中 / 5 申请下线中；
    不在 maplist 里的人 → 「未定位」（名册里有、地图没有＝没开过定位/长期离线）。
  · 位置＝最近一次上报的定位点逆地理结果，表格里附「HH:MM 定位」表示该点的时间。
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime

HOME = os.path.expanduser("~")
TEAM = int(os.environ.get("SAF_TEAM_ID") or 917578376)
CACHE = os.path.join(os.environ.get("SAF_CACHE_DIR") or os.path.join(HOME, "dispatch-scripts", ".cache"), "regeo.json")
AMAP_KEY = "b2c4aa82a5fae3b5ecdabb50dedde4dd"

GEO_TTL = 6 * 3600      # 同一坐标 6 小时内复用地址
GEO_MOVE = 0.0025       # 纬度/经度位移阈值（约 250m）

WS_TEXT = {1: "上线", 2: "小休中", 3: "下线中", 4: "申请小休中", 5: "申请下线中"}
# 状态徽标配色（对应看板 CSS 里的 .bg.* 类）
WS_CLS = {1: "bo", 2: "bw", 3: "bn", 4: "bw", 5: "bn"}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ------------------------------------------------------------------ 实时状态
def live_map(team: int = TEAM) -> dict:
    """{骑手id: {'ws':int, 'lat':float, 'lng':float, 'at':ms, 'mobile':str}}；失败返回 {}。"""
    try:
        from . import cdp_core as _cdp
        ws, cdp = _cdp.connect()
        if not ws:
            raise RuntimeError("CDP 未连接")
        try:
            raw = _cdp.call_api(cdp, 'xtop.lpdcs.skyeye.knight.maplist',
                                {'params': {'knightMapListRequest': {'teamId': str(team)}},
                                 'metas': {'teamid': str(team)}},
                                headers={'x-city-id': '3', 'x-user-id': '13187397',
                                         'x-shard': f'teamid={team}'})
        finally:
            try:
                ws.close()
            except Exception:
                pass
        j = json.loads(raw) if raw else {}
        if not isinstance(j, dict):
            j = {}
        res = j.get('result')
        ml = (res.get('data') if isinstance(res, dict) and res.get('data') is not None else j.get('data')) or {}
    except Exception as ex:                                   # noqa: BLE001
        print(f"[safety_loc] maplist 失败：{type(ex).__name__}: {ex}")
        return {}
    out = {}
    for k in (ml.get("knightList") or []):
        kid = str(k.get("knightId") or k.get("id") or "").strip()
        if not kid:
            continue
        loc = k.get("knightCurrentLocation") or {}
        lat, lng = loc.get("latitude"), loc.get("longitude")
        try:
            lat = float(lat) if lat not in (None, "", 0) else None
            lng = float(lng) if lng not in (None, "", 0) else None
        except (TypeError, ValueError):
            lat = lng = None
        if not lat or not lng:
            lat = lng = None          # "0.0,0.0" = 从没上报过定位
        out[kid] = {"ws": k.get("workStatus"), "lat": lat, "lng": lng,
                    "at": loc.get("updatedAt"), "mobile": k.get("mobile") or ""}
    return out


# ------------------------------------------------------------------ 逆地理
def _load_cache() -> dict:
    try:
        with open(CACHE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(d: dict):
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        tmp = CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, CACHE)
    except OSError:
        pass


def _regeo_batch(points: list) -> list:
    """points=[(lat,lng), …]（≤20）→ ['北京市朝阳区…', …]；失败返回空串。"""
    if not points:
        return []
    loc = "|".join(f"{lng:.6f},{lat:.6f}" for lat, lng in points)
    url = ("https://restapi.amap.com/v3/geocode/regeo?"
           + urllib.parse.urlencode({"key": AMAP_KEY, "location": loc, "batch": "true",
                                     "radius": "200", "extensions": "base"}))
    try:
        d = json.loads(_OPENER.open(url, timeout=12).read())
    except Exception as ex:                                   # noqa: BLE001
        print(f"[safety_loc] regeo 失败：{type(ex).__name__}: {ex}")
        return [""] * len(points)
    if str(d.get("status")) != "1":
        print(f"[safety_loc] regeo status={d.get('status')} info={d.get('info')}")
        return [""] * len(points)
    out = []
    for r in (d.get("regeocodes") or []):
        a = (r or {}).get("formatted_address") or ""
        if isinstance(a, list):
            a = a[0] if a else ""
        out.append(str(a).replace("北京市", "").strip())
    while len(out) < len(points):
        out.append("")
    return out


def regeo_many(points: dict) -> dict:
    """{骑手id: (lat,lng)} → {骑手id: '朝阳区…'}；命中缓存的不再请求。"""
    cache = _load_cache()
    now = time.time()
    need, out = [], {}
    for kid, (lat, lng) in points.items():
        c = cache.get(kid) or {}
        fresh = (c.get("addr") and now - float(c.get("ts") or 0) < GEO_TTL
                 and abs(float(c.get("lat") or 0) - lat) < GEO_MOVE
                 and abs(float(c.get("lng") or 0) - lng) < GEO_MOVE)
        if fresh:
            out[kid] = c["addr"]
        else:
            need.append((kid, lat, lng))
    for i in range(0, len(need), 20):
        chunk = need[i:i + 20]
        addrs = _regeo_batch([(lat, lng) for _kid, lat, lng in chunk])
        for (kid, lat, lng), addr in zip(chunk, addrs):
            if not addr:
                continue
            out[kid] = addr
            cache[kid] = {"lat": lat, "lng": lng, "addr": addr, "ts": now}
        time.sleep(0.15)
    if need:
        _save_cache(cache)
    return out


# ------------------------------------------------------------------ 组合
def _hm(ms_v):
    try:
        return datetime.fromtimestamp(int(ms_v) / 1000).strftime("%H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def annotate(riders: list, team: int = TEAM) -> list:
    """riders=[{'id','name','mobile'}] → 每行附加 st/st_cls/addr/loc_at/has_loc。"""
    lm = live_map(team)
    pts = {}
    for r in riders:
        d = lm.get(str(r.get("id"))) or {}
        if d.get("lat") and d.get("lng"):
            pts[str(r["id"])] = (float(d["lat"]), float(d["lng"]))
    addr = regeo_many(pts) if pts else {}
    rows = []
    for i, r in enumerate(riders, 1):
        kid = str(r.get("id"))
        d = lm.get(kid) or {}
        ws = d.get("ws")
        has = kid in pts
        rows.append({
            "no": i, "id": kid,
            "name": r.get("name") or "",
            "mobile": r.get("mobile") or d.get("mobile") or "",
            "st": WS_TEXT.get(ws, "未定位") if ws is not None else "未定位",
            "st_cls": WS_CLS.get(ws, "gy") if ws is not None else "gy",
            "addr": addr.get(kid) or ("" if not has else "—"),
            "loc_at": _hm(d.get("at")) if has else "",
            "has_loc": has,
        })
    return rows


if __name__ == "__main__":
    import sys
    ids = sys.argv[1:]
    lm = live_map()
    print(f"maplist {len(lm)} 人")
    if ids:
        rs = [{"id": i, "name": "", "mobile": ""} for i in ids]
    else:
        rs = [{"id": k, "name": "", "mobile": v.get("mobile")} for k, v in list(lm.items())[:6]]
    for r in annotate(rs):
        print(r)
