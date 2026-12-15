# -*- coding: utf-8 -*-
"""图形界面(本地网页): 浏览器里选订单/选差评, 点按钮执行."""
import json, os, queue, re, socket, subprocess, sys, threading, time, traceback, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
os.environ["TEMP"] = os.path.join(ROOT, "_tmp")
os.environ["TMP"] = os.environ["TEMP"]
os.environ["TMPDIR"] = os.environ["TEMP"]
os.makedirs(os.environ["TEMP"], exist_ok=True)

import pdd_ops as core
import ai_msg
import ai_pick  # noqa: E402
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
            STATE["busy"] = True
            try:
                STATE["last_error"] = ""
                box["r"] = fn(pw)
            except Exception as e:
                box["e"] = str(e)[:400]
                STATE["last_error"] = str(e)[:220]
                push_log("ERROR: " + traceback.format_exc(limit=3).replace(chr(10), " | ")[:600])
            finally:
                STATE["busy"] = False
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


def _pick_text(picks):
    """选过的选项 -> 一行: 申诉原因=退货运费(AI: 买家无理由退货)"""
    out = []
    for x in picks or []:
        t = "%s=%s" % (x.get("field") or "", str(x.get("text") or "")[:30])
        if x.get("why") and x.get("why") != "设置":
            t += "(%s)" % str(x["why"])[:40]
        out.append(t)
    return "；".join(out)[:300]


