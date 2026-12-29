"""统一执行报告。默认不含邮件正文、原始 OCR 或截图。"""
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
import json
from pathlib import Path
import re
import secrets

from src.daily_flow.menu import TODO_LOCKED
from src.daily import DONE, UNKNOWN, Item, Observation
from src.daily_flow.contracts import ModuleResult, ModuleStatus
from src.daily_flow.daily_catalog import EXTRAS, WEEKLY_FULL
from src.daily_flow.failure import (GLOBAL_PENDING_ACTION, NO_RECORD_DAILY, PENDING_ACTION, PENDING_KINDS, RETURN_HOME, SETTINGS,
                                    TOTAL_TIMEOUT, UNCLEAR_ACTION, Failure, Kind, ResultView, note_cause, redact,
                                    safe_note, stop_cause, with_claims)
from src.daily_flow.journal import BLOCKED, classify_block
from src.daily_flow.window_retry import MAX_RESUMES

# 原生任务页逐项展示。只换说法，不改模块状态或核验口径。
DONE_GROUP, SKIPPED, NOT_STARTED, TO_VERIFY, UNFINISHED = '已完成', '已跳过', '未开始', '待核验', '未完成'
GROUPS = (DONE_GROUP, SKIPPED, NOT_STARTED, TO_VERIFY, UNFINISHED)
_LABELS = {
    ModuleStatus.COMPLETED: (DONE_GROUP, '已完成'),
    ModuleStatus.SKIPPED_NO_WORK: (SKIPPED, '已跳过（无可领）'),
    ModuleStatus.SKIPPED_COOLDOWN: (SKIPPED, '已跳过（冷却中）'),
    ModuleStatus.SKIPPED_PENDING: (SKIPPED, '已跳过'),
    ModuleStatus.NOT_AUTHORIZED: (SKIPPED, '已跳过（未授权）'),
    ModuleStatus.NOT_IMPLEMENTED: (SKIPPED, '已跳过（缺少适配）'),
    ModuleStatus.PENDING: (NOT_STARTED, '未开始'),
    ModuleStatus.UNCERTAIN: (TO_VERIFY, '待核验（结果不明）'),
    ModuleStatus.UNCONFIRMED: (TO_VERIFY, '待核验（结果未确认）'),
    ModuleStatus.PARTIAL: (UNFINISHED, '未完成（部分完成）'),
    ModuleStatus.NOT_RETURNED: (UNFINISHED, '未完成（未确认返回）'),
    ModuleStatus.FAILED: (UNFINISHED, '失败'),
}
RESULT_PREFIX = '结果 · '
RESULT_COUNTS = '结果统计'
_REASON_LIMIT = 80
_OPERATION = re.compile(r'操作=([A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+)')
_TIME = re.compile(r'时间=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:\d{2}|Z)?)')
_RECORD = re.compile(r'(?:待核文件=|记录文件 )(\S+?)(?:（|\s|$)')
_FILE_NAME = re.compile(r'[A-Za-z0-9_.-]+')
PENDING_ROW = '上轮操作待核验'


def pending_summary(text: str) -> str | None:
    """待核验记录提示只留操作名、时间和记录文件名，不带本机路径或预期说明。"""
    text = text or ''
    if text.startswith('存在旧的 estate-pending.txt'):
        return '存在旧的地产待核验记录，请人工核对并归档 · 记录文件 estate-pending.txt'
    if '待核文件=' not in text and not ('未核验' in text and '记录文件 ' in text):
        return None
    parts = _safe_parts(text)
    if '无法读取' in text or '格式异常' in text:
        parts.append('记录无法读取，原样保留')
    head = '咖啡工坊领奖记录未核验' if text.startswith('存在未核验的咖啡工坊') else '存在未核验的操作记录'
    return head + '，请人工核对：' + ' · '.join(parts or ['详情见记录文件'])


