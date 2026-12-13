# -*- coding: utf-8 -*-
"""图形界面(本地网页): 浏览器里选订单/选差评, 点按钮执行."""
import json, os, queue, re, socket, sys, threading, time, traceback, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
os.environ["TEMP"] = os.path.join(ROOT, "_tmp")
os.environ["TMP"] = os.environ["TEMP"]
os.environ["TMPDIR"] = os.environ["TEMP"]
os.makedirs(os.environ["TEMP"], exist_ok=True)

import pdd_ops as core
from playwright.sync_api import sync_playwright

INI = os.path.join(ROOT, "设置.ini")
LOCAL_INI = core.local_ini_path(INI)   # 登录 cookie、店铺名/ID 只写这里, 不进仓库

# ---------------- 日志
LOG = []
LOG_LOCK = threading.Lock()


def push_log(msg):
    with LOG_LOCK:
        LOG.append({"i": len(LOG) + 1, "t": time.strftime("%H:%M:%S"), "m": str(msg)})
        if len(LOG) > 4000:
            del LOG[:1000]


core.LOG_SINK = push_log

# ---------------- 单线程 worker: playwright 只能在创建它的线程里用
JOBS = queue.Queue()
VER = ""
try:
    VER = time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(os.path.join(HERE, "pdd_ops.py"))))
except Exception:
    pass

STATE = {"pw": None, "ctx": None, "page": None, "profile": None,
         "lists": {"appeals": [], "reviews": [], "complaints": []}}


def worker():
    with sync_playwright() as pw:
        STATE["pw"] = pw
        while True:
            job = JOBS.get()
            if job is None:
                break
            fn, box, done = job
            try:
                STATE["last_error"] = ""
                box["r"] = fn(pw)
            except Exception as e:
                box["e"] = str(e)[:400]
                STATE["last_error"] = str(e)[:220]
                push_log("ERROR: " + traceback.format_exc(limit=3).replace(chr(10), " | ")[:600])
            finally:
                done.set()
        try:
            if STATE["ctx"]:
                STATE["ctx"].close()
        except Exception:
            pass


def reply(fn):
    """跑任务并把结果解包成前端可用的 dict"""
    out = call(fn)
    if "e" in out:
        return {"ok": False, "msg": out["e"]}
    r = out.get("r")
    if isinstance(r, dict):
        return r
    return {"ok": True, "result": r}


def fire(fn):
    """投递任务但不等待: 用于起浏览器这类慢操作, 前端立刻有反馈"""
    JOBS.put((fn, {}, threading.Event()))


def call(fn, timeout=900):
    box, done = {}, threading.Event()
    JOBS.put((fn, box, done))
    if not done.wait(timeout):
        return {"e": "超时"}
    if "e" in box:
        return {"e": box["e"]}
    return {"r": box.get("r")}


# ---------------- 停止开关: 界面点「做完这条就停」时置位, 批量循环每条开始前检查
def stop_reset():
    STATE["stop"] = False


def stop_wanted():
    if STATE.get("stop"):
        push_log("收到停止请求, 当前这条做完后停下")
        return True
    return False


# ---------------- 处理记录: 哪些单演练过/提交过, 重启不丢; 已提交过的不再重复提交
HIST_PATH = os.path.join(ROOT, "_data", "处理记录.json")
HIST_LOCK = threading.Lock()


def _hist_shop(cfg=None):
    """按店铺分开记(多档位时每家店一份); 没读到店铺 ID 时按档位名"""
    cfg = cfg or read_ini()
    return str(cfg.get("店铺", {}).get("id") or "").strip() or ("档位:" + cfg.get("账号", {}).get("profile", "userdata"))


def _hist_load():
    try:
        with open(HIST_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def hist_table(cfg=None):
    """本店全部记录: {kind: {id: {...}}}; 列表接口一次读出来, 别每行读一次文件"""
    return _hist_load().get(_hist_shop(cfg), {})


def hist_for(kind, ids, cfg=None):
    """{id: {"dry": "12-13 11:20", "ok": "12-13 11:25"}}, 只返回有记录的"""
    shop = _hist_load().get(_hist_shop(cfg), {}).get(kind, {})
    return {i: shop[i] for i in ids if i in shop}


def hist_done(kind, sn, cfg=None):
    return bool(hist_for(kind, [sn], cfg).get(sn, {}).get("ok"))


def hist_mark(kind, sn, result, dry, cfg=None):
    """演练成功记 dry, 真提交成功记 ok; 其余结果不记"""
    if not sn or result not in ("ok", "dry"):
        return
    field = "dry" if dry else "ok"
    with HIST_LOCK:
        d = _hist_load()
        rec = d.setdefault(_hist_shop(cfg), {}).setdefault(kind, {}).setdefault(sn, {})
        rec[field] = time.strftime("%m-%d %H:%M")
        try:
            os.makedirs(os.path.dirname(HIST_PATH), exist_ok=True)
            tmp = HIST_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, HIST_PATH)
        except Exception as e:
            push_log("  处理记录没写上: " + str(e)[:80])


def clean_old_shots(days=None):
    """_tmp 里的截图带买家信息: 超过 N 天的删掉(只删 _tmp 第一层的图片, 不碰子目录和其它文件)"""
    if days is None:
        try:
            days = int(str(read_ini().get("账号", {}).get("shot_keep_days", "7")).strip() or 7)
        except Exception:
            days = 7
    if days <= 0:
        return 0
    tmp = os.path.join(ROOT, "_tmp")
    cut = time.time() - days * 86400
    n = 0
    try:
        for fn in os.listdir(tmp):
            fp = os.path.join(tmp, fn)
            if fn.lower().endswith((".png", ".jpg", ".jpeg")) and os.path.isfile(fp) and os.path.getmtime(fp) < cut:
                try:
                    os.remove(fp)
                    n += 1
                except Exception:
                    pass
    except FileNotFoundError:
        return 0
    if n:
        push_log("已清理 _tmp 里 %d 天前的截图 %d 张" % (days, n))
    return n


# ---------------- 配置读写(保留注释, 只改值)
def read_ini():
    cp = core.new_config_parser()
    cp.read([INI, LOCAL_INI], encoding="utf-8-sig")   # 本地文件里的登录信息优先
    out = {}
    for sec in cp.sections():
        out[sec] = {k: v.strip() for k, v in cp.items(sec)}
    return out


