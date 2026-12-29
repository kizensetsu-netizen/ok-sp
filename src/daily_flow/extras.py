"""一键日常做完以后，接着跑勾上的单独任务。

每个任务照它自己的设置、检查和停手条件跑，和单独点「运行」一样。这里只管三件事：先后、上一个做完退回大世界、
还能不能往下做。按 F10、动了键鼠、窗口没有恢复、有结果不明的操作，或者没能退回大世界，后面的都不再做。
某一个自己没做成（例如没认出页面），只要能退回大世界，就接着做下一个。"""
from src.daily_flow import daily_order
from src.daily_flow.actions import acquire_window_lease
from src.daily_flow.contracts import EvidenceLevel, ModuleResult, ModuleStatus
from src.daily_flow.daily_catalog import CLAIM_LOCKS, EXTRA_SCOPES, UNCLAIMED
from src.daily_flow.failure import Kind, redact
from src.daily_flow.journal import ActionJournal, lock_for
from src.daily_flow.window_retry import INTERRUPTIONS

TASKS = {'咖啡工坊': 'CoffeeTask', '速清空闲行程': 'CoffeeIdleTask', '红藤秘弈': 'VineTask',
         '自动刷狼人': 'StreetHuntTask', '希尔伯特旅馆': 'HotelTask', '自动悬赏': 'BountyTask'}
IDS = {key: module for module, key in daily_order.EXTRAS.items()}
STOPPED = '前面停下了，没有执行。'
DESCRIPTIONS = {key: '日常做完后接着跑，用它自己的设置。' for key in TASKS}
STATUS = {Kind.VERIFIED: ModuleStatus.COMPLETED, Kind.FINISHED: ModuleStatus.COMPLETED,
          Kind.PARTIAL: ModuleStatus.PARTIAL, Kind.NOT_RUN: ModuleStatus.SKIPPED_NO_WORK,
          Kind.SUBMITTED: ModuleStatus.UNCERTAIN, Kind.UNCLEAR: ModuleStatus.UNCERTAIN}


def chosen(config):
    """勾上的，按排好的先后。"""
    return [key for key in daily_order.arranged(config) if key in TASKS and config.get(key) is True]


def task_of(daily, key):
    """已经登记的那个任务，用户的设置就在它上面。"""
    return next((task for task in getattr(daily.executor, 'onetime_tasks', None) or ()
                 if type(task).__name__ == TASKS[key]), None)


def go_home(daily, leave=True):
    from src.daily_flow.modules.go_home import HomeRun
    journal = ActionJournal()
    with acquire_window_lease() as lease:
        native = daily.executor.interaction.foreground_input()
        try:
            HomeRun(daily, native, lease, journal, leave).run()
        finally:
            monitors = native.hwnd_window.visible_monitors
            if native in monitors:
                monitors.remove(native)


def result(key, status, note):
    return ModuleResult(IDS[key], status, key, EvidenceLevel.LIVE_PARTIAL, note=note)


def notify_started(task):
    """追加任务自己取得窗口租约并通过待核检查后才通知日常。返回大世界的租约不算。"""
    daily = getattr(task, 'within', None)
    started = getattr(daily, '_extra_started', None)
    if getattr(daily, '_started_extras', None) is not None:
        daily._started_extras.add(type(task).__name__)
    if callable(started):
        started()


def run_one(daily, key, *, task=None):
    """跑一个，返回（结果，还能不能往下做）。"""
    if task is None:
        task = task_of(daily, key)
    if task is None:
        return result(key, ModuleStatus.NOT_IMPLEMENTED, '没有找到这个任务'), True
    task.outcome, task.within = None, daily
    try:
        task.run()
    except Exception as error:
        if type(error).__name__ in ('TaskDisabledException', 'FinishedException'):
            raise       # 用户停了一键日常，或助手正在退出
        if task.outcome is None:
            return result(key, ModuleStatus.FAILED, f'出错：{type(error).__name__}'), False
    finally:
        task.within = None
    ended = task.outcome
    if ended is None:
        return result(key, ModuleStatus.FAILED, '没有得到结果'), False
    status = ModuleStatus.UNCERTAIN if ended.pending else STATUS.get(ended.kind, ModuleStatus.FAILED)
    return result(key, status, redact(ended.reason, 80) if ended.quiet else ended.brief()), status is not ModuleStatus.UNCERTAIN


