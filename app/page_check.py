# -*- coding: utf-8 -*-
"""
检查申诉页面: 拼多多后台改版后, 看自动申诉/举报每一步要找的按钮、输入框、接口还在不在.

只读:
  - 只点「切页签 / 打开详情 / 打开申诉表单 / 打开举报弹窗」这类只是打开看看的按钮;
  - 任何写着 提交 / 确定 / 确认 / 保存 / 发送 的按钮, 以及弹窗的「确定」按钮, 一律不点 (safe_click 会拒绝);
  - 打开的表单和弹窗看完就按 Esc / 右上角 × 关掉, 新开的标签页看完就关.
打码:
  - 不记买家名字、评价内容、聊天内容, 只记按钮文字、页签、输入框提示、表单标题这类界面文字;
  - 界面文字里出现的 4 位以上数字 (订单号、手机号、金额) 一律换成 9.
结果写成一个 txt, 发回来就能对照哪一步要改.
"""
import os, re, time

import pdd_ops as core

FORBID = re.compile(r"提交|确定|确认|保存|发送|发布|同意|撤销|删除|支付|付款")
SAFE_CLOSE = re.compile(r"^(取消|关闭|我知道了|知道了)$")


def mask(s, limit=24):
    s = re.sub(r"\s+", " ", str(s if s is not None else "")).strip()
    s = re.sub(r"\d{4,}", lambda m: "9" * len(m.group(0)), s)          # 订单号、手机号、金额
    s = re.sub(r"\d{3}\*{4}\d{4}|\d+\*{3,}\d*", "9**9", s)              # 平台打了星的手机号
    if len(s) > limit:
        s = s[:limit] + "…"
    return s


def clean_url(u):
    u = str(u or "")
    m = re.match(r"^(https?://[^/?#]+)?([^?#]*)", u)
    path = (m.group(2) if m else "") or "/"
    return re.sub(r"\d{5,}", lambda x: "9" * len(x.group(0)), path)


# ---------------- 页面上看得见的界面元素 (只取界面文字, 不取表格内容) ----------------
SNAP_JS = r"""(rootSel) => {
  const root = rootSel ? document.querySelector(rootSel) : document;
  const out = {title: document.title || '', testids: {}, buttons: {}, tabs: [], placeholders: [],
               labels: [], headers: [], rows: 0, modals: []};
  if (!root) return out;
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const txt = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const isModal = (el) => !!el.closest('[data-testid=beast-core-modal-inner],[role=dialog]');
  root.querySelectorAll('[data-testid]').forEach(el => {
    const k = el.getAttribute('data-testid'); out.testids[k] = (out.testids[k] || 0) + 1; });
  const btnSel = '[data-testid=beast-core-button],[data-testid=beast-core-button-link],button,[role=button],a[role=link]';
  root.querySelectorAll(btnSel).forEach(el => {
    if (!vis(el) || isModal(el)) return; const t = txt(el); if (!t || t.length > 20) return;
    out.buttons[t] = (out.buttons[t] || 0) + 1; });
  root.querySelectorAll('[role=tab],[data-testid*=tab-item],[data-testid*=tabs-item]').forEach(el => {
    const t = txt(el); if (t && t.length <= 20 && vis(el) && !out.tabs.includes(t)) out.tabs.push(t); });
  root.querySelectorAll('input[placeholder],textarea[placeholder]').forEach(el => {
    const t = el.getAttribute('placeholder'); if (t && vis(el) && !isModal(el) && !out.placeholders.includes(t)) out.placeholders.push(t); });
  root.querySelectorAll('[data-testid=beast-core-form-item]').forEach(el => {
    if (isModal(el)) return;
    const lab = el.querySelector('label,[data-testid*=label]');
    const t = (lab ? txt(lab) : '').slice(0, 20); const id = el.id || '';
    const k = (id ? '#' + id + ' ' : '') + t; if (k.trim() && !out.labels.includes(k)) out.labels.push(k); });
  root.querySelectorAll('th').forEach(el => { const t = txt(el); if (t && t.length <= 16 && !out.headers.includes(t)) out.headers.push(t); });
  out.rows = root.querySelectorAll('tbody tr').length;
  document.querySelectorAll('[data-testid=beast-core-modal-inner],[role=dialog],[data-testid*=drawer]').forEach(m => {
    if (!vis(m)) return;
    const head = m.querySelector('[data-testid*=modal-header],[data-testid*=title],h1,h2,h3,h4');
    const o = {title: head ? txt(head).slice(0, 30) : '', testid: m.getAttribute('data-testid') || m.getAttribute('role') || '',
               buttons: [], radios: [], labels: [], placeholders: [], fields: {}, testids: {}};
    m.querySelectorAll('[data-testid]').forEach(el => { const k = el.getAttribute('data-testid'); o.testids[k] = (o.testids[k] || 0) + 1; });
    m.querySelectorAll(btnSel).forEach(el => { const t = txt(el); if (t && t.length <= 20 && !o.buttons.includes(t)) o.buttons.push(t); });
    m.querySelectorAll('[data-testid=beast-core-radio],[role=radio]').forEach(el => { const t = txt(el); if (t && !o.radios.includes(t)) o.radios.push(t.slice(0, 30)); });
    m.querySelectorAll('[data-testid=beast-core-form-item] label,label').forEach(el => { const t = txt(el); if (t && t.length <= 20 && !o.labels.includes(t)) o.labels.push(t); });
    m.querySelectorAll('input[placeholder],textarea[placeholder]').forEach(el => { const t = el.getAttribute('placeholder'); if (t && !o.placeholders.includes(t)) o.placeholders.push(t); });
    m.querySelectorAll('input,textarea,select').forEach(el => { const k = el.tagName.toLowerCase() + (el.type ? ':' + el.type : ''); o.fields[k] = (o.fields[k] || 0) + 1; });
    out.modals.push(o);
  });
  return out;
}"""


def snapshot(page, root=None):
    try:
        return page.evaluate(SNAP_JS, root)
    except Exception as e:
        return {"error": str(e)[:80]}