def patch_ini(updates):
    """updates: [(section, key, value), ...] 逐行替换, 不动注释.
    登录 cookie、店铺名/ID 写进 设置.local.ini, 其余写 设置.ini"""
    local = [u for u in updates if (u[0], u[1]) in core.LOCAL_KEYS]
    rest = [u for u in updates if (u[0], u[1]) not in core.LOCAL_KEYS]
    if local:
        _patch_file(LOCAL_INI, local)
    if rest:
        _patch_file(INI, rest)


def migrate_local_secrets():
    """老版本把 cookie 和店铺信息写在 设置.ini 里: 启动时挪到 设置.local.ini, 设置.ini 里清空"""
    cp = core.new_config_parser()
    cp.read(INI, encoding="utf-8-sig")
    lc = core.new_config_parser()
    lc.read(LOCAL_INI, encoding="utf-8-sig")
    move, blank = [], []
    for sec, key in sorted(core.LOCAL_KEYS):
        v = cp.get(sec, key, fallback="").strip()
        if not v:
            continue
        blank.append((sec, key, ""))
        if not lc.get(sec, key, fallback="").strip():
            move.append((sec, key, v))
    if not blank:
        return
    if move:
        _patch_file(LOCAL_INI, move)
    _patch_file(INI, blank)
    push_log("登录信息已从 设置.ini 挪到 设置.local.ini(这个文件不进仓库)")


def _patch_file(path, updates):
    try:
        text = open(path, encoding="utf-8-sig").read()
    except FileNotFoundError:
        text = ""
    lines = text.splitlines()
    for sec, key, val in updates:
        # ini 一项只能占一行: 换行改成空格, 否则下次读配置直接报错
        val = " ".join(str(val if val is not None else "").splitlines()).strip()
        cur = None
        hit = False
        for i, ln in enumerate(lines):
            m = re.match(r"\s*\[(.+?)\]\s*$", ln)
            if m:
                cur = m.group(1).strip()
                continue
            if cur != sec:
                continue
            m2 = re.match(r"(\s*" + re.escape(key) + r"\s*=\s*)(.*)$", ln)
            if m2:
                lines[i] = (m2.group(1) + str(val)).rstrip()
                hit = True
                break
        if not hit:
            # 追加到对应 section 末尾
            idx = None
            for i, ln in enumerate(lines):
                if re.match(r"\s*\[" + re.escape(sec) + r"\]\s*$", ln):
                    idx = i
                    break
            row = str(key) + " = " + str(val)
            if idx is None:
                lines += ["", "[" + sec + "]", row]
            else:
                j = idx + 1
                while j < len(lines) and not re.match(r"\s*\[.+\]\s*$", lines[j]):
                    j += 1
                lines.insert(j, row)
    open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")


# ---------------- 浏览器会话
def core_cfg(raw):
    a = raw.get("账号", {})
    return {"account": {
        "cookie": a.get("cookie", ""),
        "profile": a.get("profile", "userdata"),
        "ua": a.get("ua", "workbench"),
        "channel": a.get("channel", "bundled"),
    }}


def ensure_page(pw, cfg):
    cfg = core_cfg(cfg)
    prof = cfg["account"]["profile"]
    if STATE["page"] is not None and STATE["profile"] == prof:
        try:
            if not STATE["page"].is_closed() and not STATE["ctx"].pages == []:
                return STATE["page"]
        except Exception:
            pass
        push_log("页面已失效, 重新打开浏览器")
        try:
            STATE["ctx"].close()
        except Exception:
            pass
        STATE["ctx"] = STATE["page"] = None
    try:
        if STATE["ctx"]:
            STATE["ctx"].close()
    except Exception:
        pass
    STATE["ctx"], STATE["page"] = core.open_page(pw, cfg, headed=True)
    _attach_sniffer(STATE["page"])
    STATE["profile"] = prof
    push_log("浏览器已启动, profile=" + prof)
    # 用浏览器里的真实 cookie 校正 设置.ini(避免 ini 过期而浏览器已登录)
    try:
        cks = [c for c in STATE["ctx"].cookies() if c.get("name") == "PASS_ID"]
        if cks:
            live = "PASS_ID=" + cks[0]["value"]
            if live != cfg["account"].get("cookie", ""):
                patch_ini([("账号", "cookie", live)])
                push_log("已用浏览器 cookie 更新 设置.ini")
    except Exception:
        pass
    return STATE["page"]


def _page_ready(pw, cfg):
    """浏览器被关掉/页面失效时自动重开, 不让请求直接报错"""
    page = None
    for _ in range(2):
        page = ensure_page(pw, cfg)
        try:
            if core.check_login(page):
                return page, True
        except Exception:
            push_log("浏览器窗口被关闭或失效, 重新打开...")
            try:
                STATE["ctx"].close()
            except Exception:
                pass
            STATE["ctx"] = STATE["page"] = None
            continue
    return page, False


SNIFF_URLS = [
    "auncel/mms/appeal/queryCanAppealInfoList",
    "mercury/appeal/checkAppeal",
    "saturn/reviews/list",
    "colombo/tuju/appealList",
    "api/phantom/user_verify",
]


def _attach_sniffer(page):
    """用 CDP 抓请求体: 事件参数里已经带 postData, 不需要在回调里调用 Playwright 同步 API"""
    try:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")

        def on_req(ev):
            try:
                if not STATE.get("sniff"):
                    return
                req = ev.get("request") or {}
                url = req.get("url", "")
                if not any(k in url for k in SNIFF_URLS):
                    return
                push_log("[SNIFF] %s %s" % (req.get("method"), url))
                body = req.get("postData") or ""
                if body:
                    push_log("[SNIFF]   body=" + body[:1200])
                hdr = req.get("headers") or {}
                keep = {k: v for k, v in hdr.items()
                        if k.lower() in ("content-type", "anti-content", "mallid",
                                         "x-requested-with", "verifyauthtoken", "referer")}
                if keep:
                    push_log("[SNIFF]   headers=" + json.dumps(keep, ensure_ascii=False)[:400])
            except Exception:
                pass

        cdp.on("Network.requestWillBeSent", on_req)
        STATE["cdp"] = cdp
        push_log("接口记录器已挂载(CDP, 可在界面开关)")
    except Exception as e:
        push_log("记录器挂载失败: " + str(e)[:80])


def j_login(pw):
    cfg = read_ini()
    push_log("正在启动浏览器(首次约 5-15 秒)...")
    page = ensure_page(pw, cfg)
    page.goto(core.BASE + "/login", wait_until="domcontentloaded")
    push_log("登录页已打开, 请在浏览器窗口里扫码; 登录成功后本页会自动保存 PASS_ID")
    return True


