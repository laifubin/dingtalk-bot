# -*- coding: utf-8 -*-
"""私聊请假 OA 创建：固定口令解析 + 草稿/确认两步提交。

口令格式（私聊自己发）：
    /请假 <类型> <时间范围> [代理人<姓名>] [事由<文本>] [图<文件路径>]

例：
    /请假 事假 今天14:00-15:00 代理人李四
    /请假 年假 下周三 代理人李四 事由身体不适
    /请假 事假 2026-12-10 09:00-12:00 代理人李四 图D:\\x\\证明.png

流程：
    1) 解析口令 -> 结构化参数
    2) 相对时间换算（今天/明天/下周三/X月X日）为具体日期
    3) 只给日期未给时段 -> 整个工作日（工作时间段）
    4) 按工作时间拆分时段，调服务端 leave-duration 算时长（权威）
    5) 组装草稿（部门/职位/类型/入职日期/代理人/事由/图片）
    6) 私聊回草稿摘要，owner 回「确认/提交」才真正 create-instance
"""
import datetime as _dt
import json
import os
import re

import bot as g

try:
    import dws_direct as _dws_direct
except Exception:
    _dws_direct = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG = g.CFG
OL = CFG.get("oa_leave") or {}

CMD = OL.get("command", "/请假")
USAGE = f"{CMD} <类型> <时间范围> [代理人<姓名>] [事由<文本>] [图<文件路径>]"
CONFIRM_WORDS = tuple(OL.get("confirm_words", ["确认", "提交", "确定"]))
CANCEL_WORDS = tuple(OL.get("cancel_words", ["取消", "算了"]))
HIRE_DATE = str(OL.get("hire_date", "2020-01-01"))
DEFAULT_REASON = str(OL.get("default_reason", "有事请假"))
DEFAULT_AGENT = str(OL.get("default_agent", "同事"))
PROCESS_CODE = str(OL.get("process_code", "<填写流程Code>"))
# 工作时间段（用于只给日期时的默认全天，以及时长拆分展示）
WORK_SLOTS = OL.get("work_slots", [["09:00", "12:00"], ["13:30", "18:30"]])
DRAFT_FILE = os.path.join(BASE_DIR, OL.get("draft_file", "oa_leave_draft.json"))
PENDING_FILE = os.path.join(BASE_DIR, OL.get("pending_file", "oa_leave_pending.json"))

# 控件 id 与请假类型编码均来自本地 config.oa_leave（form-schema / leave-types），
# 源码不写任何真实流程标识；未配置时用通用占位符，运行时需按实际 OA 表单填写。
_FIELD_IDS = OL.get("field_ids") or {}


def _field_id(key, fallback):
    return str(_FIELD_IDS.get(key) or fallback)


ID_DEPT = _field_id("dept", "DepartmentField_example")
ID_POSITION = _field_id("position", "TextField_example")
ID_HOLIDAY = _field_id("holiday", "DDHolidayField-example")
ID_HIRE = _field_id("hire", "DDDateField_example")
ID_AGENT = _field_id("agent", "InnerContactField_example")
ID_REASON = _field_id("reason", "请假事由")
ID_PHOTO = _field_id("photo", "图片")

# 请假类型中文 -> leaveCode / leaveViewUnit（来自 leave-types，配置驱动）
_LEAVE_TYPES_CFG = OL.get("leave_types") or {}
LEAVE_TYPES = {
    name: (str(val[0]), str(val[1])) if isinstance(val, (list, tuple)) and len(val) >= 2
    else (str(val), "hour")
    for name, val in _LEAVE_TYPES_CFG.items()
}

