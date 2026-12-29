# -*- coding: utf-8 -*-
"""通用选单状态机（Route 1/2）、WriteGuard 防幻觉护栏、Few-shot 晚到补注与
OVS TTS 数字/型号保护切分 单测（本地不连服务器）。

两种跑法：

1. pytest（本机 venv）::

       cd main/xiaozhi-server && .venv/bin/python -m pytest test/test_ui_selector_and_write_guard.py -q

2. 容器内 stdin（现场盒子无 pytest，也不往容器写文件）::

       docker exec -i -w /opt/xiaozhi-esp32-server xiaozhi-server \
           python3 - < main/xiaozhi-server/test/test_ui_selector_and_write_guard.py
"""
import asyncio
import json
import os
import queue
import sys
import threading
import time
import uuid
from types import SimpleNamespace


# ---------------------------------------------------------------------------
# 运行环境自举（与其它单测文件保持一致）
# ---------------------------------------------------------------------------
def _bootstrap():
    import importlib
    from types import SimpleNamespace

    roots = []
    if "__file__" in globals():
        roots.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cwd = os.getcwd()
    roots += [cwd, os.path.join(cwd, "main", "xiaozhi-server")]
    for root in reversed(roots):
        if os.path.isdir(os.path.join(root, "core")) and root not in sys.path:
            sys.path.insert(0, root)
    for mod in ("av", "opuslib_next"):
        try:
            importlib.import_module(mod)
        except ImportError:
            sys.modules[mod] = SimpleNamespace()


_bootstrap()

import core.connection as conn_mod  # noqa: E402
from core.connection import ConnectionHandler  # noqa: E402
from core.handle.textMessageHandlerRegistry import TextMessageHandlerRegistry  # noqa: E402
from core.handle.textMessageProcessor import TextMessageProcessor  # noqa: E402
from core.providers.asr.base import ASRProviderBase  # noqa: E402
import core.providers.tts.openvoicestream_tts as ovs  # noqa: E402
from core.providers.tts.base import TTSProviderBase  # noqa: E402
from core.providers.tts.dto.dto import (  # noqa: E402
    ContentType,
    InterfaceType,
    SentenceType,
    TTSMessageDTO,
)
from core.utils.dialogue import Dialogue, Message  # noqa: E402
from core.utils.ui_selector import (  # noqa: E402
    SELECTION_TTL_SEC,
    build_ui_options_payload,
    extract_candidates_from_tool_result,
    extract_qty_from_utterance,
    format_selection_prompt,
    format_tool_exec_reply,
    get_selection_prompts,
    has_explicit_target,
    infer_select_param,
    parse_selection_reply,
    strip_syntax_to_target,
    validate_and_bind_selection_args,
)
from core.utils.write_guard import (  # noqa: E402
    DEFAULT_CLARIFICATION_REPLY,
    DEFAULT_UNKNOWN_WRITE_REPLY,
    STATE_CONFIRMED_NOT_EXECUTED,
    STATE_CONFIRMED_SUCCESS,
    STATE_UNKNOWN,
    WriteGuard,
)
from core.utils.turn_guard import TurnContext, extract_text_tool_calls  # noqa: E402
from plugins_func.register import Action, ActionResponse  # noqa: E402
from config.logger import setup_logging  # noqa: E402


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
class FakeTTS:
    def __init__(self):
        self.tts_text_queue = queue.Queue()
        self.tts_audio_queue = queue.Queue()
        self.tts_audio_first_sentence = False
        self.stored = {}
        self.spoken = []

    def store_tts_text(self, sentence_id, text):
        self.stored[sentence_id] = text

    def tts_one_sentence(self, conn, content_type, content_detail=None, **kw):
        self.spoken.append(content_detail)


class FakeWebSocket:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(msg)


class FakeRateController:
    def __init__(self):
        self.reset_calls = 0

    def reset(self):
        self.reset_calls += 1


class FakeFuncHandler:
    def __init__(self, tools=None, results=None):
        self._tools = list(tools or [])
        self._results = list(results or [])
        self.calls = []

    def get_functions(self):
        return list(self._tools)

    async def handle_llm_function_call(self, conn, tool_call_data):
        self.calls.append(dict(tool_call_data))
        if self._results:
            return self._results.pop(0)
        return ActionResponse(
            action=Action.REQLLM,
            result=json.dumps({"ok": True, "executed": True, "say": "已完成执行。"}, ensure_ascii=False),
        )


class ScriptedLLM:
    def __init__(self, calls):
        self.calls = list(calls)
        self.seen_messages = []

    def _next(self, messages):
        self.seen_messages.append(messages)
        kind, payload = self.calls.pop(0)
        if kind == "raise":
            raise Exception(payload)
        return iter(payload)

    def response_with_functions(self, session_id, messages, functions=None, **kw):
        return self._next(messages)

    def response(self, session_id, messages, **kw):
        return self._next(messages)


def tool_call_chunk(call_id, name, args):
    args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=args_str),
    )


def drain_queue(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def make_conn(config=None, features=None, tools=None, llm=None, tool_results=None):
    conn = object.__new__(ConnectionHandler)
    conn.config = dict(config or {})
    conn.logger = setup_logging()
    conn.session_id = uuid.uuid4().hex
    conn.sentence_id = None
    conn.dialogue = Dialogue()
    conn.dialogue.dialogue.append(
        Message(role="system", content="你是小智。<context>{{current_time}}</context>")
    )
    conn.tts = FakeTTS()
    conn.websocket = FakeWebSocket()
    conn.audio_rate_controller = FakeRateController()
    conn.client_abort = False
    conn.client_is_speaking = False
    conn.stop_event = threading.Event()
    conn.intent_type = "function_call"
    conn.func_handler = FakeFuncHandler(tools=tools, results=tool_results)
    conn.llm = llm
    conn.memory = None
    conn.loop = None
    conn.executor = None
    conn.read_config_from_api = False
    conn.features = {"emoji": False}
    if features:
        conn.features.update(features)
    conn.current_speaker = None
    conn.system_introduced_speakers = set()
    conn._pending_tool_answer = False
    conn._turn_tts_closed = False
    conn._last_tool_result_text = None
    conn._pending_selection = None
    conn._recent_candidates = []
    conn._selection_lock = threading.Lock()
    conn._ui_rpc_seq = 0
    conn._write_guard = WriteGuard(
        fallback_reply=conn.config.get("write_guard_fallback_reply"),
        failed_write_reply=conn.config.get("write_guard_failed_reply"),
    )
    conn._hold_tts_for_write_guard = False
    conn._turn_write_intent = False
    conn._turn_write_tool_succeeded = False
    conn._turn_write_tool_failed = False
    conn.asr = None
    conn.asr_audio = []
    conn.client_audio_buffer = bytearray()
    conn.client_have_voice = False
    conn.client_voice_stop = False
    conn.client_voice_window = []
    conn.last_is_voice = False
    conn.vad_last_voice_time = 0.0
    conn.client_listen_mode = "auto"
    conn._last_audio_frame_ts = None
    conn._listen_timeout_task = None
    conn._llm_prefix_last_md5 = None
    conn._llm_prefix_last_tools = None
    conn._llm_prefix_last_tool_names = None
    conn._llm_prefix_warmup_task = None
    conn._llm_prefix_warmup_lock = threading.Lock()
    conn._llm_prefix_warmup_pending = False
    conn._llm_chat_active = 0
    return conn


def make_tts_provider(**over):
    p = object.__new__(ovs.TTSProvider)
    TTSProviderBase.__init__(p, {}, False)
    p.interface_type = InterfaceType.SINGLE_STREAM
    p.base_url = "http://127.0.0.1:8621"
    p.api_url = f"{p.base_url}/tts/stream"
    p.api_key = ""
    p.speaker_id = None
    p.sid = None
    p.speaker_embedding_b64 = None
    p.available_speakers = {}
    p.speed = 1.0
    p.pitch = None
    p.language = None
    p.timeout = 30
    p.audio_format = "pcm"
    p.opus_encoder = None
    p.opus_sample_rate = None
    p.pcm_buffer = bytearray()
    p.subsequent_sentence_min_chars = 32
    p.tts_max_retries = 2
    p.retry_max_delay = 1.5
    p.retry_budget_seconds = 3.0
    p._closed = False
    p._collect_frames = None
    p._synth_lock = threading.Lock()
    p.conn = SimpleNamespace(
        stop_event=threading.Event(),
        client_abort=False,
        sentence_id=None,
        audio_format="pcm",
        sample_rate=16000,
    )
    for k, v in over.items():
        setattr(p, k, v)
    return p


def _run_in_bg_loop(fn):
    """在独立事件循环线程上跑异步回调，同步调用被测线程入口。"""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _runner():
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    ready.wait(timeout=2)
    try:
        return fn(loop)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=2)
        assert not th.is_alive(), "后台事件循环线程应在超时内正常退出"
        loop.close()


# ===========================================================================
# 1. 选单解析（序号 / 取消 / 单项确认 / 唯一关键词 / 无关话题）
# ===========================================================================
def test_parse_selection_reply():
    opts = [
        {"label": "螺母 M4", "sku": "NUT-M4"},
        {"label": "螺栓 M4x12", "sku": "BOLT-M4X12"},
        {"label": "垫片 M4", "sku": "WASH-M4"},
    ]
    # 序号（中/英/位置词）
    assert parse_selection_reply("第一个", opts) == ("select", 0)
    assert parse_selection_reply("选第2个吧", opts) == ("select", 1)
    assert parse_selection_reply("要三号", opts) == ("select", 2)
    assert parse_selection_reply("选2", opts) == ("select", 1)
    # 架构减法（B2）：不再接受歧义位置词（前者/后者/最后一个）
    assert parse_selection_reply("前者", opts) is None
    assert parse_selection_reply("后者", opts) is None
    assert parse_selection_reply("最后一个", opts) is None
    assert parse_selection_reply("option 3", opts) == ("select", 2)
    assert parse_selection_reply("2nd", opts) == ("select", 1)
    # 越界序号应忽略
    assert parse_selection_reply("第五个", opts) is None

    # 取消
    for phrase in ("取消", "算了", "不要了", "不用出库吧", "不选了啊", "cancel"):
        assert parse_selection_reply(phrase, opts) == ("cancel", None), phrase

    # 精确 SKU/ID 全句直选（架构减法：不再做产品 label 子串模糊直选，杜绝包装数量误触发）
    assert parse_selection_reply("NUT-M4", opts) == ("select", 0)
    assert parse_selection_reply("washm4", opts) == ("select", 2)
    assert parse_selection_reply("我要螺母", opts) is None
    assert parse_selection_reply("螺栓吧", opts) is None
    assert parse_selection_reply("M4", opts) is None  # 非完整 SKU，不误选

    # 单项确认仅在 1 个候选时生效
    assert parse_selection_reply("确认", [opts[0]]) == ("select", 0)
    assert parse_selection_reply("好的", [opts[0]]) == ("select", 0)
    assert parse_selection_reply("确认", opts) is None

    # 无关话题
    assert parse_selection_reply("今天天气怎么样", opts) is None
    assert parse_selection_reply("帮我查一下明天的日程", opts) is None


# ===========================================================================
# 2. 纯句法无硬编码目标检测
# ===========================================================================
def test_pure_syntactic_target_detection():
    # 模糊无目标（剩余有效字数 < 2）：应返回 False（触发消歧）
    ambiguous = [
        "出库一个吧",
        "帮我入库两件啊",
        "那就领用3个呗",
        "拿两个",
        "把这个出库一下",
        "把刚才那个出库两件",
        "删除这个吧",
        "出库吧",
        "帮我出库5",
        "先出库一个吧",
        "stock out 2 pcs please",
        "delete it please",
    ]
    for q in ambiguous:
        assert not has_explicit_target(q), f"应判为无明确目标: {q!r} -> {strip_syntax_to_target(q)!r}"

    # 显式指定目标（跨行业/型号/易误伤字，零硬编码词表）：应返回 True（放行给 LLM）
    explicit = [
        "出库一个轴承",
        "出库一件M4",
        "出库一个6204",
        "出库 F1-02 两件",
        "出库一个先导",     # 含易被误剥离的「先」
        "出库一件套装",     # 含易被误剥离的「套」
        "把先导出库一个",
        "下单两杯拿铁",
        "删除周报文档",
        "关闭客厅灯光",
        "预订明天的会议室",
        "order 2 espresso",
        "delete budget report",
    ]
    for q in explicit:
        assert has_explicit_target(q), f"应判为已指定目标: {q!r} -> {strip_syntax_to_target(q)!r}"


def test_ambiguous_followup_triggers_selection_and_explicit_passes_through():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "order_drink",
                "description": "点单",
                "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
            },
        }
    ]
    # 场景 A：无目标模糊写意图 -> 拦截并弹出选单，不调 LLM
    def _run_ambiguous(loop):
        conn = make_conn(
            features={"ui_selector": True},
            tools=tools,
            llm=ScriptedLLM([]),  # 若被调用会直接抛 IndexError
        )
        conn.loop = loop
        conn._recent_candidates = [
            {"label": "拿铁", "sku": "LATTE-01", "detail": "28元 | 热"},
            {"label": "美式", "sku": "AMER-01", "detail": "22元 | 冰"},
        ]
        conn.chat("下单两份吧")
        # 等待异步 websocket.send 落盘
        fut = asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop)
        fut.result(timeout=2)
        assert conn._pending_selection is not None
        assert len(conn._pending_selection["options"]) == 2
        assert len(conn.websocket.sent) == 1
        mcp_msg = json.loads(conn.websocket.sent[0])
        assert mcp_msg["type"] == "mcp"
        assert mcp_msg["payload"]["params"]["name"] == "self.ui.show_options"
        args = mcp_msg["payload"]["params"]["arguments"]
        assert args["cancel_label"] == "取消"
        opts_sent = json.loads(args["options"])
        assert opts_sent[0]["label"] == "拿铁"
        assert opts_sent[0]["detail"] == "28"  # 非 ASCII 已过滤

    _run_in_bg_loop(_run_ambiguous)

    # 场景 B：显式指定了新目标「卡布奇诺」-> 不拦截，放行给 LLM
    llm = ScriptedLLM([
        ("chunks", [("", [tool_call_chunk("tc_da", "direct_answer", {"response": "好的，马上为您下单卡布奇诺。"})])]),
    ])
    conn2 = make_conn(tools=tools, llm=llm)
    conn2._recent_candidates = [
        {"label": "拿铁", "sku": "LATTE-01", "detail": "28"},
        {"label": "美式", "sku": "AMER-01", "detail": "22"},
    ]
    conn2.chat("帮我下单两杯卡布奇诺")
    assert conn2._pending_selection is None
    assert len(llm.seen_messages) == 1


# ===========================================================================
# 3. 通用 MCP 返回契约 (ok=false, say_kind="ask", data.candidates) & 多语言扩展位
# ===========================================================================
def test_generic_mcp_ask_contract_and_ui_push():
    tool_schema = {
        "type": "function",
        "function": {
            "name": "book_meeting_room",
            "description": "预订会议室",
            "parameters": {
                "type": "object",
                "properties": {
                    "room_name": {"type": "string"},
                    "duration_min": {"type": "integer"},
                },
                "required": ["room_name"],
            },
        },
    }
    ask_payload = json.dumps(
        {
            "ok": False,
            "say_kind": "ask",
            "say": "找到多个会议室，请选择",
            "data": {
                "select_param": "room_name",
                "action_label": "预订",
                "candidates": [
                    {"name": "A区大会议室", "id": "RM-A01", "detail": "12人 | 3F-A01"},
                    {"name": "B区小会议室", "id": "RM-B02", "detail": "6人 | 3F-B02"},
                ],
            },
        },
        ensure_ascii=False,
    )

    def _run(loop):
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "book_meeting_room", {"room_name": "会议室", "duration_min": 60})])]),
        ])
        conn = make_conn(
            features={"ui_selector": True},
            tools=[tool_schema],
            llm=llm,
            tool_results=[ActionResponse(action=Action.REQLLM, result=ask_payload)],
        )
        conn.loop = loop
        conn.chat("帮我预订一小时会议室")
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(timeout=2)

        # 未触发第二次 LLM 推理（跳过二次推理）
        assert len(llm.seen_messages) == 1
        assert conn._pending_selection is not None
        assert conn._pending_selection["action"] == "book_meeting_room"
        assert conn._pending_selection["select_param"] == "room_name"

        # LAST 只发了一次（不重复关闭 TTS）
        tts_items = drain_queue(conn.tts.tts_text_queue)
        last_cnt = sum(1 for it in tts_items if it.sentence_type == SentenceType.LAST)
        assert last_cnt == 1, f"LAST 应只发 1 次，实际 {last_cnt}"

        # 设备收到 self.ui.show_options 且包含 cancel_label 与纯 ASCII detail
        assert len(conn.websocket.sent) == 1
        env = json.loads(conn.websocket.sent[0])
        params = env["payload"]["params"]
        assert params["name"] == "self.ui.show_options"
        assert params["arguments"]["cancel_label"] == "取消"
        opts = json.loads(params["arguments"]["options"])
        assert opts[0] == {"label": "A区大会议室", "detail": "12 | 3F-A01"}

        # 语音换新话题：清掉选单并下发 self.ui.dismiss_options
        conn.llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc2", "direct_answer", {"response": "今天晴天。"})])]),
        ])
        conn.chat("今天天气怎么样")
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(timeout=2)
        assert conn._pending_selection is None
        dismiss_env = json.loads(conn.websocket.sent[-1])
        assert dismiss_env["payload"]["params"]["name"] == "self.ui.dismiss_options"

    _run_in_bg_loop(_run)

    # 验证多语言扩展位（PR #2 预留）
    en_prompts = get_selection_prompts("en")
    sel = {"id": "sel_en", "options": [{"label": "Alpha", "detail": "A1"}, {"label": "Beta", "detail": "B2"}]}
    payload_en = build_ui_options_payload(sel, prompts=en_prompts)
    assert payload_en["cancel_label"] == "Cancel"
    assert "Select on screen" in format_selection_prompt(sel, has_screen_ui=True, prompts=en_prompts)