def _safe_parts(text: str) -> list[str]:
    parts = []
    operation, created, record = _OPERATION.search(text), _TIME.search(text), _RECORD.search(text)
    if operation:
        parts.append('操作 ' + operation.group(1))
    if created:
        parts.append('时间 ' + created.group(1))
    if record:
        name = re.split(r'[\\/]', record.group(1))[-1]
        if _FILE_NAME.fullmatch(name):
            parts.append('记录文件 ' + name)
    return parts


def record_summary(record) -> str:
    """待核验记录管理窗口的一行摘要，与 pending_summary 同一套过滤：只留操作名、时间和记录文件名。"""
    # 文件名和操作名放在时间前，记录里伪造的「待核文件=」「操作=」不会先被匹配。
    detail = [f'待核文件={record.file_name}',
              f'操作={record.operation}' if record.operation else '',
              f'时间={record.created_at}' if record.created_at else '']
    return ' · '.join(_safe_parts(' '.join(part for part in detail if part)))


def _clean(text: str, limit: int | None = _REASON_LIMIT) -> str:
    try:
        return _clean_text(text, limit)
    except Exception as error:  # 展示代码出错时不显示原文，也不影响保存和其他项目（#149）
        return f'说明无法显示（{type(error).__name__}）'


def _clean_text(text: str, limit: int | None) -> str:
    pending = pending_summary(text)
    if pending:  # 记录提示整段改写，不截断时间。
        return pending
    parts = []
    # 「类型: 原文」只留已知固定原文或类型名，原文可能带识别文字或路径（#149）。
    for part in re.split(r'[；;\n]+', safe_note(text)):
        part = part.strip().replace('@', '＠')
        if not part:
            continue
        if part not in parts:
            parts.append(part)
    text = '；'.join(parts)
    return text if limit is None or len(text) <= limit else text[:limit - 1] + '…'


def status_label(result: ModuleResult) -> tuple[str, str]:
    """返回 (分组, 中文状态)。中途状态说明本项被打断，按未完成展示。"""
    if result.status is ModuleStatus.PENDING and result.note.endswith('有一笔没核清'):
        return NOT_STARTED, '没开始'
    if result.status is ModuleStatus.SKIPPED_NO_WORK and TODO_LOCKED in result.note:
        return SKIPPED, '已跳过（未解锁）'
    return _LABELS.get(result.status, (UNFINISHED, '未完成（已中断）'))


def display_reason(result: ModuleResult) -> str:
    return _clean(result.note) or ('已核验' if result.status is ModuleStatus.COMPLETED else '未给出原因')


def final_modules(modules: list[ModuleResult]) -> list[ModuleResult]:
    """同一模块只保留最后一次结果，位置按首次出现。"""
    latest: dict[str, ModuleResult] = {}
    for module in modules:
        latest[module.module_id] = module
    return list(latest.values())


def blocked_by_previous(report: 'DailyReport') -> str | None:
    """整轮开始前被上轮待核验记录拦下时，返回安全的记录摘要。

    编排器此时给每个启用项写同一份 UNCERTAIN（说明即记录提示，没有动作），并把提示作为第一条备注。
    本轮真实提交后结果不明的项目带动作或不同说明，不归入此类。构建期跳过的项目不影响判断。
    """
    if not (report.pending and report.notes and report.action_count == 0):
        return None
    summary = pending_summary(report.notes[0])
    if summary is None:
        return None
    for module in report.modules:
        if module.status is ModuleStatus.NOT_AUTHORIZED:
            continue
        if not (module.status is ModuleStatus.UNCERTAIN and module.note == report.notes[0]
                and module.actions == 0 and module.verified_actions == 0):
            return None
    return summary


