"""城中漫游和足迹领奖入口。"""
from collections import deque
from datetime import datetime, timezone
import re

from src.daily_flow.checkpoint_identity import account_mark, local_cycle
from src.daily_flow.journal import archive_checked_record
from src.daily_flow.mode_prompt import dialog_buttons
from src.daily_flow.ocr import uid
from src.daily_flow.window_retry import INTERRUPTIONS, WindowTemporarilyBlocked
from src.daily_flow.modules.reward_types import (
    ESC, HOME, MENU, OVERLAY, ROAM, UNKNOWN, TODO_TRAINING, FlowError, Snapshot, Target,
)
from src.daily_flow.modules.roam_reader import (
    DONE, READY, TIERS, TODO, Word, _list_tasks, words_from_boxes, _red, page, roam_paging,
    _claims, _rows_all_read, _footprint_total, read_roam, _full_receipt, ARRIVED, SWEPT, REASONS,
    _tiers_legal, _more_below, receipt_evidence, SETTLED_SECONDS, Arrival, JITTER_PX, receipt_same,
    recheck_reason, ReceiptWatch,
)
from src.daily_flow.modules.reward_cycle import RewardModule

UNREAD, UNREAD_TRAINING = 'roam_unread', 'roam_unread_training'  # 只确认了标题


def _account(journal, frame, task, *, create=False):
    """画面上的账号摘要。识别引擎出错按没读到处理。停止任务、退出助手、F10 和接管照常抛出。"""
    try:
        from ok.task.exceptions import FinishedException, TaskDisabledException
        stops = FinishedException, TaskDisabledException
    except ImportError:
        stops = ()
    try:
        return account_mark(journal, uid(frame, task), create=create)
    except stops:
        raise
    except Exception:
        if INTERRUPTIONS.hard_stop:  # F10 和接管只是普通的 RuntimeError，靠这个标记认
            raise
        return None


