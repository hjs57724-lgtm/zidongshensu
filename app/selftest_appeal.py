# -*- coding: utf-8 -*-
"""货款申诉 自检: 拉列表 -> 找维权申诉订单 -> 演练一条 -> 打印每步结果"""
import configparser, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(ROOT, "ms-playwright")
os.environ["TEMP"] = os.path.join(ROOT, "_tmp")
os.environ["TMP"] = os.environ["TEMP"]
os.makedirs(os.environ["TEMP"], exist_ok=True)

import pdd_ops as c
from playwright.sync_api import sync_playwright

cp = configparser.ConfigParser(interpolation=None)
cp.read([os.path.join(ROOT, "设置.ini"), os.path.join(ROOT, "设置.local.ini")], encoding="utf-8-sig")
acc = cp["账号"] if cp.has_section("账号") else {}
sec = cp["申诉"] if cp.has_section("申诉") else {}

cfg = {
    "account": {"cookie": acc.get("cookie", ""), "profile": acc.get("profile", "userdata"),
                "ua": acc.get("ua", "workbench"), "channel": acc.get("channel", "bundled")},
    "appeal": {
        "kind": "货款申诉",
        "amount": sec.get("amount", "auto"),
        "delay": "1,2",
        "msg_货款": sec.get("msg_货款", ""),
        "msg_运费": sec.get("msg_运费", ""),
        "pic_mode": sec.get("pic_mode", "auto"),
        "pic_dir": sec.get("pic_dir", "pics"),
        "pic_max": sec.get("pic_max", "3"),
        "shot_selector": sec.get("shot_selector", "#pdd-app-skeleton-main-content"),
        "reason_goods": sec.get("reason_goods", "非以上申诉原因"),
    },
}
DRY = "--run" not in sys.argv

with sync_playwright() as pw:
    # 用有界面模式: 有些按钮(如「发起申诉」)在无头模式下点不动
    ctx, page = c.open_page(pw, cfg, headed=("--headless" not in sys.argv))
    try:
        mall = c.probe_mall(page)
        print("店铺:", mall)
        if not mall:
            print("!! 未登录或 cookie 失效, 先在控制台点「登录商家后台」")
            sys.exit(1)
        items = c.collect_appealable(page)
        only = os.environ.get("FLY_ORDER")
        if only:
            items = [x for x in items if str(x.get("orderSn")) == only] or items
        # 优先试标记为维权申诉的, 再试其余(最多 15 条)
        items.sort(key=lambda x: 0 if str(x.get("_tab") or "") == "维权申诉" else 1)
        print("可申诉合计 %d 条, 逐条确认实际队列(最多试 15 条)..." % len(items))
        hit = None
        skipped = 0
        for row in items[:15]:
            sn = row.get("orderSn")
            try:
                r = c.appeal_one(page, cfg, row, None, True)
                if r != "ok" and r != "dry":
                    skipped += 1
                    print("    跳过 %s: 实际队列不是维权申诉(返回 %s)" % (sn, r))
                    continue
                print(">>> 成功演练:", sn, "->", r)
                hit = row
                break
            except Exception as e:
                msg = str(e)
                if "队列" in msg or "没找到订单" in msg:
                    skipped += 1
                    print("    跳过 %s: %s" % (sn, msg[:70]))
                    continue
                raise
        if not hit:
            print("!! 试过的 %d 条都不是「维权申诉」队列" % skipped)
            print("   这个店铺的维权申诉队列是空的, 或当前登录的还是上一个店铺")
            sys.exit(2)
        print("截图目录: _tmp/  (dry_<订单>.png / fail_<订单>.png)")
    finally:
        ctx.close()