def _view(report: 'DailyReport') -> tuple[str | None, list[tuple[ModuleResult, str, str, str]]]:
    blocked = blocked_by_previous(report)
    view = []
    for module in final_modules(report.modules):
        if blocked and module.status is ModuleStatus.UNCERTAIN:
            view.append((module, NOT_STARTED, '未开始', ''))
        else:
            group, label = status_label(module)
            view.append((module, group, label, display_reason(module)))
    return blocked, view


def show_reason(module: ModuleResult) -> bool:
    """行录领到了也要说明纪事已到上限。接着跑的任务要写明怎么结束的。"""
    return (module.status is not ModuleStatus.COMPLETED or module.module_id in EXTRAS
            or (module.module_id == 'detective' and WEEKLY_FULL in module.note))


def result_rows(report: 'DailyReport') -> list[tuple[str, str]]:
    """任务页逐项展示的 (键, 值)。"""
    blocked, view = _view(report)
    counts = {group: 0 for group in GROUPS}
    rows = [(PENDING_ROW, report.pending_hint or blocked)] if blocked else []
    locked = []
    for module, group, label, reason in view:
        counts[group] += 1
        if label == '已跳过（未解锁）':
            locked.append(module.display_name())
            continue
        value = f'{label}：{reason}' if reason and show_reason(module) else label
        if report.waiting_review and module.status in (ModuleStatus.SKIPPED_PENDING, ModuleStatus.UNCERTAIN):
            value = f'{label}，{REVIEW_LATER}'
        rows.append((RESULT_PREFIX + module.display_name(), value))
    if locked:
        rows.append((RESULT_PREFIX + '、'.join(locked), '已跳过：' + TODO_LOCKED))
    total = ' · '.join(f'{group} {counts[group]}' for group in GROUPS) if view else '本轮没有项目结果'
    if blocked:
        total += '；上轮操作待核验 1'
    elif report.locks:
        # 分项记录可能来自未勾选的玩法，不能计成本轮新提交的项目。
        total = f'本轮项目 {total} · 分项待核记录 {len(report.locks)} 笔'
    return [(RESULT_COUNTS, total), *rows]


def format_results(report: 'DailyReport') -> str:
    return '\n'.join(f'{key}：{value}' for key, value in result_rows(report))


# ---- 统一失败提示（#149）：首行、逐项提示和可复制的脱敏详情 ----
HEADLINE = '结论'
REVIEW_LATER = '记录保留，下次运行时自动核对'
TASK = '一键日常'
_RESUMED = re.compile(r'「(?P<title>[^」]*)」被打断（(?P<reason>.*)），窗口恢复后从该项继续（第 (?P<n>\d+) 次）。', re.S)
_BARE_ERROR = re.compile(r'(?:初始化停止：)?[A-Za-z_][A-Za-z0-9_.]*')
_FINISHED = (ModuleStatus.SKIPPED_NO_WORK, ModuleStatus.SKIPPED_COOLDOWN)
_NOT_RUN = (ModuleStatus.PENDING, ModuleStatus.SKIPPED_PENDING, ModuleStatus.NOT_AUTHORIZED, ModuleStatus.NOT_IMPLEMENTED)


def _resumes_in(notes: list[str], title: str) -> list[re.Match]:
    return [found for note in notes if (found := _RESUMED.fullmatch(note)) and found['title'] == title]


def _reasons(resumed: list[re.Match]) -> str:
    """几次打断的原因：相同的只写一次，首次在前，不同的写在「之后」。"""
    return '；之后：'.join(dict.fromkeys(found['reason'].rstrip('。') for found in resumed))


def _unverified_receipts(module: ModuleResult) -> bool:
    """历练回执在点击前就登记：有登记而没有核验的，无法排除已经发出。"""
    submitted = getattr(module, 'submitted_receipts', None) or frozenset()
    verified = getattr(module, 'verified_receipts', None) or frozenset()
    return bool(submitted - verified)


