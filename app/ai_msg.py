# -*- coding: utf-8 -*-
"""AI 话术: 申诉前读这一单的退货原因/协商记录(和客服工作台里买家说的话), 交给 DeepSeek 写申诉说明.

几条底线:
- 发给 DeepSeek 之前先打码: 姓名、电话、地址、证件号、订单号、快递单号、长数字、微信/QQ、链接都换成 [xx]。
- 写出来的话术不合格(太短太长、带链接、带长数字、带打码标记)或接口出错, 一律回到原来的模板。
- 密钥只存 设置.local.ini(不进仓库), 界面上只显示「(已设置)」。
- 只用标准库, 不加依赖。
"""
import json
import random
import re
import urllib.parse
import urllib.request

DEFAULTS = {
    "enabled": "1",          # 1=演练时用 AI 写话术(没填密钥就自动用模板)
    "use_in_real": "0",      # 1=正式提交也用 AI 话术; 先演练看满意了再打开
    "share": "100",          # 正式提交里有百分之几的单用 AI, 其余用模板; 设 50 方便对比通过率
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-chat",
    "temperature": "0.4",
    "max_len": "200",
    "use_kefu": "1",         # 1=顺带去本机 AI 客服工作台查这单买家说过的话(工作台没开就跳过)
    "kefu_port": "19395",
    "api_key": "",
}

# 售后详情页上和「为什么退」有关的字段(只认这些标签, 别的字段不读)
CASE_LABELS = ["售后类型", "退款类型", "申请原因", "退款原因", "退货原因", "售后原因", "问题描述", "问题类型",
               "补充描述", "补充说明", "申请说明", "退款说明", "买家留言", "买家描述", "退款金额", "申请金额",
               "商品名称", "售后状态", "物流状态"]
HIST_HEADS = ["协商历史", "协商记录", "售后进度", "处理记录", "聊天记录"]
HIST_MAX_LINES = 40
HIST_MAX_CHARS = 1500


# ---------------- 打码 ----------------
_NAME_LABELS = r"(收货人|收件人|寄件人|联系人|买家姓名|买家昵称|昵称|姓名|用户名|旺旺)"
_ADDR_LABELS = r"(收货地址|退货地址|寄回地址|收件地址|详细地址|地址)"
_MASKS = [
    (re.compile(r"https?://\S+|www\.\S+", re.I), "[链接]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[邮箱]"),
    (re.compile(_ADDR_LABELS + r"\s*[:：]\s*[^\n]+"), r"\1：[地址]"),
    (re.compile(_NAME_LABELS + r"\s*[:：]\s*[^\s,，。;；]{1,16}"), r"\1：[姓名]"),
    (re.compile(_NAME_LABELS + r"\s+[\u4e00-\u9fa5·]{2,5}(?=[\s,，。;；]|$)"), r"\1 [姓名]"),
    (re.compile(r"(我叫|我是|本人是|本人叫|名字是|名字叫)(?![想要在因不买来从这那个学一的觉有没真已])[\u4e00-\u9fa5]{2,4}(?=[\s,，。.!！;；、])"), r"\1[姓名]"),
    (re.compile(r"(微信|微信号|vx|VX|Vx|wx|WX|qq|QQ|扣扣)\s*[:：号]?\s*[A-Za-z0-9_\-]{5,}"), r"\1[账号]"),
    (re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])"), "[证件号]"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[电话]"),
    (re.compile(r"(?<!\d)1\d{2}[\*＊]{3,6}\d{2,4}(?!\d)"), "[电话]"),
    (re.compile(r"(?<!\d)0\d{2,3}-?\d{7,8}(?!\d)"), "[电话]"),
    (re.compile(r"(?<!\d)\d{6}-\d{8,}(?!\d)"), "[订单号]"),
    (re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{1,4}\d{8,}(?![0-9])"), "[单号]"),
    (re.compile(r"\d{7,}"), "[数字]"),
    # 没带标签的地址: 「xx省/市/区/县 ... 路/街/号/小区/栋/单元/室」
    (re.compile(r"[一-龥A-Za-z0-9]{0,12}(省|自治区|市|区|县|镇|乡)[一-龥A-Za-z0-9#\-]{0,24}"
                r"(路|街|大道|巷|弄|村|号|小区|花园|栋|幢|单元|室|号楼)[一-龥A-Za-z0-9#\-]{0,12}"), "[地址]"),
]


def mask_pii(text):
    """把买家个人信息换成 [xx]; 金额、商品、原因这些保留"""
    s = str(text or "")
    for rx, rep in _MASKS:
        s = rx.sub(rep, s)
    return s