# ---------------- 一项检查: 和 RPA 用同样的定位写法数个数 ----------------
def _loc(scope, kind, arg):
    if kind == "testid":
        return scope.locator("[data-testid=%s]" % arg)
    if kind == "css":
        return scope.locator(arg)
    if kind == "text":
        return scope.get_by_text(arg)
    if kind == "text_re":
        return scope.get_by_text(re.compile(arg))
    if kind == "btn":
        return scope.get_by_role("button", name=arg)
    if kind == "btn_re":
        return scope.get_by_role("button", name=re.compile(arg))
    if kind == "option_re":
        return scope.get_by_role("option", name=re.compile(arg))
    if kind == "placeholder":
        return scope.get_by_placeholder(arg)
    if kind == "link":
        return scope.locator("[data-testid=beast-core-button-link]").filter(has_text=arg)
    raise ValueError(kind)


class Report:
    def __init__(self, log=None):
        self.sections = []
        self.cur = None
        self.log = log or (lambda *_: None)

    def section(self, name, page=None, note=""):
        self.cur = {"name": name, "url": clean_url(page.url) if page is not None else "", "note": note,
                    "checks": [], "snaps": [], "apis": [], "notes": []}
        self.sections.append(self.cur)
        self.log("检查: " + name)
        return self.cur

    def check(self, step, what, scope, kind, arg, need=True):
        try:
            n = _loc(scope, kind, arg).count()
        except Exception as e:
            n = -1
            what += " (出错: %s)" % str(e)[:40]
        self.cur["checks"].append({"step": step, "what": what, "n": n, "need": need})
        return n

    def api(self, step, what, seen, key, need=True):
        n = sum(1 for u in seen if key in u)
        self.cur["checks"].append({"step": step, "what": "接口 " + what, "n": n, "need": need})
        return n

    def note(self, s):
        self.cur["notes"].append(s)
        self.log("  " + s)

    def snap(self, label, page, root=None):
        self.cur["snaps"].append((label, snapshot(page, root)))

    def apis(self, seen):
        for u in seen:
            p = clean_url(u)
            if p not in self.cur["apis"]:
                self.cur["apis"].append(p)


class ApiSpy:
    """记下页面发出的接口请求(只记路径), 用来对照 RPA 依赖的接口是否还在"""

    KEEP = ("queryCanAppealInfoList", "checkAppeal")   # 这几个接口另外记下返回的结构(打码后)

    def __init__(self, page):
        self.page, self.urls, self.bodies = page, [], {}
        self._fn = self._on

    def _on(self, r):
        try:
            if r.request.resource_type in ("xhr", "fetch"):
                self.urls.append(r.url)
                for k in self.KEEP:
                    if k in r.url:
                        try:
                            self.bodies.setdefault(k, []).append(r.json())
                        except Exception:
                            pass
        except Exception:
            pass

    def __enter__(self):
        self.page.on("response", self._fn)
        return self

    def __exit__(self, *a):
        try:
            self.page.remove_listener("response", self._fn)
        except Exception:
            pass

    def since(self, i):
        return self.urls[i:]


# ---------------- 接口返回的结构: 只记字段名、类型, 和写着「货款 / 运费」的值 ----------------
def json_shape(o, depth=0, path="", out=None, limit=80):
    """字段路径 -> 类型. 列表只看第一项. 不记值(值另外用 type_values 看)"""
    out = [] if out is None else out
    if len(out) >= limit or depth > 5:
        return out
    if isinstance(o, dict):
        for k, v in list(o.items())[:40]:
            pth = (path + "." + str(k)) if path else str(k)
            if isinstance(v, (dict, list)):
                out.append("%s: %s" % (pth, "对象" if isinstance(v, dict) else "列表(%d)" % len(v)))
                json_shape(v, depth + 1, pth, out, limit)
            else:
                out.append("%s: %s" % (pth, type(v).__name__))
    elif isinstance(o, list) and o:
        json_shape(o[0], depth + 1, path + "[0]", out, limit)
    return out


def type_values(o, depth=0, path="", out=None):
    """找值里写着「货款」「运费」的短字段(只看前 5 条记录, 20 个字以内, 不记买家留言之类的长文字), 值打码后记下"""
    out = {} if out is None else out
    if depth > 6 or len(out) > 40:
        return out
    if isinstance(o, dict):
        for k, v in o.items():
            type_values(v, depth + 1, (path + "." + str(k)) if path else str(k), out)
    elif isinstance(o, list):
        for i, v in enumerate(o[:5]):
            type_values(v, depth + 1, path + "[]", out)
    elif isinstance(o, str) and len(o) <= 20 and re.search("货款|运费", o):
        vs = out.setdefault(path, [])
        m = mask(o, 30)
        if m not in vs and len(vs) < 6:
            vs.append(m)
    return out


def note_bodies(rep, spy, key, what):
    bs = spy.bodies.get(key) or []
    if not bs:
        rep.note("%s: 没抓到返回内容" % what)
        return
    b = bs[-1]
    rep.note("%s 的返回结构(只有字段名, 共抓到 %d 次):" % (what, len(bs)))
    for line in json_shape(b):
        rep.note("    " + line)
    tv = type_values(b)
    if tv:
        rep.note("%s 里写着货款/运费的字段(打码):" % what)
        for k, vs in tv.items():
            rep.note("    %s = %s" % (k, " | ".join(vs)))
    else:
        rep.note("%s 里没有哪个值写着「货款」或「运费」" % what)
    for b in bs:
        try:
            r = b.get("result") or {}
            if "total" in r:
                rep.note("%s 的 total = %s, 这一页 %s 条" % (what, r.get("total"), len(
                    r.get("queryCanAppealInfoDetails") or r.get("queryCanAppealInfoList") or r.get("list") or [])))
        except Exception:
            pass