def stopped(report, locks=()):
    """日常已经停手（F10、手动操作、窗口没恢复、结果不明、没开始）时，后面的不再做。"""
    return bool(report.round_stopped or INTERRUPTIONS.hard_stop
                or (report.pending and (not locks or len(locks) != len(report.locks)))
                or report.overall_status in ('busy', 'not_authorized', 'not_returned', 'timed_out')
                or any(module.status in (ModuleStatus.PENDING, ModuleStatus.NOT_RETURNED, ModuleStatus.UNCERTAIN)
                       for module in report.modules))


def run(daily, report, keys, *, on_progress=None):
    """依次跑 keys，结果接在 report 后面。都做完而且回到了大世界才返回 True。"""
    cb = on_progress if callable(on_progress) else getattr(daily, '_checkpoint_progress', None)
    def _notify(stage, exc=None):
        if callable(cb):
            cb(report, stage, exc)
    # 只接手开跑前就有、到现在仍未核清的记录。补领和足迹补满沿用原来的停手条件。
    locks = {k: r for k, r in (report.initial_locks or {}).items() if r.file_name in report.locks}
    first, halt, quiet = report.overall_status, STOPPED if stopped(report, locks) else '', True
    journal = getattr(daily, 'checkpoint_journal', None) if report.initial_locks is not None else None

    def changed():
        return journal is not None and (journal.has_pending() or journal.orchestration_locks() != locks)

    def back(when):
        try:
            go_home(daily, quiet and not locks)
            return ''
        except RuntimeError as error:
            report.returned_home = report.returned_menu = False
            if locks and str(error) == UNCLAIMED:
                report.lock_note += '。' + UNCLAIMED
            return f'{when}没有回到大世界：{error}'

    found = None
    for key in keys:
        daily.check_runtime()
        if not halt and changed():
            report.pending, first, halt = True, 'uncertain', STOPPED
        if not halt and locks:
            scope = EXTRA_SCOPES[IDS[key]]
            record = locks.get(scope)
            if not record and getattr(task_of(daily, key), 'will_claim', False):
                record = lock_for(locks, scope) or locks.get(CLAIM_LOCKS.get(IDS[key]))
            if record:
                note = f'{record.title.removesuffix("记录")}有一笔没核清'
                report.modules.append(result(key, ModuleStatus.PENDING, note))
                continue
        if not halt:
            daily_order.begin(daily, IDS[key])
            daily.info_set('当前模块', key)
            halt = back('开始前')
        if halt:
            report.modules.append(result(key, ModuleStatus.PENDING, halt))
            halt = STOPPED
            continue
        report.returned_home, report.returned_menu = None, False     # 之后停在哪，退回大世界时才知道
        found, onward = run_one(daily, key)
        report.modules.append(found)
        if found.status is ModuleStatus.UNCERTAIN:
            report.pending = True
        quiet = found.status is ModuleStatus.COMPLETED
        daily_order.finish(daily)
        _notify('extra_done')
        if not onward or INTERRUPTIONS.hard_stop:
            halt = STOPPED
    if not halt and changed():
        report.pending, first, halt = True, 'uncertain', STOPPED
    if not halt and found:
        halt = back('做完后')
        if not halt:
            report.returned_home, report.returned_menu = True, False
        else:
            found.note += f'；{halt}'       # 它自己的结果留着
            if found.status in (ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK):
                found.status = ModuleStatus.PARTIAL
    mine = {module.status for module in report.modules if module.module_id in daily_order.EXTRAS}
    report.notes[:] = [note for note in report.notes if note != '没有启用任何模块，未执行。']
    if first == 'no_work':      # 日常一项没勾，只跑这几个
        first = 'completed'
    if ModuleStatus.UNCERTAIN in mine:
        report.pending, first = True, 'uncertain'
    elif first == 'completed' and mine - {ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK}:
        first = 'not_returned' if report.returned_home is False else 'partial'
    report.finish(first)
    _notify('extras_done')
    return not halt and found is not None
