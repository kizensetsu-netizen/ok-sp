"""一键日常做完以后，接着跑勾上的单独任务。

每个任务照它自己的设置、检查和停手条件跑，和单独点「运行」一样。这里只管三件事：先后、上一个做完退回大世界、
还能不能往下做。按住 F10、动了键鼠、窗口没有恢复、记录异常，或者没能退回大世界，后面的都不再做。
某一个自己没做成（例如没认出页面），只要能退回大世界，就接着做下一个。"""
from src.daily_flow import daily_order
from src.daily_flow.actions import ActionGateway, acquire_window_lease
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


def notify_started(task, journal=None):
    """追加任务自己取得窗口租约并通过待核检查后才通知日常。返回大世界的租约不算。"""
    daily = getattr(task, 'within', None)
    if daily is not None:
        daily._extra_scope = journal
    started = getattr(daily, '_extra_started', None)
    if getattr(daily, '_started_extras', None) is not None:
        daily._started_extras.add(type(task).__name__)
    if callable(started):
        started()


def _window_ready(daily):
    """操作与读图可能各自重试。交接时仍有遮挡标记，只读等待窗口稳定，不重发动作。"""
    if INTERRUPTIONS.hard_stop:
        return False
    if not INTERRUPTIONS.blocked:
        return True
    wait = getattr(daily, 'wait_window_ready', None)
    if not callable(wait):
        return False
    token = INTERRUPTIONS.block_token
    journal = getattr(daily, 'checkpoint_journal', None) or ActionJournal()
    try:
        with acquire_window_lease() as lease:
            INTERRUPTIONS.consume_reclaim()  # 交接时不再拉回前台
            if not wait(lease, ActionGateway(daily, journal)):
                return False
    except RuntimeError:
        return False
    if INTERRUPTIONS.hard_stop or token is not INTERRUPTIONS.block_token:
        return False
    INTERRUPTIONS.clear_block()
    return True


def _after_unclear(daily, found, report, journal, before, pending):
    """只把本项新写的原件留档。没有提交记录的识别失败也必须先确认大世界。"""
    scope = getattr(daily, '_extra_scope', None)
    if not _window_ready(daily):
        return False
    current = journal.scoped_records() if journal is not None else {}
    if journal is not None and journal.has_pending():
        return False
    if any(current.get(k) != record for k, record in before.items()):
        return False
    owner = EXTRA_SCOPES.get(found.module_id)
    local = {'vine': 'vine_shop', 'hotel': 'hotel_refresh'}.get(owner)
    added = current.keys() - before.keys()
    if added - {owner, local} or any(not current[k].archivable for k in added):
        return False
    # 局内购物、刷新原样保留。与领奖同时出现时，它们也必须通过留档前的原件复核。
    claim = owner in added
    if claim:
        if not journal.auto_file or scope is None or scope.kind != owner or not scope.resource_claim():
            return False
    elif getattr(scope, '_written', None) or (pending and not added):
        return False
    leave = False
    if claim and owner == 'coffee':
        from src.daily_flow.modules.coffee_reward import paid_exit
        leave = paid_exit
    elif owner == 'vine' and added:
        # 购物未确认也会打完本局。HomeRun 还会排除领取、跳过和重复按钮，只退出一次。
        from src.daily_flow.modules.go_home import leave_button
        leave = leave_button
    try:
        if claim:
            scope._read()  # 对照本任务写入的原件，已经被替换时连返回动作也不做。
        go_home(daily, leave)
        if not _window_ready(daily):
            return False
        if journal is not None and (journal.has_pending() or journal.scoped_records() != current):
            return False
        if claim:
            with acquire_window_lease() as lease:
                scope.auto_file = True
                retained = {k: v for k, v in current.items() if k != owner}
                if not scope.file_unverified(lease, before=retained, shared=getattr(daily, 'shared_budget', None)):
                    return False
    except RuntimeError as error:
        found.note += f'；返回复核未完成：{error}'
        return False
    found.status = ModuleStatus.PARTIAL
    found.returned_home = True
    kept = '局内记录已保留，' if local in added else ''
    found.note = '结果未确认，' + ('领奖已自动留档，' if claim else '') + kept + '本轮不重试，已回到大世界'
    report.mark_unconfirmed(found.module_id)
    report.notes.append(f'{found.title}：{found.note}。')
    return True


def run_one(daily, key, *, task=None, report=None):
    """跑一个，返回（结果，还能不能往下做）。"""
    if task is None:
        task = task_of(daily, key)
    if task is None:
        return result(key, ModuleStatus.NOT_IMPLEMENTED, '没有找到这个任务'), True
    journal = getattr(daily, 'checkpoint_journal', None)
    before = journal.scoped_records() if journal is not None else {}
    daily._extra_scope = None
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
    found = result(key, status, redact(ended.reason, 80) if ended.quiet else ended.brief())
    onward = ended.kind not in (Kind.FOCUS, Kind.TAKEOVER) and _window_ready(daily)
    if status is ModuleStatus.UNCERTAIN:
        onward = onward and report is not None and _after_unclear(daily, found, report, journal, before, ended.pending)
    return found, onward


def stopped(report, locks=(), *, daily=None):
    """日常已经停手（F10、手动操作、窗口没恢复、结果不明、没开始）时，后面的不再做。"""
    return bool(report.round_stopped or not _window_ready(daily)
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
    first, halt, quiet = report.overall_status, STOPPED if stopped(report, locks, daily=daily) else '', True
    journal = getattr(daily, 'checkpoint_journal', None) if report.initial_locks is not None else None

    def changed():
        return journal is not None and (journal.has_pending() or journal.orchestration_locks() != locks)

    def back(when):
        try:
            go_home(daily, quiet and not locks)
            return '' if _window_ready(daily) else STOPPED
        except RuntimeError as error:
            report.returned_home = report.returned_menu = False
            if locks and str(error) == UNCLAIMED:
                report.lock_note += '。' + UNCLAIMED
            return f'{when}没有回到大世界：{error}'

    found = None
    for key in keys:
        daily.check_runtime()
        if IDS[key] in report.unconfirmed_modules:
            continue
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
        found, onward = run_one(daily, key, report=report)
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
        halt = '' if found.returned_home else back('做完后')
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