# ---------------- 读这一单的情况 ----------------
def parse_case(text):
    """从售后详情页的文字里挑出原因类字段和协商记录; 只按标签认, 不猜页面结构"""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in str(text or "").splitlines()]
    lines = [ln for ln in lines if ln]
    fields = {}
    for i, ln in enumerate(lines):
        for lab in CASE_LABELS:
            if lab in fields:
                continue
            m = re.match(r"^" + lab + r"\s*[:：]\s*(.+)$", ln) or re.match(r"^" + lab + r"\s+(\S.*)$", ln)
            if m:
                fields[lab] = m.group(1)[:200]
            elif ln.rstrip("：:") == lab and i + 1 < len(lines) and lines[i + 1] not in CASE_LABELS:
                fields[lab] = lines[i + 1][:200]
    hist = []
    for i, ln in enumerate(lines):
        if any(ln.startswith(hd) for hd in HIST_HEADS):
            size = 0
            for nxt in lines[i + 1:]:
                if len(hist) >= HIST_MAX_LINES or size + len(nxt) > HIST_MAX_CHARS:
                    break
                hist.append(nxt[:200])
                size += len(nxt)
            break
    return {"fields": fields, "history": hist}


def read_case(page, say=None):
    """售后详情页还开着的时候读; 读不到也不影响申诉(会用模板)"""
    try:
        text = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 30000)")
    except Exception as e:
        if say:
            say("  读售后详情文字失败: " + str(e)[:60])
        return {"fields": {}, "history": []}
    return parse_case(text)