def hist_mark(kind, sn, result, dry, cfg=None, msg_src=None, msg=None, pick_src=None, picks=None):
    """演练成功记 dry, 真提交成功记 ok; 其余结果不记.
    申诉另记这次用的话术来源(AI/模板)和话术原文, 回查后按来源比较通过率"""
    if not sn or result not in ("ok", "dry"):
        return
    field = "dry" if dry else "ok"
    with HIST_LOCK:
        d = _hist_load()
        rec = d.setdefault(_hist_shop(cfg), {}).setdefault(kind, {}).setdefault(sn, {})
        rec[field] = time.strftime("%m-%d %H:%M")
        if msg_src:
            rec["src_" + field] = msg_src
            rec["msg_" + field] = str(msg or "")[:600]
        if pick_src:
            rec["psrc_" + field] = pick_src
            rec["pick_" + field] = _pick_text(picks)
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
    with SHOPS_LOCK:
        data = shops_sync_current()
        cur = _find(data, data.get("current", ""))
        if cur and cur.get("mall_id") and str(mall.get("mall_id")) != cur["mall_id"]:
            # 扫码扫成了另一家店: 不存, 免得这家店的记录被别的店顶掉
            msg = "扫码登录的是「%s」, 这个位置是「%s」的。要加这家店请点店铺旁边的 ＋" % (
                mall.get("mall_name") or mall.get("mall_id"), cur.get("name") or cur["mall_id"])
            push_log(msg)
            return {"ok": False, "wrong_shop": True, "msg": msg, "url": url}
        if cur:
            _note_login(cur, "ok", mall, v)
            _shops_save(data)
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
            "types": core.appeal_types(it),
            "raw": it,
        })
    # 不知道页签的(只在首屏出现过)也留着: 申诉时会在 4 个页签里再找一遍, 不是维权申诉会跳过
    ok_rows = [r for r in rows if r["tab"] in ("维权申诉", "")]
    hidden = len(rows) - len(ok_rows)
    STATE["lists"]["appeals"] = ok_rows
    ht = hist_table(cfg)
    cnt = {"货款": 0, "运费": 0, "未知": 0}
    for r in ok_rows:
        for t in (r["types"] or ["未知"]):
            cnt[t] += 1
    want = core.APPEAL_TOTALS.get("维权申诉")
    push_log("可申诉列表: 维权申诉 %d 条 (货款 %d, 运费 %d, 没认出类型 %d; 另有 %d 条在极速退款/赔偿/换货队列, 不显示)%s" % (
        len(ok_rows), cnt["货款"], cnt["运费"], cnt["未知"], hidden,
        ("; 页面说维权申诉共 %d 条" % want) if want else ""))
    return {"ok": True, "total": len(ok_rows), "hidden": hidden, "counts": cnt, "page_total": want or 0,
            "rows": [dict({k: r[k] for k in ("orderSn", "goodsSpec", "tab", "types")},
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
        "_ai": ai_cfg(cfg),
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
    human = ""
    _verify_wait(cfg)
    stop_reset()
    for row in STATE["lists"]["appeals"]:
        if want and row["orderSn"] not in want:
            continue
        if cap and (ok + fail) >= cap:
            break
        if stop_wanted():
            stopped = True
            break
        if row.get("types") and kind[:2] not in row["types"]:
            push_log("  %s 是%s申诉, 不是%s, 跳过" % (row["orderSn"], "+".join(row["types"]), kind))
            results.append({"sn": row["orderSn"], "result": "skip"})
            continue
        if not dry and hist_done("appeal_" + kind, row["orderSn"], cfg):
            push_log("  %s 之前已提交过%s, 不再重复提交" % (row["orderSn"], kind))
            results.append({"sn": row["orderSn"], "result": "done_before"})
            continue
        r = "error"
        cfg["appeal"]["_msg_src"] = cfg["appeal"]["_msg_text"] = None
        cfg["appeal"]["_picks"], cfg["appeal"]["_pick_src"] = [], None
        try:
            try:
                r = core.appeal_one(page, cfg, row["raw"], None if amt == "auto" else _num(amt), dry)
            except core.HumanCheck as e:
                human = _human_pending("appeal_" + kind, row["orderSn"], e, results)
                break
            if r in ("ok", "dry"):
                ok += 1
            elif r == "fail":
                fail += 1
                push_log("  提交未确认, 计数为失败")
            elif r == "probe":
                fail += 1
                push_log("  该单不在维权申诉队列, 已跳过(明细见上)")
            elif r == "manual":
                fail += 1
                push_log("  这一单需人工处理(原因见上), 演练没算通过")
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
        src, msg = cfg["appeal"].get("_msg_src"), cfg["appeal"].get("_msg_text")
        psrc, picks = cfg["appeal"].get("_pick_src"), cfg["appeal"].get("_picks") or []
        results.append({"sn": row["orderSn"], "result": r if r in ("ok", "dry", "fail", "probe", "manual") else "error",
                        "src": src, "msg": msg, "psrc": psrc, "picks": picks})
        hist_mark("appeal_" + kind, row["orderSn"], r, dry, cfg, src, msg, psrc, picks)
        _lo, _hi = core.parse_delay(payload.get("delay") or cfg["申诉"].get("delay", "2,4"))
        time.sleep(core.random.uniform(_lo, _hi))
    push_log("申诉结束: 成功 %d, 失败 %d%s" % (ok, fail, _human_tail(human, stopped)))
    return {"ok": True, "done": ok, "fail": fail, "results": results, "stopped": stopped, "human": human}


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
    core.nap(page, 800, 0.3)
    core.wait_human(page, order_sn, "打开弹窗时")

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
        checked = core.wait_human(page, order_sn, "提交后")
        if page.get_by_text("举报次数超过上限").count():
            push_log("  举报次数已达上限")
            _close_modal(page, modal)
            return "limit"
        left = modal.count() and modal.first.is_visible()
        if left and checked:
            raise core.HumanCheck("验证做完了, 但弹窗还在, 没看到提交成功. 页面留着没关, 请看一眼")
        if left:
            push_log("  提交后弹窗仍在, 记失败")
            _close_modal(page, modal)
            return "fail"
        push_log("  ok 已提交")
        return "ok"
    except core.HumanCheck:
        raise          # 验证没做完: 弹窗和页面都留着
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
    human = ""
    _verify_wait(cfg)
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
        except core.HumanCheck as e:
            human = _human_pending("eval_" + mode, sn, e, results)
            break
        try:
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
    push_log("%s 结束: 成功 %d, 失败 %d, 跳过 %d%s" % (names.get(mode, mode), ok, fail, skip, _human_tail(human, stopped)))
    return {"ok": True, "done": ok, "fail": fail, "skip": skip, "results": results, "stopped": stopped, "human": human}


def refresh_shop(quiet=False):
    """不开浏览器, 用当前店上次登录的 PASS_ID 问一下平台, 写回店名; 失效就标出来"""
    cfg = read_ini()
    pid = _pass_of(cfg.get("账号", {}).get("cookie", ""))
    if not pid:
        return {"ok": False, "msg": "这家店还没登录"}
    st, mall = core.probe_login(pid)
    with SHOPS_LOCK:
        data = shops_sync_current()
        cur = _find(data, data.get("current", ""))
        if cur and st != "unknown":
            if st == "ok" and cur.get("mall_id") and str(mall.get("mall_id")) != cur["mall_id"]:
                st, mall = "dead", None
            _note_login(cur, st, mall)
            _shops_save(data)
    if st == "unknown":
        return {"ok": False, "msg": "连不上拼多多, 稍后再试"}
    if st != "ok":
        STATE["login_ok"] = False
        return {"ok": False, "dead": True, "msg": "这家店的登录失效了, 请重新扫码登录"}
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


# ================= 店铺: 每家店一套独立的浏览器登录(和 AI 客服工作台一样, 只管拼多多) =================
# 每家店有自己的浏览器资料夹 userdata*, 登录状态存在里面, 重启不丢;
# 店铺列表存在 _data/店铺.json(不进仓库), 里面记着店名、店铺 ID、上次登录的 PASS_ID 和登录状态.
SHOPS_PATH = os.path.join(ROOT, "_data", "店铺.json")
SHOPS_LOCK = threading.RLock()
ADD_TIMEOUT = 600          # 扫码添加店铺最多等 10 分钟
CHECK_EVERY = 1800         # 定时核对登录: 30 分钟一次
_PROFILE_RE = re.compile(r"^userdata[A-Za-z0-9_\-]*$")


def list_profiles():
    out = []
    try:
        for d in sorted(os.listdir(ROOT)):
            p = os.path.join(ROOT, d)
            if os.path.isdir(p) and _PROFILE_RE.match(d):
                out.append(d)
    except Exception:
        pass
    return out


def _new_id(used):
    import secrets
    while True:
        i = "s" + secrets.token_hex(3)
        if i not in used:
            return i


def _pass_of(cookie):
    for part in str(cookie or "").split(";"):
        if "PASS_ID=" in part:
            return part.split("PASS_ID=", 1)[1].strip()
    return ""


def _shop(sid, profile, pass_id="", name="", mall_id=""):
    return {"id": sid, "profile": profile, "pass_id": pass_id, "name": name, "mall_id": str(mall_id or ""),
            "status": "unknown" if pass_id else "none", "checked_at": 0, "added_at": int(time.time()), "alerted": False}


def _shops_migrate():
    """第一次用: 把以前的档位(userdata 文件夹 + 设置.ini 里当前那家 + _tmp/profiles.json)搬成店铺列表"""
    cfg = read_ini()
    acc, shp = cfg.get("账号", {}), cfg.get("店铺", {})
    cur = acc.get("profile", "userdata") or "userdata"
    old = {}
    try:
        with open(os.path.join(ROOT, "_tmp", "profiles.json"), encoding="utf-8") as fh:
            old = json.load(fh) or {}
    except Exception:
        pass
    profs = list_profiles()
    if cur not in profs:
        profs.insert(0, cur)
    shops, used, seen_mall = [], set(), {}
    for p in sorted(profs, key=lambda x: (x != cur, x)):
        if p == cur:
            pid, nm, mid = _pass_of(acc.get("cookie", "")), shp.get("name", ""), shp.get("id", "")
        else:
            o = old.get(p) or {}
            pid, nm, mid = _pass_of(o.get("cookie", "")), o.get("name", ""), o.get("id", "")
        if p != cur and not (pid or nm or mid):
            # 以前建过但从没登录的空档位: 也列出来, 方便登录或删掉
            pass
        if mid and mid in seen_mall:
            push_log("档位 %s 和 %s 是同一家店(%s), 只保留前一个" % (p, seen_mall[mid], nm or mid))
            continue
        sid = _new_id(used)
        used.add(sid)
        shops.append(_shop(sid, p, pid, nm, mid))
        if mid:
            seen_mall[mid] = p
    data = {"shops": shops, "current": shops[0]["id"] if shops else ""}
    _shops_save(data)
    if shops:
        push_log("店铺列表已建好: %d 家(从原来的档位搬过来)" % len(shops))
    return data


def _shops_save(data):
    os.makedirs(os.path.dirname(SHOPS_PATH), exist_ok=True)
    tmp = SHOPS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, SHOPS_PATH)


def shops_load():
    with SHOPS_LOCK:
        try:
            with open(SHOPS_PATH, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict) and isinstance(d.get("shops"), list):
                d.setdefault("current", "")
                return d
        except FileNotFoundError:
            return _shops_migrate()
        except Exception:
            push_log("_data/店铺.json 读不了, 按原来的档位重建")
            return _shops_migrate()
        return _shops_migrate()


def _find(data, sid):
    for s in data["shops"]:
        if s["id"] == sid:
            return s
    return None


def shops_sync_current():
    """设置.ini 里当前店的登录(扫码后写进去的)同步到店铺列表; 列表为准的是档位, ini 为准的是 cookie/店名"""
    with SHOPS_LOCK:
        data = shops_load()
        if STATE.get("adding"):
            return data     # 正在扫码添加: 设置.ini 暂时指向新浏览器, 等登录成功再进列表
        cfg = read_ini()
        acc, shp = cfg.get("账号", {}), cfg.get("店铺", {})
        prof = acc.get("profile", "userdata") or "userdata"
        cur = _find(data, data.get("current", ""))
        if not cur or cur["profile"] != prof:
            cur = next((s for s in data["shops"] if s["profile"] == prof), None)
            if not cur:
                cur = _shop(_new_id({s["id"] for s in data["shops"]}), prof)
                data["shops"].append(cur)
            data["current"] = cur["id"]
        pid = _pass_of(acc.get("cookie", ""))
        changed = False
        if pid and pid != cur["pass_id"]:
            cur["pass_id"], cur["status"], cur["alerted"] = pid, "unknown", False
            changed = True
        if not pid and cur["pass_id"] and cur["status"] != "dead":
            cur["pass_id"], cur["status"] = "", "none"
            changed = True
        for k, v in (("name", shp.get("name", "")), ("mall_id", str(shp.get("id", "") or ""))):
            if v and cur.get(k) != v:
                cur[k] = v
                changed = True
        if changed or not os.path.exists(SHOPS_PATH):
            _shops_save(data)
        return data


def shops_public(data=None):
    """给界面看的店铺列表: 不带 PASS_ID"""
    data = data or shops_sync_current()
    out = []
    for s in data["shops"]:
        out.append({"id": s["id"], "name": s.get("name") or "", "mall_id": s.get("mall_id") or "",
                    "profile": s["profile"], "status": s.get("status") or "none",
                    "checked_at": s.get("checked_at") or 0,
                    "current": s["id"] == data.get("current") and not STATE.get("adding")})
    return out


def _set_current(data, s):
    """切到某家店: 设置.ini 里的档位 / cookie / 店名都换成它的"""
    data["current"] = s["id"]
    _shops_save(data)
    patch_ini([("账号", "profile", s["profile"]),
               ("账号", "cookie", ("PASS_ID=" + s["pass_id"]) if s.get("pass_id") else ""),
               ("店铺", "name", s.get("name") or ""),
               ("店铺", "id", s.get("mall_id") or "")])


def _close_browser():
    try:
        if STATE["ctx"]:
            STATE["ctx"].close()
    except Exception:
        pass
    STATE["ctx"] = STATE["page"] = None
    STATE["profile"] = None
    STATE["login_ok"] = False


def _note_login(s, status, mall=None, pass_id=None):
    s["status"], s["checked_at"] = status, int(time.time())
    if pass_id is not None:
        s["pass_id"] = pass_id
    if status == "ok":
        s["alerted"] = False
    if mall:
        s["name"] = mall.get("mall_name") or s.get("name") or ""
        s["mall_id"] = str(mall.get("mall_id") or s.get("mall_id") or "")


def shops_check(notify_dead=False):
    """不开浏览器, 拿每家店上次登录的 PASS_ID 去问一下平台还认不认. 网络不通的记成「没核对」, 不当成失效"""
    with SHOPS_LOCK:
        data = shops_sync_current()
        todo = [dict(s) for s in data["shops"]]
    res = {}
    for s in todo:
        res[s["id"]] = core.probe_login(s.get("pass_id")) if s.get("pass_id") else ("none", None)
    newly_dead = []
    with SHOPS_LOCK:
        data = shops_load()
        for s in data["shops"]:
            if s["id"] not in res:
                continue
            st, mall = res[s["id"]]
            if st == "unknown":
                continue
            if st == "ok" and mall and s.get("mall_id") and str(mall.get("mall_id")) != s["mall_id"]:
                st = "dead"     # 这个登录已经不是这家店的了
                mall = None
            was = s.get("status")
            _note_login(s, st, mall)
            if st == "dead" and was != "dead" and not s.get("alerted"):
                newly_dead.append(s)
                s["alerted"] = True
            if s["id"] == data.get("current") and st == "ok" and mall:
                patch_ini([("店铺", "name", s["name"]), ("店铺", "id", s["mall_id"])])
        _shops_save(data)
        cur = _find(data, data.get("current", ""))
        if cur and cur["status"] == "dead":
            STATE["login_ok"] = False
    for s in newly_dead:
        push_log("店铺「%s」登录失效了, 要重新扫码登录" % (s.get("name") or s["profile"]))
    if notify_dead and newly_dead:
        notify("【自动申诉】这些店铺的登录失效了，要在工作台点店铺「重新扫码登录」：\n" +
               "\n".join("· " + (s.get("name") or s["profile"]) for s in newly_dead))
    return {"ok": True, "shops": shops_public(data), "dead": [s.get("name") or s["profile"] for s in newly_dead]}


def _probe_open_browser(pw):
    """当前店的浏览器里看一眼: 拿到 PASS_ID 和店铺信息就算登录着"""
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
    return mall, ck


def j_shop_switch(pw, payload):
    sid = str(payload.get("id") or "")
    if STATE.get("adding"):
        return {"ok": False, "msg": "正在扫码添加店铺, 先登录完或取消"}
    with SHOPS_LOCK:
        data = shops_sync_current()
        s = _find(data, sid)
        if not s:
            return {"ok": False, "msg": "没有这家店"}
        _close_browser()
        _set_current(data, s)
    label = s.get("name") or s["profile"]
    push_log("已切换到店铺: %s, 正在确认登录..." % label)
    mall, ck = _probe_open_browser(pw)
    with SHOPS_LOCK:
        data = shops_load()
        s = _find(data, sid)
        if mall and ck and s.get("mall_id") and str(mall.get("mall_id")) != s["mall_id"]:
            push_log("这个浏览器里登录的是「%s」, 不是「%s」" % (mall.get("mall_name"), label))
            _note_login(s, "dead")
            _shops_save(data)
            return {"ok": True, "id": sid, "logged_in": False, "wrong_shop": mall.get("mall_name") or ""}
        if mall and ck:
            _note_login(s, "ok", mall, ck)
            _set_current(data, s)
            STATE["login_ok"] = True
            push_log("店铺「%s」已就绪 (mall_id=%s)" % (s["name"], s["mall_id"]))
            return {"ok": True, "id": sid, "logged_in": True, "mall": mall}
        _note_login(s, "dead" if s.get("pass_id") else "none")
        _shops_save(data)
    push_log("店铺「%s」需要扫码登录" % label)
    return {"ok": True, "id": sid, "logged_in": False}


def j_shop_add(pw):
    if STATE.get("adding"):
        return {"ok": True, "already": True}
    with SHOPS_LOCK:
        data = shops_sync_current()
        sid = _new_id({s["id"] for s in data["shops"]})
        prof = "userdata_" + sid
        STATE["adding"] = {"id": sid, "profile": prof, "prev": data.get("current", ""), "started": time.time()}
        _close_browser()
        patch_ini([("账号", "profile", prof), ("账号", "cookie", ""), ("店铺", "name", ""), ("店铺", "id", "")])
    push_log("添加店铺: 正在打开一个新的浏览器(独立登录), 请用拼多多商家版 App 扫码")
    try:
        page = ensure_page(pw, read_ini())
        page.goto(core.BASE + "/login", wait_until="domcontentloaded")
    except Exception as e:
        _add_abort()
        return {"ok": False, "msg": "浏览器没能打开: " + str(e)[:120]}
    return {"ok": True, "id": sid}


def _add_abort():
    """取消添加: 关掉新浏览器, 删掉刚建的空资料夹, 切回原来的店"""
    ad = STATE.pop("adding", None)
    if not ad:
        return
    _close_browser()
    with SHOPS_LOCK:
        data = shops_load()
        if not any(s["profile"] == ad["profile"] for s in data["shops"]):
            _rm_profile(ad["profile"])
        prev = _find(data, ad["prev"]) or (data["shops"][0] if data["shops"] else None)
        if prev:
            _set_current(data, prev)


def _rm_profile(prof):
    import shutil
    if not _PROFILE_RE.match(prof or "") or prof == "userdata":
        return False
    path = os.path.realpath(os.path.join(ROOT, prof))
    if os.path.dirname(path) != os.path.realpath(ROOT) or not os.path.isdir(path):
        return False
    for _ in range(3):
        try:
            shutil.rmtree(path)
            return True
        except Exception:
            time.sleep(0.5)
    push_log("浏览器资料夹 %s 没删掉(可能还被占用), 可以以后手动删" % prof)
    return False


def j_shop_add_check(pw):
    ad = STATE.get("adding")
    if not ad:
        return {"ok": False, "gone": True, "msg": "没有在添加店铺"}
    if time.time() - ad["started"] > ADD_TIMEOUT:
        _add_abort()
        push_log("10 分钟内没检测到登录, 已取消添加店铺")
        return {"ok": False, "gone": True, "timeout": True, "msg": "10 分钟内没检测到登录, 已取消添加"}
    if not STATE["ctx"]:
        _add_abort()
        return {"ok": False, "gone": True, "msg": "登录浏览器被关掉了, 已取消添加"}
    ck = [c for c in STATE["ctx"].cookies() if c["name"] == "PASS_ID"]
    if not ck:
        return {"ok": False, "msg": "等你扫码"}
    v = ck[0]["value"]
    mall = core.probe_mall(STATE["page"], v)
    if not mall:
        return {"ok": False, "msg": "等你扫码"}
    with SHOPS_LOCK:
        data = shops_load()
        mid = str(mall.get("mall_id") or "")
        dup = next((s for s in data["shops"] if mid and s.get("mall_id") == mid), None)
        if dup:
            old = dup["profile"]
            dup["profile"] = ad["profile"]      # 这家店已经在列表里: 换成刚登录好的这个浏览器
            s = dup
            push_log("「%s」已经在列表里了, 已换成刚扫码的这次登录(原来的浏览器资料夹 %s 不再用)" % (mall.get("mall_name"), old))
        else:
            s = _shop(ad["id"], ad["profile"])
            data["shops"].append(s)
        _note_login(s, "ok", mall, v)
        _set_current(data, s)
    STATE.pop("adding", None)
    STATE["login_ok"] = True
    STATE["mall"] = mall
    push_log("店铺已添加: %s (mall_id=%s)" % (mall.get("mall_name"), mall.get("mall_id")))
    try:
        STATE["page"].goto(core.BASE + "/home", wait_until="domcontentloaded")
    except Exception:
        pass
    return {"ok": True, "dup": bool(dup), "shop": {"id": s["id"], "name": s["name"], "mall_id": s["mall_id"]}}


def j_shop_add_cancel(pw):
    if not STATE.get("adding"):
        return {"ok": True}
    _add_abort()
    push_log("已取消添加店铺")
    return {"ok": True}


def j_shop_relogin(pw, payload):
    """登录失效的店: 切到它并打开它自己的浏览器登录页"""
    sid = str(payload.get("id") or "")
    if STATE.get("adding"):
        return {"ok": False, "msg": "正在扫码添加店铺, 先登录完或取消"}
    with SHOPS_LOCK:
        data = shops_sync_current()
        s = _find(data, sid)
        if not s:
            return {"ok": False, "msg": "没有这家店"}
        if data.get("current") != sid:
            _close_browser()
            _set_current(data, s)
    j_login(pw)
    return {"ok": True, "id": sid}


def shop_delete(payload):
    sid = str(payload.get("id") or "")
    with SHOPS_LOCK:
        data = shops_sync_current()
        s = _find(data, sid)
        if not s:
            return {"ok": False, "msg": "没有这家店"}
        if sid == data.get("current"):
            return {"ok": False, "msg": "这是正在用的店, 先切到别的店再删"}
        data["shops"] = [x for x in data["shops"] if x["id"] != sid]
        _shops_save(data)
    gone = False
    if payload.get("remove_login") and not any(x["profile"] == s["profile"] for x in data["shops"]):
        gone = _rm_profile(s["profile"])
    push_log("已从列表删掉店铺「%s」%s" % (s.get("name") or s["profile"], ", 浏览器登录也删了" if gone else ""))
    return {"ok": True, "removed_login": gone}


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


# ================= 平台弹验证时: 提醒你, 等你手动做完 =================
# 程序只等, 不碰验证. 等的时候和超时以后, 页面都不关.
def _tail4(sn):
    sn = re.sub(r"\D", "", str(sn or ""))
    return ("尾号 " + sn[-4:]) if sn else ""


def _verify_wait(cfg):
    """每轮开始: 验证等多久 + 填单时每一步之间随机等几秒"""
    core.set_step_delay(cfg.get("申诉", {}).get("step_delay", "1,3"))
    return core.set_verify_wait(cfg.get("申诉", {}).get("verify_wait", "600"))


def _human_alert(event, info):
    """pdd_ops.wait_human 回调: start / done / timeout"""
    who = _tail4(info.get("key"))
    if event == "start":
        STATE["human"] = {"where": info.get("where", ""), "hit": str(info.get("hit", ""))[:30], "who": who,
                          "until": time.time() + int(info.get("wait") or 600), "pending": False}
        push_log("！需要你手动验证：拼多多弹了验证（%s），请到浏览器里做完，做完会自动接着处理" % info.get("hit", ""))
        notify("【自动申诉】拼多多弹了验证（%s，%s），需要你在电脑上的浏览器里手动做完。%d 分钟内做完，会自动接着处理这一单。"
               % (info.get("where", ""), who or "这一单", max(1, int(info.get("wait") or 600) // 60)))
    elif event == "done":
        STATE["human"] = None
    elif event == "timeout":
        STATE["human"] = None


def _human_pending(kind, sn, err, results):
    """一单卡住(验证没做完 / 表单有一步没做成): 不算提交、不算失败, 页面留着, 这一轮停下"""
    msg = str(err)[:200]
    code = getattr(err, "code", "verify")
    name = "需人工处理" if code == "manual" else "待人工验证"
    push_log("  %s %s: %s" % (sn, name, msg))
    push_log("  这一轮先停下, 页面留着没关. 处理完以后可以重新跑一次")
    results.append({"sn": sn, "result": code, "msg": msg})
    STATE["human"] = {"where": "", "hit": "", "who": _tail4(sn), "until": 0, "pending": True, "msg": msg,
                      "title": "有一单" + name}
    if code == "manual":
        notify("【自动申诉】%s 需人工处理，没有提交：%s。页面在电脑上留着。" % (_tail4(sn) or "有一单", msg[:80]))
    else:
        notify("【自动申诉】%s 卡在拼多多验证上，标成了「待人工验证」，没算提交。页面在电脑上留着，请去看一眼：没提交上就手动再点一次提交。"
               % (_tail4(sn) or "有一单"))
    return name


def _human_tail(human, stopped):
    if human:
        return " (有一单%s, 这一轮先停下)" % human
    return " (中途停止)" if stopped else ""


def j_human_state():
    h = STATE.get("human")
    if not h:
        return {"on": False}
    out = dict(h)
    out["on"] = True
    out["left"] = max(0, int(h.get("until", 0) - time.time())) if not h.get("pending") else 0
    out.pop("until", None)
    return out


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
        "_ai": ai_cfg(cfg),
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
    human = ""
    _verify_wait(cfg)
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
        cfg["appeal"]["_picks"], cfg["appeal"]["_pick_src"] = [], None
        try:
            r = core.complaint_appeal_one(page, row, cfg, dry)
        except core.HumanCheck as e:
            human = _human_pending("complaint", sn, e, results)
            break      # 不回列表页: 验证可能就开在这一页上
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
        psrc, picks = cfg["appeal"].get("_pick_src"), cfg["appeal"].get("_picks") or []
        results.append({"sn": sn, "result": r, "msg": msg, "psrc": psrc, "picks": picks})
        hist_mark("complaint", sn, r, dry, cfg, pick_src=psrc, picks=picks)
        _back_to_list()
        _lo, _hi = core.parse_delay(payload.get("delay") or sec.get("delay", "2,4"))
        time.sleep(core.random.uniform(_lo, _hi))

    push_log("负向体验申诉结束: 成功 %d, 失败 %d, 跳过 %d (目标 %d 条)%s" % (ok, fail, skip, len(order), _human_tail(human, stopped)))
    return {"ok": True, "done": ok, "fail": fail, "skip": skip, "results": results, "stopped": stopped, "human": human}


def j_open(pw, payload):
    url = str(payload.get("url") or "")
    if not url.startswith(core.BASE + "/"):
        return {"ok": False, "msg": "只允许打开商家后台页面"}
    cfg = read_ini()
    page = ensure_page(pw, cfg)
    page.goto(url, wait_until="domcontentloaded")
    push_log("已打开 " + url)
    return {"ok": True}


# ================= 处理记录: 回查结果 / 统计 / 导出 =================
FINAL = ("通过", "驳回")
KIND_NAMES = {"appeal_货款申诉": "货款申诉", "appeal_运费申诉": "运费申诉", "complaint": "负向体验申诉",
              "eval_appeal": "差评申诉", "eval_report": "差评举报", "eval_reply": "评价回复"}


def hist_set_result(kind, sn, status, raw, cfg=None):
    """回查到的平台审核结果记进处理记录: res = 通过/驳回/审核中, res_raw = 页面原文(短)"""
    with HIST_LOCK:
        d = _hist_load()
        rec = d.setdefault(_hist_shop(cfg), {}).setdefault(kind, {}).get(sn)
        if rec is None:
            return
        rec["res"] = status or "没认出"
        rec["res_raw"] = (raw or "")[:80]
        rec["res_at"] = time.strftime("%m-%d %H:%M")
        try:
            tmp = HIST_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, HIST_PATH)
        except Exception as e:
            push_log("  处理记录没写上: " + str(e)[:80])


def hist_rows(cfg=None):
    """本店所有记录摊平成一行一条, 新的在前"""
    rows = []
    for kind, recs in hist_table(cfg).items():
        for sn, rec in recs.items():
            rows.append({"kind": kind, "kindName": KIND_NAMES.get(kind, kind), "sn": sn,
                         "dry": rec.get("dry", ""), "ok": rec.get("ok", ""),
                         "src": rec.get("src_ok", "") if rec.get("ok") else rec.get("src_dry", ""),
                         "msg": rec.get("msg_ok", "") if rec.get("ok") else rec.get("msg_dry", ""),
                         "psrc": rec.get("psrc_ok", "") if rec.get("ok") else rec.get("psrc_dry", ""),
                         "pick": rec.get("pick_ok", "") if rec.get("ok") else rec.get("pick_dry", ""),
                         "res": rec.get("res", ""), "res_raw": rec.get("res_raw", ""), "res_at": rec.get("res_at", "")})
    rows.sort(key=lambda r: (r["ok"] or r["dry"]), reverse=True)
    return rows


def hist_stats(rows):
    """按类型统计: 提交几单, 通过/驳回/审核中/没查到; 通过率 = 通过 / (通过 + 驳回)"""
    out = {}
    for r in rows:
        if not r["ok"]:
            continue
        s = out.setdefault(r["kind"], {"kind": r["kind"], "name": r["kindName"], "sent": 0,
                                       "pass": 0, "reject": 0, "wait": 0, "unknown": 0})
        s["sent"] += 1
        if r["kind"] == "eval_reply":
            continue   # 回复没有审核结果, 只算提交数
        key = {"通过": "pass", "驳回": "reject", "审核中": "wait"}.get(r["res"], "unknown")
        s[key] += 1
        if r.get("src"):   # 申诉: 按话术来源(AI/模板)再分一次
            b = s.setdefault("by_src", {}).setdefault(r["src"], {"src": r["src"], "sent": 0, "pass": 0,
                                                                  "reject": 0, "wait": 0, "unknown": 0})
            b["sent"] += 1
            b[key] += 1
        if r.get("psrc"):  # 申诉: 按选项来源(AI 选 / 按设置选)再分一次
            b = s.setdefault("by_pick", {}).setdefault(r["psrc"], {"src": r["psrc"], "sent": 0, "pass": 0,
                                                                    "reject": 0, "wait": 0, "unknown": 0})
            b["sent"] += 1
            b[key] += 1
    for s in out.values():
        done = s["pass"] + s["reject"]
        s["rate"] = round(100.0 * s["pass"] / done) if done else None
        for b in list((s.get("by_src") or {}).values()) + list((s.get("by_pick") or {}).values()):
            bd = b["pass"] + b["reject"]
            b["rate"] = round(100.0 * b["pass"] / bd) if bd else None
    order = list(KIND_NAMES)
    return sorted(out.values(), key=lambda s: order.index(s["kind"]) if s["kind"] in order else 99)


def j_hist(payload=None):
    cfg = read_ini()
    rows = hist_rows(cfg)
    return {"ok": True, "rows": rows, "stats": hist_stats(rows), "shop": _hist_shop(cfg)}


def j_check_results(pw, payload):
    """回查: 已提交、还没出最终结果(通过/驳回)的单, 去平台对一下现在的状态"""
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "浏览器被关闭或未登录: 请点「登录商家后台」重新打开并扫码"}
    table = hist_table(cfg)
    todo = {k: [sn for sn, rec in recs.items() if rec.get("ok") and rec.get("res") not in FINAL]
            for k, recs in table.items()}
    todo = {k: v for k, v in todo.items() if v and k != "eval_reply"}   # 评价回复没有审核结果
    if not todo:
        push_log("回查: 没有需要回查的单(提交过的都已经有结果了)")
        return dict(j_hist(), checked=0, found=0)
    push_log("回查开始: " + ", ".join("%s %d" % (KIND_NAMES.get(k, k), len(v)) for k, v in todo.items()))
    found = checked = 0
    appeal_sns = set(todo.get("appeal_货款申诉", []) + todo.get("appeal_运费申诉", []))
    if appeal_sns:
        got = core.fetch_appeal_results(page, appeal_sns)
        for k in ("appeal_货款申诉", "appeal_运费申诉"):
            for sn in todo.get(k, []):
                checked += 1
                if sn in got:
                    found += 1
                    hist_set_result(k, sn, got[sn]["status"], got[sn]["raw"], cfg)
    if todo.get("complaint"):
        got = core.fetch_complaint_results(page, todo["complaint"])
        for sn in todo["complaint"]:
            checked += 1
            if sn in got:
                found += 1
                hist_set_result("complaint", sn, got[sn]["status"], got[sn]["raw"], cfg)
    ev = todo.get("eval_report", []) + todo.get("eval_appeal", [])
    if ev:
        days = cfg.get("举报", {}).get("days") or "90"
        rows = core.fetch_reviews(page, 10, want=["1", "2"], need=0, days=days)
        by = {str(r.get("orderSn") or ""): r for r in rows}
        for k in ("eval_report", "eval_appeal"):
            for sn in todo.get(k, []):
                checked += 1
                if sn in by:
                    found += 1
                    rr = core.review_result(by[sn])
                    hist_set_result(k, sn, rr["status"], rr["raw"], cfg)
    push_log("回查完成: 查了 %d 条, 在平台上对上 %d 条" % (checked, found))
    return dict(j_hist(), checked=checked, found=found)


# ---- 导出 Excel: 不依赖第三方库, 直接写 xlsx(就是几个 xml 打成 zip)
EXPORT_DIR = os.path.join(ROOT, "导出")


def _xml(s):
    s = str(s if s is not None else "")
    s = "".join(ch for ch in s if ch in "\t\n\r" or ord(ch) >= 32)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _col(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def write_xlsx(path, sheets):
    """sheets: [(名字, [[单元格...], ...]), ...]; 第一行当表头加粗; 数字原样写成数字"""
    import zipfile
    def cell(ref, v, style):
        st = ' s="1"' if style else ""
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return '<c r="%s"%s><v>%s</v></c>' % (ref, st, v)
        return '<c r="%s" t="inlineStr"%s><is><t xml:space="preserve">%s</t></is></c>' % (ref, st, _xml(v))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join('<Override PartName="/xl/worksheets/sheet%d.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' % (i + 1)
                             for i in range(len(sheets))) + '</Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   '</Relationships>')
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (_xml(n[:31]), i + 1, i + 1)
                             for i, (n, _r) in enumerate(sheets)) + '</sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet%d.xml"/>' % (i + 1, i + 1)
                             for i in range(len(sheets)))
                   + '<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' % (len(sheets) + 1)
                   + '</Relationships>')
        z.writestr("xl/styles.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<fonts count="2"><font><sz val="11"/><name val="等线"/></font><font><b/><sz val="11"/><name val="等线"/></font></fonts>'
                   '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
                   '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
                   '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                   '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                   '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
                   '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        for i, (_n, rows) in enumerate(sheets):
            width = max([len(r) for r in rows] or [1])
            cols = "".join('<col min="%d" max="%d" width="%d" customWidth="1"/>' % (c + 1, c + 1, 24 if c < 2 else 16)
                           for c in range(width))
            body = "".join('<row r="%d">%s</row>' % (ri + 1, "".join(cell(_col(ci) + str(ri + 1), v, ri == 0)
                                                                     for ci, v in enumerate(r)))
                           for ri, r in enumerate(rows))
            z.writestr("xl/worksheets/sheet%d.xml" % (i + 1),
                       '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                       '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                       '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
                       '<cols>%s</cols><sheetData>%s</sheetData></worksheet>' % (cols, body))


def j_export(payload=None):
    cfg = read_ini()
    rows = hist_rows(cfg)
    if not rows:
        return {"ok": False, "msg": "还没有处理记录, 先演练或提交几单"}
    detail = [["类型", "订单号/工单号", "演练时间", "提交时间", "平台结果", "页面原文", "回查时间", "话术来源", "话术",
               "选项来源", "选的选项(理由)"]]
    for r in rows:
        detail.append([r["kindName"], r["sn"], r["dry"], r["ok"], r["res"], r["res_raw"], r["res_at"],
                       r.get("src", ""), r.get("msg", ""), r.get("psrc", ""), r.get("pick", "")])
    stat_rows = [["类型", "按什么分", "提交", "通过", "驳回", "审核中", "没查到", "通过率"]]
    pct = lambda x: ("%d%%" % x) if x is not None else "—"
    for s in hist_stats(rows):
        stat_rows.append([s["name"], "全部", s["sent"], s["pass"], s["reject"], s["wait"], s["unknown"], pct(s["rate"])])
        for src in ("AI", "模板"):
            b = (s.get("by_src") or {}).get(src)
            if b:
                stat_rows.append([s["name"], "话术:" + src, b["sent"], b["pass"], b["reject"], b["wait"], b["unknown"],
                                  pct(b["rate"])])
        for src in ("AI", "设置"):
            b = (s.get("by_pick") or {}).get(src)
            if b:
                stat_rows.append([s["name"], "选项:" + ("AI 选" if src == "AI" else "按设置选"), b["sent"], b["pass"],
                                  b["reject"], b["wait"], b["unknown"], pct(b["rate"])])
    day = {}
    for r in rows:
        if r["ok"]:
            d = r["ok"].split(" ")[0]
            day.setdefault((d, r["kindName"]), 0)
            day[(d, r["kindName"])] += 1
    by_day = [["日期(月-日)", "类型", "提交单数"]] + [[d, k, n] for (d, k), n in sorted(day.items(), reverse=True)]
    os.makedirs(EXPORT_DIR, exist_ok=True)
    mall = re.sub(r'[\\/:*?"<>|\s]+', "", cfg.get("店铺", {}).get("name", "")) or "本店"
    name = "处理记录_%s_%s.xlsx" % (mall[:20], time.strftime("%Y%m%d_%H%M"))
    write_xlsx(os.path.join(EXPORT_DIR, name), [("明细", detail), ("统计", stat_rows), ("按天", by_day)])
    push_log("已导出: 导出\\" + name + " (%d 条)" % (len(rows)))
    return {"ok": True, "name": name, "folder": "导出", "count": len(rows)}


def j_pagecheck(pw, payload):
    """检查申诉页面有没有改版: 只读, 不提交, 结果写到 导出\\申诉页结构_*.txt"""
    import page_check
    cfg = read_ini()
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "还没登录: 先点「登录商家后台」扫码, 再来检查"}
    rcfg = {"report": {"days": cfg.get("举报", {}).get("days", "90"),
                       "scores": cfg.get("举报", {}).get("scores", "1,2")}}
    push_log("开始检查申诉页面(只打开看, 不提交)")
    res = page_check.run(page, rcfg, EXPORT_DIR, open_forms=payload.get("open_forms", True) is not False,
                         log=push_log)
    res.pop("path", None)
    res["folder"] = "导出"
    return res


def reveal_exports():
    """只打开安装目录下固定的「导出」文件夹"""
    os.makedirs(EXPORT_DIR, exist_ok=True)
    if os.environ.get("FLY_NO_REVEAL") == "1":
        return {"ok": True}
    try:
        if os.name == "nt":
            os.startfile(EXPORT_DIR)   # noqa
        else:
            subprocess.Popen(["xdg-open", EXPORT_DIR])
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": str(e)[:120]}


# ================= 话术模板 =================
TPL_PATH = os.path.join(ROOT, "_data", "话术模板.json")
TPL_SCENES = ["货款申诉", "运费申诉", "负向体验申诉", "差评申诉", "差评举报", "评价回复"]


def _tpl_seed():
    """第一次打开: 把 设置.ini 里现在用的话术变成模板, 一套一条"""
    cfg = read_ini()
    a, r = cfg.get("申诉", {}), cfg.get("举报", {})
    src = [("货款申诉", "", a.get("msg_货款", "")), ("运费申诉", "", a.get("msg_运费", "")),
           ("负向体验申诉", a.get("complain_reason", ""), a.get("msg_complain", "")),
           ("差评申诉", r.get("negative_reason", ""), r.get("negative_text", "")),
           ("差评举报", r.get("type", ""), r.get("msg", "")),
           ("评价回复", "", r.get("reply_msg", ""))]
    out = []
    for scene, reason, text in src:
        for i, t in enumerate([x.strip() for x in text.split("|||") if x.strip()]):
            out.append({"id": "%s-%d" % (scene, i + 1), "scene": scene, "name": "原来的话术" + ("" if i == 0 else str(i + 1)),
                        "reason": reason, "text": t})
    return out


def tpl_load():
    try:
        with open(TPL_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, list):
            return d
    except Exception:
        pass
    return _tpl_seed()


def tpl_save(items):
    clean, seen = [], set()
    for it in (items or [])[:200]:
        if not isinstance(it, dict):
            continue
        scene = str(it.get("scene") or "")
        text = str(it.get("text") or "").strip()
        if scene not in TPL_SCENES or not text:
            continue
        tid = str(it.get("id") or "")[:40] or "t%d" % (len(clean) + 1)
        if tid in seen:
            tid = tid + "_%d" % len(clean)
        seen.add(tid)
        clean.append({"id": tid, "scene": scene, "name": (str(it.get("name") or "").strip() or "未命名")[:30],
                      "reason": str(it.get("reason") or "").strip()[:30],
                      "text": " ".join(text.splitlines())[:500]})
    os.makedirs(os.path.dirname(TPL_PATH), exist_ok=True)
    tmp = TPL_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, TPL_PATH)
    return clean


