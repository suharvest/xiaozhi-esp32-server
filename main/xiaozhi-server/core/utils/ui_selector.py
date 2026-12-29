# -*- coding: utf-8 -*-
"""通用选单状态机辅助（Route 1 语音序号 + Route 2 设备 ui_selector 协议）。

零行业硬编码：
- 仅依赖纯句法剥离判断用户话语是否已显式指定目标；
- 确定性语音选单仅接受全句锚定的纯粹肯定序号/确认/唯一标识符句式，显式拒绝否定词、
  疑问词、数量词（两个/要2个/2个吧）、异构动作词（入库第一个/删除）、多序号冲突与附带修改条件；
- 消费通用 MCP 澄清契约（ok=false, say_kind="ask", data.candidates）；
- 通过 fire-and-forget 设备 MCP 工具 self.ui.show_options / self.ui.dismiss_options
  驱动支持 features.ui_selector 的设备；
- 文案通过 SelectionPrompts 集中管理，为后续多语言锁定预留干净扩展位。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from core.utils.write_guard import (
    DEFAULT_UNKNOWN_WRITE_REPLY,
    STATE_CONFIRMED_SUCCESS,
    STATE_UNKNOWN,
    WriteGuard,
)

SELECTION_TTL_SEC = 90.0
DEFAULT_UI_SELECTOR_TIMEOUT_SEC = 45
MAX_SELECTION_OPTIONS = 5
ALLOWED_UI_SELECT_ACTIONS = frozenset({"select", "cancel", "timeout"})

# ---------------------------------------------------------------------------
# 文案模板（为后续会话级语言锁定预留扩展位）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SelectionPrompts:
    cancel_label: str = "取消"
    cancelled_reply: str = "好的，已取消。"
    default_title: str = "请选择"
    default_action_word: str = "操作"
    default_exec_ok: str = "操作已完成。"
    default_exec_fail: str = "操作未执行，请检查信息。"
    default_exec_unknown: str = DEFAULT_UNKNOWN_WRITE_REPLY
    ordinal_prefixes: Tuple[str, ...] = ("第一个", "第二个", "第三个", "第四个", "第五个")
    list_sep: str = "；"
    single_screen_tmpl: str = "找到候选：{label}。确认{action}{qty_suffix}请点击屏幕或说确认。"
    single_voice_tmpl: str = "找到候选：{label}。确认{action}{qty_suffix}请说确认，取消请说取消。"
    multi_screen_tmpl: str = "有 {count} 个选项：{listed}。请在屏幕上选择，或者直接说第几个。"
    multi_voice_tmpl: str = "有 {count} 个选项：{listed}。请问要{action}{qty_suffix}第几个？"
    qty_suffix_tmpl: str = " {qty} 件"


DEFAULT_SELECTION_PROMPTS: Dict[str, SelectionPrompts] = {
    "zh": SelectionPrompts(),
    "en": SelectionPrompts(
        cancel_label="Cancel",
        cancelled_reply="Okay, cancelled.",
        default_title="Select an option",
        default_action_word="proceed",
        default_exec_ok="Done.",
        default_exec_fail="Action was not executed. Please check the details.",
        default_exec_unknown="Action timed out or execution status is unknown. Please check the system records before deciding whether to retry.",
        ordinal_prefixes=("First", "Second", "Third", "Fourth", "Fifth"),
        list_sep="; ",
        single_screen_tmpl="Found: {label}. Tap the screen or say confirm to {action}{qty_suffix}.",
        single_voice_tmpl="Found: {label}. Say confirm to {action}{qty_suffix}, or say cancel.",
        multi_screen_tmpl="There are {count} options: {listed}. Select on screen or say the number.",
        multi_voice_tmpl="There are {count} options: {listed}. Which one would you like to {action}{qty_suffix}?",
        qty_suffix_tmpl=" ({qty})",
    ),
}


def get_selection_prompts(
    lang: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
) -> SelectionPrompts:
    """按语言代码获取选单文案，支持配置项局部覆盖。"""
    key = (lang or "zh").strip().lower().split("-")[0].split("_")[0]
    base = DEFAULT_SELECTION_PROMPTS.get(key, DEFAULT_SELECTION_PROMPTS["zh"])
    if not isinstance(overrides, dict) or not overrides:
        return base
    valid_fields = set(SelectionPrompts.__dataclass_fields__.keys())
    merged = {f: getattr(base, f) for f in valid_fields}
    for k, v in overrides.items():
        if k in valid_fields and v is not None:
            merged[k] = tuple(v) if k == "ordinal_prefixes" and isinstance(v, list) else v
    return SelectionPrompts(**merged)


# ---------------------------------------------------------------------------
# 选单回复解析（严格全句锚定：取消 / 肯定序号 / 单项确认 / 唯一关键词）
# ---------------------------------------------------------------------------
_SELECT_CANCEL_RE = re.compile(
    r"^(?:(?:取消|算了|不要了|不用了|退出|退出选择|不选了|都不选|先不用|不用了谢谢|"
    r"不用(?:出库|入库|操作|执行|下单|提交|删除)|别(?:出库|入库|操作|执行|下单|提交|删除)|"
    r"cancel|never\s*mind|no\s*thanks|stop|abort)[吧啊呢啦呀哦]?)[。！!.]*$",
    re.IGNORECASE,
)
# 单项确认仅接受明确无歧义的肯定词（剔除 出库/入库/提交/下单/删除 等可能与待选动作不符的写动词）
_SELECT_CONFIRM_RE = re.compile(
    r"^(?:是|是的|对|对的|确认|确定|好的|好|行|可以|就这个|就是这个|执行|继续|"
    r"yes|yeah|yep|ok|okay|confirm|sure)[。！!.]*$",
    re.IGNORECASE,
)

# 严格拒绝否定词、疑问词、多序号冲突与附带修改条件的语句
_REPLY_NEGATION_RE = re.compile(
    r"(?:不要|不是|不选|别选|别要|别|非|没有|没|莫|未|除了|除开|跳过|不)|"
    r"\b(?:not|no|don't|dont|doesn't|didn't|never|except|skip|exclude|without|"
    r"neither|nor|nope|nah|avoid)\b",
    re.IGNORECASE,
)
_REPLY_QUESTION_RE = re.compile(
    r"[？?]|吗|呢|什么|怎么样|怎样|如何|多少|几个|几号|几项|几件|几|哪|是否|是不是|能否|可否|"
    r"\b(?:what|which|how|why|when|where|who|whose|is|are|can|could|would|should)\b",
    re.IGNORECASE,
)
_REPLY_CONFLICT_OR_MODIFY_RE = re.compile(
    r"[，,；;、]|还是|或者|或|改成|改为|换成|换为|改|换|数量|只要|除非|如果|假设|要是|"
    r"但是|不过|并且|而且|顺便|再加|多加|少拿|少点|加上|减去|和|与|跟|"
    r"\b(?:or|and|vs\.?|change|modify|instead|but|however|if|with|qty|quantity|"
    r"set\s+to|make\s+it|only)\b",
    re.IGNORECASE,
)

_ORDINAL_MAP: Dict[str, int] = {
    "一": 0, "1": 0, "幺": 0, "首": 0, "first": 0, "1st": 0, "one": 0,
    "二": 1, "两": 1, "2": 1, "second": 1, "2nd": 1, "two": 1,
    "三": 2, "3": 2, "third": 2, "3rd": 2, "three": 2,
    "四": 3, "4": 3, "fourth": 3, "4th": 3, "four": 3,
    "五": 4, "5": 4, "fifth": 4, "5th": 4, "five": 4,
}
_CN_DIGIT_MAP: Dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "幺": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

# 仅允许中性选择引导词（不含 出库/入库/删除/下单 等可能与待选动作冲突的业务动词）
_ZH_PREFIX = (
    r"(?:(?:那就|就选|我要|给我|帮我|请)\s*)?"
    r"(?:选|要|挑|点|就)?"
)
_ZH_SUFFIX = r"(?:吧|啊|哦|啦|呀|好了|就行|即可|那个)?"

# 精确字母起始 SKU/ID 模式（绝不允许以数字起头的数量短语如 2-PCS / 2桶 / 2L / 2.5kg 进入 SKU 直选）
_ALPHA_SKU_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# 严格中文序数：必须带「第」字、或唯一非数量序数词「X号」、或明确动词「选/挑/点 X」；
# 绝不将「两个」「要2个」「2个吧」「要2条」「要2款」「2种」「2位」「2项」等数量表达误当序号！
_STRICT_ORDINAL_ZH_RE = re.compile(
    rf"^{_ZH_PREFIX}\s*(?:"
    rf"第\s*(?<!\d)([一二两三四五1-5])(?!\d)\s*(?:个|号|项|种|款|条|位)?"
    rf"|(?<!\d)([一二三四五1-5])(?!\d)\s*号"
    rf"|(?:选|挑|点)\s*(?<!\d)([一二三四五1-5])(?!\d)"
    rf")\s*{_ZH_SUFFIX}[。！!]*$"
)
# 独立数量表达（不含「第」「号」与「选/挑/点」）：
# 必须在序号与精确 SKU 匹配之前全部拦截！
_STANDALONE_QTY_REPLY_RE = re.compile(
    r"^(?:那就|我要|给我|帮我|请|要|拿|来|给|出|入)?\s*"
    r"(?:两|[一二三四五六七八九十百千万\d]+)\s*"
    r"(?:个|件|条|台|箱|盒|套|把|根|块|片|张|只|支|批|组|袋|瓶|颗|粒|包|卷|米|公斤|斤|克|份|次|笔|单|款|种|项|位|"
    r"pcs?|pieces?|units?|items?|sets?|boxes?|mm|cm|m|kg|g)\s*"
    r"(?:装|吧|啊|哦|啦|呀|呗|好了|就行|即可|可以|那个|这个)?[。！!]*$",
    re.IGNORECASE,
)
# 用于判断某句未通过严格选单校验的话语是否仍属于“指向当前选单的拒绝/模糊/修改/追问回复”
_SELECTION_REF_HINT_RE = re.compile(
    r"(?:第\s*[一二两三四五六七八九十\d]+|[一二三四五1-5]\s*(?:号|项|种|款|位)|"
    r"前者|后者|最后一个|最后那个|选这个|选那个|这个|那个|"
    r"\b(?:first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|option|item)\b)",
    re.IGNORECASE,
)
_STRICT_ORDINAL_EN_RE = re.compile(
    r"^(?:please\s+)?(?:(?:pick|choose|select|take|use|go\s+with|i\s+want|want)\s+)?"
    r"(?:the\s+)?(?:"
    r"(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th)(?:\s+(?:one|option|item))?"
    r"|(?:option|number|no\.?|#)\s*(?<!\d)([1-5])(?!\d)"
    r")(?:\s+please)?[.!]*$",
    re.IGNORECASE,
)

# 唯一关键词直选：同样剥离中性选择词，禁止用异构写动词前缀（如「入库螺母」误触发出库）
_KEYWORD_PREFIX_RE = re.compile(
    r"^(?:那就|就选|我要|给我|帮我|请|选|要|挑|点)"
)
_KEYWORD_SUFFIX_RE = re.compile(r"(?:吧|啊|哦|啦|好了|那个|这个)+$")
_MISMATCHED_ACTION_VERB_RE = re.compile(
    r"(?:出库|入库|领用|移库|搬移|扣减|补货|退库|退货|下单|购买|预订|预约|删除|移除|提交)"
)

# ---------------------------------------------------------------------------
# 纯句法目标剥离（零行业关键词硬编码）
# ---------------------------------------------------------------------------
_UNIT_CLASSIFIERS = (
    r"个|件|包|套|台|根|米|盒|箱|只|颗|片|把|卷|瓶|桶|张|份|批|组|条|块|支|次|下|项|笔|单"
)
_QTY_WITH_UNIT_RE = re.compile(
    rf"(?:(?:[0-9]{{1,3}}(?:,[0-9]{{3}})+)|[0-9]{{1,6}}|[零〇一幺二两三四五六七八九十百千万半几]+)\s*(?:{_UNIT_CLASSIFIERS})"
)
_GENERIC_ACTION_VERBS_ZH = (
    r"出库|入库|领用|移库|搬移|扣减|补货|退库|退货|盘点|调整|"
    r"下单|购买|预订|预约|取消|删除|移除|新增|添加|创建|修改|更新|"
    r"提交|办理|登记|记录|确认|执行|打开|关闭|启动|停止|发送|保存|发货|收货"
)
_ACTION_WITH_OPTIONAL_ADV_RE = re.compile(
    rf"(?:先|再|就)?(?:{_GENERIC_ACTION_VERBS_ZH})"
)
_ACTION_EN_RE = re.compile(
    r"\b(?:stock\s*(?:out|in)|check\s*(?:out|in)|take|remove|delete|order|add|"
    r"create|update|submit|confirm|book|buy|cancel|open|close|start|stop|send|save)\b",
    re.IGNORECASE,
)
_QTY_EN_RE = re.compile(
    r"\b(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,6})\s*(?:pcs?|pieces?|units?|items?|sets?|boxes?)|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|a|an|some)\b",
    re.IGNORECASE,
)
_START_FILLER_ZH_RE = re.compile(
    r"^(?:嗯|呃|额|啊|哦|好|好的|行|那就|请帮我|麻烦|帮我|给我|替我|我要|我想|请|把|将|拿|取|来|要)"
)
_DEMONSTRATIVE_ZH_RE = re.compile(
    r"(?:刚才查的|刚才那个|刚才这个|刚才的|刚刚的|上面的|前面说的|前面那个|"
    r"这个|那个|这些|那些|它们|一下|一点|一些)"
)
_DEMONSTRATIVE_EN_RE = re.compile(
    r"\b(?:please|just|this|that|these|those|it|them|one|the)\b",
    re.IGNORECASE,
)
_TRAILING_PARTICLE_ZH_RE = re.compile(
    r"(?:好不好|行不行|可以吗|行吗|好吗|了吧|吧|啊|呀|呢|啦|嘛|呗|哦|喔|哈|咯|了|的)+$"
)
_PUNCT_WS_RE = re.compile(r"[\s，,。！!？?~～、；;：:\"“”'‘’()（）【】\[\]]+")

# 白名单允许用展示 label 回填的自然语言名称类参数（架构减法：不再靠黑名单猜 ID/SKU 后缀！）
# 任何未在此白名单内的参数（如 ITEMID / itemID / productSKU / orderUUID / id / code 等）
# 必须由候选对象显式提供 opt["value"] 或 opt["args"]，否则 fail-closed 退回澄清。
_LABEL_ALLOWED_PARAM_NAMES = frozenset(
    {
        "name",
        "product_name",
        "item_name",
        "material_name",
        "room_name",
        "label",
        "title",
        "display_name",
        "target_name",
        "query",
        "keyword",
        "search_query",
        "text",
    }
)

_EN_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def _parse_cn_numeral(token: str) -> Optional[int]:
    """解析明确无歧义的中文自然数（有限状态机：拒绝口语省略式、连续纯数字及逆序/重复单位）。"""
    if not token:
        return None
    if re.search(r"[百千万][一幺二两三四五六七八九](?:$|万)", token):
        return None
    if len(token) > 1 and token[0] in ("零", "〇"):
        return None
    total = 0
    section = 0
    current = 0
    has_digit = False
    seen_zero = False
    seen_wan = False
    last_unit = 10000
    seen = False
    for ch in token:
        if ch in ("零", "〇"):
            if seen_zero or not seen or has_digit:
                return None
            seen_zero = True
        elif ch in _CN_DIGIT_MAP:
            if has_digit:
                return None
            current = _CN_DIGIT_MAP[ch]
            has_digit = True
            seen_zero = False
            seen = True
        elif ch == "十":
            if last_unit <= 10 or (seen_zero and not has_digit):
                return None
            if not has_digit and (section > 0 or total > 0):
                return None
            section += (current if has_digit else 1) * 10
            current = 0
            has_digit = False
            seen_zero = False
            last_unit = 10
            seen = True
        elif ch == "百":
            if not has_digit or last_unit <= 100:
                return None
            section += current * 100
            current = 0
            has_digit = False
            seen_zero = False
            last_unit = 100
            seen = True
        elif ch == "千":
            if not has_digit or last_unit <= 1000:
                return None
            section += current * 1000
            current = 0
            has_digit = False
            seen_zero = False
            last_unit = 1000
            seen = True
        elif ch == "万":
            val = section + current
            if seen_wan or seen_zero or val <= 0:
                return None
            total += val * 10000
            section = 0
            current = 0
            has_digit = False
            seen_zero = False
            seen_wan = True
            last_unit = 10000
            seen = True
        else:
            return None
    if not seen or seen_zero:
        return None
    return total + section + current


_INVALID_QTY_UTTERANCE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[-−]\s*(?:[0-9]|[零〇一幺二两三四五六七八九十百千万]|(?:one|two|three|four|five|six|seven|eight|nine|ten)\b))"
    r"|(?:(?:[负負]|(?<!扣)减)\s*(?:[0-9]|[零〇一幺二两三四五六七八九十百千万]))"
    r"|(?:[0-9]\s*[,.]\s*[零〇一幺二两三四五六七八九十百千万])"
    r"|(?:[0-9]\s*\.\s*[0-9])"
    r"|(?:[0-9]\s+,\s*[0-9]|[0-9]\s*,\s+[0-9])"
    r"|(?:(?<![A-Za-z0-9])\.\s*[0-9零〇一幺二两三四五六七八九十百千万])"
    r"|(?:[0-9]\s*[零〇一幺二两三四五六七八九十百千万]|[零〇一幺二两三四五六七八九十百千万]\s*[0-9])"
    r"|(?:[零〇一幺二两三四五六七八九十百千万]\s+[零〇一幺二两三四五六七八九十百千万])"
    r"|(?:(?<![A-Za-z0-9\-/])[0-9]+\s+[0-9]+)"
    r"|(?:点\s*[0-9零〇一幺二两三四五六七八九十百千万])"
    r"|(?:(?<![A-Za-z])(?:minus|negative|point)(?![A-Za-z]))",
    re.IGNORECASE,
)
_STRICT_THOUSANDS_INT_RE = re.compile(r"^[0-9]{1,3}(?:,[0-9]{3})+$")


def _has_malformed_numeric_punct_span(norm: str) -> bool:
    """检查所有连续含逗号/小数点的数字片段（不跨空格吞并前序型号数字如 F1-02 1,200）：
    仅允许严格千分位整数（如 1,200 / 10,000），其余一律拒绝。
    """
    for m in re.finditer(r"[0-9][0-9,.]*", norm):
        span = m.group(0)
        if "," in span or "." in span:
            if not _STRICT_THOUSANDS_INT_RE.match(span):
                return True
    return False


def extract_qty_from_utterance(text: str) -> Optional[int]:
    """从自然语言话语中提取明确的正整数数量；NFKC 规约后拒绝非 ASCII 数字、负数、小数、混写量级与畸形千分位。"""
    if not text:
        return None
    norm = unicodedata.normalize("NFKC", text)
    if any(ch.isdigit() and not ch.isascii() for ch in norm):
        return None
    if _INVALID_QTY_UTTERANCE_RE.search(norm) or _has_malformed_numeric_punct_span(norm):
        return None

    # 1) 带量词的完整 ASCII 阿拉伯数字（支持严格千分位 1,200 / 10,000）
    m_unit = re.search(
        rf"(?<![A-Za-z0-9.\-,])((?:[0-9]{{1,3}}(?:,[0-9]{{3}})+)|[0-9]{{1,6}})(?![0-9.,])\s*(?:(?:{_UNIT_CLASSIFIERS})|(?:pcs?|pieces?|units?|items?|sets?|boxes?)(?![A-Za-z]))",
        norm,
        re.IGNORECASE,
    )
    if m_unit:
        val = int(m_unit.group(1).replace(",", ""))
        return val if val > 0 else None

    # 2) 完整中文数词 + 量词（支持 十二/二十/五十三/一百/一万五千/一万零五）
    m_cn = re.search(
        rf"(?<![零〇一幺二两三四五六七八九十百千万])([零〇一幺二两三四五六七八九十百千万]+)\s*(?:{_UNIT_CLASSIFIERS})",
        norm,
    )
    if m_cn:
        val = _parse_cn_numeral(m_cn.group(1))
        return val if (val is not None and val > 0) else None

    # 3) 英文数词 + 量词（如 two pieces）
    m_en = re.search(
        r"\b(one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:pcs?|pieces?|units?|items?|sets?|boxes?)\b",
        norm,
        re.IGNORECASE,
    )
    if m_en:
        return _EN_NUM_WORDS.get(m_en.group(1).lower())

    # 4) 动作词后紧跟完整 ASCII 正整数（支持严格千分位，拒绝型号数字与畸形逗号小数）
    m_bare = re.search(
        rf"(?:{_GENERIC_ACTION_VERBS_ZH}|stock\s*(?:out|in)|check\s*(?:out|in))\s*((?:[0-9]{{1,3}}(?:,[0-9]{{3}})+)|[0-9]{{1,6}})(?![A-Za-z0-9.,])",
        norm,
        re.IGNORECASE,
    )
    if m_bare:
        val = int(m_bare.group(1).replace(",", ""))
        return val if val > 0 else None

    return None


def strip_syntax_to_target(query: str) -> str:
    """纯句法剥离：NFKC 规约后去除语气词、通用动作词、数词+量词、指代词及标点，返回剩余目标文本。"""
    if not query:
        return ""
    s = unicodedata.normalize("NFKC", query).strip().lower()

    while True:
        new_s = _START_FILLER_ZH_RE.sub("", s).lstrip()
        if new_s == s:
            break
        s = new_s

    s = _DEMONSTRATIVE_ZH_RE.sub(" ", s)
    s = _ACTION_WITH_OPTIONAL_ADV_RE.sub(" ", s)
    s = _ACTION_EN_RE.sub(" ", s)
    s = _QTY_WITH_UNIT_RE.sub(" ", s)
    s = _QTY_EN_RE.sub(" ", s)
    s = _DEMONSTRATIVE_EN_RE.sub(" ", s)

    s = _PUNCT_WS_RE.sub("", s)
    s = _TRAILING_PARTICLE_ZH_RE.sub("", s)
    while True:
        new_s = _START_FILLER_ZH_RE.sub("", s)
        if new_s == s:
            break
        s = new_s
    s = _TRAILING_PARTICLE_ZH_RE.sub("", s)
    if s == "它":
        s = ""
    return s


def has_explicit_target(query: str, min_chars: int = 2) -> bool:
    """纯句法判断是否显式指定了目标对象：剥离后剩余有效字符数 >= min_chars 返回 True。"""
    return len(strip_syntax_to_target(query)) >= min_chars


def is_interrogative_utterance(query: Optional[str]) -> bool:
    """判断话语是否为疑问句（疑问句不触发写选单直弹）。"""
    if not query or not isinstance(query, str):
        return False
    return bool(_REPLY_QUESTION_RE.search(query))


def parse_selection_reply(
    query: str, options: List[Dict[str, Any]]
) -> Optional[Tuple[str, Optional[int]]]:
    """解析用户对当前候选列表的回复（仅接受全句锚定的纯粹肯定序号/确认/唯一标识符句式）。

    返回：
    - ``("cancel", None)``：明确的取消指令
    - ``("select", idx)``：明确的肯定选中索引（0-based）
    - ``None``：否定、疑问、数量表达（两个/要2个/2个吧）、异构写动词（入库第一个/删除）、
      纯数字片段（12）、冲突或附带修改条件（交回 LLM 安全处理）
    """
    if not query or not options:
        return None
    q = query.strip()
    if not q:
        return None

    # 1) 纯粹取消句式优先匹配（如「不要了」「不用出库吧」「cancel」）
    if _SELECT_CANCEL_RE.match(q):
        return ("cancel", None)

    # 2) 显式拒绝任何疑问、否定、冲突或附带修改条件的语句
    if (
        _REPLY_QUESTION_RE.search(q)
        or _REPLY_NEGATION_RE.search(q)
        or _REPLY_CONFLICT_OR_MODIFY_RE.search(q)
    ):
        return None

    # 2.5) 独立数量表达（如「两个」「要2条」「2个吧」）一律先于序号与关键词匹配直接拒绝
    if _STANDALONE_QTY_REPLY_RE.match(q):
        return None

    # 3) 全句锚定的中英文严格肯定序号（架构减法：不再接受歧义位置词「前者/后者/最后一个」，
    #    且绝不匹配「两个」「要2个」「2个吧」「要2条」「要2款」等数量表达）
    m_zh = _STRICT_ORDINAL_ZH_RE.match(q)
    if m_zh:
        tok = m_zh.group(1) or m_zh.group(2) or m_zh.group(3) or ""
        idx = _ORDINAL_MAP.get(tok)
        return ("select", idx) if (idx is not None and 0 <= idx < len(options)) else None

    m_en = _STRICT_ORDINAL_EN_RE.match(q)
    if m_en:
        tok = (m_en.group(1) or m_en.group(2) or "").lower()
        idx = _ORDINAL_MAP.get(tok)
        return ("select", idx) if (idx is not None and 0 <= idx < len(options)) else None

    # 4) 单项确认（仅在 1 个候选且为明确肯定词时生效，不含「删除/入库」等业务写动词）
    if len(options) == 1 and _SELECT_CONFIRM_RE.match(q):
        return ("select", 0)

    # 5) 仅允许字母起头的精确 SKU/ID 全句直选（杜绝 2-PCS / 2桶 / 2L / 2.5kg 等数字起头数量短语触发写）
    if _MISMATCHED_ACTION_VERB_RE.search(q):
        return None
    q_no_end_punct = re.sub(r"[。！!~～\s]+$", "", q)
    q_no_ws = re.sub(r"\s+", "", q_no_end_punct)
    if len(q_no_ws) >= 2 and not re.search(r"[？?，,；;、]", q_no_ws):
        q_core = q_no_ws.lower()
        while True:
            nxt = _KEYWORD_PREFIX_RE.sub("", q_core)
            if nxt == q_core:
                break
            q_core = nxt
        q_core = _KEYWORD_SUFFIX_RE.sub("", q_core)
        q_code_norm = q_core.replace("-", "")
        if (
            len(q_code_norm) >= 2
            and _ALPHA_SKU_RE.match(q_code_norm)
            and not _STANDALONE_QTY_REPLY_RE.match(q_core)
        ):
            matched = []
            for i, opt in enumerate(options):
                code = str(opt.get("sku") or opt.get("id") or "").lower().replace("-", "")
                if code and _ALPHA_SKU_RE.match(code) and q_code_norm == code:
                    matched.append(i)
            if len(matched) == 1:
                return ("select", matched[0])

    return None


def is_unrelated_read_question(query: str, options: List[Dict[str, Any]]) -> bool:
    """仅当用户明显提出与当前选单无关的纯疑问句（如「今天天气怎么样」）时返回 True。

    任何包含数字/序数/数量/否定/修改/选单候选词的话语（如「两个？」「要2个？」「2个呢」「选3」）
    均返回 False，以保留当前待选单。
    """
    if not query or not isinstance(query, str):
        return False
    q = query.strip()
    if not q or not is_interrogative_utterance(q):
        return False
    if _STANDALONE_QTY_REPLY_RE.match(q) or _SELECTION_REF_HINT_RE.search(q):
        return False
    if _REPLY_NEGATION_RE.search(q) or _REPLY_CONFLICT_OR_MODIFY_RE.search(q):
        return False
    if re.search(r"[\d一二两三四五六七八九十]", q):
        return False
    q_norm = re.sub(r"\s+", "", q).lower()
    for opt in options or []:
        lbl = str(opt.get("label") or "").strip().lower().replace(" ", "")
        sku = str(opt.get("sku") or opt.get("id") or "").strip().lower().replace("-", "")
        if sku and len(sku) >= 2 and sku in q_norm.replace("-", ""):
            return False
        if lbl and len(lbl) >= 2:
            head = re.split(r"[\s_\-/]+", str(opt.get("label") or "").strip().lower())[0]
            if (len(lbl) <= len(q_norm) and lbl in q_norm) or (len(head) >= 2 and head in q_norm):
                return False
    return True


_SUPPORTED_ROOT_SCHEMA_KEYS = frozenset(
    {"type", "properties", "required", "additionalProperties", "title", "description", "$schema", "default"}
)
_SUPPORTED_PROP_SCHEMA_KEYS = frozenset(
    {
        "type",
        "enum",
        "const",
        "default",
        "nullable",
        "title",
        "description",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "items",
        "properties",
        "required",
        "additionalProperties",
    }
)


def _schema_allows_null(prop_schema: Dict[str, Any]) -> bool:
    if prop_schema.get("nullable") is True:
        return True
    expected = prop_schema.get("type")
    if expected == "null":
        return True
    if isinstance(expected, list) and "null" in expected:
        return True
    return False


def _json_equal(a: Any, b: Any) -> bool:
    """JSON 语义相等：严格区分 bool 与 int/float（防止 True == 1 绕过 enum/const）。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