# 列表的总数文字和翻页控件
PAGER_JS = r"""() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const txt = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const out = {total: [], pager: [], size: [], kinds: []};
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) {
    const t = (w.currentNode.nodeValue || '').trim();
    if (/共\s*\d+\s*(条|项|个|单)/.test(t) && t.length < 30 && !out.total.includes(t)) out.total.push(t);
    if (/^(货款|运费)/.test(t) && t.length < 16 && vis(w.currentNode.parentElement) && !out.kinds.includes(t)) out.kinds.push(t);
  }
  document.querySelectorAll('[data-testid*=pagination],[class*=pagination i],[class*=pager i]').forEach(e => {
    if (!vis(e)) return;
    const k = (e.getAttribute('data-testid') || e.className.toString().slice(0, 40)) +
      (e.disabled || e.getAttribute('aria-disabled') === 'true' || /disabled/i.test(e.className) ? ' [灰]' : '');
    if (!out.pager.includes(k) && out.pager.length < 25) out.pager.push(k);
  });
  document.querySelectorAll('[data-testid*=pagination] [data-testid*=select],[class*=pagination i] [class*=select i]').forEach(e => {
    const t = txt(e); if (t && !out.size.includes(t)) out.size.push(t.slice(0, 20)); });
  return out;
}"""


# 表单逐项描述: 每一栏叫什么、用的什么控件; 另外看 iframe / shadow DOM
FORM_JS = r"""(rootSel) => {
  const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const txt = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const roots = rootSel ? Array.from(document.querySelectorAll(rootSel)).filter(vis) : [];
  const root = roots.length ? roots[roots.length - 1] : document.body;
  const out = {items: [], iframes: [], shadow: 0, files: [], numbers: [], hints: []};
  let items = Array.from(root.querySelectorAll('[data-testid=beast-core-form-item]'));
  if (!items.length) items = Array.from(root.querySelectorAll('[class*=form-item i],[class*=formItem i]'));
  items.slice(0, 20).forEach(it => {
    if (!vis(it)) return;
    const lab = it.querySelector('label,[data-testid*=label],[class*=label i]');
    const ids = {}; it.querySelectorAll('[data-testid]').forEach(e => { const k = e.getAttribute('data-testid'); ids[k] = (ids[k] || 0) + 1; });
    const ctl = [];
    it.querySelectorAll('input,textarea,select,[role=combobox],[role=listbox],[role=radio],[role=checkbox],[contenteditable=true]').forEach(e => {
      const d = e.tagName.toLowerCase() + (e.type ? ':' + e.type : '') + (e.getAttribute('role') ? '[' + e.getAttribute('role') + ']' : '') +
        (e.readOnly ? '(只读)' : '') + (e.disabled ? '(灰)' : '') + (vis(e) ? '' : '(隐藏)');
      if (!ctl.includes(d)) ctl.push(d); });
    const opts = [];
    it.querySelectorAll('[data-testid=beast-core-checkbox],[data-testid=beast-core-radio],[role=radio],[role=checkbox],label').forEach(e => {
      const t = txt(e); if (t && t.length < 60 && !opts.includes(t)) opts.push(t); });
    out.items.push({label: lab ? txt(lab).slice(0, 24) : '', testids: Object.keys(ids).slice(0, 12), controls: ctl.slice(0, 8), options: opts.slice(0, 10),
      hint: txt(it).slice(0, 80)});
  });
  document.querySelectorAll('iframe').forEach(f => {
    const u = (f.getAttribute('src') || '').split('?')[0]; out.iframes.push((u || '(无地址)').slice(0, 80) + (vis(f) ? '' : ' (隐藏)')); });
  document.querySelectorAll('*').forEach(e => { if (e.shadowRoot) out.shadow++; });
  root.querySelectorAll('input[type=file]').forEach(e => out.files.push({testid: e.getAttribute('data-testid') || '',
    accept: e.getAttribute('accept') || '', multiple: !!e.multiple, visible: vis(e),
    area: txt(e.closest('[data-testid*=upload],[class*=upload i]') || e.parentElement).slice(0, 40)}));
  root.querySelectorAll('[data-testid=beast-core-inputNumber-htmlInput],input[type=number],input[inputmode=decimal],input[inputmode=numeric]').forEach(e => out.numbers.push({
    testid: e.getAttribute('data-testid') || '', type: e.type, placeholder: e.getAttribute('placeholder') || '',
    max: e.getAttribute('max') || e.getAttribute('aria-valuemax') || '', readonly: e.readOnly, disabled: e.disabled}));
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) { const t = (w.currentNode.nodeValue || '').trim();
    if (/最多|最高|上限|可申诉|不超过|金额/.test(t) && t.length < 50 && !out.hints.includes(t)) out.hints.push(t); }
  return out;
}"""


def note_case_labels(rep, page):
    """AI 话术要读的字段在不在详情页上: 只记标签名和有没有内容, 不记内容"""
    import ai_msg
    try:
        text = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 30000)")
    except Exception as e:
        rep.note("AI 话术: 读详情页文字失败 " + str(e)[:40])
        return
    case = ai_msg.parse_case(text)
    got = [k for k in ai_msg.CASE_LABELS if case["fields"].get(k)]
    heads = [hd for hd in ai_msg.HIST_HEADS if hd in text]
    rep.note("AI 话术要读的字段: 认出 %s; 记录类标题: %s (协商记录读到 %d 行); 只记名字不记内容" % (
        "、".join(got) or "一个都没认出 ← AI 话术会退回模板", "、".join(heads) or "没有", len(case["history"])))


def note_form(rep, fp, root=None):
    try:
        d = fp.evaluate(FORM_JS, root)
    except Exception as e:
        rep.note("表单逐项描述没读到: " + str(e)[:60])
        return
    rep.note("表单逐项(栏名 | 控件 | data-testid | 可选项):")
    for it in d.get("items") or []:
        rep.note("    「%s」 | %s | %s | %s" % (mask(it.get("label"), 24) or "(无栏名)", " ".join(it.get("controls") or []) or "-",
                                         " ".join(it.get("testids") or []) or "-",
                                         " / ".join(mask(x, 30) for x in it.get("options") or []) or "-"))
    if not d.get("items"):
        rep.note("    (没找到 form-item, 表单可能整个换了写法)")
    for f in d.get("files") or []:
        rep.note("传图控件: testid=%s accept=%s 多张=%s 看得见=%s 旁边文字=%s" % (
            f.get("testid") or "-", f.get("accept") or "-", f.get("multiple"), f.get("visible"), mask(f.get("area"), 40)))
    if not d.get("files"):
        rep.note("传图控件: 表单里没有 input[type=file]")
    for n in d.get("numbers") or []:
        rep.note("金额框: testid=%s type=%s 提示字=%s max=%s 只读=%s 灰=%s" % (
            n.get("testid") or "-", n.get("type"), mask(n.get("placeholder"), 20) or "-", n.get("max") or "-",
            n.get("readonly"), n.get("disabled")))
    if not d.get("numbers"):
        rep.note("金额框: 没找到数字输入框")
    if d.get("hints"):
        rep.note("金额相关的提示文字: " + " / ".join(mask(x, 40) for x in d["hints"][:6]))
    rep.note("页面里的 iframe: %s; 用 shadow DOM 的元素: %d 个" % (
        " / ".join(d.get("iframes") or []) or "没有", d.get("shadow") or 0))