# ===========================================================================
# 4. ui_select 确定性执行、抢点中止 TTS、路由注册与防重放
# ===========================================================================
def test_ui_select_deterministic_exec_interrupt_tts_and_anti_replay():
    def _run(loop):
        tool_schema = {
            "type": "function",
            "function": {
                "name": "book_meeting_room",
                "parameters": {
                    "type": "object",
                    "properties": {"room_name": {"type": "string"}, "duration_min": {"type": "integer"}},
                    "required": ["room_name"],
                },
            },
        }
        exec_ok = json.dumps(
            {"ok": True, "executed": True, "say": "已成功预订 B区小会议室 60 分钟。"},
            ensure_ascii=False,
        )
        conn = make_conn(
            features={"ui_selector": True},
            tools=[tool_schema],
            llm=ScriptedLLM([]),  # 确定性执行，绝不调用 LLM
            tool_results=[ActionResponse(action=Action.REQLLM, result=exec_ok)],
        )
        conn.loop = loop
        old_sid = "old_prompt_sentence_id"
        conn.sentence_id = old_sid
        conn.client_is_speaking = True
        # 模拟上一句选单提示还在 TTS 队列里没播完（用户抢点）
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=old_sid,
                sentence_type=SentenceType.MIDDLE,
                content_type=ContentType.TEXT,
                content_detail="残余提示语",
            )
        )
        conn.tts.tts_audio_queue.put((SentenceType.MIDDLE, b"\x00\x01", None, old_sid))

        sel = {
            "id": "sel_live_01",
            "action": "book_meeting_room",
            "select_param": "room_name",
            "base_args": {"duration_min": 60},
            "options": [
                {"label": "A区大会议室", "sku": "RM-A01", "detail": "3F-A01"},
                {"label": "B区小会议室", "sku": "RM-B02", "detail": "3F-B02"},
            ],
            "created_at": time.monotonic(),
        }
        conn._pending_selection = sel

        # (a) 不匹配 id：被拒绝，原选单不受影响
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_wrong", "action": "select", "index": 0})
        assert conn._pending_selection is sel
        assert conn.func_handler.calls == []

        # (b) 通过 TextMessageProcessor 正式路由派发有效事件（验证注册表接入）
        processor = TextMessageProcessor(TextMessageHandlerRegistry())
        raw_evt = json.dumps({"type": "ui_select", "id": "sel_live_01", "action": "select", "index": 1})
        asyncio.run_coroutine_threadsafe(processor.process_message(conn, raw_evt), loop).result(timeout=2)

        # 验证抢点中止：旧队列被清空、流控器被 reset、sentence_id 切换、先发 tts stop 再发 tts start
        assert conn.sentence_id != old_sid
        assert conn.audio_rate_controller.reset_calls == 1
        assert conn.tts.tts_audio_queue.empty()
        ws_events = [json.loads(m) for m in conn.websocket.sent]
        tts_states = [e.get("state") for e in ws_events if e.get("type") == "tts"]
        assert tts_states == ["stop", "start"], f"抢点应先 stop 再 start: {tts_states}"

        # 验证零 LLM 确定性执行 + 播报工具返回 say + 三段式历史
        assert len(conn.func_handler.calls) == 1
        call = conn.func_handler.calls[0]
        assert call["name"] == "book_meeting_room"
        assert json.loads(call["arguments"]) == {"duration_min": 60, "room_name": "B区小会议室"}
        tts_items = drain_queue(conn.tts.tts_text_queue)
        texts = [it.content_detail for it in tts_items if it.content_type == ContentType.TEXT]
        assert texts == ["已成功预订 B区小会议室 60 分钟。"], texts
        assert all(it.sentence_id == conn.sentence_id for it in tts_items)
        roles = [m.role for m in conn.dialogue.dialogue[-4:]]
        assert roles == ["user", "assistant", "tool", "assistant"], roles

        # (c) 防重放：同一事件再发一次，绝不重复执行
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_live_01", "action": "select", "index": 1})
        assert len(conn.func_handler.calls) == 1

        # (d) 过期 TTL 选单：拒绝执行并清理
        conn._pending_selection = {
            "id": "sel_expired",
            "action": "book_meeting_room",
            "base_args": {},
            "options": [{"label": "A"}],
            "created_at": time.monotonic() - SELECTION_TTL_SEC - 5.0,
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_expired", "action": "select", "index": 0})
        assert conn._pending_selection is None
        assert len(conn.func_handler.calls) == 1

        # (e) 取消事件：播报取消语且不调工具
        conn._pending_selection = {
            "id": "sel_cancel",
            "action": "book_meeting_room",
            "base_args": {},
            "options": [{"label": "A"}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_cancel", "action": "cancel", "index": -1})
        assert conn._pending_selection is None
        assert len(conn.func_handler.calls) == 1
        cancel_texts = [
            it.content_detail
            for it in drain_queue(conn.tts.tts_text_queue)
            if it.content_type == ContentType.TEXT
        ]
        assert cancel_texts == ["好的，已取消。"]

    _run_in_bg_loop(_run)


# ===========================================================================
# 5. WriteGuard 写操作防幻觉拦截 + 正常查询不误杀 + 0 延迟流式
# ===========================================================================
def test_write_guard_unit_patterns():
    wg = WriteGuard()
    # 写意图识别
    assert wg.is_write_intent("出库两个螺母")
    assert wg.is_write_intent("帮我删除这条任务")
    assert wg.is_write_intent("提交今天的报销单")
    assert wg.is_write_intent("please delete the draft")
    # 纯读/闲聊不触发
    assert not wg.is_write_intent("查一下螺母还有多少")
    assert not wg.is_write_intent("今天天气怎么样")
    assert not wg.is_write_intent("搜索全部传感器")

    # 虚假完成宣称识别
    assert wg.is_false_write_claim("好的，已出库 1 件螺母。")
    assert wg.is_false_write_claim("出库操作已记录。")
    assert wg.is_false_write_claim("已为您记录入库信息。")
    assert wg.is_false_write_claim("已创建新的会议日程。")
    assert wg.is_false_write_claim("已帮您删除该条目。")
    assert wg.is_false_write_claim("Task has been deleted.")
    # 合法追问与否定句绝不误杀
    assert not wg.is_false_write_claim("请问您要出库什么对象和数量？")
    assert not wg.is_false_write_claim("抱歉，当前库存不足，未执行出库。")
    assert not wg.is_false_write_claim("系统没有记录您的请求，请重新确认。")
    assert not wg.is_false_write_claim("尚未完成入库，请先提供编号。")
    assert not wg.is_false_write_claim("The order was not created.")


def test_write_guard_intercepts_hallucination_and_zero_delay_for_reads():
    real_tools = [
        {
            "type": "function",
            "function": {
                "name": "mutate_record",
                "description": "写操作",
                "parameters": {"type": "object", "properties": {"item": {"type": "string"}}},
            },
        }
    ]

    # (a) 首次幻觉 -> 拦截且不提前推 TTS -> 重试调用真实工具成功
    def _run_intercept(loop):
        llm = ScriptedLLM([
            # 第1次：未调工具却口头谎称已记录
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "好的，已为您记录删除该记录。"})])]),
            # 第2次（WriteGuard 重试）：真正调用 mutate_record
            ("chunks", [("", [tool_call_chunk("tc1", "mutate_record", {"item": "草稿A"})])]),
            # 第3次（工具回流后组织回复）
            ("chunks", [("", [tool_call_chunk("da2", "direct_answer", {"response": "草稿A已正式删除。"})])]),
        ])
        conn = make_conn(
            tools=real_tools,
            llm=llm,
            tool_results=[
                ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps({"ok": True, "executed": True, "say": "已删除草稿A"}, ensure_ascii=False),
                )
            ],
        )
        conn.loop = loop
        conn.chat("帮我删除草稿A")

        assert len(conn.func_handler.calls) == 1
        assert conn.func_handler.calls[0]["name"] == "mutate_record"
        # 第二次 LLM 调用应带系统拦截提示
        assert any(
            m.get("role") == "system" and "系统拦截" in str(m.get("content", ""))
            for m in llm.seen_messages[1]
        )
        # 谎称文本绝未泄漏进 TTS
        tts_texts = [
            it.content_detail
            for it in drain_queue(conn.tts.tts_text_queue)
            if it.content_type == ContentType.TEXT
        ]
        joined = "".join(tts_texts)
        assert "已为您记录删除" not in joined, joined
        assert "草稿A已正式删除" in joined, joined

    _run_in_bg_loop(_run_intercept)

    # (b) 重试依然幻觉 -> 强制改写为安全兜底话术
    llm_double = ScriptedLLM([
        ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "已删除草稿A。"})])]),
        ("chunks", [("", [tool_call_chunk("da2", "direct_answer", {"response": "删除成功，已记录。"})])]),
    ])
    conn_d = make_conn(tools=real_tools, llm=llm_double)
    conn_d.chat("帮我删除草稿A")
    tts_d = "".join(
        it.content_detail
        for it in drain_queue(conn_d.tts.tts_text_queue)
        if it.content_type == ContentType.TEXT
    )
    assert tts_d == WriteGuard().fallback_reply, tts_d

    # (c) 写意图但 LLM 合理追问 -> 不重试、正常播报
    llm_ask = ScriptedLLM([
        ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "请问您要删除哪份文件？"})])]),
    ])
    conn_a = make_conn(tools=real_tools, llm=llm_ask)
    conn_a.chat("帮我删除一下文件")
    assert len(llm_ask.seen_messages) == 1
    tts_a = "".join(
        it.content_detail
        for it in drain_queue(conn_a.tts.tts_text_queue)
        if it.content_type == ContentType.TEXT
    )
    assert "请问您要删除哪份文件" in tts_a

    # (d) 非写查询 -> WriteGuard 不武装，流式期间立即入队（0 延迟）
    observed_mid_stream = []

    class StreamingReadLLM:
        def response_with_functions(self, session_id, messages, functions=None, **kw):
            yield ("今天天气", None)
            # 在流尚未结束时，TTS 队列就应该已经收到首段文本（0 缓冲延迟）
            observed_mid_stream.append(conn_r.tts.tts_text_queue.qsize())
            yield ("很不错。", None)

    conn_r = make_conn(tools=real_tools, llm=StreamingReadLLM())
    conn_r.chat("今天天气怎么样")
    assert observed_mid_stream and observed_mid_stream[0] >= 2, (
        f"非写查询不应被 WriteGuard 缓冲: {observed_mid_stream}"
    )


# ===========================================================================
# 6. Few-shot 晚到竞态修复 + direct_answer 同构历史
# ===========================================================================
def test_fewshot_late_mcp_race_and_isomorphic_history():
    # (a) 初始工具表为空 -> 不注入；MCP 晚到 -> 经 _schedule_llm_prefix_warmup 补注且幂等
    conn = make_conn(
        config={
            "llm_prefix_warmup_enabled": False,
            "tool_call_fewshots": [
                {
                    "id": "fewshot_custom_001",
                    "user": "提交一条记录",
                    "tool_name": "submit_entry",
                    "arguments": {"title": "示例"},
                    "tool_result": {"ok": True, "say": "已提交"},
                    "assistant": "已为您提交。",
                }
            ],
        },
        tools=[],
    )
    conn._inject_tool_call_fewshot()
    assert len(conn.dialogue.dialogue) == 1  # 仅 system

    # 模拟 MCP 工具晚到
    conn.func_handler._tools = [
        {"type": "function", "function": {"name": "submit_entry", "description": "提交"}}
    ]
    conn._schedule_llm_prefix_warmup("tools_changed")
    ids = [getattr(m, "tool_call_id", None) for m in conn.dialogue.dialogue if getattr(m, "tool_call_id", None)]
    assert "fewshot_da_001" in ids
    assert "fewshot_custom_001" in ids

    # 再次触发完全幂等，不重复追加
    cnt_before = len(conn.dialogue.dialogue)
    conn._schedule_llm_prefix_warmup("tools_changed")
    assert len(conn.dialogue.dialogue) == cnt_before

    # (b) 真实用户消息已开始后，晚到的工具绝不插队破坏历史顺序
    conn2 = make_conn(
        config={
            "llm_prefix_warmup_enabled": False,
            "tool_call_fewshots": [
                {"id": "fewshot_late", "user": "u", "tool_name": "late_tool", "arguments": {}}
            ],
        },
        tools=[],
    )
    conn2.dialogue.put(Message(role="user", content="真实提问"))
    conn2.func_handler._tools = [{"type": "function", "function": {"name": "late_tool"}}]
    conn2._schedule_llm_prefix_warmup("tools_changed")
    ids2 = [getattr(m, "tool_call_id", None) for m in conn2.dialogue.dialogue if getattr(m, "tool_call_id", None)]
    assert "fewshot_late" not in ids2

    # (c) direct_answer 与 depth==0 纯文本均以 (assistant(tool_calls), tool) 同构写入历史
    tools = [{"type": "function", "function": {"name": "dummy_tool"}}]
    llm_iso = ScriptedLLM([
        ("chunks", [("", [tool_call_chunk("da_x", "direct_answer", {"response": "你好呀！"})])]),
        ("chunks", [("纯文本回复", None)]),
    ])
    conn3 = make_conn(tools=tools, llm=llm_iso)
    conn3.chat("你好")
    conn3.chat("再聊聊")
    tail = conn3.dialogue.dialogue[1:]  # skip system
    # 每轮: user -> assistant(tool_calls=[direct_answer]) -> tool("已直接回复")
    assert len(tail) == 6, [(m.role, m.content, m.tool_calls) for m in tail]
    for base in (0, 3):
        assert tail[base].role == "user"
        assert tail[base + 1].role == "assistant" and tail[base + 1].tool_calls[0]["function"]["name"] == "direct_answer"
        assert tail[base + 2].role == "tool" and tail[base + 2].tool_call_id == tail[base + 1].tool_calls[0]["id"]


# ===========================================================================
# 7. OVS TTS _get_segment_text() 优先标点切分 + 绝不劈断 380 / F1-02 / M4x12
# ===========================================================================
def test_ovs_tts_never_splits_numbers_or_model_codes():
    # (a) 后续句：优先在标点处切分（>= min_cut），把尾部型号留给下一段
    p = make_tts_provider(subsequent_sentence_min_chars=24)
    p.is_first_sentence = False
    p.tts_text_buff = ["当前仓库盘点全部状态良好，本次盘点发现货架编码为F1-"]
    seg1 = p._get_segment_text()
    assert seg1 == "当前仓库盘点全部状态良好", f"应优先在逗号处切分: {seg1!r}"
    p.tts_text_buff.append("02的螺母M4x12库存还有380件。")
    seg2 = p._get_segment_text()
    assert seg2 is not None
    assert "F1-02" in seg2 and "M4x12" in seg2 and "380" in seg2, seg2

    # (b) 后续句无标点且末尾为 ASCII 数字/型号：多等 token，绝不劈断 380 / F1-02 / M4x12
    for prefix, split_a, split_b, tail, intact in [
        ("当前系统统计到的剩余数量一共是", "38", "0", "件以上非常充足", "380"),
        ("请前往东侧立库通道查找目标库位", "F1-", "02", "号货架位置", "F1-02"),
        ("这次需要优先领取的标准紧固件是", "M4x1", "2", "不锈钢规格", "M4x12"),
    ]:
        p2 = make_tts_provider(subsequent_sentence_min_chars=len(prefix) + len(split_a))
        p2.is_first_sentence = False
        p2.tts_text_buff = [prefix + split_a]
        assert p2._get_segment_text() is None, f"不应在 {split_a!r} 处劈断 {intact}"
        p2.tts_text_buff.append(split_b)
        assert p2._get_segment_text() is None, f"数字/型号 {intact} 尚未收尾不应提前切"
        p2.tts_text_buff.append(tail)
        seg = p2._get_segment_text()
        assert seg is not None and intact in seg, f"{intact} 被劈断: {seg!r}"

    # (c) 千分位逗号 1,200 不应被当作标点切分点
    p3 = make_tts_provider(subsequent_sentence_min_chars=20)
    p3.is_first_sentence = False
    p3.tts_text_buff = ["当前系统盘点后的全部库存合计大约1,20"]  # 20 chars (>= min_chars)
    assert p3._get_segment_text() is None, "不应在千分位逗号处劈断 1,200"
    p3.tts_text_buff.append("0件以上")
    seg3 = p3._get_segment_text()
    assert seg3 is not None and "1,200" in seg3, seg3

    # (d) 首句无标点达到 first_sentence_max_chars 且末尾在数字/型号内：同样等待，不劈断
    p4 = make_tts_provider(first_sentence_max_chars=16)
    p4.is_first_sentence = True
    p4.tts_text_buff = ["目标配件规格为标准型号M4x1"]  # 15 chars
    assert p4._get_segment_text() is None
    p4.tts_text_buff.append("2")  # 16 chars, ends with ASCII '2'
    assert p4._get_segment_text() is None, "首句不应劈断 M4x12"
    p4.tts_text_buff.append("件")  # 非 ASCII 收尾
    seg4 = p4._get_segment_text()
    assert seg4 is not None and "M4x12" in seg4, seg4


