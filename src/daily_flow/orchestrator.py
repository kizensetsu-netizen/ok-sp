"""一键日常总调度。只编排已有能力，不实现第二套截图、OCR、输入或任务队列。"""
from dataclasses import replace
from math import isfinite
from typing import Any, Iterable

from src.daily_flow.reconnect import monotonic
from src.daily_flow.actions import (
    ActionGateway,
    LeaseBusy,
    WindowLeaseManager,
    check_task_runtime,
    default_lease_manager,
)
from src.daily_flow.contracts import (
    AUTO_EVIDENCE,
    DailyModule,
    EvidenceLevel,
    ModuleResult,
    ModuleStatus,
)
from src.daily_flow import daily_order
from src.daily_flow.journal import ActionJournal, PendingOperationError, classify_block, list_pending_records, lock_for
from src.daily_flow.journal_parse import BLOCKER, DAILY, LEGACY_ESTATE
from src.daily_flow.report import DailyReport
from src.daily_flow.window_retry import INTERRUPTIONS, MAX_RESUMES, UNCLEAR_INPUT

_MISSING = object()
_AUTH = '自动执行授权'
_TIMEOUT = '总超时（秒）'
_DONE = (ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK, ModuleStatus.SKIPPED_COOLDOWN)


def _receipts(result: ModuleResult) -> tuple[frozenset, frozenset] | None:
    """模块结果另带的回执身份 (已提交, 已核验)，用于窗口恢复后的计数交接（#105）。

    可选约定，未写入 contracts.py：结果对象若有 `submitted_receipts` 与 `verified_receipts`，
    二者须是该模块本轮至今全部回执的稳定身份（如回执序号）的累计集合，重进后会再次带上已报告过的回执；
    结果的 actions / verified_actions 应等于两集合大小。编排器对这类结果按身份取并集，只在本项最终结果计一次，
    中断那次不先加入总览。目前只有历练（`daily_training.TrainingResult`）提供。
    没有这两项的普通结果走原路径：被打断且真正重进时，先把该次计数加入总览，最终结果再由调用方加一次。
    """
    submitted = getattr(result, 'submitted_receipts', None)
    verified = getattr(result, 'verified_receipts', None)
    if submitted is None or verified is None:
        return None
    return frozenset(submitted), frozenset(verified)