# ================= 提醒: 只发到你在设置里填的企业微信 / 飞书机器人 =================
HOOK_PREFIX = {
    "wecom": ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=",),
    "feishu": ("https://open.feishu.cn/open-apis/bot/v2/hook/", "https://open.larksuite.com/open-apis/bot/v2/hook/"),
}


def hook_ok(kind, url):
    url = (url or "").strip()
    return bool(url) and any(url.startswith(p) for p in HOOK_PREFIX[kind]) and not re.search(r"\s", url)


def _post_json(url, body, timeout=8):
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def notify(text, cfg=None):
    """发给设置里填了的机器人; 返回 {"wecom": "ok"/错误, ...}; 一个都没填就不发"""
    cfg = cfg or read_ini()
    hk = cfg.get("提醒", {})
    out = {}
    for kind in ("wecom", "feishu"):
        url = hk.get(kind, "").strip()
        if not url:
            continue
        if not hook_ok(kind, url):
            out[kind] = "地址不对, 没发"
            continue
        body = ({"msgtype": "text", "text": {"content": text}} if kind == "wecom"
                else {"msg_type": "text", "content": {"text": text}})
        try:
            r = _post_json(url, body)
            code = r.get("errcode", r.get("code", r.get("StatusCode", 0)))
            out[kind] = "ok" if code in (0, None) else "失败: %s" % (r.get("errmsg") or r.get("msg") or code)
        except Exception as e:
            out[kind] = "失败: " + str(e)[:60]
    if out:
        push_log("提醒已发: " + ", ".join("%s %s" % ({"wecom": "企业微信", "feishu": "飞书"}[k], v) for k, v in out.items()))
    return out