_WEEK_CN = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
}
# 时段词 -> 工作时段。只在用户没给具体起止时间时自动补。
_PERIOD_SLOTS = {
    "早上": ("09:00", "12:00"),
    "早晨": ("09:00", "12:00"),
    "上午": ("09:00", "12:00"),
    "下午": ("13:30", "18:30"),
    "傍晚": ("17:30", "18:30"),
}
# 这些词能识别，但不在工作时间内，需明确提示而不是算 0 小时。
_NON_WORK_PERIODS = ("中午", "晚上", "夜里")
_PERIOD_WORDS = tuple(_PERIOD_SLOTS) + _NON_WORK_PERIODS
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _dws_json(args, timeout=60):
    """Run dws command, return parsed JSON stdout.

    必须用 list 参数 + shell=False：Windows 上 dws 是 .cmd shim，若用
    shell=True 手动拼字符串，--request JSON 里的双引号会被 cmd.exe 吃掉，
    变成 {processCode: ...} 导致「invalid character 'p'」解析失败。
    Python 在 Windows 可直接以 list 执行 .cmd 并正确传参（已实测）。
    """
    import shutil
    import subprocess
    full = list(args) + ["--format", "json"]
    if _dws_direct is not None:
        qcfg = CFG.get("query") or {}
        cmd, kw, _ = _dws_direct.build_cmd(
            full,
            scope=str(qcfg.get("dws_direct_scope", "read") or "read"),
            node_override=str(qcfg.get("dws_direct_node", "") or ""),
            js_override=str(qcfg.get("dws_direct_js", "") or ""),
            legacy_list=True,
        )
    else:
        cmd, kw = [shutil.which("dws") or "dws"] + full, {}
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout, **kw)
    if proc.returncode != 0:
        # dws 的业务校验错误常在 stdout 的 JSON 里，stderr 可能为空。
        # 只取 stderr 会得到 `dws rc=3: ` 这种无法诊断的信息。
        detail = ((proc.stderr or "") + (proc.stdout or "")).strip()
        if proc.stderr and proc.stdout:
            detail = f"{proc.stderr.strip()}\n{proc.stdout.strip()}"
        raise RuntimeError(f"dws rc={proc.returncode}: {detail[:2000]}")
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# 1) 口令解析
# ---------------------------------------------------------------------------
def parse_leave_command(content):
    """解析固定口令，返回结构化参数 dict 或 None。"""
    text = re.sub(r"^\s*" + re.escape(CMD) + r"\s*", "", str(content or "").strip())
    if not text or text == str(content or "").strip():
        return None
    result = {
        "raw": str(content or "").strip(),
        "type": "", "date_expr": "", "start": "", "end": "",
        "agent": "", "reason": DEFAULT_REASON, "image": "",
        "image_media_ids": [],
    }
    # 钉钉直接发的图片在正文里是 `[图片消息](mediaId=@xxx)`。
    # 必须先抽走占位符，否则下面的 `图(...)` 会把「图片消息」误当成
    # `图<本地路径>`，把 `片消息](mediaId=@...)` 当文件路径传给 dws。
    extract_ids = getattr(g, "extract_media_ids", None)
    if extract_ids:
        result["image_media_ids"] = list(extract_ids(text))
    else:
        result["image_media_ids"] = re.findall(
            r"(?:mediaId|fileId)\s*=\s*([@$]?[\w\-]+)", text, re.I)
    text = re.sub(
        r"\[[^\]]*(?:图片|文件|image|file)[^\]]*\]\s*\([^)]*(?:mediaId|fileId)[^)]*\)",
        " ", text, flags=re.I)
    text = re.sub(r"(?:mediaId|fileId)\s*=\s*[@$]?[\w\-/?=&:.]+", " ", text, flags=re.I)
    # 可选字段：代理人/事由/图（按空格+关键字切分）
    m_agent = re.search(r"\s*代理人([^\s]+)", text)
    m_reason = re.search(r"\s*事由([^\s]+)", text)
    m_image = re.search(r"(?:^|\s)图\s*[:：]?\s*(\S+)", text)
    if m_image:
        result["image"] = m_image.group(1).strip()
        text = text.replace(m_image.group(0), " ")
    if m_reason:
        result["reason"] = m_reason.group(1).strip()
        text = text.replace(m_reason.group(0), " ")
    if m_agent:
        result["agent"] = m_agent.group(1).strip()
        text = text.replace(m_agent.group(0), " ")
    text = re.sub(r"\s+", " ", text).strip()
    parts = text.split()
    if not parts:
        return None
    result["type"] = parts[0]
    if len(parts) >= 2:
        # 时间范围有两种写法：
        #   a) 紧连：今天14:00-15:00 / 2026-12-10 09:00-12:00（空格分隔）
        #   b) 分段：2026-12-10 09:00-12:00
        combined = " ".join(parts[1:])
        m = re.match(r"^(.*?)\s*(\d{1,2}:\d{2})\s*[-~至到]\s*(\d{1,2}:\d{2})\s*$", combined)
        if m:
            result["date_expr"] = m.group(1).strip()
            result["start"] = _norm_hm(m.group(2))
            result["end"] = _norm_hm(m.group(3))
        else:
            # 中文时间：明天早上9点半到11点半 / 下午两点到五点
            m = re.match(
                r"^(.*?)\s*" + _TIME_TOKEN + r"\s*[-~至到]\s*" + _TIME_TOKEN + r"\s*$",
                combined)
            if m:
                result["date_expr"] = m.group(1).strip()
                result["start"] = _norm_time_token(
                    f"{m.group(2)}点{m.group(3) or ''}")
                result["end"] = _norm_time_token(
                    f"{m.group(4)}点{m.group(5) or ''}")
            else:
                result["date_expr"] = parts[1]
    return result