def j_login_check(pw):
    if not STATE["ctx"]:
        return {"ok": False, "msg": "浏览器还没打开, 先点[打开登录页]"}
    page = STATE["page"]
    url = ""
    try:
        url = page.url
    except Exception:
        pass
    ck = [c for c in STATE["ctx"].cookies() if c["name"] == "PASS_ID"]
    if not ck:
        return {"ok": False, "msg": "还没拿到 PASS_ID, 请先扫码登录", "url": url}
    v = ck[0]["value"]
    mall = core.probe_mall(page, v)
    if not mall:
        return {"ok": False, "msg": "拿到 cookie 但店铺信息为空, 可能还没登录成功或 cookie 已失效",
                "url": url, "pass_id": v[:12] + "..."}
    STATE["login_ok"] = True
    STATE["mall"] = mall
    if STATE.get("saved_pass") != v:
        patch_ini([
            ("账号", "cookie", "PASS_ID=" + v),
            ("店铺", "name", mall.get("mall_name") or ""),
            ("店铺", "id", str(mall.get("mall_id") or "")),
        ])
        STATE["saved_pass"] = v
        push_log("登录成功: %s (mall_id=%s)" % (mall.get("mall_name"), mall.get("mall_id")))
    try:
        page.goto(core.BASE + "/home", wait_until="domcontentloaded")
    except Exception:
        pass
    return {"ok": True, "pass_id": v, "mall": mall}


def j_appeals(pw):
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    STATE["login_ok"] = True
    items = core.collect_appealable(page)
    if not items:
        try:
            shot = os.path.join(ROOT, "_tmp", "appeals_empty.png")
            page.screenshot(path=shot, full_page=False)
            push_log("已截图当前申诉页: _tmp/appeals_empty.png (对照一下页面是不是也空)")
        except Exception:
            pass
    rows = []
    for it in items:
        rows.append({
            "orderSn": str(it.get("orderSn") or it.get("OrderSn") or ""),
            "goodsSpec": str(it.get("goodsSpec") or it.get("GoodsSpec") or "")[:60],
            "tab": str(it.get("_tab") or ""),
            "raw": it,
        })
    ok_rows = [r for r in rows if r["tab"] == "维权申诉"]
    hidden = len(rows) - len(ok_rows)
    STATE["lists"]["appeals"] = ok_rows
    ht = hist_table(cfg)
    push_log("可申诉列表: 维权申诉 %d 条 (另有 %d 条在极速退款/赔偿/换货队列, 不显示)" % (len(ok_rows), hidden))
    return {"ok": True, "total": len(ok_rows), "hidden": hidden,
            "rows": [dict({k: r[k] for k in ("orderSn", "goodsSpec", "tab")},
                          hist={kd: ht.get("appeal_" + kd, {}).get(r["orderSn"], {})
                                for kd in ("货款申诉", "运费申诉")}) for r in ok_rows]}


def j_appeals_run(pw, payload):
    cfg = read_ini()
    page = ensure_page(pw, cfg)
    # 注意: 不能用 check_login(它会跳转到 /home), 会离开申诉列表页
    if not core.probe_mall(page):
        return {"ok": False, "msg": "未登录或店面信息无效, 请先点「登录商家后台」"}
    page.goto(core.APPEAL_LIST_URL, wait_until="domcontentloaded")
    core.nap(page, 2500)
    kind = payload.get("kind") or cfg["申诉"].get("kind", "货款申诉")
    amt = payload.get("amount", "auto")
    dry = bool(payload.get("dry"))
    cap = _cap(payload, cfg.get("申诉", {}).get("max"), 3)
    if payload.get("delay"):
        for sec in ("申诉", "举报", "账号"):
            cfg.setdefault(sec, {})["delay"] = payload["delay"]
    sec = cfg.get("申诉", {})
    cfg["appeal"] = {
        "kind": kind,
        "amount": amt,
        "delay": payload.get("delay") or sec.get("delay", "2,4"),
        "msg_货款": payload.get("msg_goods") or sec.get("msg_货款", ""),
        "msg_运费": payload.get("msg_freight") or sec.get("msg_运费", ""),
        "pic_mode": payload.get("pic_mode") or sec.get("pic_mode", "auto"),
        "pic_dir": payload.get("pic_dir") if payload.get("pic_dir") is not None else sec.get("pic_dir", "pics"),
        "pic_max": payload.get("pic_max") or sec.get("pic_max", "3"),
        "shot_selector": sec.get("shot_selector", "#pdd-app-skeleton-main-content"),
        "reason_goods": payload.get("reason_goods") or sec.get("reason_goods", "非以上申诉原因"),
        "reason_freight_cascader": sec.get("reason_freight_cascader", "退货运费"),
        "reason_freight_check": sec.get("reason_freight_check", "消费者无理由退货，退货运费不应商家承担"),
    }
    want = set(payload.get("orders") or [])
    ok = fail = 0
    results = []
    stopped = False
    stop_reset()
    for row in STATE["lists"]["appeals"]:
        if want and row["orderSn"] not in want:
            continue
        if cap and (ok + fail) >= cap:
            break
        if stop_wanted():
            stopped = True
            break
        if not dry and hist_done("appeal_" + kind, row["orderSn"], cfg):
            push_log("  %s 之前已提交过%s, 不再重复提交" % (row["orderSn"], kind))
            results.append({"sn": row["orderSn"], "result": "done_before"})
            continue
        r = "error"
        try:
            r = core.appeal_one(page, cfg, row["raw"], None if amt == "auto" else _num(amt), dry)
            if r in ("ok", "dry"):
                ok += 1
            elif r == "fail":
                fail += 1
                push_log("  提交未确认, 计数为失败")
            elif r == "probe":
                fail += 1
                push_log("  该单不在维权申诉队列, 已跳过(明细见上)")
        except Exception as e:
            fail += 1
            r = "error"
            push_log("  失败: " + str(e)[:200])
            try:
                push_log("    当前页: %s | 表格=%d | 弹窗=%d | 标签页=%d" % (
                    page.url[:70],
                    page.locator("[data-testid=beast-core-table-middle-body]").count(),
                    page.locator("[data-testid=beast-core-modal-inner]").count(),
                    len(STATE["ctx"].pages)))
            except Exception:
                pass
        results.append({"sn": row["orderSn"], "result": r if r in ("ok", "dry", "fail", "probe") else "error"})
        hist_mark("appeal_" + kind, row["orderSn"], r, dry, cfg)
        _lo, _hi = core.parse_delay(payload.get("delay") or cfg["申诉"].get("delay", "2,4"))
        time.sleep(core.random.uniform(_lo, _hi))
    push_log("申诉结束: 成功 %d, 失败 %d%s" % (ok, fail, " (中途停止)" if stopped else ""))
    return {"ok": True, "done": ok, "fail": fail, "results": results, "stopped": stopped}


