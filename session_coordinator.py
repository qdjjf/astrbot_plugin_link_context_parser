from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger


@dataclass
class _SessionState:
    active_parses: int = 0
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    paused_debounce: bool = False

    def __post_init__(self) -> None:
        self.done_event.set()


class DebounceSessionCoordinator:
    """同会话解析锁与消息防抖动协同器。

    核心职责：
    1. 某条消息包含需要解析的链接/卡片并开始解析时，立刻把同会话标记为“解析中”：
       - 若消息防抖动插件（astrbot_plugin_continuous_message）已为该会话开启了活跃会话
         （例如用户在发链接之前先发了文字/图片），立即取消它当前的短倒计时并挂起至安全超时，
         防止防抖动在链接解析完之前提前结算把前文单独送给 LLM。
    2. 在解析完成之前，同一会话到达的其他普通消息/图片/视频消息都会在 priority=80 处等待
       done_event，确保链接解析完成后，按到达顺序依次进入 priority=50 的消息防抖动，
       不会出现“后发的消息先触发请求”或“前发的消息被提前结算”。
    3. 解析完成后（无论成功、失败或超时），恢复消息防抖动会话的正常倒计时，
       让本条已注入解析内容的消息和前后消息一起合并后由消息防抖动统一触发 LLM。
    """

    def __init__(self, context: Any, max_hold_seconds: float = 180.0):
        self.context = context
        self.max_hold_seconds = max(30.0, float(max_hold_seconds or 180.0))
        self._states: dict[str, _SessionState] = {}

    def _get_state(self, uid: str) -> _SessionState:
        state = self._states.get(uid)
        if state is None:
            state = _SessionState()
            self._states[uid] = state
        return state

    def _get_continuous_plugin(self) -> Any | None:
        try:
            star_meta = self.context.get_registered_star(
                "astrbot_plugin_continuous_message"
            )
            if star_meta and getattr(star_meta, "star_cls", None) is not None:
                return star_meta.star_cls
        except Exception as exc:
            logger.debug(f"[链接前置解析] 获取消息防抖动实例失败: {exc}")
        return None

    def _pause_debounce_session(self, uid: str, state: _SessionState) -> None:
        """若该会话在消息防抖动中已有未结算缓存（链接之前已发过消息），暂停其倒计时。"""
        cm = self._get_continuous_plugin()
        if cm is None:
            return
        sessions = getattr(cm, "sessions", None)
        if not isinstance(sessions, dict):
            return
        session = sessions.get(uid)
        if not isinstance(session, dict):
            return

        # 若已经结算中（flush_event 已 set），不再干扰
        flush_ev = session.get("flush_event")
        if flush_ev is not None and flush_ev.is_set():
            return

        timer_task = session.get("timer_task")
        if timer_task is not None and not timer_task.done():
            timer_task.cancel()

        # 挂一个较长的兜底超时保护计时器，防止极端情况下防抖会话永远不结算
        timer_coro = getattr(cm, "_timer_coroutine", None)
        if callable(timer_coro):
            session["timer_task"] = asyncio.create_task(
                timer_coro(uid, self.max_hold_seconds)
            )

        # 同时往后拨动 started_at，防止自适应防抖的 adaptive_max_total_wait
        # 把解析耗时算成用户打字等待而导致链接入队时立刻被强行截断
        session["_link_parse_paused_at"] = asyncio.get_running_loop().time()
        session["_link_parse_holding"] = True
        state.paused_debounce = True
        logger.info(
            f"[链接前置解析] 检测到同会话已有防抖缓存，已暂停防抖结算直至链接解析完成 - 会话: {uid}"
        )

    def _resume_debounce_session(self, uid: str, state: _SessionState) -> None:
        """解析结束后，若曾暂停防抖会话，补回解析耗时并恢复倒计时。"""
        if not state.paused_debounce:
            return
        state.paused_debounce = False

        cm = self._get_continuous_plugin()
        if cm is None:
            return
        sessions = getattr(cm, "sessions", None)
        if not isinstance(sessions, dict):
            return
        session = sessions.get(uid)
        if not isinstance(session, dict):
            return

        now = asyncio.get_running_loop().time()
        paused_at = session.pop("_link_parse_paused_at", None)
        session.pop("_link_parse_holding", None)

        # 把解析消耗的时间从 started_at 里补偿回来，确保总等待上限不会因解析耗时提前耗尽
        if paused_at is not None and isinstance(session.get("started_at"), (int, float)):
            delta = max(0.0, now - float(paused_at))
            session["started_at"] = float(session["started_at"]) + delta

        # 若此刻消息防抖动仍未结算，把超时保护计时器替换回正常等待时长，
        # 紧接着当前刚解析完的消息落入 priority=50 时还会再次刷新倒计时。
        flush_ev = session.get("flush_event")
        if flush_ev is not None and not flush_ev.is_set():
            timer_task = session.get("timer_task")
            if timer_task is not None and not timer_task.done():
                timer_task.cancel()
            timer_coro = getattr(cm, "_timer_coroutine", None)
            if callable(timer_coro):
                wait_sec = float(
                    getattr(cm, "debounce_time", 2.0) or 2.0
                )
                session["timer_task"] = asyncio.create_task(timer_coro(uid, wait_sec))
        logger.debug(f"[链接前置解析] 已恢复防抖会话计时 - 会话: {uid}")

    def is_parsing(self, uid: str) -> bool:
        state = self._states.get(uid)
        return bool(state and state.active_parses > 0)

    async def wait_if_parsing(self, uid: str) -> None:
        """当同会话有链接正在解析时，挂起后续到达的任意消息，避免其提前进入防抖或触发请求。"""
        state = self._states.get(uid)
        if state is None or state.active_parses <= 0:
            return
        logger.info(
            f"[链接前置解析] 同会话正在解析链接，暂缓后续消息进入防抖队列 - 会话: {uid}"
        )
        try:
            await asyncio.wait_for(
                state.done_event.wait(), timeout=self.max_hold_seconds
            )
        except TimeoutError:
            logger.warning(
                f"[链接前置解析] 等待同会话解析锁超时（{self.max_hold_seconds}s），放行后续消息 - 会话: {uid}"
            )

    def begin_parse(self, uid: str) -> None:
        state = self._get_state(uid)
        state.active_parses += 1
        state.done_event.clear()
        self._pause_debounce_session(uid, state)

    def end_parse(self, uid: str) -> None:
        state = self._states.get(uid)
        if state is None:
            return
        state.active_parses = max(0, state.active_parses - 1)
        if state.active_parses == 0:
            self._resume_debounce_session(uid, state)
            state.done_event.set()
            # 清理空闲状态对象，避免长期运行字典无限增长
            self._states.pop(uid, None)