def safe_click(loc, why, log=None):
    """只点「打开看看」的按钮. 提交/确定/确认类一律拒绝"""
    el = loc.first
    try:
        info = el.evaluate("e => ({t: (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim(),"
                           " id: e.getAttribute('data-testid') || ''})")
    except Exception:
        info = {"t": "", "id": ""}
    t, tid = info.get("t", ""), info.get("id", "")
    if "ok-button" in tid or FORBID.search(t):
        raise RuntimeError("安全保护: 不点「%s」" % mask(t, 12))
    el.click(timeout=6000)
    if log:
        log("  点开: " + why)
    return True


def close_overlays(page):
    """关掉弹窗: × -> 取消/关闭 -> Esc. 绝不点确定"""
    for _ in range(3):
        try:
            modals = page.locator("[data-testid=beast-core-modal-inner]")
            if not (modals.count() and modals.first.is_visible()):
                page.keyboard.press("Escape")
                return
            x = modals.first.locator("[data-testid=beast-core-modal-icon-close]")
            if x.count():
                x.first.click(timeout=3000)
            else:
                b = modals.first.get_by_role("button", name=SAFE_CLOSE)
                if b.count():
                    b.first.click(timeout=3000)
                else:
                    page.keyboard.press("Escape")
            core.nap(page, 500, 0.2)
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass


def _close_new_pages(ctx, keep):
    for p in list(ctx.pages):
        if p not in keep:
            try:
                p.close()
            except Exception:
                pass


def _wait_any(page, kind, arg, tries=10, ms=600):
    for _ in range(tries):
        try:
            if _loc(page, kind, arg).count():
                return True
        except Exception:
            pass
        core.nap(page, ms, 0.1)
    return False


def _open_maybe_popup(page, loc, why, log, timeout=9000):
    """点一下, 新标签页打开就返回新页, 否则返回原页"""
    try:
        with page.expect_popup(timeout=timeout) as pi:
            safe_click(loc, why, log)
        np = pi.value
        try:
            np.wait_for_load_state("domcontentloaded", timeout=20000)
        except Exception:
            pass
        return np, True
    except RuntimeError:
        raise
    except Exception:
        return page, False


