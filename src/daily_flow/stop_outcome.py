"""手动任务停止后的统一说明（#149）：在任务 run() 的边界上，把返回文字或异常整理成首行、建议和详情。

只读已有结果、异常类型和现场、回执和记录文件；不改执行器流程，不发送输入。异常照常抛出。
「未提交」只在能证明没有发出时使用，有疑问一律写「提交结果不明」。
"""
from collections import deque
from dataclasses import dataclass, replace
from functools import wraps
import re

from src.daily_flow import color_check
from src.daily_flow.failure import (GLOBAL_PENDING_ACTION, HOTEL_AGAIN, HOTEL_MORE, NO_RECORD_DAILY, PENDING_ACTION, QUIET_KINDS, SETTINGS,
                                    Cause, Failure, Kind, _chain, activity_view, error_cause, first_cause,
                                    known_cause, redact, safe_note, stop_cause, with_claims)
from src.daily_flow.journal import (ActionJournal, PendingOperationError, blocks_all_inputs, classify_block, is_pending_block,
                                    list_pending_records)
from src.daily_flow.journal_parse import DAILY, LEGACY_ESTATE, VINE_SHOP
from src.daily_flow.window_retry import INTERRUPTIONS

SHOP = '局内商店'
SHOP_ACTION = '看一眼库存和线索就行，这一局不再买东西，助手开下一局就恢复'
SHOP_NO_RECORD = '没有留下待核验记录；先在本局商店核对库存和线索，再决定是否继续'
_VINE_START = '停在大世界、主菜单或红藤的关卡选择、牌局画面后再启动'
# 与咖啡共用的原文在红藤里换成自己的说法：原因 → (原因, 建议)。
_VINE_WORDS = {'启动后未认出活动画面': ('启动后未认出活动画面', _VINE_START),
               '未找到活动交互提示，已停止前进': ('未找到活动交互提示，已停止前进', '走到接待员前出现交互提示后再启动'),
               '停在结算页，未确认是本次完成的营业': ('停在结算页，未确认是本次完成的牌局', '在游戏内处理完结算页，回到关卡选择页后再启动'),
               '活动导航模板不完整': ('活动导航模板不完整', '从红藤的关卡选择页启动，或完整解压、修复安装后重启助手')}
_HISTORY = 'vine-shop-history'  # 确认新局后，红藤流程把旧局商店记录移到这里（#147）


def _records(journal):
    """当前待核验记录，只读。替身记录或读不出时为空：之后有疑问写「提交结果不明」。"""
    if not isinstance(journal, ActionJournal):
        return ()
    try:
        return tuple(list_pending_records(journal))
    except (OSError, ValueError):
        return ()


def _archived(journal):
    """已留档的旧局商店记录文件名，只读。"""
    if not isinstance(journal, ActionJournal):
        return frozenset()
    try:
        return frozenset(path.name for path in (journal.path.parent / _HISTORY).iterdir())
    except OSError:
        return frozenset()


def _identity(record):
    return record.digest or record.file_name  # 旧记录换文件名时内容不变，不当作本轮新出现


@dataclass(frozen=True)
class Run:
    """一次运行的起始状态，在取得窗口租约后、任何检查和输入之前记下。"""
    journal: object = None
    start: tuple = ()
    begun: bool = False
    history: frozenset = frozenset()

    @classmethod
    def begin(cls, journal):
        INTERRUPTIONS.clear()  # 只用于区分本轮是否手动停止；租约内没有其他任务
        return cls(journal, _records(journal), True, _archived(journal))

    def fresh(self):
        old = {_identity(record) for record in self.start}
        return [record for record in _records(self.journal) if _identity(record) not in old]

    def blocked_at_start(self, name):
        """报错写明的那份记录在启动时就有（含随后只换了文件名的旧记录）。"""
        old = {_identity(record) for record in self.start}
        return bool(name) and (any(record.file_name == name for record in self.start)
                               or any(record.file_name == name and _identity(record) in old
                                      for record in _records(self.journal)))

    @property
    def stop(self):
        text = INTERRUPTIONS.hard_stop if self.begun else None
        return stop_cause(text) if text else None