class DailyOrchestrator:
    def __init__(self, task: Any, modules: Iterable[DailyModule], actions: ActionGateway, *,
                 config: dict | None = None, lease_manager: WindowLeaseManager | None = None,
                 clock=monotonic, propagate_exceptions: tuple[type[BaseException], ...] = (),
                 on_progress=None, new_round=None):
        self.task = task
        self.modules = sorted(modules, key=lambda module: module.order)
        self.actions = actions
        self.config = config if config is not None else getattr(task, 'config', {})
        self.lease_manager = lease_manager or default_lease_manager()
        self.clock = clock
        self.propagate_exceptions = propagate_exceptions
        self.on_progress = on_progress
        self.new_round = new_round

    def _kind(self, key) -> str | None:
        """与 ok-script core/config_schema.resolve_config_type 一致：只写 options 的配置同样是下拉。

        照抄而不导入，避免调度层在顶层依赖 OK。
        """
        types = getattr(self.task, 'config_type', None)
        spec = types.get(key) if isinstance(types, dict) else None
        if not isinstance(spec, dict):
            return None
        if spec.get('type'):
            return spec['type']
        if 'buttons' in spec or 'callback' in spec:
            return 'button'
        if 'options' in spec:
            defaults = getattr(self.task, 'default_config', None)
            default = defaults.get(key) if isinstance(defaults, dict) else None
            return 'multi_selection' if isinstance(default, list) else 'drop_down'
        return None

    def _refuse_pending(self, report: DailyReport) -> None:
        """配置无效而整轮拒绝时，已有待核验记录照常提示，不被配置错误掩盖。

        只读判断旧记录的影响范围，不迁移文件。
        """
        journal = self.actions.journal
        if not isinstance(journal, ActionJournal) or journal.kind != DAILY:
            # 回放或替身记录不做迁移，沿用其自身判断。
            if journal.has_pending():
                report.pending = True
                report.notes.append(journal.pending_message())
            return
        blocking, scoped = [], []
        moves = journal.legacy_kind()
        for record in list_pending_records(journal):
            if record.kind == DAILY and moves:
                scoped.append(replace(record, kind=moves))  # 正常运行时会先迁移到该作用域。
            elif record.kind not in (DAILY, LEGACY_ESTATE, BLOCKER) and record.archivable:
                scoped.append(record)
            else:
                blocking.append(record)
        if blocking:
            report.pending = True
            report.notes.append('存在未核验的待核验记录，禁止新的自动输入；请先人工核对：' + '；'.join(
                f'{record.title}（{record.file_name}，{record.status}）' for record in blocking))
        for record in scoped:
            report.notes.append(f'另有{record.title}（{record.file_name}）。{record.scope}')

    def _enabled(self, module: DailyModule) -> bool | None:
        """模块是否启用：True / False；配置格式无效时返回 None（#116）。

        OK 原生界面的开关只写入 True / False，其他值（字符串 "false"、数字、None 等）一律无效，
        不按真假值猜测。未出现的键沿用原约定视为开启。下拉选择类配置（如历练目标）不是开关：
        值在该项选项中即视为启用，是否真正执行由构建模块时的选择校验决定。
        """
        key = getattr(module, 'config_key', getattr(module, 'title', module.module_id))
        value = self.config.get(key, _MISSING)
        if value is _MISSING:
            return True
        if self._kind(key) == 'drop_down':
            # 选项内的值（包括历练的「不刷」）只表示「已配置」；build_modules 不会为「不刷」构建 DailyTraining，
            # 是否真正执行仍由构建模块时的选择校验决定。
            spec = self.task.config_type[key]
            options = spec.get('options')
            valid = isinstance(value, str) and isinstance(options, (list, tuple)) and value in options
            return True if valid else None
        return value if isinstance(value, bool) else None

    def _timeout(self) -> float | None:
        """总超时秒数；0 表示不设整轮时限（缺省同 0）。无效时返回 None（#117）。

        接受非负有限的 int / float，以及能转成这类数的字符串（如 "600"、" 1.5 "）。
        布尔值、None、空白或非法文本、NaN、正负无穷、负数和转换溢出都无效。
        """
        value = self.config.get(_TIMEOUT, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            timeout = float(value)
        except (ValueError, OverflowError):
            return None
        if not isfinite(timeout) or timeout < 0:
            return None
        return timeout

    @staticmethod
    def _evidence(module: DailyModule) -> EvidenceLevel:
        return getattr(module, 'evidence_level', EvidenceLevel.BLOCKED)

    @staticmethod
    def _result(module: DailyModule, status: ModuleStatus, note: str = '',
                evidence: EvidenceLevel | None = None, **fields: Any) -> ModuleResult:
        return ModuleResult(
            module_id=module.module_id,
            title=getattr(module, 'title', ''),
            status=status,
            evidence_level=evidence or DailyOrchestrator._evidence(module),
            note=note,
            **fields,
        )

    def _run_once(self, module: DailyModule, lease, options: dict) -> ModuleResult:
        try:
            result = module.run(self.task, lease, self.actions, **options)
        except Exception as error:
            if self.propagate_exceptions and isinstance(error, self.propagate_exceptions):
                raise
            result = self._result(
                module, ModuleStatus.FAILED,
                f'{type(error).__name__}: {error}', returned_home=False)
        if not isinstance(result, ModuleResult):
            result = self._result(
                module, ModuleStatus.FAILED, '模块返回了无效结果。', returned_home=False)
        return result

    def _run_resumable(self, module: DailyModule, lease, options: dict,
                       report: DailyReport) -> tuple[ModuleResult, bool]:
        """弹窗或失焦打断本步骤时，只读等待窗口恢复，再从本步骤继续。

        已发出的领取或结算留有待核记录时不继续；F10、用户按键或移动鼠标不继续。
        返回 (结果, 是否停止整轮)。手动停止、继续次数用尽和等待失败都停止整轮：
        调用方不再走通用恢复，也不执行后续模块。普通失败保持原有处理。
        """
        wait = getattr(self.task, 'wait_window_ready', None)
        resumes = 0
        seen = None  # 已出现过的回执身份 (提交, 核验)；只有带回执身份的模块（历练）才会有。
        while True:
            INTERRUPTIONS.clear()
            result = self._run_once(module, lease, options)
            own = (result.actions, result.verified_actions)
            receipts = _receipts(result)
            if receipts is not None:
                seen = receipts if seen is None else (seen[0] | receipts[0], seen[1] | receipts[1])
            if seen is not None:
                # 重进时模块会再次带上中断前的同一批回执：按身份取并集，只在本项最终结果里计一次。
                extra = own if receipts is None else (0, 0)
                result.actions = extra[0] + len(seen[0])
                result.verified_actions = extra[1] + len(seen[1])
            reason = INTERRUPTIONS.blocked
            if INTERRUPTIONS.hard_stop is not None:
                # 本轮已发生的手动停止信号不能被之后的检查替代，即使 F10 已松开。
                report.notes.append(f'「{module.title}」：{INTERRUPTIONS.hard_stop}，停止整轮自动输入。')
                if INTERRUPTIONS.hard_stop == UNCLEAR_INPUT and result.status in _DONE:
                    result.status = ModuleStatus.UNCONFIRMED  # 有操作结果不明，不能算完成
                return result, True
            if (not INTERRUPTIONS.resumable() or result.status in _DONE
                    or result.status is ModuleStatus.UNCERTAIN or not callable(wait)
                    or getattr(self.actions.journal, "filed", False) is True
                    or self.actions.journal.has_pending() or self.actions.expired()):
                return result, False
            if resumes >= MAX_RESUMES:
                report.notes.append(f'「{module.title}」多次被窗口遮挡或失焦打断，停止整轮自动输入。')
                return result, True
            resumes += 1
            if hasattr(self.task, 'info_set'):
                self.task.info_set('窗口打断', f'「{module.title}」：{reason}，等待窗口恢复')
            daily_order.waiting(self.task, reason)
            ready = wait(lease, self.actions)
            daily_order.waiting(self.task)
            if (not ready or self.actions.journal.has_pending() or self.actions.expired()):
                result.note = (result.note + '；' if result.note else '') + '窗口持续遮挡或失焦，未继续输入'
                report.notes.append(f'「{module.title}」被打断后窗口未恢复，停止后续自动输入。')
                return result, True
            # 只有真正再进入一次时才把被打断那次计入报告；否则由调用方按最终结果计一次。
            # 带回执身份的计数已并入之后的结果，这里不再先加，避免同一回执计两次（#105）。
            if receipts is None:
                report.action_count += own[0]
                report.verified_count += own[1]
            report.notes.append(f'「{module.title}」被打断（{reason}），窗口恢复后从该项继续（第 {resumes} 次）。')

    def run(self) -> DailyReport:
        report = DailyReport.create()
        switches = [(module, self._enabled(module)) for module in self.modules]
        enabled = [module for module, on in switches if on is True]
        daily_order.follow(self.task, report, enabled)  # 任务页边跑边显示逐项结果
        invalid = [module for module, on in switches if on is None]
        authorized = self.config.get(_AUTH, False)

        # 只有真正的 True 才算授权；格式无效的授权或模块开关整轮不取租约、不调用模块（#116）。
        if authorized is not True and authorized is not False:
            note = f'自动执行授权设置无效（{type(authorized).__name__}），未发送任何输入。'
            report.notes.append(f'{note}请在设置中重新确认授权开关。')
            self._refuse_pending(report)
            for module, on in switches:
                if on is not False:
                    report.modules.append(self._result(module, ModuleStatus.NOT_AUTHORIZED, note))
            return report.finish('not_authorized')

        if authorized is not True:
            for module in enabled:
                report.modules.append(self._result(
                    module, ModuleStatus.NOT_AUTHORIZED,
                    '未确认自动执行授权，未发送任何输入。'))
            report.notes.append('未确认自动执行授权；只读诊断请使用原有独立入口。')
            return report.finish('not_authorized')

        if invalid:
            names = '、'.join(f'「{getattr(module, "title", module.module_id)}」' for module in invalid)
            report.notes.append(f'{names}开关设置无效（应为开或关），整轮未执行；请在设置中重新切换该项。')
            self._refuse_pending(report)
            for module, on in switches:
                if on is not False:
                    report.modules.append(self._result(
                        module, ModuleStatus.NOT_AUTHORIZED,
                        '开关设置无效，未发送任何输入。' if on is None else '其他开关设置无效，未执行。'))
            return report.finish('not_authorized')

        # 在查待核验记录之前校验：has_pending 会迁移旧咖啡或红藤记录，拒绝路径须只读。
        # 没有启用模块时沿用原路径（查待核验记录或 no_work），与 main 一致。
        timeout = self._timeout()
        if timeout is None and enabled:
            value = self.config.get(_TIMEOUT)
            # 超长整数的 repr 会触发 Python 的位数上限，只显示短值。
            short = (isinstance(value, float) or (isinstance(value, str) and len(value) <= 16)
                     or (type(value) is int and abs(value) < 10 ** 9))
            shown = repr(value) if short else type(value).__name__
            report.notes.append(f'{_TIMEOUT}设置无效（{shown}），未取输入租约、未执行任何模块；请重新填写秒数。')
            self._refuse_pending(report)
            for module in enabled:
                report.modules.append(self._result(module, ModuleStatus.PENDING, '总超时设置无效，未执行。'))
            return report.finish('failed')

        root = self.actions.journal
        real = isinstance(root, ActionJournal) and root.kind == DAILY
        restart = real and (root.auto_file is True if self.new_round is None else self.new_round)
        # 迁移前固定候选；即使旧版总记录可迁移，也不能在这次启动时自动归档它。
        candidates = root.scoped_records() if restart and not root.path.exists() else {}
        if root.has_pending():
            message = root.pending_message()
            blocked_file = classify_block(message).file_name
            for module in enabled:
                hint = getattr(module, 'pending_hint', '')
                if hint and isinstance(root, ActionJournal) and root.for_module(module.module_id).path.name == blocked_file:
                    report.pending_hint = hint
                report.modules.append(self._result(module, ModuleStatus.UNCERTAIN, message))
            report.pending = True
            report.notes.append(message)
            return report.finish('uncertain')

        def records():
            return root.orchestration_locks() if isinstance(root, ActionJournal) else {}

        locks = records()
        previous = locks.copy()
        report.initial_locks = locks.copy() if isinstance(root, ActionJournal) else None

        def locked(module):
            return lock_for(locks, module.module_id)

        def can_review(module, record):
            check = getattr(module, 'can_review', None)
            return callable(check) and bool(check(root, record))

        try:
            lease = self.lease_manager.acquire()
        except LeaseBusy as error:
            report.notes.append(str(error))
            return report.finish('busy')

        def _notify(stage, exc=None):
            if callable(self.on_progress):
                self.on_progress(report, stage, exc)

        try:
            if restart:
                INTERRUPTIONS.clear()
                reviewers = {m.module_id for m in enabled if callable(getattr(m, 'check_pending', None))}
                immediate = {k: r for k, r in candidates.items() if k not in reviewers}
                for record in root.file_previous(lease, immediate):
                    report.notes.append(record.restart_note)
                    locks.pop(record.kind, None)
                if root.has_pending() or records() != locks:
                    report.pending = True
                    report.notes.append(root.pending_message() or '待核验记录与本次回执不匹配，保留原记录。')
                    return report.finish('uncertain')
                previous = {k: r for k, r in locks.items() if k in reviewers}
                report.initial_locks = locks.copy()
            if not enabled:
                INTERRUPTIONS.clear()
                report.notes.append('没有启用任何模块，未执行。')
                if locks:
                    report.locked(locks.values())
                    return report.finish('uncertain')
                return report.finish('no_work')
            _notify('acquired')
            # 整轮只在这里算一次截止时间；窗口恢复后重进同一步骤沿用它，不重新计时。
            deadline = self.clock() + timeout if timeout > 0 else None
            self.actions.deadline = deadline
            self.actions.clock = self.clock
            auto_file = isinstance(root, ActionJournal) and root.auto_file is True
            stopped = timed_out = False
            continued = False
            handed = ''  # 上一项留下的共用页面，只交给紧接着的这一项
            for index, module in enumerate(enabled):
                check_task_runtime(self.task)
                if stopped:
                    report.modules.append(self._result(
                        module, ModuleStatus.PENDING, '前序步骤停止，未执行。'))
                    continue
                start = getattr(self.task, 'start_daily', None)
                if (index == 0 and callable(start) and not self.actions.expired()
                        and self._evidence(module) in AUTO_EVIDENCE):
                    INTERRUPTIONS.clear()
                    try:
                        start(lease, self.actions, locks, lambda: records() == locks)
                    except Exception as error:
                        if isinstance(error, self.propagate_exceptions):
                            raise
                        # 退页不成功就交给首项自己识别。待核记录仍在下面复查。
                    if INTERRUPTIONS.hard_stop is not None:
                        report.modules.append(self._result(
                            module, ModuleStatus.FAILED, INTERRUPTIONS.hard_stop, returned_home=False))
                        stopped = True
                        continue
                record = previous.get(module.module_id)
                check = getattr(module, 'check_pending', None)
                unchecked = False
                # 只允许本项核对开跑前已有的记录。归档后仍要核对其余记录，不能接纳被换过的文件。
                if (record and record == locks.get(module.module_id) and callable(check)
                        and self._evidence(module) in AUTO_EVIDENCE and not self.actions.expired()
                        and not root.has_pending() and records() == locks):
                    INTERRUPTIONS.clear()
                    try:
                        reviewing = can_review(module, record)
                        decision = check(self.task, lease, self.actions, record, report.notes.append)
                        unchecked = decision is False
                        if decision is True:
                            del locks[record.kind]
                            report.rechecked |= reviewing
                    except Exception as error:
                        if self.propagate_exceptions and isinstance(error, self.propagate_exceptions):
                            raise
                        stopped = True
                # 只收走本轮开始时交给专门核对的原件。核对异常或中途换件一律停手。
                if (restart and unchecked and record == candidates.get(record.kind)
                        and not stopped and self._evidence(module) in AUTO_EVIDENCE and not self.actions.expired()
                        and not root.has_pending() and records() == locks):
                    for filed in root.file_previous(lease, {record.kind: record}):
                        del locks[filed.kind]
                        report.notes.append(filed.restart_note)
                if record and record.kind not in locks and report.initial_locks is not None:
                    report.initial_locks.pop(record.kind, None)
                    previous.pop(record.kind, None)
                if root.has_pending() or records() != locks:
                    message = root.pending_message() or '待核验记录与本次回执不匹配，保留原记录。'
                    report.pending = True
                    stopped = True
                    report.modules.append(self._result(
                        module, ModuleStatus.UNCERTAIN, message))
                    report.notes.append(message)
                    continue
                if record := locked(module):
                    hint = getattr(module, 'pending_hint', '')
                    if hint:
                        report.notes.append(record.check_hint())
                        if len(locks) == 1:
                            report.pending_hint = hint
                    note = hint or f'{record.title}待核验（{record.file_name}）。{record.scope}'
                    report.modules.append(self._result(
                        module, ModuleStatus.SKIPPED_PENDING, note))
                    continue
                if deadline is not None and self.clock() >= deadline:
                    stopped = timed_out = True
                    report.modules.append(self._result(
                        module, ModuleStatus.PENDING, '超过总超时，未执行。'))
                    report.notes.append(f'超过总超时，未开始「{module.title}」。')
                    continue

                evidence = self._evidence(module)
                if evidence not in AUTO_EVIDENCE:
                    report.modules.append(self._result(
                        module, ModuleStatus.NOT_IMPLEMENTED,
                        f'尚未完成实机自动闭环（{evidence.value}），禁止自动输入。',
                        evidence=evidence))
                    continue

                if module.module_id in report.unconfirmed_modules:
                    continue
                if hasattr(self.task, 'info_set'):
                    self.task.info_set('当前模块', module.title)
                daily_order.begin(self.task, module)
                following = next((m for m in enabled[index+1:] if not locked(m)), None)
                # 菜单型模块不必把“结束”定义成大世界：最后一项也可以停在已确认的
                # 主菜单，下一次一键日常直接从同一菜单继续。只有后续模块确实
                # 支持菜单入口时才把交接意图传给它；不支持的项目仍各自回主界面。
                keep_menu = (getattr(module, 'supports_menu', False) is True
                             and (following is None or (
                                 getattr(following, 'supports_menu', False) is True
                                 and self._evidence(following) in AUTO_EVIDENCE)))
                # 两项挨着、在同一个页面里做时，前一项做完留在那里，后一项用新画面确认后接着做。
                # 中间隔着别的项目，或后一项被锁定、不能执行时，照常各自回大世界。
                neighbour = enabled[index+1] if index + 1 < len(enabled) else None
                shared = getattr(module, 'shared_page', '')
                keep_page = bool(shared and neighbour is not None and not locked(neighbour)
                                 and getattr(neighbour, 'shared_page', '') == shared
                                 and self._evidence(neighbour) in AUTO_EVIDENCE)
                options = {name: value for name, value in (
                    ('keep_menu', keep_menu), ('keep_page', keep_page), ('start_page', handed)) if value}
                handed = ''
                scope = root.for_module(module.module_id) if isinstance(root, ActionJournal) else root
                before = root.scoped_records() if auto_file else None
                self.actions.journal = scope
                result, stop_round = self._run_resumable(module, lease, options, report)
                self.actions.journal = root
                # 仅进入识别逻辑不能证明继续执行。只读完成与真正派发的动作都算进展。
                if locks and (result.status in _DONE or result.actions > 0 or result.verified_actions > 0):
                    continued = True
                # 只接受本项刚写的那一笔。文件被换、消失或另有新记录时，不推断归属。
                paid = auto_file and scope is not root and scope.resource_claim()
                if (auto_file and scope is not root and scope._written and not stop_round
                        and INTERRUPTIONS.hard_stop is None and INTERRUPTIONS.blocked is None
                        and not self.actions.expired() and not root.has_pending()):
                    # 历练和周本在扣费未核实时先退出玩法。只读复核两帧，不允许退出或重发。
                    recover = getattr(self.task, 'recover_daily', None)
                    if paid and not (result.returned_home or result.returned_menu) and callable(recover):
                        try:
                            page = recover(following or module, lease, self.actions)
                        except Exception as error:
                            if self.propagate_exceptions and isinstance(error, self.propagate_exceptions):
                                raise
                            page = None
                        result.returned_home = page == 'home'
                        result.returned_menu = page == 'menu' and keep_menu
                    if (result.returned_home is True or result.returned_menu is True) and not self.actions.expired():
                        scope.file_unverified(lease, before=before, shared=getattr(self.task, 'shared_budget', None))
                if paid and not scope.filed:
                    stop_round = True
                current = records()
                if (auto_file and current == locks and not root.has_pending()
                        and not scope._written and scope.filed):
                    result.status = ModuleStatus.PARTIAL
                    result.note = result.note.replace('已保留待核记录', '本轮不重试').replace('已保留待核验记录', '本轮不重试')
                    result.note = '结果未确认，已自动留档' + ('；' + result.note if result.note else '')
                    report.mark_unconfirmed(module.module_id)
                    report.notes.append(f'{module.title} 结果未确认，跳过本项，不计为成功。'
                                        f'留档结果：{scope.filed_result.result_name}。')
                own = current.get(module.module_id)
                if current != locks or (scope is not root and scope._written):
                    result.status = ModuleStatus.UNCERTAIN
                    result.returned_home = result.returned_menu = False
                    try:
                        matches = own and own.archivable and scope._read() == scope._written
                    except PendingOperationError:
                        matches = False
                    if not matches or current != {**locks, own.kind: own}:
                        stop_round = True
                    else:
                        result.note += f'；已锁定本项（{own.file_name}）'
                        locks = current

                # 模块已经用新画面确认停在主菜单时，不因为“本项部分完成”就把
                # 交接降级成回大世界。失败仍按既有恢复流程处理；结果不明由下面的
                # UNCERTAIN 分支硬停，有待核记录、失焦、超时在上方先行拦截。
                # 仅导航且未提交时，操作未确认与已经复核主菜单可以同时成立。
                menu_verified = (result.status is ModuleStatus.UNCONFIRMED and result.navigation_only
                                 and not result.actions and not result.verified_actions)
                if result.returned_menu and not (keep_menu and (menu_verified or result.status in (
                        ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK, ModuleStatus.PARTIAL))):
                    result.returned_menu = False
                    result.returned_home = False
                # 共用页面只在顺利做完时交接，其余情况按没有回到大世界处理。
                if result.returned_page:
                    result.returned_home = False
                    if keep_page and result.returned_page == shared and result.status in _DONE:
                        handed = shared
                    else:
                        result.returned_page = ''
                can_follow = next((m for m in enabled[index+1:] if not locked(m) and self._evidence(m) in AUTO_EVIDENCE), None)
                recover = getattr(self.task, 'recover_daily', None)
                halt = (not (paid and scope.filed) and getattr(module, 'halt_on_failure', False) is True
                        and result.status in (ModuleStatus.FAILED, ModuleStatus.PARTIAL,
                                              ModuleStatus.UNCONFIRMED, ModuleStatus.NOT_RETURNED,
                                              ModuleStatus.UNCERTAIN, ModuleStatus.NOT_IMPLEMENTED,
                                              ModuleStatus.NOT_AUTHORIZED))
                navigation_only = not own and result.navigation_only and not result.verified_actions
                if ((can_follow is not None or navigation_only) and callable(recover) and not stop_round and not halt
                        and (own or result.status in (ModuleStatus.FAILED, ModuleStatus.PARTIAL,
                                              ModuleStatus.UNCONFIRMED, ModuleStatus.NOT_RETURNED,
                                              ModuleStatus.NOT_AUTHORIZED, ModuleStatus.NOT_IMPLEMENTED))
                        and result.returned_home is not True and not result.returned_menu
                        and not self.actions.journal.has_pending() and not self.actions.expired()):
                    try:
                        exit_page = getattr(module, 'pending_exit_page', None) if own else None
                        options = dict(exit_page=exit_page, pending=own) if exit_page else {}
                        if navigation_only:
                            # 原有的分项锁仍只挡相关项目。返回途中记录有任何变化就停手。
                            options['can_return'] = lambda: records() == locks
                        resume = recover(can_follow, lease, self.actions, **options)
                    except Exception as error:
                        if self.propagate_exceptions and isinstance(error, self.propagate_exceptions):
                            raise
                        resume = None
                    menu_ok = can_follow is None or getattr(can_follow, 'supports_menu', False)
                    if (not self.actions.journal.has_pending() and not self.actions.expired()
                            and INTERRUPTIONS.hard_stop is None and records() == locks
                            and (resume == 'home' or (resume == 'menu' and menu_ok))):
                        result.returned_home = resume == 'home'
                        result.returned_menu = resume == 'menu'
                        if result.status is ModuleStatus.NOT_RETURNED:
                            result.status = ModuleStatus.PARTIAL if result.verified_actions else ModuleStatus.FAILED
                        if can_follow is not None:
                            report.notes.append(f'{result.display_name()} 未完成；已确认可继续下一项。')
                report.modules.append(result)
                daily_order.finish(self.task)
                report.action_count += result.actions
                report.verified_count += result.verified_actions
                if result.status is ModuleStatus.UNCERTAIN:
                    report.pending = True
                    if own and not stop_round and (result.returned_home or result.returned_menu):
                        _notify('module_done')
                        continue
                    stopped = True
                    if not own or can_follow:
                        report.notes.append(f'{result.display_name()} 结果不明，停止后续自动输入。')
                elif halt:
                    # 模块声明失败即硬停（例如周本已点击开战但战后未确认）：即使本项已回到
                    # 主界面、也不走上面的 recover 恢复续跑，后续模块全部保持未执行。
                    stopped = True
                    report.notes.append(
                        f'{result.display_name()} 未完成，按该模块要求停止后续自动输入。')
                elif result.returned_home is not True and not result.returned_menu and not handed:
                    stopped = True
                    report.notes.append(
                        f'{result.display_name()} 未确认返回主界面，停止后续自动模块。')
                elif stop_round:
                    # 手动停止、继续次数用尽或窗口未恢复：即使本项已回到主界面，也不继续后续模块。
                    stopped = True
                _notify('module_done')

            if self.actions.journal.has_pending():
                report.pending = True
            elif locks and records() == locks:
                report.locked(locks.values(), continued)
                waiting = {m.module_id for m in enabled if m.module_id in locks and can_review(m, locks[m.module_id])}
                if waiting == locks.keys():
                    report.review_later()

            if report.pending:
                status = 'uncertain'
            elif any(result.status is ModuleStatus.NOT_RETURNED
                     or (result.status not in {
                         ModuleStatus.NOT_IMPLEMENTED, ModuleStatus.PENDING, ModuleStatus.NOT_AUTHORIZED}
                         and result.returned_home is not True and not result.returned_menu
                         and not result.returned_page)
                     for result in report.modules):
                status = 'not_returned'
            elif timed_out:
                status = "timed_out"
            elif any(result.status is ModuleStatus.FAILED for result in report.modules):
                status = 'failed'
            elif any(result.status is ModuleStatus.UNCONFIRMED for result in report.modules):
                status = 'unconfirmed'
            elif any(result.status is ModuleStatus.NOT_AUTHORIZED for result in report.modules):
                progressed = report.verified_count > 0 or any(
                    result.status is ModuleStatus.COMPLETED for result in report.modules)
                status = 'partial' if progressed else 'not_authorized'
            elif all(result.status in (ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK,
                                       ModuleStatus.SKIPPED_COOLDOWN) for result in report.modules):
                status = 'completed'
            else:
                status = 'partial'

            ends = [(result.returned_home, result.returned_menu) for result in report.modules
                    if result.returned_home is not None or result.returned_menu]
            report.returned_home = ends[-1][0] if ends else None
            report.returned_menu = bool(ends and ends[-1][1])
            # 末项停止时没有后续 PENDING 行。把停手决定交给追加任务，交接时再核对整轮时限。
            report.round_stopped = stopped or self.actions.expired()
            report.finish(status)
            _notify('orchestrator_done')
            return report
        except BaseException as exc:
            _notify('interrupted', exc)
            raise
        finally:
            self.actions.journal = root
            lease.release()