def _local_get(url, timeout=3):
    """本机地址不走代理"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def kefu_chat(order_sn, port="19395", say=None):
    """去本机 AI 客服工作台(kefu-ai-local)查买家提到过这个订单号的售后消息; 工作台没开就返回空"""
    if not order_sn:
        return []
    try:
        url = "http://127.0.0.1:%d/aftersale/list?q=%s" % (int(port or 19395), urllib.parse.quote(str(order_sn)))
        d = _local_get(url)
    except Exception:
        return []
    items = ((d or {}).get("data") or {}).get("items") or []
    out = []
    for it in items:
        if str(it.get("order_no") or "") != str(order_sn) and str(order_sn) not in str(it.get("text") or ""):
            continue
        t = str(it.get("text") or "").strip()
        if t:
            out.append(("[%s] " % it["type_label"] if it.get("type_label") else "") + t[:300])
        if sum(len(x) for x in out) > 800:
            break
    if say and out:
        say("  客服工作台里找到这单买家消息 %d 条" % len(out))
    return out


def case_has_facts(case):
    f = (case or {}).get("fields") or {}
    keys = ("申请原因", "退款原因", "退货原因", "售后原因", "问题描述", "补充描述", "补充说明", "申请说明",
            "退款说明", "买家留言", "买家描述")
    return any(f.get(k) for k in keys) or bool((case or {}).get("history")) or bool((case or {}).get("chat"))


def case_text(case):
    """拼成给模型看的材料, 打码后返回"""
    parts = []
    for k, v in ((case or {}).get("fields") or {}).items():
        parts.append("%s：%s" % (k, v))
    if case.get("history"):
        parts.append("协商记录：\n" + "\n".join(case["history"]))
    if case.get("chat"):
        parts.append("买家在客服聊天里说的话：\n" + "\n".join(case["chat"]))
    return mask_pii("\n".join(parts))


# ---------------- 生成 ----------------
SYSTEM = ("你是拼多多店铺的售后专员，替商家写售后申诉说明，交给平台审核。要求：\n"
          "1. 只用下面给出的事实，不编造物流、检测、聊天内容，也不承诺赔偿；\n"
          "2. 针对买家的退货/退款原因，说明为什么这笔{what}不应由商家承担；\n"
          "3. 语气礼貌、客观，像真人写的，不要套话堆砌，不要分点，不要加标题；\n"
          "4. 不写买家姓名、电话、地址、订单号、单号等个人信息，材料里的 [xx] 是打过码的内容，不要照抄；\n"
          "5. 全文 {lo} 到 {hi} 个汉字，只输出申诉说明正文。")


def _what(kind):
    return "运费" if "运费" in str(kind or "") else "货款"


def build_prompt(case, kind, amount, template, hi):
    user = ["申诉类型：%s" % (kind or "货款申诉")]
    if amount not in (None, ""):
        user.append("申诉金额：%s 元" % amount)
    user.append("这一单的情况（已打码）：\n" + case_text(case))
    tpl = re.sub(r"\{[A-Za-z]+\}", "", str(template or "")).replace("|||", "\n")
    if tpl.strip():
        user.append("商家原来用的话术（只参考语气，不要照抄）：\n" + mask_pii(tpl.strip())[:400])
    lo = 30 if hi >= 60 else 10
    return [{"role": "system", "content": SYSTEM.format(what=_what(kind), lo=lo, hi=hi)},
            {"role": "user", "content": "\n\n".join(user)}]


def clean_output(text):
    s = str(text or "").strip()
    s = re.sub(r"^```\w*|```$", "", s).strip()
    s = re.sub(r"^(申诉说明|申诉理由|说明)\s*[:：]\s*", "", s)
    s = s.strip().strip("\"'“”「」").strip()
    s = re.sub(r"\s*\n\s*", "", s)
    return s


def check_output(text, hi):
    """不合格就返回原因; 合格返回空串"""
    if len(text) < 20:
        return "太短"
    if len(text) > hi + 20:
        return "超过 %d 字" % hi
    if re.search(r"https?://|www\.", text, re.I):
        return "带了链接"
    if re.search(r"\d{7,}", text):
        return "带了长数字"
    if re.search(r"\[(姓名|电话|地址|订单号|单号|数字|证件号|账号|链接|邮箱)\]", text):
        return "照抄了打码内容"
    return ""


def _post_json(url, body, key, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
                                 method="POST")
    host = urllib.parse.urlparse(url).hostname or ""
    opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))
              if host in ("127.0.0.1", "localhost") else urllib.request.build_opener())
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def call_model(ai, messages):
    base = str(ai.get("base_url") or DEFAULTS["base_url"]).rstrip("/")
    try:
        temp = float(ai.get("temperature") or 0.4)
    except ValueError:
        temp = 0.4
    body = {"model": ai.get("model") or DEFAULTS["model"], "messages": messages,
            "temperature": temp, "max_tokens": 600, "stream": False}
    d = _post_json(base + "/chat/completions", body, str(ai.get("api_key") or ""))
    return ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def _max_len(ai):
    try:
        return max(40, min(500, int(str(ai.get("max_len") or 200))))
    except ValueError:
        return 200


def want_ai(ai, dry, rnd=random.random):
    """这一单要不要用 AI: 返回 (要不要, 不要的原因)"""
    if not ai or str(ai.get("enabled", "1")).strip() != "1":
        return False, "AI 话术没打开"
    if not str(ai.get("api_key") or "").strip():
        return False, "没填 DeepSeek 密钥"
    if dry:
        return True, ""
    if str(ai.get("use_in_real", "0")).strip() != "1":
        return False, "正式提交还没打开 AI 话术"
    try:
        share = int(str(ai.get("share") or 100))
    except ValueError:
        share = 100
    if share < 100 and rnd() * 100 >= share:
        return False, "按比例这单用模板(对比用)"
    return True, ""


def write(ai, case, kind, amount, template, say=None):
    """返回 (话术, 失败原因); 失败时话术为空, 调用方用模板"""
    if not case_has_facts(case):
        return "", "没读到退货原因和协商记录"
    hi = _max_len(ai)
    try:
        out = clean_output(call_model(ai, build_prompt(case, kind, amount, template, hi)))
    except Exception as e:
        msg = str(e)
        if "401" in msg or "403" in msg:
            msg = "密钥不对或没有权限"
        elif "402" in msg:
            msg = "DeepSeek 账户余额不足"
        elif "timed out" in msg or "timeout" in msg.lower():
            msg = "DeepSeek 超时"
        return "", "接口出错: " + msg[:60]
    bad = check_output(out, hi)
    if bad:
        return "", "写出来的话术不合格(%s)" % bad
    return out, ""


def test(ai):
    """设置页「测一下」: 用一单编出来的情况调一次, 不碰店铺"""
    case = {"fields": {"售后类型": "退货退款", "退款原因": "不想要了/七天无理由", "补充描述": "买家说尺码偏小"},
            "history": ["买家申请退货退款", "商家同意退货", "买家已寄回，物流显示已签收"]}
    if not str(ai.get("api_key") or "").strip():
        return {"ok": False, "msg": "还没填 DeepSeek 密钥"}
    text, why = write(ai, case, "运费申诉", 8, "", None)
    if not text:
        return {"ok": False, "msg": why}
    return {"ok": True, "text": text}