@dataclass(frozen=True)
class Claim:
    """本轮可能已发出、没有核验的一笔操作。sent 只在有证据表明点击已经完成时为真。"""
    step: str
    sent: bool = False
    what: str = '领奖'


def _frames(chain, function):
    """异常现场里 function 的局部变量，以及它正在调用的函数名。只读，不依赖记录文件现在是否还在。"""
    for error in chain:
        trace = error.__traceback__
        while trace is not None:
            if trace.tb_frame.f_code is function.__code__:
                yield trace.tb_frame.f_locals, trace.tb_next.tb_frame.f_code.co_name if trace.tb_next else ''
            trace = trace.tb_next


def _doubt(task, claim, record, first, *, action='', gone=NO_RECORD_DAILY, retries=''):
    reason = (f'{claim.what}已点击，未核验结果' if claim.sent else f'{claim.what}过程中断，无法确认是否已发出')
    return Failure(task, claim.step, Kind.SUBMITTED if claim.sent else Kind.UNCLEAR, reason,
                   (action if record else gone), '；'.join(filter(None, (first.retries if first else '', retries))),
                   f'{first.kind.value}：{first.reason}' if first else '', record.file_name if record else None, True)


def _owner(record):
    """记录自己的名称，用于点名其他任务留下的那一笔。"""
    return f'{record.title}（{record.operation}）' if record.operation and record.kind != LEGACY_ESTATE else record.title


def _sorted_records(run, own):
    """本轮新出现的记录：(本任务的, 局内商店的, 其他任务的)。

    先看本项文件。只有全局记录没有写明模块时，才按本任务处理，偏向提醒。"""
    fresh = run.fresh()
    main = next((record for record in fresh if record.kind == own), None)
    if main is None:
        main = next((record for record in fresh if record.kind == DAILY
                     and (not record.operation or record.operation.partition(':')[0] == own)), None)
    shop = next((record for record in fresh if record.kind == VINE_SHOP), None)
    return main, shop, [record for record in fresh if record not in (main, shop)]


def _with_foreign(found, foreign):
    return with_claims(found, [Failure(found.task, _owner(record), Kind.UNCLEAR, '',
                                       GLOBAL_PENDING_ACTION if blocks_all_inputs(record) else PENDING_ACTION,
                                       record=record.file_name, pending=True) for record in foreign], False)


def _settle(task, outcome, run, step, *, own='', claim=None, wrapper=(), words=None, retries=''):
    """各任务共用的判断顺序：可能已发出的操作 → 本轮新出现的记录 → 启动时就有的记录 → 普通原因。

    own 是本任务写记录时用的模块名；其他模块的记录不当作本任务的操作，只另外点名。"""
    error = outcome if isinstance(outcome, BaseException) else None
    chain = _chain(error)
    main, shop, foreign = _sorted_records(run, own)
    first = first_cause([item for item in chain if type(item).__name__ not in wrapper], run.stop) if error else None
    block = classify_block(str(error)) if error else classify_block('')
    if claim is not None:
        in_shop = claim.step == SHOP
        found = _doubt(task, claim, shop if in_shop else main, first, action=SHOP_ACTION if in_shop else '',
                       gone=SHOP_NO_RECORD if in_shop else NO_RECORD_DAILY, retries=retries)
    elif main is not None:
        found = _doubt(task, Claim(step, what='操作'), main, first, retries=retries)
    elif error is not None and (named := next((record for record in foreign if record.file_name == block.file_name), None)):
        found = Failure(task, step, Kind.STOPPED, f'被运行期间出现的「{_owner(named)}」拦下，没有继续操作', PENDING_ACTION,
                        retries, record=named.file_name, pending=True)
        foreign.remove(named)
    elif error is not None and (block.kind or isinstance(error, PendingOperationError)):
        if run.blocked_at_start(block.file_name):
            found = Failure(task, step, Kind.NOT_SUBMITTED, '已有操作尚未核验，没有继续操作', PENDING_ACTION, retries,
                            record=block.file_name, pending=True)
        else:
            found = Failure(task, step, Kind.UNCLEAR, '运行中发现待核验记录异常，无法确认相关操作是否已发出',
                            PENDING_ACTION if block.file_name else NO_RECORD_DAILY, retries, record=block.file_name,
                            pending=True)
    else:
        found = _plain(task, outcome, run, step, words, retries)
    if shop is not None and found.step != SHOP:  # 商店结果不明后牌局会继续，不能被后来的结果盖住
        found = with_claims(found, [Failure(task, SHOP, Kind.UNCLEAR, '', SHOP_ACTION, record=shop.file_name,
                                            pending=True)], False)
    if found.pending and found.record and any(r.file_name == found.record and blocks_all_inputs(r)
                                               for r in _records(run.journal)):
        found = replace(found, action=GLOBAL_PENDING_ACTION)
    return _with_foreign(found, foreign)


