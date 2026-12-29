"""只核对带有领取前状态、游戏日和本机账号摘要的免费奖励。"""
from collections import deque
from datetime import datetime, timezone
import re

from src.daily_flow.actions import check_task_runtime
from src.daily_flow.checkpoint_identity import account_mark, local_cycle
from src.daily_flow.journal import ActionJournal, archive_checked_record, blocks_all_inputs
from src.daily_flow.mode_prompt import dialog_buttons
from src.daily_flow.ocr import uid
from src.daily_flow.reconnect import waiting
from src.daily_flow.window_retry import INTERRUPTIONS
from src.resolution import normalize_frame

NUMBER = r'(0|[1-9]\d{0,11})'
PAIR = NUMBER + '/' + NUMBER
# 记录格式供玩法和待核验提示共用。成就还要有上次确认奖励弹窗的记录。
CLAIMS = {
    ('estate', '当前可领取'): (f'地产阶段 {NUMBER}，收益 {PAIR}，每分钟 {PAIR}，余额 {PAIR}', False),
    ('mail', 'mail_all'): ('邮件领取全部', False),
    ('reputation', 'rep_claim'): (r'履迹 (?P<level>[1-9]\d{0,2}) 级，领取 (?P<selected>[1-9]\d{0,2}) 级', False),
    ('achievement', 'achievement_claim'): (r'成就总览全部领取，按钮 (?P<x>[1-9]\d{0,3})/(?P<y>[1-9]\d{0,3})', True),
    ('detective', 'pass_track_claim'): (
        r'(?P<tab>行录) (?P<level>[1-9]\d{0,2}) 级，经验 (?P<xp>0|[1-9]\d{0,2})，本周 (?P<weekly>0|[1-9]\d{0,4})', False),
    ('detective', 'pass_tasks_claim'): (
        r'(?P<tab>当日纪事)，一键收取可用，本周经验 (?P<weekly>未读清|0|[1-9]\d{0,4})', False),
}


class ReviewTask:
    """直接向框架取帧，避免取帧时顺手关闭弹窗。"""

    def __init__(self, task, journal, match):
        self.task, self.journal = task, journal
        self.records = journal.orchestration_locks()
        self.frames = deque(maxlen=2)
        self.match, self.reason = match, None

    def __getattr__(self, name):
        return getattr(self.task, name)

    def unchanged(self):
        return self.journal.orchestration_locks() == self.records

    def next_frame(self):
        if INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked:
            raise RuntimeError(INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked)
        if not self.unchanged():
            raise RuntimeError('待核验记录与本次回执不匹配，保留原记录。')
        return self.keep(self.executor.next_frame())

    def keep(self, frame):
        """留作核对的画面，最后要有同一笔的两张。"""
        if getattr(self.executor, '_last_frame_time', None) is None:
            raise RuntimeError('画面缺少有效捕获时间，停止读取。')
        if frame is not None and dialog_buttons(frame):
            raise RuntimeError('目标被遮挡，停止点击')
        if waiting():  # 重连恢复后的第一帧不能和断线前的页面配成一对。
            self.frames.clear()
        self.frames.append(frame)
        return frame

    def restart_evidence(self, frame=None):
        """取帧停顿后，之前的画面和拒收的那张都不再作证，从收下的新画面重新留。"""
        self.frames.clear()
        if frame is not None:
            self.keep(frame)

    def verify(self, reason):
        # 玩法已确认这两帧，退出前就读账号，避免后续截图复用缓存。
        if reason and len(self.frames) == 2:
            if all(account(self.task, self.journal, normalize_frame(f)) == self.match['account'] for f in self.frames):
                self.reason = reason

    def settle(self, lease, gateway, record, add_note):
        check_task_runtime(self.task)
        if INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked:
            raise RuntimeError(INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked)
        day = self.match['day']
        if not self.reason or not same_day(record, day):
            add_note(f'{record.title}的账号、游戏日或领取结果没有核对上。')
            return False
        if gateway.expired() or self.journal.has_pending() or not self.unchanged():
            return False
        archive_checked_record(record, journal=self.journal, lease=lease,
                               basis=f'同一账号，游戏日 {day}，连续两张新画面确认{self.reason}',
                               note='本次核对不计入领取次数。本轮重新读画面再决定是否领取。')
        add_note(f'上次的记录已归档，{self.reason}。')
        return True


def account(task, journal, frame, *, create=False):
    try:
        return account_mark(journal, uid(frame, task), create=create)
    except Exception as error:
        if (type(error).__name__ in ('FinishedException', 'TaskDisabledException')
                or INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked):
            raise
        return None


def describe(task, journal, frame, before):
    mark = account(task, journal, frame, create=True)
    day = local_cycle(datetime.now(timezone.utc))
    return f'{before}，游戏日 {day or "未确认"}，账号 {mark or "未读到"}'


def same_day(record, day):
    now = datetime.now(timezone.utc)
    created = datetime.fromisoformat(record.created_at)
    return created <= now and local_cycle(created) == local_cycle(now) == day


def previous(journal, record, target=None):
    if blocks_all_inputs(record):
        return None
    scope = (journal or ActionJournal()).for_module(record.kind)
    key, effect, overlay = scope.pending_claim(record)
    if (record.kind, key) not in CLAIMS or target is not None and key != target:
        return None
    pattern, required = CLAIMS[record.kind, key]
    if required and not overlay:
        return None
    match = re.fullmatch(pattern + r'，游戏日 (?P<day>cn:\d{4}-\d{2}-\d{2})，账号 (?P<account>[0-9a-f]{24})',
                         effect, re.ASCII)
    if match and same_day(record, match['day']):
        return match