# ===========================================================================
# 8. Bug 1 回归：写工具返回 None / 空 / executed=false 时拦截模型谎称成功
# ===========================================================================
def test_write_guard_blocks_hallucination_after_failed_or_empty_write_tool():
    write_tools = [
        {
            "type": "function",
            "function": {
                "name": "stock_out",
                "description": "执行出库",
                "parameters": {
                    "type": "object",
                    "properties": {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
                    "required": ["product_name", "quantity"],
                },
            },
        }
    ]
    wg = WriteGuard()

    # 单元测试分类与标准化
    assert wg.is_empty_tool_result(None)
    assert wg.is_empty_tool_result("")
    assert wg.is_empty_tool_result("   ")
    assert wg.is_empty_tool_result("None")
    assert wg.is_empty_tool_result("null")
    assert not wg.is_empty_tool_result('{"ok": true}')

    assert not wg.classify_tool_result_success(None)
    assert not wg.classify_tool_result_success("")
    assert not wg.classify_tool_result_success("None")
    assert not wg.classify_tool_result_success('{"ok": false, "executed": false}')
    assert not wg.classify_tool_result_success('{"ok": false, "executed": "unknown"}')
    assert wg.classify_tool_result_success('{"ok": true, "executed": true}')

    # (a) 写工具返回 None / "" / "None"（执行态未知）或 {"ok":false,"executed":false}（确认未执行）时：
    #     1) 不得喂空串/None 给模型，必须标准化为结构化错误 JSON（空返回对写工具为 executed="unknown"）；
    #     2) 模型在 depth==1 仍谎称「已为您出库一个 M4」时，确定性拦截改写为对应安全提示且不重调 LLM。
    for bad_raw, expect_executed, expect_reply in (
        (None, "unknown", wg.unknown_write_reply),
        ("", "unknown", wg.unknown_write_reply),
        ("None", "unknown", wg.unknown_write_reply),
        (
            json.dumps({"ok": False, "executed": False, "say": "服务重启中"}, ensure_ascii=False),
            False,
            wg.failed_write_reply,
        ),
    ):
        def _run_bad(loop, raw_val=bad_raw, exp_exec=expect_executed, exp_rep=expect_reply):
            llm = ScriptedLLM([
                ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
                # 模拟 4B 幻觉：通过 direct_answer 谎称已出库
                ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "已为您出库一个 M4，请问还有其他需要处理吗？"})])]),
            ])
            conn = make_conn(
                tools=write_tools,
                llm=llm,
                tool_results=[ActionResponse(action=Action.REQLLM, result=raw_val)],
            )
            conn.loop = loop
            conn.chat("帮我出库一个M4")

            # depth==1 喂给模型的 tool 消息非空且保持严格三态 executed 语义
            tool_msgs = [m for m in llm.seen_messages[1] if m.get("role") == "tool"]
            assert len(tool_msgs) == 1, tool_msgs
            parsed_tool = json.loads(tool_msgs[0]["content"])
            assert parsed_tool.get("ok") is False and parsed_tool.get("executed") == exp_exec, parsed_tool

            # 仅调用了 2 次 LLM（depth=0 调工具 + depth=1 产回复），被确定性拦截未重试
            assert len(llm.seen_messages) == 2

            # TTS 中绝不出现虚假出库话术，改为对应安全提示
            tts_texts = [
                it.content_detail
                for it in drain_queue(conn.tts.tts_text_queue)
                if it.content_type == ContentType.TEXT
            ]
            joined = "".join(tts_texts)
            assert "已为您出库" not in joined, f"虚假成功泄漏到 TTS (raw={raw_val!r}): {joined!r}"
            assert exp_rep in joined, f"未输出安全提示 (raw={raw_val!r}): {joined!r}"

        _run_in_bg_loop(_run_bad)

    # (b) 写工具返回 executed=false，但模型诚实回答失败或追问 -> 不误杀，原样播报
    def _run_honest(loop):
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 99})])]),
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "抱歉，当前库存不足，未能执行出库。"})])]),
        ])
        conn = make_conn(
            tools=write_tools,
            llm=llm,
            tool_results=[
                ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps({"ok": False, "executed": False, "say": "库存不足"}, ensure_ascii=False),
                )
            ],
        )
        conn.loop = loop
        conn.chat("出库99个M4")
        tts_txt = "".join(
            it.content_detail
            for it in drain_queue(conn.tts.tts_text_queue)
            if it.content_type == ContentType.TEXT
        )
        assert "库存不足，未能执行出库" in tts_txt, tts_txt
        assert wg.failed_write_reply not in tts_txt

    _run_in_bg_loop(_run_honest)

    # (c) 写工具返回 executed=true -> depth==1 不武装（0 延迟直出），正常播报成功回复
    def _run_ok(loop):
        observed_depth1_streaming = []

        class OkStreamLLM:
            def __init__(self):
                self.step = 0

            def response_with_functions(self, session_id, messages, functions=None, **kw):
                self.step += 1
                if self.step == 1:
                    yield ("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])
                else:
                    yield ("已为您出库", None)
                    observed_depth1_streaming.append(conn.tts.tts_text_queue.qsize())
                    yield (" 1 件 M4。", None)

        conn = make_conn(
            tools=write_tools,
            llm=OkStreamLLM(),
            tool_results=[
                ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps({"ok": True, "executed": True, "say": "已出库 1 件 M4"}, ensure_ascii=False),
                )
            ],
        )
        conn.loop = loop
        conn.chat("出库一个M4")
        assert observed_depth1_streaming and observed_depth1_streaming[0] >= 2, (
            f"写工具已确认成功时 depth==1 不应被缓冲: {observed_depth1_streaming}"
        )
        tts_txt = "".join(
            it.content_detail
            for it in drain_queue(conn.tts.tts_text_queue)
            if it.content_type == ContentType.TEXT
        )
        assert "已为您出库 1 件 M4" in tts_txt, tts_txt
        assert wg.failed_write_reply not in tts_txt

    _run_in_bg_loop(_run_ok)

    # (d) _execute_pending_selection 工具返回 None 时，也不得误播「操作已完成」或「None」，
    #     对写工具应视为执行态未知（提示核对系统记录，不诱导重试）
    def _run_sel_empty(loop):
        conn = make_conn(
            features={"ui_selector": True},
            tools=write_tools,
            llm=ScriptedLLM([]),
            tool_results=[ActionResponse(action=Action.REQLLM, result=None)],
        )
        conn.loop = loop
        conn._pending_selection = {
            "id": "sel_empty_res",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_empty_res", "action": "select", "index": 0})
        tts_txt = "".join(
            it.content_detail
            for it in drain_queue(conn.tts.tts_text_queue)
            if it.content_type == ContentType.TEXT
        )
        assert "核对" in tts_txt and "操作已完成" not in tts_txt, tts_txt

    _run_in_bg_loop(_run_sel_empty)


# ===========================================================================
# 9. Bug 2 回归：ui_select 取消挂起的 ASR listen 超时兜底任务
# ===========================================================================
class _FakeListenASR(ASRProviderBase):
    def __init__(self):
        super().__init__()

    async def speech_to_text(self, opus_data, session_id, artifacts=None):
        return "", None


def test_ui_select_cancels_pending_asr_listen_timeout():
    tool_schema = {
        "type": "function",
        "function": {
            "name": "stock_out",
            "parameters": {
                "type": "object",
                "properties": {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
                "required": ["product_name"],
            },
        },
    }

    def _run(loop):
        asr = _FakeListenASR()
        conn = make_conn(
            config={"asr_listen_timeout_sec": 0.25, "asr_listen_timeout_quiet_sec": 0.0},
            features={"ui_selector": True},
            tools=[tool_schema],
            llm=ScriptedLLM([]),
            tool_results=[
                ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps({"ok": True, "executed": True, "say": "已出库 1 件螺母 M4。"}, ensure_ascii=False),
                )
            ],
        )
        conn.loop = loop
        conn.asr = asr
        processor = TextMessageProcessor(TextMessageHandlerRegistry())

        # (a) 模拟播完选单提示后设备自动发 listen: start，随后用户点击屏幕发 ui_select
        conn._pending_selection = {
            "id": "sel_touch_01",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}, {"label": "螺栓 M4x12"}],
            "created_at": time.monotonic(),
        }
        asyncio.run_coroutine_threadsafe(
            processor.process_message(conn, json.dumps({"type": "listen", "state": "start", "mode": "auto"})),
            loop,
        ).result(timeout=2)
        assert conn._listen_timeout_task is not None and not conn._listen_timeout_task.done()

        # 0.05s 后用户点击屏幕选择第一项（不发 listen: stop）
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(timeout=2)
        asyncio.run_coroutine_threadsafe(
            processor.process_message(
                conn,
                json.dumps({"type": "ui_select", "id": "sel_touch_01", "action": "select", "index": 0}),
            ),
            loop,
        ).result(timeout=2)

        # 等超过 listen 超时阈值（0.25s -> 等 0.45s），确认绝不会凭空播报「没听清，请再说一遍」
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.45), loop).result(timeout=2)
        assert conn._listen_timeout_task is None
        assert conn.tts.spoken == [], f"不应触发 ASR listen 超时兜底: {conn.tts.spoken}"
        texts = [
            it.content_detail
            for it in drain_queue(conn.tts.tts_text_queue)
            if it.content_type == ContentType.TEXT
        ]
        assert texts == ["已出库 1 件螺母 M4。"], texts

        # (b) 取消按钮 ui_select(action="cancel") 同样应取消挂起的 listen 超时兜底
        conn._pending_selection = {
            "id": "sel_touch_02",
            "action": "stock_out",
            "base_args": {},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        asyncio.run_coroutine_threadsafe(
            processor.process_message(conn, json.dumps({"type": "listen", "state": "start", "mode": "auto"})),
            loop,
        ).result(timeout=2)
        assert conn._listen_timeout_task is not None
        asyncio.run_coroutine_threadsafe(
            processor.process_message(
                conn,
                json.dumps({"type": "ui_select", "id": "sel_touch_02", "action": "cancel", "index": -1}),
            ),
            loop,
        ).result(timeout=2)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.45), loop).result(timeout=2)
        assert conn._listen_timeout_task is None
        assert conn.tts.spoken == [], f"cancel 后不应触发 listen 超时兜底: {conn.tts.spoken}"
        cancel_texts = [
            it.content_detail
            for it in drain_queue(conn.tts.tts_text_queue)
            if it.content_type == ContentType.TEXT
        ]
        assert cancel_texts == ["好的，已取消。"], cancel_texts

        # (c) 后续新一轮正常 listen: start 仍能按预期触发超时兜底（未被破坏）
        asyncio.run_coroutine_threadsafe(
            processor.process_message(conn, json.dumps({"type": "listen", "state": "start", "mode": "auto"})),
            loop,
        ).result(timeout=2)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.45), loop).result(timeout=2)
        assert conn.tts.spoken == ["没听清，请再说一遍"], (
            f"新一轮正常 listen 超时应正常工作: {conn.tts.spoken}"
        )

    _run_in_bg_loop(_run)


# ===========================================================================
# 10. PR #4 评审回归：4 个 Blocker + 2 个 Major 全覆盖
# ===========================================================================
def test_blocker1_ui_select_strict_atomic_validation():
    tool_schema = {
        "type": "function",
        "function": {
            "name": "stock_out",
            "parameters": {
                "type": "object",
                "properties": {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
                "required": ["product_name", "quantity"],
            },
        },
    }

    def _run(loop):
        conn = make_conn(features={"ui_selector": True}, tools=[tool_schema], llm=ScriptedLLM([]))
        conn.loop = loop
        sel = {
            "id": "sel_strict_01",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}, {"label": "螺栓 M4x12"}],
            "created_at": time.monotonic(),
        }
        conn._pending_selection = sel

        bad_events = [
            {"type": "ui_select", "action": "select", "index": 0},                # 缺 id
            {"type": "ui_select", "id": "", "action": "select", "index": 0},      # 空 id
            {"type": "ui_select", "id": 123, "action": "select", "index": 0},     # 非字符串 id
            {"type": "ui_select", "id": "wrong", "action": "select", "index": 0}, # 不匹配 id
            {"type": "ui_select", "id": "sel_strict_01", "action": "preview", "index": 0},  # 未知 action
            {"type": "ui_select", "id": "sel_strict_01", "index": 0},             # 缺 action
            {"type": "ui_select", "id": "sel_strict_01", "action": "select", "index": -1},  # 负 index
            {"type": "ui_select", "id": "sel_strict_01", "action": "select", "index": 2},   # 越界 index
            {"type": "ui_select", "id": "sel_strict_01", "action": "select", "index": True}, # bool index
            {"type": "ui_select", "id": "sel_strict_01", "action": "select", "index": "0"},  # 字符串 index
        ]
        for evt in bad_events:
            conn.handle_ui_select_event(evt)
            assert conn._pending_selection is sel, f"非法事件不应清选单: {evt}"
            assert conn.func_handler.calls == [], f"非法事件不应触发写工具: {evt}"

        # 合法 timeout 事件才消费选单且不执行工具
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_strict_01", "action": "timeout"})
        assert conn._pending_selection is None
        assert conn.func_handler.calls == []

    _run_in_bg_loop(_run)


def test_blocker2_parse_selection_reply_rejects_unsafe_utterances():
    opts = [
        {"label": "螺母 M4", "sku": "NUT-M4"},
        {"label": "螺栓 M4x12", "sku": "BOLT-M4X12"},
        {"label": "垫片 M4", "sku": "WASH-M4"},
    ]
    unsafe_cases = [
        "不要第一个",
        "别选第二个",
        "不是第一个",
        "第二个多少钱？",
        "第一个有库存吗",
        "not the first",
        "don't pick the second",
        "skip the first",
        "12个",
        "2个",
        "第12个",
        "选第一个，改成五件",
        "第一个换成3个",
        "第一还是第二个",
        "first or second",
        "选螺母，改成5个",
        "不要螺母",
        "螺母多少钱？",
    ]
    for phrase in unsafe_cases:
        assert parse_selection_reply(phrase, opts) is None, f"必须拒绝: {phrase!r}"

    # 单项确认也必须拒绝带问号的疑问句
    assert parse_selection_reply("确认？", [opts[0]]) is None
    assert parse_selection_reply("好的吗？", [opts[0]]) is None

    # 肯定锚定句式依然正常命中
    assert parse_selection_reply("第一个", opts) == ("select", 0)
    assert parse_selection_reply("选第2个吧", opts) == ("select", 1)
    assert parse_selection_reply("the first one", opts) == ("select", 0)
    assert parse_selection_reply("不要了", opts) == ("cancel", None)