def _cap(payload, cfg_val, default=0):
    """每轮最多处理几条: 界面传的优先, 其次 设置.ini; 0 = 不限; 写错按默认值"""
    v = (payload or {}).get("max")
    if v is None or str(v).strip() == "":
        v = cfg_val
    try:
        return max(0, int(str(v).strip()))
    except Exception:
        return default


def _num(v):
    try:
        return float(v)
    except Exception:
        return None


def j_reviews(pw, payload=None):
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    pages = (payload or {}).get("pages") or cfg.get("举报", {}).get("pages") or 5
    scores = (payload or {}).get("scores")
    if scores is None:
        scores = cfg.get("举报", {}).get("scores", "")
    want = [x.strip() for x in str(scores).split(",") if x.strip()]
    need = int((payload or {}).get("need") or 10)
    days = (payload or {}).get("days") or cfg.get("举报", {}).get("days") or "90"
    rows = core.fetch_reviews(page, pages, want=want, need=need, days=days)
    STATE["lists"]["reviews"] = rows
    ht = hist_table(cfg)
    out = []
    for r in rows:
        ds = r.get("descScore")
        if want:
            try:
                if str(int(ds)) not in want:
                    continue
            except Exception:
                continue
        out.append({
            "orderSn": str(r.get("orderSn") or ""),
            "goodsName": str(r.get("goodsName") or "")[:50],
            "descScore": ds,
            "comment": str(r.get("comment") or "")[:30],
            "replied": bool(str(r.get("reply") or "").strip()),
            "reported": core.is_reported(r),
            "hist": {m: ht.get("eval_" + m, {}).get(str(r.get("orderSn") or ""), {})
                     for m in ("report", "appeal", "reply")},
        })
    push_log("评价过滤: 描述分=%s → %d/%d 条" % (want or "全部", len(out), len(rows)))
    return {"ok": True, "total": len(rows), "rows": out}


def j_reviews_run(pw, payload):
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    cfg["report"] = {
        "type": payload.get("type") or cfg["举报"].get("type", "利用评价要挟"),
        "delay": cfg["举报"].get("delay", "2,4"),
        "msg": payload.get("msg") or cfg["举报"].get("msg", ""),
    }
    dry = bool(payload.get("dry"))
    want = set(payload.get("orders") or [])
    # 先把页面停在评价列表并触发一次查询
    try:
        page.goto(core.EVAL_URL, wait_until="domcontentloaded")
        core.nap(page, 3000)
        b = page.get_by_role("button", name=re.compile("^查询$"))
        if not b.count():
            b = page.get_by_role("button", name=re.compile("查询|搜索"))
        if b.count():
            b.first.click()
        core.nap(page, 3000)
    except Exception:
        pass
    ok = fail = skipped = 0
    for row in STATE["lists"]["reviews"]:
        sn = str(row.get("orderSn") or "")
        if want and sn not in want:
            continue
        if core.is_reported(row):
            skipped += 1
            continue
        # 上一条留下的弹窗先关掉
        try:
            m = page.locator("[data-testid=beast-core-modal-inner]")
            if m.count() and m.first.is_visible():
                _close_modal(page, m.first)
                push_log("  关闭残留弹窗")
        except Exception:
            pass
        try:
            r = core.report_one(page, cfg, row, dry)
            if r == "limit":
                push_log("举报次数达上限, 停止")
                break
            ok += 1 if r in ("ok", "dry") else 0
        except Exception as e:
            fail += 1
            push_log("  失败: " + str(e)[:160])
    push_log("举报结束: 成功 %d, 失败 %d, 跳过 %d" % (ok, fail, skipped))
    return {"ok": True, "done": ok, "fail": fail, "skip": skipped}


def _close_modal(page, modal):
    """尽量把举报/回复弹窗关掉, 免得挡住下一条"""
    for act in ("icon", "cancel", "esc"):
        try:
            if act == "icon":
                c = modal.locator("[data-testid=beast-core-modal-icon-close]")
                if c.count():
                    c.first.click(timeout=3000)
            elif act == "cancel":
                b = modal.get_by_role("button", name=re.compile("取消|关闭"))
                if b.count():
                    b.first.click(timeout=3000)
            else:
                page.keyboard.press("Escape")
            core.nap(page, 600)
            if not (modal.count() and modal.first.is_visible()):
                return True
        except Exception:
            pass
    return False