def _norm_hm(s):
    h, m = str(s).split(":")
    return f"{int(h):02d}:{int(m):02d}"


def _cn_number(s):
    """识别 9 / 九 / 十 / 十一 / 二十三 这类数字。"""
    s = str(s or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        left, right = s.split("十", 1)
        return (_CN_DIGITS.get(left, 1) * 10 +
                (_CN_DIGITS.get(right, 0) if right else 0))
    return _CN_DIGITS.get(s, 0)


def _norm_time_token(s):
    """把 8点半 / 9点15分 / 九点半 / 十一点 统一成 HH:MM。"""
    t = str(s or "").strip().replace("：", ":")
    if ":" in t:
        return _norm_hm(t)
    m = re.match(
        r"^([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*[点时]\s*"
        r"(半|[0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})?\s*分?$", t)
    if not m:
        return ""
    hour = _cn_number(m.group(1))
    tail = str(m.group(2) or "").strip()
    minute = 30 if tail == "半" else (_cn_number(tail) if tail else 0)
    if minute >= 60:
        minute = 0
    return f"{hour:02d}:{minute:02d}"


_TIME_TOKEN = (
    r"([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*[点时]\s*"
    r"(半|[0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})?\s*分?"
)


def _split_period(expr):
    """把「明天早上」拆成 (明天, 早上)。"""
    s = str(expr or "").strip()
    for word in _PERIOD_WORDS:
        if s.endswith(word):
            return s[:-len(word)].strip(), word
    return s, ""


# ---------------------------------------------------------------------------
# 2) 相对时间换算
# ---------------------------------------------------------------------------
def _resolve_date_base(expr, today):
    """只解析日期部分，不含早上/下午等时段词。"""
    s, _period = _split_period(expr)
    if not s:
        return today.isoformat()
    if s in ("今天", "今日"):
        return today.isoformat()
    if s in ("昨天", "昨日"):
        return (today - _dt.timedelta(days=1)).isoformat()
    if s in ("明天", "明日"):
        return (today + _dt.timedelta(days=1)).isoformat()
    if s == "后天":
        return (today + _dt.timedelta(days=2)).isoformat()
    if s == "大后天":
        return (today + _dt.timedelta(days=3)).isoformat()
    if s == "前天":
        return (today - _dt.timedelta(days=2)).isoformat()
    # 下下周三 / 下周三 / 本周三 / 星期三 / 周三
    m = re.match(r"^(下下|下|本|这)?(?:个)?(?:周|星期)([一二三四五六日天])", s)
    if m:
        prefix = m.group(1) or ""
        target = _WEEK_CN[m.group(2)]
        if prefix == "下下":
            delta = 14 - today.weekday() + target
        elif prefix == "下":
            delta = 7 - today.weekday() + target
        elif prefix in ("本", "这"):
            delta = target - today.weekday()
        else:
            delta = target - today.weekday()
        return (today + _dt.timedelta(days=delta)).isoformat()
    # 2026-12-10 / 2026/12/10
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m:
        return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    # 12月10日 / 12月10号
    m = re.match(r"^(\d{1,2})月(\d{1,2})[日号]?$", s)
    if m:
        return _dt.date(today.year, int(m.group(1)), int(m.group(2))).isoformat()
    m = re.match(r"^(\d{1,2})-(\d{1,2})$", s)
    if m:
        return _dt.date(today.year, int(m.group(1)), int(m.group(2))).isoformat()
    return None


def resolve_date(expr, today=None):
    """兼容旧接口：只返回 YYYY-MM-DD，忽略时段词。"""
    return _resolve_date_base(expr, today or _dt.date.today())


def resolve_time_expression(expr, today=None):
    """返回 (日期, 建议开始, 建议结束, 时段词)。

    例：明天早上 -> (2026-12-09, 09:00, 12:00, 早上)
    用户给了具体起止时，start/end 仍由 parse_leave_command 决定。
    """
    today = today or _dt.date.today()
    base, period = _split_period(expr)
    date_str = _resolve_date_base(base, today)
    if not date_str:
        return None, "", "", period
    start, end = _PERIOD_SLOTS.get(period, ("", ""))
    return date_str, start, end, period


def work_range_for_day(date_str, start="", end=""):
    """返回单一工作时间区间 (date_str, start, end)。

    只给日期未给时段 -> 整个工作日 WORK_SLOTS 的最早到最晚（09:00-18:30），
    服务端 leave-duration 会按工作制自动扣除午休（实测 09:00-18:30=8 小时）。
    给了时段 -> 原样返回，让服务端按工作制算，禁止本地硬算。
    """
    if not start and not end:
        start = WORK_SLOTS[0][0]
        end = WORK_SLOTS[-1][1]
    return (date_str, start or WORK_SLOTS[0][0], end or WORK_SLOTS[-1][1])


def work_slots_for_day(date_str, start="", end=""):
    """兼容旧接口：按工作时间段拆分。新代码请用 work_range_for_day。"""
    slots = []
    if not start and not end:
        for a, b in WORK_SLOTS:
            slots.append((date_str, a, b))
        return slots
    start = start or WORK_SLOTS[0][0]
    end = end or WORK_SLOTS[-1][1]
    for a, b in WORK_SLOTS:
        lo = max(start, a)
        hi = min(end, b)
        if lo < hi:
            slots.append((date_str, lo, hi))
    return slots


# ---------------------------------------------------------------------------
# 3) 草稿组装
# ---------------------------------------------------------------------------
def resolve_person(name):
    """姓名 -> (userId, 展示名)；失败返回 (None, name)。"""
    if not name:
        return None, name
    try:
        data = _dws_json(["aisearch", "person", "--query", name,
                          "--dimension", "name"])
        results = data.get("result") or []
    except Exception:
        return None, name
    if not results:
        return None, name
    # 优先精确匹配别名包含查询词的
    hit = results[0]
    uid = str(hit.get("userId") or (hit.get("meta") or {}).get("staffId") or "")
    disp = str(hit.get("title") or hit.get("meta", {}).get("name") or name)
    return (uid or None), disp


def build_draft(parsed, profile, duration_data, agent_id, agent_name,
                photo_values=None):
    """组装 create-instance --request 完整 JSON dict。"""
    date_str = parsed["_date"]
    leave_code, view_unit = LEAVE_TYPES.get(parsed["type"], (None, None))
    if not leave_code:
        raise ValueError(f"未知请假类型：{parsed['type']}")
    t1 = f"{date_str} {parsed['start']}" if parsed["start"] else date_str
    t2 = f"{date_str} {parsed['end']}" if parsed["end"] else date_str
    duration = (duration_data.get("durationInHour")
                if view_unit in ("hour", "halfHour", "limitHour")
                else duration_data.get("durationInDay"))
    ext = dict(duration_data)
    ext["key"] = leave_code
    ext["leaveParams"] = [duration_data.get("corpId") or "", leave_code,
                          t1, t2, None]
    holiday_entry = {
        "id": ID_HOLIDAY,
        "name": json.dumps(["开始时间", "结束时间"], ensure_ascii=False),
        "value": json.dumps([t1, t2, duration, view_unit, parsed["type"],
                             "请假类型"], ensure_ascii=False),
        "extValue": json.dumps(ext, ensure_ascii=False),
    }
    form = [
        {"id": ID_DEPT, "name": "部门", "value": str(profile.get("dept_id") or "")},
        {"id": ID_POSITION, "name": "申请人职位",
         "value": str(profile.get("position") or "")},
        holiday_entry,
        {"id": ID_HIRE, "name": "入职日期", "value": HIRE_DATE},
    ]
    if agent_id:
        # 普通 InnerContactField 只接受 id/name/value（userId 数组字符串）。
        # 不要加 extValue：那是请假套件 DDHolidayField 才用的字段，
        # 加在代理人上会让服务端返回「[{"label":"职务代理人"}]」校验失败。
        form.append({
            "id": ID_AGENT, "name": "职务代理人",
            "value": json.dumps([agent_id], ensure_ascii=False),
        })
    form.append({"id": ID_REASON, "name": "请假事由", "value": parsed["reason"]})
    if photo_values:
        form.append({"id": ID_PHOTO, "name": "图片",
                     "value": json.dumps(photo_values, ensure_ascii=False)})
    return {
        "processCode": PROCESS_CODE,
        "deptId": str(profile.get("dept_id") or ""),
        "formComponentValues": form,
    }


def draft_summary(parsed, request):
    """生成私聊草稿摘要文本。"""
    holiday = next((f for f in request["formComponentValues"]
                    if f.get("id") == ID_HOLIDAY), {})
    val = json.loads(holiday.get("value") or "[]")
    agent = next((f for f in request["formComponentValues"]
                  if f.get("id") == ID_AGENT), {})
    agent_label = (parsed.get("_agent_name") or agent.get("extValue")
                   or (agent.get("value") or ""))
    lines = [
        "【请假草稿】请核对，回复「确认」提交，回复「取消」放弃",
        f"类型：{parsed['type']}",
        f"时间：{val[0] if val else ''} ~ {val[1] if len(val) > 1 else ''}",
        f"时长：{val[2] if len(val) > 2 else ''} {val[3] if len(val) > 3 else ''}",
        f"职务代理人：{agent_label}",
        f"事由：{parsed['reason']}",
    ]
    return "\n".join(lines)


def save_pending(parsed, request):
    """保存待确认草稿。"""
    atomic = getattr(g, "atomic_write_json", None)
    payload = {"parsed": parsed, "request": request, "ts": _dt.datetime.now().isoformat()}
    if atomic:
        atomic(PENDING_FILE, payload)
    else:
        with open(PENDING_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)


def load_pending():
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def clear_pending():
    try:
        os.remove(PENDING_FILE)
    except OSError:
        pass


def submit_draft(request):
    """真正提交审批（仅在 owner 确认后调用）。"""
    return _dws_json(["oa", "approval", "create-instance",
                      "--request", json.dumps(request, ensure_ascii=False),
                      "--yes"])


def _looks_like_instance_id(value):
    """dws 返回的审批单号形如 Jq-xxx / lA690Qoe...，排除 ok/success 等状态词。"""
    s = str(value or "").strip()
    if len(s) < 10 or not re.fullmatch(r"[A-Za-z0-9_-]+", s):
        return False
    return s.lower() not in {"success", "true", "false", "ok", "none"}


def extract_process_instance_id(obj, _depth=0):
    """从 dws create-instance 的多种返回结构里取审批单号。

    实测 `result` 可能是字符串单号，也可能是 dict；旧代码直接
    `(res.get("result") or {}).get(...)`，在字符串上调用 .get 会抛
    AttributeError，导致「审批已提交但机器人报失败」。
    """
    if _depth > 5:
        return ""
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                return extract_process_instance_id(json.loads(s), _depth + 1)
            except Exception:
                return ""
        return s if _looks_like_instance_id(s) else ""
    if isinstance(obj, dict):
        for key in ("processInstanceId", "processInstanceID", "instanceId",
                    "process_instance_id"):
            value = obj.get(key)
            if value is not None and _looks_like_instance_id(value):
                return str(value).strip()
        for key in ("result", "data", "values", "value"):
            if key not in obj:
                continue
            found = extract_process_instance_id(obj[key], _depth + 1)
            if found:
                return found
        return ""
    if isinstance(obj, (list, tuple)):
        for item in obj:
            found = extract_process_instance_id(item, _depth + 1)
            if found:
                return found
    return ""
