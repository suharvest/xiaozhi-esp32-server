# -*- coding: utf-8 -*-
"""通用选单状态机控制器（SelectionController）。

封装自 ConnectionHandler：
- 选单生命周期与线程安全锁（close() 立即清理并拒绝后续事件）；
- ui_select 严格原子校验（features.ui_selector===True、非空精确 id、action 白名单、select 合法整数 index）；
- 基于 JSON Schema 的确定性参数校验与绑定（fail-closed：不猜 enum[0]、不填 label 到 id/itemId、不覆写用户参数）；
- 参数不完整退回 LLM 澄清时启用 clarification_only 禁止写工具派发；
- 写工具调用超时或派发后异常返回 executed="unknown"（绝不伪造 executed=False）；
- 线程安全地经事件循环重置 audio_rate_controller（严禁在关闭 loop 后跨线程操作 asyncio），
  按 WS 收到事件时捕获的 listen_gen 取消 ASR listen 超时，并校验 turn_gen 防止陈旧轮次覆盖选单。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import queue
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
from core.utils.bilingual_session import has_unwanted_chinese_for_language
from core.utils.dialogue import Message
from core.utils.domain_vocab import normalize_lang_code
from core.utils.output_guards import (
    get_translation_fail_reply,
    guard_direct_text_for_language,
    translate_reply_to_target_language,
    validate_translated_reply_for_write_state,
)
from core.utils.turn_guard import (
    STALE_TURN_SENTINEL,
    TurnContext,
    dispatch_tool_if_current,
)
from core.utils.ui_selector import (
    ALLOWED_UI_SELECT_ACTIONS,
    DEFAULT_UI_SELECTOR_TIMEOUT_SEC,
    MAX_SELECTION_OPTIONS,
    SELECTION_TTL_SEC,
    build_ui_options_payload,
    candidate_dedup_key,
    extract_candidates_from_tool_result,
    extract_qty_from_utterance,
    format_selection_prompt,
    format_tool_exec_reply,
    get_selection_prompts,
    has_explicit_target,
    infer_select_param,
    is_interrogative_utterance,
    is_unrelated_read_question,
    parse_selection_reply,
    validate_and_bind_selection_args,
)
from core.utils.write_guard import (
    STATE_CONFIRMED_NOT_EXECUTED,
    STATE_CONFIRMED_SUCCESS,
    STATE_UNKNOWN,
    WriteGuard,
)
from plugins_func.register import Action


def _parse_positive_timeout(raw_val: Any, default: float = 30.0) -> float:
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


class SelectionController:
    """挂接在 ConnectionHandler 上的选单状态机控制器。"""

    def __init__(self, conn: Any, tag: str):
        self.conn = conn
        self.tag = tag
        self._closed = False

    def _get_lock(self) -> threading.RLock:
        getter = getattr(self.conn, "_get_turn_lock", None)
        if callable(getter):
            return getter()
        lock = getattr(self.conn, "_turn_lock", None)
        if lock is None:
            lock = threading.RLock()
            self.conn._turn_lock = lock
        return lock

    def _is_closed(self) -> bool:
        if self._closed:
            return True
        stop_event = getattr(self.conn, "stop_event", None)
        return bool(stop_event is not None and stop_event.is_set())

    def close(self) -> None:
        """连接关闭时立即清空待选状态与最近候选并置位中止，杜绝断连后延迟触发写工具。"""
        with self._get_lock():
            self._closed = True
            self.conn._pending_selection = None
            self.conn._recent_candidates = []
            self.conn._recent_candidates_ts = 0.0

    def has_ui_selector(self) -> bool:
        """仅当客户端显式协商 ``features.ui_selector is True``（严格布尔）时返回 True。"""
        features = getattr(self.conn, "features", None)
        return isinstance(features, dict) and features.get("ui_selector") is True

    def get_selection_prompts(self, *, turn_ctx: Optional[TurnContext] = None):
        cfg = getattr(self.conn, "config", None) or {}
        lang = (
            (turn_ctx.session_language if turn_ctx is not None else None)
            or getattr(self.conn, "session_language", None)
            or getattr(self.conn, "client_language", None)
            or cfg.get("ui_selector_language")
            or "zh"
        )
        overrides = cfg.get("ui_selector_prompts")
        return get_selection_prompts(lang=lang, overrides=overrides)

    def send_device_ui_mcp_fire_and_forget(self, tool_name: str, arguments: dict) -> None:
        """直发用户级设备 MCP 工具（不经 LLM 工具表，不污染前缀缓存）。"""
        if self._is_closed() or not self.has_ui_selector():
            return
        ws = getattr(self.conn, "websocket", None)
        loop = getattr(self.conn, "loop", None)
        if ws is None or loop is None or loop.is_closed():
            return
        with self._get_lock():
            seq = getattr(self.conn, "_ui_rpc_seq", 0) + 1
            self.conn._ui_rpc_seq = seq
        rpc_id = 900000 + seq
        envelope = {
            "session_id": self.conn.session_id,
            "type": "mcp",
            "payload": {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
        }
        msg_str = json.dumps(envelope, ensure_ascii=False)
        try:
            asyncio.run_coroutine_threadsafe(ws.send(msg_str), loop)
        except Exception as e:
            self.conn.logger.bind(tag=self.tag).warning(
                f"[UI-Select] 发送 {tool_name} 失败: {e}"
            )

    def push_ui_options(self, sel: dict) -> None:
        """Route 2：向支持 ui_selector 的设备非阻塞推送触摸/旋钮选单卡片。"""
        if not self.has_ui_selector() or self._is_closed():
            return
        try:
            prompts = self.get_selection_prompts()
            timeout_sec = int(
                (getattr(self.conn, "config", None) or {}).get(
                    "ui_selector_timeout_sec", DEFAULT_UI_SELECTOR_TIMEOUT_SEC
                )
            )
            payload = build_ui_options_payload(
                sel, prompts=prompts, timeout_sec=timeout_sec
            )
            self.send_device_ui_mcp_fire_and_forget("self.ui.show_options", payload)
            self.conn.logger.bind(tag=self.tag).info(
                f"[UI-Select] 已向设备推送选单: id={payload['id']} "
                f"title={payload['title']} count={len(sel.get('options') or [])}"
            )
        except Exception as e:
            self.conn.logger.bind(tag=self.tag).warning(
                f"[UI-Select] 推送选单失败（降级语音）: {e}"
            )

    def dismiss_ui_options(self, sel_id: str = "") -> None:
        """Route 2：关闭设备屏幕选单。"""
        if not self.has_ui_selector():
            return
        self.send_device_ui_mcp_fire_and_forget(
            "self.ui.dismiss_options", {"id": sel_id or ""}
        )

    def reset_audio_rate_controller_threadsafe(self) -> None:
        """严禁在工作线程直接操作 asyncio 对象，统一经活跃 event loop 线程 reset。"""
        rate_ctrl = getattr(self.conn, "audio_rate_controller", None)
        if rate_ctrl is None or not hasattr(rate_ctrl, "reset"):
            return

        def _do_reset():
            try:
                rate_ctrl.reset()
            except Exception as e:
                self.conn.logger.bind(tag=self.tag).debug(
                    f"[UI-Select] 重置音频流控器失败: {e}"
                )

        loop = getattr(self.conn, "loop", None)
        if loop is None:
            _do_reset()
            return
        if loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            _do_reset()
        else:
            try:
                loop.call_soon_threadsafe(_do_reset)
            except RuntimeError:
                pass

    def drain_tts_queues(self) -> None:
        """清空 TTS 文本/音频队列，并线程安全地调度音频流控器 reset。"""
        tts = getattr(self.conn, "tts", None)
        if tts is not None:
            for q_name in ("tts_text_queue", "tts_audio_queue"):
                q = getattr(tts, q_name, None)
                if q is None:
                    continue
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
            if hasattr(tts, "tts_audio_first_sentence"):
                tts.tts_audio_first_sentence = True
        self.reset_audio_rate_controller_threadsafe()

    def _is_turn_current(self, turn_ctx: Optional[TurnContext]) -> bool:
        if self._is_closed():
            return False
        if turn_ctx is None:
            return True
        fn = getattr(self.conn, "_is_turn_current", None)
        return fn(turn_ctx) if callable(fn) else True

    def interrupt_tts_for_ui_select(
        self,
        new_sentence_id: str,
        *,
        turn_ctx: Optional[TurnContext] = None,
        was_speaking: Optional[bool] = None,
        skip_local_drain: bool = False,
    ) -> None:
        """中止/清理上一句尚未播完的选单提示 TTS，每次副作用前均在统一轮次锁内校验 turn_ctx 归属。"""
        with self._get_lock():
            if not self._is_turn_current(turn_ctx):
                return
            if was_speaking is None:
                was_speaking = bool(getattr(self.conn, "client_is_speaking", False))
            if not skip_local_drain:
                self.conn.client_abort = False
                self.conn.sentence_id = new_sentence_id
                self.drain_tts_queues()

        ws = getattr(self.conn, "websocket", None)
        loop = getattr(self.conn, "loop", None)
        if ws is not None and loop is not None and not loop.is_closed():
            async def _reset_device_tts():
                if (
                    not self._is_turn_current(turn_ctx)
                    or getattr(self.conn, "sentence_id", None) != new_sentence_id
                ):
                    return
                if was_speaking:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "tts",
                                "state": "stop",
                                "session_id": self.conn.session_id,
                            }
                        )
                    )
                    if self._is_turn_current(turn_ctx) and getattr(self.conn, "sentence_id", None) == new_sentence_id:
                        self.conn.clearSpeakStatus()
                if (
                    not self._is_turn_current(turn_ctx)
                    or getattr(self.conn, "sentence_id", None) != new_sentence_id
                ):
                    return
                await ws.send(
                    json.dumps(
                        {
                            "type": "tts",
                            "state": "start",
                            "session_id": self.conn.session_id,
                        }
                    )
                )
                if self._is_turn_current(turn_ctx) and getattr(self.conn, "sentence_id", None) == new_sentence_id:
                    self.conn.client_is_speaking = True

            try:
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is loop:
                    loop.create_task(_reset_device_tts())
                else:
                    fut = asyncio.run_coroutine_threadsafe(_reset_device_tts(), loop)
                    try:
                        fut.result(timeout=2.0)
                    except Exception:
                        fut.cancel()
                        raise
            except Exception as e:
                self.conn.logger.bind(tag=self.tag).warning(
                    f"[UI-Select] 切分/重置设备 TTS 状态失败: {e}"
                )
        elif was_speaking:
            self.conn.clearSpeakStatus()

    def cancel_asr_listen_timeout(self, expected_listen_gen: Optional[int] = None) -> None:
        """线程安全且带代际核对地取消挂起的 ASR listen 超时兜底任务并清理聆听缓冲。"""
        asr = getattr(self.conn, "asr", None)
        loop = getattr(self.conn, "loop", None)
        gen = (
            expected_listen_gen
            if expected_listen_gen is not None
            else getattr(self.conn, "_listen_gen", 0)
        )

        def _do_cancel():
            cur_gen = getattr(self.conn, "_listen_gen", 0)
            if cur_gen != gen:
                return
            if asr is not None and hasattr(asr, "_cancel_listen_timeout"):
                asr._cancel_listen_timeout(self.conn, expected_listen_gen=gen)
            else:
                task = getattr(self.conn, "_listen_timeout_task", None)
                if task is not None and not task.done():
                    task.cancel()
                self.conn._listen_timeout_task = None
            if hasattr(self.conn, "asr_audio") and hasattr(
                self.conn, "client_audio_buffer"
            ):
                try:
                    self.conn.reset_audio_states()
                except Exception as e:
                    self.conn.logger.bind(tag=self.tag).debug(
                        f"[UI-Select] 复位音频状态失败: {e}"
                    )

        if loop is None:
            _do_cancel()
            return
        if loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            _do_cancel()
        else:
            try:
                loop.call_soon_threadsafe(_do_cancel)
            except RuntimeError:
                pass

    def speak_direct_and_record(
        self,
        text: str,
        current_sentence_id: str,
        *,
        record_dialogue: bool = True,
        turn_ctx: Optional[TurnContext] = None,
    ) -> None:
        """在 depth==0 直接播报确定性回复并关闭本轮 TTS 流（在统一轮次锁内二次核验归属防过期播报）。"""
        with self._get_lock():
            if not self._is_turn_current(turn_ctx):
                return
            if turn_ctx is not None:
                turn_ctx.pending_tool_answer = False
                turn_ctx.turn_tts_closed = True
                turn_ctx.streamed_tts_text_len += len(text or "")
            self.conn.tts.store_tts_text(current_sentence_id, text)
            self.conn.tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id=current_sentence_id,
                    sentence_type=SentenceType.MIDDLE,
                    content_type=ContentType.TEXT,
                    content_detail=text,
                )
            )
            self.conn.tts.tts_text_queue.put(
                TTSMessageDTO(
                    sentence_id=current_sentence_id,
                    sentence_type=SentenceType.LAST,
                    content_type=ContentType.ACTION,
                )
            )
        if record_dialogue:
            self.conn._record_direct_answer_dialogue(text)

    def _get_tool_schema_info(
        self, tool_name: str
    ) -> Tuple[Dict[str, Any], Any, Optional[Dict[str, Any]]]:
        fh = getattr(self.conn, "func_handler", None)
        if fh is None or not hasattr(fh, "get_functions"):
            return {}, [], None
        for fn in fh.get_functions() or []:
            fdef = fn.get("function") if isinstance(fn, dict) else None
            if isinstance(fdef, dict) and fdef.get("name") == tool_name:
                params = fdef.get("parameters")
                if not isinstance(params, dict):
                    return {}, [], None
                props = params.get("properties")
                req = params.get("required")
                return (
                    props if isinstance(props, dict) else {},
                    req,
                    params,
                )
        return {}, [], None

    def _get_tool_annotations(self, tool_name: str) -> Optional[Dict[str, Any]]:
        getter = getattr(self.conn, "_get_tool_annotations", None)
        if callable(getter):
            return getter(tool_name)
        return None

    def handle_ui_select_event(
        self, msg_json: dict, *, expected_listen_gen: Optional[int] = None
    ) -> None:
        """处理设备端触摸/旋钮发回的 ui_select 事件（原子全量校验后才消费选单）。"""
        if not isinstance(msg_json, dict) or self._is_closed():
            return
        now = time.monotonic()

        with self._get_lock():
            if self._is_closed():
                return
            # 0) 强制要求连接已显式协商 ui_selector 能力（防止未协商通道消费语音选单）
            if not self.has_ui_selector():
                self.conn.logger.bind(tag=self.tag).warning(
                    "[UI-Select] 拒绝未协商 ui_selector 能力的连接事件（保留选单）"
                )
                return
            sel = getattr(self.conn, "_pending_selection", None)
            if sel is None:
                self.conn.logger.bind(tag=self.tag).info(
                    f"[UI-Select] 忽略过期/无效事件: {msg_json}"
                )
                return
            if now - sel.get("created_at", 0) > SELECTION_TTL_SEC:
                self.conn._pending_selection = None
                self.conn.logger.bind(tag=self.tag).info(
                    f"[UI-Select] 忽略已超时选单事件: {msg_json}"
                )
                return

            # 1) 强制 sel_id 非空字符串且精确匹配当前选单 id
            sel_id = msg_json.get("id")
            cur_id = sel.get("id")
            if (
                not isinstance(sel_id, str)
                or not sel_id
                or not isinstance(cur_id, str)
                or not cur_id
                or sel_id != cur_id
            ):
                self.conn.logger.bind(tag=self.tag).info(
                    f"[UI-Select] id 无效或不匹配（保留选单）: got={sel_id!r} cur={cur_id!r}"
                )
                return

            # 2) 强制 action 属于白名单
            action = msg_json.get("action")
            if not isinstance(action, str) or action not in ALLOWED_UI_SELECT_ACTIONS:
                self.conn.logger.bind(tag=self.tag).warning(
                    f"[UI-Select] 拒绝未知 action（保留选单）: {action!r}"
                )
                return

            # 3) 当 action == "select" 时，强制 index 为非 bool 合法整数且不越界
            options = sel.get("options") or []
            idx = msg_json.get("index")
            if action == "select":
                if (
                    isinstance(idx, bool)
                    or not isinstance(idx, int)
                    or idx < 0
                    or idx >= len(options)
                ):
                    self.conn.logger.bind(tag=self.tag).warning(
                        f"[UI-Select] 拒绝非法 index（保留选单）: {idx!r} (len={len(options)})"
                    )
                    return

            # 4) 全部校验通过后在统一轮次锁内原子完成：消费选单、递增 turn_gen、重置队列与入队 FIRST
            self.conn._pending_selection = None
            if action == "timeout":
                ui_turn_gen = 0
                current_sentence_id = ""
                was_speaking = False
            else:
                next_gen_fn = getattr(self.conn, "_next_turn_gen", None)
                ui_turn_gen = next_gen_fn() if callable(next_gen_fn) else 0
                current_sentence_id = str(uuid.uuid4().hex)
                was_speaking = bool(getattr(self.conn, "client_is_speaking", False))
                self.conn.client_abort = False
                self.conn.sentence_id = current_sentence_id
                self.drain_tts_queues()
                if getattr(self.conn, "tts", None) is not None:
                    self.conn.tts.tts_text_queue.put(
                        TTSMessageDTO(
                            sentence_id=current_sentence_id,
                            sentence_type=SentenceType.FIRST,
                            content_type=ContentType.ACTION,
                        )
                    )

        if action == "timeout":
            self.conn.logger.bind(tag=self.tag).info(
                f"[UI-Select] 选单超时关闭: id={sel_id}"
            )
            return

        active_lang = normalize_lang_code(
            getattr(self.conn, "session_language", None)
            or getattr(self.conn, "client_language", None)
            or "zh"
        )
        turn_ctx = TurnContext(
            turn_gen=ui_turn_gen,
            sentence_id=current_sentence_id,
            session_language=active_lang if active_lang != "auto" else None,
        )
        if not self._is_turn_current(turn_ctx):
            return

        self.cancel_asr_listen_timeout(expected_listen_gen=expected_listen_gen)
        self.interrupt_tts_for_ui_select(
            current_sentence_id,
            turn_ctx=turn_ctx,
            was_speaking=was_speaking,
            skip_local_drain=True,
        )
        if not self._is_turn_current(turn_ctx):
            return

        prompts = self.get_selection_prompts(turn_ctx=turn_ctx)
        if action == "cancel":
            self.conn.dialogue.put(Message(role="user", content=prompts.cancel_label))
            cancel_reply = guard_direct_text_for_language(
                self.conn, prompts.cancelled_reply, self.conn.logger, self.tag, turn_ctx=turn_ctx
            )
            self.speak_direct_and_record(
                cancel_reply, current_sentence_id, turn_ctx=turn_ctx
            )
            return

        chosen = options[idx]
        if active_lang not in ("zh", "auto"):
            sel_user_msg = f"Selected option {idx + 1}: {chosen.get('label', '')}"
        else:
            sel_user_msg = f"选择第{idx + 1}个：{chosen.get('label', '')}"
        self.conn.dialogue.put(Message(role="user", content=sel_user_msg))
        self.execute_pending_selection(
            sel, idx, current_sentence_id, turn_ctx=turn_ctx
        )

    def _fallback_to_llm_clarification(
        self,
        sel: dict,
        opt: dict,
        current_sentence_id: str,
        reason: str,
        *,
        clarification_only: bool = False,
        turn_ctx: Optional[TurnContext] = None,
    ) -> None:
        """参数绑定不完整或未绑定工具名时退回 LLM 处理；参数校验失败时启用 clarification_only 禁止写工具。"""
        original_query = sel.get("original_query") or ""
        label = opt.get("label", "")
        active_lang = normalize_lang_code(
            (turn_ctx.session_language if turn_ctx is not None else None)
            or getattr(self.conn, "session_language", None)
            or getattr(self.conn, "client_language", None)
            or "zh"
        )
        if active_lang not in ("zh", "auto"):
            if original_query:
                disambiguated = f"{original_query} (target: {label})"
            elif sel.get("action"):
                disambiguated = (
                    f"For '{label}', ask the user to confirm missing or invalid parameters before acting."
                )
            else:
                disambiguated = label
        else:
            if original_query:
                disambiguated = f"{original_query}（目标：{label}）"
            elif sel.get("action"):
                disambiguated = f"针对「{label}」，请先向用户确认缺少或无效的参数后再执行操作。"
            else:
                disambiguated = label
        self.conn.logger.bind(tag=self.tag).info(
            f"[Selection] 退回 LLM 处理 ({reason}, clarification_only={clarification_only}): {disambiguated}"
        )
        msgs = getattr(self.conn.dialogue, "dialogue", None)
        if msgs and getattr(msgs[-1], "role", None) == "user":
            msgs[-1].content = disambiguated
        else:
            self.conn.dialogue.put(Message(role="user", content=disambiguated))
        self.conn._chat_inner(
            disambiguated,
            depth=0,
            current_sentence_id=current_sentence_id,
            _skip_first_and_user_msg=True,
            turn_ctx=turn_ctx,
            clarification_only=clarification_only,
        )

    def execute_pending_selection(
        self,
        sel: dict,
        idx: int,
        current_sentence_id: str,
        *,
        turn_ctx: Optional[TurnContext] = None,
    ) -> None:
        """执行用户选中的候选对象（语音序号 / 屏幕点击 / 旋钮确认共用此入口）。"""
        if self._is_closed():
            return
        is_current = getattr(self.conn, "_is_turn_current", None)
        if turn_ctx is not None and callable(is_current) and not is_current(turn_ctx):
            return
        opts = sel.get("options") or []
        if idx < 0 or idx >= len(opts):
            return
        opt = opts[idx]
        action = sel.get("action")

        if not action:
            self._fallback_to_llm_clarification(
                sel,
                opt,
                current_sentence_id,
                reason="no_bound_action",
                clarification_only=False,
                turn_ctx=turn_ctx,
            )
            return

        props, required, root_schema = self._get_tool_schema_info(action)
        args, err_reason = validate_and_bind_selection_args(
            sel, opt, props, required, root_schema=root_schema
        )
        if args is None:
            self.conn.logger.bind(tag=self.tag).warning(
                f"[Selection] 参数校验未通过，拒绝确定性直调 {action}: {err_reason}"
            )
            self._fallback_to_llm_clarification(
                sel,
                opt,
                current_sentence_id,
                reason=err_reason or "invalid_args",
                clarification_only=True,
                turn_ctx=turn_ctx,
            )
            return

        if not self._is_turn_current(turn_ctx):
            return

        prompts = self.get_selection_prompts(turn_ctx=turn_ctx)
        wg = self.conn._get_write_guard()
        tc_id = f"sel_exec_{uuid.uuid4().hex[:8]}"
        tool_call_data = {
            "id": tc_id,
            "name": action,
            "arguments": json.dumps(args, ensure_ascii=False),
        }
        self.conn.logger.bind(tag=self.tag).info(
            f"[Selection] 确定性执行选中项 #{idx + 1}: {action}({args})"
        )
        tool_call_timeout = _parse_positive_timeout(
            (getattr(self.conn, "config", None) or {}).get("tool_call_timeout", 30),
            default=30.0,
        )
        get_orig = getattr(self.conn, "_get_original_tool_name", None)
        orig_action = get_orig(action) if callable(get_orig) else None
        is_write = wg.is_write_tool(
            action,
            annotations=self._get_tool_annotations(action),
            original_name=orig_action,
        )
        try:
            fut = asyncio.run_coroutine_threadsafe(
                dispatch_tool_if_current(self.conn, turn_ctx, tool_call_data),
                self.conn.loop,
            )
            res = fut.result(timeout=tool_call_timeout)
            if res is STALE_TURN_SENTINEL:
                self.conn.logger.bind(tag=self.tag).info(
                    f"[Selection] 轮次已过期/中止，放弃提交工具 {action}"
                )
                return
            raw_res = (
                (getattr(res, "result", None) or getattr(res, "response", None))
                if res is not None
                else None
            )
            # 保留外层 Action 语义：写工具外层 Action.ERROR/NOTFOUND 与内层成功矛盾时强制归为 executed="unknown"
            res_action = getattr(res, "action", None)
            if is_write and res_action in (Action.ERROR, Action.NOTFOUND):
                inner_state = wg.classify_tool_result_state(raw_res, is_write=True)
                if inner_state in (STATE_CONFIRMED_SUCCESS, STATE_UNKNOWN):
                    raw_res = json.dumps(
                        {
                            "ok": False,
                            "executed": "unknown",
                            "error": "contradictory_action_error"
                            if inner_state == STATE_CONFIRMED_SUCCESS
                            else "action_error_unknown",
                            "say": prompts.default_exec_unknown,
                        },
                        ensure_ascii=False,
                    )
        except (TimeoutError, asyncio.TimeoutError, concurrent.futures.TimeoutError) as e:
            self.conn.logger.bind(tag=self.tag).error(
                f"[Selection] 执行工具 {action} 超时 (is_write={is_write}): {e}"
            )
            if is_write:
                raw_res = json.dumps(
                    {
                        "ok": False,
                        "executed": "unknown",
                        "error": "tool_timeout",
                        "say": prompts.default_exec_unknown,
                    },
                    ensure_ascii=False,
                )
            else:
                raw_res = json.dumps(
                    {
                        "ok": False,
                        "executed": False,
                        "error": "tool_timeout",
                        "say": prompts.default_exec_fail,
                    },
                    ensure_ascii=False,
                )
        except Exception as e:
            self.conn.logger.bind(tag=self.tag).error(
                f"[Selection] 执行工具 {action} 异常 (is_write={is_write}): {e}"
            )
            if is_write:
                raw_res = json.dumps(
                    {
                        "ok": False,
                        "executed": "unknown",
                        "error": "tool_exception",
                        "say": prompts.default_exec_unknown,
                    },
                    ensure_ascii=False,
                )
            else:
                raw_res = json.dumps(
                    {"ok": False, "executed": False, "say": str(e)}, ensure_ascii=False
                )

        raw_res = wg.normalize_empty_tool_result(
            raw_res, tool_name=action, is_write=is_write
        )
        exec_state = (
            wg.classify_tool_result_state(raw_res, is_write=True) if is_write else None
        )
        reply = format_tool_exec_reply(
            raw_res, prompts=prompts, is_write=is_write, write_guard=wg
        )
        # Layer 1 近因提醒：非中文会话收到含不合语种中文的工具结果时仅追加尾部提醒（保 KV 前缀）
        append_reminder = getattr(self.conn, "_append_cjk_tool_language_reminder", None)
        tool_content = str(raw_res)
        if callable(append_reminder):
            tool_content, _ = append_reminder(tool_content, turn_ctx=turn_ctx)
        # 无论后续是否被新轮次取代，已提交执行的写/读结果均先入账对话历史（保持审计一致性），
        # 但仅当本轮仍为活跃轮次且连接未关闭时才向用户推送 TTS 输出
        self.conn.dialogue.put(
            Message(
                role="assistant",
                tool_calls=[
                    {
                        "id": tc_id,
                        "type": "function",
                        "index": 0,
                        "function": {
                            "name": action,
                            "arguments": tool_call_data["arguments"],
                        },
                    }
                ],
            )
        )
        tmsg = Message(role="tool", tool_call_id=tc_id, content=tool_content)
        tmsg._tool_name = action
        tmsg._tool_ctx_compressed = False
        self.conn.dialogue.put(tmsg)

        # 架构减法（B1）：
        # - 写操作（is_write=True）在非中文模式下严禁调 LLM 自由翻译中文回执，统一按严格三态输出确定性本地化文案；
        # - 只读查询（is_write=False）含中文时走 0-tools 轻量翻译，失败走安全兜底。
        active_lang = normalize_lang_code(
            (turn_ctx.session_language if turn_ctx is not None else None)
            or getattr(self.conn, "session_language", None)
            or getattr(self.conn, "client_language", None)
            or "zh"
        )
        final_reply = reply
        if active_lang not in ("zh", "auto"):
            if is_write:
                final_reply = get_translation_fail_reply(
                    self.conn, active_lang, write_state=exec_state
                )
            elif has_unwanted_chinese_for_language(reply or "", active_lang):
                self.conn.logger.bind(tag=self.tag).info(
                    f"[Selection] 非中文模式({active_lang})只读工具含中文返回，走 0-tools 翻译: {reply!r}"
                )
                translated = translate_reply_to_target_language(
                    self.conn, reply, active_lang, self.conn.logger, self.tag
                )
                warm = getattr(self.conn, "_schedule_llm_prefix_warmup", None)
                if callable(warm):
                    warm("post_translate")
                final_reply = validate_translated_reply_for_write_state(
                    self.conn, translated, active_lang, write_state=None
                )
                if final_reply != translated:
                    self.conn.logger.bind(tag=self.tag).warning(
                        f"[Selection] 0-tools 翻译失败或仍有残余中文 (lang={active_lang})，使用安全兜底话术"
                    )

        self.conn.dialogue.put(Message(role="assistant", content=final_reply))
        if self._is_turn_current(turn_ctx):
            self.speak_direct_and_record(
                final_reply, current_sentence_id, record_dialogue=False, turn_ctx=turn_ctx
            )

    def _get_live_recent_candidates(self, now: float) -> List[Dict[str, Any]]:
        with self._get_lock():
            recent = list(getattr(self.conn, "_recent_candidates", None) or [])
            ts = getattr(self.conn, "_recent_candidates_ts", None)
            if recent and isinstance(ts, (int, float)) and ts > 0 and (now - ts) > SELECTION_TTL_SEC:
                self.conn._recent_candidates = []
                self.conn._recent_candidates_ts = 0.0
                return []
            return recent

    def try_handle_selection_turn(
        self,
        query: str,
        current_sentence_id: str,
        turn_ctx: Optional[TurnContext] = None,
        *,
        allow_tools: bool = True,
    ) -> bool:
        """在 depth==0 调用 LLM 之前拦截选单回复或无目标多对象模糊写意图。"""
        if not allow_tools or not query or self._is_closed():
            return False
        now = time.monotonic()
        prompts = self.get_selection_prompts(turn_ctx=turn_ctx)

        sel = None
        with self._get_lock():
            if not self._is_turn_current(turn_ctx):
                return True
            cur = getattr(self.conn, "_pending_selection", None)
            if cur is not None:
                if now - cur.get("created_at", 0) > SELECTION_TTL_SEC:
                    self.conn._pending_selection = None
                else:
                    sel = cur

        if sel is not None:
            opts = sel.get("options") or []
            parsed = parse_selection_reply(query, opts)
            if parsed is not None:
                with self._get_lock():
                    if not self._is_turn_current(turn_ctx):
                        return True
                    if getattr(self.conn, "_pending_selection", None) is not sel:
                        sel = None
                    else:
                        self.conn._pending_selection = None
                if sel is not None:
                    self.dismiss_ui_options(sel.get("id", ""))
                    kind, idx = parsed
                    if kind == "cancel":
                        cancel_reply = guard_direct_text_for_language(
                            self.conn,
                            prompts.cancelled_reply,
                            self.conn.logger,
                            self.tag,
                            turn_ctx=turn_ctx,
                        )
                        self.speak_direct_and_record(
                            cancel_reply,
                            current_sentence_id,
                            turn_ctx=turn_ctx,
                        )
                        return True
                    if kind == "select" and idx is not None:
                        self.execute_pending_selection(
                            sel, idx, current_sentence_id, turn_ctx=turn_ctx
                        )
                        return True
            else:
                # 架构减法不变量：存在活跃选单且未命中严格选择/取消时，
                # 本轮无条件开启 clarification_only=True，严禁任何未授权写工具通过 LLM 派发！
                if turn_ctx is not None:
                    turn_ctx.clarification_only = True
                if is_unrelated_read_question(query, opts):
                    # 明确无关的纯只读问答（如「今天天气怎么样」）：仅当本轮仍有效时关闭旧选单并交回只读 LLM
                    with self._get_lock():
                        if not self._is_turn_current(turn_ctx):
                            return True
                        if getattr(self.conn, "_pending_selection", None) is sel:
                            self.conn._pending_selection = None
                            dismiss_id = sel.get("id", "")
                        else:
                            dismiss_id = None
                    if dismiss_id is not None:
                        self.dismiss_ui_options(dismiss_id)
                    return False
                if is_interrogative_utterance(query):
                    # 选单相关追问（如「第二个多少钱？」「两个？」「2个呢」）：仅当本轮仍有效时进入只读澄清态
                    if not self._is_turn_current(turn_ctx):
                        return True
                    self.conn.logger.bind(tag=self.tag).info(
                        f"[Selection] 保留待选单并以只读澄清态回答追问: {query!r}"
                    )
                    return False
                # 其余一切未通过严格确认的非疑问回复（删除第一个 / 两个 / 选3 / 不要第一个等）：
                # 保留选单并确定性提示，不放行 LLM
                clarify_msg = (
                    "未能确认您的选择，请说出“第几个”或“取消”，或在屏幕上点击确认。"
                    if prompts.cancel_label == "取消"
                    else "Could not confirm your selection. Please say which option number, cancel, or tap on the screen."
                )
                clarify_msg = guard_direct_text_for_language(
                    self.conn, clarify_msg, self.conn.logger, self.tag, turn_ctx=turn_ctx
                )
                self.conn.logger.bind(tag=self.tag).info(
                    f"[Selection] 拒绝非严格选单回复并保留当前选单: {query!r}"
                )
                self.speak_direct_and_record(
                    clarify_msg, current_sentence_id, turn_ctx=turn_ctx
                )
                return True

        recent = self._get_live_recent_candidates(now)
        write_guard = self.conn._get_write_guard()
        if (
            len(recent) >= 2
            and not is_interrogative_utterance(query)
            and write_guard.is_write_intent(query)
            and not has_explicit_target(query)
        ):
            qty = extract_qty_from_utterance(query)
            new_sel = {
                "id": f"sel_{uuid.uuid4().hex[:8]}",
                "action": None,
                "original_query": query,
                "base_args": {"quantity": qty} if qty else {},
                "options": list(recent[:MAX_SELECTION_OPTIONS]),
                "created_at": now,
            }
            with self._get_lock():
                if self._is_closed():
                    return True
                is_current = getattr(self.conn, "_is_turn_current", None)
                if turn_ctx is not None and callable(is_current) and not is_current(turn_ctx):
                    return True
                self.conn._pending_selection = new_sel
            self.push_ui_options(new_sel)
            prompt_text = format_selection_prompt(
                new_sel,
                has_screen_ui=self.has_ui_selector(),
                prompts=prompts,
            )
            prompt_text = guard_direct_text_for_language(
                self.conn, prompt_text, self.conn.logger, self.tag, turn_ctx=turn_ctx
            )
            self.conn.logger.bind(tag=self.tag).info(
                f"[Selection] 检测到多对象模糊写意图，发起编号选择: "
                f"{[o['label'] for o in new_sel['options']]}"
            )
            self.speak_direct_and_record(
                prompt_text, current_sentence_id, turn_ctx=turn_ctx
            )
            return True
        return False

    def capture_selection_from_tool_results(
        self,
        tool_results,
        current_sentence_id: str,
        turn_ctx: Optional[TurnContext] = None,
    ) -> bool:
        """从工具返回捕获最近候选列表与通用 MCP 澄清契约。

        安全约束：
        - 校验连接未关闭且 ``turn_ctx`` 仍为当前活跃代次，防止慢工具覆盖新选单；
        - 若同批次包含其它已成功/未知写结果或多个 ``ask``，不截断主流程（由调用方完整记账）。
        """
        if self._is_closed():
            return False
        is_current = getattr(self.conn, "_is_turn_current", None)
        if turn_ctx is not None and callable(is_current) and not is_current(turn_ctx):
            return False

        queried_items = []
        seen_keys = set()
        ask_specs = []
        had_ok_query_result = False
        wg = self.conn._get_write_guard()
        allow_ask_capture = not (
            turn_ctx is not None
            and (turn_ctx.write_tool_unknown or turn_ctx.has_partial_write_outcome)
        )

        for result, tool_call_data in tool_results:
            tname = tool_call_data.get("name", "")
            raw = (getattr(result, "result", None) if result is not None else None)
            if raw is None:
                raw = ""
            try:
                targs = json.loads(tool_call_data.get("arguments") or "{}")
                if not isinstance(targs, dict):
                    targs = {}
            except Exception:
                targs = {}

            try:
                ask_spec, recent = extract_candidates_from_tool_result(tname, targs, raw)
            except Exception as exc:
                self.conn.logger.bind(tag=self.tag).warning(
                    f"[Selection] 解析工具 {tname} 候选列表异常（已隔离）: {exc}"
                )
                ask_spec, recent = None, []

            if ask_spec is not None and allow_ask_capture:
                is_write = wg.is_write_tool(
                    tname, annotations=self._get_tool_annotations(tname)
                )
                if (
                    not is_write
                    or wg.classify_tool_result_state(raw, is_write=True)
                    == STATE_CONFIRMED_NOT_EXECUTED
                ):
                    if (
                        not (
                            isinstance(ask_spec.get("select_param"), str)
                            and ask_spec["select_param"].strip()
                        )
                        and not ask_spec.get("awaiting_confirm")
                    ):
                        props, required, root_schema = self._get_tool_schema_info(tname)
                        inferred_param = infer_select_param(
                            targs,
                            ask_spec.get("options") or [],
                            props,
                            required,
                            root_schema=root_schema,
                        )
                        if inferred_param:
                            ask_spec["select_param"] = inferred_param
                            self.conn.logger.bind(tag=self.tag).info(
                                f"[Selection] 依据工具 schema/入参自动推导 select_param: {tname}.{inferred_param}"
                            )
                    ask_spec["id"] = f"sel_{uuid.uuid4().hex[:8]}"
                    ask_spec["created_at"] = time.monotonic()
                    ask_specs.append(ask_spec)

            # 统一支持原生 dict 与 JSON 字符串检查空查询结果，及时清空陈旧候选
            d_check = None
            if isinstance(raw, dict):
                d_check = raw
            elif isinstance(raw, str) and raw.strip():
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        d_check = obj
                except Exception:
                    d_check = None
            if isinstance(d_check, dict) and d_check.get("ok") is True and "data" in d_check:
                had_ok_query_result = True

            for item in recent:
                key = candidate_dedup_key(item)
                if key and key not in seen_keys:
                    seen_keys.add(key)
                    queried_items.append(item)

        now = time.monotonic()
        with self._get_lock():
            if self._is_closed():
                return True
            if turn_ctx is not None and callable(is_current) and not is_current(turn_ctx):
                return True
            if queried_items:
                self.conn._recent_candidates = queried_items[:MAX_SELECTION_OPTIONS]
                self.conn._recent_candidates_ts = now
            elif had_ok_query_result and not ask_specs:
                self.conn._recent_candidates = []
                self.conn._recent_candidates_ts = 0.0

        # 若有且仅有 1 个 ask 且同批次不存在其它工具（无兄弟写结果需要记账），直弹选单
        if len(ask_specs) == 1 and len(tool_results) == 1:
            ask_sel = ask_specs[0]
            with self._get_lock():
                if self._is_closed():
                    return True
                if turn_ctx is not None and callable(is_current) and not is_current(turn_ctx):
                    return True
                self.conn._pending_selection = ask_sel
            self.push_ui_options(ask_sel)
            prompts = self.get_selection_prompts(turn_ctx=turn_ctx)
            prompt_text = format_selection_prompt(
                ask_sel,
                has_screen_ui=self.has_ui_selector(),
                prompts=prompts,
            )
            prompt_text = guard_direct_text_for_language(
                self.conn, prompt_text, self.conn.logger, self.tag, turn_ctx=turn_ctx
            )
            self.conn.logger.bind(tag=self.tag).info(
                f"[Selection] 工具返回候选，直接发起编号选择: "
                f"{[o['label'] for o in ask_sel['options']]}"
            )
            self.speak_direct_and_record(
                prompt_text, current_sentence_id, turn_ctx=turn_ctx
            )
            return True
        return False