# ---------------- 1. 售后申诉 (货款 / 运费申诉) ----------------
def check_appeals(page, rep, open_forms, log):
    ctx = page.context
    keep = list(ctx.pages)
    with ApiSpy(page) as spy:
        page.goto(core.APPEAL_LIST_URL, wait_until="domcontentloaded")
        core.nap(page, 3500, 0.1)
        rep.section("售后申诉列表", page, "货款申诉 / 运费申诉 从这里开始")
        S = "读可申诉列表"
        for tab in core.APPEAL_TABS:
            rep.check(S, "子页签「%s」" % tab, page, "text_re", "^" + tab, need=(tab == "维权申诉"))
        rep.check("按订单号找行", "订单号输入框(提示字「请输入」)", page, "placeholder", "请输入")
        rep.check("按订单号找行", "「查询」按钮", page, "btn_re", "^查询$")
        rep.check(S, "翻页「下一页」", page, "testid", "beast-core-pagination-next", need=False)
        rep.check("按订单号找行", "表格行 <tr>", page, "css", "tr")
        rep.check("按订单号找行", "行内链接按钮 (data-testid=beast-core-button-link)", page, "testid",
                  "beast-core-button-link")
        rep.api(S, "queryCanAppealInfoList (可申诉列表)", spy.urls, "auncel/mms/appeal/queryCanAppealInfoList")
        rep.snap("首屏", page)
        try:
            pg = page.evaluate(PAGER_JS)
            rep.note("列表上写的总数: " + (" / ".join(pg.get("total") or []) or "没找到「共 N 条」这样的字"))
            rep.note("翻页控件: " + (" / ".join(pg.get("pager") or []) or "没找到"))
            if pg.get("size"):
                rep.note("每页条数选择: " + " / ".join(pg["size"]))
            rep.note("列表上以「货款/运费」开头的文字(可能是类型页签或筛选): " + (" / ".join(pg.get("kinds") or []) or "没有"))
        except Exception as e:
            rep.note("总数和翻页没读到: " + str(e)[:50])
        per_tab = []
        for tab in core.APPEAL_TABS:
            loc = page.get_by_text(re.compile("^" + tab))
            if not loc.count():
                continue
            i = len(spy.urls)
            try:
                safe_click(loc, "子页签 " + tab, log)
            except Exception as e:
                rep.note("子页签「%s」点不动: %s" % (tab, str(e)[:50]))
                continue
            core.nap(page, 1800, 0.1)
            got = any("queryCanAppealInfoList" in u for u in spy.since(i))
            links = []
            try:
                for t in page.locator("tr [data-testid=beast-core-button-link]").all_inner_texts():
                    t = t.strip()
                    if t and t not in links:
                        links.append(t)
            except Exception:
                pass
            try:
                tot = " / ".join(page.evaluate(PAGER_JS).get("total") or []) or "无"
            except Exception:
                tot = "?"
            nxt = page.locator("[data-testid=beast-core-pagination-next]")
            nxt_s = "没有"
            if nxt.count():
                try:
                    nxt_s = "灰" if core._pager_disabled(nxt.first) else "能点"
                except Exception:
                    nxt_s = "?"
            per_tab.append("「%s」: %d 行, 总数文字 %s, 下一页 %s, 列表接口%s, 行内按钮 %s" % (
                tab, page.locator("tbody tr").count(), tot, nxt_s, "有" if got else "没发",
                "、".join(mask(x, 10) for x in links) or "无"))
        for s in per_tab:
            rep.note(s)
        note_bodies(rep, spy, "queryCanAppealInfoList", "可申诉列表接口")

        # 维权申诉: 售后详情(新标签页) -> 维权申诉 -> 表单
        loc = page.get_by_text(re.compile("^维权申诉"))
        if loc.count():
            try:
                safe_click(loc, "子页签 维权申诉", log)
                core.nap(page, 1500, 0.1)
            except Exception:
                pass
        rows = page.locator("tr").filter(has=page.locator("[data-testid=beast-core-button-link]",
                                                          has_text="售后详情"))
        rep.check("进售后详情", "行内「售后详情」", page, "link", "售后详情")
        if not rows.count():
            rep.note("「维权申诉」页签里没有带「售后详情」的单子, 后面的详情页和表单这次看不到")
        rep.apis(spy.urls)
    if rows.count():
        link = rows.first.locator("[data-testid=beast-core-button-link]", has_text="售后详情")
        detail, popup = _open_maybe_popup(page, link, "售后详情", log, 15000)
        with ApiSpy(detail) as spy2:
            rep.section("售后详情页", detail, "原来是在新标签页打开" + ("" if popup else "; 这次没有新开标签页 ← 变了"))
            _wait_any(detail, "text", "维权申诉", 12, 700)
            rep.cur["checks"].append({"step": "进售后详情", "what": "点「售后详情」新开标签页",
                                      "n": 1 if popup else 0, "need": True})
            nb = rep.check("点维权申诉", "「维权申诉」按钮 (按钮)", detail, "btn", "维权申诉", need=False)
            nt = rep.check("点维权申诉", "「维权申诉」文字", detail, "text", "维权申诉")
            rep.check("截图凭证", "截图区域 #pdd-app-skeleton-main-content", detail, "css",
                      "#pdd-app-skeleton-main-content", need=False)
            rep.snap("详情页", detail)
            note_case_labels(rep, detail)
            if open_forms and (nb or nt):
                i = len(spy2.urls)
                tgt = detail.get_by_role("button", name="维权申诉")
                if not (tgt.count() and tgt.first.is_visible()):
                    tgt = detail.get_by_text("维权申诉")
                try:
                    safe_click(tgt, "维权申诉 (只打开表单, 不提交)", log)
                    core.nap(detail, 2500, 0.1)
                    rep.api("点维权申诉", "checkAppeal (可申诉额度)", spy2.since(i), "mercury/appeal/checkAppeal")
                    _form_appeal(detail, rep)
                    note_bodies(rep, spy2, "checkAppeal", "checkAppeal(可申诉额度)接口")
                except Exception as e:
                    rep.note("打开维权申诉表单失败: " + str(e)[:60])
                close_overlays(detail)
            rep.apis(spy2.urls)
        _close_new_pages(ctx, keep)

    # 其他队列(极速退款等)的「发起申诉」: 只看表单长什么样
    if open_forms:
        for tab in [t for t in core.APPEAL_TABS if t != "维权申诉"]:
            try:
                loc = page.get_by_text(re.compile("^" + tab))
                if not loc.count():
                    continue
                safe_click(loc, "子页签 " + tab, log)
                core.nap(page, 1500, 0.1)
                row = page.locator("tr").filter(has=page.get_by_text("发起申诉"))
                if not row.count():
                    continue
                rep.section("「%s」的发起申诉表单" % tab, page, "演练时会打开看看, 目前还不自动提交")
                fp, _ = _open_maybe_popup(page, row.first.get_by_text("发起申诉"), "发起申诉 (只看表单)", log, 5000)
                core.nap(fp, 2000, 0.1)
                rep.snap("表单", fp)
                rep.check("发起申诉", "说明输入框", fp, "testid", "beast-core-textArea-htmlInput", need=False)
                rep.check("发起申诉", "金额输入框", fp, "testid", "beast-core-inputNumber-htmlInput", need=False)
                close_overlays(fp)
                _close_new_pages(ctx, keep)
                break   # 看一个就够
            except Exception as e:
                rep.note("发起申诉表单没看成: " + str(e)[:60])
                _close_new_pages(ctx, keep)