# ================= 定时: 每天定点演练(只演练不提交) + 新差评提醒 =================
SCHED_PATH = os.path.join(ROOT, "_data", "定时.json")
SCHED_LOCK = threading.Lock()
IDLE_SECONDS = 300   # 你最近 5 分钟在点工作台, 定时任务就往后等, 不打断你


def _sched_load():
    try:
        with open(SCHED_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _sched_save(d):
    with SCHED_LOCK:
        os.makedirs(os.path.dirname(SCHED_PATH), exist_ok=True)
        tmp = SCHED_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, SCHED_PATH)


def sched_cfg(cfg=None):
    t = (cfg or read_ini()).get("定时", {})
    tm = (t.get("dry_time") or "").strip().replace("：", ":")
    if not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", tm):
        tm = ""
    items = [x for x in re.split(r"[,，\s]+", t.get("dry_items", "appeal,complaint")) if x in ("appeal", "complaint")]
    try:
        watch = max(0, int(t.get("watch_minutes", "0") or 0))
    except Exception:
        watch = 0
    if watch and watch < 30:
        watch = 30   # 最快半小时看一次, 免得一直刷评价页
    try:
        wdays = max(1, min(30, int(t.get("watch_days", "3") or 3)))
    except Exception:
        wdays = 3
    return {"dry_time": tm, "dry_items": items, "dry_notify": t.get("dry_notify", "1") != "0",
            "watch_minutes": watch, "watch_days": wdays}