class RoamModule(RewardModule):
    module_id, title, config_key, order = 'roam', '城中漫游/足迹', '城中漫游/足迹', 40
    mode, page = 'roam', ROAM
    resume_pages = frozenset({ROAM, TODO_TRAINING})

    @staticmethod
    def verified(before, after):
        # 足迹增量等于已消失行合计、目标行已消失、礼盒档位合法；足迹已满时走列表变化分支。
        # 连同看不到的行一起领取的，还要看足迹是否停稳，见 Arrival。
        return receipt_evidence(before, after)[0] == ARRIVED

    def claim_effect(self, before, key, task, journal, frame):
        """礼盒写明档位、领取前的足迹、游戏日和账号摘要。账号读不到照样领，只是没看清结果时要人工核对。"""
        if key != 'footprint_claim' or frame is None:
            return super().claim_effect(before, key, task, journal, frame)
        total, _, gifts, done = before.payload[:4]
        account = _account(journal, frame, task, create=True)
        return (f'足迹礼盒 {gifts[0]} 档，足迹 {total}，已领 {"/".join(map(str, done)) or "无"}，'
                f'游戏日 {local_cycle(datetime.now(timezone.utc)) or "未确认"}，账号 {account or "未读到"}')

    def check_pending(self, task, lease, gateway, record, add_note):
        """只核对开跑前留下的一笔礼盒领取：重新打开漫游页，看同一天、同一账号的这一档是已领还是仍可领。"""
        def keep(reason):
            add_note(f'足迹旧记录没有自动核对：{reason}。记录保留，请人工核对。')
            return False

        journal = gateway.journal
        match = EFFECT.fullmatch(journal.for_module(self.module_id).pending_effect(record))
        if not match:
            return keep('记录里没有可核对的礼盒档位、游戏日或账号')
        tier, total = int(match['tier']), int(match['total'])
        done = {int(level) for level in match['done'].split('/')} if match['done'] != '无' else set()
        if not {tier, *done} <= {level for level in TIERS if level <= total} or tier in done:
            return keep('记录里的档位和足迹对不上')

        def same_day():
            now = datetime.now(timezone.utc)
            created = datetime.fromisoformat(record.created_at)
            return created <= now and local_cycle(created) == local_cycle(now) == match['day']
        if not same_day():
            return keep('不是同一个游戏日，或正处在 04:00 至 05:00')

        review = RoamReview(self.profile)
        result = review.run(task, lease, gateway)
        reason = result.note
        # 只看事实：有没有按过键、有没有还没生效的键、之后有没有在新画面上确认大世界。
        if INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked or not review.confirmed:
            if not self._go_home(task, lease, gateway, review):
                keep(f'核对中途停止，没有确认回到大世界（{reason}）')
                raise RuntimeError('核对足迹旧记录时停止')  # 总调度据此不再继续后面的项目
            return keep(f'没有读清漫游页，{"已退回大世界" if review.touched else "没有按键"}（{reason}）')
        if review.seen is None:
            return keep(f'没有读清漫游页（{reason}）')
        now_total, _, _, now_done = review.seen
        if any(_account(journal, frame, task) != match['account'] for frame in review.frames):
            return keep('账号不同或没读清')
        if not same_day():
            return keep('核对时换了游戏日')
        if now_total < total or not done <= set(now_done):
            return keep('页面上的足迹或档位和记录对不上')
        claimed = tier in now_done
        archive_checked_record(
            record, journal=journal, lease=lease,
            basis=f'同一账号，游戏日 {match["day"]}，重新打开漫游页，连续两张新画面显示 {tier} 档'
                  + ('已领取' if claimed else '仍可领取'),
            note='已核对这一档的状态，不区分是助手还是玩家领的，不计入本轮已核验次数。' if claimed else
                 '现在仍可领取，按上次没有领到处理。本轮重新读取页面后，按正常流程决定是否领取。')
        add_note(f'足迹 {tier} 档的旧记录已核对：' + ('已领取。' if claimed else '现在仍可领取，按上次没有领到处理。'))
        return True

    def _go_home(self, task, lease, gateway, review):
        """核对没做成时只退出、不再读数。F10、接管、窗口没恢复或认不出页面时返回 False。"""
        if INTERRUPTIONS.blocked and not INTERRUPTIONS.hard_stop:
            wait = getattr(task, 'wait_window_ready', None)
            if not callable(wait) or not wait(lease, gateway):
                return False
            if not INTERRUPTIONS.hard_stop:
                INTERRUPTIONS.clear()
        if INTERRUPTIONS.hard_stop:
            return False
        if not review.touched:
            return True  # 什么都没按过，页面还是开跑时那一页
        leave = RoamLeave(self.profile, review.waiting)
        leave.run(task, lease, gateway)
        return leave.confirmed


EFFECT = re.compile(r'足迹礼盒 (?P<tier>\d{2,3}) 档，足迹 (?P<total>\d{2,3})，已领 (?P<done>无|\d{2,3}(?:/\d{2,3})*)，'
                    r'游戏日 (?P<day>cn:\d{4}-\d{2}-\d{2})，账号 (?P<account>[0-9a-f]{24})', re.ASCII)


def _effect(source, key):
    """从 source 页按下 key 后应当看到的页面。"""
    if key == 'roam_entry':
        return {ROAM, TODO_TRAINING, UNREAD, UNREAD_TRAINING}
    if key == 'roam_tab':
        return {ROAM, UNREAD}
    return {HOME: {MENU}, MENU: {HOME}}.get(source, {MENU, HOME})


class _Tracked:
    """按下前记住这一次按键，连续两张新画面看到它的效果才划掉。"""

    def __init__(self, driver, run):
        self.driver, self.run = driver, run

    def send(self, action, boxes):
        if self.run.waiting:  # 出错后的收尾也走这里
            raise FlowError('上一次按键还没看到效果，不再按键')
        before = self.run.touched
        self.run.touched, self.run.waiting = True, (self.run.last, action)
        try:
            return self.driver.send(action, boxes)
        except WindowTemporarilyBlocked:
            # 驱动只在按下前的窗口核对里抛这一种，这一下确定没按。其余错误分不清，仍等它的效果。
            self.run.touched, self.run.waiting = before, None
            raise


class _Watched:
    """原样转交任务。取帧时可能自动点「模式切换」弹窗，中途出错就分不清点没点到，按按过键处理。"""

    def __init__(self, task, run):
        self._task, self._run = task, run

    def __getattr__(self, name):
        return getattr(self._task, name)

    def next_frame(self):
        try:
            return self._task.next_frame()
        except Exception:
            self._run.touched = True
            raise


