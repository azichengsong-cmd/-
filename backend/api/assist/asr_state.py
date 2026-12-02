"""ASR merge and question-group state machine for interview assist."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from services.stt import (
    build_asr_question_group_text,
    classify_asr_question_candidate,
    is_asr_question_constraint_tail,
    is_viable_asr_question_group,
    join_transcription_fragments,
    transcription_for_publish,
)
from api.assist.scheduler import TaskPayload


@dataclass
class PendingASRGroup:
    source: str
    utterances: list[str] = field(default_factory=list)
    first_mono: float = 0.0
    last_mono: float = 0.0
    has_promote: bool = False


class AssistAsrStateMachine:
    def __init__(
        self,
        *,
        broadcast: Callable[[dict], None],
        submit_answer_task: Callable[[TaskPayload], bool],
        begin_asr_turn: Callable[[], int],
        record_asr_turn: Callable[[float], None],
        is_high_churn_submission: Callable[[Any, float], bool],
        logger,
        append_late_constraint_tail: Callable[[str, str, float], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.broadcast = broadcast
        self.submit_answer_task = submit_answer_task
        self.begin_asr_turn = begin_asr_turn
        self.record_asr_turn = record_asr_turn
        self.is_high_churn_submission = is_high_churn_submission
        self.append_late_constraint_tail = append_late_constraint_tail or (lambda _text, _source, _now: False)
        self.logger = logger
        self.clock = clock
        self.merge_parts: list[str] = []
        self.merge_mono_first: Optional[float] = None
        self.merge_mono_last: Optional[float] = None
        self.pending_group: Optional[PendingASRGroup] = None
        # 上一题文本：长问题被 VAD 切成多段时，后续片段可续接成同一题
        self.last_question_text: str = ""
        self.last_question_utts: list[str] = []
        self.last_question_mono: float = 0.0
        self.last_question_source: str = ""

    def reset_merge_buffer(self):
        self.merge_parts = []
        self.merge_mono_first = None
        self.merge_mono_last = None

    def reset_pending_group(self):
        self.pending_group = None
        self.last_question_text = ""
        self.last_question_utts = []
        self.last_question_mono = 0.0

    def flush_question_group_now(self, cfg, session) -> None:
        group = self.pending_group
        if group is None:
            return
        self.pending_group = None
        if not is_viable_asr_question_group(
            group.utterances,
            getattr(cfg, "transcription_min_sig_chars", 2),
        ):
            return
        question_text = build_asr_question_group_text(group.utterances)
        if not question_text:
            return
        now_mono = self.clock()
        utterances = list(group.utterances)
        # 长问题续接：面试官一句话被 VAD 切成多段时，把后续短片段拼回上一题，
        # 避免最后只回答没有信息量的尾段。
        if (
            self.last_question_text
            and (now_mono - self.last_question_mono) <= _ASR_FOLLOWUP_JOIN_GAP
            and _should_join_previous_question(question_text)
        ):
            question_text = self.last_question_text + question_text
            utterances = self.last_question_utts + utterances
        self.last_question_text = question_text
        self.last_question_utts = utterances
        self.last_question_mono = now_mono
        self.last_question_source = group.source
        high_churn_short = self.is_high_churn_submission(cfg, now_mono)
        turn_id = self.begin_asr_turn()
        self.record_asr_turn(now_mono)
        self.logger.info(
            "ASR_QUESTION turn=%d utterances=%d churn=%s text=%r",
            turn_id, len(group.utterances), high_churn_short,
            question_text[:150],
        )
        self.submit_answer_task(
            (
                question_text,
                None,
                False,
                group.source,
                {
                    "origin": "asr",
                    "asr_turn_id": turn_id,
                    "utterances": list(utterances),
                    "high_churn_short_answer": high_churn_short,
                    "dispatch_after_mono": now_mono + _asr_late_constraint_grace_sec(cfg),
                    "asr_tail_grace_until_mono": now_mono + _asr_late_constraint_grace_sec(cfg),
                },
            )
        )

    def try_flush_question_group(self, cfg, session, now_mono: float, force: bool = False) -> None:
        group = self.pending_group
        if group is None:
            return
        confirm = _asr_confirm_window_sec(cfg)
        fast_confirm = _asr_fast_confirm_sec(cfg)
        max_wait = _asr_group_max_wait_sec(cfg)
        single = len(group.utterances) == 1
        if group.has_promote and single:
            max_wait = max(max_wait, fast_confirm + confirm)
        elif group.has_promote:
            # 多段问句：放宽强制等待，让后续片段有机会合并进来
            max_wait = max(max_wait, _ASR_MULTI_FOLLOWUP_WAIT + _ASR_FOLLOWUP_JOIN_GAP)
        elif single:
            # 单条陈述往往是长问题被切开的半句，挂起等后续片段再合并
            max_wait = max(max_wait, _ASR_STATEMENT_HOLD_SEC)
        since_last = now_mono - group.last_mono
        age = now_mono - group.first_mono
        if force or age >= max_wait:
            self.flush_question_group_now(cfg, session)
        elif group.has_promote and single and since_last >= fast_confirm:
            self.flush_question_group_now(cfg, session)
        elif group.has_promote and not single and since_last >= max(confirm, _ASR_MULTI_FOLLOWUP_WAIT):
            self.flush_question_group_now(cfg, session)
        elif not group.has_promote and single and since_last >= _ASR_STATEMENT_HOLD_SEC:
            self.flush_question_group_now(cfg, session)
        elif not group.has_promote and not single and since_last >= confirm * 2:
            self.flush_question_group_now(cfg, session)

    def handle_auto_detect_asr_text(self, cfg, session, pub: str, source: str, now_mono: float) -> None:
        kind, cleaned = classify_asr_question_candidate(
            pub,
            getattr(cfg, "transcription_min_sig_chars", 2),
        )
        if not cleaned:
            return
        if (
            self.pending_group is None
            and kind == "candidate"
            and is_asr_question_constraint_tail(cleaned)
            and self.append_late_constraint_tail(cleaned, source, now_mono)
        ):
            return
        if (
            self.pending_group is not None
            and kind == "candidate"
            and is_asr_question_constraint_tail(cleaned)
        ):
            self.pending_group.utterances.append(cleaned)
            self.pending_group.last_mono = now_mono
            self.pending_group.source = source
            return
        if (
            self.pending_group is not None
            and self.pending_group.has_promote
            and _is_new_question_fragment(cleaned)
        ):
            # 以“讲一讲/说一下/介绍一下”开头的是明确的新问题，先把上一题结掉，
            # 避免把两个主题拼在一起导致答错主题。
            self.flush_question_group_now(cfg, session)
            self.last_question_text = ""
            self.last_question_utts = []
        self.try_flush_question_group(cfg, session, now_mono, False)
        if kind == "ignore" and self.pending_group is None:
            return
        if self.pending_group is None:
            self.pending_group = PendingASRGroup(
                source=source,
                utterances=[cleaned],
                first_mono=now_mono,
                last_mono=now_mono,
                has_promote=(kind == "promote"),
            )
        else:
            self.pending_group.utterances.append(cleaned)
            self.pending_group.last_mono = now_mono
            self.pending_group.source = source
            self.pending_group.has_promote = self.pending_group.has_promote or kind == "promote"

    def flush_merge_buffer_now(self, cfg, session) -> None:
        if not self.merge_parts:
            return
        parts = list(self.merge_parts)
        self.merge_parts.clear()
        self.merge_mono_first = None
        self.merge_mono_last = None
        merged_raw = join_transcription_fragments(parts)
        min_sig = getattr(cfg, "transcription_min_sig_chars", 2)
        pub = transcription_for_publish(merged_raw, min_sig)
        if not pub:
            return
        session.add_transcription(pub)
        self.broadcast({"type": "transcription", "text": pub})
        if cfg.auto_detect:
            source = (
                "conversation_loopback"
                if session.capture_is_loopback
                else "conversation_mic"
            )
            self.handle_auto_detect_asr_text(cfg, session, pub, source, self.clock())

    def try_flush_merge_buffer(self, cfg, session, now_mono: float, force: bool = False) -> None:
        if not self.merge_parts:
            return
        gap = float(getattr(cfg, "assist_transcription_merge_gap_sec", 2.0) or 0.0)
        max_wait = float(getattr(cfg, "assist_transcription_merge_max_sec", 12.0) or 12.0)
        if max_wait < 1.0:
            max_wait = 12.0
        if force:
            self.flush_merge_buffer_now(cfg, session)
            return
        if gap <= 0:
            return
        if self.merge_mono_last is None:
            return
        since_last = now_mono - self.merge_mono_last
        burst_age = (now_mono - self.merge_mono_first) if self.merge_mono_first is not None else 0.0
        if since_last >= gap or burst_age >= max_wait:
            self.flush_merge_buffer_now(cfg, session)

    def append_transcription_fragment(
        self,
        cfg,
        session,
        pub: str,
        now_mono: float,
        force_flush_tail: bool = False,
    ) -> None:
        gap = float(getattr(cfg, "assist_transcription_merge_gap_sec", 2.0) or 0.0)
        if gap <= 0:
            session.add_transcription(pub)
            self.broadcast({"type": "transcription", "text": pub})
            if cfg.auto_detect:
                source = (
                    "conversation_loopback"
                    if session.capture_is_loopback
                    else "conversation_mic"
                )
                self.handle_auto_detect_asr_text(cfg, session, pub, source, now_mono)
            return
        if not self.merge_parts:
            self.merge_mono_first = now_mono
        self.merge_parts.append(pub)
        self.merge_mono_last = now_mono
        if force_flush_tail:
            self.flush_merge_buffer_now(cfg, session)
        else:
            self.try_flush_merge_buffer(cfg, session, now_mono, False)


_ASR_FOLLOWUP_JOIN_GAP = 2.5   # 上一题提交后，多快到达的片段视为同一长问句的续接
_ASR_MULTI_FOLLOWUP_WAIT = 0.6  # 多片段问句在最后一段后额外等待，等后续片段进来再作答
_ASR_STATEMENT_HOLD_SEC = 2.5   # 单条陈述片段最长挂起时间，等长问题的后续片段


def _is_continuation_fragment(text: str) -> bool:
    """后续片段是否像上一句的延续（连接词/口头语开头）。"""
    return bool(_ASR_CONTINUATION_PREFIX.match((text or "").strip()))


def _is_new_question_fragment(text: str) -> bool:
    """片段是否以“讲一讲/说一下/介绍一下”等明确的提问引导词开头。"""
    return bool(_ASR_NEW_QUESTION_PREFIX.match((text or "").strip()))


def _should_join_previous_question(text: str) -> bool:
    """判断当前片段是否应续接到上一题。

    连接词开头、或长度很短的片段（多为长句中的半句）视为续接；
    明确的新提问引导词不续接，按新题处理。
    """
    body = (text or "").strip()
    if not body:
        return False
    if _is_new_question_fragment(body):
        return False
    if _is_continuation_fragment(body):
        return True
    return len(body) <= 20


_ASR_CONTINUATION_PREFIX = re.compile(
    r"^(?:并且|而且|还有|然后|另外|同时|接着|以及|就是|呃|额|这个|那个)"
)

_ASR_NEW_QUESTION_PREFIX = re.compile(
    r"^(?:讲一讲|讲一下|讲讲|说一下|说说|聊一聊|聊一下|聊聊|介绍一下|解释一下|"
    r"问一下|问你|再问|那我问|再说说|谈一谈|谈一下)"
)


def _asr_confirm_window_sec(cfg) -> float:
    confirm = float(getattr(cfg, "assist_asr_confirm_window_sec", 0.45) or 0.0)
    return max(0.0, min(5.0, confirm))


def _asr_group_max_wait_sec(cfg) -> float:
    max_wait = float(getattr(cfg, "assist_asr_group_max_wait_sec", 1.2) or 0.0)
    return max(0.2, min(8.0, max_wait))


def _asr_fast_confirm_sec(cfg) -> float:
    fast = float(getattr(cfg, "assist_asr_fast_confirm_sec", 1.15) or 0.0)
    return max(0.1, min(2.0, fast))


def _asr_late_constraint_grace_sec(cfg) -> float:
    grace = float(getattr(cfg, "assist_asr_late_constraint_grace_sec", 1.2) or 0.0)
    return max(0.0, min(3.0, grace))


def asr_interrupt_running(cfg) -> bool:
    return bool(getattr(cfg, "assist_asr_interrupt_running", True))