def practice_dry(pw):
    """定时演练: 只演练, 不提交. 先刷新列表, 跳过之前已提交过的, 每轮上限照设置"""
    cfg = read_ini()
    sc = sched_cfg(cfg)
    lines = []
    if "appeal" in sc["dry_items"]:
        kind = cfg.get("申诉", {}).get("kind", "货款申诉")
        lst = j_appeals(pw)
        if not lst.get("ok"):
            lines.append("售后申诉: 没跑成(%s)" % lst.get("msg", "")[:40])
        else:
            all_sn = [r["orderSn"] for r in lst["rows"]]
            todo = [sn for sn in all_sn if not hist_done("appeal_" + kind, sn, cfg)]
            if todo:
                r = j_appeals_run(pw, {"orders": todo, "kind": kind, "dry": True})
                lines.append("%s: 可申诉 %d 单, 演练通过 %d 单, 失败 %d 单%s" % (
                    kind, len(all_sn), r.get("done", 0), r.get("fail", 0),
                    ("(之前已提交过 %d 单没演练)" % (len(all_sn) - len(todo))) if len(todo) < len(all_sn) else ""))
            else:
                lines.append("%s: 可申诉 %d 单, 都已经提交过" % (kind, len(all_sn)))
    if "complaint" in sc["dry_items"] and not stop_wanted():
        lst = j_complaints(pw, {})
        if not lst.get("ok"):
            lines.append("负向体验申诉: 没跑成(%s)" % lst.get("msg", "")[:40])
        else:
            all_t = [r["ticketSn"] for r in lst["rows"]]
            todo = [t for t in all_t if not hist_done("complaint", t, cfg)]
            if todo:
                r = j_complaints_run(pw, {"tickets": todo, "dry": True})
                lines.append("负向体验申诉: 可申诉 %d 条, 演练通过 %d 条, 失败 %d 条" % (len(all_t), r.get("done", 0), r.get("fail", 0)))
            else:
                lines.append("负向体验申诉: 可申诉 %d 条, 都已经提交过" % len(all_t))
    return lines