def _form_appeal(fp, rep):
    S = "填申诉表单"
    modal_ok = fp.locator("[data-testid=beast-core-modal-ok-button]")
    has_field = (fp.locator("[data-testid=beast-core-textArea-htmlInput]").count()
                 or fp.locator("[data-testid=beast-core-inputNumber-htmlInput]").count()
                 or fp.locator("[data-testid=beast-core-cascader-htmlInput]").count())
    if modal_ok.count() and not has_field:
        rep.note("点维权申诉后先弹出了一个提示框(RPA 会点它的确定再填单), 这里没点, 只记下它的内容")
        rep.snap("提示框", fp)
        return
    rep.section("维权申诉表单", fp, "只打开看, 没有填, 没有提交")
    rep.check(S, "表单在弹窗里 (modal-body)", fp, "testid", "beast-core-modal-body", need=False)
    nc = rep.check(S, "申诉原因级联框 (cascader-htmlInput)", fp, "testid", "beast-core-cascader-htmlInput")
    if nc:
        try:
            fp.locator("[data-testid=beast-core-cascader-htmlInput]").first.click(timeout=5000)
            core.nap(fp, 900, 0.1)
        except Exception:
            pass
        rep.check(S, "级联下拉第一列 (cascader-list-wrapper-0)", fp, "testid", "beast-core-cascader-list-wrapper-0")
        try:
            w = fp.locator("[data-testid=beast-core-cascader-list-wrapper-0]")
            if w.count():
                opts = [mask(t, 16) for t in w.first.inner_text().split("\n") if t.strip()][:12]
                rep.note("申诉原因第一列: " + " / ".join(opts))
                # 点开「退货运费」看下面还有没有第二级(点选项只是展开, 不提交)
                fr = w.first.get_by_text(re.compile("运费"))
                if fr.count():
                    safe_click(fr, "原因「%s」(只展开看第二级)" % mask(fr.first.inner_text(), 12))
                    core.nap(fp, 900, 0.1)
                    w1 = fp.locator("[data-testid=beast-core-cascader-list-wrapper-1]")
                    if w1.count() and w1.first.is_visible():
                        o1 = [mask(t, 20) for t in w1.first.inner_text().split("\n") if t.strip()][:12]
                        rep.note("「运费」下面还有第二级: " + " / ".join(o1))
                    else:
                        rep.note("「运费」下面没有第二级")
                    try:
                        rep.note("原因框里现在显示: " + mask(fp.locator("[data-testid=beast-core-cascader-htmlInput]").first.input_value(), 30))
                    except Exception:
                        pass
                    rep.snap("选了运费原因后", fp)
                else:
                    rep.note("第一列里没有带「运费」的原因")
        except Exception as e:
            rep.note("展开原因列表出错: " + str(e)[:50])
    else:
        rep.note("没有级联框, 看看原因是不是改成了单选/下拉:")
        for kind, arg, what in (("testid", "beast-core-select-htmlInput", "下拉框 select-htmlInput"),
                                ("testid", "beast-core-radio", "单选 beast-core-radio"),
                                ("css", "[role=radio]", "单选 role=radio"),
                                ("css", "[role=combobox]", "下拉 role=combobox")):
            rep.check(S, what, fp, kind, arg, need=False)
    rep.check(S, "货款原因「非以上申诉原因」", fp, "text", "非以上申诉原因")
    rep.check(S, "运费原因「退货运费」", fp, "text", "退货运费", need=False)
    rep.check(S, "金额输入框 (inputNumber-htmlInput)", fp, "testid", "beast-core-inputNumber-htmlInput")
    rep.check(S, "说明输入框 (textArea-htmlInput)", fp, "testid", "beast-core-textArea-htmlInput")
    rep.check(S, "传图 (upload-input)", fp, "testid", "beast-core-upload-input")
    n = 0
    for name in ("提交申诉", "确认提交", "提交", "确定"):
        n += rep.check("提交(这里不点)", "按钮「%s」" % name, fp, "btn_re", "^" + name + "$", need=False)
    rep.check("提交(这里不点)", "弹窗确定 (modal-ok-button)", fp, "testid", "beast-core-modal-ok-button", need=False)
    if not n and not fp.locator("[data-testid=beast-core-modal-ok-button]").count():
        rep.cur["checks"].append({"step": "提交(这里不点)", "what": "任一提交按钮", "n": 0, "need": True})
    rep.check(S, "勾选项 (checkbox)", fp, "css", "[data-testid=beast-core-checkbox], [role=checkbox], input[type=checkbox]", need=False)
    rep.snap("表单", fp)
    note_form(rep, fp, "[data-testid=beast-core-modal-body],[role=dialog]")
    try:
        fp.keyboard.press("Escape")
    except Exception:
        pass


# ---------------- 2. 负向体验申诉 (客诉申诉) ----------------
def check_complaints(page, rep, open_forms, log):
    ctx = page.context
    keep = list(ctx.pages)
    with ApiSpy(page) as spy:
        page.goto(core.COMPLAIN_URL, wait_until="domcontentloaded")
        core.nap(page, 3500, 0.1)
        rep.section("负向体验申诉列表", page)
        S = "筛「可申诉」"
        rep.check(S, "状态筛选 (form-item#status)", page, "css", "[data-testid=beast-core-form-item]#status")
        rep.check(S, "状态下拉 (beast-core-select)", page, "css",
                  "[data-testid=beast-core-form-item]#status [data-testid=beast-core-select]", need=False)
        rep.check(S, "状态下拉输入 (select-htmlInput)", page, "css",
                  "[data-testid=beast-core-form-item]#status [data-testid=beast-core-select-htmlInput]", need=False)
        sel = page.locator("[data-testid=beast-core-form-item]#status [data-testid=beast-core-select]")
        if not sel.count():
            sel = page.locator("[data-testid=beast-core-form-item]#status [data-testid=beast-core-select-htmlInput]")
        if sel.count():
            try:
                sel.first.click(timeout=5000)
                core.nap(page, 900, 0.1)
                rep.check(S, "下拉里的「可申诉」(选项)", page, "option_re", "可申诉", need=False)
                rep.check(S, "下拉里的「可申诉」(文字)", page, "text_re", "^可申诉$")
                try:
                    opts = [mask(t, 12) for t in page.get_by_role("option").all_inner_texts() if t.strip()][:12]
                    if opts:
                        rep.note("状态下拉选项: " + " / ".join(opts))
                except Exception:
                    pass
                page.keyboard.press("Escape")
            except Exception as e:
                rep.note("状态下拉打不开: " + str(e)[:50])
        rep.check(S, "「查询」按钮", page, "css", "[data-testid=beast-core-button]:has-text('查询')")
        rep.check("找工单行", "翻页「下一页」", page, "testid", "beast-core-pagination-next", need=False)
        rep.check("找工单行", "行内「查看详情」", page, "link", "查看详情")
        rep.api("读工单列表", "colombo/tuju/appealList (工单列表)", spy.urls, "colombo/tuju/appealList")
        rep.snap("列表", page)
        rep.apis(spy.urls)
    row = page.locator("tr").filter(has=page.locator("[data-testid=beast-core-button-link]", has_text="查看详情"))
    if not row.count():
        rep.note("列表里没有带「查看详情」的工单, 详情页和表单这次看不到")
        return
    detail, popup = _open_maybe_popup(page, row.first.get_by_text("查看详情"), "查看详情", log, 12000)
    rep.section("负向体验工单详情", detail, "原来是新标签页" + ("" if popup else "; 这次没新开 ← 可能变了"))
    _wait_any(detail, "text", "我要申诉", 12, 700)
    n = rep.check("点我要申诉", "「我要申诉」", detail, "text", "我要申诉")
    if not n:
        rep.note("这张工单可能已经申诉过或过期了, 没有「我要申诉」不一定是改版")
    rep.snap("详情页", detail)
    if open_forms and n:
        try:
            fp, pop = _open_maybe_popup(detail, detail.get_by_text("我要申诉"), "我要申诉 (只打开表单)", log, 9000)
            core.nap(fp, 2000, 0.1)
            where = "新标签页" if pop else ("弹窗" if fp.locator("[data-testid=beast-core-modal-inner]").count() else "当前页")
            rep.section("负向体验申诉表单", fp, "表单开在%s; 只打开看, 没有提交" % where)
            S = "填负向申诉表单"
            rep.check(S, "「申诉原因」字样", fp, "text", "申诉原因", need=False)
            nr = rep.check(S, "原因单选 (beast-core-radio)", fp, "testid", "beast-core-radio", need=False)
            nc = rep.check(S, "原因级联 (cascader-htmlInput)", fp, "testid", "beast-core-cascader-htmlInput", need=False)
            ns = rep.check(S, "原因下拉 (select-htmlInput)", fp, "testid", "beast-core-select-htmlInput", need=False)
            if not (nr or nc or ns):
                rep.cur["checks"].append({"step": S, "what": "任一种原因选择框", "n": 0, "need": True})
            nt = rep.check(S, "说明框 (textArea-htmlInput)", fp, "testid", "beast-core-textArea-htmlInput", need=False)
            nt2 = rep.check(S, "说明框 (textarea)", fp, "css", "textarea", need=False)
            if not (nt or nt2):
                rep.cur["checks"].append({"step": S, "what": "说明输入框", "n": 0, "need": True})
            rep.check(S, "「上传图片」", fp, "text", "上传图片", need=False)
            rep.check(S, "传图 (upload-input)", fp, "testid", "beast-core-upload-input", need=False)
            b1 = rep.check("提交(这里不点)", "「提交申请」等按钮", fp, "btn_re", "提交申请|^提交$|提交$|确定", need=False)
            b2 = rep.check("提交(这里不点)", "弹窗确定 (modal-ok-button)", fp, "testid", "beast-core-modal-ok-button",
                           need=False)
            if not (b1 or b2):
                rep.cur["checks"].append({"step": "提交(这里不点)", "what": "任一提交按钮", "n": 0, "need": True})
            rep.snap("表单", fp)
            close_overlays(fp)
        except Exception as e:
            rep.note("打开负向申诉表单失败: " + str(e)[:60])
    _close_new_pages(ctx, keep)