def _interruption(report: 'DailyReport', title: str) -> tuple[Kind, str] | None:
    """编排器停止整轮时写下的手动停止或窗口打断。只认它自己的固定句式和本项名称。"""
    head = f'「{title}」'
    for note in report.notes:
        if note.startswith(head + '：') and note.endswith('，停止整轮自动输入。'):
            cause = stop_cause(note[len(head) + 1:-len('，停止整轮自动输入。')])
            return cause.kind, cause.reason
        if note == head + '多次被窗口遮挡或失焦打断，停止整轮自动输入。':
            return Kind.FOCUS, '窗口多次被遮挡或不在前台'
        if note == head + '被打断后窗口未恢复，停止后续自动输入。':
            return Kind.FOCUS, '窗口被打断后，在等待时限内没有恢复'
    return None


def module_failure(report: 'DailyReport', module: ModuleResult) -> Failure:
    """一项最终结果的统一说明。只看状态、已记的说明和编排器备注，认不出的写「原因未确定」。"""
    title, note, status = module.display_name(), module.note or '', module.status
    resumed = _resumes_in(report.notes, title)
    retries = f'窗口恢复后继续 {resumed[-1]["n"]}/{MAX_RESUMES} 次' if resumed else ''
    first = f'{Kind.FOCUS.value}：{_reasons(resumed)}' if resumed else ''

    def made(kind, reason, action='', step=title, **fields):
        if report.waiting_review and status is ModuleStatus.UNCERTAIN:
            action = REVIEW_LATER
        return Failure(TASK, step, kind, reason, action, **{'retries': retries, 'first': first, **fields})

    if status is ModuleStatus.COMPLETED:
        return made(Kind.VERIFIED, '本项已核验')
    if status in _FINISHED:
        return made(Kind.FINISHED, status_label(module)[1])
    stop, cause = _interruption(report, title), note_cause(note)
    if status in _NOT_RUN:
        if cause is not None and cause.kind is Kind.TIMEOUT:
            return made(Kind.TIMEOUT, '整轮达到总超时，本项未开始', TOTAL_TIMEOUT)
        return made(Kind.NOT_RUN, display_reason(module), SETTINGS if '设置无效' in note else '')
    if (stop is not None and stop[0] is Kind.UNCLEAR and status is not ModuleStatus.UNCERTAIN
            and not _unverified_receipts(module) and not classify_block(note).kind):
        return made(*stop, UNCLEAR_ACTION)
    if status is ModuleStatus.UNCERTAIN:
        block = classify_block(note)
        if module.actions == 0 and block.kind == BLOCKED and block.file_name and module.note in report.notes:
            # 编排器在调用模块之前就停下，并把同一句写进整轮备注：本项确实没有执行。
            return made(Kind.NOT_SUBMITTED, '已有操作尚未核验，本项没有执行', PENDING_ACTION, record=block.file_name,
                        pending=True)
        if stop is not None:
            first = first or f'{stop[0].value}：{stop[1]}'
        elif cause is not None:
            first = first or f'{cause.kind.value}：{cause.reason}'
        # 只有模块自己写明已发出时才说「已提交」；记录仍在但无法证明发出时写「提交结果不明」。
        if '未发送领取，保留待核验记录' in note:
            return made(Kind.NOT_SUBMITTED, '领取没有发出，但待核验记录仍保留', PENDING_ACTION, first=first, pending=True)
        if '已发出领取，结果未核验' in note or note.startswith('漫游领取后'):
            return made(Kind.SUBMITTED, '领取已发出，未核验到账', first=first, pending=True)
        return made(Kind.UNCLEAR, '领取结果不明，无法确认是否已发出', first=first, pending=True)
    if status is ModuleStatus.PARTIAL and module.module_id in report.unconfirmed_modules:
        return made(Kind.PARTIAL, display_reason(module), '本轮不重试，可在游戏内核对结果')
    doubt = (cause.kind is Kind.UNCLEAR if cause else bool(classify_block(note).kind)) or _unverified_receipts(module)
    if doubt:  # 状态说没有留下记录，但回执没有核验或记录异常：不能说没有提交
        known = stop or (cause and cause.kind is not Kind.UNCLEAR and (cause.kind, cause.reason))
        return made(Kind.UNCLEAR, '待核验记录或回执异常，无法确认操作是否已发出', NO_RECORD_DAILY,
                    first=first or (f'{known[0].value}：{known[1]}' if known else ''), pending=True)
    if stop is not None:
        return made(stop[0], stop[1])
    if cause is not None:
        step = f'{title}（{cause.step}）' if cause.step else title
        action = getattr(module, 'child_suggestion', '') or cause.action
        return made(cause.kind, cause.reason, action, step, retries='；'.join(filter(None, (cause.retries, retries))))
    if not note.strip() or safe_note(note).startswith('运行异常（') or _BARE_ERROR.fullmatch(
            note.split('，')[0].strip()):
        return made(Kind.UNKNOWN, display_reason(module) if note.strip() else '没有给出原因')
    return made(Kind.STOPPED, display_reason(module).rstrip('。'))