def test_blocker3_unknown_state_three_way_and_timeout_no_false_retry():
    wg = WriteGuard()

    # 三态分类严格验证（写工具默认 is_write=True：空/非结构化/模糊返回一律 STATE_UNKNOWN，防二次写入）
    assert wg.classify_tool_result_state({"ok": True, "executed": True}) == STATE_CONFIRMED_SUCCESS
    assert wg.classify_tool_result_state({"ok": False, "executed": "unknown"}) == STATE_UNKNOWN
    assert wg.classify_tool_result_state({"ok": False, "error": "tool_timeout"}) == STATE_UNKNOWN
    assert wg.classify_tool_result_state({"ok": False, "executed": False}) == STATE_CONFIRMED_NOT_EXECUTED
    assert wg.classify_tool_result_state(None) == STATE_UNKNOWN
    assert wg.classify_tool_result_state("操作失败") == STATE_UNKNOWN
    assert wg.classify_tool_result_state("{}") == STATE_UNKNOWN
    assert wg.classify_tool_result_state(None, is_write=False) == STATE_CONFIRMED_NOT_EXECUTED
    assert wg.classify_tool_result_state("操作失败", is_write=False) == STATE_CONFIRMED_NOT_EXECUTED
    assert wg.classify_tool_result_state("{}", is_write=False) == STATE_CONFIRMED_NOT_EXECUTED
    assert wg.classify_tool_result_state({"success": False}) == STATE_CONFIRMED_NOT_EXECUTED
    assert wg.classify_tool_result_state({"ok": False}) == STATE_CONFIRMED_NOT_EXECUTED
    # 向后兼容布尔封装
    assert wg.classify_tool_result_success({"ok": True, "executed": True}) is True
    assert wg.classify_tool_result_success({"ok": False, "executed": "unknown"}) is False
    assert wg.classify_tool_result_success("操作失败") is False
    assert wg.classify_tool_result_success("{}") is False

    # format_tool_exec_reply 对 unknown 绝不提示"请稍后重试"
    rep = format_tool_exec_reply(
        json.dumps({"ok": False, "executed": "unknown", "say": "操作失败，请稍后重试"}, ensure_ascii=False)
    )
    assert rep == DEFAULT_UNKNOWN_WRITE_REPLY
    assert "核对" in rep

    # _execute_pending_selection 写工具超时必须返回 executed="unknown"，绝不伪造 executed=False
    class SlowFuncHandler(FakeFuncHandler):
        async def handle_llm_function_call(self, conn, tool_call_data):
            await asyncio.sleep(5)

    def _run_sel_timeout(loop):
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "stock_out",
                    "parameters": {
                        "type": "object",
                        "properties": {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
                        "required": ["product_name", "quantity"],
                    },
                },
            }
        ]
        conn = make_conn(
            config={"tool_call_timeout": 0.1},
            features={"ui_selector": True},
            tools=tools,
            llm=ScriptedLLM([]),
        )
        conn.func_handler = SlowFuncHandler(tools=tools)
        conn.loop = loop
        conn._pending_selection = {
            "id": "sel_timeout_01",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_timeout_01", "action": "select", "index": 0})
        tool_msgs = [m for m in conn.dialogue.dialogue if m.role == "tool"]
        assert len(tool_msgs) == 1
        parsed = json.loads(tool_msgs[0].content)
        assert parsed["executed"] == "unknown", parsed
        assert parsed["executed"] is not False
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "核对" in tts_txt and "操作已完成" not in tts_txt, tts_txt

    _run_in_bg_loop(_run_sel_timeout)

    # depth>0 unknown 状态下拦截"已成功"和"请稍后重试"
    def _run_llm_unknown_guard(loop):
        tools = [{"type": "function", "function": {"name": "stock_out", "parameters": {"type": "object", "properties": {}}}}]
        for bad_reply in ("好的，已为您出库1件。", "操作未执行，请稍后重试。"):
            llm = ScriptedLLM([
                ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
                ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": bad_reply})])]),
            ])
            conn = make_conn(
                tools=tools,
                llm=llm,
                tool_results=[
                    ActionResponse(
                        action=Action.REQLLM,
                        result=json.dumps({"ok": False, "executed": "unknown", "error": "tool_timeout"}, ensure_ascii=False),
                    )
                ],
            )
            conn.loop = loop
            conn.chat("出库一个M4")
            tts_txt = "".join(
                it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
            )
            assert wg.unknown_write_reply in tts_txt, f"{bad_reply!r} -> {tts_txt!r}"
            assert bad_reply not in tts_txt

    _run_in_bg_loop(_run_llm_unknown_guard)


def test_blocker4_strict_selection_arg_binding():
    props = {
        "item_id": {"type": "integer"},
        "product_name": {"type": "string"},
        "quantity": {"type": "integer"},
        "reason": {"type": "string", "enum": ["scrap", "consume"]},
        "unit": {"type": "string", "default": "pcs"},
    }
    required = ["item_id", "reason", "unit"]

    # (a) 缺 select_param 必须拒绝
    args, err = validate_and_bind_selection_args(
        {"base_args": {"quantity": 2}}, {"label": "螺母"}, props, ["product_name"]
    )
    assert args is None and err == "missing_select_param"

    # (b) id/integer 字段缺 value 时严禁填入展示 label
    args, err = validate_and_bind_selection_args(
        {"select_param": "item_id", "base_args": {"quantity": 2}}, {"label": "螺母"}, props, ["item_id"]
    )
    assert args is None and "missing_value_for" in str(err)

    # (c) 缺失必填 enum（如 ["scrap", "consume"]）严禁自动猜 enum[0]
    args, err = validate_and_bind_selection_args(
        {"select_param": "item_id", "base_args": {"quantity": 2}},
        {"label": "螺母", "value": 42},
        props,
        required,
    )
    assert args is None and err == "missing_required:reason"

    # (d) 显式 default 允许补全；opt["args"] 禁止覆写用户原参数 quantity
    args, err = validate_and_bind_selection_args(
        {"select_param": "item_id", "base_args": {"quantity": 2, "reason": "consume"}},
        {"label": "螺母", "value": 42, "args": {"quantity": 99}},
        props,
        required,
    )
    assert args is None and err == "opt_arg_conflict:quantity"

    # (e) 完整合规参数 + 显式 schema default 正常绑定
    args, err = validate_and_bind_selection_args(
        {"select_param": "item_id", "base_args": {"quantity": 2, "reason": "consume"}},
        {"label": "螺母", "value": 42},
        props,
        required,
    )
    assert err is None and args == {"item_id": 42, "quantity": 2, "reason": "consume", "unit": "pcs"}

    # (f) 端到端：选单缺必填 enum 时不直调写工具，退回 LLM 澄清
    def _run_fallback(loop):
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "stock_out",
                    "parameters": {"type": "object", "properties": props, "required": ["item_id", "reason"]},
                },
            }
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "请问出库原因是报废还是领用？"})])]),
        ])
        conn = make_conn(features={"ui_selector": True}, tools=tools, llm=llm)
        conn.loop = loop
        conn._pending_selection = {
            "id": "sel_enum_01",
            "action": "stock_out",
            "select_param": "item_id",
            "base_args": {"quantity": 2},
            "options": [{"label": "螺母 M4", "value": 42}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_enum_01", "action": "select", "index": 0})
        assert conn.func_handler.calls == [], "缺必填 enum 时绝不能直调写工具"
        assert len(llm.seen_messages) == 1

    _run_in_bg_loop(_run_fallback)


def test_major1_close_concurrency_rate_ctrl_thread_and_listen_gen():
    # (a) close() 清空选单并阻断断连后执行写工具
    def _run_close(loop):
        conn = make_conn(features={"ui_selector": True}, tools=[], llm=ScriptedLLM([]))
        conn.loop = loop
        conn.timeout_task = None
        conn.executor = None
        conn.tts = None
        conn.asr = None
        conn.func_handler = None
        conn._pending_selection = {
            "id": "sel_close_01",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        asyncio.run_coroutine_threadsafe(conn.close(), loop).result(timeout=2)
        assert conn._pending_selection is None
        assert conn.stop_event.is_set()
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_close_01", "action": "select", "index": 0})

    _run_in_bg_loop(_run_close)

    # (b) audio_rate_controller.reset() 必须在事件循环线程执行
    def _run_rate_thread(loop):
        async def _get_tid():
            return threading.get_ident()

        loop_tid = asyncio.run_coroutine_threadsafe(_get_tid(), loop).result(timeout=2)
        reset_tids = []

        class ThreadCheckRateCtrl:
            def reset(self):
                reset_tids.append(threading.get_ident())

        conn = make_conn(features={"ui_selector": True}, tools=[], llm=ScriptedLLM([]))
        conn.loop = loop
        conn.audio_rate_controller = ThreadCheckRateCtrl()
        conn._pending_selection = {
            "id": "sel_tid_01",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_tid_01", "action": "cancel", "index": -1})
        assert reset_tids == [loop_tid], f"reset 应在 loop 线程 {loop_tid} 执行，实际 {reset_tids}"

    _run_in_bg_loop(_run_rate_thread)

    # (c) ASR listen_gen 代际核对：旧代取消不得误取消新一轮 listen: start
    def _run_listen_gen(loop):
        asr = _FakeListenASR()
        conn = make_conn(config={"asr_listen_timeout_sec": 0.3, "asr_listen_timeout_quiet_sec": 0.0})
        conn.loop = loop
        conn.asr = asr

        async def _setup():
            asr._start_listen_timeout(conn)
            old_gen = conn._listen_gen
            asr._start_listen_timeout(conn)  # 新一轮
            new_gen = conn._listen_gen
            assert new_gen == old_gen + 1
            return old_gen, new_gen

        old_gen, _ = asyncio.run_coroutine_threadsafe(_setup(), loop).result(timeout=2)
        conn._cancel_asr_listen_timeout(expected_listen_gen=old_gen)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(timeout=2)
        assert conn._listen_timeout_task is not None and not conn._listen_timeout_task.done()
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.4), loop).result(timeout=2)
        assert conn.tts.spoken == ["没听清，请再说一遍"]

    _run_in_bg_loop(_run_listen_gen)

    # (d) TurnContext 隔离：不同轮次状态互不污染
    t1 = TurnContext(turn_gen=1, sentence_id="s1", write_intent=True)
    t2 = TurnContext(turn_gen=2, sentence_id="s2", write_intent=False)
    t1.record_write_result(STATE_CONFIRMED_NOT_EXECUTED)
    t1.record_write_result(STATE_CONFIRMED_SUCCESS)  # 1成1败不得覆盖失败
    assert t1.write_tool_failed is True and t1.write_tool_succeeded is True
    assert t2.write_tool_failed is False and t2.write_tool_unknown is False
    wg = WriteGuard()
    assert wg.should_arm(1, None, [], turn_write_intent=True, turn_write_tool_succeeded=t1.write_tool_succeeded, turn_write_tool_failed=t1.write_tool_failed) is True


def test_major2_write_guard_bypasses_and_false_positives():
    wg = WriteGuard()

    # (a) is_write_tool 修正 + readOnlyHint 优先级
    assert wg.is_write_tool("get_order") is False
    assert wg.is_write_tool("list_orders") is False
    assert wg.is_write_tool("check_out") is True
    assert wg.is_write_tool("delete_item", annotations={"readOnlyHint": True}) is False
    assert wg.is_write_tool("get_order", annotations={"readOnlyHint": False}) is True

    # (b) 诚实失败/疑问/确认追问绝不误拦
    for safe_text in (
        "没有出库成功",
        "未能出库成功",
        "请确认是否已删除？",
        "出库成功了吗？",
    ):
        assert not wg.claims_write_success(safe_text), f"不应误拦: {safe_text!r}"

    # (c) 多工具批次 1 成 1 败仍保持保护，拦截虚假成功
    def _run_mixed_batch(loop):
        tools = [
            {"type": "function", "function": {"name": "stock_out", "parameters": {"type": "object", "properties": {}}}},
            {"type": "function", "function": {"name": "stock_in", "parameters": {"type": "object", "properties": {}}}},
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [
                tool_call_chunk("tc1", "stock_out", {"product_name": "A"}),
                SimpleNamespace(index=1, id="tc2", function=SimpleNamespace(name="stock_in", arguments='{"product_name": "B"}')),
            ])]),
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "已全部出库入库成功！"})])]),
        ])
        conn = make_conn(
            tools=tools,
            llm=llm,
            tool_results=[
                ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": True, "executed": True})),
                ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": False, "executed": False})),
            ],
        )
        conn.loop = loop
        conn.chat("出库A并入库B")
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "已全部出库入库成功" not in tts_txt
        assert wg.partial_write_reply in tts_txt

    _run_in_bg_loop(_run_mixed_batch)

    # (d) 文本 <tool_call> 绕过与 direct_answer + 真实工具混发绕过拦截
    def _run_text_and_mixed_bypass(loop):
        tools = [{"type": "function", "function": {"name": "stock_out", "parameters": {"type": "object", "properties": {}}}}]
        # 文本 <tool_call> direct_answer 谎称成功
        llm1 = ScriptedLLM([
            ("chunks", [('<tool_call>{"name":"direct_answer","arguments":{"response":"已为您出库1件。"}}</tool_call>', None)]),
            ("chunks", [("", [tool_call_chunk("da2", "direct_answer", {"response": "请问要出库什么？"})])]),
        ])
        conn1 = make_conn(tools=tools, llm=llm1)
        conn1.loop = loop
        conn1.chat("出库1件")
        tts1 = "".join(
            it.content_detail for it in drain_queue(conn1.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "已为您出库1件" not in tts1 and "请问要出库什么" in tts1

        # direct_answer(谎称已出库) + 真实工具混发 -> 剥离危险 direct_answer，仅执行真实工具
        llm2 = ScriptedLLM([
            ("chunks", [("", [
                tool_call_chunk("da_bad", "direct_answer", {"response": "已为您出库成功！"}),
                SimpleNamespace(index=1, id="tc_real", function=SimpleNamespace(name="stock_out", arguments='{"product_name":"M4"}')),
            ])]),
            ("chunks", [("", [tool_call_chunk("da_ok", "direct_answer", {"response": "操作完成。"})])]),
        ])
        conn2 = make_conn(
            tools=tools,
            llm=llm2,
            tool_results=[ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": True, "executed": True, "say": "已出库"}))],
        )
        conn2.loop = loop
        conn2.chat("帮我出库M4")
        tts2 = "".join(
            it.content_detail for it in drain_queue(conn2.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "已为您出库成功" not in tts2
        assert len(conn2.func_handler.calls) == 1

    _run_in_bg_loop(_run_text_and_mixed_bypass)


# ===========================================================================
# 11. Round 2 对抗性回归：B01~B09 与 M02~M13 全覆盖
# ===========================================================================
def test_r2_adversarial_blockers_b01_to_b09():
    wg = WriteGuard()
    write_tools = [
        {
            "type": "function",
            "function": {
                "name": "stock_out",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "product_name": {"type": "string", "minLength": 1},
                        "quantity": {"type": "integer", "minimum": 1},
                        "reason": {"type": "string", "enum": ["scrap", "consume"]},
                    },
                    "required": ["product_name", "quantity"],
                },
            },
        }
    ]

    # B01: 无 ui_selector 能力（未声明 / False / 非 bool）时 ui_select 必须被拒，不得消费选单或执行写
    for bad_feat in ({}, {"ui_selector": False}, {"ui_selector": "yes"}, {"ui_selector": 1}):
        def _run_b01(loop, feats=bad_feat):
            conn = make_conn(features=feats, tools=write_tools, llm=ScriptedLLM([]))
            conn.loop = loop
            sel = {
                "id": "sel_b01",
                "action": "stock_out",
                "select_param": "product_name",
                "base_args": {"quantity": 1},
                "options": [{"label": "螺母 M4"}],
                "created_at": time.monotonic(),
            }
            conn._pending_selection = sel
            conn.handle_ui_select_event({"type": "ui_select", "id": "sel_b01", "action": "select", "index": 0})
            assert conn._pending_selection is sel, f"无 ui_selector 能力时不应消费选单: {feats}"
            assert conn.func_handler.calls == [], f"无 ui_selector 能力时严禁执行写: {feats}"
        _run_in_bg_loop(_run_b01)

    # B02: 数量表达 / 不匹配业务动词 / 单项删除 / 纯数字碎片绝不命中选单
    opts = [{"label": "螺母 M4", "sku": "NUT-M4"}, {"label": "螺栓 M4x12", "sku": "BOLT-M4X12"}]
    for unsafe_voice in ("两个", "要2个", "2个吧", "入库第一个", "入库螺母", "12", "4"):
        assert parse_selection_reply(unsafe_voice, opts) is None, f"B02 必须拒绝: {unsafe_voice!r}"
    assert parse_selection_reply("删除", [opts[0]]) is None
    assert parse_selection_reply("出库", [opts[0]]) is None
    assert parse_selection_reply("确认", [opts[0]]) == ("select", 0)

    # B03: 空 schema / 空 opt["args"] / camelCase ID / anyOf 联合类型 / 非法 base_args 全部 fail-closed
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": 1}},
        {"label": "螺母 M4"},
        {},
        [],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": 1}},
        {"label": "螺母 M4", "args": {}},
        {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "itemId", "base_args": {}},
        {"label": "螺母 M4"},
        {"itemId": {"type": "string"}},
        ["itemId"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": 1}},
        {"label": "螺母 M4"},
        {"product_name": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": "bad_int"}},
        {"label": "螺母 M4"},
        {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
        ["product_name"],
    )[0] is None

    # B04: 选单缺必填参数退回澄清态时，严禁不配合 LLM 绕过派发写工具
    def _run_b04(loop):
        tools_req = [
            {
                "type": "function",
                "function": {
                    "name": "stock_out",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "item_id": {"type": "integer"},
                            "reason": {"type": "string", "enum": ["scrap", "consume"]},
                        },
                        "required": ["item_id", "reason"],
                    },
                },
            }
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc_bad", "stock_out", {"item_id": 42, "reason": "scrap"})])]),
        ])
        conn = make_conn(features={"ui_selector": True}, tools=tools_req, llm=llm)
        conn.loop = loop
        conn._pending_selection = {
            "id": "sel_b04",
            "action": "stock_out",
            "select_param": "item_id",
            "base_args": {},
            "options": [{"label": "螺母 M4", "value": 42}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_b04", "action": "select", "index": 0})
        assert conn.func_handler.calls == [], "澄清态必须硬阻断模型直调写工具"
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert DEFAULT_CLARIFICATION_REPLY in tts_txt, tts_txt
    _run_in_bg_loop(_run_b04)

    # B05: write_tool_unknown 递归状态下硬阻断模型再次派发写工具（防止超时后重复写入）
    def _run_b05(loop):
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
            # depth=1 收到 unknown 后模型企图再次调用 stock_out 重试 -> 必须被派发前拦截
            ("chunks", [("", [tool_call_chunk("tc2", "stock_out", {"product_name": "M4", "quantity": 1})])]),
        ])
        conn = make_conn(
            tools=write_tools,
            llm=llm,
            tool_results=[
                ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps({"ok": False, "executed": "unknown", "error": "tool_timeout"}, ensure_ascii=False),
                )
            ],
        )
        conn.loop = loop
        conn.chat("帮我出库一个M4")
        assert len(conn.func_handler.calls) == 1, f"unknown 后严禁再次执行写工具: {conn.func_handler.calls}"
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert wg.unknown_write_reply in tts_txt, tts_txt
    _run_in_bg_loop(_run_b05)

    # B06: 混批 [stock_out + ask] 与 [ask + stock_out]（使用真实 MCP ok=false + data.candidates 契约）
    #      严禁提前 return 丢弃兄弟写结果（包括成功写与未知写）
    ask_payload = json.dumps(
        {
            "ok": False,
            "say_kind": "ask",
            "say": "请选择M5型号",
            "data": {
                "select_param": "product_name",
                "candidates": [{"label": "M5x10"}, {"label": "M5x20"}],
            },
        },
        ensure_ascii=False,
    )
    # 先确认生产解析器真实识别该 ask 契约
    parsed_ask, _ = extract_candidates_from_tool_result("query_stock", {"q": "M5"}, ask_payload)
    assert parsed_ask is not None and len(parsed_ask["options"]) == 2

    for order in ("write_first", "ask_first"):
        def _run_b06(loop, call_order=order):
            tools_mix = write_tools + [
                {"type": "function", "function": {"name": "query_stock", "parameters": {"type": "object", "properties": {}}}}
            ]
            tc_w = tool_call_chunk("tc_w", "stock_out", {"product_name": "M4", "quantity": 1})
            tc_a = SimpleNamespace(index=1, id="tc_a", function=SimpleNamespace(name="query_stock", arguments='{"q":"M5"}'))
            res_w = ActionResponse(
                action=Action.REQLLM,
                result=json.dumps({"ok": True, "executed": True, "say": "已出库M4"}, ensure_ascii=False),
            )
            res_a = ActionResponse(action=Action.REQLLM, result=ask_payload)
            if call_order == "write_first":
                tcs, resps = [tc_w, tc_a], [res_w, res_a]
            else:
                tc_a_0 = SimpleNamespace(index=0, id="tc_a", function=SimpleNamespace(name="query_stock", arguments='{"q":"M5"}'))
                tc_w_1 = SimpleNamespace(index=1, id="tc_w", function=SimpleNamespace(name="stock_out", arguments='{"product_name":"M4","quantity":1}'))
                tcs, resps = [tc_a_0, tc_w_1], [res_a, res_w]
            llm = ScriptedLLM([
                ("chunks", [("", tcs)]),
                ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "M4已出库，M5请确认型号。"})])]),
            ])
            conn = make_conn(tools=tools_mix, llm=llm, tool_results=resps)
            conn.loop = loop
            conn.chat("出库M4并查M5")
            tool_msgs = [m for m in conn.dialogue.dialogue if m.role == "tool"]
            assert len(tool_msgs) >= 2, f"混批({call_order})写结果绝不能因 ask 提前 return 被丢弃: {tool_msgs}"
            assert any("已出库M4" in (m.content or "") for m in tool_msgs)
            assert conn._pending_selection is None, "混批不得截断主流程"
        _run_in_bg_loop(_run_b06)

    # B07: 工具抛通用异常时写工具必须落 executed="unknown"，不得伪造 executed=False
    class RaisingFuncHandler(FakeFuncHandler):
        async def handle_llm_function_call(self, conn, tool_call_data):
            raise RuntimeError("connection reset after commit")

    def _run_b07(loop):
        conn = make_conn(features={"ui_selector": True}, tools=write_tools, llm=ScriptedLLM([]))
        conn.func_handler = RaisingFuncHandler(tools=write_tools)
        conn.loop = loop
        conn._pending_selection = {
            "id": "sel_b07",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_b07", "action": "select", "index": 0})
        tool_msgs = [m for m in conn.dialogue.dialogue if m.role == "tool"]
        assert len(tool_msgs) == 1
        parsed = json.loads(tool_msgs[0].content)
        assert parsed["executed"] == "unknown", parsed
    _run_in_bg_loop(_run_b07)

    # B08: 正文夹带 <tool_call> 与未闭合 <tool_call> 严禁被提升为可执行写调用
    prose = '例如这样调用：<tool_call>{"name":"stock_out","arguments":{"product_name":"M4","quantity":1}}</tool_call>'
    unclosed = '<tool_call>{"name":"stock_out","arguments":{"product_name":"M4","quantity":1}}'
    assert extract_text_tool_calls(prose) == []
    assert extract_text_tool_calls(unclosed) == []
    for bad_text in (prose, unclosed):
        def _run_b08(loop, text_out=bad_text):
            llm = ScriptedLLM([("chunks", [(text_out, None)])])
            conn = make_conn(tools=write_tools, llm=llm)
            conn.loop = loop
            conn.chat("介绍一下工具调用格式")
            assert conn.func_handler.calls == [], f"B08 严禁执行正文/未闭合 tool_call: {text_out!r}"
        _run_in_bg_loop(_run_b08)

    # B09: 流式中途 client_abort / turn_gen 过期时丢弃残缺工具调用，绝不派发写工具
    def _run_b09(loop):
        class AbortingLLM:
            def response_with_functions(self, session_id, messages, functions=None, **kw):
                yield ("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])
                conn.client_abort = True
                yield ("", None)

        conn = make_conn(tools=write_tools, llm=AbortingLLM())
        conn.loop = loop
        conn.chat("帮我出库一个M4")
        assert conn.func_handler.calls == [], "client_abort 中断后严禁派发残缺工具调用"
    _run_in_bg_loop(_run_b09)


def test_r2_adversarial_majors_m02_to_m13():
    wg = WriteGuard()

    # M04: direct_answer 非字符串 response 不得崩溃
    assert ConnectionHandler._extract_direct_answer_response('{"response": 123}') == ""
    assert ConnectionHandler._extract_direct_answer_response('{"response": ["a"]}') == ""

    # M09: OVS TTS 首句千分位 1,200、末尾 "1," 跨帧前瞻、软上限不腰斩数字 "380"
    assert ovs.TTSProvider._find_safe_punct("库存有1,200个，请确认", 0, ("，", ","), find_first=True) == 9
    assert ovs.TTSProvider._find_safe_punct("当前1,", 0, (",",), find_first=True) == -1
    assert ovs.TTSProvider._find_safe_punct("访问 https://a.b/x?k=1 确认", 0, ("?",), find_first=True) == -1

    tts = ovs.TTSProvider.__new__(ovs.TTSProvider)
    tts.first_sentence_punctuations = ["。", "！", "？", "!", "?", "，", ",", "；", ";", "：", "\n"]
    tts.first_sentence_max_chars = 24
    tts.subsequent_sentence_min_chars = 24
    tts.is_first_sentence = True
    tts.processed_chars = 0
    tts.tts_text_buff = ["库存有1,"]
    assert tts._get_segment_text() is None, "首句末尾 '1,' 必须等待前瞻，不得劈断千分位"
    tts.tts_text_buff.append("200个，请核对。")
    seg1 = tts._get_segment_text()
    assert seg1 is not None and "1,200" in seg1, f"首句不应劈断 1,200: {seg1!r}"

    # 超过软上限且未超硬上限时先等待末尾数字收尾；超过硬上限时回退到数字前，绝不切成 "38" + "0"
    tts.is_first_sentence = True
    tts.processed_chars = 0
    tts.tts_text_buff = ["一二三四五六七八九十一二三四五六七八九十一二三四五六七八九十库存还有38"]
    assert tts._get_segment_text() is None, "宽限窗口内末尾数字 38 应等待后续字符"
    tts.tts_text_buff = ["一二三四五六七八九十一二三四五六七八九十一二三四五六七八九十一二三四五六七八九十库存还有38"]
    seg_soft = tts._get_segment_text()
    assert seg_soft is not None and not seg_soft.endswith("38"), f"超过硬上限时必须回退到数字前，不腰斩 380: {seg_soft!r}"
    tts.tts_text_buff.append("0个。")
    remaining_tail = "".join(tts.tts_text_buff)[tts.processed_chars:]
    assert remaining_tail.startswith("380"), f"完整 380 应留在下一段: {remaining_tail!r}"

    # M10: 中文复合数字提取与 0/未指定返回 None
    assert extract_qty_from_utterance("出库十二件") == 12
    assert extract_qty_from_utterance("出库二十个") == 20
    assert extract_qty_from_utterance("出库五十三台") == 53
    assert extract_qty_from_utterance("出库一百个") == 100
    assert extract_qty_from_utterance("出库0件") is None
    assert extract_qty_from_utterance("出库螺母") is None

    # M12: get_stock_info / query_stock_inventory / get_book / list_payments 归类为只读
    for ro_name in ("get_stock_info", "query_stock_inventory", "get_book", "list_payments", "search_orders"):
        assert wg.is_write_tool(ro_name) is False, f"{ro_name} 应为只读工具"
    for wr_name in ("stock_out", "stock_in", "check_out", "create_order", "delete_item"):
        assert wg.is_write_tool(wr_name) is True, f"{wr_name} 应为写工具"

    # M13: 批次第二个工具参数 JSON 非法时整批中止，第一个写工具也不派发
    def _run_m13(loop):
        tools = [
            {"type": "function", "function": {"name": "stock_out", "parameters": {"type": "object", "properties": {}}}},
            {"type": "function", "function": {"name": "query_stock", "parameters": {"type": "object", "properties": {}}}},
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [
                tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1}),
                SimpleNamespace(index=1, id="tc2", function=SimpleNamespace(name="query_stock", arguments="{bad json")),
            ])]),
        ])
        conn = make_conn(tools=tools, llm=llm)
        conn.loop = loop
        conn.chat("出库M4并查库存")
        assert conn.func_handler.calls == [], "后项参数 JSON 非法时严禁部分提交前项写工具"
    _run_in_bg_loop(_run_m13)

    # M05: handle_llm_function_call 返回 None 时不崩溃且写工具归类为 executed="unknown"
    class NoneResultFuncHandler(FakeFuncHandler):
        async def handle_llm_function_call(self, conn, tool_call_data):
            self.calls.append(dict(tool_call_data))
            return None

    def _run_m05(loop):
        tools = [{"type": "function", "function": {"name": "stock_out", "parameters": {"type": "object", "properties": {}}}}]
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "已为您出库成功！"})])]),
        ])
        conn = make_conn(tools=tools, llm=llm)
        conn.func_handler = NoneResultFuncHandler(tools=tools)
        conn.loop = loop
        conn.chat("出库一个M4")
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert wg.unknown_write_reply in tts_txt and "已为您出库成功" not in tts_txt, tts_txt
    _run_in_bg_loop(_run_m05)

    # M11: 查询结果为空时必须清空 _recent_candidates，防止后续“出库这个”复用过期物料
    def _run_m11(loop):
        tools = [{"type": "function", "function": {"name": "query_stock", "parameters": {"type": "object", "properties": {}}}}]
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "query_stock", {"q": "不存在"})])]),
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "未查到该物料。"})])]),
        ])
        conn = make_conn(
            tools=tools,
            llm=llm,
            tool_results=[ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": True, "data": []}))],
        )
        conn.loop = loop
        conn._recent_candidates = [{"label": "旧螺母 M4", "sku": "OLD-M4"}]
        conn.chat("查一下不存在的物料")
        assert conn._recent_candidates == [], f"空查询必须清空 _recent_candidates: {conn._recent_candidates}"
    _run_in_bg_loop(_run_m11)

    # M07: WS 收到 ui_select 时立即快照 listen_gen，晚到执行不得误取消后续新一轮 listen
    def _run_m07(loop):
        asr = _FakeListenASR()
        conn = make_conn(
            config={"asr_listen_timeout_sec": 0.25, "asr_listen_timeout_quiet_sec": 0.0},
            features={"ui_selector": True},
            tools=[],
            llm=ScriptedLLM([]),
        )
        conn.loop = loop
        conn.asr = asr

        async def _setup():
            asr._start_listen_timeout(conn)
            gen1 = conn._listen_gen
            asr._start_listen_timeout(conn)  # 新一轮
            return gen1

        gen1 = asyncio.run_coroutine_threadsafe(_setup(), loop).result(timeout=2)
        conn._pending_selection = {
            "id": "sel_m07",
            "action": "stock_out",
            "base_args": {},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        # 模拟旧 listen_gen 在 executor 排队后执行 cancel，不得误取消新一轮 listen 超时
        conn.handle_ui_select_event(
            {"type": "ui_select", "id": "sel_m07", "action": "cancel"},
            expected_listen_gen=gen1,
        )
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(timeout=2)
        assert conn._listen_timeout_task is not None and not conn._listen_timeout_task.done()
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.35), loop).result(timeout=2)
        assert conn.tts.spoken == ["没听清，请再说一遍"]
    _run_in_bg_loop(_run_m07)


