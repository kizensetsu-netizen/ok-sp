"""Bounded reward flow over existing ActionGateway, not a second scheduler."""
from dataclasses import dataclass
from src.daily_flow.menu import TODO_LOCKED
from src.daily_flow.actions import check_task_runtime, input_enabled
from src.daily_flow.contracts import ActionPlan, EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.journal import PendingOperationError
from src.daily_flow.window_retry import INTERRUPTIONS, UNCLEAR_INPUT
from src.daily_flow.modules.reward_types import (
    HOME, MENU, EVENTS, SIGN, MAIL, OVERLAY, UNKNOWN, ESC, CLOSE, LOCKED, OBSERVE_SIGNIN,
    SINGLE_CLAIM_MANUAL_DISMISS, FULL, PC, ENTRY, FlowError, UnstableEvidence, PRESEND_REJECTED,
)
from src.daily_flow.modules.reward_ui import Profile, NativeReader, NativeRewardDriver, required_features

ROUTES = {
    'signin': ((HOME, ESC, MENU), (MENU, 'events_entry', EVENTS),
               (EVENTS, 'sign_entry', SIGN)),
    'mail': ((HOME, ESC, MENU), (MENU, 'mail_entry', MAIL)),
}
RETURNS = {
    'signin': ((SIGN, ESC, EVENTS), (EVENTS, ESC, MENU), (MENU, ESC, HOME)),
    'mail': ((MAIL, ESC, MENU), (MENU, ESC, HOME)),
}
# Returns are CANDIDATES ONLY. If actual capture shows a different route,
# replace the route with the observed one; never press ESC repeatedly to guess.

@dataclass
class Counts:
    actions: int = 0
    verified: int = 0
    sequence: int = 0


class DriverProbe:
    """只记是否进入过输入驱动；pending 与 send 原样转交，不改网关和驱动的约定。"""

    def __init__(self, driver):
        self.driver, self.entered = driver, False

    @property
    def pending(self):
        return getattr(self.driver, 'pending', None)

    def send(self, action, boxes):
        self.entered = True
        return self.driver.send(action, boxes)


@dataclass
class Progress:
    """分阶段模块（行令）停止时的摘要。只记阶段、页面标识、计数和原因，不记画面或识别文字。"""
    stage: str = '入口'
    step: str = '等待主界面或主菜单'
    page: str | None = None     # 最后一次由两帧一致确认的页面
    entered: bool = False       # 是否已确认进入过本模块页面
    rechecks: int = 0           # 当前等待已读取的独立新帧数
    budget: int = 0
    rejected: int = 0           # 本次动作提交前复读与已确认页面不一致、未发送的次数
    claims: int = 0             # 本次运行已发出的领取次数
    # 领取提交出错时本次记录的去向：'unsent'＝记录在但从未进入输入驱动；
    # 'unclear'＝已进入驱动后出错，是否发出无法确定。两者都保留记录，不重试、不撤销。
    claim_record: str | None = None
    carried: int = 0            # 同一轮被打断前已核验的领取次数