def watch_reviews(pw):
    """看一次近几天的 1~2 星差评, 有新的就提醒. 第一次只记下现有的, 不提醒"""
    cfg = read_ini()
    sc = sched_cfg(cfg)
    page, _ok = _page_ready(pw, cfg)
    if not _ok:
        return {"ok": False, "msg": "未登录"}
    rows = core.fetch_reviews(page, 2, want=["1", "2"], need=0, days=str(sc["watch_days"]))
    bad = [r for r in rows if str(r.get("descScore")) in ("1", "2") and r.get("orderSn")]
    d = _sched_load()
    shop = _hist_shop(cfg)
    seen = d.setdefault("seen", {})
    first = shop not in seen
    old = set(seen.get(shop, []))
    new = [r for r in bad if str(r["orderSn"]) not in old]
    seen[shop] = (list(old) + [str(r["orderSn"]) for r in new])[-2000:]
    d["last_watch"] = time.strftime("%m-%d %H:%M")
    _sched_save(d)
    if first:
        push_log("差评提醒: 第一次检查, 现有 %d 条差评只记下不提醒, 以后有新的再提醒" % len(bad))
        return {"ok": True, "new": 0, "first": True}
    if new:
        mall = cfg.get("店铺", {}).get("name", "") or "店铺"
        parts = ["【%s】新差评 %d 条" % (mall, len(new))]
        for r in new[:10]:
            parts.append("%s星 | %s | %s | %s" % (r.get("descScore"), str(r.get("goodsName") or "")[:20],
                                                str(r.get("comment") or "（没写文字）")[:40], r.get("orderSn")))
        if len(new) > 10:
            parts.append("…另外 %d 条" % (len(new) - 10))
        parts.append("打开工作台「差评申诉 / 差评举报」处理")
        push_log("差评提醒: 新差评 %d 条" % len(new))
        notify("\n".join(parts), cfg)
    else:
        push_log("差评提醒: 没有新差评")
    return {"ok": True, "new": len(new)}