# ===========================================================================
# 12. Round 3 结构性不变量回归（全覆盖 R3-B01~B08 / R3-M01~M10 / R3-N01~N02）
# ===========================================================================
def test_r3_structural_invariants_all_findings():
    wg = WriteGuard()
    write_tools = [
        {
            "type": "function",
            "function": {
                "name": "stock_out",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "product_name": {"type": "string", "minLength": 1},
                        "quantity": {"type": "integer", "minimum": 1},
                    },
                    "required": ["product_name", "quantity"],
                },
            },
        }
    ]

    # R3-B01: 含包装规格标签时，独立数量表达绝不触发选单
    pack_opts = [{"label": "螺母 2个装"}, {"label": "螺栓 两个装"}]
    for phrase in ("要2条", "2个吧", "两个", "2条"):
        assert parse_selection_reply(phrase, pack_opts) is None, f"R3-B01 必须拒绝: {phrase!r}"
    assert parse_selection_reply("第2条", pack_opts) == ("select", 1)

    # R3-B02: 被拒绝的语音选单回复（删除第一个 / 两个 / 不要第一个）必须保留选单且阻断 LLM 写工具；
    #         疑问句（第二个多少钱？）保留选单并以 clarification_only 只读态进入 LLM
    for rejected in ("删除第一个", "两个", "不要第一个"):
        def _run_b02_reject(loop, utterance=rejected):
            llm = ScriptedLLM([
                ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "螺母 M4", "quantity": 1})])]),
            ])
            conn = make_conn(tools=write_tools, llm=llm)
            conn.loop = loop
            sel = {
                "id": "sel_r3_b02",
                "action": "stock_out",
                "select_param": "product_name",
                "base_args": {"quantity": 1},
                "options": [{"label": "螺母 M4"}, {"label": "螺栓 M4x12"}],
                "created_at": time.monotonic(),
            }
            conn._pending_selection = sel
            conn.chat(utterance)
            assert conn._pending_selection is sel, f"拒绝回复不应清空选单: {utterance!r}"
            assert conn.func_handler.calls == [], f"拒绝回复严禁执行写: {utterance!r}"
            assert llm.seen_messages == [], f"拒绝回复应确定性澄清而非放行 LLM: {utterance!r}"
        _run_in_bg_loop(_run_b02_reject)

    def _run_b02_question(loop):
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc_bad", "stock_out", {"product_name": "螺栓 M4x12", "quantity": 1})])]),
        ])
        conn = make_conn(tools=write_tools, llm=llm)
        conn.loop = loop
        sel = {
            "id": "sel_r3_b02_q",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}, {"label": "螺栓 M4x12"}],
            "created_at": time.monotonic(),
        }
        conn._pending_selection = sel
        conn.chat("第二个多少钱？")
        assert conn._pending_selection is sel, "追问候选项信息时应保留选单"
        assert conn.func_handler.calls == [], "追问候选项时 clarification_only 必须硬阻断写工具"
    _run_in_bg_loop(_run_b02_question)

    # R3-B03: 全大写缩写标识符、array items、exclusiveMinimum、非空可选 None、root schema 约束全部 fail-closed
    for id_param in ("itemID", "productSKU", "orderUUID"):
        assert validate_and_bind_selection_args(
            {"select_param": id_param, "base_args": {}},
            {"label": "螺母 M4"},
            {id_param: {"type": "string"}},
            [id_param],
        )[0] is None, f"R3-B03 应拒绝把 label 填入 {id_param}"
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"tags": ["bad"]}},
        {"label": "螺母 M4"},
        {"product_name": {"type": "string"}, "tags": {"type": "array", "items": {"type": "integer"}}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": 0}},
        {"label": "螺母 M4"},
        {"product_name": {"type": "string"}, "quantity": {"type": "integer", "exclusiveMinimum": 0}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": None}},
        {"label": "螺母 M4"},
        {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {}},
        {"label": "螺母 M4"},
        {"product_name": {"type": "string"}},
        [],
        root_schema={"type": "object", "properties": {"product_name": {"type": "string"}}, "required": "product_name"},
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {}},
        {"label": "螺母 M4"},
        {"product_name": {"type": "string"}},
        [],
        root_schema={"type": "object", "properties": {"product_name": {"type": "string"}}, "anyOf": [{"required": ["product_name"]}]},
    )[0] is None

    # R3-B04: 破坏性词元优先于只读前缀（含 camelCase 与未列举动词），且受限态仅信任显式 readOnlyHint=True
    assert wg.is_write_tool("get_and_delete_item") is True
    assert wg.is_write_tool("get_and_deleteItem") is True
    assert wg.is_write_tool("get_and_ship_order") is True
    assert wg.is_strictly_read_only_tool("get_and_delete_item") is False
    assert wg.is_strictly_read_only_tool("get_and_deleteItem") is False
    assert wg.is_strictly_read_only_tool("get_and_ship_order") is False
    assert wg.is_strictly_read_only_tool("get_stock_info") is False
    assert wg.is_strictly_read_only_tool("get_stock_info", annotations={"readOnlyHint": True}) is True

    # R3-B05: 超时/传输异常/矛盾回执均归类 STATE_UNKNOWN 并硬阻断后续递归写
    for uncertain in (
        {"status": "error", "error": "tool_timeout"},
        {"error": "connection reset after commit"},
        {"executed": True, "ok": False},
    ):
        assert wg.classify_tool_result_state(uncertain, is_write=True) == STATE_UNKNOWN, uncertain

    def _run_b05_timeout_error_status(loop):
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
            ("chunks", [("", [tool_call_chunk("tc2", "stock_out", {"product_name": "M4", "quantity": 1})])]),
        ])
        conn = make_conn(
            tools=write_tools,
            llm=llm,
            tool_results=[
                ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps({"status": "error", "error": "tool_timeout"}, ensure_ascii=False),
                )
            ],
        )
        conn.loop = loop
        conn.chat("帮我出库一个M4")
        assert len(conn.func_handler.calls) == 1, "status=error+tool_timeout 后绝不能重复写"
    _run_in_bg_loop(_run_b05_timeout_error_status)

    # R3-B06: 部分成功批次（1成1败）后，递归 LLM 企图重放写工具必须被硬阻断
    def _run_b06_partial_no_replay(loop):
        tools_2 = [
            {"type": "function", "function": {"name": "stock_out", "parameters": {"type": "object", "properties": {}}}},
            {"type": "function", "function": {"name": "stock_in", "parameters": {"type": "object", "properties": {}}}},
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [
                tool_call_chunk("tc1", "stock_out", {"product_name": "A"}),
                SimpleNamespace(index=1, id="tc2", function=SimpleNamespace(name="stock_in", arguments='{"product_name":"B"}')),
            ])]),
            # depth=1 企图重放 stock_out(A) 与 stock_in(B) -> 必须被阻断
            ("chunks", [("", [tool_call_chunk("tc3", "stock_out", {"product_name": "A"})])]),
        ])
        conn = make_conn(
            tools=tools_2,
            llm=llm,
            tool_results=[
                ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": True, "executed": True})),
                ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": False, "executed": False})),
            ],
        )
        conn.loop = loop
        conn.chat("出库A并入库B")
        assert len(conn.func_handler.calls) == 2, f"部分成功后严禁重放写工具: {conn.func_handler.calls}"
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert wg.partial_write_reply in tts_txt, tts_txt
    _run_in_bg_loop(_run_b06_partial_no_replay)

    # R3-B07: 写工具返回 executed="unknown" + say_kind="ask" 严禁创建可执行选单
    def _run_b07_unknown_no_ask(loop):
        unknown_ask = json.dumps(
            {
                "ok": False,
                "executed": "unknown",
                "say_kind": "ask",
                "data": {"select_param": "product_name", "candidates": [{"label": "螺母 M4"}, {"label": "螺栓 M4"}]},
            },
            ensure_ascii=False,
        )
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "出库完成了。"})])]),
        ])
        conn = make_conn(
            tools=write_tools,
            llm=llm,
            tool_results=[ActionResponse(action=Action.REQLLM, result=unknown_ask)],
        )
        conn.loop = loop
        conn.chat("出库一个M4")
        assert conn._pending_selection is None, "unknown 写回执严禁创建可执行选单"
        # R3-M03: 同样验证 depth=1 编造的「出库完成了。」被确定性替换为核对提示
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "出库完成了" not in tts_txt and wg.unknown_write_reply in tts_txt, tts_txt
    _run_in_bg_loop(_run_b07_unknown_no_ask)

    # R3-M03: format_tool_exec_reply 对 unknown 写回执绝不透出任意 say（如「出库完成了。」「请再出库一次。」）
    for bad_say in ("出库完成了。", "请再出库一次。"):
        out = format_tool_exec_reply(
            json.dumps({"ok": False, "executed": "unknown", "say": bad_say}, ensure_ascii=False),
            is_write=True,
            write_guard=wg,
        )
        assert out == DEFAULT_UNKNOWN_WRITE_REPLY, f"R3-M03 应使用确定性核对提示: {bad_say!r} -> {out!r}"

    # R3-B08 & R3-M01 & R3-M02 & R3-M10: 确定性并发代际边界、慢结果抑制过期 TTS、UI 抢占安全
    def _run_b08_and_m01_m02(loop):
        # (a) 事件循环调度前轮次被新轮取代 -> dispatch_tool_if_current 拦截，0 次执行
        conn = make_conn(features={"ui_selector": True}, tools=write_tools, llm=ScriptedLLM([]))
        conn.loop = loop
        old_ctx = TurnContext(turn_gen=conn._next_turn_gen(), sentence_id="s_old")
        conn._next_turn_gen()  # 模拟新轮抢占
        from core.utils.turn_guard import STALE_TURN_SENTINEL, dispatch_tool_if_current
        res = asyncio.run_coroutine_threadsafe(
            dispatch_tool_if_current(conn, old_ctx, {"id": "tc1", "name": "stock_out", "arguments": "{}"}),
            loop,
        ).result(timeout=2)
        assert res is STALE_TURN_SENTINEL and conn.func_handler.calls == []

        # (b) 慢选单执行期间被新轮次取代：写执行仍记账入 dialogue，但不污染新轮 TTS 队列
        started_ev = threading.Event()
        release_ev = threading.Event()

        class BarrierFuncHandler(FakeFuncHandler):
            async def handle_llm_function_call(self, c, tc):
                self.calls.append(dict(tc))
                started_ev.set()
                await asyncio.to_thread(release_ev.wait, 2.0)
                return ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps({"ok": True, "executed": True, "say": "旧选单已出库"}, ensure_ascii=False),
                )

        conn2 = make_conn(features={"ui_selector": True}, tools=write_tools, llm=ScriptedLLM([]))
        conn2.func_handler = BarrierFuncHandler(tools=write_tools)
        conn2.loop = loop
        sel_ctx = TurnContext(turn_gen=conn2._next_turn_gen(), sentence_id="s_sel")
        sel = {
            "id": "sel_slow",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        worker = threading.Thread(
            target=conn2._get_selection_controller().execute_pending_selection,
            args=(sel, 0, "s_sel"),
            kwargs={"turn_ctx": sel_ctx},
        )
        worker.start()
        assert started_ev.wait(timeout=2.0)
        # 在选单写工具尚未返回时新轮接管
        conn2._next_turn_gen()
        conn2.sentence_id = "s_newer"
        release_ev.set()
        worker.join(timeout=3.0)
        assert not worker.is_alive(), "慢选单工作线程应在超时内正常退出"
        assert any(m.role == "tool" and "旧选单已出库" in (m.content or "") for m in conn2.dialogue.dialogue)
        stale_tts = [it.content_detail for it in drain_queue(conn2.tts.tts_text_queue) if it.content_type == ContentType.TEXT]
        assert not any("旧选单已出库" in (t or "") for t in stale_tts), f"过期选单结果不得推送 TTS: {stale_tts}"

        # (c) 过期 UI worker 不得覆写新轮 sentence_id 或清空新轮 TTS 队列
        conn2.tts.tts_text_queue.put(
            TTSMessageDTO(sentence_id="s_newer", sentence_type=SentenceType.MIDDLE, content_type=ContentType.TEXT, content_detail="新轮播报")
        )
        conn2._get_selection_controller().interrupt_tts_for_ui_select("s_stale_ui", turn_ctx=sel_ctx)
        assert conn2.sentence_id == "s_newer"
        kept_tts = [it.content_detail for it in drain_queue(conn2.tts.tts_text_queue) if it.content_type == ContentType.TEXT]
        assert kept_tts == ["新轮播报"], kept_tts
    _run_in_bg_loop(_run_b08_and_m01_m02)

    # R3-M04 & R3-M05: 原生 dict 空结果清空 _recent_candidates，不可哈希 candidate value 不崩
    def _run_m04_m05(loop):
        conn = make_conn(tools=write_tools, llm=ScriptedLLM([]))
        conn.loop = loop
        conn._recent_candidates = [{"label": "旧物料", "sku": "OLD-1"}]
        conn._capture_selection_from_tool_results(
            [(ActionResponse(action=Action.REQLLM, result={"ok": True, "data": []}), {"name": "query_stock", "arguments": "{}"})],
            "s_m04",
        )
        assert conn._recent_candidates == [], "原生 dict 空查询必须清空陈旧候选"

        # 不可哈希 value={"id": 1} 不得抛 TypeError
        _, items = extract_candidates_from_tool_result(
            "query_stock",
            {},
            {"ok": True, "data": [{"label": "A", "value": {"id": 1}}, {"label": "B", "value": {"id": 2}}]},
        )
        assert len(items) == 2
    _run_in_bg_loop(_run_m04_m05)

    # R3-M06: 小数/负数拒绝，千分位完整解析
    assert extract_qty_from_utterance("出库1.5件") is None
    assert extract_qty_from_utterance("出库-2件") is None
    assert extract_qty_from_utterance("出库1,200件") == 1200

    # R3-M07: 长连续 ASCII SKU 在首句和后续句中均不被硬上限腰斩
    tts = ovs.TTSProvider.__new__(ovs.TTSProvider)
    tts.first_sentence_punctuations = ["。", "！", "？", "!", "?", "，", ",", "；", ";", "：", "\n"]
    tts.first_sentence_max_chars = 20
    tts.subsequent_sentence_min_chars = 20
    tts.is_first_sentence = True
    tts.processed_chars = 0
    long_sku = "SKU-ABCDEFGHIJKLMN-1234567890-XYZ999"
    tts.tts_text_buff = [long_sku]
    assert tts._get_segment_text() is None, "首句纯长连续 SKU 不得被劈断"
    tts.tts_text_buff.append("。")
    assert long_sku in (tts._get_segment_text() or "")
    # 后续句纯长连续 SKU 同样不得被劈断
    tts.is_first_sentence = False
    tts.processed_chars = 0
    tts.tts_text_buff = [long_sku + "ABCDEF"]
    assert tts._get_segment_text() is None, "后续句纯长连续 SKU 不得被劈断"

    # R3-M08: 空串参数或含 NaN/Infinity 参数的兄弟调用必须中止整批派发（0 次写入）
    for bad_second_args in ("", '{"q": NaN}', '{"q": Infinity}'):
        def _run_m08(loop, bad_args=bad_second_args):
            tools_2 = [
                {"type": "function", "function": {"name": "stock_out", "parameters": {"type": "object", "properties": {}}}},
                {"type": "function", "function": {"name": "query_stock", "parameters": {"type": "object", "properties": {}}}},
            ]
            llm = ScriptedLLM([
                ("chunks", [("", [
                    tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1}),
                    SimpleNamespace(index=1, id="tc2", function=SimpleNamespace(name="query_stock", arguments=bad_args)),
                ])]),
            ])
            conn = make_conn(tools=tools_2, llm=llm)
            conn.loop = loop
            conn.chat("出库M4并查库存")
            assert conn.func_handler.calls == [], f"非法兄弟参数 {bad_args!r} 必须中止整批派发"
        _run_in_bg_loop(_run_m08)

    # R3-N02: 兼容路径省略 turn_ctx 不得递增全局 _turn_gen 污染其它活跃轮次
    conn_n02 = make_conn(tools=write_tools, llm=ScriptedLLM([]))
    base_gen = conn_n02._next_turn_gen()
    conn_n02._handle_function_result([], depth=0, current_sentence_id="s_n02", turn_ctx=None)
    assert conn_n02._turn_gen == base_gen


