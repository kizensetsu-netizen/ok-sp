"""从 AutoEstateTask 提取的共享地产执行循环，不改变 EstateRun 的判定规则。"""
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

from src.daily_flow import reconnect
from src.daily_flow.reconnect import monotonic
from src.daily_flow.actions import check_task_runtime
from src.daily_flow.contracts import ActionPlan
from src.estate import ESTATE, amount_stable, pair
from src.estate_run import BONUS, ESC, INCOME, PARTIAL, button


class PageMoved(RuntimeError):
    """按 Esc 前的复读已经不是原来那一页，没有发送。"""


@dataclass
class EstateCycleResult:
    report: str
    home: bool
    pending: str | None
    actions: int
    mutating_actions: int
    verified_actions: int
    incomplete_evidence: bool = False
    skipped_cooldown: bool = False
    locked_actions: tuple[str, ...] = ()
    error: str = ''
    notes: tuple[str, ...] = ()


def estate_error_types() -> tuple[type[BaseException], ...]:
    try:
        import psutil
        import pywintypes
    except ImportError:
        return (RuntimeError, OSError)
    return (RuntimeError, OSError, psutil.Error, pywintypes.error)


def run_estate_cycle(task: Any, flow: Any, driver: Any, next_image: Callable[[], tuple[Any, Any, Any]], *,
                     gateway: Any, lease: Any, live: bool, scope: str,
                     allowed_actions: Iterable[str] | None = None,
                     error_types: tuple[type[BaseException], ...] = (RuntimeError, OSError)) -> EstateCycleResult:
    allowed = None if allowed_actions is None else frozenset(allowed_actions)
    observe = getattr(flow, 'observe', None)
    read_page = next_image

    def next_image():
        # 一键日常与独立入口共用：记下本帧拒绝分类，标题已确认但读数不全时换成 PARTIAL（#90）。
        before = reconnect.recoveries()
        view, boxes, logs = read_page()
        if before != reconnect.recoveries():
            flow.session.last = None
        return (observe(view, logs) if callable(observe) else view), boxes, logs

    action_count = verified_actions = mutating_dispatched = action_seq = 0
    if live:
        driver.journal = gateway.journal
    locked_actions: list[str] = []
    error = ''
    try:
        while not flow.finished:
            check_task_runtime(task)
            expired = getattr(gateway, 'expired', None)
            if callable(expired) and expired():
                raise RuntimeError('超过总超时，未发送输入。')
            view, boxes, _ = next_image()
            check_task_runtime(task)
            task.info_set('识别页面', view.page)
            if view == PARTIAL:
                # 已确认地产页但读数不全（#79），不显示 '? / ?' 或 None。
                for name in ('普通收益', '余额', '里程碑可领', '冷却秒数'):
                    task.info_set(name, '读数不全')
            elif view.page == ESTATE:
                task.info_set('普通收益', pair(view.amount))
                task.info_set('余额', pair(view.balance))
                task.info_set('里程碑可领', str(view.milestone_ready))
                task.info_set('冷却秒数', str(view.cooldown))
            tick_view = view
            locked_milestone = allowed is not None and BONUS not in allowed and view.milestone_ready is True
            if locked_milestone:
                tick_view = replace(view, milestone_ready=False)
            pending = flow.pending
            notes_before = len(flow.notes)
            view_now, view_wall = monotonic(), reconnect.wall_time()
            action = flow.tick(tick_view, view_now, real_now=view_wall)
            if locked_milestone:
                if BONUS not in locked_actions:
                    locked_actions.append(BONUS)
                for index in range(notes_before, len(flow.notes)):
                    if flow.notes[index] == '里程碑未亮，跳过。':
                        flow.notes[index] = '里程碑操作未纳入统一入口证据范围，已锁定。'
                        break
            if pending and pending != flow.pending:
                driver.confirmed(pending)
                verified_actions += 1
                if pending == INCOME and getattr(flow, 'income_status_only', False):
                    task.info_set('普通收益', '已进入冷却')
                else:
                    task.info_set('到账核验', pending)
            if action:
                if allowed is not None and action not in allowed:
                    raise RuntimeError(f'操作 {action} 未纳入统一入口证据范围，未发送。')
                check_task_runtime(task)
                action_seq += 1
                mutating = action in (BONUS, INCOME)

                def observe_fresh() -> tuple[Any, Any]:
                    if live:
                        current, fresh, _ = next_image()
                        checked = getattr(flow, 'checked', None)
                        if callable(checked):
                            # 复读帧被拒会中止本轮，tick 不再运行；先记下它的分类再判断。
                            checked(current, monotonic())
                        if monotonic() > flow.deadline:
                            # 补按还没发出去就过了这一步的时限：不发送，交给本步自己停下，不另报一次超时。
                            if action == ESC and getattr(flow, 'extra', False):
                                raise PageMoved('补按前已过这一步时限，本次未发送。')
                            raise RuntimeError('点击前复读超时（超过本步时限），本次未发送。')
                        if action == ESC:
                            if current.page != view.page:
                                raise PageMoved('返回前页面变化，本次未发送。')
                        elif (action == INCOME and getattr(flow, 'income_status_only', False)):
                            # 收益仍可领取、阶段及里程碑状态未变化才允许使用当前帧的真实按钮。
                            if not (current.page == ESTATE and current.ready and view.ready
                                    and view.stage is not None and current.stage == view.stage
                                    and current.milestone_ready == view.milestone_ready):
                                raise RuntimeError('点击前地产状态已变化，本次未点击。')
                        elif action == BONUS:
                            fresh_elapsed = max(0.0, monotonic() - view_now, reconnect.wall_time() - view_wall)
                            cd_ok = ((view.cooldown is None and current.cooldown is None)
                                     or (view.cooldown is not None and current.cooldown is not None
                                         and 0 < current.cooldown <= view.cooldown
                                         and view.cooldown - current.cooldown <= max(3.0, fresh_elapsed + 1.5)))
                            if not (replace(current, amount=view.amount, cooldown=view.cooldown) == view
                                    and cd_ok and amount_stable(view, current, fresh_elapsed)):
                                raise RuntimeError('点击前页面或目标变化，本次未点击。')
                        elif current != view:
                            raise RuntimeError('点击前页面或目标变化，本次未点击。')
                        return current, fresh
                    return view, boxes

                def target_ok(current: Any, fresh: Any) -> bool:
                    if current.page != view.page:
                        return False
                    return action == ESC or button(action, fresh) is not None

                plan = ActionPlan(
                    module_id='estate',
                    action_id=f'estate-{action_seq}-{action}',
                    expected_page=view.page,
                    target_key=action,
                    expected_effect='等待新画面核验' if mutating else '等待新页面稳定',
                    timeout=max(0.0, flow.deadline - monotonic()),
                    mutating=mutating,
                )
                try:
                    gateway.dispatch(plan, lease, driver=driver, observe_fresh=observe_fresh,
                                     target_ok=target_ok, driver_managed_pending=True)
                except PageMoved:
                    if not getattr(flow, 'extra', False):
                        raise
                    flow.extra = False  # 这一下没发出去，不占补按次数
                    continue  # 补按前画面自己动了：上一次 Esc 刚生效，不用再按，接着看到了哪一页
                # 驱动已发送：入页计时从这里开始，发送前复读和前台核对不占用等待时间（#90）。
                dispatched = getattr(flow, 'dispatched', None)
                if callable(dispatched):
                    dispatched(action, monotonic(), real_now=reconnect.wall_time())
                action_count += 1
                if mutating:
                    mutating_dispatched += 1
                task.info_set('本次操作', action)
            if not flow.finished:
                task.sleep(.15)
    except error_types as exc:
        error = str(exc)
        flow.notes.append(error)
        if getattr(driver, 'pending', None):
            flow.notes.append('未核实提交结果，停止领取。')
        task.log_info(str(exc))

    report = flow.report(scope)
    task.info_set('任务结果', report)
    pending = getattr(driver, 'pending', None)
    if mutating_dispatched > verified_actions and not pending:
        pending = '结果不明'
    return EstateCycleResult(
        report=report,
        home=flow.home,
        pending=pending,
        actions=action_count,
        mutating_actions=mutating_dispatched,
        verified_actions=verified_actions,
        incomplete_evidence=getattr(flow, 'incomplete_evidence', False),
        skipped_cooldown=getattr(flow, 'skipped_cooldown', False),
        locked_actions=tuple(locked_actions),
        error=error,
        notes=tuple(flow.notes),
    )
