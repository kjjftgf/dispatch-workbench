#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""应做人群公共口径：① 平台停用剔除 ② 绑定日期留底（2026-12-09 与公司明细对账后定）

背景（用户 2026-12-09 确认）
  公司《消毒&血压明细》应做人群 113 人，我们看板 124 人，差 11 人：
    · 7 人 available_status=0（平台停用/离职）→ 公司不算在职，我们名册仍含
    · 4 人「当前绑定未满 7 天」→ 平台判不需要，我们剔除依赖新骑手窗口快照的 first，
      窗口一空（窗口内骑手全部完成培训）就取不到绑定日期 → 这批人又混回应做人群
  所以这里做两件事：
    1. is_stopped()：available_status ∈ (0,'0',False) → 平台停用。
       ⚠️ 2026-12-14 用户定「按公司口径」后**不能只用它剔人**：停用但近 7 天有单/在线（knightQuery
       的 realOrderNum / onlineTime）公司仍算在职 → 必须保入应做人群；只有「停用 + 近 7 天零活跃」才剔。
    2. 绑定日期留底 binding_first.json：每天把快照里的 first 写进本地库，
       窗口清空后仍能按「今天 − 绑定日 < 7 天」剔除；快照没有时用近 30 天首单日兜底
       （首单 ≠ 绑定日，只用于「是否满 7 天」的判断，不对外当绑定日期报数）

两个脚本（station_safety_board.py / safety_cy_live.py）必须都走这里，别各写一套。
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

HOME = os.path.expanduser("~")
STORE = os.path.join(os.environ.get("SAF_CACHE_DIR") or os.path.join(HOME, "dispatch-scripts", ".cache"), "binding_first.json")
KEEP_DAYS = 45          # 库里只留 45 天内的记录，久了自动清掉


def is_stopped(v):
    """available_status 0 = 平台停用（knights_info）。int/str/bool 都认。"""
    if v is False:
        return True
    return str(v).strip() in ("0", "False", "false")


def _as_date(s):
    s = str(s or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def load():
    try:
        with open(STORE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    os.makedirs(os.path.dirname(STORE), exist_ok=True)
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=0)
    os.replace(tmp, STORE)


def _prune(d, today=None):
    today = today or date.today()
    out = {}
    for kid, rec in d.items():
        dt = _as_date((rec or {}).get("first"))
        if dt and (today - dt).days <= KEEP_DAYS:
            out[str(kid)] = {"first": dt.strftime("%Y-%m-%d"),
                             "src": (rec or {}).get("src") or "?"}
    return out


def sync_window(riders):
    """把新骑手窗口快照里的 first 写进本地库（src=snapshot 覆盖 orders 兜底值）。"""
    d = load()
    changed = False
    for r in riders or []:
        kid = str(r.get("id") or r.get("kid") or "").strip()
        dt = _as_date(r.get("first"))
        if not kid or not dt:
            continue
        first = dt.strftime("%Y-%m-%d")
        old = d.get(kid) or {}
        if old.get("first") != first or old.get("src") != "snapshot":
            d[kid] = {"first": first, "src": "snapshot"}
            changed = True
    if changed:
        _save(_prune(d))


def seed_from_orders(first_map):
    """快照缺失时的兜底：近 30 天首单日。已有 snapshot 记录的不覆盖。"""
    if not first_map:
        return
    d = load()
    changed = False
    for kid, v in first_map.items():
        kid = str(kid).strip()
        dt = _as_date(v)
        if not kid or not dt:
            continue
        old = d.get(kid) or {}
        if old.get("src") == "snapshot":
            continue
        first = dt.strftime("%Y-%m-%d")
        if old.get("first") != first:
            d[kid] = {"first": first, "src": "orders"}
            changed = True
    if changed:
        _save(_prune(d))


def recent(days=7, today=None):
    """绑定未满 days 天的骑手 id 集合（今天 − 绑定日 < days）。"""
    today = today or date.today()
    out = set()
    for kid, rec in _prune(load(), today).items():
        dt = _as_date((rec or {}).get("first"))
        if dt and (today - dt).days < days:
            out.add(kid)
    return out


def info():
    """给日志用：库里还剩多少人/多少条 snapshot。"""
    d = _prune(load())
    snap = sum(1 for v in d.values() if (v or {}).get("src") == "snapshot")
    return {"n": len(d), "snapshot": snap, "orders": len(d) - snap}
