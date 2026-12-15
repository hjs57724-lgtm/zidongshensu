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

if HERE not in sys.path:
    sys.path.insert(0, HERE)
import ai_msg   # noqa: E402  AI 话术(DeepSeek), 只用标准库
import ai_pick  # noqa: E402  AI 选申诉选项(DeepSeek), 只用标准库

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


# ------------------------------------------------------------- 平台弹验证(滑块/验证码)时等人
# 程序不碰验证本身: 只发现它、把页面提到最前面、提醒你, 然后一直等你在浏览器里手动做完.
# 等的时候和等超时后, 页面都不关.
class HumanCheck(RuntimeError):
    """平台验证没在规定时间里做完(或做完后没看到提交成功): 这一单待人工处理, 页面要留着"""


HUMAN_ALERT = None        # 控制台挂上: fn(event, info), event = start / done / timeout
VERIFY_WAIT = 600         # 默认等 10 分钟, 设置.ini [申诉] verify_wait 可改
VERIFY_RE = ("安全验证|完成验证|请验证|验证码|人机验证|身份验证|短信验证|滑块|向右滑动|拖动.{0,6}完成|"
             "拼图|依次点击|请按住|请点击.{0,8}图")
_VERIFY_JS = r"""(src) => {
  const re = new RegExp(src);
  const vis = (e) => { if (!e) return false; const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  for (const f of document.querySelectorAll('iframe')) {
    const u = f.getAttribute('src') || '';
    if (/captcha|verify/i.test(u) && vis(f)) return 'iframe';
  }
  const sel = '[class*=captcha i],[id*=captcha i],[class*=geetest i],[class*=slider-verify i],[class*=verify-code i],[class*=verifycode i]';
  for (const e of document.querySelectorAll(sel)) if (vis(e)) return 'captcha';
  if (!document.body) return '';
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) {
    const t = (w.currentNode.nodeValue || '').trim();
    if (t && t.length <= 40 && re.test(t) && vis(w.currentNode.parentElement)) return t.slice(0, 30);
  }
  return '';
}"""


def set_verify_wait(v):
    """设置里的 verify_wait(秒); 写错或太短按 10 分钟, 最短 1 分钟, 最长 1 小时"""
    global VERIFY_WAIT
    try:
        VERIFY_WAIT = min(3600, max(60, int(float(str(v).strip()))))
    except Exception:
        VERIFY_WAIT = 600
    return VERIFY_WAIT


def human_check_on(page):
    """页面(含 iframe)上有没有平台验证; 有就返回一句描述, 没有返回空"""
    words = VERIFY_RE
    for fr in page.frames:
        try:
            hit = fr.evaluate(_VERIFY_JS, words)
        except Exception:
            continue
        if hit:
            return hit
    return ""


def _human_alert(event, info):
    if HUMAN_ALERT:
        try:
            HUMAN_ALERT(event, info)
        except Exception:
            pass


