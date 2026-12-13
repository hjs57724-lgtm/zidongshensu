# -*- coding: utf-8 -*-
"""
拼多多商家后台 - 自动申诉 / 差评举报 (复刻版)
对照: 飞鸟工具箱 OrderAppealsWindowViewModel / GoodsEvaluationWindowViewModel
绿色版: 自带 Python 运行时 + Chromium, 无需安装任何东西.
"""
import argparse, configparser, json, os, random, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_TMP = os.path.join(ROOT, "_tmp")
os.makedirs(_TMP, exist_ok=True)
if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(ROOT, "ms-playwright")
# 关键: 某些机器上用户 %TEMP% 不可写, Playwright 建临时目录会 EPERM, 强制用包内 _tmp
os.environ["TEMP"] = _TMP
os.environ["TMP"] = _TMP
os.environ["TMPDIR"] = _TMP

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE = "https://mms.pinduoduo.com"
APPEAL_LIST_URL = BASE + "/orders/appeals/aftersale/order?from=list"
EVAL_URL = BASE + "/goods/evaluation/index"
UA_WORKBENCH = ("Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/75.0.4.45 Safari/537.36 PddWorkbench-Online PddBrowser pdd_windows_version/2.6.0.26")

DEFAULTS = {
    "account": {"cookie": "", "profile": "userdata", "ua": "workbench", "channel": "bundled", "delay": "2,4"},
    "appeal": {"kind": "货款申诉", "amount": "auto", "max": "3", "delay": "2,4",
               "msg_货款": "买家申请仅退款未退货，商品已正常发出且物流已签收，货款不应退，请平台核实。{goodsSpec}",
               "msg_运费": "消费者无理由退货，退货运费不应由商家承担，请平台核实。{goodsSpec}"},
    "report": {"type": "利用评价要挟", "max": "3", "pages": "3", "delay": "2,4",
               "scores": "1,2", "days": "90", "random_type": "0",
               "msg": "尊敬的拼多多平台，买家恶意发差评要挟，说法不实，望您维护电商秩序删了它哈。"},
}


LOG_SINK = None


def is_reported(row):
    """reportResult 即使"未被举报"也不是空对象, 必须看 desc/status"""
    rr = (row or {}).get("reportResult")
    if not rr:
        return False
    if not isinstance(rr, dict):
        return True
    desc = str(rr.get("clientDesc") or rr.get("desc") or "")
    if "未被举报" in desc:
        return False
    if rr.get("status") in (99,):
        return False
    return True


COMPLAIN_URL = BASE + "/aftersales/customer_complain_appeal?from=list"


def find_row(page, key, action=None):
    """找只属于 key(订单号/工单号)的那一行.
    宁可找不到(返回 None, 跳过), 也不能点到别人的行:
      1) 含 key 的最内层 <tr>, 必须唯一;
      2) 若该行里没有 action 按钮, 退到含 key 的卡片(table-middle-body), 卡片里 action 按钮也必须唯一."""
    key = str(key or "").strip()
    if not key:
        return None
    try:
        rows = page.locator("tr", has_text=key)
        inner = rows.filter(has_not=page.locator("tr", has_text=key))
        n = inner.count()
        if n > 1:
            say("  ! 有 %d 行都含「%s」, 分不清是哪条, 跳过" % (n, key))
            return None
        if n == 1:
            row = inner.first
            if not action or _action_links(row, action).count():
                return row
        cards = page.locator("[data-testid=beast-core-table-middle-body]").filter(has_text=key)
        if cards.count() == 1 and action:
            links = _action_links(cards.first, action)
            if links.count() == 1:
                return cards.first
    except Exception as e:
        say("  定位行失败: " + str(e)[:60])
    return None


def _action_links(scope, action):
    return scope.locator("[data-testid=beast-core-button-link]").filter(has_text=action)


def find_row_paging(page, keys, action=None, max_pages=10):
    """当前页找不到就往后翻页找(列表是多页抓的, 目标可能不在第 1 页)"""
    keys = [k for k in keys if k]
    for i in range(max(1, int(max_pages))):
        for k in keys:
            row = find_row(page, k, action)
            if row is not None:
                return row
        nxt = page.get_by_test_id("beast-core-pagination-next")
        try:
            if not nxt.count() or nxt.first.is_disabled():
                break
            nxt.first.click(timeout=5000)
            nap(page, 1500)
        except Exception:
            break
    return None


def collect_complaints(page, max_pages=3):
    """负向体验申诉(客诉申诉): 拦 api/colombo/tuju/appealList"""
    caps = []

    def on_resp(r):
        try:
            if "colombo/tuju/appealList" in r.url:
                caps.append(r)
        except Exception:
            pass

    page.on("response", on_resp)
    try:
        page.goto(COMPLAIN_URL, wait_until="domcontentloaded")
        nap(page, 3000)
        try:
            say("客诉页: %s | %s" % (page.url, page.title()[:30]))
        except Exception:
            pass
        # 先按状态筛「可申诉」, 已申诉/已处理/已取消的就不进列表(对齐原版做法)
        try:
            item = page.locator("div[data-testid='beast-core-form-item'][id='status']")
            if not item.count():
                item = page.locator("[data-testid=beast-core-form-item]#status")
            if item.count():
                sel = item.locator("[data-testid=beast-core-select]")
                if not sel.count():
                    sel = item.locator("[data-testid=beast-core-select-htmlInput]")
                if sel.count():
                    sel.first.click(timeout=6000)
                    nap(page, 700)
                    opt = page.get_by_role("option", name=re.compile("可申诉"))
                    if not opt.count():
                        opt = page.get_by_text(re.compile("^可申诉$"))
                    if opt.count():
                        opt.first.click(timeout=5000)
                        nap(page, 900)
                        say("已把状态筛选设为「可申诉」")
                    else:
                        say("没找到「可申诉」选项")
            else:
                say("没找到状态筛选控件, 稍后按状态码过滤")
        except Exception as e:
            say("筛选状态失败: " + str(e)[:60])
        try:
            b = page.locator("[data-testid=beast-core-button]").get_by_text("查询")
            if not b.count():
                b = page.get_by_role("button", name=re.compile("^查询$"))
            if b.count():
                b.first.click()
                nap(page, 2500)
        except Exception:
            pass
        for _ in range(max(1, int(max_pages)) - 1):
            nxt = page.get_by_test_id("beast-core-pagination-next")
            if not nxt.count() or nxt.first.is_disabled():
                break
            try:
                nxt.first.click(timeout=5000)
                nap(page, 1500)
            except Exception:
                break
    finally:
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass

    rows, total, seen = [], 0, set()
    for r in caps:
        try:
            data = resp_json(r)
        except Exception:
            continue
        res = data.get("result") or {}
        if isinstance(res.get("total"), int):
            total = max(total, res["total"])
        for it in (res.get("merchantPenaltyTickets") or []):
            sn = str(it.get("ticketSn") or "")
            if sn and sn in seen:
                continue
            rows.append(it)
            if sn:
                seen.add(sn)
    raw_n = len(rows)
    keep = [r for r in rows if r.get("appealStatus") in (1,)]
    if raw_n and len(keep) != raw_n:
        say("按状态过滤: 全部 %d 条 -> 可申诉 %d 条(已申诉/已处理的不显示)" % (raw_n, len(keep)))
    rows = keep
    if not rows:
        say("客诉列表 0 条(total=%s)" % total)
    else:
        say("客诉待申诉 %d 条 (total=%s)" % (len(rows), total))
    return rows


def complaint_appeal_one(page, item, cfg, dry):
    """负向体验申诉: 列表「查看详情」-> 详情页「我要申诉」-> 表单(新标签页/弹窗/内联) -> 提交"""
    holder = {"pages": []}
    try:
        return _complaint_impl(page, item, cfg, dry, holder)
    finally:
        for pgx in holder.get("pages", []):
            try:
                pgx.close()
            except Exception:
                pass
        if holder.get("pages"):
            say("  已关闭详情/表单页")