class RewardModule:
    supports_menu = False
    resume_pages = frozenset()
    page_reader = collect = None
    # 分阶段报告与提交前有限复核，只由声明 staged 的模块启用（#80，侦探行令）。
    staged = False
    jitter_retries = 0

    def __init__(self, profile=None):
        self.profile = profile or Profile()
        if self.profile.execution_scope == PC:
            self.supports_menu = True
            self.evidence_level = EvidenceLevel.PC_TEST
            return
        steps = {f'{a}:{k}:{b}' for a,k,b in (*ROUTES.get(self.mode, ()), *RETURNS.get(self.mode, ()))}
        steps |= {'native_timestamp', 'native_privacy', f'{self.mode}:claim', f'{self.mode}:close'}
        if self.mode == 'mail':
            steps.add('mail:selection_continuity')
        self.required_steps = frozenset(steps)
        if self.mode == 'mail':
            # Asset identity templates may never inspect outside the attachment slot.
            assets_ok = bool(self.profile.asset_ids) and all(
                .334 <= f.region[0] < f.region[2] <= .374 and
                .748 <= f.region[1] < f.region[3] <= .82 for f in self.profile.asset_ids)
        else:
            days = [day for day, _ in self.profile.sign_icons]
            assets_ok = bool(days) and len(set(days)) == len(days) and all(
                1 <= day <= 7 for day in days)
        anchors = dict(self.profile.navigation_anchors)
        anchors_ok = (len(self.profile.navigation_anchors) == 2 and set(anchors) == {'home', 'menu'}
                      and all(0 <= f.region[0] < f.region[2] <= 1 and
                              0 <= f.region[1] < f.region[3] <= 1 and
                              (f.region[2]-f.region[0])*(f.region[3]-f.region[1]) < .25
                              for f in anchors.values()))
        self.assets_ok, self.anchors_ok = assets_ok, anchors_ok
        self.evidence_level = (EvidenceLevel.LIVE_PARTIAL
                               if (self.profile.execution_scope == FULL and assets_ok and anchors_ok
                                   and self.profile.permits(steps))
                               else EvidenceLevel.OFFLINE_VERIFIED)

    def scope_permitted(self, scope):
        if scope == PC:
            return self.profile.execution_scope == PC
        if scope == LOCKED or not (self.assets_ok and self.anchors_ok):
            return False
        if scope in (OBSERVE_SIGNIN, SINGLE_CLAIM_MANUAL_DISMISS) and self.mode != 'signin':
            return False
        days = {f'signin:day{day:02}' for day, _ in self.profile.sign_icons}
        if scope == OBSERVE_SIGNIN:
            required = {'native_timestamp', 'native_privacy'} | days
            return bool(days) and required <= self.profile.verified_steps
        if scope == SINGLE_CLAIM_MANUAL_DISMISS:
            required = {'native_timestamp', 'native_privacy', 'signin:claim',
                        'signin:overlay'} | days
            return bool(days) and required <= self.profile.verified_steps
        if scope == FULL:
            return self.profile.permits(self.required_steps)
        return False

    def claim_effect(self, before, key, task, journal, frame):
        """写进待核记录的预期变化。能在重启后核对同一笔的模块另写明是哪一项、哪一天和哪个账号。"""
        return '等待界面回执'

    def result(self, status, counts, home, note):
        return ModuleResult(self.module_id, status, self.title, self.evidence_level,
                            counts.actions, counts.verified, home, note)

    def execute(self, task, lease, gateway, driver, read, *, start_at_open=False, keep_menu=False):
        """Core for deterministic replay. Production entry is run(), never call this with native driver directly."""
        counts = Counts()
        pc = self.profile.execution_scope == PC
        at_home = False
        token = None
        exited = set()
        staged = pc and self.staged
        progress = Progress(carried=getattr(self, '_carried_verified', 0) if staged else 0)
        if staged:
            task.info_set('行令阶段', '')
        # Framework stop classes are imported only when available (offline tests).
        try:
            from ok.task.exceptions import FinishedException, TaskDisabledException
            stop_types = (FinishedException, TaskDisabledException)
        except ImportError:
            stop_types = ()

        def check():
            lease.assert_valid()
            check_task_runtime(task)
            if gateway.expired():
                raise FlowError('总超时')

        def sample():
            check()
            value = read()
            check()
            return value

        def stable(predicate, budget=12, same=None, equal=None):
            # equal 只供漫游回执传入（#106），其余调用仍按快照完全相等。
            previous = None
            progress.rechecks, progress.budget = 0, budget
            matched = other = on_same = 0
            for attempt in range(budget):
                view = sample()
                progress.rechecks += 1
                if pc:
                    task.info_set('当前页面', view.page)
                # 进场动画中能先看到侧栏，卡片状态稍后才会稳定。
                if (pc and attempt < 9 and
                        ((view.page == EVENTS and view.payload in (('unknown',), ('other',))) or
                         (self.mode == 'detective' and view.payload[:1] == ('unknown',)))):
                    previous = None
                elif predicate(view):
                    matched += 1
                    if (previous == view if equal is None
                            else previous is not None and equal(previous, view)):
                        progress.page = view.page
                        progress.entered |= view.page not in (HOME, MENU, OVERLAY)
                        return view
                    previous = view
                else:
                    other += view.page != UNKNOWN
                    on_same += same is not None and view.page == same
                    previous = None
                task.sleep(.15)
            if not staged:
                raise UnstableEvidence('未取得连续一致的页面证据')
            raise UnstableEvidence('预期页面持续出现但读数不稳定' if matched == budget else
                            '预期页面闪现但未连续两帧一致' if matched else
                            '预期页面状态变化，与提交前确认不一致' if other and on_same == other else
                            '页面已识别但不是预期页面' if other else '持续未识别页面')

        def send(before, key, *, claim=False, continuation=None):
            nonlocal at_home
            check()
            target = before.target(key)
            if target is None:
                raise FlowError('缺少唯一目标')
            def mark(sent=False):
                progress.stage, progress.step = self.stage_of(
                    before.page, key, claim=claim, close=continuation is not None,
                    entered=progress.entered, sent=sent)
                task.info_set('行令阶段', f'{progress.stage}：{progress.step}')
            if staged:
                mark()
                progress.rejected = 0
            # Compare whole structural snapshot, including page, state and same-frame target.
            kwargs = {'continuation_token': continuation} if continuation else {}
            retries = self.jitter_retries if staged else 0
            effect = (self.claim_effect(before, key, task, gateway.journal, getattr(read, 'frame', None))
                      if claim else '等待界面回执')
            for attempt in range(retries + 1):
                counts.sequence += 1
                plan = ActionPlan(self.module_id, f'{self.module_id}-{counts.sequence}',
                                  before.page, key, effect, timeout=5.0, mutating=claim)
                seen = []
                def fresh():
                    current = sample()
                    seen.append(current)
                    return current, current.targets
                at_home = False
                progress.rechecks = progress.budget = 0  # 提交中出错时不沿用上一次等待的计数
                probe = DriverProbe(driver) if staged else driver
                try:
                    receipt = gateway.dispatch(plan, lease, driver=probe, observe_fresh=fresh,
                                               target_ok=lambda view, _: view == before and view.target(key) == target,
                                               driver_managed_pending=False, **kwargs)
                    break
                except Exception as error:
                    rejected = type(error) is RuntimeError and str(error) == PRESEND_REJECTED
                    # 记录存在不等于已发送：进入过驱动才可能已点击（结果不明）；
                    # 没进入驱动而记录仍在（写盘失败、发送前校验失败且撤销失败）即未发送。
                    # 网关在写记录前拒绝（含已有待核验记录）时，出现的记录不归本次领取。
                    if staged and claim and probe.entered:
                        progress.claim_record = 'unclear'
                    elif (staged and claim and not rejected and not isinstance(error, PendingOperationError)
                            and gateway.journal.has_pending()):
                        progress.claim_record = 'unsent'
                    # 只重试网关自身的提交前拒绝：原文精确一致、复读帧确与已确认页面不同、
                    # 没有待核验记录、本次未发生失焦或用户接管。其余异常原样抛出。
                    unsent = (staged and rejected
                              and len(seen) == 1
                              and not (seen[0] == before and seen[0].target(key) == target)
                              and INTERRUPTIONS.blocked is None and INTERRUPTIONS.hard_stop is None
                              and not gateway.journal.has_pending())
                    if not unsent:
                        raise
                    progress.rejected += 1
                    if attempt == retries:
                        raise FlowError(f'提交前复读与已确认页面不一致 {progress.rejected} 次，未发送') from error
                # 未发送：重新取得两帧与提交前完全一致的新画面后再提交，不换目标。
                stable(lambda view: view == before and view.target(key) == target, same=before.page)
            if claim and staged:
                progress.claims += 1
                mark(sent=True)
            counts.actions += 1
            if key == ESC:
                exited.add(before.page)
            if pc:
                task.info_set('本次操作', key)
            return receipt

        def follow(route, current):
            for source, key, destination in route:
                if current.page != source:
                    raise FlowError('候选导航路径与当前页面不一致')
                send(current, key)
                current = stable(lambda v: v.page == destination)
            return current

        try:
            gateway.journal.assert_clear()
            if pc:
                from src.daily_flow.modules.pc_cycle import run_pc
                current = stable(lambda v: v.page == HOME or v.page in self.resume_pages or (
                    v.page == MENU and (v.target(ENTRY[self.mode]) is not None
                                        or v.payload == (TODO_LOCKED,))), budget=36)
                result = run_pc(self, current, task, gateway, counts, stable, send, check, keep_menu=keep_menu, reader=read)
                if staged and progress.carried:
                    # 同一轮窗口恢复后接着做：保留被打断前已核验的领取，不当作无待领。
                    result.note = f'{result.note}，被打断前已核验领取 {progress.carried} 次'.lstrip('，')
                    if result.status is ModuleStatus.SKIPPED_NO_WORK:
                        result.status = ModuleStatus.COMPLETED
                return result
            start = self.page if start_at_open else HOME
            current = stable(lambda v: v.page == start)
            at_home = current.page == HOME
            if not start_at_open:
                current = follow(ROUTES[self.mode], current)
            scope = self.profile.execution_scope
            manual_dismiss = scope == SINGLE_CLAIM_MANUAL_DISMISS
            before = current
            choice = self.decision(before)
            if choice == 'unknown':
                return self.result(ModuleStatus.UNCONFIRMED, counts, False,
                                   '未确认唯一可领目标，未领取')
            if choice == 'claim':
                receipt = send(before, self.claim_key, claim=True)
                token = receipt.token
                if not receipt.dispatched or not token:
                    raise FlowError('领取记录缺失')
                if manual_dismiss:
                    stable(lambda v: v.page == OVERLAY, budget=12)
                    after = stable(lambda v: v.page == SIGN and self.verified(before, v), budget=600)
                    check()
                    gateway.journal.confirm(token, '用户手动关闭弹层后两次独立画面确认')
                    token = None
                    counts.verified += 1
                    current = after
                else:
                    overlay = stable(lambda v: v.page == OVERLAY and v.target(CLOSE) is not None)
                    # Pending remains in place. Only one token-bound CLOSE is allowed.
                    send(overlay, CLOSE, continuation=token)
                    after = stable(lambda v: self.verified(before, v))
                    check()
                    gateway.journal.confirm(token, '两次独立界面回执与提交前状态一致匹配')
                    token = None
                    counts.verified += 1
                    current = after
            if manual_dismiss:
                if choice == 'claim':
                    return self.result(ModuleStatus.PARTIAL, counts, False,
                                       '单项领取已核验，停留在签到页，未执行返回')
                return self.result(ModuleStatus.SKIPPED_NO_WORK, counts, False,
                                   '未见可领签到格，未执行输入')
            current = follow(RETURNS[self.mode], current)
            at_home = current.page == HOME
            if self.mode == 'mail':
                return self.result(ModuleStatus.PARTIAL, counts, at_home,
                                   '仅核对当前打开邮件附件；未检查其余邮件')
            status = ModuleStatus.COMPLETED if choice == 'claim' else ModuleStatus.SKIPPED_NO_WORK
            return self.result(status, counts, at_home, '已核验目标签到格' if choice == 'claim' else '未见可领签到格')
        except stop_types:
            # Pending is already durable. Framework cancellation must propagate.
            raise
        except Exception as error:
            # Never pass raw exception text or screenshots to logs, particularly mail.
            pending = token is not None or gateway.journal.has_pending()
            status = (ModuleStatus.UNCERTAIN if pending else
                      ModuleStatus.PARTIAL if counts.verified else ModuleStatus.FAILED)
            reason = str(error) if isinstance(error, FlowError) else type(error).__name__
            interrupted = staged and (INTERRUPTIONS.blocked is not None or INTERRUPTIONS.hard_stop is not None)
            if staged:
                # 先固定停止时的阶段，返回过程不覆盖。
                reason = self.stage_note(progress, error, pending, counts.verified)
            recovered = False
            if pc and not pending and not at_home and not gateway.expired() and not interrupted:
                from src.daily_flow.modules.pc_cycle import recover_pc
                try:
                    recovered = recover_pc(self, stable, send, exited)
                except stop_types:
                    raise
                except Exception:
                    pass  # 只让有新帧证据的返回放行，不吞掉原来的失败原因。
            pending = pending or gateway.journal.has_pending()
            return self.result(ModuleStatus.UNCERTAIN if pending else status, counts,
                               (at_home or recovered) and not pending,
                               reason
                               + ('，领取结果不明，未重试' if pending else
                                  '，已回主界面，可继续下一项' if recovered else
                                  '，窗口失焦或用户接管，未按 Esc 返回，本项已停止'
                                  if interrupted and INTERRUPTIONS.hard_stop != UNCLEAR_INPUT else
                                  '，本项已停止'))
        finally:
            if staged:
                self._carried_verified = progress.carried + counts.verified

    def observe(self, task, reader):
        previous = None
        for _ in range(24):
            check_task_runtime(task)
            view = reader()
            if view.page == SIGN:
                choice = self.decision(view)
                if previous == view:
                    if choice == 'claim' and view.target(self.claim_key) is None:
                        return self.result(ModuleStatus.UNCONFIRMED, Counts(), None,
                                           '只读观察：待领取目标未确认')
                    if choice in ('claim', 'skip'):
                        return self.result(ModuleStatus.PARTIAL, Counts(), None,
                                           '只读观察：签到页面与状态已确认，无输入')
                previous = view
            else:
                previous = None
            task.sleep(.15)
        return self.result(ModuleStatus.UNCONFIRMED, Counts(), None,
                           '只读观察未取得连续一致的签到页面')

    def run(self, task, lease, gateway, *, keep_menu=False):
        counts = Counts()
        scope = self.profile.execution_scope
        if scope == LOCKED:
            return self.result(ModuleStatus.NOT_IMPLEMENTED, counts, None, '默认锁定，未获实机验收')
        if not self.scope_permitted(scope):
            return self.result(ModuleStatus.NOT_IMPLEMENTED, counts, None,
                               'Profile 缺少当前执行范围的授权证据')
        if scope != OBSERVE_SIGNIN and not input_enabled(task):
            return self.result(ModuleStatus.NOT_AUTHORIZED, counts, None, '未获执行授权')
        native = None
        try:
            from ok.task.exceptions import FinishedException, TaskDisabledException
            stop_types = (FinishedException, TaskDisabledException)
        except ImportError:
            stop_types = ()
        try:
            lease.assert_valid()
            check_task_runtime(task)
            if scope != OBSERVE_SIGNIN:
                gateway.journal.assert_clear()
            if gateway.expired():
                raise FlowError('总超时')
            keys = [] if scope == PC else list(required_features(self.mode))
            if scope == PC:
                specs = []
            elif scope == FULL:
                if self.mode == 'signin':
                    keys += ['events_entry', 'sign_entry']
                    specs = [f for _, f in self.profile.sign_icons]
                else:
                    keys += ['mail_entry', 'mail_ready', 'mail_done',
                             'asset_ready', 'asset_done', 'mail_selected']
                    specs = list(self.profile.asset_ids)
            else:
                specs = ([f for _, f in self.profile.sign_icons]
                         if self.mode == 'signin' else list(self.profile.asset_ids))
            features = task.executor.feature_set
            if scope == PC:
                from src.daily_flow.modules.pc_ui import templates
                from src.resolution import normalize_frame
                frame = normalize_frame(task.next_frame())
                if frame is None or frame.shape[:2] != (1080, 1920):
                    raise FlowError('未取得受支持的16:9客户区截图')
                if not features or not features.check_size(frame) or any(
                        not features.feature_exists(name) for name in templates(self.mode, required_only=True)):
                    raise FlowError('当前本地模板不完整')
            if not features or any(not features.feature_exists(f.name)
                                   for f in [*(self.profile.feature(k) for k in keys), *specs]):
                raise FlowError('缺少本地已验证模板')
            # Same LiveInput instance constructor and native capture binding.
            native = task.executor.interaction.foreground_input()
            allowed = (set() if scope == OBSERVE_SIGNIN else
                       {'signin_claim'} if scope == SINGLE_CLAIM_MANUAL_DISMISS else None)
            driver = NativeRewardDriver(native, task, lease, gateway, allowed_actions=allowed)
            reader = NativeReader(task, driver, self.profile, self.mode, page_reader=self.page_reader)
            if scope == OBSERVE_SIGNIN:
                return self.observe(task, reader)
            return self.execute(task, lease, gateway, driver, reader,
                                start_at_open=(scope == SINGLE_CLAIM_MANUAL_DISMISS), keep_menu=keep_menu)
        except stop_types:
            raise
        except Exception as error:
            pending = scope != OBSERVE_SIGNIN and gateway.journal.has_pending()
            return self.result(ModuleStatus.UNCERTAIN if pending
                               else ModuleStatus.FAILED, counts, False,
                               str(error) if isinstance(error, FlowError) else f'初始化停止：{type(error).__name__}')
        finally:
            if native is not None:
                monitors = native.hwnd_window.visible_monitors
                if native in monitors:
                    monitors.remove(native)