def _plain(task, outcome, run, step, words, retries):
    if isinstance(outcome, BaseException):
        cause = run.stop or error_cause(outcome)
    else:
        cause = known_cause(outcome) or Cause(Kind.UNKNOWN, safe_note(outcome) or '没有给出原因')
    return _from_cause(task, cause, step, words, retries)


def _from_cause(task, cause, step, words=None, retries=''):
    if words and cause.reason in words:
        cause = replace(cause, reason=words[cause.reason][0], action=words[cause.reason][1])
    if cause.step:
        step = f'「{redact(cause.step, 24)}」之后'
    return Failure(task, '本轮结束' if cause.kind in QUIET_KINDS else step, cause.kind, cause.reason,
                   cause.action, '；'.join(filter(None, (cause.retries, retries))))


def _after(info, *keys):
    """最后一次已发出的操作。只取操作完成后才写入的信息栏。"""
    done = next((str(info[key]) for key in keys if info.get(key)), '')
    return f'「{redact(done, 24)}」之后' if done else '启动阶段'


def combat_result(task, outcome, info, run):
    step = '战斗中' if info.get('状态') else '检查操作模式' if info.get('操作模式检查') else '启动阶段'
    return _settle(task, outcome, run, step)


def hotel_result(task, outcome, info, run):
    from src.daily_flow.modules.hotel_reward import claim_once
    chain = _chain(outcome if isinstance(outcome, BaseException) else None)
    claim = next((Claim('住宿激励', local['clicked']) for local, _ in _frames(chain, claim_once)
                  if local.get('token')), None)
    lap = str(info.get('旅馆轮次') or '')  # 「第几轮/共几轮」
    cut = bool(lap) and not lap.endswith('/1') and not str(outcome).startswith('已完成')  # 要刷多轮，停在半路
    refresh = next((record for record in run.fresh() if record.kind == 'hotel_refresh'), None)
    if refresh:
        sent = str(info.get('旅馆刷新待核') or '').startswith('已点击') or (
            isinstance(outcome, str) and '已保留待核验记录，停止本轮自动输入' in outcome)
        claim = Claim('旅馆三选一刷新', sent=sent, what='付费刷新')
    result = _settle(task, outcome, run, _after(info, '旅馆操作'), own='hotel_refresh' if refresh else 'hotel', claim=claim,
                     retries=f'停在第 {lap} 轮' if cut else '')
    if result.pending and isinstance(outcome, str) and '旅馆已完成，' in outcome:
        return replace(result, step='退房后领取免费奖励', reason=outcome)
    reward = info.get('旅馆奖励')
    if not result.pending and reward in ('未找到宝箱，继续走门', '未找到宝箱，继续退房'):
        result = replace(result, reason=f'{reward}。{result.reason}')
    if result.quiet and not result.action:
        if cut:
            return replace(result, action=HOTEL_AGAIN)
        if lap == '1/1' and str(outcome).startswith(('旅馆已完成', '四层速刷完成', '已点击退房结算页退出')):
            return replace(result, retries='刷取次数 1，已打完 1 轮', action=HOTEL_MORE)
    return result