def _complaint_impl(page, item, cfg, dry, holder):
    a = cfg.get("appeal") or {}
    sn = str(item.get("ticketSn") or "")
    say("客诉工单", sn, "| 订单", item.get("orderSn"))

    # 只按完整工单号找; 订单号可能对应多张工单, 只有唯一时才用. 不再按前缀模糊匹配
    row = find_row_paging(page, [sn, str(item.get("orderSn") or "")], "查看详情",
                          int(a.get("max_pages") or 10))
    if row is None:
        raise RuntimeError("列表里没找到唯一的工单行 " + sn + " (为防止申诉错工单, 已跳过)")

    acts = []
    try:
        acts = [t.strip() for t in row.get_by_test_id("beast-core-button-link").all_inner_texts()]
    except Exception:
        pass
    if "查看详情" not in acts:
        say("  行内没有「查看详情」, 动作: %s" % acts)
        return "skip"

    # ---- 1) 进详情页(新标签页) ----
    detail = page
    try:
        with page.expect_popup(timeout=12000) as pi:
            row.get_by_text("查看详情").first.click(timeout=8000)
        detail = pi.value
        holder["pages"].append(detail)
        detail.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        detail = page
    try:
        detail.bring_to_front()
    except Exception:
        pass
    try:
        detail.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    for _ in range(12):
        try:
            if detail.get_by_text("我要申诉").count():
                break
        except Exception:
            pass
        nap(detail, 700)
    say("  详情页: %s" % detail.url[:60])

    if not detail.get_by_text("我要申诉").count():
        say("  详情页没有「我要申诉」(已申诉/已过期), 跳过")
        return "skip"

    # ---- 2) 点「我要申诉」, 表单可能开在新标签页 ----
    fp = None
    for attempt in range(3):
        try:
            detail.bring_to_front()
        except Exception:
            pass
        btn = detail.get_by_text("我要申诉").first
        try:
            btn.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        got = None
        try:
            with detail.expect_popup(timeout=9000) as pi:
                btn.click(timeout=8000)
            got = pi.value
        except Exception:
            got = None
        if got is not None:
            holder["pages"].append(got)
            try:
                got.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:
                pass
            nap(got, 2000)
            try:
                got.bring_to_front()
            except Exception:
                pass
            say("  申诉表单在新标签页: %s" % got.url[:70])
            fp = got
            break
        # 没新页: 检查当前页的弹窗/内联表单
        try:
            if detail.locator("[data-testid=beast-core-modal-inner]").count() and detail.locator("[data-testid=beast-core-modal-inner]").first.is_visible():
                fp = detail
                say("  申诉表单是弹窗")
                break
        except Exception:
            pass
        try:
            if (detail.get_by_text("提交申请").count() or detail.get_by_text("申诉原因").count()):
                fp = detail
                say("  申诉表单是内联的")
                break
        except Exception:
            pass
        say("  第 %d 次点击后表单没出现, 再试" % (attempt + 1))
        nap(detail, 900)

    if fp is None:
        try:
            detail.bring_to_front()
        except Exception:
            pass
        say("  ! 自动点不动「我要申诉」, 请在浏览器里手点一下")
        say("  我在等表单出现(最多 90 秒), 出现后自动填完")
        for _i in range(90):
            try:
                cand = [pgx for pgx in detail.context.pages if pgx is not detail]
                for pgx in cand:
                    if (pgx.get_by_text("提交申请").count() or pgx.get_by_text("申诉原因").count()):
                        holder["pages"].append(pgx)
                        fp = pgx
                        break
                if fp is not None:
                    break
                if (detail.get_by_text("提交申请").count() or detail.get_by_text("申诉原因").count()):
                    fp = detail
                    break
            except Exception:
                pass
            nap(detail, 1000)
        if fp is not None:
            say("  ok 表单出现(第 %d 秒)" % (_i + 1))
    if fp is None:
        _shot_fail(detail, sn)
        raise RuntimeError("申诉表单没出现(自动点不动, 也没人手点)")

    # ---- 3) 填单 ----
    scope = fp.locator("[data-testid=beast-core-modal-inner]")
    if not (scope.count() and scope.first.is_visible()):
        scope = fp.locator("body")

    want = a.get("complain_reason") or ""
    picked = False
    # 3.1 单选
    radios = scope.locator("[data-testid=beast-core-radio]")
    opts = []
    try:
        opts = [t.strip() for t in radios.all_inner_texts() if t.strip()]
        if opts:
            say("  原因选项: %s" % opts[:6])
    except Exception:
        pass
    try:
        if opts and want and any(want in o for o in opts):
            radios.get_by_text(want).first.click(timeout=5000)
            picked = True
            say("  ok 选原因: " + want)
        elif opts:
            radios.first.click(timeout=5000)
            picked = True
            say("  ok 选原因(默认第一个)")
    except Exception as e:
        say("  单选失败: " + str(e)[:60])

    # 3.2 级联/下拉
    if not picked:
        for tid in ("beast-core-cascader-htmlInput", "beast-core-select-htmlInput"):
            loc = scope.locator("[data-testid=%s]" % tid)
            if not loc.count():
                loc = fp.locator("[data-testid=%s]" % tid)
            if not loc.count():
                continue
            try:
                loc.first.click(timeout=6000)
                nap(fp, 900)
                opt = None
                if want:
                    o1 = fp.get_by_text(want)
                    if o1.count():
                        opt = o1.first
                if opt is None:
                    for sel in ("[role=option]", "[class*=select-option]", "[data-testid*=option]"):
                        o2 = fp.locator(sel)
                        if o2.count():
                            opt = o2.first
                            break
                if opt is not None:
                    opt.click(timeout=5000)
                    nap(fp, 600)
                    picked = True
                    say("  ok 选原因(下拉)")
                    break
            except Exception as e:
                say("  下拉选择失败: " + str(e)[:50])
    if not picked:
        say("  ! 没选到原因(页面结构可能不同)")

    # 3.3 说明(有就填)
    try:
        ta = scope.locator("[data-testid=beast-core-textArea-htmlInput]")
        if not ta.count():
            ta = fp.locator("textarea")
        if ta.count():
            text = build_message(a.get("msg_complain") or "该负向体验与实际情况不符，商家已按平台规则履约，恳请核实撤销。",
                                 {"orderSn": str(item.get("orderSn") or ""), "goodsSpec": ""})
            ta.first.fill(text, timeout=6000)
            say("  ok 说明: " + text[:40])
        else:
            say("  (该表单没有申诉说明)")
    except Exception as e:
        say("  填说明失败: " + str(e)[:60])

    # 3.4 凭证(有就传)
    pic_ok = 0
    try:
        mode = str(a.get("pic_mode", "auto")).lower()
        shot = shot_payload(fp, a.get("shot_selector") or "#pdd-app-skeleton-main-content") if mode != "none" else None
        has_up = fp.get_by_text("上传图片").count() or fp.locator("[data-testid=beast-core-upload-input]").count()
        if shot and has_up:
            done = False
            for sel in [fp.get_by_text("上传图片"), fp.locator("[data-testid=beast-core-upload-input]")]:
                if not sel.count():
                    continue
                try:
                    with fp.expect_file_chooser(timeout=8000) as fc:
                        sel.first.click(timeout=6000)
                    fc.value.set_files([shot])
                    done = True
                    break
                except Exception:
                    continue
            if done:
                nap(fp, 3500)
                warn = fp.get_by_text("请上传申诉凭证")
                if not warn.count():
                    pic_ok = 1
                    say("  ok 凭证图已上传")
                else:
                    say("  ! 图可能没被平台接收")
        elif shot:
            say("  (该表单没有凭证上传)")
    except Exception as e:
        say("  上传异常: " + str(e)[:60])

    _shot_fail(fp, sn, "dry" if dry else "before_submit")
    if dry:
        say("  [演练] 表单已填完%s, 未提交" % ("(含凭证图)" if pic_ok else ""))
        return "dry"

    # ---- 4) 提交(可能先弹「申诉须知」, 需要点「确认并提交」) ----
    try:
        ok = scope.locator("[data-testid=beast-core-modal-ok-button]")
        if ok.count():
            ok.last.click(timeout=8000)
        else:
            bt = fp.get_by_role("button", name=re.compile("提交申请|^提交$|提交$|确定"))
            if not bt.count():
                bt = fp.get_by_text(re.compile("^提交申请$"))
            bt.last.click(timeout=8000)
        say("  ok 点击提交")
    except Exception as e:
        say("  提交失败: " + str(e)[:70])
        return "fail"

    # 申诉须知: 必须点「确认并提交」才会真正提交
    nap(fp, 1500)
    for _i in range(3):
        sure = fp.get_by_role("button", name=re.compile("确认并提交|确认提交|确定提交|继续提交"))
        if not sure.count():
            sure = fp.get_by_text(re.compile("确认并提交|确认提交"))
        if not sure.count():
            break
        try:
            sure.first.click(timeout=6000)
            say("  ok 申诉须知 -> 确认并提交")
            nap(fp, 2200)
        except Exception as e:
            say("  点「确认并提交」失败: " + str(e)[:60])
        break  # 只点一次, 防止按钮还没消失时重复提交

    nap(fp, 2500)
    try:
        still = (fp.get_by_text("提交申请").count()
                 or fp.locator("[data-testid=beast-core-modal-inner]").count())
    except Exception:
        still = 0
    if still:
        say("  提交后表单仍在, 可能失败")
        _shot_fail(fp, sn)
        return "fail"
    say("  ok 已提交")
    return "ok"


def probe_mall(page, pass_id=None):
    """用商家后台自己的接口确认登录态并取店铺信息(原版同款): GET /earth/api/mallInfo/commonMallInfo"""
    data = None
    try:
        headers = {"Accept": "application/json"}
        if pass_id:
            headers["Cookie"] = "PASS_ID=" + str(pass_id)
        r = page.request.get(BASE + "/earth/api/mallInfo/commonMallInfo",
                             headers=headers, timeout=15000)
        data = r.json()
    except Exception as e:
        say("[MALL] request 失败, 改用页面内 fetch:", str(e)[:80])
        try:
            txt = page.evaluate("async () => { const r = await fetch('/earth/api/mallInfo/commonMallInfo', {headers:{'Accept':'application/json'}}); return await r.text(); }")
            data = json.loads(txt)
        except Exception as e2:
            say("[MALL] evaluate 也失败:", str(e2)[:100])
            return None
    res = (data or {}).get("result") or {}
    if not res.get("mall_id"):
        say("[MALL] 未取到店铺:", json.dumps(data, ensure_ascii=False)[:180])
        return None
    return {"mall_id": res.get("mall_id"), "mall_name": res.get("mall_name") or ""}