def _idle():
    return (not STATE.get("busy") and JOBS.empty() and not STATE.get("adding")
            and time.time() - STATE.get("last_ui", 0) > IDLE_SECONDS)


def sched_tick(now=None):
    """调度器每 20 秒看一次; 返回这次启动了什么(测试用)"""
    now = now or time.localtime()
    cfg = read_ini()
    sc = sched_cfg(cfg)
    d = _sched_load()
    today = time.strftime("%Y-%m-%d", now)
    ran = []
    if sc["dry_time"] and d.get("last_dry_date") != today and _idle():
        hh, mm = [int(x) for x in sc["dry_time"].split(":")]
        mins = now.tm_hour * 60 + now.tm_min - (hh * 60 + mm)
        if 0 <= mins <= 180:   # 到点后 3 小时内补跑(比如电脑刚开机); 过了就等明天
            d["last_dry_date"] = today
            _sched_save(d)
            STATE["sched"] = "定时演练"
            push_log("定时演练开始(只演练, 不提交)")
            try:
                out = call(practice_dry, timeout=3600)
                lines = out.get("r") or (["没跑成: " + out.get("e", "")[:60]] if out.get("e") else [])
            finally:
                STATE["sched"] = ""
            d = _sched_load()
            d["last_dry"] = {"at": time.strftime("%m-%d %H:%M"), "lines": lines}
            _sched_save(d)
            for ln in lines:
                push_log("  " + ln)
            if sc["dry_notify"] and lines:
                mall = cfg.get("店铺", {}).get("name", "") or "店铺"
                notify("【%s】定时演练(只演练没提交)\n%s\n要提交请打开工作台确认" % (mall, "\n".join(lines)), cfg)
            ran.append("dry")
    if sc["watch_minutes"] and _idle():
        last = d.get("last_watch_ts", 0)
        if time.time() - last >= sc["watch_minutes"] * 60:
            d = _sched_load()
            d["last_watch_ts"] = time.time()
            _sched_save(d)
            STATE["sched"] = "看新差评"
            try:
                call(watch_reviews, timeout=900)
            finally:
                STATE["sched"] = ""
            ran.append("watch")
    # 店铺登录: 30 分钟核对一次(不开浏览器), 新掉线的发提醒
    if time.time() - STATE.get("last_shop_check", 0) >= CHECK_EVERY and not STATE.get("adding"):
        STATE["last_shop_check"] = time.time()
        try:
            shops_check(notify_dead=True)
        except Exception as e:
            push_log("核对店铺登录失败: " + str(e)[:100])
        ran.append("shops")
    return ran


def scheduler():
    while True:
        time.sleep(20)
        try:
            sched_tick()
        except Exception as e:
            push_log("定时任务出错: " + str(e)[:120])


