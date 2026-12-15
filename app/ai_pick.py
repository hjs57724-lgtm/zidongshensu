"""让 DeepSeek 看申诉表单上的选项, 按这一单的情况挑一个.

流程: 程序把页面上看得见的选项文字(原因级联的一列 / 单选 / 下拉 / 勾选项)编号交给 DeepSeek,
DeepSeek 只回编号、把握(0~1)和一句理由; 程序再核对编号确实是页面上的选项, 才去点.
拿不准(把握低于设置)、编号不对、回的不是 JSON —— 都不猜, 交给人处理.
接口出错(没网、密钥不对、余额不足)时, 调用方退回按设置里写的原因选, 跟以前一样.

发出去的只有: 售后类型/原因/协商记录(已去掉姓名电话地址订单号等, 见 ai_msg.mask_pii)和选项文字.
只用标准库.
"""
import json
import re

import ai_msg

PICK_DEFAULTS = {
    "pick": "1",            # 1 = 演练时让 AI 选申诉选项
    "pick_in_real": "0",    # 1 = 正式提交也让 AI 选
    "pick_sure": "0.6",     # AI 把握低于这个就交给人
}
MAX_OPTS = 40

SYSTEM = ("你是拼多多店铺的售后专员，帮商家在平台的申诉表单上选选项。规则：\n"
          "1. 只能从给出的编号里选一个，不能编新的选项；\n"
          "2. 按这一单的售后情况选最贴切的；选项和这一单都对不上、或信息不够判断，就回答 choice 为 null；\n"
          "3. 不要为了申诉通过选和事实不符的选项；\n"
          "4. 只回一行 JSON，不要别的字：{\"choice\": 编号或null, \"sure\": 0到1的小数, \"why\": \"一句话理由，30字以内\"}")


def want_pick(ai, dry):
    """这一单要不要让 AI 选: 返回 (要不要, 不要的原因)"""
    ai = ai or {}
    if str(ai.get("pick", PICK_DEFAULTS["pick"])).strip() != "1":
        return False, "AI 选选项没打开"
    if not str(ai.get("api_key") or "").strip():
        return False, "没填 DeepSeek 密钥"
    if not dry and str(ai.get("pick_in_real", "0")).strip() != "1":
        return False, "正式提交还没打开 AI 选选项"
    return True, ""


def min_sure(ai):
    try:
        v = float(str((ai or {}).get("pick_sure") or PICK_DEFAULTS["pick_sure"]))
    except ValueError:
        v = 0.6
    return max(0.3, min(0.95, v))


def clean_options(options):
    """页面选项 -> 发给模型的文字: 去空、去重、截短、去个人信息. 返回 [(页面原文, 发出去的文字)]"""
    out, seen = [], set()
    for o in options or []:
        t = re.sub(r"\s+", " ", str(o or "")).strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append((t, ai_msg.mask_pii(t)[:60]))
        if len(out) >= MAX_OPTS:
            break
    return out


def build_prompt(case, kind, field, opts, path=None, hint=None):
    lines = ["申诉类型：" + (kind or "售后申诉")]
    ct = ai_msg.case_text(case) if case else ""
    lines.append("这一单的情况：\n" + (ct or "（没读到）"))
    if path:
        lines.append("前面已经选了：" + " > ".join(path))
    if hint:
        lines.append("商家设置里平时选：" + ai_msg.mask_pii(str(hint))[:60] + "（仅供参考，以这一单的情况为准）")
    lines.append("现在要选的是「%s」，可选项：" % field)
    for i, (_raw, shown) in enumerate(opts, 1):
        lines.append("%d. %s" % (i, shown))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