def probe_mall_http(pass_id):
    """只带 Cookie 直接查店铺信息(原版同款 GET), 不需要浏览器"""
    import urllib.request
    try:
        req = urllib.request.Request(
            BASE + "/earth/api/mallInfo/commonMallInfo",
            headers={"Cookie": "PASS_ID=" + str(pass_id), "Accept": "application/json",
                     "User-Agent": UA_WORKBENCH})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        say("[MALL] http 探测失败:", str(e)[:100])
        return None
    res = (data or {}).get("result") or {}
    if not res.get("mall_id"):
        say("[MALL] http 未取到店铺:", json.dumps(data, ensure_ascii=False)[:160])
        return None
    return {"mall_id": res.get("mall_id"), "mall_name": res.get("mall_name") or ""}


IMG_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def local_pics(order_sn, folder, limit=3):
    """从本地目录找凭证图: 文件名包含订单号即可, 如 240101-001_1.jpg"""
    out = []
    if not folder:
        return out
    folder = folder if os.path.isabs(folder) else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), folder)
    if not os.path.isdir(folder):
        return out
    for name in sorted(os.listdir(folder)):
        ext = os.path.splitext(name.lower())[1]
        if ext not in IMG_MIME:
            continue
        if order_sn and order_sn not in name:
            continue
        p = os.path.join(folder, name)
        try:
            if os.path.getsize(p) > 5 * 1024 * 1024:
                say("  图片超 5MB 跳过:", name)
                continue
        except OSError:
            continue
        out.append(p)
        if len(out) >= limit:
            break
    return out


def pic_payloads(paths):
    out = []
    for p in paths:
        try:
            with open(p, "rb") as fh:
                out.append({"name": os.path.basename(p),
                            "mimeType": IMG_MIME.get(os.path.splitext(p.lower())[1], "image/jpeg"),
                            "buffer": fh.read()})
        except OSError:
            continue
    return out


def shot_payload(page, selector=None, name="screenshot.jpg"):
    try:
        if selector:
            loc = page.locator(selector)
            if loc.count():
                buf = loc.first.screenshot()
            else:
                buf = page.screenshot(full_page=False)
        else:
            buf = page.screenshot(full_page=False)
        return {"name": name, "mimeType": "image/jpeg", "buffer": buf}
    except Exception as e:
        say("  截图失败(跳过):", str(e)[:80])
        return None


def build_message(raw, ctx):
    """话术模板: 多套用 ||| 分隔, 随机选一条; 支持 {orderSn} {goodsSpec} {amount} {mallName}"""
    parts = [s.strip() for s in str(raw or "").split("|||") if s.strip()]
    if not parts:
        parts = ["商品与描述一致，买家诉求不合理，请平台核实。"]
    tpl = random.choice(parts)
    used = False
    for k, v in ctx.items():
        token = "{" + k + "}"
        if token in tpl:
            used = True
            tpl = tpl.replace(token, "" if v is None else str(v))
    if not used and ctx.get("goodsSpec"):
        tpl = tpl + str(ctx["goodsSpec"])
    return tpl.strip()


def say(*a):
    msg = " ".join(str(x) for x in a)
    print("[飞鸟复刻]", msg, flush=True)
    if LOG_SINK is not None:
        try:
            LOG_SINK(msg)
        except Exception:
            pass


# 设置.ini 用中文段名, 代码内部用英文键; 两种写法都认
SECTION_ALIASES = {"account": ("账号", "account"), "appeal": ("申诉", "appeal"), "report": ("举报", "report")}


# 登录信息(cookie)和店铺名/ID 存在 设置.local.ini(已在 .gitignore, 不进仓库), 不再写进 设置.ini
LOCAL_KEYS = {("账号", "cookie"), ("店铺", "name"), ("店铺", "id"),
              ("提醒", "wecom"), ("提醒", "feishu")}   # 提醒机器人地址里带密钥, 也只存本地


def local_ini_path(path):
    """设置.ini -> 设置.local.ini (同目录)"""
    base, ext = os.path.splitext(path)
    return base + ".local" + (ext or ".ini")


def new_config_parser():
    """关闭 % 插值: 话术里写「100%」不会让读配置报错"""
    return configparser.ConfigParser(interpolation=None)


def load_cfg(path):
    cp = new_config_parser()
    cp.read([path, local_ini_path(path)], encoding="utf-8-sig")   # 本地文件里的登录信息优先
    out = {}
    for sec, kv in DEFAULTS.items():
        out[sec] = dict(kv)
        for name in SECTION_ALIASES.get(sec, (sec,)):
            if cp.has_section(name):
                out[sec].update({k: v.strip() for k, v in cp.items(name)})
    return out


MIN_DELAY = 1.0   # 每条之间至少等 1 秒: 设置里写 0 也按 1 秒算


def parse_delay(s):
    try:
        lo, hi = [float(x) for x in str(s).split(",")]
    except Exception:
        return (2.0, 4.0)
    lo = max(MIN_DELAY, lo)
    return (lo, max(lo, hi))


def nap(page, ms, jitter=0.4):
    """把固定等待换成带抖动的等待, 更像真人"""
    try:
        t = int(int(ms) * random.uniform(1 - jitter, 1 + jitter))
        t = max(150, min(t, 30000))
        page.wait_for_timeout(t)
        return t
    except Exception:
        try:
            page.wait_for_timeout(ms)
        except Exception:
            pass
        return int(ms)


def sleep_between(cfg, factor=1.0):
    lo, hi = cfg
    time.sleep(random.uniform(lo, hi) * factor)


def cookie_list(s):
    out = []
    parts = [p.strip() for p in (s or "").split(";") if p.strip()]
    if len(parts) == 1 and "=" not in parts[0]:
        # 只粘了 PASS_ID 的值
        parts = ["PASS_ID=" + parts[0]]
    for part in parts:
        if "=" not in part:
            say("cookie 片段没有「=」, 已忽略:", part[:12])
            continue
        k, v = part.split("=", 1)
        out.append({"name": k.strip(), "value": v.strip(), "domain": ".pinduoduo.com", "path": "/"})
    return out


STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN','zh','en']});
try { Object.defineProperty(navigator, 'platform', {get: () => 'Win32'}); } catch(e) {}
try { Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8}); } catch(e) {}
try { Object.defineProperty(navigator, 'deviceMemory', {get: () => 8}); } catch(e) {}
if (!window.chrome) { window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}}; }
if (!navigator.plugins || navigator.plugins.length === 0) {
  Object.defineProperty(navigator, 'plugins', {get: () => [{name:'PDF Viewer'},{name:'Chrome PDF Viewer'},{name:'Chromium PDF Viewer'}]});
}
try {
  const q = navigator.permissions.query.bind(navigator.permissions);
  navigator.permissions.query = (p) => (p && p.name === 'notifications')
    ? Promise.resolve({state: Notification.permission}) : q(p);
} catch(e) {}
"""

WIN_SIZES = [(1440, 900), (1536, 864), (1600, 900), (1366, 768), (1512, 902)]


def open_page(pw, cfg, headed=True):
    profile = cfg["account"]["profile"]
    if not os.path.isabs(profile):
        profile = os.path.join(ROOT, profile)
    os.makedirs(profile, exist_ok=True)
    ua = UA_WORKBENCH if cfg["account"]["ua"] == "workbench" else None
    w, h = random.choice(WIN_SIZES)
    base_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-proxy-server",
        "--window-size=%d,%d" % (w, h),
        "--window-position=%d,%d" % (random.randint(0, 60), random.randint(0, 40)),
        "--lang=zh-CN",
    ]
    common = dict(headless=not headed, viewport=None, no_viewport=True,
                  args=base_args, user_agent=ua,
                  locale="zh-CN", timezone_id="Asia/Shanghai",
                  ignore_default_args=["--enable-automation"])
    ch = str(cfg["account"].get("channel") or "bundled").lower()
    kw = {}
    if ch == "chrome":
        kw["channel"] = "chrome"   # 用本机安装的正版 Chrome, 不再是 "Chrome for Testing"
    try:
        ctx = pw.chromium.launch_persistent_context(profile, **common, **kw)
    except Exception as ex:
        if kw:
            say("系统 Chrome 启动失败, 回退内置浏览器:", str(ex)[:90])
            kw = {}
            ctx = pw.chromium.launch_persistent_context(profile, **common)
        else:
            say("浏览器首次启动失败, 关闭沙箱重试:", str(ex)[:90])
            common["args"] = base_args + ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
            ctx = pw.chromium.launch_persistent_context(profile, **common)
    try:
        ctx.add_init_script(STEALTH_JS)
    except Exception:
        pass
    ck = cookie_list(cfg["account"]["cookie"])
    if ck:
        ctx.add_cookies(ck)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.set_default_timeout(15000)

    def _hook(pg):
        try:
            pg.on("dialog", _on_dialog)
        except Exception:
            pass

    _hook(page)
    try:
        ctx.on("page", _hook)   # 新标签页(售后详情/申诉表单)也要挂上
    except Exception:
        pass
    return ctx, page


def _on_dialog(d):
    """alert 只能点确定; confirm/prompt 是在问「要不要做」, 默认取消, 免得替人确认了意料外的操作"""
    try:
        kind = getattr(d, "type", "") or ""
        msg = (d.message or "")[:60]
        if kind in ("alert", "beforeunload"):
            say("  [浏览器弹窗:%s] %s -> 确定" % (kind, msg))
            d.accept()
        else:
            say("  [浏览器弹窗:%s] %s -> 已取消(为安全起见不自动确认)" % (kind, msg))
            d.dismiss()
    except Exception:
        pass


def check_login(page):
    page.goto(BASE + "/home", wait_until="domcontentloaded")
    if "/login" in page.url:
        say("未登录!")
        say("先点 [打开登录页] 扫码登录(或跑 1-登录商家后台.cmd), 再把 PASS_ID 填进 设置.ini 的 cookie")
        return False
    say("登录状态正常:", page.url)
    return True


def resp_json(resp):
    try:
        return resp.json()
    except Exception:
        try:
            return json.loads(resp.text())
        except Exception:
            return {}


# ------------------------------------------------------------- 自动申诉
APPEAL_TABS = ["维权申诉", "订单赔偿申诉", "极速退款申诉", "极速换货申诉"]


def collect_appealable(page):
    """可申诉列表: 4 个子页签逐个点, 每个页签用 expect_response 精确绑定,
    这样每条订单都能确定它到底属于哪个队列"""
    pred_url = "auncel/mms/appeal/queryCanAppealInfoList"
    items, total = [], 0

    def _is_list(r):
        try:
            return pred_url in r.url and r.request.method == "POST"
        except Exception:
            return False

    page.goto(APPEAL_LIST_URL, wait_until="domcontentloaded")
    nap(page, 3000)
    try:
        say("申诉页: %s" % page.title()[:30])
    except Exception:
        pass

    # 首屏可能已经有数据(页面记住了上次的页签), 先收下但标记未知
    try:
        first = page.wait_for_response(_is_list, timeout=6000)
        items, total = _merge_appeal_items(resp_json(first), items, total, "")
        say("首屏列表 +%d 条" % len(items))
    except Exception:
        pass

    for tab in ["极速换货申诉", "极速退款申诉", "订单赔偿申诉", "维权申诉"]:
        try:
            loc = page.get_by_text(re.compile("^" + tab))
            if not loc.count():
                say("没有子页签: " + tab)
                continue
            before = len(items)
            try:
                with page.expect_response(_is_list, timeout=15000) as info:
                    loc.first.click(timeout=6000)
                items, total = _merge_appeal_items(resp_json(info.value), items, total, tab)
            except PWTimeout:
                # 有些页签切换不会发请求(缓存), 退化为等待后读当前页
                nap(page, 1500)
            say("页签 %s: +%d 条" % (tab, len(items) - before))
            # 该页签内翻页
            for _ in range(20):
                nxt = page.get_by_test_id("beast-core-pagination-next")
                if not nxt.count() or nxt.first.is_disabled():
                    break
                try:
                    with page.expect_response(_is_list, timeout=12000) as info:
                        nxt.first.click(timeout=5000)
                    items, total = _merge_appeal_items(resp_json(info.value), items, total, tab)
                except Exception:
                    break
        except Exception as e:
            say("页签 %s 处理失败: %s" % (tab, str(e)[:60]))
            continue

    # 切回「维权申诉」, 免得界面停在别的队列让人误会
    try:
        loc = page.get_by_text(re.compile("^维权申诉"))
        if loc.count():
            loc.first.click(timeout=5000)
            nap(page, 800)
            say("已切回「维权申诉」页签")
    except Exception:
        pass

    say("可申诉合计 %d 条 (total=%s)" % (len(items), total))
    return items


def _merge_appeal_items(data, items, total, tab=""):
    res = (data or {}).get("result") or {}
    rows = (res.get("queryCanAppealInfoDetails")
            or res.get("queryCanAppealInfoList")
            or res.get("list") or [])
    t = res.get("total")
    if isinstance(t, int):
        total = max(total, t)
    if not rows and not items:
        say("列表返回: %s" % json.dumps(data, ensure_ascii=False)[:240])
    seen = {str(x.get("orderSn")) for x in items}
    for r in rows:
        sn = str(r.get("orderSn") or "")
        if sn and sn in seen:
            continue
        try:
            r["_tab"] = tab
        except Exception:
            pass
        items.append(r)
        seen.add(sn)
    return items, total


def goto_order_row(page, order_sn, prefer_tab=None):
    """在 4 个子页签里依次搜索该订单号, 直到找到行"""
    tabs = []
    if prefer_tab:
        tabs.append(prefer_tab)
    tabs += [t for t in APPEAL_TABS if t != prefer_tab]
    for name in tabs:
        try:
            el = page.get_by_text(re.compile("^" + name))
            if not el.count():
                continue
            el.first.click(timeout=6000)
            nap(page, 1200)
        except Exception:
            continue
        try:
            box = page.get_by_placeholder("请输入")
            if not box.count():
                continue
            box.first.click()
            box.first.fill(order_sn)
            page.get_by_role("button", name=re.compile("^查询$")).first.click()
            nap(page, 1800)
        except Exception as e:
            say("  搜索失败(%s): %s" % (name, str(e)[:50]))
            continue
        if page.locator("tr", has_text=order_sn).count():
            say("  定位到订单行(子页签:%s)" % name)
            acts = row_actions(page, order_sn)
            if acts:
                say("  行内动作: %s" % acts)
            return name
    return None


def row_actions(page, order_sn):
    """行内可点的动作文本(链接+按钮)"""
    acts = []
    try:
        row = page.locator("tr", has_text=order_sn).first
        for loc in (row.get_by_test_id("beast-core-button-link"), row.get_by_role("button")):
            try:
                acts += [t.strip() for t in loc.all_inner_texts() if t.strip()]
            except Exception:
                pass
    except Exception:
        pass
    out = []
    for a in acts:
        if a not in out:
            out.append(a)
    return out


def probe_appeal_form(page, order_sn):
    """点「发起申诉」后把表单结构抓下来(只做一次, 不提交)"""
    try:
        row = page.locator("tr", has_text=order_sn).first
        row.get_by_text("发起申诉").first.click(timeout=8000)
        nap(page, 3000)
        path = os.path.join(ROOT, "_tmp", "appeal_form_%s.png" % order_sn)
        page.screenshot(path=path)
        say("  已截图申诉表单: _tmp/appeal_form_%s.png" % order_sn)
        info = page.evaluate("""() => {
            const o = {dialogs: [], fields: [], btns: []};
            document.querySelectorAll('[role=dialog],[data-testid*=modal],[data-testid*=drawer]').forEach(d => o.dialogs.push((d.getAttribute('data-testid') || '').slice(0, 30)));
            document.querySelectorAll('input,textarea').forEach(i => {
                const r = i.getBoundingClientRect();
                if (r.width > 0) o.fields.push((i.getAttribute('data-testid') || i.placeholder || i.tagName).slice(0, 26));
            });
            document.querySelectorAll('button').forEach(b => {
                const r = b.getBoundingClientRect(); const t = (b.innerText || '').trim();
                if (r.width > 0 && t && t.length < 10) o.btns.push(t);
            });
            return o;
        }""")
        say("  表单结构: %s" % json.dumps(info, ensure_ascii=False)[:380])
        return info
    except Exception as e:
        say("  探测表单失败:", str(e)[:110])
        return None


def enter_after_sales(page, order_sn):
    """点行内「售后详情」, 等它弹出新标签页(原版就是这么做的: RunAndWaitForPopupAsync)"""
    row = page.locator("tr", has_text=order_sn).first
    link = row.get_by_test_id("beast-core-button-link").filter(has_text="售后详情").first
    try:
        with page.expect_popup(timeout=15000) as pi:
            link.click(timeout=10000)
        np = pi.value
        np.wait_for_load_state("domcontentloaded", timeout=20000)
        try:
            np.bring_to_front()
        except Exception:
            pass
        detail_url = np.url

        def _has_btn():
            try:
                return (np.get_by_role("button", name="维权申诉").count()
                        or np.get_by_text("维权申诉").count())
            except Exception:
                return 0

        for _ in range(12):
            if _has_btn():
                break
            nap(np, 700)
        # SSR 页可能被前端路由带回首页, 直接用 detail url 重开(最多 2 次)
        for attempt in range(2):
            if _has_btn():
                break
            if "aftersales-ssr/detail" in detail_url:
                say("  详情页没渲染出按钮, 重新打开(第 %d 次)" % (attempt + 1))
                try:
                    np.goto(detail_url, wait_until="domcontentloaded", timeout=25000)
                except Exception:
                    pass
                for _ in range(10):
                    if _has_btn():
                        break
                    nap(np, 700)
        say("  售后详情页: %s | 按钮=%d" % (np.url[:60], _has_btn()))
        return np
    except Exception as e:
        say("  没等到新标签页: " + str(e)[:70])
        return None


def click_weiquan(page, detail_url, tries=3):
    """详情页可能被前端路由跳回首页, 所以每次先 goto 再立即点「维权申诉」"""
    for i in range(tries):
        if i > 0:
            # 第一次直接用当前详情页(最稳), 失败后再重新导航
            try:
                page.goto(detail_url, wait_until="domcontentloaded", timeout=25000)
            except Exception:
                pass
        for _ in range(12):
            try:
                b = page.get_by_role("button", name="维权申诉")
                t = page.get_by_text("维权申诉")
                if (b.count() and b.first.is_visible()) or (t.count() and t.first.is_visible()):
                    break
            except Exception:
                pass
            nap(page, 600)
        try:
            btn = page.get_by_role("button", name="维权申诉")
            if not (btn.count() and btn.first.is_visible()):
                btn = page.get_by_text("维权申诉")
            btn.first.click(timeout=8000)
            say("  ok 点击「维权申诉」(第 %d 次)" % (i + 1))
            return True
        except Exception as e:
            say("  第 %d 次点击失败: %s" % (i + 1, str(e)[:60]))
            continue
    return False


def get_check_list(page, order_sn):
    """点「售后详情」触发 checkAppeal, 拿到各申诉类型的可申诉上限(单位:分)"""
    try:
        row = page.locator("tr", has_text=order_sn).first
        with page.expect_response(
            lambda r: "mercury/appeal/checkAppeal" in r.url, timeout=15000) as info:
            row.get_by_test_id("beast-core-button-link").filter(has_text="售后详情").first.click(timeout=10000)
        data = resp_json(info.value)
        checks = ((data.get("result") or {}).get("checkList")) or []
        out = {}
        for c in checks:
            if c.get("maxAmount") is not None:
                out[str(c.get("name") or "")] = float(c["maxAmount"]) / 100.0
        say("  可申诉额度:", out or "无")
        return out
    except Exception as ex:
        say("  取额度失败(将按设置处理):", str(ex)[:90])
        return {}


def resolve_amount(cfg, amount_arg, check_list, kind):
    """优先级: 命令行 > 设置.ini; auto=拉满 checkAppeal 给的 maxAmount"""
    raw = amount_arg if amount_arg is not None else cfg["appeal"].get("amount", "auto")
    if isinstance(raw, (int, float)):
        return float(raw)
    raw = str(raw).strip()
    if raw == "" or raw.lower() == "none":
        return None
    if raw.lower() == "auto":
        v = check_list.get(kind)
        if v is None and kind:
            # 名字可能是「货款」「运费申诉-退货运费」之类, 只认同一类型
            head = str(kind)[:2]
            hits = [val for name, val in check_list.items() if head and head in name]
            if len(hits) == 1:
                v = hits[0]
        if v is None:
            say("  ! 没拿到「%s」的可申诉上限 %s, 金额留空" % (kind, list(check_list) or ""))
        return v
    try:
        v = float(raw)
    except ValueError:
        say("  ! 金额「%s」不是数字, 金额留空(不会自动拉满)" % raw)
        return None
    if v < 0:
        say("  ! 金额不能为负, 金额留空")
        return None
    return v


def scroll_page(page, downs=6, ups=3):
    """原版会主动上下滚动, 懒加载区块才会渲染(带动量抖动)"""
    try:
        for _ in range(max(1, int(downs * random.uniform(0.7, 1.3)))):
            page.mouse.wheel(0, random.randint(70, 140))
            nap(page, 120, 0.6)
        for _ in range(max(1, int(ups * random.uniform(0.6, 1.2)))):
            page.mouse.wheel(0, -random.randint(120, 240))
            nap(page, 120, 0.6)
        nap(page, 300, 0.5)
    except Exception:
        pass


def verify_submitted(page, modal=None, timeout=12000):
    """原版校验: 提交后出现「查看申诉记录」按钮 = 成功"""
    try:
        page.get_by_role("button", name=re.compile("查看申诉记录")).first.wait_for(
            state="visible", timeout=timeout)
        return True, "出现「查看申诉记录」"
    except Exception:
        pass
    try:
        if modal is not None and modal.count() and not modal.first.is_visible():
            return True, "弹窗已关闭"
    except Exception:
        pass
    return False, ""


def _shot_fail(page, order_sn, tag="fail"):
    try:
        p = os.path.join(ROOT, "_tmp", "%s_%s.png" % (tag, order_sn))
        page.screenshot(path=p)
        say("  截图: _tmp/%s_%s.png" % (tag, order_sn))
    except Exception:
        pass


def _step(page, order_sn, name, fn):
    """执行一步并记录; 失败截图后抛出"""
    try:
        fn()
        say("  ok " + name)
        return True
    except Exception as e:
        say("  失败 %s: %s" % (name, str(e)[:110]))
        _shot_fail(page, order_sn)
        raise


def _click_first(page, locators, what, order_sn, timeout=8000):
    for loc in locators:
        try:
            if loc.count():
                loc.first.scroll_into_view_if_needed(timeout=3000)
                loc.first.click(timeout=timeout)
                say("  ok 点击 " + what)
                return
        except Exception:
            continue
    raise RuntimeError("找不到可点的「%s」" % what)


def _fill_amount(page, modal, price, order_sn):
    nap(page, 300, 0.7)
    amt = modal.locator("[data-testid=beast-core-inputNumber-htmlInput]").first
    amt.click(timeout=6000)
    amt.fill("") if price is None else amt.fill(("%g" % price))
    say("  ok 金额=%s" % ("(留空)" if price is None else ("%g" % price)))


def _submit_appeal(page, order_sn):
    for name in ("提交申诉", "确认提交", "提交", "确定"):
        b = page.get_by_role("button", name=re.compile("^" + name + "$"))
        if b.count():
            b.first.scroll_into_view_if_needed(timeout=3000)
            b.first.click(timeout=8000)
            say("  ok 点击「%s」" % name)
            return
    ok = page.get_by_test_id("beast-core-modal-ok-button")
    if ok.count():
        ok.first.click(timeout=8000)
        say("  ok 点击弹窗确定")
        return
    raise RuntimeError("没找到提交按钮")


def _page_has_order(page, order_sn):
    if not order_sn:
        return True
    try:
        if order_sn in (page.url or ""):
            return True
        return page.get_by_text(order_sn).count() > 0
    except Exception:
        return False


SUCCESS_RE = re.compile("提交成功|申诉成功|已提交申诉|申诉已提交|等待平台审核|审核中")


def _verify_page_form(page, order_sn):
    """整页表单(没有弹窗)的提交校验: 必须看到成功提示, 或表单输入框消失且没有报错"""
    nap(page, 2500)
    try:
        if page.get_by_text(SUCCESS_RE).count():
            return True, "页面出现成功提示"
    except Exception:
        pass
    still = 0
    try:
        still = (page.locator("[data-testid=beast-core-textArea-htmlInput]").count()
                 + page.locator("[data-testid=beast-core-inputNumber-htmlInput]").count())
    except Exception:
        still = 1
    err = ""
    try:
        e = page.locator("[data-testid*=form-item-error], [data-testid*=toast]")
        if e.count() and e.first.is_visible():
            err = (e.first.inner_text() or "")[:120].replace(chr(10), " ")
    except Exception:
        pass
    if not still and not err:
        return True, "表单已消失"
    _shot_fail(page, order_sn, "fail")
    return False, err or "表单还在, 没看到成功提示"


def _verify_submitted(page, order_sn):
    """提交后校验: 弹窗关闭视为成功; 仍开着则抓错误文案"""
    nap(page, 2200)
    body = page.locator("[data-testid=beast-core-modal-body]")
    still_open = False
    try:
        still_open = body.count() > 0 and body.first.is_visible()
    except Exception:
        still_open = False
    if not still_open:
        return True, ""
    msg = ""
    try:
        modal = body.first
        msg = (modal.inner_text() or "")[:160].replace(chr(10), " ")
    except Exception:
        pass
    _shot_fail(page, order_sn, "fail")
    return False, msg


def appeal_fill_submit(page, cfg, item, amount, dry, order_sn=None, spec=None, kind=None):
    """假设申诉表单已经打开: 选原因 -> 金额 -> 话术 -> 图 -> (演练停/真跑提交)
    适配两种形态: 维权申诉弹窗(有「非以上申诉原因」) 和 极速退款「发起申诉」表单(字段未知, 尽力而为)"""
    a = cfg["appeal"]
    order_sn = order_sn or str(item.get("orderSn") or "")
    spec = spec if spec is not None else (item.get("goodsSpec") or "")
    kind = kind or a["kind"]
    if str(kind or "").startswith("其他"):
        price = None
        say("  其他申诉: 不填金额")
    else:
        price = resolve_amount(cfg, amount, a.get("_check_list") or {}, kind)
        say("  金额策略: %s -> %s" % (a.get("amount", "auto"), price))

    # 若「发起申诉」打开的是新标签页, 切过去接管 —— 但只接管能看到本订单号的那一页,
    # 免得切到之前遗留的别的订单页面上填单提交
    try:
        pages = page.context.pages
        if len(pages) > 1:
            last = pages[-1]
            if last is not page:
                last.wait_for_load_state("domcontentloaded", timeout=8000)
                if _page_has_order(last, order_sn):
                    say("  切换到新打开的页面: " + last.url[:60])
                    page = last
                else:
                    say("  最后打开的标签页看不到订单 %s, 不切换: %s" % (order_sn, last.url[:60]))
    except Exception as e:
        say("  检查新页面失败: " + str(e)[:60])
    if order_sn and not _page_has_order(page, order_sn):
        _shot_fail(page, order_sn, "wrongpage")
        say("  ! 当前页面上找不到订单号 %s, 为防止填错单已停止" % order_sn)
        return "fail"

    # 等表单渲染(最多 10s)
    for _ in range(10):
        if (page.locator("[data-testid=beast-core-textArea-htmlInput]").count()
                or page.locator("[data-testid=beast-core-inputNumber-htmlInput]").count()):
            break
        nap(page, 1000)

    scope = page.locator("[data-testid=beast-core-modal-body]")
    if not (scope.count() and scope.first.is_visible()):
        scope = page
    is_modal = scope is not page
    say("  表单范围: %s" % ("弹窗" if is_modal else "整页"))

    has_form = (page.locator("[data-testid=beast-core-textArea-htmlInput]").count()
                or page.locator("[data-testid=beast-core-inputNumber-htmlInput]").count())
    if not has_form:
        say("  ! 没检测到申诉表单, 请先在浏览器里手动点开「发起申诉/维权申诉」")
        return "fail"

    # 原因: 货款=「非以上申诉原因」; 运费=级联里的「退货运费」+ 勾选一条说明
    is_freight = str(kind or "").startswith("运费")
    reason = (a.get("reason_freight_cascader") or "退货运费") if is_freight else (a.get("reason_goods") or "非以上申诉原因")
    try:
        casc = page.locator("[data-testid=beast-core-cascader-htmlInput]")
        wrapper = page.locator("[data-testid=beast-core-cascader-list-wrapper-0]")
        if casc.count():
            if not wrapper.count():
                casc.first.click(timeout=6000)
                nap(page, 900)
            opt = wrapper.get_by_text(reason) if wrapper.count() else page.get_by_text(reason)
            if not opt.count():
                opt = page.get_by_text(reason)
            if opt.count():
                opt.first.click(timeout=6000)
                nap(page, 800)
                say("  ok 选原因: " + reason)
                if is_freight:
                    chk = a.get("reason_freight_check") or "消费者无理由退货，退货运费不应商家承担"
                    try:
                        c = page.get_by_text(chk)
                        if c.count():
                            c.first.click(timeout=6000)
                            say("  ok 勾选: " + chk[:20])
                        else:
                            say("  ! 没找到勾选项「%s」" % chk[:20])
                    except Exception as e:
                        say("  勾选失败: " + str(e)[:50])
            else:
                opts = []
                try:
                    opts = [t.strip() for t in wrapper.first.inner_text().split(chr(10)) if t.strip()][:8]
                except Exception:
                    pass
                say("  ! 没找到原因「%s」, 可选: %s (可改 设置.ini 的 reason_goods)" % (reason, opts))
        else:
            r = page.get_by_text(reason)
            if r.count():
                r.first.click(timeout=6000)
                say("  ok 选原因: " + reason)
            else:
                say("  跳过原因选择(页面上没有级联选择和「%s」)" % reason)
    except Exception as e:
        say("  原因选择失败: " + str(e)[:70])

    # 金额
    try:
        amt = page.locator("[data-testid=beast-core-modal-body] [data-testid=beast-core-inputNumber-htmlInput]")
        if not amt.count():
            amt = page.locator("[data-testid=beast-core-inputNumber-htmlInput]")
        if amt.count():
            amt.first.click(timeout=5000)
            amt.first.fill("" if price is None else ("%g" % price))
            say("  ok 金额=%s" % ("(空)" if price is None else ("%g" % price)))
        else:
            say("  ! 没找到金额输入框")
    except Exception as e:
        say("  金额填写失败: " + str(e)[:60])

    # 话术
    try:
        ta = page.locator("[data-testid=beast-core-textArea-htmlInput]")
        if ta.count():
            text = build_message(a.get("msg_货款") if kind.startswith("货款") else a.get("msg_运费"),
                                 {"orderSn": order_sn, "goodsSpec": spec, "amount": price})
            ta.first.fill(text)
            say("  ok 话术: " + text[:50])
        else:
            say("  ! 没找到说明输入框")
    except Exception as e:
        say("  话术填写失败: " + str(e)[:60])

    # 图
    try:
        mode = str(a.get("pic_mode", "auto")).lower()
        pics = []
        if mode in ("folder", "local"):
            pics = pic_payloads(local_pics(order_sn, a.get("pic_dir") or "pics", int(a.get("pic_max") or 3)))
        if not pics and mode != "none":
            shot = a.get("_shot") or shot_payload(page, a.get("shot_selector") or "#pdd-app-skeleton-main-content")
            if shot:
                pics = [shot]
        if pics:
            page.locator("[data-testid=beast-core-upload-input]").first.set_input_files(pics)
            nap(page, 2000)
            say("  ok 上传 %d 张凭证图" % len(pics))
    except Exception as e:
        say("  图片上传跳过: " + str(e)[:60])

    _shot_fail(page, order_sn, "dry" if dry else "before_submit")
    if dry:
        say("  [演练] 表单已填完, 未提交")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return "dry"

    try:
        _submit_appeal(page, order_sn)
    except Exception as e:
        say("  提交按钮没找到: " + str(e)[:80])
        return "fail"
    okd, why = verify_submitted(page, page.locator("[data-testid=beast-core-modal-inner]") if is_modal else None)
    if okd:
        say("  ok 已提交 (%s)" % why)
        return "ok"
    if not is_modal:
        okd3, why3 = _verify_page_form(page, order_sn)
        if okd3:
            say("  ok 已提交 (%s)" % why3)
            return "ok"
        say("  提交未确认: " + (why3 or "无文案"))
        return "fail"
    okd2, msg = _verify_submitted(page, order_sn)
    if okd2:
        say("  ok 已提交 (弹窗已关闭)")
        return "ok"
    say("  提交未确认: " + (msg or "无文案"))
    return "fail"


def appeal_one(page, cfg, item, amount, dry):
    a = cfg["appeal"]
    order_sn = str(item.get("orderSn") or item.get("OrderSn") or "")
    spec = item.get("goodsSpec") or item.get("GoodsSpec") or ""
    kind = a["kind"]
    say("订单", order_sn, "|", kind, "|", str(spec)[:24])

    found_tab = goto_order_row(page, order_sn, (item or {}).get("_tab"))
    if not found_tab:
        raise RuntimeError("在 4 个子页签里都没找到订单 " + order_sn)
    if found_tab != "维权申诉":
        if dry:
            probe_appeal_form(page, order_sn)
            say("  [演练] 这是「%s」队列(动作: %s), 不是货款/运费申诉" % (found_tab, row_actions(page, order_sn)))
            return "probe"
        raise RuntimeError("订单在「%s」队列, 不是「维权申诉」; 该队列暂未接入" % found_tab)

    # 1) 售后详情 -> 新标签页(原版同款)
    detail = enter_after_sales(page, order_sn)
    if detail is None:
        raise RuntimeError("售后详情没打开新标签页, 无法继续")
    work = detail
    try:
        # 2) 截图(凭证) + 点「维权申诉」并拦 checkAppeal
        shot_sel = a.get("shot_selector") or "#pdd-app-skeleton-main-content"
        shot = shot_payload(work, shot_sel) if (a.get("pic_mode", "auto").lower() != "none") else None

        checks = {}
        detail_url = work.url
        clicked = False
        try:
            with work.expect_response(lambda r: "mercury/appeal/checkAppeal" in r.url, timeout=15000) as info:
                clicked = click_weiquan(work, detail_url)
            if clicked:
                data = resp_json(info.value)
                for c in ((data.get("result") or {}).get("checkList") or []):
                    if c.get("maxAmount") is not None:
                        checks[str(c.get("name") or "")] = float(c["maxAmount"]) / 100.0
                say("  ok 可申诉额度: %s" % (checks or "无"))
        except PWTimeout:
            say("  没拦到 checkAppeal(可能表单已开), 继续填单")
        if not clicked and not (work.locator("[data-testid=beast-core-cascader-htmlInput]").count()
                                or work.locator("[data-testid=beast-core-textArea-htmlInput]").count()):
            _shot_fail(work, order_sn, "noappealbtn")
            raise RuntimeError("维权申诉没打开: 详情页里点不到「维权申诉」")

        nap(work, 1200)
        okbtn = work.get_by_test_id("beast-core-modal-ok-button")
        if okbtn.count() and okbtn.first.is_visible():
            okbtn.first.click()
            nap(work, 500)

        # 3) 填单提交(复用通用实现)
        a["_check_list"] = checks
        a["_shot"] = shot
        res = appeal_fill_submit(work, cfg, item, amount, dry, order_sn, spec, kind)
        return res
    finally:
        try:
            if not dry:
                pass
        finally:
            try:
                work.close()
                say("  已关闭售后详情页")
            except Exception:
                pass


def run_appeal(cfg, amount, dry, limit):
    with sync_playwright() as pw:
        ctx, page = open_page(pw, cfg, headed=True)
        try:
            if not check_login(page):
                return 1
            items = collect_appealable(page)
            done = 0
            cap = limit or int(cfg["appeal"].get("max") or 0)
            for it in items:
                if cap and done >= cap:
                    break
                try:
                    res = appeal_one(page, cfg, it, amount, dry)
                    if res in ("ok", "dry"):
                        done += 1
                    else:
                        say("  结果: %s (不计入成功)" % res)
                except PWTimeout as e:
                    say("  跳过(元素超时):", str(e)[:100])
                except Exception as e:
                    say("  跳过(异常):", str(e)[:120])
                sleep_between(parse_delay(cfg["appeal"]["delay"]), 1.5)
            say("结束, 处理", done, "条")
            return 0
        finally:
            ctx.close()


# ------------------------------------------------------------- 差评举报
def apply_review_filters(page, want_scores=None, days=None):
    """点页面上的筛选器: 评价时间(近N天) + 用户评价得分(N星)
    原版 ChangeDescScoreAsync 就是这么做的 —— 让平台先筛, 差评才会排到前面"""
    applied = []
    try:
        page.goto(EVAL_URL, wait_until="domcontentloaded")
        nap(page, 3000)
    except Exception:
        pass
    if days:
        try:
            c = page.get_by_text(re.compile("^近%d天$" % int(days)))
            if c.count():
                c.first.click(timeout=5000)
                nap(page, 1800)
                applied.append("近%s天" % days)
        except Exception as e:
            say("  时间筛选失败: " + str(e)[:50])
    for s in (want_scores or []):
        try:
            c = page.get_by_text(re.compile("^%s星$" % s))
            if not c.count():
                say("  没找到「%s星」筛选" % s)
                continue
            c.first.click(timeout=5000)
            nap(page, 1800)
            applied.append(s + "星")
        except Exception as e:
            say("  %s星筛选失败: %s" % (s, str(e)[:40]))
    if applied:
        say("  已应用页面筛选: " + " / ".join(applied))
    return applied


def fetch_reviews(page, max_pages=5, want=None, need=0, days=None):
    """want=目标星级列表; need>0 时凑够这么多条就停, 不用翻到底"""
    """评价列表: 拦 saturn/reviews/list, 按分页翻页累加(原版也会翻页)"""
    captured = []

    def on_resp(r):
        try:
            if "saturn/reviews/list" in r.url:
                captured.append(r)
        except Exception:
            pass

    page.on("response", on_resp)
    try:
        if want or days:
            apply_review_filters(page, want, days)
        else:
            page.goto(EVAL_URL, wait_until="domcontentloaded")
            nap(page, 2000)
        # 筛选器点之前的响应是未筛选数据, 丢掉
        del captured[:]
        try:
            btn = page.get_by_role("button", name=re.compile("^查询$"))
            if not btn.count():
                btn = page.get_by_role("button", name=re.compile("查询|搜索"))
            if btn.count():
                btn.first.click()
            nap(page, 2500)
        except Exception:
            pass
        pages = max(1, int(max_pages or 1))
        for i in range(pages - 1):
            if need and want:
                cnt = 0
                for r in captured:
                    try:
                        for it in ((resp_json(r).get("result") or {}).get("data") or []):
                            if str(it.get("descScore")) in want:
                                cnt += 1
                    except Exception:
                        pass
                if cnt >= need:
                    say("已凑够 %d 条目标评价, 停止翻页" % cnt)
                    break
            nxt = page.get_by_test_id("beast-core-pagination-next")
            if not nxt.count() or nxt.first.is_disabled():
                break
            try:
                nxt.first.click(timeout=5000)
                nap(page, 1500)
            except Exception:
                break
    finally:
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass

    rows, total, seen = [], 0, set()
    for r in captured:
        try:
            data = resp_json(r)
        except Exception:
            continue
        res = data.get("result") or {}
        t = res.get("totalRows")
        if isinstance(t, int):
            total = max(total, t)
        for it in (res.get("data") or []):
            sn = str(it.get("orderSn") or "")
            if sn and sn in seen:
                continue
            rows.append(it)
            if sn:
                seen.add(sn)
    if not captured:
        say("没抓到评价列表(页面可能没加载完)")
    else:
        say("评价 %d 条 (totalRows=%s, 翻了 %d 页)" % (len(rows), total, min(pages, len(captured)) or 0))
    return rows


# ---------------- 回查审核结果: 提交过的单, 平台最后是通过还是驳回
# 只看页面/接口里的状态文字, 认不出来的一律记「没认出」, 不瞎猜
_REJECT_RE = re.compile("驳回|不通过|未通过|失败|拒绝|不成立|无效|已关闭")
_PASS_RE = re.compile("通过|成功|成立|已撤销|已删除")
_WAIT_RE = re.compile("审核中|处理中|待审核|待处理|申诉中|进行中|已提交")


def classify_status(texts):
    """texts: 状态相关的文字; 返回 通过 / 驳回 / 审核中 / ''(没认出)"""
    t = " ".join(str(x) for x in texts if x not in (None, ""))
    if not t:
        return ""
    if _REJECT_RE.search(t):
        return "驳回"
    if _WAIT_RE.search(t):
        return "审核中"
    if _PASS_RE.search(t):
        return "通过"
    return ""


_OTHER_KEYS = ("aftersale", "after_sale", "refund", "order", "pay", "ship", "express", "goods", "logistic")


def _status_texts(d, only_appeal=False):
    """从一条记录里挑出和状态有关的字段(只看字段名带 status/state/result/desc 的), 不碰买家信息.
    售后/退款/订单/物流自己的状态不算(「退款成功」不是申诉通过)"""
    out = []
    for k, v in (d or {}).items():
        kl = str(k).lower()
        if not any(w in kl for w in ("status", "state", "result", "desc", "audit")):
            continue
        if any(w in kl for w in _OTHER_KEYS):
            continue
        if only_appeal and not any(w in kl for w in ("appeal", "audit", "complain", "penalty")):
            continue
        if isinstance(v, dict):
            out.extend(_status_texts(v))
        elif isinstance(v, (str, int)) and not isinstance(v, bool):
            out.append(v if isinstance(v, str) else "%s=%s" % (k, v))
    return out


def _walk_rows(obj, key, found, depth=0):
    """在任意 JSON 里找带 key(如 orderSn) 的字典"""
    if depth > 8:
        return
    if isinstance(obj, dict):
        if obj.get(key):
            found.append(obj)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk_rows(v, key, found, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _walk_rows(v, key, found, depth + 1)


def _result_of(row):
    # 字段名明确是申诉/审核的优先; 没有再看其它状态字段
    texts = [x for x in _status_texts(row, only_appeal=True) if isinstance(x, str)] or \
        [x for x in _status_texts(row) if isinstance(x, str)]
    st = classify_status(texts)
    raw = " / ".join(sorted({str(x)[:20] for x in _status_texts(row)}))[:80]
    return {"status": st, "raw": raw}


def fetch_appeal_results(page, want, max_pages=5):
    """售后申诉: 打开申诉页的「申诉记录」, 拦所有带 appeal 的接口, 按订单号对上状态.
    want = 要查的订单号集合. 返回 {orderSn: {"status", "raw"}}"""
    want = {str(x) for x in want}
    caps = []

    def on_resp(r):
        try:
            if "appeal" in r.url.lower() and r.request.method in ("GET", "POST"):
                caps.append(r)
        except Exception:
            pass

    page.on("response", on_resp)
    try:
        page.goto(APPEAL_LIST_URL, wait_until="domcontentloaded")
        nap(page, 2500)
        tab = None
        for name in ("申诉记录", "申诉历史", "我的申诉", "查看申诉记录"):
            loc = page.get_by_text(re.compile("^" + name + "$"))
            if loc.count():
                tab = name
                try:
                    loc.first.click(timeout=6000)
                    nap(page, 2500)
                except Exception:
                    pass
                break
        say("回查: " + ("已打开「%s」" % tab if tab else "没找到「申诉记录」入口, 只看当前页"))
        for _ in range(max(1, int(max_pages)) - 1):
            nxt = page.get_by_test_id("beast-core-pagination-next")
            if not nxt.count() or nxt.first.is_disabled():
                break
            try:
                nxt.first.click(timeout=5000)
                nap(page, 1500)
            except Exception:
                break
    finally:
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass
    out = {}
    for r in caps:
        try:
            data = resp_json(r)
        except Exception:
            continue
        rows = []
        _walk_rows(data, "orderSn", rows)
        for row in rows:
            sn = str(row.get("orderSn") or "")
            if sn not in want:
                continue
            res = _result_of(row)
            # 同一单多条记录时, 认出来的优先
            if sn not in out or (res["status"] and not out[sn]["status"]):
                out[sn] = res
    say("回查售后申诉: 要查 %d 单, 对上 %d 单, 认出结果 %d 单" % (
        len(want), len(out), sum(1 for v in out.values() if v["status"])))
    return out


def fetch_complaint_results(page, want, max_pages=5):
    """负向体验申诉: 不按「可申诉」筛选, 读全部工单的申诉状态. want = 工单号集合"""
    want = {str(x) for x in want}
    caps = []

    def on_resp(r):
        try:
            if "colombo/tuju/appealList" in r.url:
                caps.append(r)
        except Exception:
            pass

    page.on("response", on_resp)
    try:
        page.goto(COMPLAIN_URL, wait_until="domcontentloaded")
        nap(page, 3000)
        for _ in range(max(1, int(max_pages)) - 1):
            nxt = page.get_by_test_id("beast-core-pagination-next")
            if not nxt.count() or nxt.first.is_disabled():
                break
            try:
                nxt.first.click(timeout=5000)
                nap(page, 1500)
            except Exception:
                break
    finally:
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass
    out = {}
    for r in caps:
        try:
            data = resp_json(r)
        except Exception:
            continue
        for it in ((data.get("result") or {}).get("merchantPenaltyTickets") or []):
            sn = str(it.get("ticketSn") or "")
            if sn in want:
                out[sn] = _result_of(it)
    say("回查负向体验申诉: 要查 %d 条, 对上 %d 条, 认出结果 %d 条" % (
        len(want), len(out), sum(1 for v in out.values() if v["status"])))
    return out


def review_result(row):
    """差评举报 / 差评申诉: 评价列表里 reportResult 的文字就是结果"""
    rr = (row or {}).get("reportResult")
    if not isinstance(rr, dict):
        return {"status": "", "raw": ""}
    desc = str(rr.get("clientDesc") or rr.get("desc") or "")
    if "未被举报" in desc:
        return {"status": "", "raw": desc[:40]}
    return {"status": classify_status([desc]), "raw": desc[:40]}


def report_one(page, cfg, row, dry):
    r = cfg["report"]
    order_sn = str(row.get("orderSn") or row.get("OrderSn") or "")
    if is_reported(row):
        say("已举报过, 跳过", order_sn)
        return "skip"
    want = [x.strip() for x in str(r.get("scores") or "").split(",") if x.strip()]
    if want and str(row.get("descScore")) not in want:
        say("  描述分 %s 不在 %s 里, 跳过 %s" % (row.get("descScore"), want, order_sn))
        return "skip"
    if not order_sn:
        say("  没有订单号, 无法确定是哪条评价, 跳过")
        return "skip"
    say("举报", order_sn, "|", str(row.get("goodsName") or "")[:24])

    target = find_row_paging(page, [order_sn], "举报", int(r.get("pages") or 3))
    if target is None:
        say("  页面上没找到这条评价的唯一一行, 跳过(防止举报错评价)")
        return "skip"
    nap(page, 400, 0.8)
    link = _action_links(target, "举报")
    if not link.count():
        say("  未找到举报链接")
        return "skip"
    link.first.click()

    modal = page.get_by_test_id("beast-core-modal-inner").filter(has_text="举报该评价")
    modal.wait_for(state="visible", timeout=10000)

    if dry:
        say("  [演练] 举报弹窗已开, 未选类型/未提交")
        close = modal.get_by_test_id("beast-core-modal-icon-close")
        if close.count():
            close.first.click()
        return "dry"

    radios = modal.get_by_test_id("beast-core-radio")
    if str(r.get("random_type") or "0").strip() in ("1", "true", "yes"):
        opts = [t.strip() for t in radios.all_inner_texts() if t.strip()]
        pick = random.choice(opts) if opts else r["type"]
        radios.filter(has_text=pick).first.click()
        say("  类型(随机): " + pick)
    else:
        radios.get_by_text(r["type"]).first.click()
    sleep_between(parse_delay(r["delay"]), 0.5)
    modal.get_by_test_id("beast-core-textArea-htmlInput").fill(
        r.get("msg", DEFAULTS["report"]["msg"]))
    sleep_between(parse_delay(r["delay"]), 0.5)
    msg = ""
    try:
        with page.expect_response(lambda r: ("report" in r.url.lower() and "review" in r.url.lower())
                                  or "reviews/report" in r.url, timeout=15000) as info:
            modal.get_by_test_id("beast-core-modal-ok-button").get_by_text("确定").click()
        try:
            data = resp_json(info.value)
            msg = str((data.get("errorMsg") or data.get("error_msg")
                       or (data.get("result") or {}).get("message") or ""))[:60]
        except Exception:
            pass
    except PWTimeout:
        nap(page, 1500)
    nap(page, 800)

    if page.get_by_text("举报次数超过上限").count():
        say("  举报次数已达上限")
        return "limit"
    if msg:
        say("  接口返回: " + msg)
    if page.get_by_test_id("beast-core-modal-inner").filter(has_text="举报该评价").count():
        say("  弹窗未关闭, 可能失败: " + (msg or "无提示"))
        return "fail"
    say("  已提交" + (" (" + msg + ")" if msg else ""))
    return "ok"


def run_report(cfg, dry, limit):
    with sync_playwright() as pw:
        ctx, page = open_page(pw, cfg, headed=True)
        try:
            if not check_login(page):
                return 1
            r = cfg["report"]
            cap = limit or int(r.get("max") or 0)
            max_pages = int(r.get("pages") or 3)
            want = [x.strip() for x in str(r.get("scores") or "").split(",") if x.strip()]
            if not want:
                say("设置.ini [举报] scores 为空, 为防止举报好评, 默认只处理 1,2 星")
                want = ["1", "2"]
                r["scores"] = "1,2"
            rows = fetch_reviews(page, max_pages, want=want, need=cap, days=r.get("days"))
            rows = [x for x in rows if str(x.get("descScore")) in want]
            say("符合 %s 星的评价 %d 条" % (",".join(want), len(rows)))
            done = 0
            for row in rows:
                if cap and done >= cap:
                    break
                # fetch_reviews 翻到了后面的页, 回到第 1 页再逐条找
                try:
                    apply_review_filters(page, want, r.get("days"))
                    st = report_one(page, cfg, row, dry)
                except Exception as e:
                    say("  跳过(异常):", str(e)[:120])
                    st = "fail"
                if st == "limit":
                    say("结束(触达上限)")
                    return 0
                if st in ("ok", "dry"):
                    done += 1
                sleep_between(parse_delay(r["delay"]), 1.2)
            say("结束, 处理", done, "条")
            return 0
        finally:
            ctx.close()


# ------------------------------------------------------------- 登录 / 自检
def run_login(cfg):
    with sync_playwright() as pw:
        ctx, page = open_page(pw, cfg, headed=True)
        page.goto(BASE + "/login")
        say("浏览器已打开, 请扫码登录商家后台.")
        say("登录成功后回到这里按 [回车] ...")
        try:
            input()
        except EOFError:
            pass
        ck = [c for c in ctx.cookies() if c["name"] == "PASS_ID"]
        if ck:
            say("已拿到 PASS_ID, 可以写进 设置.ini 的 cookie 项:")
            say("   cookie = PASS_ID=" + ck[0]["value"])
        else:
            say("没抓到 PASS_ID, 请确认已登录到 mms.pinduoduo.com")
        ctx.close()
    return 0


def run_doctor(cfg):
    import playwright
    say("Python:", sys.version.split()[0])
    say("Playwright:", playwright.__file__)
    say("Browsers:", os.environ["PLAYWRIGHT_BROWSERS_PATH"],
        "exists=" + str(os.path.isdir(os.environ["PLAYWRIGHT_BROWSERS_PATH"])))
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        pg = b.new_page()
        pg.set_content("<b id=x>ok</b>")
        say("Chromium 启动测试:", pg.inner_text("#x"))
        b.close()
    say("自检通过")
    return 0


def run_pagecheck(cfg):
    """命令行版「检查申诉页面」: 控制台没开时用. 只读, 不提交"""
    import page_check
    with sync_playwright() as pw:
        ctx, page = open_page(pw, cfg, headed=True)
        if not check_login(page):
            say("还没登录: 先运行「1-登录商家后台」扫码, 再来检查")
            ctx.close()
            return 1
        res = page_check.run(page, cfg, os.path.join(ROOT, "导出"), open_forms=True)
        say("结果文件: 导出\\" + res["name"])
        ctx.close()
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["login", "appeal", "report", "doctor", "pagecheck"])
    ap.add_argument("--config", default=os.path.join(ROOT, "设置.ini"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--amount", type=float, default=None)
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--yes", action="store_true", help="真跑确认, 不带则强制演练")
    a = ap.parse_args()

    cfg = load_cfg(a.config)
    dry = a.dry_run or not a.yes
    if a.cmd in ("appeal", "report") and dry:
        say(">>> 演练模式 (不点提交). 要真跑请加参数 --yes 或使用 [..-真跑.cmd]")
    if a.cmd == "login":
        rc = run_login(cfg)
    elif a.cmd == "doctor":
        rc = run_doctor(cfg)
    elif a.cmd == "pagecheck":
        rc = run_pagecheck(cfg)
    elif a.cmd == "appeal":
        rc = run_appeal(cfg, a.amount, dry, a.max)
    else:
        rc = run_report(cfg, dry, a.max)
    return rc or 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