def bounty_result(task, outcome, info, run):
    from src.daily_flow.modules.bounty import DONE, PROGRESS
    found = _settle(task, outcome, run, str(info.get(PROGRESS) or '启动阶段'))
    if found.kind == Kind.FINISHED and info.get(DONE):
        found = replace(found, kind=Kind.VERIFIED, retries=f'完成 {info[DONE]}')
    return found


def hunt_result(task, outcome, info, run):
    from src.daily_flow.modules.street_hunt import DONE, PROGRESS
    found = _settle(task, outcome, run, str(info.get(PROGRESS) or '启动阶段'), own='street')
    if found.kind == Kind.FINISHED and info.get(DONE):
        found = replace(found, kind=Kind.VERIFIED, retries=f'抓到 {info[DONE]}')
    return found


def progress_result(task, outcome, info, run, key):
    return _settle(task, outcome, run, str(info.get(key) or '启动阶段'))


def gacha_result(task, outcome, info, run):
    from src.gacha import PROGRESS
    return progress_result(task, outcome, info, run, PROGRESS)


# ---- 历练 ----
_ROUND = re.compile(r'第 \d+ 场(?:未入场)?：')


def _training_claim(chain, rounds, name=''):
    """领奖或续战是否可能已发出。回执在点击前就登记，只有点击函数已返回、正在等结果画面才算已点击。"""
    from src.daily_flow.modules.training_run import _confirm_reward, execute
    prefix = f'{name} ' if name else ''
    for local, calling in _frames(chain, execute):
        receipt = local.get('receipt')
        if local.get('retry_token') and not getattr(receipt, 'restarted', False):
            return Claim(name or '续战', any(call == 'wait' for _, call in _frames(chain, execute)), '续战')
    # Reward waiting now lives in _confirm_reward; only wait proves the click returned.
    for local, calling in _frames(chain, _confirm_reward):
        receipt = local.get('receipt')
        if local.get('token') and not getattr(receipt, 'verified', False):
            sent = any(call == 'wait' for _, call in _frames(chain, _confirm_reward))
            return Claim(name or _round_step(rounds, '领奖'), sent)
    for index, receipt in enumerate(rounds, 1):
        if receipt.submitted and not receipt.verified:
            return Claim(name or f'第 {index} 场领奖')
    return None


def _round_step(rounds, what):
    return f'第 {len(rounds)} 场{what}'


def _verified(rounds, planned):
    return f'已核验 {sum(item.verified for item in rounds)}/{planned} 场' if planned else ''


def _ended(task, cause, verified, retries, action=''):
    """正常结束：有核验过的场次写「已核验」，否则写「已结束」。"""
    return Failure(task, '本轮结束', Kind.VERIFIED if verified else Kind.FINISHED, cause, action, retries)


def training_result(task, outcome, info, run, receipt=None):
    from src.daily_flow.modules.training_run import TrainingSkip
    rounds = receipt.rounds if receipt is not None else ()
    planned = receipt.planned_runs if receipt is not None else None
    verified, retries = sum(item.verified for item in rounds), _verified(rounds, planned)
    chain = _chain(outcome if isinstance(outcome, BaseException) else None)
    entered = any(item.entered for item in rounds)
    step = (_round_step(rounds, '结算后' if rounds[-1].verified else '领奖前') if entered else
            '入场前' if receipt is not None and info.get('历练导航') else '启动阶段')
    claim = _training_claim(chain, rounds)
    mine, _, foreign = _sorted_records(run, 'training')
    if claim is not None or mine is not None or isinstance(outcome, BaseException) and not isinstance(outcome, TrainingSkip):
        return _settle(task, outcome, run, step, own='training', claim=claim, retries=retries)
    return _with_foreign(_training_end(task, outcome, receipt, step, verified, planned, entered, retries), foreign)