def j_sched_status():
    cfg = read_ini()
    sc = sched_cfg(cfg)
    d = _sched_load()
    hk = cfg.get("提醒", {})
    return {"ok": True, "cfg": sc, "last_dry_date": d.get("last_dry_date", ""), "last_dry": d.get("last_dry"),
            "last_watch": d.get("last_watch", ""), "running": STATE.get("sched", ""),
            "hooks": {k: bool(hk.get(k, "").strip()) for k in ("wecom", "feishu")}}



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
        if self.path.startswith("/api/human"):
            return self._send(200, j_human_state())
        if self.path.startswith("/api/log"):
            q = self.path.split("after=")
            after = int(q[1].split("&")[0]) if len(q) > 1 and q[1].split("&")[0].isdigit() else 0
            with LOG_LOCK:
                items = [x for x in LOG if x["i"] > after][-400:]
                nxt = LOG[-1]["i"] if LOG else 0
            return self._send(200, {"items": items, "next": nxt})
        if self.path.startswith("/api/state"):
            try:
                shops = shops_public()
            except Exception as e:
                push_log("店铺列表读不了: " + str(e)[:100])
                shops = []
            cfg = read_ini()
            ck = cfg.get("账号", {}).get("cookie", "")
            cur = next((s for s in shops if s["current"]), None)
            dead = bool(cur and cur["status"] == "dead")
            return self._send(200, {
                "logged_in": (bool(ck) or bool(STATE.get("login_ok"))) and not dead,
                "login_dead": dead,
                "browser_open": STATE["page"] is not None,
                "shops": shops,
                "adding": bool(STATE.get("adding")),
                "last_error": STATE.get("last_error", ""),
                "sniff": bool(STATE.get("sniff")),
                "profile": cfg.get("账号", {}).get("profile", "userdata"),
                "cookie_set": bool(ck),
                "mall": {"name": cfg.get("店铺", {}).get("name", ""),
                         "id": cfg.get("店铺", {}).get("id", "")},
                "settings": _public_settings(cfg),
                "version": VER,
                "sched": STATE.get("sched", ""),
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
        if p not in ("/api/sched/status", "/api/hist", "/api/templates", "/api/save", "/api/sched/save",
                     "/api/notify/test", "/api/hist/export", "/api/hist/reveal", "/api/sniff",
                     "/api/shops/check", "/api/shops/delete", "/api/shops/add/check"):
            STATE["last_ui"] = time.time()   # 定时任务看这个: 你刚在用浏览器就先不插队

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
            if payload.get("step_delay"):
                lo, hi = core.set_step_delay(payload["step_delay"])
                upd.append(("申诉", "step_delay", "%g,%g" % (lo, hi)))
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
            if isinstance(payload.get("ai"), dict):
                upd += ai_updates(payload["ai"])
            patch_ini(upd)
            push_log("设置已保存(" + str(len(upd)) + " 项)")
            return self._send(200, {"ok": True})
        if p == "/api/ai/test":
            ai = ai_cfg(read_ini())
            if isinstance(payload.get("ai"), dict):   # 还没保存的改动也拿来测
                ai.update({k: str(v) for k, v in payload["ai"].items() if k in AI_KEYS and v is not None})
                k = str(payload["ai"].get("api_key") or "").strip()
                if k and k != "(已设置)":
                    ai["api_key"] = k
            r = ai_msg.test(ai)
            push_log("测试 AI 话术: " + ("ok " + r["text"] if r.get("ok") else r.get("msg", "")))
            if r.get("ok") and str(ai.get("pick", "1")) == "1":
                rp = ai_pick.test(ai)
                r["pick"] = rp
                push_log("测试 AI 选选项: " + ("ok " + rp["text"] if rp.get("ok") else rp.get("msg", "")))
            return self._send(200, r)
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
        if p == "/api/shops/switch":
            return self._send(200, reply(lambda pw: j_shop_switch(pw, payload)))
        if p == "/api/shops/add":
            return self._send(200, reply(j_shop_add))
        if p == "/api/shops/add/check":
            return self._send(200, reply(j_shop_add_check))
        if p == "/api/shops/add/cancel":
            return self._send(200, reply(j_shop_add_cancel))
        if p == "/api/shops/relogin":
            return self._send(200, reply(lambda pw: j_shop_relogin(pw, payload)))
        if p == "/api/shops/check":
            return self._send(200, shops_check())
        if p == "/api/shops/delete":
            if STATE.get("busy"):
                return self._send(200, {"ok": False, "msg": "正在执行, 等它跑完再删"})
            return self._send(200, shop_delete(payload))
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
        if p == "/api/human/clear":
            if (STATE.get("human") or {}).get("pending"):
                STATE["human"] = None
            return self._send(200, {"ok": True})
        if p == "/api/pagecheck":
            return self._send(200, reply(lambda pw: j_pagecheck(pw, payload)))
        if p == "/api/hist":
            return self._send(200, j_hist(payload))
        if p == "/api/hist/check":
            return self._send(200, reply(lambda pw: j_check_results(pw, payload)))
        if p == "/api/hist/export":
            try:
                return self._send(200, j_export(payload))
            except Exception as e:
                return self._send(200, {"ok": False, "msg": "导出失败: " + str(e)[:120]})
        if p == "/api/hist/reveal":
            return self._send(200, reveal_exports())
        if p == "/api/templates":
            if payload.get("op") == "save":
                try:
                    items = tpl_save(payload.get("items"))
                except Exception as e:
                    return self._send(200, {"ok": False, "msg": "保存失败: " + str(e)[:120]})
                push_log("话术模板已保存(%d 条)" % len(items))
                return self._send(200, {"ok": True, "items": items, "scenes": TPL_SCENES})
            return self._send(200, {"ok": True, "items": tpl_load(), "scenes": TPL_SCENES})
        if p == "/api/sched/status":
            return self._send(200, j_sched_status())
        if p == "/api/sched/save":
            upd = []
            tm = str(payload.get("dry_time") or "").strip().replace("：", ":")
            if tm and not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", tm):
                return self._send(200, {"ok": False, "msg": "时间要写成 08:30 这样"})
            upd.append(("定时", "dry_time", tm))
            items = [x for x in (payload.get("dry_items") or []) if x in ("appeal", "complaint")]
            upd.append(("定时", "dry_items", ",".join(items)))
            upd.append(("定时", "dry_notify", "1" if payload.get("dry_notify") else "0"))
            wm = str(payload.get("watch_minutes") or "0").strip()
            if not wm.isdigit() or (0 < int(wm) < 30):
                return self._send(200, {"ok": False, "msg": "看差评的间隔填 0(关) 或 30 以上的分钟数"})
            upd.append(("定时", "watch_minutes", wm))
            wd = str(payload.get("watch_days") or "3").strip()
            if not wd.isdigit() or not (1 <= int(wd) <= 30):
                return self._send(200, {"ok": False, "msg": "看最近几天的差评: 填 1~30"})
            upd.append(("定时", "watch_days", wd))
            for k in ("wecom", "feishu"):
                v = payload.get(k)
                if v is None:
                    continue   # 没改
                v = str(v).strip()
                if v and not hook_ok(k, v):
                    return self._send(200, {"ok": False, "msg": "%s机器人地址不对: 要以 %s 开头" % (
                        {"wecom": "企业微信", "feishu": "飞书"}[k], HOOK_PREFIX[k][0])})
                upd.append(("提醒", k, v))
            patch_ini(upd)
            push_log("定时和提醒设置已保存")
            return self._send(200, j_sched_status())
        if p == "/api/notify/test":
            cfg = read_ini()
            if not any(cfg.get("提醒", {}).get(k, "").strip() for k in ("wecom", "feishu")):
                return self._send(200, {"ok": False, "msg": "还没填机器人地址"})
            mall = cfg.get("店铺", {}).get("name", "") or "店铺"
            return self._send(200, {"ok": True, "out": notify("【%s】自动申诉工作台: 测试消息, 收到说明提醒设置好了" % mall, cfg)})
        return self._send(404, {"ok": False, "msg": "no route"})


def _public_settings(cfg):
    """给界面的设置: 不带登录 cookie, 也不带提醒机器人地址(里面有密钥)"""
    out = {sec: dict(kv) for sec, kv in cfg.items()}
    if "cookie" in out.get("账号", {}):
        out["账号"]["cookie"] = "(已设置)" if out["账号"]["cookie"] else ""
    for k in ("wecom", "feishu"):
        if k in out.get("提醒", {}):
            out["提醒"][k] = "(已设置)" if out["提醒"][k] else ""
    ai = dict(ai_cfg(cfg))
    ai["api_key"] = "(已设置)" if ai.get("api_key") else ""
    out["AI话术"] = ai
    return out


def ai_cfg(cfg):
    """[AI话术] 段 + 默认值; 密钥来自 设置.local.ini"""
    out = dict(ai_msg.DEFAULTS)
    out.update(ai_pick.PICK_DEFAULTS)
    out.update({k: v for k, v in (cfg.get("AI话术") or {}).items() if v is not None})
    return out


AI_KEYS = ("enabled", "use_in_real", "share", "base_url", "model", "temperature", "max_len", "use_kefu", "kefu_port",
           "pick", "pick_in_real", "pick_sure")


def ai_updates(ai):
    """界面传来的 AI 设置 -> 写 ini 的行; 密钥空着或是「(已设置)」就不动"""
    upd = []
    for k in AI_KEYS:
        if ai.get(k) is not None:
            upd.append(("AI话术", k, str(ai[k]).strip()))
    key = str(ai.get("api_key") or "").strip()
    if ai.get("clear_key"):
        upd.append(("AI话术", "api_key", ""))
    elif key and key != "(已设置)":
        upd.append(("AI话术", "api_key", key))
    return upd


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


core.HUMAN_ALERT = _human_alert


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
    threading.Thread(target=scheduler, daemon=True).start()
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
    def _startup_check():
        STATE["last_shop_check"] = time.time()
        try:
            shops_check()
        except Exception as e:
            push_log("核对店铺登录失败: " + str(e)[:100])
    threading.Thread(target=_startup_check, daemon=True).start()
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
