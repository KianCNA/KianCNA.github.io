#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
增量扫描（在 GitHub Actions 里跑，不占 CloudBase 额度）
--------------------------------------------------------
2026-11-29 重构原因：
  原来 /internal/scan 在云函数里执行，每次都要拉 4 家 data/history.json
  （单个几 MB）。一天几十次下来，出口流量 + 函数调用把 CloudBase 免费版
  3,000 资源点/月 三天烧光，全站接口变成 410。

现在：
  · 拉数据、比对、生成 items 全部在这里（Actions 流量免费、不限量）
  · 上次快照时间记在 data/scan-state.json，随 commit 更新，不依赖数据库
  · 只有「确实有新快照」时才 POST /internal/notify，由后端按订阅配置发送
  · 后端每次只收几百字节 JSON，消耗从十几点降到 2-3 点

用法（workflow 里调用）：
  NOTIFY_SECRET=xxx python scripts/push_scan.py
"""

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request
import urllib.error

REPO = os.environ.get("GH_REPO", "KianCNA/KianCNA.github.io")
BRANCH = os.environ.get("GH_REF", "main")
API_BASE = os.environ.get(
    "API_BASE",
    "https://socialist-cow-d3glswv91d832ff2d-1252525450.ap-shanghai.app.tcloudbase.com/api",
)
SECRET = os.environ.get("NOTIFY_SECRET", "")
STATE_PATH = "data/scan-state.json"

SOURCES = [
    {"src": "mobile", "operator": "mobile", "label": "中国移动", "dir": ""},
    {"src": "unicom", "operator": "unicom", "label": "中国联通", "dir": "unicom/"},
    {"src": "telecom", "operator": "telecom", "label": "中国电信", "dir": "telecom/"},
    {"src": "gb", "operator": "gb", "label": "中国广电", "dir": "gb/"},
]

PROV = {
    "quanguo": "全国", "beijing": "北京", "tianjin": "天津", "hebei": "河北", "shanxi": "山西",
    "neimenggu": "内蒙古", "liaoning": "辽宁", "jilin": "吉林", "heilongjiang": "黑龙江",
    "shanghai": "上海", "jiangsu": "江苏", "zhejiang": "浙江", "anhui": "安徽", "fujian": "福建",
    "jiangxi": "江西", "shandong": "山东", "henan": "河南", "hubei": "湖北", "hunan": "湖南",
    "guangdong": "广东", "guangxi": "广西", "hainan": "海南", "chongqing": "重庆", "sichuan": "四川",
    "guizhou": "贵州", "yunnan": "云南", "xizang": "西藏", "shaanxi": "陕西", "gansu": "甘肃",
    "qinghai": "青海", "ningxia": "宁夏", "xinjiang": "新疆",
}


def fetch_text(urls):
    last = ""
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "tariff-scan", "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=60) as r:
                if r.status == 200:
                    return r.read().decode("utf-8", "ignore")
                last = "HTTP %s %s" % (r.status, u)
        except Exception as e:  # noqa: BLE001
            last = "%s %s" % (e, u)
    raise RuntimeError("数据拉取失败：" + last)


def candidate_urls(d):
    p = d + "data/history.json"
    return [
        "https://raw.githubusercontent.com/%s/%s/%s" % (REPO, BRANCH, p),
        "https://kiancna.github.io/%s?t=%d" % (p, int(time.time())),
    ]


def load_state():
    if not os.path.exists(STATE_PATH):
        return {}
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(state):
    os.makedirs("data", exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def build_items(force=False):
    state = load_state()
    items, skipped, new_state = [], [], dict(state)
    cursor = 0

    for s in SOURCES:
        try:
            arr = json.loads(fetch_text(candidate_urls(s["dir"])))
        except Exception as e:  # noqa: BLE001
            skipped.append({"source": s["src"], "error": str(e)[:200]})
            continue
        if not isinstance(arr, list) or not arr:
            skipped.append({"source": s["src"], "error": "history 为空"})
            continue
        last = arr[-1]
        ts = str(last.get("ts") or "")
        if not ts:
            skipped.append({"source": s["src"], "error": "缺少 ts"})
            continue
        prev = state.get(s["src"])
        if not force and prev and ts <= prev:
            skipped.append({"source": s["src"], "reason": "无新快照", "ts": ts})
            continue

        per = []

        def add(names, event):
            if not isinstance(names, list):
                return
            for n in names[:40]:
                per.append({
                    "id": "|".join([s["operator"], PROV.get(key, key) if key in PROV else "quanguo",
                                     event, ts, str(n)])[:300],
                    "operator": s["operator"],
                    "operator_label": s["label"],
                    "province": key if key in PROV else "quanguo",
                    "province_label": PROV.get(key, key) if key in PROV else key,
                    "type": "package",
                    "event": event,
                    "title": str(n)[:120],
                })

        for key, v in last.items():
            if not isinstance(v, dict):
                continue
            add(v.get("added_names"), "new")
            add(v.get("removed_names"), "remove")
            add(v.get("modified_names"), "price")

        items.extend(per[:150])
        new_state[s["src"]] = ts
        cursor += 1

    return {
        "items": items[:450],
        "new_state": new_state,
        "sources": cursor,
        "skipped": skipped,
    }


def post_notify(items):
    raw = json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":"))
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), (ts + "." + raw).encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        API_BASE + "/internal/notify",
        data=raw.encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Signature": sig,
            "X-Timestamp": ts,
            "User-Agent": "tariff-scan",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read().decode("utf-8", "ignore")[:600]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")[:600]
    except Exception as e:  # noqa: BLE001
        return 0, str(e)[:300]


def main():
    force = "--force" in sys.argv
    if not SECRET:
        print("::warning::缺少 NOTIFY_SECRET，无法签名，本轮退出")
        return 0

    built = build_items(force)
    print("本轮有新快照的源：%d 个，生成条目 %d 条" % (built["sources"], len(built["items"])))
    for sk in built["skipped"]:
        print("  跳过 %s：%s" % (sk.get("source"), sk.get("reason") or sk.get("error")))

    if not built["items"]:
        print("没有新增/下架/改价条目，不调用后端（省一次函数调用）")
        save_state(built["new_state"])
        return 0

    code, text = post_notify(built["items"])
    print("notify -> HTTP %s %s" % (code, text))
    if code == 200:
        # 只有后端确认收到才推进状态；410 等失败不推进，下一轮重试
        save_state(built["new_state"])
        print("已更新 scan-state")
    else:
        print("::warning::推送接口返回 %s，本轮不推进状态，下次重试" % code)
    return 0


if __name__ == "__main__":
    sys.exit(main())