def _training_end(task, outcome, receipt, step, verified, planned, entered, retries):
    from src.daily_flow.modules.training_run import LimitReached
    last = _ROUND.sub('', (str(outcome).strip().splitlines() or [''])[-1], count=1)
    cause = known_cause(last)
    if isinstance(outcome, LimitReached) or (receipt is not None and receipt.limit_reached):
        return _ended(task, cause.reason if cause else safe_note(last), verified, retries, cause.action if cause else '')
    if planned and verified >= planned:
        return _ended(task, '结算画面已核验，奖励数量和剩余精力未核对', verified, retries)
    if cause is None:
        # 没有登记过领奖，也没有新记录：TrainingSkip 和入场前的返回文字都发生在领奖之前。
        kind = Kind.NOT_SUBMITTED if not entered else Kind.UNKNOWN
        cause = Cause(kind, safe_note(last) or '没有给出原因', action=SETTINGS if receipt is None else '')
    return _from_cause(task, cause, step, retries=retries)


def queue_items(report, chain=(), run=None, outcome=None):
    """队列逐项说明。停下的那一项用实际异常，其余只看状态、回执和说明。"""
    found = []
    halted = next((entry for entry in reversed(report.items) if entry.status == 'stopped'), None)
    for index, entry in enumerate(report.items, 1):
        name = f'第 {index} 项 {entry.item.target}'
        rounds = entry.receipt.rounds
        retries = _verified(rounds, entry.item.rounds)
        claim = _training_claim(chain if entry is halted else (), rounds, name)
        if claim is not None:
            failure = Failure('', name, Kind.SUBMITTED if claim.sent else Kind.UNCLEAR, '', NO_RECORD_DAILY, retries,
                              pending=True)
        elif entry.status == 'done':
            failure = Failure('', name, Kind.VERIFIED, '本项已核验', retries=retries)
        elif entry.status == 'pending':
            failure = Failure('', name, Kind.NOT_RUN, '未开始')
        elif entry.status == 'skipped':
            failure = Failure('', name, Kind.NOT_RUN, f'未入场，已跳过（{safe_note(entry.note)}）')
        else:
            if entry is halted and isinstance(outcome, BaseException):
                cause = run.stop or error_cause(outcome)
            else:
                cause = known_cause(_ROUND.sub('', str(entry.note), count=1))
            if cause is None:
                played = any(item.entered or item.submitted for item in rounds)
                cause = Cause(Kind.UNKNOWN if played else Kind.NOT_SUBMITTED, safe_note(entry.note) or '没有给出原因')
            failure = replace(_from_cause('', cause, name, retries=retries), step=name)
        found.append((entry, failure, claim))
    return found