def parse_answer(text):
    """模型回的文字 -> dict; 解析不了返回 None"""
    s = str(text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _why(d):
    w = ai_msg.mask_pii(re.sub(r"\s+", " ", str(d.get("why") or "")).strip())
    return re.sub(r"https?://\S+", "", w)[:40]


def choose(ai, case, kind, field, options, path=None, hint=None, say=None):
    """让模型从 options 里挑一个.
    返回 dict: ok(选中了) / text(页面上的原文) / why / sure / unsure(拿不准, 要人处理)
    / err(接口出错或没有材料可看, 调用方退回按设置选)"""
    opts = clean_options(options)
    if not opts:
        return {"ok": False, "unsure": True, "why": "页面上没有可选项"}
    if case is not None and not ai_msg.case_has_facts(case):
        # 没有材料可看: 不让 AI 瞎选, 退回按设置选(跟 AI 话术退回模板一样)
        return {"ok": False, "err": "没读到这一单的售后原因"}
    try:
        out = ai_msg.call_model(ai, build_prompt(case, kind, field, opts, path, hint))
    except Exception as e:
        msg = str(e)
        if "401" in msg or "403" in msg:
            msg = "密钥不对或没有权限"
        elif "402" in msg:
            msg = "DeepSeek 账户余额不足"
        elif "timed out" in msg or "timeout" in msg.lower():
            msg = "DeepSeek 超时"
        return {"ok": False, "err": "接口出错: " + msg[:60]}
    d = parse_answer(out)
    if d is None:
        return {"ok": False, "unsure": True, "why": "AI 回的不是规定格式"}
    why = _why(d)
    try:
        sure = float(d.get("sure"))
    except (TypeError, ValueError):
        sure = 0.0
    c = d.get("choice")
    if c is None or str(c).strip().lower() in ("", "null", "none"):
        return {"ok": False, "unsure": True, "why": "AI 说拿不准" + ("(%s)" % why if why else ""), "sure": sure}
    try:
        idx = int(str(c).strip())
    except ValueError:
        return {"ok": False, "unsure": True, "why": "AI 回的编号不对(%s)" % str(c)[:10]}
    if not 1 <= idx <= len(opts):
        return {"ok": False, "unsure": True, "why": "AI 回的编号 %d 不在 1~%d 里" % (idx, len(opts))}
    raw = opts[idx - 1][0]
    if sure < min_sure(ai):
        return {"ok": False, "unsure": True, "text": raw, "sure": sure,
                "why": "AI 想选「%s」但把握只有 %.0f%%(%s)" % (raw[:20], sure * 100, why or "没说理由")}
    return {"ok": True, "text": raw, "why": why, "sure": sure}


def complaint_case(item):
    """负向体验工单 -> 和售后单一样的 case 结构(只用工单类型/原因/商品名, 没有买家信息)"""
    it = item or {}
    f = {}
    for label, keys in (("问题类型", ("questionType", "ticketTypeDesc")), ("申请原因", ("questionReason", "firstViolationType")),
                        ("处罚类型", ("punishTypeDesc",)), ("商品名称", ("goodsName",))):
        for k in keys:
            v = str(it.get(k) or "").strip()
            if v:
                f[label] = ai_msg.mask_pii(v)[:120]
                break
    return {"fields": f, "history": []}


def test(ai):
    """设置页「测一下」: 用编出来的一单让 AI 选一次, 不碰店铺"""
    if not str((ai or {}).get("api_key") or "").strip():
        return {"ok": False, "msg": "还没填 DeepSeek 密钥"}
    case = {"fields": {"售后类型": "仅退款", "申请原因": "不想要了", "物流状态": "已签收"},
            "history": ["买家申请仅退款", "商品已签收, 买家未退货"]}
    r = choose(ai, case, "货款申诉", "申诉原因",
               ["商品已签收买家未退货", "买家恶意退款", "非以上申诉原因", "退货运费"], hint="非以上申诉原因")
    if r.get("ok"):
        return {"ok": True, "text": "选「%s」(把握 %.0f%%): %s" % (r["text"], r["sure"] * 100, r.get("why") or "")}
    return {"ok": False, "msg": r.get("err") or r.get("why") or "没选出来"}