def module_failures(report: 'DailyReport') -> list[Failure]:
    return [module_failure(report, module) for module in final_modules(report.modules)]


def _record_mid_round(report: 'DailyReport') -> Failure | None:
    """开始时没有记录，某一项之后才出现：后面的项目没有执行，但前面那一项可能已发出操作。"""
    previous = None
    for module in final_modules(report.modules):
        item = module_failure(report, module)
        if module.status is ModuleStatus.UNCERTAIN:
            if item.kind is Kind.NOT_SUBMITTED and item.record and previous is not None:
                return Failure(TASK, previous.step, Kind.UNCLEAR, '这一项之后出现待核验记录，无法确认操作是否已发出',
                               PENDING_ACTION, previous.retries, '' if previous.quiet else previous.brief(), item.record,
                               True)
            return None
        if item.kind is not Kind.NOT_RUN:
            previous = item
    return None


def _halted(report: 'DailyReport') -> Failure | None:
    """让整轮停下的那一项。只认编排器停下时自己写进备注的整句，不按先后或说明文字推断。"""
    for module in final_modules(report.modules):
        item, name = module_failure(report, module), module.display_name()
        stop = _interruption(report, name)
        if stop is None and f'{name} 未确认返回主界面，停止后续自动模块。' in report.notes:
            stop = Kind.UNRECOGNIZED, '未确认返回主界面'
        elif stop is None and not {f'{name} 结果不明，停止后续自动输入。',
                                   f'超过总超时，未开始「{name}」。'}.intersection(report.notes):
            continue
        if (item.quiet or item.kind is Kind.NOT_RUN  # 本项自身没有失败，但整轮停在这里
                or item.kind is Kind.PARTIAL and stop is not None):
            action = RETURN_HOME if stop[0] is Kind.UNRECOGNIZED else ''
            said = item.reason if item.kind is Kind.VERIFIED else status_label(module)[1]
            return replace(item, kind=stop[0], reason=f'{stop[1]}（{said}）', action=action)
        return item
    return None


def _same(one: Failure, other: Failure) -> bool:
    return (one.step, one.kind, one.reason) == (other.step, other.kind, other.reason)


def _with_claims(report: 'DailyReport', top: Failure, items: list[Failure]) -> Failure:
    return with_claims(top, [item for item in items if item.pending and item.kind in PENDING_KINDS
                             and item.step != top.step], report.pending)