def queue_result(task, outcome, info, run, report):
    """顺序与一键日常相同：让队列停下的项 → 需核验的项 → 第一个未完成项；前面未核验的领取始终点名。"""
    from src.daily_flow.modules.training_run import TrainingSkip
    error = outcome if isinstance(outcome, BaseException) else None
    items = queue_items(report, _chain(error), run, outcome)
    retries = _verified([part for entry in report.items for part in entry.receipt.rounds], report.planned)
    halted = next((item for item in reversed(items) if item[0].status == 'stopped'), None)
    claims = [item for item in items if item[2] is not None]
    fresh, _, foreign = _sorted_records(run, 'training')
    if halted is None and not claims and (error is not None or fresh):
        started = [item for item in items if item[0].status != 'pending']
        waiting = next((item for item in items if item[0].status == 'pending'), None)
        # 两项之间出错：有新记录时指向刚做完的那一项，否则指向还没开始的下一项。
        step = ('启动阶段' if not started else started[-1][1].step if fresh else
                f'{waiting[1].step}开始前' if waiting else '队列结束后')
        if isinstance(error, TrainingSkip) and not fresh:  # 还没有开始任何一项
            cause = known_cause(str(error)) or Cause(Kind.NOT_SUBMITTED, safe_note(str(error)), action=SETTINGS)
            return _with_foreign(_from_cause(task, cause, step, retries=retries), foreign)
        return _settle(task, outcome, run, step, own='training', retries=retries)
    top = halted or (claims[0] if claims else None)
    normal = top is None or (top[1].kind in QUIET_KINDS and top[2] is None and fresh is None)
    settled = not normal and (top[2] is not None or fresh is not None)  # _settle 已点名其他任务的记录
    if normal:
        cause = known_cause(report.stop) if report.stop else None
        said = (cause.reason if cause else safe_note(report.stop or '')) or '队列已完成'
        skipped = [entry for entry in report.items if entry.status == 'skipped']
        if skipped and not report.verified:  # 一场都没有打：不能说队列已完成
            found = Failure(task, '本轮结束', Kind.NOT_RUN,
                            f'没有打任何一场，{len(skipped)} 项都已跳过：{safe_note(skipped[0].note)}'
                            + (f'；{said}' if report.stop else ''), '在游戏内确认这些副本能否直接前往，或调整队列', retries)
            return _with_foreign(found, foreign)
        found = _ended(task, said + (f'，跳过 {len(skipped)} 项' if skipped else ''), report.verified, retries,
                       cause.action if cause else top[1].action if top else '')
    elif settled:
        found = _settle(task, outcome if error is not None else '', run, top[1].step, own='training',
                        claim=top[2] or Claim(top[1].step, what='操作'), retries=retries)
    else:
        found = replace(top[1], task=task, retries=retries)
    others = [failure for _, failure, claim in claims if failure.step != found.step]
    found = with_claims(found, others, bool(fresh))
    return found if settled else _with_foreign(found, foreign)


def queue_lines(report, chain, run, outcome):
    lines = []
    for index, (entry, failure, claim) in enumerate(queue_items(report, chain, run, outcome), 1):
        reason = redact(failure.reason, 120)
        text = failure.kind.value + (f'：{reason}' if reason else '') + (f'（{failure.retries}）' if failure.retries else '')
        lines.append(f'{index}. {entry.item.text()}：{text}')
    return lines


# ---- 红藤 ----
def vine_result(task, outcome, info, run):
    from src.daily_flow.modules import vine_reward, vine_sale, vine_shop
    chain = _chain(outcome if isinstance(outcome, BaseException) else None)
    claim = None
    uncertain = next((error for error in chain if isinstance(error, vine_reward.RewardUncertain)), None)
    if uncertain is not None or any(local.get('token') for local, _ in _frames(chain, vine_reward.claim_once)):
        detail = getattr(uncertain, 'detail', '')
        claim = Claim('结算领奖', detail == vine_reward.REASONS['receipt'] or detail.startswith('回执与预期不符'))
    elif any(local.get('token') for local, _ in _frames(chain, vine_shop._refresh)):
        claim = Claim(SHOP, what='更换商品')
    elif (any(isinstance(error, vine_shop.VineShopUncertain) for error in chain)
          or any(local.get('token') for function in (vine_shop._buy_one, vine_sale.execute_sale)
                 for local, _ in _frames(chain, function))):
        claim = Claim(SHOP, what='购买或出售')
    found = _settle(task, outcome, run, _after(info, '当前操作', '活动导航'), own='vine', claim=claim, words=_VINE_WORDS,
                    wrapper=('RewardUncertain', 'VineShopUncertain'))
    archived = len(_archived(run.journal) - run.history)
    if archived:  # 开新局后旧局已不能核对：不当作待处理，但要说明结果仍不明
        found = replace(found, notice=f'旧局商店有 {archived} 笔买卖结果不明，记录已留档（configs/{_HISTORY}），不影响新局')
    return found


