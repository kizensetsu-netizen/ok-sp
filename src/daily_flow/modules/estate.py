"""城市地产自动适配器：复用 EstateRun、EstateSession 和现有 LiveInput。"""
from dataclasses import dataclass
from typing import Any

from src.daily_flow import free_claim
from src.daily_flow.reconnect import monotonic
from src.daily_flow.actions import check_task_runtime
from src.daily_flow.contracts import EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.estate_runner import (
    EstateCycleResult,
    estate_error_types,
    run_estate_cycle,
)
from src.daily_flow.frame_gate import FrameGate, read_frame
from src.daily_flow.window_retry import INTERRUPTIONS
from src.estate import CITY, ESTATE, HOME, MENU, UNKNOWN, View, delta
from src.estate_run import BONUS, ESC, INCOME, TAKEOVER, EstateRun, _grown, button

# 起始页首次 2 帧不满足时的只读复核轮数（#92），每轮 2 帧。
START_ROUNDS = 3
# 保留普通收益限定集合供回归测试。一键日常只用清零及冷却核验普通收益。
ESTATE_ALLOWED_ACTIONS = frozenset({ESC, CITY, '地产', INCOME})


@dataclass(frozen=True)
class _ReturnResume:
    """本轮已决定不领取、正在返回时被可恢复中断打断（#104）。只在同一轮（同一租约与网关）恢复时使用。"""
    lease: Any
    gateway: Any
    notes: tuple
    incomplete_evidence: bool
    skipped_cooldown: bool


def _read_estate(task, frame, threshold):
    from src.estate_reader import read_estate  # OK 模板依赖仅在实读画面时加载
    return read_estate(task, frame, threshold)


def income_effect(task, journal, frame, view):
    def pair(numbers):
        return '/'.join(map(str, numbers))
    return free_claim.describe(task, journal, frame,
                               f'地产阶段 {view.stage}，收益 {pair(view.amount)}，每分钟 {pair(view.rate)}，余额 {pair(view.balance)}')


class IncomeReview(EstateRun):
    """沿用进出地产的路线。到达时只读两帧，普通收益和里程碑都不点。"""

    def __init__(self, now, review, before, start):
        super().__init__(now)
        self.review, self.before, self.expected = review, before, start

    def outcome(self, view):
        old = self.before
        if (view.page != ESTATE or view.stage != old.stage or view.rate != old.rate
                or None in view.amount):
            return
        if (view.ready and view.balance == old.balance
                and all(a >= b for a, b in zip(view.amount, old.amount))):
            return '地产余额未变，普通收益仍可领取，按上次没有领到处理'
        if (not view.available and view.cooldown and view.cooldown > 0
                and delta(old, view) == old.amount
                and all(a < b if b else a == 0 for a, b in zip(view.amount, old.amount))):
            return '地产普通收益已领取，余额增加与原收益相符，正在冷却'

    def checked(self, view, now):
        super().checked(view, now)
        if self.expected == CITY and self.returning and self.outcome(view) != self.review.reason:
            self.review.reason = None

    def tick(self, view, now, *, real_now=None):
        if self.expected == ESTATE and not self.returning:
            last = self.session.last
            if view.page == ESTATE and last and last.page == ESTATE:
                elapsed = (now if real_now is None else real_now) - self.session.last_time
                reason = self.outcome(view)
                if (reason and reason == self.outcome(last) and _grown(last, view, elapsed)
                        and (view.ready or 0 <= last.cooldown - view.cooldown <= elapsed + 1.5)):
                    self.review.verify(reason)
                return self._leave(now)
        return super().tick(view, now, real_now=real_now)