def report_failure(report: 'DailyReport') -> Failure:
    """整轮的首行。顺序：

    1. 让整轮停下的那一项（未确认返回、结果不明、手动停止、窗口未恢复、总超时）；
    2. 没有停下时，需要核验的项（提交结果不明、已提交待核验）；
    3. 其余第一个未完成的项，「部分完成」排在真正的失败之后。
    除首行那一项外另有需要核验的项时，首行同时点名，建议先核对它。
    """
    blocked = blocked_by_previous(report)
    if blocked:
        return Failure(TASK, '开始前', Kind.NOT_SUBMITTED, report.pending_hint or '上轮操作尚未核验，本轮没有执行任何操作', GLOBAL_PENDING_ACTION,
                       record=classify_block(report.notes[0]).file_name, pending=True)
    items = [item for item in module_failures(report) if not item.quiet]
    started = [item for item in items if item.kind is not Kind.NOT_RUN]
    halted = _record_mid_round(report) or _halted(report)
    if report.locks:
        reason = report.lock_note
        if halted:
            reason += f'。后续已停止（{halted.step}，{halted.first or halted.reason}）'
        return Failure(TASK, '待核验', Kind.UNCLEAR, reason, '这次不用手动归档' if report.waiting_review else PENDING_ACTION,
                       record=next(iter(report.locks)) if len(report.locks) == 1 else None, pending=True)
    chosen = (halted or next((item for item in started if item.pending), None)
              or next((item for item in started if item.kind is not Kind.PARTIAL), None) or next(iter(started), None))
    if report.pending and not (chosen and chosen.pending) and not any(item.pending for item in started):
        # 配置无效时，同一条备注可能列出多笔记录，不能把第一笔当作唯一原因。
        names = {block.file_name for note in report.notes for part in note.split('；')
                 if (block := classify_block(part)).file_name}
        named = next(iter(names)) if len(names) == 1 else None
        return Failure(TASK, chosen.step if chosen else '整轮', Kind.UNCLEAR, '存在待核验记录，未确定由哪一项留下',
                       GLOBAL_PENDING_ACTION, first=chosen.brief() if chosen else '', record=named, pending=True)
    if chosen is not None:
        top = _with_claims(report, chosen, started)
        return replace(top, action=top.suggestion()+report.color_hint) if report.color_hint else top
    if report.overall_status == 'busy':
        return Failure(TASK, '开始前', Kind.NOT_SUBMITTED, '已有任务正在操作游戏窗口', '等正在运行的任务结束后再启动')
    if report.overall_status == 'no_work':
        return Failure(TASK, '开始前', Kind.NOT_RUN, '没有启用任何项目', '在高级设置开启需要的项目')
    done = [item for item in module_failures(report) if item.quiet]
    if done:
        verified = sum(item.kind is Kind.VERIFIED for item in done)
        skipped = f'，另有 {len(items)} 项未执行' if items else ''
        return Failure(TASK, '本轮结束', Kind.VERIFIED if verified else Kind.FINISHED,
                       f'已核验 {verified} 项，无可领或冷却中 {len(done) - verified} 项{skipped}')
    if items:
        return items[0]
    return Failure(TASK, '整轮', Kind.UNKNOWN, '没有项目结果')


def compact_notes(notes: list[str]) -> list[str]:
    """同类备注去重：重复的只留一条；同一项多次被打断保留首次原因，并写明实际次数和上限。"""
    shown: dict[tuple, str] = {}
    for note in notes:
        found = _RESUMED.fullmatch(note)
        if not found:
            shown.setdefault(('note', note), note)
            continue
        key = ('resume', found['title'])
        reasons = _reasons(_resumes_in(notes, found['title']))
        shown[key] = (f'「{found["title"]}」被打断（首次原因：{reasons}），窗口恢复后继续 {found["n"]}/{MAX_RESUMES} 次。')
    return list(shown.values())