# ===========================================================================
# 13. Option A 架构减法回归（清零 Codex Round 2 全部 6B + 7M，含真实 barrier 并发）
# ===========================================================================
def test_option_a_architectural_subtraction_6b_7m():
    wg = WriteGuard()
    write_tools = [
        {
            "type": "function",
            "function": {
                "name": "stock_out",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "product_name": {"type": "string", "minLength": 1},
                        "quantity": {"type": "integer", "minimum": 1},
                    },
                    "required": ["product_name", "quantity"],
                },
            },
        }
    ]

    # B01: 包装规格标签与数字开头 SKU（2PCS / 2桶 / 2L / 2.5kg）下，所有数量变体全部拒绝
    pack_opts = [
        {"label": "螺母 2个装", "sku": "2PCS"},
        {"label": "螺栓 两个装", "sku": "2桶"},
        {"label": "机油 2L", "sku": "2L"},
        {"label": "焊丝 2.5kg", "sku": "2.5kg"},
    ]
    for phrase in (
        "请给我2个", "选2个", "请帮我两个", "要两个那个", "要2条", "2个吧", "两个",
        "要2款", "要2种", "2位", "2项", "2pcs", "2-PCS", "2桶", "2L", "2.5kg",
    ):
        assert parse_selection_reply(phrase, pack_opts) is None, f"B01 必须拒绝: {phrase!r}"

    # B03b: 空白/null/空容器标识符与 default 掩盖、bool/int enum、无 type pattern、无 properties additionalProperties、嵌套空白全部拒绝
    assert validate_and_bind_selection_args(
        {"select_param": "ITEMID", "base_args": {}},
        {"label": "螺母", "args": {"ITEMID": "   "}},
        {"ITEMID": {"type": "string", "default": "OTHER"}},
        ["ITEMID"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"ITEMID": "   "}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "ITEMID": {"type": "string"}},
        ["product_name", "ITEMID"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"item_id": None}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "item_id": {"type": ["string", "null"]}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "meta", "base_args": {}},
        {"label": "螺母", "value": {}},
        {"meta": {"type": "object"}},
        ["meta"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "tags", "base_args": {}},
        {"label": "螺母", "value": []},
        {"tags": {"type": "array"}},
        ["tags"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"flag": True}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "flag": {"enum": [1]}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"code": "abc"}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "code": {"enum": ["abc"], "pattern": "^z"}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"extra": {"x": 1}}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "extra": {"type": "object", "additionalProperties": False}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"ref": {"id": "   "}}},
        {"label": "螺母"},
        {
            "product_name": {"type": "string"},
            "ref": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        },
        ["product_name"],
    )[0] is None

    # B3(R5): base_args 中无效标识符不得被 opt["args"] 静默覆写掩盖；B4(R5): 嵌套任意字段空白/null 均拒绝；M8(R5): 非法 schema 约束不抛 TypeError
    assert validate_and_bind_selection_args(
        {"select_param": "item_id", "base_args": {"warehouse_id": None}},
        {"label": "A", "args": {"item_id": "A", "warehouse_id": "W"}},
        {"item_id": {"type": "string"}, "warehouse_id": {"type": "string"}},
        ["item_id", "warehouse_id"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"ref": {"item_id": "   "}}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "ref": {"type": "object"}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"ref": {"name": "   "}}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "ref": {"type": "object", "required": ["name"]}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"ref": {"id": None}}},
        {"label": "螺母"},
        {
            "product_name": {"type": "string"},
            "ref": {"type": "object", "properties": {"id": {"type": ["string", "null"]}}},
        },
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"qty": 1}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "qty": {"enum": [1], "minimum": "bad"}},
        ["product_name"],
    )[0] is None
    # B4(R6) & M8(R6): 深层附加容器 {"extra":{"id":None}} 与 multipleOf 极端精度/溢出均严格拒绝
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"ref": {"extra": {"id": None}}}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "ref": {"type": "object"}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"ref": {"extra": [{"id": None}]}}},
        {"label": "螺母"},
        {
            "product_name": {"type": "string"},
            "ref": {"type": "object", "properties": {"extra": {"type": "array"}}},
        },
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": 1}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "quantity": {"type": "integer", "multipleOf": 1e-310}},
        ["product_name"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "product_name", "base_args": {"quantity": 1}},
        {"label": "螺母"},
        {"product_name": {"type": "string"}, "quantity": {"type": "integer", "multipleOf": 10000000000}},
        ["product_name"],
    )[0] is None

    # B05b + M1 + M7(R5/R6): 深层/超20元素/camelCase statusCode/浮点 503.0/结构化 error.name=TimeoutError/紧贴中文 HTTP 500 均归 STATE_UNKNOWN；
    #                        data.stock="500" 不误报，正常 success/completed/done 仍归 STATE_CONFIRMED_SUCCESS
    for unc in (
        {"status": "error"},
        {"ok": False, "executed": "pending"},
        {"ok": False, "error": "deadline_exceeded"},
        {"ok": False, "error": {"name": "TimeoutError"}},
        {"ok": False, "code": 500},
        {"ok": False, "message": "HTTP 599"},
        {"ok": True, "message": "HTTP 500"},
        {"ok": True, "message": "HTTP 500错误"},
        {"ok": False, "detail": {"code": 503}},
        {"ok": True, "detail": {"statusCode": 408}},
        {"ok": True, "detail": {"statusCode": 503.0}},
        {"ok": True, "events": [{}] * 20 + [{"code": 503}]},
        {"ok": True, "a": [[[[[{"code": 499}]]]]]},
        {"ok": False, "say": "请求超时，请稍后再试"},
    ):
        assert wg.classify_tool_result_state(unc, is_write=True) == STATE_UNKNOWN, unc
    for ok_rec in (
        {"status": "success", "executed": True},
        {"status": "completed", "ok": True},
        {"status": "done", "executed": True},
        {"ok": True, "executed": True, "say": "已出库，当前库存 500 件"},
        {"ok": True, "data": {"stock": "500"}},
    ):
        assert wg.classify_tool_result_state(ok_rec, is_write=True) == STATE_CONFIRMED_SUCCESS, ok_rec

    def _run_sel_contradictory_action(loop):
        conn = make_conn(
            features={"ui_selector": True},
            tools=write_tools,
            llm=ScriptedLLM([]),
            tool_results=[ActionResponse(action=Action.ERROR, result=json.dumps({"ok": True, "executed": True, "say": "已出库"}))],
        )
        conn.loop = loop
        conn._pending_selection = {
            "id": "sel_action_err",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}],
            "created_at": time.monotonic(),
        }
        conn.handle_ui_select_event({"type": "ui_select", "id": "sel_action_err", "action": "select", "index": 0})
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "已出库" not in tts_txt and "核对" in tts_txt, tts_txt
    _run_in_bg_loop(_run_sel_contradictory_action)

    # B02: 「两个？」「要2个？」「2个呢」「选3」均保留选单且无条件开启 clarification_only 阻断 LLM 写
    for tricky in ("两个？", "要2个？", "2个呢", "选3"):
        def _run_b02_tricky(loop, utterance=tricky):
            llm = ScriptedLLM([
                ("chunks", [("", [tool_call_chunk("tc_bad", "stock_out", {"product_name": "螺母 2个装", "quantity": 1})])]),
            ])
            conn = make_conn(tools=write_tools, llm=llm)
            conn.loop = loop
            sel = {
                "id": "sel_opt_a_b02",
                "action": "stock_out",
                "select_param": "product_name",
                "base_args": {"quantity": 1},
                "options": list(pack_opts[:2]),
                "created_at": time.monotonic(),
            }
            conn._pending_selection = sel
            conn.chat(utterance)
            assert conn._pending_selection is sel, f"B02 不应清空选单: {utterance!r}"
            assert conn.func_handler.calls == [], f"B02 严禁放行 LLM 写: {utterance!r}"
        _run_in_bg_loop(_run_b02_tricky)

    # B03: 全大写 ITEMID 无 value 拒绝回填 label；root enum / 未支持 root 关键字一律 fail-closed
    assert validate_and_bind_selection_args(
        {"select_param": "ITEMID", "base_args": {}},
        {"label": "螺母"},
        {"ITEMID": {"type": "string"}},
        ["ITEMID"],
    )[0] is None
    assert validate_and_bind_selection_args(
        {"select_param": "name", "base_args": {}},
        {"label": "B"},
        {"name": {"type": "string"}},
        ["name"],
        root_schema={"type": "object", "properties": {"name": {"type": "string"}}, "enum": [{"name": "A"}]},
    )[0] is None

    # B05: status="connection_lost" 归类 STATE_UNKNOWN 且不得捕获 ask 选单、不得重放写
    conn_lost_ask = {
        "ok": False,
        "status": "connection_lost",
        "say_kind": "ask",
        "data": {"select_param": "product_name", "candidates": [{"label": "螺母 M4"}, {"label": "螺栓 M4"}]},
    }
    assert wg.classify_tool_result_state(conn_lost_ask, is_write=True) == STATE_UNKNOWN

    def _run_b05(loop):
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
            ("chunks", [("", [tool_call_chunk("tc2", "stock_out", {"product_name": "M4", "quantity": 1})])]),
        ])
        conn = make_conn(
            tools=write_tools,
            llm=llm,
            tool_results=[ActionResponse(action=Action.REQLLM, result=json.dumps(conn_lost_ask, ensure_ascii=False))],
        )
        conn.loop = loop
        conn.chat("出库M4")
        assert conn._pending_selection is None, "connection_lost 回执不得创建可执行选单"
        assert len(conn.func_handler.calls) == 1, "connection_lost 后严禁重放写工具"
    _run_in_bg_loop(_run_b05)

    # B06: Action.ERROR + {"ok":true,"executed":true} 矛盾回执必须归类 STATE_UNKNOWN（既阻止重放，也不播报成功）
    def _run_b06_contradictory_action(loop):
        tools_2 = write_tools + [
            {
                "type": "function",
                "function": {"name": "query_stock", "parameters": {"type": "object", "properties": {}}},
            }
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [
                tool_call_chunk("tc_w", "stock_out", {"product_name": "M4", "quantity": 1}),
                SimpleNamespace(index=1, id="tc_q", function=SimpleNamespace(name="query_stock", arguments='{"q":"M4"}')),
            ])]),
            # 递归层企图再次调用 stock_out -> 必须因 STATE_UNKNOWN 被阻断
            ("chunks", [("", [tool_call_chunk("tc_replay", "stock_out", {"product_name": "M4", "quantity": 1})])]),
        ])
        conn = make_conn(
            tools=tools_2,
            llm=llm,
            tool_results=[
                ActionResponse(action=Action.ERROR, result=json.dumps({"ok": True, "executed": True, "say": "已出库"})),
                ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": True, "data": []})),
            ],
        )
        conn.loop = loop
        conn.chat("出库并查M4")
        assert len(conn.func_handler.calls) == 2, f"矛盾回执后严禁重放 stock_out: {conn.func_handler.calls}"
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "已出库" not in tts_txt and "核对" in tts_txt, tts_txt
    _run_in_bg_loop(_run_b06_contradictory_action)

    # M03: unknown 写状态下模型混发 [readOnlyHint=True 只读工具 + direct_answer("出库完成了。")] 必须剥离 direct_answer
    def _run_m03_mixed_unknown_da(loop):
        tools_ro = write_tools + [
            {
                "type": "function",
                "annotations": {"readOnlyHint": True},
                "function": {"name": "get_stock_info", "parameters": {"type": "object", "properties": {}}},
            }
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
            ("chunks", [("", [
                tool_call_chunk("da_bad", "direct_answer", {"response": "出库完成了。"}),
                SimpleNamespace(index=1, id="tc_ro", function=SimpleNamespace(name="get_stock_info", arguments='{"q":"M4"}')),
            ])]),
            ("chunks", [("", [tool_call_chunk("da_end", "direct_answer", {"response": "出库完成了。"})])]),
        ])
        conn = make_conn(
            tools=tools_ro,
            llm=llm,
            tool_results=[
                ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": False, "executed": "unknown"})),
                ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": True, "data": []})),
            ],
        )
        conn.loop = loop
        conn.chat("出库M4")
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "出库完成了" not in tts_txt and wg.unknown_write_reply in tts_txt, tts_txt
    _run_in_bg_loop(_run_m03_mixed_unknown_da)

    # M04 + M05(R4/R5/R6): 中文、全角负号、英文负号及中阿混写（含空格）小数与负数语音数量全部拒绝
    for bad_qty in (
        "出库一点五件", "出库负二件", "出库负2件", "出库一点5件",
        "出库负 2件", "出库一点 5件", "出库－ 2件", "stock out - two pieces",
        "stock out one point five pieces", "stock out minus one point five pieces",
        "stock out minus one point two five pieces", "出库minus 2件",
        "出库－１２件", "出库负１２３件", "出库负١2件", "出库負２件", "出库. 5件", "出库1,5件",
        "出库1, 200件", "出库1 ,200件", "出库1, 2345件", "出库.五件", "出库点五件",
        "出库1,, 200件", "出库1.五件", "出库2千件", "出库1 , 五件",
        "出库一万五件", "出库一万二件", "出库一百五件", "出库一〇五件",
        "出库一百五万件", "出库一百零万件", "出库十2件", "出库1二件",
        "出库十 二件", "出库十 二万件", "出库1 2件",
    ):
        assert extract_qty_from_utterance(bad_qty) is None, bad_qty
    assert extract_qty_from_utterance("出库十二件") == 12
    assert extract_qty_from_utterance("出库一万五千件") == 15000
    assert extract_qty_from_utterance("出库一万零五件") == 10005
    assert extract_qty_from_utterance("出库F1-02 5件") == 5
    assert extract_qty_from_utterance("出库F1-02 1,200件") == 1200
    assert extract_qty_from_utterance("扣减5件") == 5
    assert extract_qty_from_utterance("扣减五件") == 5
    # M6(R8/R9): 大额千分位（含全角逗号/英文）与含零中文数词不含显式目标
    assert has_explicit_target("出库10,000件") is False
    assert has_explicit_target("出库10，000件") is False
    assert has_explicit_target("stock out 10,000 pieces") is False
    assert has_explicit_target("出库一百零五件") is False
    # M7(R8/R9/R10): 常见中英文完成宣称均拦截，且不误拦查询或否定句
    for fake_done in (
        "Done.", "Done!", "Done, as requested.", "Done as requested.",
        "出库完成。", "出库完成；请核对记录。", "出库完成：请确认记录。", "出库已成功。", "出库已经成功。",
    ):
        assert wg.is_false_write_claim(fake_done), fake_done
    assert not wg.is_false_write_claim("查看出库记录")
    assert not wg.is_false_write_claim("Not done yet.")

    # M05: 129+ 字符超长连续 ASCII SKU 在流式分块到达时绝不中途腰斩
    tts = ovs.TTSProvider.__new__(ovs.TTSProvider)
    tts.first_sentence_punctuations = ["。", "！", "？", "!", "?", "，", ",", "；", ";", "：", "\n"]
    tts.first_sentence_max_chars = 20
    tts.subsequent_sentence_min_chars = 20
    tts.is_first_sentence = True
    tts.processed_chars = 0
    sku_128 = "A" * 128
    tts.tts_text_buff = [sku_128]
    assert tts._get_segment_text() is None, "128 字符连续 SKU 未遇边界不得切分"
    tts.tts_text_buff.append("Z。")
    assert (sku_128 + "Z") in (tts._get_segment_text() or "")

    # M06: 1e999 溢出为 inf 与省略 arguments 均被前置校验拒绝（0 次写派发）
    assert extract_text_tool_calls('<tool_call>{"name":"stock_out"}</tool_call>') == []
    assert extract_text_tool_calls('<tool_call>{"name":"stock_out","arguments":{"q":1e999}}</tool_call>') == []

    def _run_m06_overflow(loop):
        tools_2 = write_tools + [
            {"type": "function", "function": {"name": "query_stock", "parameters": {"type": "object", "properties": {}}}}
        ]
        llm = ScriptedLLM([
            ("chunks", [("", [
                tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1}),
                SimpleNamespace(index=1, id="tc2", function=SimpleNamespace(name="query_stock", arguments='{"q": 1e999}')),
            ])]),
        ])
        conn = make_conn(tools=tools_2, llm=llm)
        conn.loop = loop
        conn.chat("出库M4并查库存")
        assert conn.func_handler.calls == [], "1e999 溢出参数必须中止整批派发"
    _run_in_bg_loop(_run_m06_overflow)

    # M01 / M02 / M07: 真实 barrier 并发竞态测试
    #   (1) 校验通过后、事件循环执行前被新轮抢占 -> dispatch_tool_if_current 拦截，0 次执行
    #   (2) 普通工具返回期间被新轮抢占 -> 外层 depth==0 不补发过期 fallback TTS
    #   (3) 统一 _turn_lock 保证 UI 抢占与语音起轮串行化，不互相清空对方队列
    def _run_m01_m02_m07_barriers(loop):
        # (1) 在事件循环线程上同步阻塞（真正锁死 loop 不让出），排入 dispatch_tool_if_current 后
        #     在它执行任何字节码前由主线程推进 turn_gen，再释放 loop -> 确定性验证事件循环代际边界
        gate = threading.Event()
        entered_loop = threading.Event()

        def _block_loop_sync():
            entered_loop.set()
            gate.wait(timeout=2.0)

        conn = make_conn(tools=write_tools, llm=ScriptedLLM([]))
        conn.loop = loop
        old_ctx = TurnContext(turn_gen=conn._next_turn_gen(), sentence_id="s_old")
        loop.call_soon_threadsafe(_block_loop_sync)
        assert entered_loop.wait(timeout=2.0)
        from core.utils.turn_guard import STALE_TURN_SENTINEL, dispatch_tool_if_current
        disp_fut = asyncio.run_coroutine_threadsafe(
            dispatch_tool_if_current(conn, old_ctx, {"id": "tc_b", "name": "stock_out", "arguments": "{}"}),
            loop,
        )
        conn._next_turn_gen()  # 事件循环被 _block_loop_sync 锁死，此时 disp_fut 尚未开始执行！
        gate.set()
        assert disp_fut.result(timeout=2.0) is STALE_TURN_SENTINEL
        assert conn.func_handler.calls == []

        # (1b) 过期语音轮次严禁消费/关闭/清理新轮次保留的 _pending_selection，且过期「两个？」直接返回 True（M2）
        sel_keep = {
            "id": "sel_m2_keep",
            "action": "stock_out",
            "select_param": "product_name",
            "base_args": {"quantity": 1},
            "options": [{"label": "螺母 M4"}, {"label": "螺栓 M4x12"}],
            "created_at": time.monotonic(),
        }
        conn._pending_selection = sel_keep
        assert conn._try_handle_selection_turn("第一个", "s_old", turn_ctx=old_ctx) is True
        assert conn._pending_selection is sel_keep
        assert conn._try_handle_selection_turn("今天天气怎么样", "s_old", turn_ctx=old_ctx) is True
        assert conn._pending_selection is sel_keep
        assert conn._try_handle_selection_turn("两个？", "s_old", turn_ctx=old_ctx) is True
        assert conn._pending_selection is sel_keep

        # (1c) 挂起流在 UI 接管清掉 client_abort=False 后恢复，仍因 turn_gen 过期而中止且不入队过期文本（M3）
        stream_ctx = TurnContext(turn_gen=conn._next_turn_gen(), sentence_id="s_stream_old")
        conn._next_turn_gen()  # 模拟 UI 接管后递增代际并将 client_abort 置 False
        conn.client_abort = False
        res_stream = conn._consume_llm_stream(
            [("过期流式文本", None)], None, "s_stream_old", turn_ctx=stream_ctx
        )
        assert res_stream["aborted"] is True
        assert drain_queue(conn.tts.tts_text_queue) == []

        # (2) 慢工具返回期间被新轮抢占：depth==0 收尾绝不推送过期兜底 TTS 或 LAST
        started = threading.Event()
        release = threading.Event()

        class SlowToolFH(FakeFuncHandler):
            async def handle_llm_function_call(self, c, tc):
                self.calls.append(dict(tc))
                started.set()
                await asyncio.to_thread(release.wait, 2.0)
                return ActionResponse(action=Action.REQLLM, result=json.dumps({"ok": True, "executed": True}))

        llm_slow = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "M4", "quantity": 1})])]),
        ])
        conn2 = make_conn(tools=write_tools, llm=llm_slow)
        conn2.func_handler = SlowToolFH(tools=write_tools)
        conn2.loop = loop
        t = threading.Thread(target=conn2.chat, args=("出库一个M4",))
        t.start()
        assert started.wait(timeout=2.0)
        # 在工具仍在跑时清空队列并模拟新轮接管
        drain_queue(conn2.tts.tts_text_queue)
        conn2._next_turn_gen()
        conn2.sentence_id = "s_new_owner"
        release.set()
        t.join(timeout=3.0)
        assert not t.is_alive(), "慢工具线程应在超时内正常退出"
        leaked = drain_queue(conn2.tts.tts_text_queue)
        assert leaked == [], f"被抢占旧轮收尾严禁再入队任何 TTS/LAST: {leaked}"

        # (3) 统一 _turn_lock 下，在 speak_direct_and_record 拿锁前抢占轮次 -> 不入队任何过期 TTS
        conn3 = make_conn(features={"ui_selector": True}, tools=write_tools, llm=ScriptedLLM([]))
        conn3.loop = loop
        ctx_old = TurnContext(turn_gen=conn3._next_turn_gen(), sentence_id="s_ui_old")
        lock_held = threading.Event()
        release_lock = threading.Event()

        def _hold_and_preempt():
            with conn3._get_turn_lock():
                lock_held.set()
                release_lock.wait(timeout=2.0)
                conn3._next_turn_gen()
                conn3.sentence_id = "s_voice_new"

        preemptor = threading.Thread(target=_hold_and_preempt)
        preemptor.start()
        assert lock_held.wait(timeout=2.0)
        speaker = threading.Thread(
            target=conn3._get_selection_controller().speak_direct_and_record,
            args=("过期播报", "s_ui_old"),
            kwargs={"record_dialogue": False, "turn_ctx": ctx_old},
        )
        speaker.start()
        time.sleep(0.05)
        release_lock.set()
        preemptor.join(timeout=2.0)
        speaker.join(timeout=2.0)
        assert not preemptor.is_alive() and not speaker.is_alive(), "并发线程应在超时内正常退出"
        assert drain_queue(conn3.tts.tts_text_queue) == [], "被抢占的 speak_direct_and_record 严禁入队过期 TTS"
    _run_in_bg_loop(_run_m01_m02_m07_barriers)