class EstateModule:
    module_id = 'estate'
    title = '城市地产'
    config_key = '城市地产'
    order = 10
    evidence_level = EvidenceLevel.LIVE_PARTIAL
    shared_page = ESTATE  # 和地产协助挨着做时，在这一页交接

    def __init__(self):
        self._resume = None

    def can_review(self, journal, record):
        match = free_claim.previous(journal, record, INCOME)
        if not match:
            return False
        stage, a, b, x, y, left, right = map(int, match.groups()[:7])
        before = View(ESTATE, (a, b), (x, y), (left, right), available=True, stage=stage)
        if before.ready and stage:
            return match, before

    def check_pending(self, task, lease, gateway, record, add_note):
        previous = self.can_review(gateway.journal, record)
        if not previous:
            return False
        match, before = previous
        review = free_claim.ReviewTask(task, gateway.journal, match)
        driver = task.executor.interaction.estate_input()
        try:
            read = self._next_image(review, driver)
            # 上次停在地产或城中动向时先退回，再打开，避免把旧画面当回执。
            back = EstateRun(monotonic())
            start, _ = self._return_page(review, read, lease, back, gateway)
            if start not in (HOME, MENU):
                if start not in (ESTATE, CITY) or self.pending_exit_page(read.frame, task) != start:
                    return False
                back.resume_return(start, monotonic())
                cycle = run_estate_cycle(
                    review, back, driver, read, gateway=gateway, lease=lease, live=True,
                    scope='退出上次的地产页面', allowed_actions={ESC}, error_types=estate_error_types())
                if not back.home or cycle.error:
                    raise RuntimeError('未确认返回主界面')
                start = HOME
            flow = IncomeReview(monotonic(), review, before, start)
            cycle = run_estate_cycle(
                review, flow, driver, read, gateway=gateway, lease=lease, live=True,
                scope='核对上次的地产收益', allowed_actions=ESTATE_ALLOWED_ACTIONS - {INCOME},
                error_types=estate_error_types())
            if not flow.home or cycle.error or INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked:
                add_note('核对地产收益时未确认回到大世界，保留记录。')
                raise RuntimeError('未确认返回主界面')
            return review.settle(lease, gateway, record, add_note)
        finally:
            monitors = driver.hwnd_window.visible_monitors
            if driver in monitors:
                monitors.remove(driver)

    @staticmethod
    def pending_exit_page(frame, task):
        # 协助总览也有城市地产标题。只认地产和城中动向，不从遮挡或冲突的画面返回。
        from src.daily_flow.modules import estate_assist_ui
        from src.estate_run import PAGE_CONFIRMED, rejection
        if estate_assist_ui.page(frame, task):
            return None
        view, _, logs = _read_estate(task, frame, .75)
        if rejection(logs) in PAGE_CONFIRMED:
            return ESTATE
        return view.page if view.page in (ESTATE, CITY) else None

    @staticmethod
    def _next_image(task, driver):
        gate = FrameGate()

        def next_image():
            driver.check()
            frame = read_frame(gate, task, driver, lambda: check_task_runtime(task))
            from src.resolution import supported_size
            if (frame.shape[:2] != (1080,1920) or not supported_size(driver.size)
                    or task.executor.method.hwnd_window is not driver.hwnd_window
                    or driver.hwnd_window.hwnd != driver.target):
                raise RuntimeError('截图或绑定发生变化。')
            # 拒绝分类由共享执行循环 run_estate_cycle 记录（#90）。
            next_image.frame, next_image.result = frame, _read_estate(task, frame, .75)
            return next_image.result
        return next_image

    @staticmethod
    def _initial_page(task, next_image, lease) -> tuple[str | None, str]:
        """点击「城中动向」前的起始页确认（#92）：只读，不发送输入。

        连续两张独立新帧确认同一合法起点（主界面，或入口唯一的主菜单）才返回该页。
        首次 2 帧不满足时最多再做 3 轮、每轮 2 帧的只读复核，容许切回前台、主界面与
        主菜单切换和入口迟到。从未满足时返回 (None, 具体缺口)。失焦、切窗或用户接管
        由 next_image 抛出，原样向上，不做恢复点击。
        """
        frames = 2 * (1 + START_ROUNDS)
        previous, gap = None, '未取得画面'
        for count in range(1, frames + 1):
            lease.assert_valid()
            view, boxes, _ = next_image()
            check_task_runtime(task)
            page = view.page
            legal = page == HOME or (page == MENU and button(CITY, boxes) is not None)
            if legal and previous == page:
                return page, ''
            if page == UNKNOWN:
                gap = '起始页未知'
            elif page not in (HOME, MENU):
                gap = f'当前为{page}，不是主界面或主菜单'
            elif not legal:
                gap = '主菜单未读到唯一城中动向入口'
            elif previous is not None:
                gap = '主界面与主菜单切换中'
            else:
                gap = '仅一帧确认起始页'
            previous = page if legal else None
            if count < frames:
                task.sleep(.2)
        return None, f'{gap}；读取 {frames} 帧，只读复核 {START_ROUNDS} 轮'

    @staticmethod
    def _return_page(task, next_image, lease, flow, gateway=None) -> tuple[str | None, str]:
        """恢复返回前的只读确认：连续两张新帧为同一已确认页面（地产、城中动向、主菜单或主界面）。"""
        frames = 2 * (1 + START_ROUNDS)
        previous, gap = None, '未取得画面'
        expired = getattr(gateway, 'expired', None)
        for count in range(1, frames + 1):
            lease.assert_valid()
            if callable(expired) and expired():
                raise RuntimeError('超过总超时，未发送输入。')
            view, _, logs = next_image()
            check_task_runtime(task)
            page = flow.observe(view, logs).page
            legal = page in (ESTATE, CITY, MENU, HOME)
            if legal and previous == page:
                return page, ''
            gap = '当前页面未知' if not legal else '页面切换中' if previous else '仅一帧确认当前页面'
            previous = page if legal else None
            if count < frames:
                task.sleep(.2)
        return None, f'{gap}；读取 {frames} 帧'

    def _keep_return(self, lease, gateway, flow, cycle):
        """返回阶段被可恢复中断打断且没有发出领取：记下来，窗口恢复后只继续返回。"""
        if (INTERRUPTIONS.resumable() and flow.returning and not flow.home and not cycle.pending
                and cycle.mutating_actions == 0):
            self._resume = _ReturnResume(
                lease, gateway, tuple(n for n in cycle.notes if n != cycle.error),
                cycle.incomplete_evidence, cycle.skipped_cooldown)

    @staticmethod
    def _record(task, flow):
        # 脱敏诊断：阶段、拒绝分类和帧数，不含整帧、OCR 原文或个人信息。
        # 仅在进入后续核验失败时屏蔽入页阶段遗留拒绝，避免误导排查（#400）。
        diag = getattr(flow, 'diagnosis', None)
        if diag is None:
            return
        try:
            text = diag(current_only=bool(getattr(flow, 'pending', None)))
        except TypeError:
            text = diag()
        if text:
            task.info_set('地产识别诊断', text)
            task.log_info('城市地产识别诊断：' + text)

    def _result(self, cycle: EstateCycleResult, flow: EstateRun) -> ModuleResult:
        if cycle.pending:
            status = ModuleStatus.UNCERTAIN
            note = cycle.error or '存在未核验提交，停止领取，不重试。'
        elif cycle.error:
            status = ModuleStatus.PARTIAL if cycle.verified_actions else ModuleStatus.FAILED
            diag = getattr(flow, 'diagnosis', None)
            if diag is None:
                diagnosis = ''
            else:
                try:
                    diagnosis = diag(current_only=True)
                except TypeError:
                    diagnosis = diag()
            note = cycle.error + ('；' + diagnosis if diagnosis else '')
        elif not flow.home and not getattr(flow, 'stayed', False):
            status = ModuleStatus.NOT_RETURNED
            note = '；'.join((*cycle.notes, '未确认返回主界面。'))
        elif cycle.incomplete_evidence:
            status = ModuleStatus.PARTIAL if cycle.verified_actions else ModuleStatus.UNCONFIRMED
            note = '；'.join(cycle.notes) or '收益或基线证据不完整。'
        elif cycle.locked_actions:
            status = ModuleStatus.PARTIAL if cycle.verified_actions else ModuleStatus.UNCONFIRMED
            note = '；'.join(cycle.notes) or '存在未纳入统一入口证据范围的操作，已锁定。'
        elif cycle.verified_actions < cycle.mutating_actions:
            status = ModuleStatus.PARTIAL
            note = '；'.join(cycle.notes) or '部分领取已核验，仍有未完成项目。'
        elif cycle.mutating_actions == 0:
            status = ModuleStatus.SKIPPED_COOLDOWN if cycle.skipped_cooldown else ModuleStatus.SKIPPED_NO_WORK
            note = '；'.join(cycle.notes) or '没有可执行项目。'
        else:
            status = ModuleStatus.COMPLETED
            note = '；'.join(cycle.notes) or '已完成并返回主界面。'
        return ModuleResult(
            module_id=self.module_id,
            title=self.title,
            status=status,
            evidence_level=self.evidence_level,
            actions=cycle.actions,
            verified_actions=cycle.verified_actions,
            returned_home=flow.home,
            navigation_only=not cycle.pending and not cycle.mutating_actions and not cycle.error,
            returned_page=ESTATE if getattr(flow, 'stayed', False) else '',
            note=note,
        )

    def run(self, task, lease, gateway, *, keep_page=False, start_page='') -> ModuleResult:
        # 只接受同一轮的返回记录；新一轮（新租约或网关）一律丢弃，照常从起始页开始。
        resume, self._resume = getattr(self, '_resume', None), None
        if resume is not None and not (resume.lease is lease and resume.gateway is gateway):
            resume = None
        flow = EstateRun(monotonic(), stop_uncertain=True, income_status_only=True)
        driver = None
        errors = estate_error_types()
        journal = getattr(gateway, 'journal', None)
        try:
            if journal is not None:
                journal.assert_clear()
            driver = task.executor.interaction.estate_input()
            next_image = self._next_image(task, driver)
            if resume is not None:
                return self._resume_return(task, lease, gateway, driver, next_image, flow, resume, errors)
            start = None
            if start_page == ESTATE and self._return_page(task, next_image, lease, flow, gateway)[0] == ESTATE:
                start = ESTATE  # 上一项留在这里，已用两张新画面确认
            if start is None:
                start, gap = self._initial_page(task, next_image, lease)
            if start is None:
                return ModuleResult(
                    module_id=self.module_id,
                    title=self.title,
                    status=ModuleStatus.FAILED,
                    evidence_level=self.evidence_level,
                    returned_home=False,
                    navigation_only=True,
                    note=f'未确认稳定主界面或主菜单的城中动向入口（{gap}），未发送输入。',
                )
            # 起始页只读复核可能读满 8 帧：确认后再建本轮流程，导航时限从这里起算（#92）。
            flow = EstateRun(monotonic(), stop_uncertain=True, income_status_only=True)
            flow.expected = start
            flow.stay = keep_page
            if start == ESTATE:
                flow.dispatched('地产', monotonic())  # 没有点入口，入页时限从确认时起算
            if journal is not None:
                def describe(plan):
                    if plan.target_key == INCOME:
                        return income_effect(task, journal, next_image.frame, next_image.result[0])
                    return plan.expected_effect
                journal.describe = describe
            cycle = run_estate_cycle(
                task, flow, driver, next_image, gateway=gateway, lease=lease, live=True,
                scope='一键日常 · 游戏窗口', allowed_actions=ESTATE_ALLOWED_ACTIONS | {BONUS},
                error_types=errors)
            self._keep_return(lease, gateway, flow, cycle)
            self._record(task, flow)
            return self._result(cycle, flow)
        except errors as error:
            if resume is not None and INTERRUPTIONS.resumable():
                self._resume = resume  # 恢复返回途中再次被打断：下次仍只继续返回
            self._record(task, flow)
            note = str(error)
            status = ModuleStatus.UNCERTAIN if any(
                word in note.lower() for word in ('未核验', '未核实', 'pending')) else ModuleStatus.FAILED
            return ModuleResult(
                module_id=self.module_id,
                title=self.title,
                status=status,
                evidence_level=self.evidence_level,
                returned_home=flow.home,
                note=note,
            )
        finally:
            if journal is not None:
                journal.describe = None
            if driver is not None and hasattr(driver, 'hwnd_window'):
                monitors = getattr(driver.hwnd_window, 'visible_monitors', ())
                if driver in monitors:
                    monitors.remove(driver)

    def _resume_return(self, task, lease, gateway, driver, next_image, flow, resume, errors):
        """同一轮窗口恢复后：不再点城中动向、地产或领取，只从已确认页面逐级 Esc 回主界面。"""
        page, gap = self._return_page(task, next_image, lease, flow, gateway)
        if page is None:
            notes = (*resume.notes, f'窗口恢复后未确认当前页面（{gap}），未发送输入。{TAKEOVER}')
            return ModuleResult(
                module_id=self.module_id,
                title=self.title,
                status=ModuleStatus.NOT_RETURNED,
                evidence_level=self.evidence_level,
                returned_home=False,
                note='；'.join(notes),
            )
        flow = EstateRun(monotonic(), stop_uncertain=True, income_status_only=True)
        flow.resume_return(page, monotonic())
        flow.notes.extend(resume.notes)
        if '窗口恢复后继续返回，未再进入地产。' not in flow.notes:
            flow.notes.append('窗口恢复后继续返回，未再进入地产。')
        flow.incomplete_evidence = resume.incomplete_evidence
        flow.skipped_cooldown = resume.skipped_cooldown
        cycle = run_estate_cycle(
            task, flow, driver, next_image, gateway=gateway, lease=lease, live=True,
            scope='一键日常 · 游戏窗口', allowed_actions=frozenset({ESC}), error_types=errors)
        self._keep_return(lease, gateway, flow, cycle)
        self._record(task, flow)
        return self._result(cycle, flow)