def report_detail(report: 'DailyReport') -> str:
    """可展开、可复制的脱敏详情。相同结果的项目合并成一段。"""
    top = report_failure(report)
    lines = [f'任务：{TASK}', *top.lines()]
    if blocked_by_previous(report):
        return '\n'.join([*lines, '本轮各项均未开始。'])
    groups: dict[tuple, list[str]] = {}
    for module, item in zip(final_modules(report.modules), module_failures(report)):
        note, extra = _clean(module.note, None), []
        if note and note.rstrip('。') != item.reason.rstrip('。'):
            extra.append(f'说明：{redact(note, 300)}')
        if module.verified_actions:
            extra.append(f'已核验：{module.verified_actions} 次')
        if _same(item, top):  # 首行那一项已写在最上面，只补充说明
            lines += extra
            continue
        rows = [f'状态：{item.kind.value}', f'原因：{redact(item.reason)}']
        if item.first:
            rows.append(f'首次原因：{redact(item.first)}')
        if item.retries:
            rows.append(f'次数：{item.retries}')
        groups.setdefault((*rows, *extra), []).append(module.display_name())
    for rows, names in groups.items():
        lines += ['', '【' + '、'.join(names) + '】', *rows]
    return '\n'.join(lines)


def insert_skipped(report: 'DailyReport', result: ModuleResult, order: int,
                   orders: dict[str, int]) -> None:
    """把构建模块时就跳过的项目按模块顺序放进报告；已在报告中的同名模块不重复加入。"""
    if any(module.module_id == result.module_id for module in report.modules):
        return
    index = next((i for i, module in enumerate(report.modules)
                  if orders.get(module.module_id, order) > order), len(report.modules))
    report.modules.insert(index, result)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