def _is_blank_or_empty_identifier_value(value: Any) -> bool:
    """标识符/必填字段不得为 None、纯空白字符串、空对象或空数组。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (dict, list)):
        return len(value) == 0
    return False


def _has_invalid_nested_identifiers(obj: Any) -> bool:
    """递归校验任意深度的无 schema 附加容器，杜绝 {"extra": {"id": None}} 等深层无效标识符绕过。"""
    stack = [obj]
    visited = 0
    while stack:
        visited += 1
        if visited > 5000:
            return True
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if not isinstance(k, str) or not k:
                    return True
                if _is_non_label_param(k, None) and _is_blank_or_empty_identifier_value(v):
                    return True
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for item in cur:
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return False


def _matches_schema_type(value: Any, prop_schema: Optional[Dict[str, Any]]) -> bool:
    """严格白名单 JSON Schema 校验：类型感知 enum/const、无 type 时仍执行全部值约束、
    无 properties 时仍执行 additionalProperties:false，且嵌套必填标识符拒绝空白/空值。
    """
    if not isinstance(prop_schema, dict):
        return False
    for k in prop_schema.keys():
        if k not in _SUPPORTED_PROP_SCHEMA_KEYS:
            return False
    if "additionalProperties" in prop_schema and not isinstance(prop_schema["additionalProperties"], bool):
        return False
    if "const" in prop_schema and not _json_equal(value, prop_schema["const"]):
        return False
    if "enum" in prop_schema:
        enum_vals = prop_schema.get("enum")
        if not isinstance(enum_vals, list) or not enum_vals or not any(_json_equal(value, ev) for ev in enum_vals):
            return False

    if value is None:
        return _schema_allows_null(prop_schema)

    expected = prop_schema.get("type")
    if isinstance(expected, list):
        non_null_types = [t for t in expected if t != "null"]
        if not non_null_types:
            return False
        for t in non_null_types:
            sub = dict(prop_schema)
            sub["type"] = t
            if _matches_schema_type(value, sub):
                return True
        return False
    if expected is None:
        if "enum" not in prop_schema and "const" not in prop_schema:
            return False
        # 即使未声明 type，仍按运行时类型继续校验 pattern/minLength/minimum/items/properties 等约束
        if isinstance(value, bool):
            eff_type = "boolean"
        elif isinstance(value, int):
            eff_type = "integer"
        elif isinstance(value, float):
            eff_type = "number"
        elif isinstance(value, str):
            eff_type = "string"
        elif isinstance(value, list):
            eff_type = "array"
        elif isinstance(value, dict):
            eff_type = "object"
        else:
            return False
    else:
        eff_type = expected

    if eff_type == "string":
        if not isinstance(value, str):
            return False
        if "minLength" in prop_schema:
            ml = prop_schema["minLength"]
            if isinstance(ml, bool) or not isinstance(ml, int) or ml < 0 or len(value) < ml:
                return False
        if "maxLength" in prop_schema:
            xl = prop_schema["maxLength"]
            if isinstance(xl, bool) or not isinstance(xl, int) or xl < 0 or len(value) > xl:
                return False
        if "pattern" in prop_schema:
            pat = prop_schema["pattern"]
            if not isinstance(pat, str):
                return False
            try:
                if not re.search(pat, value):
                    return False
            except re.error:
                return False
        return True

    if eff_type in ("integer", "number"):
        if isinstance(value, bool):
            return False
        if eff_type == "integer" and not isinstance(value, int):
            return False
        if eff_type == "number" and not isinstance(value, (int, float)):
            return False
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return False
        if "minimum" in prop_schema:
            mn = prop_schema["minimum"]
            if isinstance(mn, bool) or not isinstance(mn, (int, float)) or (isinstance(mn, float) and (mn != mn or mn in (float("inf"), float("-inf")))):
                return False
            if value < mn:
                return False
        if "maximum" in prop_schema:
            mx = prop_schema["maximum"]
            if isinstance(mx, bool) or not isinstance(mx, (int, float)) or (isinstance(mx, float) and (mx != mx or mx in (float("inf"), float("-inf")))):
                return False
            if value > mx:
                return False
        if "exclusiveMinimum" in prop_schema:
            ex_min = prop_schema["exclusiveMinimum"]
            if isinstance(ex_min, bool):
                if ex_min is True:
                    mn = prop_schema.get("minimum")
                    if isinstance(mn, bool) or not isinstance(mn, (int, float)) or value <= mn:
                        return False
            elif isinstance(ex_min, (int, float)) and not (isinstance(ex_min, float) and (ex_min != ex_min or ex_min in (float("inf"), float("-inf")))):
                if value <= ex_min:
                    return False
            else:
                return False
        if "exclusiveMaximum" in prop_schema:
            ex_max = prop_schema["exclusiveMaximum"]
            if isinstance(ex_max, bool):
                if ex_max is True:
                    mx = prop_schema.get("maximum")
                    if isinstance(mx, bool) or not isinstance(mx, (int, float)) or value >= mx:
                        return False
            elif isinstance(ex_max, (int, float)) and not (isinstance(ex_max, float) and (ex_max != ex_max or ex_max in (float("inf"), float("-inf")))):
                if value >= ex_max:
                    return False
            else:
                return False
        if "multipleOf" in prop_schema:
            mult = prop_schema["multipleOf"]
            if isinstance(mult, bool) or not isinstance(mult, (int, float)) or mult <= 0 or (isinstance(mult, float) and (mult != mult or mult in (float("inf"), float("-inf")))):
                return False
            try:
                d_val = Decimal(str(value))
                d_mult = Decimal(str(mult))
                if d_mult <= 0 or (d_val % d_mult) != 0:
                    return False
            except (ArithmeticError, ValueError, InvalidOperation):
                return False
        return True

    if eff_type == "boolean":
        return isinstance(value, bool)

    if eff_type == "array":
        if not isinstance(value, list):
            return False
        if "minItems" in prop_schema:
            mi = prop_schema["minItems"]
            if isinstance(mi, bool) or not isinstance(mi, int) or mi < 0 or len(value) < mi:
                return False
        if "maxItems" in prop_schema:
            xi = prop_schema["maxItems"]
            if isinstance(xi, bool) or not isinstance(xi, int) or xi < 0 or len(value) > xi:
                return False
        items_schema = prop_schema.get("items")
        if items_schema is not None:
            if not isinstance(items_schema, dict):
                return False
            for el in value:
                if not _matches_schema_type(el, items_schema):
                    return False
        elif _has_invalid_nested_identifiers(value):
            return False
        return True

    if eff_type == "object":
        if not isinstance(value, dict):
            return False
        sub_props_raw = prop_schema.get("properties")
        sub_props = sub_props_raw if isinstance(sub_props_raw, dict) else {}
        sub_req = prop_schema.get("required")
        req_set = set()
        if sub_req is not None:
            if not isinstance(sub_req, list) or not all(isinstance(r, str) for r in sub_req):
                return False
            req_set = set(sub_req)
            for r in sub_req:
                if r not in value:
                    return False
        allow_extra = prop_schema.get("additionalProperties", True)
        for k, v in value.items():
            if not isinstance(k, str) or not k:
                return False
            if k in req_set and (v is None or (isinstance(v, str) and not v.strip())):
                return False
            if _is_non_label_param(k, sub_props.get(k)) and _is_blank_or_empty_identifier_value(v):
                return False
            if k in sub_props:
                if not _matches_schema_type(v, sub_props[k]):
                    return False
            elif allow_extra is False:
                return False
            elif isinstance(v, (dict, list)) and _has_invalid_nested_identifiers(v):
                return False
        return True

    return False


def _is_non_label_param(param_name: str, prop_schema: Optional[Dict[str, Any]]) -> bool:
    """白名单策略：仅允许显式名称类 string 参数用展示 label 回填，其余一切参数（含 ITEMID/productSKU/orderUUID）一律要求显式 value/args。"""
    low = (param_name or "").strip().lower()
    if low not in _LABEL_ALLOWED_PARAM_NAMES:
        return True
    if isinstance(prop_schema, dict):
        ptype = prop_schema.get("type")
        if ptype is not None and ptype != "string":
            return True
    return False


def _option_value_for_param(
    opt: Dict[str, Any], param_name: str, prop_schema: Optional[Dict[str, Any]]
) -> Tuple[bool, Any]:
    """判断单个候选项 opt 是否可按 prop_schema 合法绑定到 param_name，并返回绑定值。"""
    if not isinstance(opt, dict) or not isinstance(prop_schema, dict):
        return False, None
    if "value" in opt and opt["value"] is not None:
        val = opt["value"]
        if _is_non_label_param(param_name, prop_schema) and _is_blank_or_empty_identifier_value(val):
            return False, None
    else:
        if _is_non_label_param(param_name, prop_schema):
            return False, None
        label = opt.get("label")
        if not isinstance(label, str) or not label.strip():
            return False, None
        val = label.strip()
    if not _matches_schema_type(val, prop_schema):
        return False, None
    return True, val


def _distinct_value_key(val: Any) -> str:
    """生成类型区分的可哈希键，用于检验多候选项的绑定值是否互不相同。"""
    if isinstance(val, bool):
        return f"bool:{val}"
    if isinstance(val, (int, float)):
        return f"num:{val}"
    if isinstance(val, str):
        return f"str:{val}"
    try:
        return "json:" + json.dumps(val, sort_keys=True, ensure_ascii=False)
    except Exception:
        return f"repr:{repr(val)}"


def infer_select_param(
    base_args: Optional[Dict[str, Any]],
    options: List[Dict[str, Any]],
    props: Dict[str, Any],
    required: Any = None,
    *,
    root_schema: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """依据工具 JSON Schema、原调用参数（base_args）与候选结构推导唯一的消歧目标参数。

    严格遵循 fail-closed 原则：
    - schema 缺失或含未支持 root 关键字时返回 None；
    - 所有未自带 opt["args"] 的候选项必须均能按目标参数 schema 合法绑定
      （非 label 白名单参数必须显式提供 value），且多候选（>=2）时绑定值必须两两不同；
    - 优先从原调用实际传入的非空 base_args 中推导唯一可绑定参数；若有多个，仅当恰好 1 个
      为必填参数时收窄，否则视为歧义返回 None；
    - 仅当 base_args 中无已传可绑定参数时，才在 schema 层面安全兜底：
      1) 存在唯一缺失的必填可绑定参数；或
      2) base_args 无任何非空非默认实参，且 schema 中恰好仅有 1 个白名单名称/查询类可绑定参数
         （如 search(query=None)）。
    """
    if root_schema is not None:
        if not isinstance(root_schema, dict):
            return None
        for rk in root_schema.keys():
            if rk not in _SUPPORTED_ROOT_SCHEMA_KEYS:
                return None
        if "additionalProperties" in root_schema and not isinstance(
            root_schema["additionalProperties"], bool
        ):
            return None
        if root_schema.get("type") not in (None, "object"):
            return None
        raw_req = root_schema.get("required")
        if raw_req is not None:
            if not isinstance(raw_req, list) or not all(
                isinstance(r, str) and r for r in raw_req
            ):
                return None
            required = raw_req
        else:
            required = []

    if required is None:
        required = []
    if not isinstance(required, list) or not all(
        isinstance(r, str) and r for r in required
    ):
        return None
    if not isinstance(props, dict) or not props:
        return None
    if not isinstance(options, list) or not options:
        return None

    unbound_opts = [
        o for o in options
        if not (isinstance(o, dict) and isinstance(o.get("args"), dict) and o.get("args"))
    ]
    if not unbound_opts:
        return None

    def _is_bindable(param_name: str) -> bool:
        pinfo = props.get(param_name)
        if not isinstance(pinfo, dict):
            return False
        keys = set()
        for o in unbound_opts:
            ok, val = _option_value_for_param(o, param_name, pinfo)
            if not ok:
                return False
            keys.add(_distinct_value_key(val))
        if len(unbound_opts) >= 2 and len(keys) < len(unbound_opts):
            return False
        return True

    req_set = set(required)
    norm_base = base_args if isinstance(base_args, dict) else {}

    # 1) 优先从原调用实际传入的非空参数中推导（消歧必然针对刚传入的模糊参数）
    passed_bindable: List[str] = []
    for k, v in norm_base.items():
        if not isinstance(k, str) or k not in props:
            continue
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        if _is_bindable(k):
            passed_bindable.append(k)

    if len(passed_bindable) == 1:
        return passed_bindable[0]
    if len(passed_bindable) > 1:
        req_passed = [k for k in passed_bindable if k in req_set]
        if len(req_passed) == 1:
            return req_passed[0]
        return None

    # 2) base_args 中无已传可绑定参数：检查是否存在唯一缺失的必填可绑定参数
    missing_req_bindable = [
        k for k in required
        if k in props
        and (
            k not in norm_base
            or norm_base[k] is None
            or (isinstance(norm_base[k], str) and not norm_base[k].strip())
        )
        and _is_bindable(k)
    ]
    if len(missing_req_bindable) == 1:
        return missing_req_bindable[0]
    if len(missing_req_bindable) > 1:
        return None

    # 3) 仅当 base_args 无任何非空非默认实参（如 search() / search(entity_type="material")）时，
    #    若 schema 中恰好只有 1 个白名单名称/查询类可绑定参数，则安全推导该参数
    has_non_default_base = False
    for k, v in norm_base.items():
        if not isinstance(k, str) or k not in props:
            has_non_default_base = True
            break
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        pinfo = props.get(k)
        if not (isinstance(pinfo, dict) and "default" in pinfo and _json_equal(v, pinfo["default"])):
            has_non_default_base = True
            break
    if not has_non_default_base:
        label_bindable = [
            k for k in props
            if not _is_non_label_param(k, props.get(k)) and _is_bindable(k)
        ]
        if len(label_bindable) == 1:
            return label_bindable[0]

    return None


def validate_and_bind_selection_args(
    sel: Dict[str, Any],
    opt: Dict[str, Any],
    props: Dict[str, Any],
    required: Any,
    *,
    root_schema: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """严格白名单校验并绑定确定性选单工具参数（任何未知根/字段 schema 关键字均 fail-closed）。"""
    if root_schema is not None:
        if not isinstance(root_schema, dict):
            return None, "invalid_root_schema"
        for rk in root_schema.keys():
            if rk not in _SUPPORTED_ROOT_SCHEMA_KEYS:
                return None, f"unsupported_root_schema_keyword:{rk}"
        if "additionalProperties" in root_schema and not isinstance(root_schema["additionalProperties"], bool):
            return None, "unsupported_root_additional_properties"
        if root_schema.get("type") not in (None, "object"):
            return None, "invalid_root_schema_type"
        raw_req = root_schema.get("required")
        if raw_req is not None:
            if not isinstance(raw_req, list) or not all(isinstance(r, str) and r for r in raw_req):
                return None, "malformed_required_schema"
            required = raw_req
        else:
            required = []

    if required is None:
        required = []
    if not isinstance(required, list) or not all(isinstance(r, str) and r for r in required):
        return None, "malformed_required_schema"
    if not isinstance(props, dict) or not props:
        return None, "missing_schema"

    base_args = dict(sel.get("base_args") or {})
    select_param = sel.get("select_param")
    has_explicit_select_param = isinstance(select_param, str) and bool(select_param.strip())
    select_param = select_param.strip() if has_explicit_select_param else None

    # 合并 opt["args"] 之前先校验 base_args 中所有已提供的非 select_param 参数，
    # 防止无效/空标识符（如 warehouse_id=None）在合并阶段被 opt["args"] 静默覆写掩盖
    for bk, bv in base_args.items():
        if bk == select_param:
            continue
        if not isinstance(bk, str) or not bk or bk not in props:
            return None, f"unknown_base_arg:{bk}"
        if _is_non_label_param(bk, props.get(bk)) and _is_blank_or_empty_identifier_value(bv):
            return None, f"invalid_base_identifier:{bk}"
        if bk in required and (bv is None or (isinstance(bv, str) and not bv.strip())):
            return None, f"blank_base_required:{bk}"
        if not _matches_schema_type(bv, props.get(bk)):
            return None, f"base_arg_type_mismatch:{bk}"

    args = dict(base_args)

    opt_args = opt.get("args")
    has_opt_args = isinstance(opt_args, dict)
    if has_opt_args:
        if not opt_args:
            return None, "empty_opt_args"
        for k, v in opt_args.items():
            if not isinstance(k, str) or not k:
                return None, "invalid_opt_arg_key"
            if k not in props:
                return None, f"unknown_opt_arg:{k}"
            if _is_non_label_param(k, props.get(k)) and _is_blank_or_empty_identifier_value(v):
                return None, f"invalid_opt_identifier:{k}"
            if isinstance(v, str) and not v.strip() and k in required:
                return None, f"blank_opt_arg:{k}"
            if not _matches_schema_type(v, props.get(k)):
                return None, f"opt_arg_type_mismatch:{k}"
            if (
                k != select_param
                and k in base_args
                and base_args[k] not in (None, "")
                and base_args[k] != v
            ):
                return None, f"opt_arg_conflict:{k}"
            args[k] = v

    need_bind_select_param = not (has_opt_args and (not select_param or select_param in opt_args))
    if need_bind_select_param:
        if not select_param:
            return None, "missing_select_param"
        if select_param not in props:
            return None, f"unknown_select_param:{select_param}"
        pinfo = props.get(select_param)
        if "value" in opt and opt["value"] is not None:
            target_value = opt["value"]
            if _is_non_label_param(select_param, pinfo) and _is_blank_or_empty_identifier_value(target_value):
                return None, f"empty_value_for:{select_param}"
        else:
            if _is_non_label_param(select_param, pinfo):
                return None, f"missing_value_for:{select_param}"
            label = opt.get("label")
            if not isinstance(label, str) or not label.strip():
                return None, f"missing_label_for:{select_param}"
            target_value = label.strip()
        if not _matches_schema_type(target_value, pinfo):
            return None, f"select_param_type_mismatch:{select_param}"
        args[select_param] = target_value

    # 校验并仅在参数完全缺失时才允许使用 schema 显式 default（已提供空白/非法值绝不用 default 掩盖）
    for req_key in required:
        pinfo = props.get(req_key)
        if req_key in args:
            cur_val = args[req_key]
            if cur_val is None or (isinstance(cur_val, str) and not cur_val.strip()):
                return None, f"blank_required:{req_key}"
            if _is_non_label_param(req_key, pinfo) and _is_blank_or_empty_identifier_value(cur_val):
                return None, f"empty_required_identifier:{req_key}"
            if not _matches_schema_type(cur_val, pinfo):
                return None, f"required_type_mismatch:{req_key}"
            continue
        if isinstance(pinfo, dict) and "default" in pinfo and pinfo["default"] is not None:
            default_val = pinfo["default"]
            if isinstance(default_val, str) and not default_val.strip():
                return None, f"blank_default:{req_key}"
            if _is_non_label_param(req_key, pinfo) and _is_blank_or_empty_identifier_value(default_val):
                return None, f"empty_default_identifier:{req_key}"
            if not _matches_schema_type(default_val, pinfo):
                return None, f"invalid_default:{req_key}"
            args[req_key] = default_val
            continue
        return None, f"missing_required:{req_key}"

    # 对最终完整参数对象（含可选字段、opt["args"] 与原有 base_args）做全量 schema 与非空标识符校验
    for k, v in list(args.items()):
        if k not in props:
            return None, f"unknown_arg:{k}"
        if _is_non_label_param(k, props.get(k)) and _is_blank_or_empty_identifier_value(v):
            return None, f"invalid_identifier_arg:{k}"
        if isinstance(v, str) and not v.strip() and k in required:
            return None, f"blank_identifier_arg:{k}"
        if not _matches_schema_type(v, props.get(k)):
            return None, f"arg_type_mismatch:{k}"

    if _has_invalid_nested_identifiers(args):
        return None, "invalid_nested_identifier"

    return args, None


def _sanitize_ascii_detail(raw: str, fallback: str = "") -> str:
    """将副标题过滤为可打印 ASCII，兼容设备端 16px ASCII 字体显示。"""
    cleaned = "".join(ch for ch in (raw or "") if 0x20 <= ord(ch) <= 0x7E).strip(" |·-")
    if cleaned:
        return cleaned
    return "".join(ch for ch in (fallback or "") if 0x20 <= ord(ch) <= 0x7E).strip(" |·-")


def format_selection_prompt(
    sel: Dict[str, Any],
    *,
    has_screen_ui: bool = False,
    prompts: Optional[SelectionPrompts] = None,
) -> str:
    """格式化语音播报的选单提示文案（支持多语言 prompts 扩展位）。"""
    p = prompts or get_selection_prompts()
    opts = (sel.get("options") or [])[:MAX_SELECTION_OPTIONS]
    if not opts:
        return p.default_title

    action_word = sel.get("action_label") or p.default_action_word
    qty = (sel.get("base_args") or {}).get("quantity")
    qty_suffix = p.qty_suffix_tmpl.format(qty=qty) if qty else ""

    if len(opts) == 1:
        tmpl = p.single_screen_tmpl if has_screen_ui else p.single_voice_tmpl
        return tmpl.format(
            label=opts[0].get("label", ""),
            action=action_word,
            qty_suffix=qty_suffix,
        )

    parts = []
    for i, opt in enumerate(opts):
        prefix = p.ordinal_prefixes[i] if i < len(p.ordinal_prefixes) else f"第{i + 1}个"
        parts.append(f"{prefix}，{opt.get('label', '')}" if p.list_sep == "；" else f"{prefix}: {opt.get('label', '')}")
    listed = p.list_sep.join(parts)
    tmpl = p.multi_screen_tmpl if has_screen_ui else p.multi_voice_tmpl
    return tmpl.format(
        count=len(opts),
        listed=listed,
        action=action_word,
        qty_suffix=qty_suffix,
    )


def build_ui_options_payload(
    sel: Dict[str, Any],
    *,
    prompts: Optional[SelectionPrompts] = None,
    timeout_sec: int = DEFAULT_UI_SELECTOR_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """构造设备端 self.ui.show_options 工具调用参数（含可选 cancel_label）。"""
    p = prompts or get_selection_prompts()
    opts_out = []
    for o in (sel.get("options") or [])[:MAX_SELECTION_OPTIONS]:
        raw_det = str(o.get("detail") or o.get("sku") or o.get("id") or "")
        fallback_code = str(o.get("sku") or o.get("id") or "")
        opts_out.append(
            {
                "label": str(o.get("label") or ""),
                "detail": _sanitize_ascii_detail(raw_det, fallback=fallback_code),
            }
        )

    title = str(sel.get("title") or "").strip()
    if not title:
        action_word = sel.get("action_label")
        base_title = f"选择{action_word}" if (action_word and p.cancel_label == "取消") else (action_word or p.default_title)
        qty = (sel.get("base_args") or {}).get("quantity")
        title = f"{base_title} x{qty}" if qty else base_title

    cancel_label = sel.get("cancel_label") or p.cancel_label
    return {
        "id": sel["id"],
        "title": title,
        "options": json.dumps(opts_out, ensure_ascii=False),
        "timeout_sec": int(timeout_sec),
        "cancel_label": cancel_label,
    }


def _candidate_to_option(c: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """从通用 MCP 候选对象提取标准选项 dict。"""
    if not isinstance(c, dict):
        return None
    label = str(c.get("label") or c.get("name") or c.get("title") or "").strip()
    if not label:
        return None
    code = str(c.get("sku") or c.get("id") or c.get("code") or "").strip()
    detail = str(c.get("detail") or "").strip()
    if not detail:
        parts = []
        qty = c.get("stock")
        if qty is None:
            qty = c.get("quantity", c.get("qty"))
        if qty is not None:
            unit = str(c.get("unit") or "").strip()
            parts.append(f"{qty}{unit}")
        loc = str(c.get("location") or "").strip()
        if loc:
            parts.append(loc)
        if not parts and code:
            parts.append(code)
        detail = " | ".join(parts)
    opt: Dict[str, Any] = {"label": label, "sku": code, "detail": detail}
    if isinstance(c.get("args"), dict):
        opt["args"] = dict(c["args"])
    if "value" in c:
        opt["value"] = c["value"]
    return opt


def candidate_dedup_key(opt: Dict[str, Any]) -> str:
    """为候选项生成稳定的可哈希去重键，兼容 dict/list 等不可哈希 value，杜绝 TypeError。"""
    sku = opt.get("sku")
    if isinstance(sku, str) and sku.strip():
        return f"sku:{sku.strip()}"
    val = opt.get("value")
    if val is not None:
        if isinstance(val, (str, int, float, bool)):
            return f"val:{val}"
        try:
            return "val:" + json.dumps(val, sort_keys=True, ensure_ascii=False)
        except Exception:
            return f"val:{repr(val)}"
    return f"lbl:{opt.get('label', '')}"


def extract_candidates_from_tool_result(
    tool_name: str,
    tool_args: Dict[str, Any],
    raw_result: Any,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """从通用 MCP 工具返回中提取：
    1) ``ask_spec``：当满足 ``ok=false, say_kind="ask", data.candidates`` 契约且绝非
       ``executed="unknown"``/``executed=True`` 时返回待建选单信息；
    2) ``recent_items``：当工具成功返回对象/列表数据时，提取最近查询对象列表供后续消歧。
    """
    if isinstance(raw_result, str):
        try:
            d = json.loads(raw_result)
        except Exception:
            return None, []
    elif isinstance(raw_result, dict):
        d = raw_result
    else:
        return None, []

    if not isinstance(d, dict):
        return None, []

    data = d.get("data")
    ask_spec = None

    executed_flag = d.get("executed")
    is_uncertain_or_done = (
        executed_flag is True
        or (isinstance(executed_flag, str) and executed_flag.strip().lower() == "unknown")
    )
    cands = data.get("candidates") if isinstance(data, dict) else None
    if (
        not is_uncertain_or_done
        and d.get("ok") is False
        and d.get("say_kind") == "ask"
        and isinstance(cands, list)
        and len(cands) >= 1
    ):
        opts = []
        for c in cands[:MAX_SELECTION_OPTIONS]:
            opt = _candidate_to_option(c)
            if opt is not None:
                opts.append(opt)
        if opts:
            ask_spec = {
                "action": tool_name,
                "base_args": dict(tool_args or {}),
                "options": opts,
                "select_param": (
                    (data.get("select_param") if isinstance(data, dict) else None)
                    or d.get("select_param")
                ),
                "title": data.get("title") if isinstance(data, dict) else None,
                "action_label": data.get("action_label") if isinstance(data, dict) else None,
                "cancel_label": data.get("cancel_label") if isinstance(data, dict) else None,
            }
            if d.get("awaiting_confirm"):
                ask_spec["awaiting_confirm"] = d.get("awaiting_confirm")

    recent_items: List[Dict[str, Any]] = []
    if d.get("ok") is True and data is not None:
        seen = set()
        raw_items: List[Dict[str, Any]] = []
        if isinstance(data, list):
            raw_items = [it for it in data[:MAX_SELECTION_OPTIONS] if isinstance(it, dict)]
        elif isinstance(data, dict):
            list_found = False
            for key in ("items", "results", "records", "candidates", "materials", "options"):
                if isinstance(data.get(key), list):
                    raw_items = [
                        it for it in data[key][:MAX_SELECTION_OPTIONS] if isinstance(it, dict)
                    ]
                    list_found = True
                    break
            if not list_found and (data.get("name") or data.get("label") or data.get("title")):
                item_copy = dict(data)
                locs = data.get("locations")
                if not item_copy.get("location") and isinstance(locs, list) and locs:
                    first_loc = locs[0]
                    if isinstance(first_loc, dict) and first_loc.get("location"):
                        item_copy["location"] = first_loc["location"]
                raw_items = [item_copy]

        for it in raw_items:
            opt = _candidate_to_option(it)
            if not opt:
                continue
            dedupe_key = candidate_dedup_key(opt)
            if dedupe_key not in seen:
                seen.add(dedupe_key)
                recent_items.append(opt)

    return ask_spec, recent_items


def format_tool_exec_reply(
    raw_result: Any,
    *,
    prompts: Optional[SelectionPrompts] = None,
    is_write: bool = True,
    write_guard: Optional[WriteGuard] = None,
) -> str:
    """通用 MCP 工具执行结果播报格式化：严格基于三态分类，避免与真实状态矛盾的文案透出。"""
    p = prompts or get_selection_prompts()
    wg = write_guard or WriteGuard()
    state = wg.classify_tool_result_state(raw_result, is_write=is_write)

    parsed = None
    if isinstance(raw_result, dict):
        parsed = raw_result
    elif isinstance(raw_result, str):
        stripped = raw_result.strip()
        if not stripped:
            return p.default_exec_unknown if state == STATE_UNKNOWN else p.default_exec_fail
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                parsed = obj
            else:
                return p.default_exec_unknown if state == STATE_UNKNOWN else stripped
        except Exception:
            return p.default_exec_unknown if state == STATE_UNKNOWN else stripped
    elif raw_result is None:
        return p.default_exec_unknown if state == STATE_UNKNOWN else p.default_exec_fail
    else:
        return p.default_exec_unknown if state == STATE_UNKNOWN else str(raw_result)

    say = None
    for key in ("say", "message", "msg", "text"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            say = val.strip()
            break

    if state == STATE_UNKNOWN:
        # 写工具状态未知时一律使用确定性核对提示，绝不透出可能误导成功或诱导重试的任意 say 文本
        return p.default_exec_unknown

    if state == STATE_CONFIRMED_SUCCESS:
        return say or p.default_exec_ok

    # confirmed_not_executed：拒绝与失败状态矛盾的虚假成功 say
    if say and not wg.is_false_write_claim(say):
        return say
    err = parsed.get("error")
    if isinstance(err, str) and err.strip() and not wg.is_false_write_claim(err):
        return err.strip()
    return p.default_exec_fail