def with_shared_end(found, why, claimed):
    """共享额度或预留用完后没到结算页就结束的那一局：在最后的原因后面写明为什么没再领。"""
    if not why or why in found.reason:
        return found
    return replace(found, reason=f'{found.reason}；已核验领取 {claimed}，{why}，之后跳过领奖')


# ---- 任务边界 ----
def reported(run):
    """包住任务的 run()：异常先显示统一说明，再原样抛出。助手正在退出时不显示。"""
    @wraps(run)
    def wrapped(self, *args, **kwargs):
        self._stop_run = Run()
        self._result_frames = getattr(self.within, '_result_frames', deque(maxlen=2))
        try:
            return run(self, *args, **kwargs)
        except Exception as error:
            if type(error).__name__ != 'FinishedException':
                self.show_outcome(error)
            raise
        finally:
            self._result_frames = None
    return wrapped


def shown_text(text):
    """信息栏里沿用的旧文字，脱敏后显示；脱敏出错时保留原来的文字。"""
    try:
        return redact(text)
    except Exception:
        return text


class StopReport:
    """任务页一行、日志一行和结果窗口用同一份脱敏说明。展示失败时退回原来的文字，不影响任务结果或原异常。"""
    _stop_run = Run()
    # 停用任务：独立活动写一行；战斗类任务也用它拒绝「完成后退出」，不写成手动停止。
    show_disabled = False
    # 一键日常接着跑它时：within 是那个日常任务，结果并进日常的报告，不单独弹窗；outcome 是最近一次的结果。
    within = outcome = None
    evidence = ()  # (信息栏键, 详情里的名称)，写入详情前脱敏

    def note_start(self, journal, lease=None):
        if lease is not None and self.within is None and isinstance(journal, ActionJournal):
            INTERRUPTIONS.clear()
            filed = journal.file_previous(lease)
            if filed:
                self.info_set('上轮记录', ' '.join(record.restart_note for record in filed))
        self._stop_run = Run.begin(journal)

    def describe(self, outcome, info, run):
        raise NotImplementedError

    def conclusion(self, outcome, info):
        result = self.describe(outcome, info, self._stop_run)
        hint = color_check.hint(self, result) if self.within is None else ''
        return replace(result, action=result.suggestion()+hint) if hint else result

    def extra_lines(self, outcome, info, run):
        return [f'{label}：{redact(safe_note(info[key]), 200)}' for key, label in self.evidence if info.get(key)]

    def show_outcome(self, outcome, text=None):
        info = getattr(self, 'info', None)
        info = info if isinstance(info, dict) else {}
        try:
            result = self.outcome = self.conclusion(outcome, info)
            disabled = type(outcome).__name__ == 'TaskDisabledException'
            if disabled and not self.show_disabled and not result.pending:
                return
            line = result.headline()
        except Exception as error:
            self._log('log_warning', f'结果说明未显示：{type(error).__name__}', screenshot=False)
            text = text if text is not None else outcome
            if not isinstance(text, BaseException):
                self.info_set('结果', text)
            return
        self.info_set('结果', line)
        try:
            self._log('log_info', line)
            if result.quiet or disabled and not result.pending or self.within is not None:
                return
            from ok import og
            # 待核验记录引起的报错会弹出 #143 的提示，详情交给那个窗口。
            prompted = isinstance(outcome, BaseException) and not disabled and is_pending_block(str(outcome))
            og.my_app.ready.emit(None, activity_view(result, info, prompted=prompted,
                                                     extra=self.extra_lines(outcome, info, self._stop_run)))
        except Exception as error:
            self._log('log_warning', f'结果窗口未显示：{type(error).__name__}', screenshot=False)

    def _log(self, name, text, **kwargs):
        try:
            getattr(self, name)(text, **kwargs)
        except Exception:  # 日志写不出不能盖住任务结果或原异常
            pass