@dataclass
class DailyReport:
    color_hint = ''  # 只用于本轮显示，不写进报告文件
    run_id: str
    started_at: str
    finished_at: str | None = None
    overall_status: str = 'pending'
    modules: list[ModuleResult] = field(default_factory=list)
    action_count: int = 0
    verified_count: int = 0
    pending: bool = False
    returned_home: bool | None = None
    returned_menu: bool = False
    # 记录本轮明确停手的决定。单项失败与是否允许继续是两件事。
    round_stopped: bool = field(default=False, kw_only=True)
    notes: list[str] = field(default_factory=list)
    locks: dict[str, str] = field(default_factory=dict)
    initial_locks: dict | None = field(default=None, kw_only=True, repr=False)
    lock_note: str = ''
    pending_hint: str = ''
    rechecked: bool = False
    waiting_review: bool = False
    unconfirmed_modules: list[str] = field(default_factory=list, kw_only=True)

    def mark_unconfirmed(self, module_id):
        """本轮有未确认提交已留档：保留结果，不再补领同一模块。"""
        if module_id not in self.unconfirmed_modules:
            self.unconfirmed_modules.append(module_id)

    def locked(self, records, continued=False):
        self.pending = True
        self.locks = {r.file_name: r.title for r in records}
        if len(self.locks) > 1:
            self.pending_hint = ''
        self.lock_note = self.pending_hint or '已锁定' + '、'.join(name.removesuffix('记录') for name in self.locks.values())
        self.lock_note += '，其他项目已继续执行' if continued else ''
        self.notes.append(self.lock_note + '。' + PENDING_ACTION)

    def review_later(self):
        """所有记录都能自动核对时，替换刚才 locked 写的人工归档提示。"""
        self.waiting_review = True
        self.lock_note += '。' + REVIEW_LATER
        self.notes[-1] = self.lock_note + '。'

    @classmethod
    def create(cls) -> 'DailyReport':
        return cls(run_id=secrets.token_hex(4), started_at=_now())

    def finish(self, status: str) -> 'DailyReport':
        self.overall_status = status
        self.finished_at = _now()
        return self

    def reconcile_completion(self) -> bool:
        """只收紧整轮完成状态：构建期跳过与追加项目可能在编排器汇总之后写入。"""
        if self.overall_status != 'completed':
            return False
        modules = final_modules(self.modules)
        if not modules:
            self.finish('no_work')
        elif self.unconfirmed_modules or any(
                module.status not in (ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK,
                                      ModuleStatus.SKIPPED_COOLDOWN) for module in modules):
            self.finish('partial')
        else:
            return False
        return True

    def summary(self) -> str:
        home = ('是' if self.returned_home else '否（停在主菜单）' if self.returned_menu else
                '否' if self.returned_home is False else '未确认')
        status = {'completed': '完成', 'partial': '部分完成', 'not_authorized': '未授权',
                  'no_work': '无启用项目', 'busy': '已有任务在运行', 'uncertain': '结果待核验',
                  'not_returned': '未确认返回', 'failed': '有模块失败', 'unconfirmed': '结果未确认',
                  'timed_out': '总超时'}.get(self.overall_status, self.overall_status)
        if self.rechecked:
            status += ' · 已核对上次记录'
        return (f'一键日常 · {status} · 动作 {self.action_count} / '
                f'已核验 {self.verified_count} · 返回主界面 {home}')

    def to_observation(self) -> Observation:
        blocked, view = _view(self)
        # 旧记录的完整摘要只放在单独的记录行。仍保留保存报告异常等独立提示。
        note = '本轮未执行任何操作。' if blocked else self.summary() + '；' + result_rows(self)[0][1]
        notes = [text for text in (_clean(text, None) for text in self._shown_notes())
                 if text and text != blocked]
        if notes:
            note += '；' + '；'.join(dict.fromkeys(notes))
        items = tuple(Item(module.display_name(), 'pending' if group == NOT_STARTED else module.status.value,
                           reason, DONE if module.status is ModuleStatus.COMPLETED else UNKNOWN, '模块')
                      for module, group, label, reason in view)
        if blocked:
            detail = blocked.replace('操作 training:training_reward ·', '历练领奖 ·')
            items = (Item(PENDING_ROW, ModuleStatus.UNCERTAIN.value, detail, UNKNOWN, '记录'), *items)
        plain = Observation('一键日常', items, 'OK BaseTask · 自动执行', note)
        try:
            return self._result_view(plain, blocked)
        except Exception:  # 统一说明出错时退回原来的总览，不丢结果
            return plain

    def _result_view(self, plain: Observation, blocked: str | None) -> ResultView:
        top = report_failure(self)
        hints = () if blocked else tuple(
            (module.display_name(), f'{item.brief()}｜建议：{item.suggestion()}')
            for module, item in zip(final_modules(self.modules), module_failures(self))
            if not item.quiet and item.kind is not Kind.NOT_RUN and not _same(item, top))
        headline = self.pending_hint if self.pending_hint == top.reason else top.headline()
        return ResultView(plain.page, plain.items, plain.source, plain.note, headline=headline,
                          detail=report_detail(self), record=top.record, hints=hints,
                          first=redact(top.first, 300), pending=top.pending, locked_files=tuple(self.locks))

    def as_dict(self) -> dict:
        data = asdict(self)
        data.pop('initial_locks')
        data['modules'] = [module.as_dict() for module in self.modules]
        return data

    def _shown_notes(self) -> list[str]:
        try:
            return compact_notes(self.notes)
        except Exception:
            return self.notes

    def saved_dict(self) -> dict:
        """写入文件的内容：字段和格式同 as_dict，说明先脱敏（#149）。"""
        data = self.as_dict()
        data['notes'] = [_clean(note, None) for note in self.notes]
        for module in data['modules']:
            module['note'] = _clean(module['note'], None)
            module['title'] = _clean(module['title'])
        return data

    def save(self, directory: Path | str | None = None) -> Path:
        folder = Path(directory or 'reports/daily')
        folder.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r'[^0-9A-Za-z_.-]+', '_', self.run_id) or 'run'
        date = self.started_at[:10]
        target = folder / f'{date}-{safe_id}.json'
        tmp = target.with_suffix(target.suffix + '.tmp')
        tmp.write_text(json.dumps(self.saved_dict(), ensure_ascii=False, indent=2), encoding='utf8')
        tmp.replace(target)
        return target