def eval_action(page, row, o, dry):
    """通用：行内按钮 -> 弹窗 -> (单选) -> (话术) -> 确定"""
    order_sn = str(row.get("orderSn") or "")
    mode = o.get("mode")
    if mode == "report" and core.is_reported(row):
        return "skip"
    if mode == "reply" and str(row.get("reply") or "").strip():
        return "skip"
    if mode in ("report", "appeal"):
        # 界面已经拦过一次; 这里再挡一道, 举报/申诉只对 1~2 星, 防止误举报好评
        try:
            low = int(row.get("descScore")) <= 2
        except Exception:
            low = False
        if not low:
            push_log("  订单 %s 不是 1~2 星差评, 不%s, 跳过" % (order_sn, "举报" if mode == "report" else "申诉"))
            return "skip"

    head = str(row.get("goodsName") or "")[:12]
    if not order_sn:
        # 以前会按商品名找, 同一商品有多条评价时会点错; 没订单号就不做
        push_log("  这条评价没有订单号(%s), 无法确定是哪一行, 跳过" % head)
        return "skip"
    target = None
    for attempt in range(2):
        target = core.find_row_paging(page, [order_sn], o["action"], o.get("pages") or 10)
        if target is not None:
            break
        core.nap(page, 1500)
    if target is None:
        push_log("  页面上没找到订单 %s 唯一的一行(含「%s」), 跳过" % (order_sn, o["action"]))
        return "skip"
    links = core._action_links(target, o["action"])
    core.nap(page, 400, 0.8)
    links.first.click()

    modal = page.locator("[data-testid=beast-core-modal-inner]").filter(has_text=o["dialog"])
    try:
        modal.first.wait_for(state="visible", timeout=12000)
    except Exception:
        push_log("  弹窗没出现(标题关键字: %s)" % o["dialog"])
        return "skip"
    modal = modal.first

    try:
        # 举报类型
        if o.get("radio"):
            radios = modal.locator("[data-testid=beast-core-radio]")
            opts = []
            try:
                opts = [t.strip() for t in radios.all_inner_texts() if t.strip()]
                push_log("  类型选项: %s" % opts[:6])
            except Exception:
                pass
            picked = False
            try:
                core.nap(page, 300, 0.7)
                # 原版: 从可选类型里随机挑一个 (Random.Shared.Next)
                if o.get("random_type") and opts:
                    pick = core.random.choice(opts)
                    radios.filter(has_text=pick).first.click(timeout=5000)
                    push_log("  ok 类型(随机): " + pick)
                    picked = True
                elif opts and any(o["radio"] in x for x in opts):
                    radios.filter(has_text=o["radio"]).first.click(timeout=5000)
                    picked = True
                elif radios.count():
                    radios.first.click(timeout=5000)
                    picked = True
            except Exception as e:
                push_log("  选类型失败: " + str(e)[:60])
            push_log("  ok 类型" if picked else "  ! 没选中类型")

        # 详细描述
        if o.get("text"):
            ta = modal.locator("[data-testid=beast-core-textArea-htmlInput]")
            if ta.count():
                ta.first.fill(o["text"], timeout=8000)
                push_log("  ok 描述已填(%d 字)" % len(o["text"]))

        if dry:
            okclosed = _close_modal(page, modal)
            push_log("  [演练] 弹窗已打开并填好, 未提交%s" % ("" if okclosed else " (弹窗没关掉)"))
            return "dry"

        # 提交
        core.nap(page, 500, 0.8)
        okbtn = modal.locator("[data-testid=beast-core-modal-ok-button]")
        if okbtn.count():
            okbtn.last.click(timeout=8000)
        else:
            modal.get_by_role("button", name=re.compile("提交|确定")).last.click(timeout=8000)
        core.nap(page, 2000)
        if page.get_by_text("举报次数超过上限").count():
            push_log("  举报次数已达上限")
            _close_modal(page, modal)
            return "limit"
        left = modal.count() and modal.first.is_visible()
        if left:
            push_log("  提交后弹窗仍在, 记失败")
            _close_modal(page, modal)
            return "fail"
        push_log("  ok 已提交")
        return "ok"
    except Exception as e:
        push_log("  操作异常: " + str(e)[:80])
        _close_modal(page, modal)
        try:
            page.screenshot(path=os.path.join(ROOT, "_tmp", "fail_%s.png" % order_sn))
            push_log("  截图: _tmp/fail_%s.png" % order_sn)
        except Exception:
            pass
        return "fail"


def j_eval_run(pw, payload):
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    mode = payload.get("mode") or "report"
    names = {"report": "自动差评举报", "reply": "评论自动回复", "appeal": "负向申诉"}
    o = {
        "mode": mode,
        "action": payload.get("action") or "举报",
        "dialog": payload.get("dialog") or "举报该评价",
        "radio": payload.get("radio") or "",
        "text": payload.get("text") or "",
        "random_type": payload.get("random_type")
                        if payload.get("random_type") is not None
                        else str(cfg.get("举报", {}).get("random_type", "0")).strip() in ("1", "true", "yes"),
        "pages": int((payload or {}).get("pages") or cfg.get("举报", {}).get("pages") or 10),
    }
    delay = payload.get("delay") or "2,4"
    dry = bool(payload.get("dry"))
    want = set(payload.get("orders") or [])
    push_log("%s 开始, 目标 %d 条" % (names.get(mode, mode), len(want) or len(STATE["lists"]["reviews"])))
    # 必须先把页面筛成和列表一致(否则目标差评根本不在当前页)
    scores = (payload or {}).get("scores")
    if scores is None:
        scores = cfg.get("举报", {}).get("scores", "")
    want_scores = [x.strip() for x in str(scores).split(",") if x.strip()]
    days = (payload or {}).get("days") or cfg.get("举报", {}).get("days", "90")
    try:
        if want_scores or days:
            core.apply_review_filters(page, want_scores, days)
        else:
            page.goto(core.EVAL_URL, wait_until="domcontentloaded")
            core.nap(page, 2000)
        b = page.get_by_role("button", name=re.compile("^查询$"))
        if not b.count():
            b = page.get_by_role("button", name=re.compile("查询|搜索"))
        if b.count():
            b.first.click()
        core.nap(page, 3000)
    except Exception:
        pass
    rsec = cfg.get("举报", {})
    cap_key, cap_def = {"report": ("max", 3), "appeal": ("negative_max", 3), "reply": ("reply_max", 10)}.get(mode, ("max", 3))
    cap = _cap(payload, rsec.get(cap_key), cap_def)
    if cap:
        push_log("本轮最多处理 %d 条" % cap)
    ok = fail = skip = 0
    results = []
    stopped = False
    stop_reset()
    for row in STATE["lists"]["reviews"]:
        sn = str(row.get("orderSn") or "")
        if want and sn not in want:
            continue
        if cap and (ok + fail) >= cap:
            push_log("已到本轮上限 %d 条, 剩下的下次再跑" % cap)
            break
        if stop_wanted():
            stopped = True
            break
        if not dry and hist_done("eval_" + mode, sn, cfg):
            push_log("  %s 之前已%s过, 不再重复提交" % (sn, names.get(mode, mode)))
            results.append({"sn": sn, "result": "done_before"})
            continue
        try:
            r = eval_action(page, row, o, dry)
            results.append({"sn": sn, "result": r if r in ("ok", "dry", "limit") else "skip"})
            hist_mark("eval_" + mode, sn, r, dry, cfg)
            if r == "limit":
                push_log("次数达上限, 停止")
                break
            push_log("  %s -> %s (reply=%r reported=%r)" % (sn, r, row.get("reply"), row.get("reportResult")))
            if r in ("ok", "dry"):
                ok += 1
            else:
                skip += 1
        except Exception as e:
            fail += 1
            results.append({"sn": sn, "result": "error", "msg": str(e)[:120]})
            push_log("  失败 %s: %s" % (sn, str(e)[:120]))
        lo, hi = core.parse_delay(delay)
        time.sleep(core.random.uniform(lo, hi))
    push_log("%s 结束: 成功 %d, 失败 %d, 跳过 %d%s" % (names.get(mode, mode), ok, fail, skip, " (中途停止)" if stopped else ""))
    return {"ok": True, "done": ok, "fail": fail, "skip": skip, "results": results, "stopped": stopped}