def wait_human(page, key, where, timeout=None):
    """有验证就等人做完. 没有验证返回 False; 做完返回 True; 超时抛 HumanCheck(页面留着).
    只等, 不点验证、不拖滑块、不填验证码."""
    try:
        hit = human_check_on(page)
    except Exception:
        hit = ""
    if not hit:
        return False
    t = int(timeout or VERIFY_WAIT)
    say("  ! %s出现平台验证(%s), 请在浏览器里手动完成. 我等你 %d 分钟, 页面不会关" % (where, hit, max(1, t // 60)))
    try:
        page.bring_to_front()
    except Exception:
        pass
    info = {"key": str(key or ""), "where": where, "hit": hit, "wait": t, "since": time.time()}
    _human_alert("start", info)
    end = time.time() + t
    gone = 0
    while time.time() < end:
        try:
            page.wait_for_timeout(1500)
        except Exception:
            _human_alert("timeout", info)
            raise HumanCheck("等验证时页面被关掉了, 这一单没提交成功, 请重新申诉")
        try:
            on = human_check_on(page)
        except Exception:
            on = "?"
        gone = 0 if on else gone + 1
        if gone >= 2:          # 连续两次看不到才算做完, 防止验证刷新的一瞬间误判
            break
    else:
        _human_alert("timeout", info)
        raise HumanCheck("平台验证 %d 分钟内没做完, 这一单标为「待人工验证」, 页面留着没关" % max(1, t // 60))
    _human_alert("done", info)
    say("  ok 验证已完成(用时 %d 秒), 接着做" % int(time.time() - info["since"]))
    return True


class NeedManual(HumanCheck):
    """表单有一步没做成(原因/金额/图): 不提交, 这一单「需人工处理」, 页面留着"""
    code = "manual"


HumanCheck.code = "verify"

_PUNCT = re.compile(r"[\s，,。.：:！!？?、;；()（）【】\[\]\"“”'‘’\-—_/／>＞]+")


def _norm(t):
    t = str(t or "")
    t = "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in t)   # 全角 -> 半角
    return _PUNCT.sub("", t)


def best_match(want, cands):
    """按看得见的文字找最像的选项: 去掉空格标点后完全一样 > 互相包含(至少 2 个字). 找不到返回 None"""
    w = _norm(want)
    if not w:
        return None
    cs = [c for c in cands if _norm(c)]
    for c in cs:
        if _norm(c) == w:
            return c
    part = [c for c in cs if (w in _norm(c) or (_norm(c) in w and len(_norm(c)) >= 2))]
    part.sort(key=lambda c: abs(len(_norm(c)) - len(w)))
    return part[0] if part else None


def _visible(loc):
    try:
        return loc.count() and loc.first.is_visible()
    except Exception:
        return False


def _wait_visible(page, loc, ms=4000):
    end = time.time() + ms / 1000.0
    while time.time() < end:
        if _visible(loc):
            return True
        page.wait_for_timeout(250)
    return False


def _lines(loc):
    try:
        return [x.strip() for x in loc.first.inner_text().split("\n") if x.strip()]
    except Exception:
        return []


_IS_ON_JS = """e => { const i = e.matches('input') ? e : e.querySelector('input');
  if (i && (i.type === 'checkbox' || i.type === 'radio')) return i.checked;
  const a = e.getAttribute('aria-checked') || (e.querySelector('[aria-checked]') || {getAttribute: () => null}).getAttribute('aria-checked');
  if (a !== null) return a === 'true';
  return /(^|[-_ ])(checked|active|selected)/i.test(e.className + ' ' + Array.from(e.querySelectorAll('*')).map(x => x.className).join(' '));
}"""


def _is_on(loc):
    try:
        return bool(loc.evaluate(_IS_ON_JS))
    except Exception:
        return False


def pick_reason(page, form, want):
    """选申诉原因. 支持 级联(可写 A>B 两级) / 下拉 / 单选; 选完回读确认. 返回 (成功?, 说明)"""
    path = [x.strip() for x in re.split(r"[>＞]", str(want or "")) if x.strip()]
    if not path:
        return False, "设置里没写申诉原因"
    casc = form.locator("[data-testid=beast-core-cascader-htmlInput]")
    if not casc.count():
        casc = page.locator("[data-testid=beast-core-cascader-htmlInput]")
    if casc.count():
        last = ""
        for attempt in range(2):
            try:
                col0 = page.locator("[data-testid=beast-core-cascader-list-wrapper-0]")
                if not _visible(col0):
                    casc.first.click(timeout=6000)
                if not _wait_visible(page, col0, 4000):
                    last = "点了原因框, 选项列表没出来"
                    continue
                chosen = []
                lvl = 0
                for w in path:
                    col = page.locator("[data-testid=beast-core-cascader-list-wrapper-%d]" % lvl)
                    _wait_visible(page, col, 3000)
                    opts = _lines(col)
                    hit = best_match(w, opts)
                    if not hit and lvl == 0 and len(path) == 1:
                        # 可能藏在某个大类下面: 逐个展开第一列找第二列(只展开, 最后会回读确认)
                        for parent in opts[:12]:
                            col.first.get_by_text(parent, exact=True).first.click(timeout=4000)
                            page.wait_for_timeout(500)
                            col1 = page.locator("[data-testid=beast-core-cascader-list-wrapper-1]")
                            if not _visible(col1):
                                if not _visible(col0):
                                    casc.first.click(timeout=6000)
                                    _wait_visible(page, col0, 3000)
                                continue
                            h1 = best_match(w, _lines(col1))
                            if h1:
                                chosen.append(parent)
                                col, hit, lvl = col1, h1, 1
                                break
                    if not hit:
                        return False, "选项里没有「%s」, 能选的有: %s" % (w, " / ".join(opts[:10]) or "空")
                    col.first.get_by_text(hit, exact=True).first.click(timeout=5000)
                    page.wait_for_timeout(600)
                    chosen.append(hit)
                    lvl += 1
                nxt = page.locator("[data-testid=beast-core-cascader-list-wrapper-%d]" % lvl)
                if _visible(nxt):
                    more = _lines(nxt)
                    page.keyboard.press("Escape")
                    return False, "「%s」下面还要再选一级(%s), 在设置里写成「%s>下一级」" % (
                        chosen[-1], " / ".join(more[:8]), ">".join(chosen))
                try:
                    val = casc.first.input_value()
                except Exception:
                    val = ""
                if not val:
                    try:
                        val = casc.first.evaluate("e => (e.closest('[data-testid*=cascader]') || e.parentElement).innerText")
                    except Exception:
                        val = ""
                if _norm(chosen[-1]) and _norm(chosen[-1]) in _norm(val):
                    return True, " > ".join(chosen)
                last = "选了「%s」, 但原因框里显示「%s」" % (" > ".join(chosen), str(val)[:20])
            except Exception as e:
                last = "选原因出错: " + str(e)[:60]
            page.wait_for_timeout(800)
        return False, last
    # 单选
    radios = form.locator("[data-testid=beast-core-radio], [role=radio]")
    if radios.count():
        texts = [t.strip() for t in radios.all_inner_texts()]
        hit = best_match(path[-1], texts)
        if not hit:
            return False, "单选里没有「%s」, 能选的有: %s" % (path[-1], " / ".join(texts[:10]))
        r = radios.nth(texts.index(hit))
        r.click(timeout=5000)
        page.wait_for_timeout(400)
        return (True, hit) if _is_on(r) else (False, "点了「%s」但没选中" % hit)
    # 下拉
    sel = form.locator("[data-testid=beast-core-select-htmlInput]")
    if sel.count():
        sel.first.click(timeout=5000)
        page.wait_for_timeout(700)
        opts = page.locator("[role=option], [data-testid*=select-option], [data-testid*=option-item]")
        texts = [t.strip() for t in opts.all_inner_texts()] if opts.count() else []
        hit = best_match(path[-1], texts)
        if not hit:
            page.keyboard.press("Escape")
            return False, "下拉里没有「%s」, 能选的有: %s" % (path[-1], " / ".join(texts[:10]) or "空")
        opts.nth(texts.index(hit)).click(timeout=5000)
        page.wait_for_timeout(500)
        val = sel.first.input_value() if sel.count() else ""
        return (True, hit) if _norm(hit) in _norm(val) else (False, "选了「%s」但下拉框里显示「%s」" % (hit, val[:20]))
    return False, "表单上找不到选原因的地方(级联/下拉/单选都没有)"


def pick_check(page, form, want):
    """勾选说明项(运费申诉要勾一条). 文字近似匹配, 勾完确认真勾上了"""
    items = form.locator("[data-testid=beast-core-checkbox], [data-testid=beast-core-radio], [role=checkbox], [role=radio]")
    if not items.count():
        items = form.locator("label:has(input[type=checkbox]), label:has(input[type=radio])")
    if not items.count():
        return True, "表单上没有勾选项, 跳过"
    texts = [t.strip() for t in items.all_inner_texts()]
    hit = best_match(want, texts)
    if not hit:
        return False, "勾选项里没有「%s」, 有: %s" % (want[:20], " / ".join(x[:20] for x in texts[:8]))
    it = items.nth(texts.index(hit))
    if not _is_on(it):
        it.click(timeout=5000)
        page.wait_for_timeout(400)
    return (True, hit[:24]) if _is_on(it) else (False, "点了「%s」但没勾上" % hit[:20])


class AIDown(Exception):
    """DeepSeek 接口出错(没网/密钥/余额): 调用方退回按设置选"""


_CHOICE_SEL = {
    "cascader": "[data-testid=beast-core-cascader-htmlInput]",
    "radio": "[data-testid=beast-core-radio], [role=radio]",
    "check": "[data-testid=beast-core-checkbox], [role=checkbox]",
    "select": "[data-testid=beast-core-select-htmlInput]",
}


def _label_of(item):
    """表单一栏的标题: 先找标题元素(不是选项本身), 找不到用第一行"""
    try:
        labs = item.locator("[data-testid*=form-item-label], [class*=item-label], [class*=itemLabel], label")
        skip = ", ".join(_CHOICE_SEL.values())
        for i in range(min(labs.count(), 6)):
            el = labs.nth(i)
            if el.evaluate("(e, s) => !!(e.matches(s) || e.closest(s))", skip):
                continue
            t = el.inner_text().strip().lstrip("*＊ ").strip()
            if t:
                return t.split("\n")[0][:20]
    except Exception:
        pass
    for ln in _lines(item):
        t = ln.lstrip("*＊ ").strip()
        if t:
            return t[:20]
    return ""


def _choice_kind(scope):
    for k in ("cascader", "radio", "check", "select"):
        try:
            if scope.locator(_CHOICE_SEL[k]).count():
                return k
        except Exception:
            pass
    return ""


def choice_fields(form):
    """表单上要选的地方: [(标签, 类型, 范围)]. 认 beast-core 的 form-item; 一个都没有就把整张表单当一处"""
    out = []
    items = form.locator("[data-testid=beast-core-form-item]")
    try:
        n = items.count()
    except Exception:
        n = 0
    for i in range(n):
        it = items.nth(i)
        try:
            if not it.is_visible():
                continue
        except Exception:
            continue
        k = _choice_kind(it)
        if k:
            out.append((_label_of(it) or "申诉原因", k, it))
    if not out:
        k = _choice_kind(form)
        if k:
            out.append(("申诉原因", k, form))
    return out


def _idx(texts, t):
    """AI 选的文字在页面选项里是第几个(空白合并后完全一样才算)"""
    for i, x in enumerate(texts):
        if re.sub(r"\s+", " ", str(x or "")).strip() == t:
            return i
    return None


def _ai_one(page, label, kind, scope, ask):
    """让 AI 选一处. 返回 (成功?, 说明, [选过的])"""
    picks = []

    def _ask(field, opts, path=None):
        r = ask(field, opts, path or [])
        if r.get("err"):
            raise AIDown(r["err"])
        if r.get("ok"):
            picks.append({"field": field, "text": r["text"], "why": r.get("why") or "", "sure": r.get("sure")})
            say("  AI 选「%s」: %s (把握 %.0f%%) %s" % (field, r["text"][:30], (r.get("sure") or 0) * 100, r.get("why") or ""))
        return r

    if kind == "cascader":
        casc = scope.locator(_CHOICE_SEL["cascader"]).first
        step_pause(page)
        col0 = page.locator("[data-testid=beast-core-cascader-list-wrapper-0]")
        if not _visible(col0):
            casc.click(timeout=6000)
        if not _wait_visible(page, col0, 4000):
            return False, "「%s」点开后选项列表没出来" % label, picks
        chosen = []
        for lvl in range(4):
            col = page.locator("[data-testid=beast-core-cascader-list-wrapper-%d]" % lvl)
            if lvl and not _wait_visible(page, col, 1500):
                break
            opts = _lines(col)
            r = _ask(label + ("(第%d级)" % (lvl + 1) if lvl else ""), opts, chosen)
            if not r.get("ok"):
                page.keyboard.press("Escape")
                return False, "「%s」%s" % (label, r.get("why") or "AI 没选出来"), picks
            step_pause(page)
            col.first.get_by_text(r["text"], exact=True).first.click(timeout=5000)
            page.wait_for_timeout(600)
            chosen.append(r["text"])
        try:
            val = casc.input_value()
        except Exception:
            val = ""
        if not val:
            try:
                val = casc.evaluate("e => (e.closest('[data-testid*=cascader]') || e.parentElement).innerText")
            except Exception:
                val = ""
        if chosen and _norm(chosen[-1]) in _norm(val):
            return True, " > ".join(chosen), picks
        return False, "选了「%s」, 但框里显示「%s」" % (" > ".join(chosen), str(val)[:20]), picks

    if kind in ("radio", "check"):
        loc = scope.locator(_CHOICE_SEL[kind])
        texts = [t.strip() for t in loc.all_inner_texts()]
        r = _ask(label, texts)
        if not r.get("ok"):
            return False, "「%s」%s" % (label, r.get("why") or "AI 没选出来"), picks
        i = _idx(texts, r["text"])
        el = loc.nth(i) if i is not None else None
        if el is None:
            return False, "「%s」页面上找不到 AI 选的「%s」" % (label, r["text"][:20]), picks
        if not _is_on(el):
            step_pause(page)
            el.click(timeout=5000)
            page.wait_for_timeout(400)
        return (True, r["text"][:30], picks) if _is_on(el) else (False, "点了「%s」但没选上" % r["text"][:20], picks)

    if kind == "select":
        sel = scope.locator(_CHOICE_SEL["select"]).first
        step_pause(page)
        sel.click(timeout=5000)
        page.wait_for_timeout(700)
        opts = page.locator("[role=option], [data-testid*=select-option], [data-testid*=option-item]")
        texts = [t.strip() for t in opts.all_inner_texts()] if opts.count() else []
        r = _ask(label, texts)
        if not r.get("ok"):
            page.keyboard.press("Escape")
            return False, "「%s」%s" % (label, r.get("why") or "AI 没选出来"), picks
        i = _idx(texts, r["text"])
        if i is None:
            page.keyboard.press("Escape")
            return False, "「%s」页面上找不到 AI 选的「%s」" % (label, r["text"][:20]), picks
        step_pause(page)
        opts.nth(i).click(timeout=5000)
        page.wait_for_timeout(500)
        val = sel.input_value() or ""
        return (True, r["text"][:30], picks) if _norm(r["text"]) in _norm(val) else (
            False, "选了「%s」但框里显示「%s」" % (r["text"][:20], val[:20]), picks)
    return False, "不认识的选项类型", picks


def ai_pick_fields(page, form, ask):
    """把表单上每处要选的都交给 AI 选. 返回 (都选上了?, [问题], [选过的]).
    AI 接口出错时抛 AIDown, 调用方退回按设置选"""
    fields = choice_fields(form)
    if not fields:
        return False, ["表单上没找到要选的选项(级联/单选/勾选/下拉都没有)"], []
    say("  表单上要选的: %s" % " / ".join("%s(%s)" % (l, k) for l, k, _ in fields))
    problems, picks = [], []
    for label, kind, scope in fields:
        try:
            ok, why, p = _ai_one(page, label, kind, scope, ask)
        except AIDown:
            raise
        except Exception as e:
            ok, why, p = False, "「%s」选的时候出错: %s" % (label, str(e)[:50]), []
        picks += p
        if not ok:
            problems.append(why)
            say("  ! " + why)
    return not problems, problems, picks


def fill_amount(page, form, price):
    """填金额并回读; 先找数字框, 再找标签带「金额」的输入框"""
    want = "%g" % price
    box = form.locator("[data-testid=beast-core-inputNumber-htmlInput]")
    if not box.count():
        box = page.locator("[data-testid=beast-core-inputNumber-htmlInput]")
    if not box.count():
        box = form.locator("[data-testid=beast-core-form-item]").filter(has_text=re.compile("金额")).locator("input")
    if not box.count():
        return False, "找不到金额输入框"
    b = box.first
    for how in ("fill", "type"):
        try:
            b.click(timeout=5000)
            if how == "fill":
                b.fill(want)
            else:
                b.press("Control+A")
                b.press("Backspace")
                b.type(want, delay=60)
            b.press("Tab")
            page.wait_for_timeout(400)
            got = (b.input_value() or "").replace(",", "").replace("¥", "").strip()
            if got and abs(float(got) - float(price)) < 0.005:
                return True, want
        except Exception:
            got = ""
    return False, "填了 %s, 框里显示「%s」(可能超过上限被改了)" % (want, got)


def upload_pics(page, form, pics):
    """传凭证图; 传完看有没有报错. 找不到传图的地方算失败"""
    inp = form.locator("[data-testid=beast-core-upload-input]")
    if not inp.count():
        inp = page.locator("[data-testid=beast-core-upload-input]")
    if not inp.count():
        inp = form.locator("input[type=file]")
    if not inp.count():
        return False, "表单上找不到传图的地方"
    before = form.locator("img").count()
    try:
        inp.first.set_input_files(pics)
    except Exception as e:
        return False, "传图出错: " + str(e)[:60]
    page.wait_for_timeout(2500)
    err = form.get_by_text(re.compile("上传失败|格式不支持|格式错误|超过.{0,6}(限制|大小)|图片过大"))
    if err.count():
        return False, "页面提示: " + err.first.inner_text()[:30]
    after = form.locator("img").count()
    return True, "上传 %d 张凭证图%s" % (len(pics), "" if after > before else "(没看到缩略图, 提交前请留意)")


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
    # 2026-12 真数据: 过了申诉截止时间的工单 appealStatus 还是 1, 要看 appealCloseTime
    live = [r for r in keep if not complaint_expired(r)]
    if len(live) != len(keep):
        say("过了申诉截止时间的 %d 条不再处理" % (len(keep) - len(live)))
    rows = live
    if not rows:
        say("客诉列表 0 条(total=%s)" % total)
    else:
        say("客诉待申诉 %d 条 (total=%s)" % (len(rows), total))
    return rows


def complaint_expired(row, now=None):
    """负向体验工单过了申诉截止时间没有(appealCloseTime 毫秒/秒; 没有这个字段按没过期算)"""
    try:
        t = float(row.get("appealCloseTime") or 0)
    except (TypeError, ValueError):
        return False
    if t <= 0:
        return False
    if t < 1e12:
        t *= 1000
    return t <= (now if now is not None else time.time() * 1000)


def complaint_appeal_one(page, item, cfg, dry):
    """负向体验申诉: 列表「查看详情」-> 详情页「我要申诉」-> 表单(新标签页/弹窗/内联) -> 提交"""
    holder = {"pages": []}
    try:
        return _complaint_impl(page, item, cfg, dry, holder)
    except HumanCheck:
        holder["keep"] = True
        raise
    finally:
        if holder.get("keep"):
            say("  详情/表单页留着没关, 等你处理验证")
            holder["pages"] = []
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
        wait_human(detail, sn, "点我要申诉后")
        _shot_fail(detail, sn)
        raise RuntimeError("申诉表单没出现(自动点不动, 也没人手点)")
    wait_human(fp, sn, "打开申诉表单时")

    # ---- 3) 填单 ----
    scope = fp.locator("[data-testid=beast-core-modal-inner]")
    if not (scope.count() and scope.first.is_visible()):
        scope = fp.locator("body")

    want = a.get("complain_reason") or ""
    picked = False
    problems = []
    a["_picks"], a["_pick_src"] = [], "设置"
    # 3.1 单选
    radios = scope.locator("[data-testid=beast-core-radio]")
    opts = []
    try:
        opts = [t.strip() for t in radios.all_inner_texts() if t.strip()]
        if opts:
            say("  原因选项: %s" % opts[:6])
    except Exception:
        pass
    ai = a.get("_ai") or {}
    use_pick, why_not = ai_pick.want_pick(ai, dry)
    ai_done = False
    if opts and use_pick:
        # DeepSeek 按工单的问题类型和原因挑申诉原因; 拿不准就交给人
        r = ai_pick.choose(ai, ai_pick.complaint_case(item), "负向体验申诉", "申诉原因", opts, hint=want or None)
        if r.get("ok"):
            i = _idx(opts, r["text"])
            el = radios.nth(i) if i is not None else None
            if el is not None:
                step_pause(fp)
                el.click(timeout=5000)
                fp.wait_for_timeout(400)
            if el is not None and _is_on(el):
                picked = True
                a["_picks"], a["_pick_src"] = [{"field": "申诉原因", "text": r["text"], "why": r.get("why") or "",
                                               "sure": r.get("sure")}], "AI"
                say("  AI 选原因: %s (把握 %.0f%%) %s" % (r["text"][:30], (r.get("sure") or 0) * 100, r.get("why") or ""))
            else:
                problems.append("AI 选的原因「%s」没点上" % r["text"][:20])
            opts, ai_done = [], True      # 不再走下面按设置选
        elif r.get("err"):
            say("  AI 选原因没成功(%s), 按设置选" % r["err"])
        else:
            problems.append("AI 选项: 申诉原因" + (r.get("why") or "AI 没选出来"))
            say("  ! AI 拿不准申诉原因: " + (r.get("why") or ""))
            opts, ai_done = [], True
    elif opts and ai.get("api_key") and str(ai.get("pick", "1")) == "1":
        say("  原因按设置选(%s)" % why_not)
    try:
        if not opts:
            pass
        elif opts and want and any(want in o for o in opts):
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
    if not picked and not ai_done:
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
        if not problems:
            problems.append("申诉原因没选上")
    elif a["_pick_src"] == "设置":
        a["_picks"] = [{"field": "申诉原因", "text": want or "页面第一个", "why": "设置", "sure": None}]

    # 3.3 说明(有就填)
    try:
        ta = scope.locator("[data-testid=beast-core-textArea-htmlInput]")
        if not ta.count():
            ta = fp.locator("textarea")
        if ta.count():
            text = build_message(a.get("msg_complain") or "该负向体验与实际情况不符，商家已按平台规则履约，恳请核实撤销。",
                                 {"orderSn": str(item.get("orderSn") or ""), "goodsSpec": ""})
            step_pause(fp)
            ta.first.fill(text, timeout=6000)
            say("  ok 说明: " + text[:40])
        else:
            say("  (该表单没有申诉说明)")
    except Exception as e:
        say("  填说明失败: " + str(e)[:60])

    # 3.4 凭证(有就传)
    pic_ok = 0
    has_up = 0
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
                n = proof_thumbs(scope)
                warn = fp.get_by_text("请上传申诉凭证")
                if n > 0 and not warn.count():
                    pic_ok = 1
                    say("  ok 凭证图已上传(看到 %d 张缩略图)" % n)
                else:
                    say("  ! 没看到凭证缩略图, 图可能没被平台接收")
        elif shot:
            say("  (该表单没有凭证上传)")
    except Exception as e:
        say("  上传异常: " + str(e)[:60])
    if has_up and not pic_ok and proof_required(scope):
        problems.append("凭证图是必填, 但没看到传上去的缩略图")

    if problems:
        _shot_fail(fp, sn, "manual")
        msg = "；".join(problems)
        if dry:
            say("  [演练] 需人工处理: " + msg)
            return "manual"
        raise NeedManual("需人工处理, 没有提交: " + msg + ". 页面留着没关, 截图在 _tmp")

    _shot_fail(fp, sn, "dry" if dry else "before_submit")
    if dry:
        say("  [演练] 表单已填完%s, 未提交" % ("(含凭证图)" if pic_ok else ""))
        return "dry"

    step_pause(fp)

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
    checked = wait_human(fp, sn, "提交后")
    try:
        still = (fp.get_by_text("提交申请").count()
                 or fp.locator("[data-testid=beast-core-modal-inner]").count())
    except Exception:
        still = 0
    if still:
        _shot_fail(fp, sn)
        if checked:
            raise HumanCheck("验证做完了, 但表单还在, 没看到提交成功. 页面留着没关, 请看一眼: 没提交上就手动再点一次提交")
        say("  提交后表单仍在, 可能失败")
        return "fail"
    say("  ok 已提交")
    return "ok"


def proof_thumbs(scope):
    """「申诉凭证」那一栏里传上去的缩略图张数. 2026-12 真页面: 缩略图是 beast-core-thumbnail(背景图, 不是 img)"""
    try:
        item = scope.locator("[data-testid=beast-core-form-item]").filter(has_text="凭证")
        base = item.first if item.count() else scope
        n = base.locator("[data-testid=beast-core-thumbnail]").count()
        if n:
            return n
        return base.locator("img").evaluate_all(
            "els => els.filter(i => { const r = i.getBoundingClientRect(); return r.width >= 30 && r.height >= 30; }).length")
    except Exception:
        return 0


def proof_required(scope):
    """凭证那一栏标题前有 * = 必填"""
    try:
        item = scope.locator("[data-testid=beast-core-form-item]").filter(has_text="凭证")
        if not item.count():
            return False
        return bool(re.match(r"^\s*[*＊]", item.first.inner_text()))
    except Exception:
        return False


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


def probe_login(pass_id):
    """只带 Cookie 查一次店铺信息, 不需要浏览器.
    返回 (状态, 店铺): ok = 登录有效; dead = 平台说没登录 / 失效; unknown = 网络不通, 不知道"""
    import urllib.request
    if not pass_id:
        return "dead", None
    try:
        req = urllib.request.Request(
            BASE + "/earth/api/mallInfo/commonMallInfo",
            headers={"Cookie": "PASS_ID=" + str(pass_id), "Accept": "application/json",
                     "User-Agent": UA_WORKBENCH})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        say("[MALL] http 探测失败:", str(e)[:100])
        return "unknown", None
    res = (data or {}).get("result") or {}
    if not res.get("mall_id"):
        say("[MALL] http 未取到店铺:", json.dumps(data, ensure_ascii=False)[:160])
        return "dead", None
    return "ok", {"mall_id": res.get("mall_id"), "mall_name": res.get("mall_name") or ""}


def probe_mall_http(pass_id):
    """只带 Cookie 直接查店铺信息(原版同款 GET), 不需要浏览器"""
    return probe_login(pass_id)[1]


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
                try:
                    buf = loc.first.screenshot(type="jpeg", quality=80, timeout=10000)
                except Exception:
                    say("  截图区域截不了, 改截整个窗口")
                    buf = page.screenshot(type="jpeg", quality=80, full_page=False)
            else:
                say("  页面上没有截图区域 %s, 改截整个窗口" % selector)
                buf = page.screenshot(type="jpeg", quality=80, full_page=False)
        else:
            buf = page.screenshot(type="jpeg", quality=80, full_page=False)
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


def pick_message(a, kind, order_sn, spec, price, dry):
    """AI 话术能用就用 AI(按这一单的情况写), 否则用模板; 返回 (话术, 来源 AI/模板)"""
    tpl = a.get("msg_货款") if str(kind).startswith("货款") else a.get("msg_运费")
    ai = a.get("_ai") or {}
    use, why = ai_msg.want_ai(ai, dry)
    if use:
        case = a.get("_case") or {"fields": {}, "history": []}
        if str(ai.get("use_kefu", "1")).strip() == "1" and not case.get("chat"):
            case["chat"] = ai_msg.kefu_chat(order_sn, ai.get("kefu_port"), say)
        text, why = ai_msg.write(ai, case, kind, price, tpl, say)
        if text:
            return text, "AI"
        say("  AI 话术没用上(%s), 改用模板" % why)
    elif ai and why not in ("AI 话术没打开",):
        say("  话术用模板: " + why)
    return build_message(tpl, {"orderSn": order_sn, "goodsSpec": spec, "amount": price}), "模板"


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
              ("提醒", "wecom"), ("提醒", "feishu"),   # 提醒机器人地址里带密钥, 也只存本地
              ("AI话术", "api_key")}                   # DeepSeek 密钥只存本地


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


STEP_DELAY = (1.0, 3.0)   # 填单时每一步(选原因、勾选、填金额、写说明、传图、提交)之间随机等几秒


def set_step_delay(s):
    """[申诉] step_delay = 1,3 ; 写 0 = 只留很短的停顿(0.3~0.8 秒), 不建议"""
    global STEP_DELAY
    try:
        lo, hi = [float(x) for x in str(s).replace("，", ",").split(",")]
    except Exception:
        try:
            lo = hi = float(str(s).strip())
        except Exception:
            lo, hi = 1.0, 3.0
    if hi <= 0:
        lo, hi = 0.3, 0.8
    lo = max(0.3, min(lo, 20.0))
    hi = max(lo, min(hi, 30.0))
    STEP_DELAY = (lo, hi)
    return STEP_DELAY


def step_pause(page):
    """填单的两步之间: 在 STEP_DELAY 范围里随机停一下"""
    lo, hi = STEP_DELAY
    ms = int(random.uniform(lo, hi) * 1000)
    try:
        page.wait_for_timeout(ms)
    except Exception:
        time.sleep(ms / 1000.0)
    return ms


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


def _pager_disabled(el):
    try:
        if el.is_disabled():
            return True
        return bool(el.evaluate("e => e.getAttribute('aria-disabled') === 'true' || /disabled/i.test(e.className)"))
    except Exception:
        return True


def collect_appealable(page):
    """可申诉列表: 4 个子页签逐个点, 每个页签用 expect_response 精确绑定,
    这样每条订单都能确定它到底属于哪个队列"""
    pred_url = "auncel/mms/appeal/queryCanAppealInfoList"
    items, total = [], 0
    APPEAL_TOTALS.clear()
    APPEAL_SEEN.clear()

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
            fresh = True
            try:
                with page.expect_response(_is_list, timeout=15000) as info:
                    loc.first.click(timeout=6000)
                items, total = _merge_appeal_items(resp_json(info.value), items, total, tab)
            except PWTimeout:
                # 有些页签切换不会发请求(缓存), 退化为等待后读当前页
                fresh = False
                nap(page, 1500)
            say("页签 %s: +%d 条" % (tab, len(items) - before))
            # 该页签内翻页
            for _ in range(50):
                nxt = page.get_by_test_id("beast-core-pagination-next")
                if not nxt.count() or _pager_disabled(nxt.first):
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
        got = APPEAL_SEEN.get(tab, 0) + (0 if fresh else APPEAL_SEEN.get("", 0))
        want = APPEAL_TOTALS.get(tab)
        if want and got < want:
            say("  ! 页签 %s: 页面说有 %d 条, 只读到 %d 条(翻页没翻全, 请用「检查申诉页面」看一下翻页按钮)" % (tab, want, got))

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


APPEAL_TOTALS = {}   # 每个页签接口说的总数, 用来核对有没有读全
APPEAL_SEEN = {}     # 每个页签接口实际给了多少行(同一单两行也算两行)


def _merge_appeal_items(data, items, total, tab=""):
    res = (data or {}).get("result") or {}
    rows = (res.get("queryCanAppealInfoDetails")
            or res.get("queryCanAppealInfoList")
            or res.get("list") or [])
    t = res.get("total")
    if isinstance(t, int):
        total = max(total, t)
        if tab:
            APPEAL_TOTALS[tab] = max(APPEAL_TOTALS.get(tab, 0), t)
    if not rows and not items:
        say("列表返回: %s" % json.dumps(data, ensure_ascii=False)[:240])
    APPEAL_SEEN[tab] = APPEAL_SEEN.get(tab, 0) + len(rows)
    by_sn = {str(x.get("orderSn")): x for x in items}
    for r in rows:
        sn = str(r.get("orderSn") or "")
        old = by_sn.get(sn) if sn else None
        if old is not None:
            # 首屏先收下的单(不知道页签)后来在某个页签里又出现了: 补上页签.
            # 以前这里直接跳过, 结果首屏那一页的单全被当成「其他队列」藏起来了
            if tab and not old.get("_tab"):
                old["_tab"] = tab
            # 同一单既能申诉货款又能申诉运费时, 平台可能分两行给: 合成一行, 两种类型都记上
            more = [t for t in appeal_types(r) if t not in appeal_types(old)]
            if more:
                old["_types"] = appeal_types(old) + more
            continue
        try:
            r["_tab"] = tab
        except Exception:
            pass
        items.append(r)
        if sn:
            by_sn[sn] = r
    return items, total


def appeal_types(raw):
    """从这一单自己的数据里认它能申诉货款还是运费: 找值里写着「货款」「运费」的字段. 认不出返回空"""
    found = set()

    def walk(o, depth):
        if depth > 3:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if str(k).startswith("_"):
                    continue
                walk(v, depth + 1)
        elif isinstance(o, (list, tuple)):
            for v in o[:30]:
                walk(v, depth + 1)
        elif isinstance(o, str):
            if "货款" in o:
                found.add("货款")
            if "运费" in o:
                found.add("运费")

    walk(raw or {}, 0)
    for t in (raw or {}).get("_types") or []:
        found.add(t)
    return [t for t in ("货款", "运费") if t in found]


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

    wait_human(page, order_sn, "打开申诉表单时")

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
                or page.locator("[data-testid=beast-core-inputNumber-htmlInput]").count()
                or page.locator("[data-testid=beast-core-cascader-htmlInput]").count()
                or page.locator("textarea").count())
    if not has_form:
        say("  ! 没检测到申诉表单, 请先在浏览器里手动点开「发起申诉/维权申诉」")
        return "fail"

    # 每一步都要确认做成了; 有一步没成就不提交(以前会带着空原因/空金额/没图提交上去)
    is_freight = str(kind or "").startswith("运费")
    reason = (a.get("reason_freight_cascader") or "退货运费") if is_freight else (a.get("reason_goods") or "非以上申诉原因")
    problems = []
    form = scope if is_modal else page

    chk = a.get("reason_freight_check") or "消费者无理由退货，退货运费不应商家承担"
    a["_picks"], a["_pick_src"] = [], "设置"
    ai = a.get("_ai") or {}
    use_pick, why_not = ai_pick.want_pick(ai, dry)
    legacy = True
    if use_pick:
        if a.get("_case") is None:
            a["_case"] = {"fields": {}, "history": []}
        if str(ai.get("use_kefu", "1")).strip() == "1" and not a["_case"].get("chat"):
            a["_case"]["chat"] = ai_msg.kefu_chat(order_sn, ai.get("kefu_port"), say)
        if not ai_msg.case_has_facts(a["_case"]):
            use_pick = False
            say("  没读到这一单的售后原因, AI 没法判断, 选项按设置选")
    if use_pick:
        # DeepSeek 看表单上每处要选的选项, 按这一单的情况挑; 拿不准就交给人, 不猜
        def ask(field, opts, path):
            hint = reason if "原因" in field else (chk if is_freight else None)
            return ai_pick.choose(ai, a.get("_case"), kind, field, opts, path, hint=hint)
        try:
            okp, probs, picks = ai_pick_fields(page, form, ask)
            legacy = False
            a["_picks"], a["_pick_src"] = picks, "AI"
            if okp:
                say("  ok AI 选完了: " + "；".join("%s=%s" % (x["field"], x["text"][:16]) for x in picks))
            else:
                problems += ["AI 选项: " + x for x in probs]
        except AIDown as e:
            say("  AI 选选项没成功(%s), 按设置里的原因选" % e)
        except Exception as e:
            say("  AI 选选项出错(%s), 按设置里的原因选" % str(e)[:60])
    elif why_not and ai.get("api_key") and str(ai.get("pick", "1")) == "1":
        say("  选项按设置选(%s)" % why_not)

    if legacy:
        # 原因: 货款=「非以上申诉原因」; 运费=「退货运费」+ 勾选一条说明
        step_pause(page)
        okr, why = pick_reason(page, form, reason)
        say(("  ok 选原因: " if okr else "  ! 原因没选上: ") + why)
        if not okr:
            problems.append("申诉原因没选上(%s)" % why)
        elif is_freight:
            step_pause(page)
            okc, whyc = pick_check(page, form, chk)
            say(("  ok 勾选: " if okc else "  ! 勾选项没勾上: ") + whyc)
            if not okc:
                problems.append("说明勾选项没勾上(%s)" % whyc)
        a["_picks"] = [{"field": "申诉原因", "text": why if okr else "", "why": "设置", "sure": None}]

    # 金额
    want_amt = str(a.get("amount", "auto")).strip().lower()
    has_amt_box = bool(form.locator("[data-testid=beast-core-inputNumber-htmlInput]").count()
                       or page.locator("[data-testid=beast-core-inputNumber-htmlInput]").count())
    if not has_amt_box and (a.get("_other_queue") or (price is None and kind not in ("货款申诉", "运费申诉"))):
        say("  这张表单没有金额框")
    elif price is None and not str(kind or "").startswith("其他") and want_amt == "auto":
        problems.append("没拿到「%s」的可申诉金额上限(可在设置里把金额改成固定数)" % kind)
        say("  ! 金额: 没拿到可申诉上限, 不填")
    elif price is not None:
        step_pause(page)
        oka, whya = fill_amount(page, form, price)
        say(("  ok 金额=" if oka else "  ! 金额没填上: ") + whya)
        if not oka:
            problems.append("金额没填上(%s)" % whya)

    # 话术
    try:
        ta = form.locator("[data-testid=beast-core-textArea-htmlInput]")
        if not ta.count():
            ta = page.locator("[data-testid=beast-core-textArea-htmlInput]")
        if not ta.count():
            ta = form.locator("textarea")
        if ta.count():
            text, src = pick_message(a, kind, order_sn, spec, price, dry)
            a["_msg_src"], a["_msg_text"] = src, text
            step_pause(page)
            ta.first.fill(text)
            if (ta.first.input_value() or "").strip():
                if dry:
                    say("  ok 话术(%s): %s" % (src, text))   # 演练把整段写出来给你看
                else:
                    say("  ok 话术(%s): %s" % (src, text[:50]))
            else:
                problems.append("说明没填上")
        else:
            problems.append("找不到申诉说明输入框")
            say("  ! 没找到说明输入框")
    except Exception as e:
        problems.append("说明没填上")
        say("  话术填写失败: " + str(e)[:60])

    # 图(凭证)
    mode = str(a.get("pic_mode", "auto")).lower()
    if a.get("_no_pics"):
        say("  [演练] 这个队列不传凭证图(截图会带上列表里别人的订单)")
    elif mode != "none":
        pics = []
        try:
            if mode in ("folder", "local"):
                pics = pic_payloads(local_pics(order_sn, a.get("pic_dir") or "pics", int(a.get("pic_max") or 3)))
            if not pics:
                shot = a.get("_shot") or shot_payload(page, a.get("shot_selector") or "#pdd-app-skeleton-main-content")
                if shot:
                    pics = [shot]
        except Exception as e:
            say("  准备凭证图失败: " + str(e)[:60])
        if not pics:
            problems.append("没截到凭证图")
        else:
            step_pause(page)
            oku, whyu = upload_pics(page, form, pics)
            say(("  ok " if oku else "  ! 图没传上: ") + whyu)
            if not oku:
                problems.append("凭证图没传上(%s)" % whyu)

    if problems:
        _shot_fail(page, order_sn, "manual")
        msg = "；".join(problems)
        if dry:
            say("  [演练] 需人工处理: " + msg)
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            return "manual"
        raise NeedManual("需人工处理, 没有提交: " + msg + ". 页面留着没关, 截图在 _tmp")

    _shot_fail(page, order_sn, "dry" if dry else "before_submit")
    if dry:
        say("  [演练] 表单已填完, 未提交")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return "dry"

    step_pause(page)
    try:
        _submit_appeal(page, order_sn)
    except Exception as e:
        say("  提交按钮没找到: " + str(e)[:80])
        return "fail"
    # 平台常在点提交后弹验证: 先等人做完, 再判断有没有提交成功
    nap(page, 1500, 0.2)
    checked = wait_human(page, order_sn, "提交后")
    okd, why = verify_submitted(page, page.locator("[data-testid=beast-core-modal-inner]") if is_modal else None)
    if not okd and wait_human(page, order_sn, "提交后"):
        checked = True
        okd, why = verify_submitted(page, page.locator("[data-testid=beast-core-modal-inner]") if is_modal else None)
    if okd:
        say("  ok 已提交 (%s)" % why)
        return "ok"
    if checked:
        # 做完验证后没看到成功: 不自动再点提交(怕重复提交), 页面留着给你看
        ok3, why3 = (_verify_page_form(page, order_sn) if not is_modal else _verify_submitted(page, order_sn))
        if ok3:
            say("  ok 已提交 (%s)" % (why3 or "弹窗已关闭"))
            return "ok"
        _shot_fail(page, order_sn, "after_verify")
        raise HumanCheck("验证做完了, 但没看到提交成功. 页面留着没关, 请看一眼: 没提交上就手动再点一次提交")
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


def other_queue_dry(page, cfg, item, amount, order_sn, spec, tab):
    """订单赔偿/极速退款/极速换货 这三个队列还没在真页面上核对过: 只演练.
    点行内「发起申诉」, 让 AI 读表单、选选项、写说明, 把它会怎么填写进日志, 不提交"""
    a = cfg["appeal"]
    say("  [演练] 「%s」队列: 打开发起申诉表单, 让 AI 读一遍(不提交)" % tab)
    try:
        row = page.locator("tr", has_text=order_sn).first
        rtext = row.inner_text()
    except Exception:
        row, rtext = None, ""
    acts = row_actions(page, order_sn)
    if "发起申诉" not in acts:
        say("  行内没有「发起申诉」(动作: %s), 跳过" % (acts or "无"))
        return "probe"
    step_pause(page)
    try:
        row.get_by_text("发起申诉").first.click(timeout=8000)
    except Exception as e:
        say("  点「发起申诉」失败: " + str(e)[:60])
        return "probe"
    nap(page, 2500)
    wait_human(page, order_sn, "点发起申诉后")
    # 这一单的情况: 列表行 + 表单上写的(都先去掉个人信息), 再加上本机客服工作台里的聊天
    try:
        form_text = page.locator("[data-testid=beast-core-modal-inner]").first.inner_text()
    except Exception:
        form_text = ""
    # 列表行常是一整行「…，原因：…，补充描述：…」, 按逗号分号拆开再按标签认
    segs = re.split(r"[\n，,；;]", rtext + "\n" + form_text)
    case = ai_msg.parse_case("\n".join(segs))
    if not ai_msg.case_has_facts(case):
        # 认不出标签时, 把这一行(去掉订单号和按钮字)原样当问题描述给 AI 看; 发出去前会打码
        line = re.sub(r"\s+", " ", rtext.replace(order_sn, "")).strip()
        for w in acts:
            line = line.replace(w, "")
        if line.strip():
            case["fields"]["问题描述"] = line.strip()[:200]
    a["_case"] = case
    a["_check_list"] = {}
    a["_shot"] = None
    a["_no_pics"] = a["_other_queue"] = True
    try:
        res = appeal_fill_submit(page, cfg, item, amount, True, order_sn, spec, tab)
    finally:
        a["_no_pics"] = a["_other_queue"] = False
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    return res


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
            if ai_pick.want_pick(a.get("_ai") or {}, True)[0]:
                return other_queue_dry(page, cfg, item, amount, order_sn, spec, found_tab)
            probe_appeal_form(page, order_sn)
            say("  [演练] 这是「%s」队列(动作: %s), 不是货款/运费申诉" % (found_tab, row_actions(page, order_sn)))
            return "probe"
        raise RuntimeError("订单在「%s」队列, 不是「维权申诉」; 该队列暂未接入" % found_tab)

    # 1) 售后详情 -> 新标签页(原版同款)
    detail = enter_after_sales(page, order_sn)
    if detail is None:
        raise RuntimeError("售后详情没打开新标签页, 无法继续")
    work = detail
    keep = False
    try:
        wait_human(work, order_sn, "打开售后详情时")
        # 申诉说明要用 AI 写时, 先把这一单的退货原因和协商记录读下来(只读页面文字)
        a["_case"] = None
        _ai = a.get("_ai") or {}
        if _ai.get("api_key") and (str(_ai.get("enabled", "1")) == "1" or ai_pick.want_pick(_ai, dry)[0]):
            a["_case"] = ai_msg.read_case(work, say)
            f = a["_case"]["fields"]
            say("  读到售后情况: %s | 协商记录 %d 行" % (
                "、".join(k for k in f) or "没认出原因字段", len(a["_case"]["history"])))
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
        wait_human(work, order_sn, "点维权申诉后")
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
    except HumanCheck:
        keep = True
        raise
    finally:
        if keep:
            say("  售后详情页留着没关, 等你处理验证")
        else:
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
            set_verify_wait(cfg["appeal"].get("verify_wait"))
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
                except HumanCheck as e:
                    say("  ! 待人工验证: " + str(e))
                    say("这一轮先停下. 浏览器留着没关: 处理完验证、确认提交上了以后, 回到这里按回车再关闭")
                    try:
                        input()
                    except EOFError:
                        pass
                    break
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
    checked = wait_human(page, row.get("orderSn"), "举报提交后")

    if page.get_by_text("举报次数超过上限").count():
        say("  举报次数已达上限")
        return "limit"
    if msg:
        say("  接口返回: " + msg)
    if page.get_by_test_id("beast-core-modal-inner").filter(has_text="举报该评价").count():
        if checked:
            raise HumanCheck("验证做完了, 但举报弹窗还在, 没看到提交成功. 页面留着, 请看一眼")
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
            set_verify_wait(cfg["appeal"].get("verify_wait"))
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
                except HumanCheck as e:
                    say("  ! 待人工验证: " + str(e))
                    say("这一轮先停下. 浏览器留着没关: 处理完验证以后, 回到这里按回车再关闭")
                    try:
                        input()
                    except EOFError:
                        pass
                    return 0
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