# ---------------- 3. 评价管理 (差评举报 / 差评申诉 / 评价回复) ----------------
def check_reviews(page, rep, open_forms, log, cfg):
    r = cfg.get("report") or {}
    days = str(r.get("days") or "90").strip()
    scores = [s.strip() for s in str(r.get("scores") or "1,2").split(",") if s.strip()]
    actions = [("举报", "举报该评价", "差评举报 / 差评申诉"), ("回复", "回复", "评价回复")]
    with ApiSpy(page) as spy:
        page.goto(core.EVAL_URL, wait_until="domcontentloaded")
        core.nap(page, 3500, 0.1)
        rep.section("评价管理", page, "差评举报、差评申诉、评价回复都在这页")
        S = "筛选差评"
        if days.isdigit():
            rep.check(S, "时间筛选「近%s天」" % days, page, "text_re", "^近%d天$" % int(days), need=False)
        try:
            near = sorted({t.strip() for t in page.get_by_text(re.compile(r"^近\d+天$")).all_inner_texts()})
            rep.note("页面上的时间筛选: " + (" / ".join(near) or "一个「近N天」都没有"))
        except Exception:
            pass
        for s in scores:
            rep.check(S, "评分筛选「%s星」" % s, page, "text_re", "^%s星$" % s, need=False)
        q = rep.check("读评价列表", "「查询」按钮", page, "btn_re", "^查询$", need=False)
        if not q:
            rep.check("读评价列表", "「查询/搜索」按钮", page, "btn_re", "查询|搜索")
        rep.check("读评价列表", "翻页「下一页」", page, "testid", "beast-core-pagination-next", need=False)
        rep.api("读评价列表", "saturn/reviews/list (评价列表)", spy.urls, "saturn/reviews/list")
        for act, _dlg, use in actions:
            rep.check("找评价行", "行内「%s」(%s用)" % (act, use), page, "link", act, need=False)
        try:
            links = []
            for t in page.locator("[data-testid=beast-core-button-link]").all_inner_texts():
                t = t.strip()
                if t and len(t) <= 10 and t not in links:
                    links.append(t)
            rep.note("评价行里的按钮: " + ("、".join(mask(x, 10) for x in links) or "无"))
        except Exception:
            pass
        rep.snap("列表", page)
        rep.apis(spy.urls)
    if not open_forms:
        return
    for act, dlg, use in actions:
        try:
            links = page.locator("[data-testid=beast-core-button-link]").filter(has_text=re.compile("^%s$" % act))
            if not links.count():
                continue
            safe_click(links, "%s 弹窗 (只看, 不提交)" % act, log)
            modal = page.locator("[data-testid=beast-core-modal-inner]").filter(has_text=dlg)
            try:
                modal.first.wait_for(state="visible", timeout=8000)
            except Exception:
                pass
            rep.section("「%s」弹窗" % act, page, use + " 用; 只打开看, 没有填, 没有提交")
            S = "填%s弹窗" % act
            n = rep.check(S, "弹窗 (标题含「%s」)" % dlg, page, "css",
                          "[data-testid=beast-core-modal-inner]:has-text('%s')" % dlg)
            if n:
                m = modal.first
                if act == "举报":
                    rep.check(S, "举报类型单选 (beast-core-radio)", m, "testid", "beast-core-radio")
                    try:
                        rep.note("举报类型: " + " / ".join(mask(t, 16) for t in
                                 m.locator("[data-testid=beast-core-radio]").all_inner_texts() if t.strip()))
                    except Exception:
                        pass
                rep.check(S, "描述框 (textArea-htmlInput)", m, "testid", "beast-core-textArea-htmlInput")
                rep.check("提交(这里不点)", "弹窗确定 (modal-ok-button)", m, "testid", "beast-core-modal-ok-button")
                rep.check("关弹窗", "右上角 × (modal-icon-close)", m, "testid", "beast-core-modal-icon-close", need=False)
            rep.snap("弹窗", page)
            close_overlays(page)
            core.nap(page, 600, 0.1)
        except Exception as e:
            rep.note("「%s」弹窗没看成: %s" % (act, str(e)[:60]))
            close_overlays(page)