def refresh_shop(quiet=False):
    """用 ini 里的 PASS_ID 查一次店铺信息, 写回 ini"""
    cfg = read_ini()
    ck = cfg.get("账号", {}).get("cookie", "")
    pid = ""
    for part in ck.split(";"):
        if "PASS_ID=" in part:
            pid = part.split("PASS_ID=", 1)[1].strip()
    if not pid:
        return {"ok": False, "msg": "设置.ini 里没有 PASS_ID"}
    mall = core.probe_mall_http(pid)
    if not mall:
        return {"ok": False, "msg": "cookie 可能已失效, 请重新登录"}
    patch_ini([("店铺", "name", mall.get("mall_name") or ""),
               ("店铺", "id", str(mall.get("mall_id") or ""))])
    if not quiet:
        push_log("店铺: %s (mall_id=%s)" % (mall["mall_name"], mall["mall_id"]))
    return {"ok": True, "mall": mall}


def j_prepare(pw, payload):
    """① 只定位到订单行, 不动任何按钮; 用户在可见窗口里自己点「发起申诉」"""
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    sn = str(payload.get("orderSn") or "")
    if not sn:
        return {"ok": False, "msg": "缺少订单号"}
    try:
        page.goto(core.APPEAL_LIST_URL, wait_until="domcontentloaded")
        core.nap(page, 2500)
        tab = core.goto_order_row(page, sn, payload.get("tab"))
        if not tab:
            return {"ok": False, "msg": "4 个子页签里没找到该订单"}
        acts = core.row_actions(page, sn)
        push_log("已定位 %s (子页签:%s) 行内动作:%s" % (sn, tab, acts))
        push_log("请在浏览器窗口里点「发起申诉」或「维权申诉」, 表单出现后回控制台点第②步")
        return {"ok": True, "tab": tab, "actions": acts}
    except Exception as e:
        return {"ok": False, "msg": str(e)[:160]}


def j_finish(pw, payload):
    """② 表单已由人工打开, 自动填单(+提交)"""
    cfg = read_ini()
    page = ensure_page(pw, cfg)
    sn = str(payload.get("orderSn") or "")
    item = {"orderSn": sn, "goodsSpec": payload.get("goodsSpec") or ""}
    kind = payload.get("kind") or cfg.get("申诉", {}).get("kind", "货款申诉")
    sec = cfg.get("申诉", {})
    cfg["appeal"] = {
        "kind": kind,
        "amount": payload.get("amount") or sec.get("amount", "auto"),
        "delay": payload.get("delay") or sec.get("delay", "2,4"),
        "msg_货款": sec.get("msg_货款", ""),
        "msg_运费": sec.get("msg_运费", ""),
        "msg_x": sec.get("msg_货款", ""),
        "pic_mode": payload.get("pic_mode") or sec.get("pic_mode", "auto"),
        "pic_dir": sec.get("pic_dir", "pics"),
        "pic_max": sec.get("pic_max", "3"),
        "shot_selector": sec.get("shot_selector", "#pdd-app-skeleton-main-content"),
        "reason_goods": payload.get("reason_goods") or sec.get("reason_goods", "非以上申诉原因"),
        "_check_list": {},
    }
    if not payload.get("dry") and hist_done("appeal_" + kind, sn, cfg):
        return {"ok": False, "msg": "订单 %s 之前已提交过%s(见处理记录), 这次不再提交" % (sn, kind)}
    # 企图: 如果弹窗里能点售后详情拿额度就算了, 直接按策略填
    try:
        r = core.appeal_fill_submit(page, cfg, item, None if str(cfg["appeal"]["amount"]) == "auto" else _num(cfg["appeal"]["amount"]),
                                    bool(payload.get("dry")), sn, item["goodsSpec"], kind)
    except Exception as e:
        return {"ok": False, "msg": str(e)[:200]}
    hist_mark("appeal_" + kind, sn, r, bool(payload.get("dry")), cfg)
    return {"ok": True, "result": r}


def list_profiles():
    out = []
    try:
        for d in sorted(os.listdir(ROOT)):
            p = os.path.join(ROOT, d)
            if os.path.isdir(p) and d.startswith("userdata"):
                out.append(d)
    except Exception:
        pass
    return out