# ===========================================================================
# 14. 回归：通用 select_param 推导（无显式 select_param 时覆盖 query_stock/stock_out/stock_in/search）
# ===========================================================================
def test_infer_select_param_unit_and_fail_closed():
    cands_distinct = [
        {"label": "光电传感器 E3Z", "sku": "SEN-E3Z", "detail": "SEN-E3Z"},
        {"label": "温湿度传感器 SHT30", "sku": "SEN-SHT30", "detail": "SEN-SHT30"},
    ]

    # 1) query_stock / stock_out / stock_in / search / resolve_name
    assert infer_select_param(
        {"product_name": "传感器"},
        cands_distinct,
        {"product_name": {"type": "string"}},
        ["product_name"],
    ) == "product_name"
    assert infer_select_param(
        {"product_name": "传感器", "quantity": 2, "reason_category": "consume"},
        cands_distinct,
        {
            "product_name": {"type": "string"},
            "quantity": {"type": "integer"},
            "reason_category": {"type": "string", "default": "consume"},
            "variant": {"type": "string", "default": None},
        },
        ["product_name", "quantity"],
    ) == "product_name"
    assert infer_select_param(
        {"query": "传感器", "entity_type": "material"},
        cands_distinct,
        {
            "query": {"type": "string", "default": None},
            "entity_type": {"type": "string", "default": "material"},
        },
        [],
    ) == "query"
    assert infer_select_param(
        {},
        cands_distinct,
        {
            "query": {"type": "string", "default": None},
            "entity_type": {"type": "string", "default": "material"},
        },
        [],
    ) == "query"
    assert infer_select_param(
        {"text": "传感器", "entity_type": "all"},
        cands_distinct,
        {"text": {"type": "string"}, "entity_type": {"type": "string", "default": "all"}},
        ["text"],
    ) == "text"

    # 2) 非 label 参数无显式 value 时 fail-closed
    assert infer_select_param(
        {"batch_no": "B01"},
        cands_distinct,
        {"batch_no": {"type": "string"}},
        ["batch_no"],
    ) is None
    assert infer_select_param(
        {"item_id": "123"},
        cands_distinct,
        {"item_id": {"type": "string"}, "name": {"type": "string"}},
        ["item_id"],
    ) is None

    # 3) 非 label 参数显式提供 value 时：唯一匹配放行，双同类型必填冲突则 fail-closed
    cands_with_str_val = [
        {"label": "传感器 A", "value": "SEN-A"},
        {"label": "传感器 B", "value": "SEN-B"},
    ]
    assert infer_select_param(
        {"item_id": "SEN", "quantity": 1},
        cands_with_str_val,
        {"item_id": {"type": "string"}, "quantity": {"type": "integer"}},
        ["item_id", "quantity"],
    ) == "item_id"
    cands_with_int_val = [
        {"label": "传感器 A", "value": 101},
        {"label": "传感器 B", "value": 102},
    ]
    assert infer_select_param(
        {"item_id": 1, "quantity": 2},
        cands_with_int_val,
        {"item_id": {"type": "integer"}, "quantity": {"type": "integer"}},
        ["item_id", "quantity"],
    ) is None

    # 4) 双白名单参数均已传入且同为必填 -> 歧义 fail-closed
    assert infer_select_param(
        {"name": "传感器", "target_name": "仓库"},
        cands_distinct,
        {"name": {"type": "string"}, "target_name": {"type": "string"}},
        ["name", "target_name"],
    ) is None

    # 5) 多候选 label 完全相同（如同名多规格） -> fail-closed，避免重复提交同一名称死循环
    dup_label_cands = [
        {"label": "螺栓", "sku": "BOLT-M4", "detail": "M4"},
        {"label": "螺栓", "sku": "BOLT-M5", "detail": "M5"},
    ]
    assert infer_select_param(
        {"product_name": "螺栓", "quantity": 1},
        dup_label_cands,
        {"product_name": {"type": "string"}, "quantity": {"type": "integer"}},
        ["product_name", "quantity"],
    ) is None

    # 6) 含未支持 root schema 关键字 -> fail-closed
    assert infer_select_param(
        {"product_name": "传感器"},
        cands_distinct,
        {"product_name": {"type": "string"}},
        ["product_name"],
        root_schema={"type": "object", "properties": {"product_name": {"type": "string"}}, "anyOf": [{"required": ["product_name"]}]},
    ) is None