class _RoamExit(RoamModule):
    """核对和退出共用。按键迟迟没有效果时不再按键，免得两次 Esc 先后生效，把菜单又打开。"""
    _roam_paged = True  # 失焦或被接管后，收尾也不按 Esc
    WAITS = 52          # 与进入页面的等待相同

    def __init__(self, profile=None, waiting=None):
        super().__init__(profile)
        self.waiting, self.last = waiting, None  # 还没看到效果的按键：(按下时的页面, 动作)
        self.touched = self.world = False        # 按过键；最近连续两张新画面都是大世界

    @property
    def confirmed(self):
        return self.world and self.waiting is None

    def run(self, task, lease, gateway, **options):
        return super().run(_Watched(task, self), lease, gateway, **options)

    def execute(self, task, lease, gateway, driver, read, **options):
        def look():
            self.world = False  # 读到一半出错时不沿用
            view = self.simplify(read())
            self.world = view.page == self.last == HOME
            if self.waiting and view.page == self.last and view.page in _effect(*self.waiting):
                self.waiting = None
            self.last = view.page
            self.looked(read)
            return view

        for _ in range(self.WAITS):
            if not self.waiting:
                break
            look()
            task.sleep(.15)
        if self.waiting:
            raise FlowError('上一次按键一直没有看到效果，不再按键')
        return super().execute(task, lease, gateway, _Tracked(driver, self), look, **options)

    def looked(self, read):
        pass

    def simplify(self, view):
        return view


class RoamReview(_RoamExit):
    """只读核对用：打开漫游页，记下连续两张一致的画面，再退回大世界。不领取。"""
    seen = None

    def __init__(self, profile=None):
        super().__init__(profile)
        self.frames = deque(maxlen=2)

    def looked(self, read):
        if self.seen is None:
            self.frames.append(read.frame)

    def collect(self, current, counts, goto, move, claim):
        # 上次停在漫游页时先退出，只认重新打开后的读数。
        if current.page == TODO_TRAINING:  # 这一页只交付切到漫游的目标，没有 Esc
            current = goto(current, 'roam_tab', {ROAM})
        if current.page == ROAM:
            current = goto(current, ESC, {MENU, HOME})
        if current.page == HOME:
            current = goto(current, ESC, {MENU})
        if not current.target('roam_entry'):
            return current, '菜单入口未匹配，未点击', True
        current = goto(current, 'roam_entry', self.resume_pages)
        if current.page == TODO_TRAINING:
            current = goto(current, 'roam_tab', {ROAM})
        self.seen = current.payload[:4]
        return goto(current, ESC, {MENU, HOME}), '', True


class LeaveReader:
    """只认漫游或历练页签的标题，读数不清也能退出。标题变暗或有弹窗按钮说明上面盖着东西，不认。"""
    HEADERS = {'roam': (290, 191, 497, 281), 'todo_training': (26, 24, 222, 110)}

    def __init__(self, mode):
        pass

    @staticmethod
    def overlay_title(frame, task):
        return False

    def __call__(self, frame, task, hit, home, menu, label):
        if home or menu or label:
            return None
        for name, area in self.HEADERS.items():
            if point := hit(name, *area):
                mark = task.executor.feature_set.feature_dict['sp_auto_' + name].mat
                (h, w), (x, y) = mark.shape[:2], point
                shown = frame[max(0, y-h//2):y+h//2, max(0, x-w//2):x+w//2, :3]
                covered = shown.mean() < mark.mean() * .85 or dialog_buttons(frame)
                return Snapshot() if covered else page(UNREAD if name == 'roam' else UNREAD_TRAINING)
        return None


class RoamLeave(_RoamExit):
    """只从已确认的漫游页或主菜单退回大世界，最多按两次 Esc。"""
    resume_pages = frozenset({UNREAD, UNREAD_TRAINING, MENU})
    page_reader = LeaveReader

    def simplify(self, view):
        # 退出只用 Esc。漫游入口认不认得出、位置动没动都不影响。
        return page(MENU) if view.page == MENU else view

    def collect(self, current, counts, goto, move, claim):
        if current.page in (UNREAD, UNREAD_TRAINING):
            current = goto(current, ESC, {MENU, HOME})
        return current, '', True