def _profile_store():
    path = os.path.join(ROOT, "_tmp", "profiles.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), path
    except Exception:
        return {}, path


def j_switch_profile(pw, payload):
    name = str(payload.get("profile") or "").strip()
    if not re.match(r"^userdata[A-Za-z0-9_\-]*$", name):
        return {"ok": False, "msg": "档位名必须以 userdata 开头, 只能含字母数字下划线, 如 userdata_2"}
    path = os.path.join(ROOT, name)
    os.makedirs(path, exist_ok=True)
    try:
        if STATE["ctx"]:
            STATE["ctx"].close()
    except Exception:
        pass
    STATE["ctx"] = STATE["page"] = None
    STATE["profile"] = None

    cfg = read_ini()
    cur = cfg.get("账号", {}).get("profile", "userdata")
    store, path = _profile_store()
    store[cur] = {
        "cookie": cfg.get("账号", {}).get("cookie", ""),
        "name": cfg.get("店铺", {}).get("name", ""),
        "id": cfg.get("店铺", {}).get("id", ""),
    }
    tgt = store.get(name, {})
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(store, fh, ensure_ascii=False, indent=1)
    except Exception:
        pass
    patch_ini([("账号", "profile", name),
               ("账号", "cookie", tgt.get("cookie", "")),
               ("店铺", "name", tgt.get("name", "")),
               ("店铺", "id", tgt.get("id", ""))])
    push_log("已切换到档位: " + name + ", 正在确认登录态...")
    # 用该档的浏览器登录态直接探一次(ini 里的 cookie 可能已被清掉)
    mall, ck = None, ""
    try:
        page = ensure_page(pw, read_ini())
        page.goto(core.BASE + "/home", wait_until="domcontentloaded", timeout=25000)
        cks = [c for c in STATE["ctx"].cookies() if c["name"] == "PASS_ID"]
        if cks:
            ck = cks[0]["value"]
        mall = core.probe_mall(page, ck or None)
    except Exception as e:
        push_log("  登录态探测失败: " + str(e)[:80])
    if mall and ck:
        patch_ini([("账号", "cookie", "PASS_ID=" + ck),
                   ("店铺", "name", mall.get("mall_name") or ""),
                   ("店铺", "id", str(mall.get("mall_id") or ""))])
        STATE["login_ok"] = True
        push_log("档位 %s 已就绪: %s (mall_id=%s)" % (name, mall.get("mall_name"), mall.get("mall_id")))
        return {"ok": True, "profile": name, "logged_in": True, "mall": mall,
                "profiles": list_profiles()}
    push_log("档位 %s 还没登录, 请点「登录商家后台」扫码" % name)
    return {"ok": True, "profile": name, "logged_in": False, "profiles": list_profiles()}


def j_complaints(pw, payload):
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    STATE["login_ok"] = True
    rows = core.collect_complaints(page, (payload or {}).get("pages") or 3)
    STATE["lists"]["complaints"] = rows
    ht = hist_table(cfg)
    out = []
    for r in rows:
        g = r.get("mmsGoodsInfoVO") or {}
        out.append({
            "ticketSn": str(r.get("ticketSn") or ""),
            "orderSn": str(r.get("orderSn") or ""),
            "goodsName": str(g.get("goodsName") or "")[:40],
            "status": r.get("appealStatus"),
            "hist": ht.get("complaint", {}).get(str(r.get("ticketSn") or ""), {}),
        })
    return {"ok": True, "total": len(out), "rows": out}


def j_complaints_run(pw, payload):
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    sec = cfg.get("申诉", {})
    cfg["appeal"] = {
        "delay": payload.get("delay") or sec.get("delay", "2,4"),
        "pic_mode": payload.get("pic_mode") or sec.get("pic_mode", "auto"),
        "shot_selector": sec.get("shot_selector", "#pdd-app-skeleton-main-content"),
        "complain_reason": payload.get("reason") or sec.get("complain_reason", ""),
        "msg_complain": payload.get("text") or sec.get("msg_complain", ""),
        "amount": "none",
        "kind": "负向体验申诉",
        "msg_货款": "", "msg_运费": "",
    }
    try:
        page.goto(core.COMPLAIN_URL, wait_until="domcontentloaded")
        core.nap(page, 2500)
        b = page.locator("[data-testid=beast-core-button]").get_by_text("查询")
        if b.count():
            b.first.click()
            core.nap(page, 2000)
    except Exception:
        pass
    dry = bool(payload.get("dry"))
    want = [str(x) for x in (payload.get("tickets") or [])]
    rows_by_sn = {str(r.get("ticketSn") or ""): r for r in STATE["lists"]["complaints"]}
    order = want or list(rows_by_sn.keys())
    cap = _cap(payload, sec.get("complain_max"), 3)
    if cap and len(order) > cap:
        push_log("本轮最多处理 %d 条, 其余 %d 条下次再跑" % (cap, len(order) - cap))
        order = order[:cap]
    push_log("本次目标 %d 条: %s" % (len(order), ", ".join(order)))

    def _back_to_list():
        try:
            if "customer_complain_appeal" not in page.url:
                page.goto(core.COMPLAIN_URL, wait_until="domcontentloaded")
                core.nap(page, 2500)
                b = page.locator("[data-testid=beast-core-button]").get_by_text("查询")
                if b.count():
                    b.first.click()
                    core.nap(page, 2000)
                push_log("  已回到客诉列表页")
        except Exception:
            pass

    ok = fail = skip = 0
    results = []
    stopped = False
    stop_reset()
    for idx, sn in enumerate(order, 1):
        if stop_wanted():
            stopped = True
            break
        row = rows_by_sn.get(sn)
        if not row:
            # 列表里没有(可能已处理/被过滤), 用最小信息继续尝试
            row = {"ticketSn": sn, "orderSn": ""}
        if not dry and hist_done("complaint", sn, cfg):
            push_log("  [%d/%d] %s 之前已提交过, 不再重复提交" % (idx, len(order), sn))
            results.append({"sn": sn, "result": "done_before", "msg": ""})
            continue
        push_log("  [%d/%d] %s 开始" % (idx, len(order), sn))
        _back_to_list()
        try:
            r = core.complaint_appeal_one(page, row, cfg, dry)
        except Exception as e:
            r, msg = "error", str(e)[:120]
        else:
            msg = ""
        if r in ("ok", "dry"):
            ok += 1
        elif r == "skip":
            skip += 1
        else:
            fail += 1
        push_log("  [%d/%d] %s -> %s%s" % (idx, len(order), sn, r, (" " + msg) if msg else ""))
        results.append({"sn": sn, "result": r, "msg": msg})
        hist_mark("complaint", sn, r, dry, cfg)
        _back_to_list()
        _lo, _hi = core.parse_delay(payload.get("delay") or sec.get("delay", "2,4"))
        time.sleep(core.random.uniform(_lo, _hi))

    push_log("负向体验申诉结束: 成功 %d, 失败 %d, 跳过 %d (目标 %d 条)%s" % (ok, fail, skip, len(order), " (中途停止)" if stopped else ""))
    return {"ok": True, "done": ok, "fail": fail, "skip": skip, "results": results, "stopped": stopped}


def j_open(pw, payload):
    url = str(payload.get("url") or "")
    if not url.startswith(core.BASE + "/"):
        return {"ok": False, "msg": "只允许打开商家后台页面"}
    cfg = read_ini()
    page = ensure_page(pw, cfg)
    page.goto(url, wait_until="domcontentloaded")
    push_log("已打开 " + url)
    return {"ok": True}


# ---------------- HTTP
def _page():
    try:
        with open(os.path.join(HERE, "ui.html"), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return "<h1>ui.html missing</h1>"


PAGE = _page()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass

    def _trusted(self):
        """只接受本机控制台自己的请求: Host 必须是本机; 带 Origin 的(浏览器跨站请求)必须是本机页面.
        防止你浏览器里开着的其它网站偷偷调接口触发真跑, 或用 DNS 重绑定读到 cookie."""
        port = self.server.server_address[1]
        ok_hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in ok_hosts:
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in {"http://" + h for h in ok_hosts}:
            return False
        return True

    def do_GET(self):
        if not self._trusted():
            return self._send(403, {"ok": False, "msg": "forbidden"})
        if self.path.startswith("/api/log"):
            q = self.path.split("after=")
            after = int(q[1].split("&")[0]) if len(q) > 1 and q[1].split("&")[0].isdigit() else 0
            with LOG_LOCK:
                items = [x for x in LOG if x["i"] > after][-400:]
                nxt = LOG[-1]["i"] if LOG else 0
            return self._send(200, {"items": items, "next": nxt})
        if self.path.startswith("/api/state"):
            cfg = read_ini()
            ck = cfg.get("账号", {}).get("cookie", "")
            return self._send(200, {
                "logged_in": bool(ck) or bool(STATE.get("login_ok")),
                "browser_open": STATE["page"] is not None,
                "profiles": list_profiles(),
                "last_error": STATE.get("last_error", ""),
                "sniff": bool(STATE.get("sniff")),
                "profile": cfg.get("账号", {}).get("profile", "userdata"),
                "cookie_set": bool(ck),
                "mall": {"name": cfg.get("店铺", {}).get("name", ""),
                         "id": cfg.get("店铺", {}).get("id", "")},
                "settings": _public_settings(cfg),
                "version": VER,
            })
        return self._send(200, PAGE, "text/html; charset=utf-8")

    def do_POST(self):
        if not self._trusted():
            return self._send(403, {"ok": False, "msg": "forbidden"})
        if "application/json" not in (self.headers.get("Content-Type") or "").lower():
            return self._send(415, {"ok": False, "msg": "need json"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            payload = {}
        p = self.path

        if p == "/api/login":
            fire(j_login)
            return self._send(200, {"ok": True, "accepted": True})
        if p == "/api/sniff":
            STATE["sniff"] = bool(payload.get("on"))
            push_log("接口记录器: " + ("开" if STATE["sniff"] else "关"))
            return self._send(200, {"ok": True, "on": STATE["sniff"]})
        if p == "/api/stop":
            STATE["stop"] = True
            push_log("界面请求停止: 当前这条做完后停下")
            return self._send(200, {"ok": True})
        if p == "/api/login/check":
            return self._send(200, reply(j_login_check))
        if p == "/api/save":
            upd = []
            if payload.get("kind"):
                upd.append(("申诉", "kind", payload["kind"]))
            if payload.get("amount") is not None:
                upd.append(("申诉", "amount", payload["amount"]))
            if payload.get("msg_goods") is not None:
                upd.append(("申诉", "msg_货款", payload["msg_goods"]))
            if payload.get("msg_freight") is not None:
                upd.append(("申诉", "msg_运费", payload["msg_freight"]))
            if payload.get("c_reason") is not None:
                upd.append(("申诉", "complain_reason", payload["c_reason"]))
            if payload.get("c_text") is not None:
                upd.append(("申诉", "msg_complain", payload["c_text"]))
            if payload.get("n_reason"):
                upd.append(("举报", "negative_reason", payload["n_reason"]))
            if payload.get("n_text") is not None:
                upd.append(("举报", "negative_text", payload["n_text"]))
            if payload.get("reason_goods"):
                upd.append(("申诉", "reason_goods", payload["reason_goods"]))
            if payload.get("pic_mode"):
                upd.append(("申诉", "pic_mode", payload["pic_mode"]))
            if payload.get("pic_dir") is not None:
                upd.append(("申诉", "pic_dir", payload["pic_dir"]))
            if payload.get("pic_max"):
                upd.append(("申诉", "pic_max", payload["pic_max"]))
            if payload.get("rtype"):
                upd.append(("举报", "type", payload["rtype"]))
            if payload.get("rmsg") is not None:
                upd.append(("举报", "msg", payload["rmsg"]))
            if payload.get("max") is not None:
                upd.append(("申诉", "max", payload["max"]))
            for k, sec_, key in (("r_max", "举报", "max"), ("n_max", "举报", "negative_max"),
                                 ("reply_max", "举报", "reply_max"), ("c_max", "申诉", "complain_max")):
                if payload.get(k) is not None:
                    upd.append((sec_, key, payload[k]))
            if payload.get("c_pages"):
                upd.append(("申诉", "complain_pages", payload["c_pages"]))
            if payload.get("scores") is not None:
                upd.append(("举报", "scores", payload["scores"]))
            if payload.get("days") is not None:
                upd.append(("举报", "days", payload["days"]))
            if payload.get("pages"):
                upd.append(("举报", "pages", payload["pages"]))
            if payload.get("reply_text") is not None:
                upd.append(("举报", "reply_msg", payload["reply_text"]))
            if payload.get("delay"):
                for sec in ("账号", "申诉", "举报"):
                    upd.append((sec, "delay", payload["delay"]))
            patch_ini(upd)
            push_log("设置已保存(" + str(len(upd)) + " 项)")
            return self._send(200, {"ok": True})
        if p == "/api/appeals/list":
            return self._send(200, reply(j_appeals))
        if p == "/api/appeals/run":
            return self._send(200, reply(lambda pw: j_appeals_run(pw, payload)))
        if p == "/api/reviews/list":
            return self._send(200, reply(lambda pw: j_reviews(pw, payload)))
        if p == "/api/reviews/run":
            return self._send(200, reply(lambda pw: j_reviews_run(pw, payload)))
        if p == "/api/eval/run":
            return self._send(200, reply(lambda pw: j_eval_run(pw, payload)))
        if p == "/api/shop/refresh":
            return self._send(200, refresh_shop())
        if p == "/api/profile/switch":
            return self._send(200, reply(lambda pw: j_switch_profile(pw, payload)))
        if p == "/api/complaints/list":
            return self._send(200, reply(lambda pw: j_complaints(pw, payload)))
        if p == "/api/complaints/run":
            return self._send(200, reply(lambda pw: j_complaints_run(pw, payload)))
        if p == "/api/appeals/prepare":
            return self._send(200, reply(lambda pw: j_prepare(pw, payload)))
        if p == "/api/appeals/finish":
            return self._send(200, reply(lambda pw: j_finish(pw, payload)))
        if p == "/api/open":
            return self._send(200, reply(lambda pw: j_open(pw, payload)))
        return self._send(404, {"ok": False, "msg": "no route"})


def _public_settings(cfg):
    """给界面的设置: 不带登录 cookie"""
    out = {sec: dict(kv) for sec, kv in cfg.items()}
    if "cookie" in out.get("账号", {}):
        out["账号"]["cookie"] = "(已设置)" if out["账号"]["cookie"] else ""
    return out


def free_port(start=8765):
    for p in range(start, start + 40):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
    return start


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()
    try:
        migrate_local_secrets()
    except Exception as e:
        print("挪登录信息失败: " + str(e)[:120])
    try:
        clean_old_shots()
    except Exception as e:
        print("清理旧截图失败: " + str(e)[:120])
    threading.Thread(target=worker, daemon=True).start()
    port = args.port or free_port()
    url = "http://127.0.0.1:%d/" % port
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    srv.daemon_threads = True
    try:
        with open(os.path.join(ROOT, "_tmp", "port.txt"), "w") as fh:
            fh.write(str(port))
        with open(os.path.join(ROOT, "_tmp", "srv.pid"), "w") as fh:
            fh.write(str(os.getpid()))
    except Exception:
        pass
    push_log("控制台已启动: " + url)
    threading.Thread(target=lambda: refresh_shop(quiet=True), daemon=True).start()
    print("=" * 52)
    print(" 飞鸟复刻 控制台:  " + url)
    print(" 关闭本窗口即退出")
    print("=" * 52)
    if os.environ.get("FLY_NO_BROWSER") != "1":   # 启动器自己会开窗口, 别再多开一个
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        JOBS.put(None)


if __name__ == "__main__":
    main()