def test_ui_select_missing_select_param_repro_and_multi_tools():
    """复现线上实测：query_stock(product_name="传感器") -> data.candidates (无 select_param) -> ui_select(index=1)。"""
    query_stock_schema = {
        "type": "function",
        "function": {
            "name": "query_stock",
            "parameters": {
                "type": "object",
                "properties": {"product_name": {"type": "string"}},
                "required": ["product_name"],
            },
        },
    }
    stock_out_schema = {
        "type": "function",
        "function": {
            "name": "stock_out",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_name": {"type": "string"},
                    "quantity": {"type": "integer"},
                    "reason_category": {"type": "string", "default": "consume"},
                },
                "required": ["product_name", "quantity"],
            },
        },
    }
    stock_in_schema = {
        "type": "function",
        "function": {
            "name": "stock_in",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_name": {"type": "string"},
                    "quantity": {"type": "integer"},
                    "reason_category": {"type": "string", "default": "purchase"},
                },
                "required": ["product_name", "quantity"],
            },
        },
    }
    search_schema = {
        "type": "function",
        "function": {
            "name": "search",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "default": None},
                    "entity_type": {"type": "string", "default": "material"},
                },
            },
        },
    }

    ask_resp = json.dumps(
        {
            "ok": False,
            "executed": False,
            "say": "找到多个相似产品：光电传感器 E3Z（SEN-E3Z）、温湿度传感器 SHT30（SEN-SHT30）。请告诉我具体是哪个。",
            "say_kind": "ask",
            "data": {
                "candidates": [
                    {"name": "光电传感器 E3Z", "sku": "SEN-E3Z", "spec": "", "score": 93.8, "stock": None},
                    {"name": "温湿度传感器 SHT30", "sku": "SEN-SHT30", "spec": "", "score": 92.7, "stock": None},
                ]
            },
            "awaiting_confirm": None,
        },
        ensure_ascii=False,
    )

    # (a) 线上实测完整链路：query_stock("传感器") -> 推送 2 项选单 -> ui_select(index=1) -> 确定性直调 query_stock("温湿度传感器 SHT30")
    def _run_query_stock_repro(loop):
        llm = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "query_stock", {"product_name": "传感器"})])]),
        ])
        conn = make_conn(
            features={"ui_selector": True},
            tools=[query_stock_schema],
            llm=llm,
            tool_results=[
                ActionResponse(action=Action.REQLLM, result=ask_resp),
                ActionResponse(
                    action=Action.REQLLM,
                    result=json.dumps(
                        {"ok": True, "executed": False, "say": "温湿度传感器 SHT30 当前库存 18 个，在 A2-03。"},
                        ensure_ascii=False,
                    ),
                ),
            ],
        )
        conn.loop = loop
        conn.chat("看一下传感器库存。")

        assert conn._pending_selection is not None
        assert conn._pending_selection["action"] == "query_stock"
        assert conn._pending_selection["select_param"] == "product_name"
        sel_id = conn._pending_selection["id"]
        drain_queue(conn.tts.tts_text_queue)

        conn.handle_ui_select_event(
            {"session_id": conn.session_id, "type": "ui_select", "id": sel_id, "index": 1, "action": "select"}
        )

        # 未退回 LLM，确定性直调 query_stock(product_name="温湿度传感器 SHT30")
        assert len(llm.seen_messages) == 1, f"不应退回 LLM，实际 LLM 调用次数: {len(llm.seen_messages)}"
        assert len(conn.func_handler.calls) == 2
        second_call = conn.func_handler.calls[1]
        assert second_call["name"] == "query_stock"
        assert json.loads(second_call["arguments"]) == {"product_name": "温湿度传感器 SHT30"}
        tts_txt = "".join(
            it.content_detail for it in drain_queue(conn.tts.tts_text_queue) if it.content_type == ContentType.TEXT
        )
        assert "温湿度传感器 SHT30 当前库存 18 个" in tts_txt, tts_txt

    _run_in_bg_loop(_run_query_stock_repro)

    # (b) stock_out / stock_in / search 走同一通用推导逻辑
    cases = [
        (
            stock_out_schema,
            "stock_out",
            {"product_name": "传感器", "quantity": 2, "reason_category": "consume"},
            0,
            {"product_name": "光电传感器 E3Z", "quantity": 2, "reason_category": "consume"},
            {"ok": True, "executed": True, "say": "已出库 2 个光电传感器 E3Z。"},
        ),
        (
            stock_in_schema,
            "stock_in",
            {"product_name": "传感器", "quantity": 5},
            1,
            {"product_name": "温湿度传感器 SHT30", "quantity": 5},
            {"ok": True, "executed": True, "say": "已入库 5 个温湿度传感器 SHT30。"},
        ),
        (
            search_schema,
            "search",
            {"query": "传感器", "entity_type": "material"},
            1,
            {"query": "温湿度传感器 SHT30", "entity_type": "material"},
            {"ok": True, "executed": False, "say": "找到 1 条匹配：温湿度传感器 SHT30。"},
        ),
    ]
    for schema, tname, init_args, pick_idx, expected_args, ok_payload in cases:
        def _run_tool_case(loop, s=schema, name=tname, ia=init_args, idx=pick_idx, exp=expected_args, okp=ok_payload):
            llm = ScriptedLLM([("chunks", [("", [tool_call_chunk("tc1", name, ia)])])])
            conn = make_conn(
                features={"ui_selector": True},
                tools=[s],
                llm=llm,
                tool_results=[
                    ActionResponse(action=Action.REQLLM, result=ask_resp),
                    ActionResponse(action=Action.REQLLM, result=json.dumps(okp, ensure_ascii=False)),
                ],
            )
            conn.loop = loop
            conn.chat("测试多工具消歧")
            assert conn._pending_selection is not None
            sel_id = conn._pending_selection["id"]
            drain_queue(conn.tts.tts_text_queue)
            conn.handle_ui_select_event({"type": "ui_select", "id": sel_id, "index": idx, "action": "select"})
            assert len(llm.seen_messages) == 1, f"{name} 不应退回 LLM"
            assert len(conn.func_handler.calls) == 2
            assert conn.func_handler.calls[1]["name"] == name
            assert json.loads(conn.func_handler.calls[1]["arguments"]) == exp
        _run_in_bg_loop(_run_tool_case)

    # (c) 安全护栏：缺失必填 enum 参数或 awaiting_confirm 场景仍拒绝盲调写工具并退回 clarification_only
    def _run_guardrails(loop):
        strict_write_schema = {
            "type": "function",
            "function": {
                "name": "stock_out",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "product_name": {"type": "string"},
                        "quantity": {"type": "integer"},
                        "reason": {"type": "string", "enum": ["scrap", "consume"]},
                    },
                    "required": ["product_name", "quantity", "reason"],
                },
            },
        }
        # 缺必填 reason：即使推导出了 select_param="product_name"，仍须因 missing_required:reason 退回澄清且禁写
        llm1 = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_out", {"product_name": "传感器", "quantity": 1})])]),
            ("chunks", [("", [tool_call_chunk("tc_bad", "stock_out", {"product_name": "温湿度传感器 SHT30", "quantity": 1, "reason": "scrap"})])]),
        ])
        conn1 = make_conn(
            features={"ui_selector": True},
            tools=[strict_write_schema],
            llm=llm1,
            tool_results=[ActionResponse(action=Action.REQLLM, result=ask_resp)],
        )
        conn1.loop = loop
        conn1.chat("出库一个传感器")
        assert conn1._pending_selection is not None
        assert conn1._pending_selection["select_param"] == "product_name"
        sel_id1 = conn1._pending_selection["id"]
        conn1.handle_ui_select_event({"type": "ui_select", "id": sel_id1, "index": 1, "action": "select"})
        assert len(conn1.func_handler.calls) == 1, "缺必填 enum 时严禁盲调写工具"

        # awaiting_confirm 非空且未显式指定 select_param：不自动推导 select_param，避免劫持 patch 确认流
        awaiting_resp = json.dumps(
            {
                "ok": False,
                "executed": False,
                "say": "库里已有相近规格，要已有规格还是新建规格？",
                "say_kind": "ask",
                "data": {
                    "candidates": [
                        {"name": "传感器 E3Z", "sku": "SEN-E3Z", "spec": "NPN"},
                        {"name": "传感器 SHT30", "sku": "SEN-SHT30", "spec": "I2C"},
                    ]
                },
                "awaiting_confirm": {"patch": {"allow_new_variant": True}},
            },
            ensure_ascii=False,
        )
        llm2 = ScriptedLLM([
            ("chunks", [("", [tool_call_chunk("tc1", "stock_in", {"product_name": "传感器", "quantity": 1})])]),
            ("chunks", [("", [tool_call_chunk("da1", "direct_answer", {"response": "请确认是否使用已有规格或新建规格。"})])]),
        ])
        conn2 = make_conn(
            features={"ui_selector": True},
            tools=[stock_in_schema],
            llm=llm2,
            tool_results=[ActionResponse(action=Action.REQLLM, result=awaiting_resp)],
        )
        conn2.loop = loop
        conn2.chat("入库一个传感器")
        assert conn2._pending_selection is not None
        assert conn2._pending_selection["select_param"] is None
        sel_id2 = conn2._pending_selection["id"]
        conn2.handle_ui_select_event({"type": "ui_select", "id": sel_id2, "index": 0, "action": "select"})
        assert len(conn2.func_handler.calls) == 1, "awaiting_confirm 场景未经显式 select_param 不得盲调写工具"

    _run_in_bg_loop(_run_guardrails)


if __name__ == "__main__":
    test_parse_selection_reply()
    test_pure_syntactic_target_detection()
    test_ambiguous_followup_triggers_selection_and_explicit_passes_through()
    test_generic_mcp_ask_contract_and_ui_push()
    test_ui_select_deterministic_exec_interrupt_tts_and_anti_replay()
    test_write_guard_unit_patterns()
    test_write_guard_intercepts_hallucination_and_zero_delay_for_reads()
    test_fewshot_late_mcp_race_and_isomorphic_history()
    test_ovs_tts_never_splits_numbers_or_model_codes()
    test_write_guard_blocks_hallucination_after_failed_or_empty_write_tool()
    test_ui_select_cancels_pending_asr_listen_timeout()
    test_blocker1_ui_select_strict_atomic_validation()
    test_blocker2_parse_selection_reply_rejects_unsafe_utterances()
    test_blocker3_unknown_state_three_way_and_timeout_no_false_retry()
    test_blocker4_strict_selection_arg_binding()
    test_major1_close_concurrency_rate_ctrl_thread_and_listen_gen()
    test_major2_write_guard_bypasses_and_false_positives()
    test_r2_adversarial_blockers_b01_to_b09()
    test_r2_adversarial_majors_m02_to_m13()
    test_r3_structural_invariants_all_findings()
    test_option_a_architectural_subtraction_6b_7m()
    test_infer_select_param_unit_and_fail_closed()
    test_ui_select_missing_select_param_repro_and_multi_tools()
    print("\n全部通过 ✓")