# ---------------- 汇总 + 写文件 ----------------
def _fmt_snap(label, s):
    out = ["  ·页面元素(%s)" % label]
    if s.get("error"):
        return out + ["    读不到: " + s["error"]]
    if s.get("tabs"):
        out.append("    页签: " + " / ".join(mask(x, 12) for x in s["tabs"][:20]))
    if s.get("buttons"):
        out.append("    按钮: " + "、".join("%s×%d" % (mask(k, 12), v) if v > 1 else mask(k, 12)
                                          for k, v in list(s["buttons"].items())[:40]))
    if s.get("placeholders"):
        out.append("    输入框提示: " + " / ".join(mask(x, 16) for x in s["placeholders"][:12]))
    if s.get("labels"):
        out.append("    筛选项: " + " / ".join(mask(x, 20) for x in s["labels"][:16]))
    if s.get("headers"):
        out.append("    表头: " + " / ".join(mask(x, 10) for x in s["headers"][:16]))
    out.append("    表格行数: %s" % s.get("rows", 0))
    tids = sorted((s.get("testids") or {}).items(), key=lambda kv: (-kv[1], kv[0]))[:60]
    if tids:
        out.append("    data-testid: " + ", ".join("%s×%d" % (k[:48], v) for k, v in tids))
    for m in s.get("modals") or []:
        out.append("    弹窗「%s」(%s)" % (mask(m.get("title"), 20), m.get("testid", "")))
        for k, name in (("buttons", "按钮"), ("radios", "单选"), ("labels", "标签"), ("placeholders", "输入提示")):
            if m.get(k):
                out.append("      %s: %s" % (name, " / ".join(mask(x, 16) for x in m[k][:16])))
        if m.get("fields"):
            out.append("      输入控件: " + ", ".join("%s×%d" % kv for kv in m["fields"].items()))
        mt = sorted((m.get("testids") or {}).items(), key=lambda kv: (-kv[1], kv[0]))[:40]
        if mt:
            out.append("      data-testid: " + ", ".join("%s×%d" % (k[:48], v) for k, v in mt))
    return out


def render(rep, meta):
    L = ["申诉页结构检查  " + meta.get("at", ""),
         "已打码: 4 位以上的数字(订单号、手机号、金额)都换成了 9; 不记买家名字、评价和聊天内容.",
         "只读: 只打开页签、详情、表单和弹窗看了看, 没有填, 没有点任何提交/确定.",
         "打开表单看: " + ("是" if meta.get("open_forms") else "否(只看列表页)"),
         "登录: " + meta.get("login", "?"), ""]
    bad, good = [], []
    for sec in rep.sections:
        for c in sec["checks"]:
            if c["need"] and c["n"] <= 0:
                bad.append("✘ [%s] %s · %s 没找到" % (sec["name"], c["step"], c["what"]))
    steps_bad = {(s["name"], c["step"]) for s in rep.sections for c in s["checks"] if c["need"] and c["n"] <= 0}
    for sec in rep.sections:
        for c in sec["checks"]:
            k = (sec["name"], c["step"])
            if k not in steps_bad and "%s · %s" % k not in good:
                good.append("%s · %s" % k)
    L.append("==== 结论 ====")
    if bad:
        L.append("这些是自动申诉/举报要用、但页面上没找到的(对应步骤很可能会失败):")
        L += ["  " + x for x in bad]
    else:
        L.append("自动申诉/举报要用的元素都找到了.")
    if good:
        L.append("看起来没变的步骤: " + "；".join(good))
    L.append("")
    L.append("==== 详细 ====")
    for sec in rep.sections:
        L.append("")
        L.append("【%s】 %s" % (sec["name"], sec["url"]))
        if sec["note"]:
            L.append("  说明: " + sec["note"])
        for c in sec["checks"]:
            mark = "✔" if c["n"] > 0 else ("✘" if c["need"] else "·")
            cnt = ("有 %d 个" % c["n"]) if c["n"] > 0 else ("出错" if c["n"] < 0 else "没有")
            L.append("  %s %s · %s : %s%s" % (mark, c["step"], c["what"], cnt, "" if c["need"] else " (可选)"))
        for n in sec["notes"]:
            L.append("  - " + n)
        for label, s in sec["snaps"]:
            L += _fmt_snap(label, s)
        if sec["apis"]:
            L.append("  ·这一页发出的接口: " + ", ".join(sec["apis"][:40]))
    L.append("")
    L.append("说明: ✔ 找到; ✘ 必需的没找到; · 可选的没有(换一种写法能用, 不一定是坏了).")
    return "\n".join(L) + "\n"


def run(page, cfg, out_dir, open_forms=True, log=None, parts=("appeals", "complaints", "reviews")):
    log = log or core.say
    rep = Report(log)
    meta = {"at": time.strftime("%Y-%m-%d %H:%M"), "open_forms": open_forms}
    try:
        meta["login"] = "已登录" if core.check_login(page) else "没登录(结果不可信, 先登录再检查)"
    except Exception as e:
        meta["login"] = "检查登录出错: " + str(e)[:40]
    for name, fn in (("appeals", lambda: check_appeals(page, rep, open_forms, log)),
                     ("complaints", lambda: check_complaints(page, rep, open_forms, log)),
                     ("reviews", lambda: check_reviews(page, rep, open_forms, log, cfg))):
        if name not in parts:
            continue
        try:
            fn()
        except Exception as e:
            if rep.cur is None:
                rep.section(name, page)
            rep.note("这一部分中途出错: %s" % str(e)[:100])
        try:
            close_overlays(page)
        except Exception:
            pass
    os.makedirs(out_dir, exist_ok=True)
    fname = "申诉页结构_%s.txt" % time.strftime("%Y%m%d_%H%M")
    path = os.path.join(out_dir, fname)
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write(render(rep, meta))
    bad = sum(1 for s in rep.sections for c in s["checks"] if c["need"] and c["n"] <= 0)
    log("检查完成: %s (必需元素缺 %d 项)" % (fname, bad))
    return {"ok": True, "name": fname, "path": path, "missing": bad}
