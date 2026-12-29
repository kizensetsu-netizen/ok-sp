"""一键日常收尾。每次只补一项，回漫游领取后再决定。"""
from copy import copy
import re

from src.daily_flow import consumption_plan as plan, extras, roam_topup as top
from src.daily_flow.contracts import ModuleStatus
from src.daily_flow.failure import Failure, Kind, safe_note
from src.daily_flow.modules import energy_refill, hotel_perks, hotel_special, roam_list, street_hunt, training_run as training
from src.daily_flow.roam_topup import ENERGY, HOTEL, IDLE, WOLF, LABELS, TARGET_POINTS

OVERRIDES = {
    WOLF: {street_hunt.CLAIMS: 0, street_hunt.LIMIT: 1},
    # 宝箱要花精力，会员特权要花跨局留着的会员印章，补足迹时都不碰。
    HOTEL: {'刷取次数': 1, hotel_special.CFG_CLAIM_REWARD: False, hotel_special.CFG_FOUR_FLOOR: False,
            hotel_perks.CFG_PERKS: False},
    IDLE: {'消耗模式': '部分', '部分领取次数': 1},
}
ACTIONS = {WOLF: '抓一个狼人', HOTEL: '打一次旅馆', IDLE: '速清一次空闲行程', ENERGY: '补做历练'}
DONE = {WOLF: '抓了一个狼人', HOTEL: '打了一次旅馆', IDLE: '速清了一次', ENERGY: '完成了历练'}
FAILED = {WOLF: '刷狼人', HOTEL: '打旅馆', IDLE: '速清空闲行程', ENERGY: '补做历练'}
_GAP_CLAUSE = re.compile(r'还差 \d+ 足迹，[^；;]*?(?:已查到末尾|未确认剩余列表)(?:[，；]|$)')
_DUP_GAP = re.compile(r'，距 100 档还差 \d+')


def _update_roam_note(report, gap, failed_key, reason, advice=''):
    roam = next((m for m in reversed(report.modules) if m.module_id == 'roam'), None)
    if roam is None or roam.status is not ModuleStatus.PARTIAL:
        return
    subject = FAILED.get(failed_key, '足迹补满')
    head = f'还差 {gap} 足迹，{subject}没做成：{reason}'
    tail = _DUP_GAP.sub('', _GAP_CLAUSE.sub('', roam.note or '', count=1), count=1).strip('，； ')
    roam.note = f'{head}；{tail}' if tail else head
    roam.child_suggestion = advice


def training_config(config, missing):
    """把本次目标和整场费用交给原有单目标历练，保留授权、倍率和预留。"""
    opts = training.training_options
    # 补足迹只用手选副本。按培养目标执行的日常计划可能没有手选清单。
    settings = {**config, opts.AUTO: True, opts.GOAL: False, opts.ONLY: False, energy_refill.LIMIT: 0}
    target = opts.selected(settings, daily=True)
    rate = settings.get(training.RATE)
    if plan.new_plan_active(settings):
        if not plan.training_plan(settings).ok:
            return None, '未选好历练目标'
        if settings[plan.TRAIN_MODE_KEY] == plan.MODE_COUNT:
            target = plan.training_count_entries_from_config(settings)[0][0]
        else:
            targets = plan.training_all_targets_from_config(settings)
            target = targets[0] if targets else None
    if target not in training.TARGETS:
        return None, '未选好历练目标'
    if config.get(training.ALLOW) is not True:
        return None, '未打开「允许消耗精力领奖」'
    if rate == plan.RATE_AUTO:
        rate = training.DOUBLE if missing % 60 == 0 else training.SINGLE
    if rate not in (training.SINGLE, training.DOUBLE):
        return None, '历练倍率无效'
    fee = 60 if rate == training.DOUBLE else 30
    spend = (missing+fee-1)//fee * fee
    group = plan.training_category(target)
    settings.update({plan.TRAIN_MODE_KEY: plan.MODE_LEGACY, training.TARGET: group, group: target, training.RATE: rate})
    estimate = training.estimate(settings, daily=True)
    if estimate.max_energy < spend:
        return None, estimate.reason or '历练精力预算不够'
    settings[training.BUDGET] = spend
    return settings, ''


class Topup:
    def __init__(self, daily, config, gateway):
        self.daily, self.config, self.gateway = daily, config, gateway
        self.allowed = top.allowed(config)
        self.total, self.steps = None, {}
        self.tried = set()
        self.list_failed = False
        self.last = None
        self.before = None
        self.last_advice = ''
        hotel = extras.task_of(daily, LABELS[HOTEL])
        previous = getattr(hotel, 'outcome', None)
        self.hotel_played = previous is not None and previous.kind in (Kind.FINISHED, Kind.VERIFIED)

    def attach(self, modules, *, defer=False):
        self.total, self.steps = None, {}
        for module in modules:
            if module.module_id == 'roam':
                module.inspect_list = self.remember if defer else self.inspect

    def remember(self, total, reader):
        self.total = total

    def inspect(self, total, reader):
        self.total, self.steps = total, {}
        if total >= TARGET_POINTS or self.before is not None and total <= self.before:
            return
        wanted = self.allowed - self.tried
        if self.hotel_played and WOLF in wanted:
            wanted.add(HOTEL)
        if self.last:
            wanted.add(self.last)
        if not wanted:
            return

        def enough(rows):
            seen = {s.key: s.points for row in rows if (s := top.step(row))}
            if self.last and self.last not in seen:
                return False
            # 旅馆足够补满时，找到允许的免费项就不再下翻。
            free = wanted & {WOLF, HOTEL}
            return wanted <= seen.keys() or (HOTEL in free and free <= seen.keys()
                                              and total+seen[HOTEL] >= TARGET_POINTS)

        rows = roam_list.scan(reader, total, enough)
        if not rows:
            self.list_failed = True
            return False
        for row in rows:
            if step := top.step(row):
                if step.key in self.steps:
                    self.steps.clear()
                    self.list_failed = True
                    return False
                self.steps[step.key] = step

    def blocked(self, report):
        if 'roam' in report.unconfirmed_modules:
            return '足迹本轮结果未确认，没有补'
        if extras.stopped(report, daily=self.daily):
            return '有结果待核验，没有补' if report.pending and not report.round_stopped else '本轮已停止'
        if self.list_failed:
            return '任务列表没读清'
        if self.gateway.journal.for_module('roam').has_pending():
            return '足迹有待核验记录'
        return ''

    def prepare(self, step):
        key = step.key
        if key in (WOLF, HOTEL):
            return OVERRIDES[key], ''
        if key == ENERGY:
            config = {**self.config, training.ALLOW: self.config.get(training.ALLOW) is True
                      and self.daily.config.get(training.ALLOW) is True}
            settings, reason = training_config(config, step.missing)
            if reason:
                return None, reason
            cost = settings[training.BUDGET]
            resource, module = 'energy', 'training'
        else:
            settings, cost = OVERRIDES[key], 20
            resource, module = 'idle_trip', 'coffee'
        if self.gateway.journal.for_module(module).has_pending():
            return None, '上笔消费待核验'
        shared = self.daily.shared_budget
        if shared:
            account = getattr(shared, resource)
            if account.pending or account.journal_locked:
                return None, '上笔消费待核验'
            reason = account.cannot_start(cost)
            if account.balance is not None:
                reason = reason or account.blocked(cost, balance=account.balance, authorized=cost)
                if key == ENERGY and account.balance-cost < settings.get(training.RESERVE, 0):
                    reason = '扣除后低于预留精力'
            if reason:
                return None, reason
        return settings, ''

    def _task_why(self, task, fallback):
        ended = getattr(task, 'outcome', None)
        if isinstance(ended, Failure) and ended.reason:
            self.last_advice = '' if ended.quiet else ended.suggestion()
            return safe_note(ended.reason)
        self.last_advice = ''
        return fallback

    def extra(self, report, key, settings):
        daily = self.daily
        task = extras.task_of(daily, LABELS[key])
        if task is None:
            return '没有找到这个任务'
        task = copy(task)
        task.config = {**task.config, **settings}
        task.info = {}
        def check_runtime():
            daily.check_runtime()
            if key not in top.allowed(daily.config):
                raise RuntimeError('足迹补满设置已变化，停止本轮')

        task.check_runtime = check_runtime
        if key in (WOLF, HOTEL):
            check = task.check_exit_policy

            def guard():
                daily.check_exit_policy()
                check()
            task.check_exit_policy = guard
        extras.go_home(daily)
        if reason := self.blocked(report):
            return reason
        report.returned_home, report.returned_menu = None, False
        result, onward = extras.run_one(daily, LABELS[key], task=task, report=report)
        if result.module_id in report.unconfirmed_modules:
            report.modules.append(result)
            report.returned_home = True
            report.finish('partial')
            return result.note
        if result.status is ModuleStatus.UNCERTAIN:
            report.pending = True
            report.modules.append(result)
            report.finish('uncertain')
        stop = self.blocked(report)
        if not onward or stop:
            report.round_stopped = True
            return stop if stop and onward else self._task_why(task, result.note or '本轮已停止')
        completed = result.status is ModuleStatus.COMPLETED
        extras.go_home(daily, completed)
        report.returned_home = True
        if not completed:
            return self._task_why(task, result.note or '任务未完成')
        if key == IDLE and '消耗 0 点空闲行程' in task.outcome.reason:
            shared = daily.shared_budget
            return (shared and shared.idle_trip.last_block) or '空闲行程不够'
        if key == WOLF and '抓到 0 个' in task.outcome.reason:
            return '没有找到狼人'
        return ''

    def run(self, report):
        daily = self.daily
        if not any(m.module_id == 'roam' for m in report.modules):
            return
        start = self.total
        if 'roam' in report.unconfirmed_modules:
            text = self.blocked(report)
            report.notes.append('足迹补满：' + text)
            daily.info_set('结果 · 足迹补满', text)
            return
        if start is not None and start >= TARGET_POINTS:
            return
        done, reason, failed, advice = [], '', None, ''
        for key in OVERRIDES:
            if (extras.TASKS[LABELS[key]] in daily._started_extras
                    or extras.IDS[LABELS[key]] in report.unconfirmed_modules):
                self.tried.add(key)
        self.hotel_played |= HOTEL in self.tried
        while self.total is not None and self.total < TARGET_POINTS:
            if stop := self.blocked(report):
                reason, failed, advice = stop, None, ''
                break
            ways = (self.allowed & top.allowed(daily.config)) - self.tried
            if self.hotel_played and HOTEL in self.steps:
                ways.discard(WOLF)
            step = top.choose(self.total, [s for k, s in self.steps.items() if k in ways])
            if not step:
                break
            key = step.key
            self.tried.add(key)
            settings, why = self.prepare(step)
            if why:
                reason, failed, advice = why, key, ''
                if why == '上笔消费待核验':
                    break
                continue
            self.before = self.total
            daily.info_set('当前模块', f'足迹还差 {TARGET_POINTS-self.before}，{ACTIONS[key]}')
            self.last = key
            self.last_advice = ''
            try:
                daily.check_runtime()
                if key == ENERGY:
                    why = daily.topup_training(settings, report)
                else:
                    why = self.extra(report, key, settings)
                    self.hotel_played |= key == HOTEL
            except RuntimeError:
                report.round_stopped = True
                report.returned_home = report.returned_menu = False
                reason, failed, advice = '未确认返回主界面', key, ''
                break
            if stop := self.blocked(report):
                reason = why or stop
                failed = key
                advice = self.last_advice if why else ''
                break
            if why:
                reason, failed, advice = why, key, self.last_advice
                continue
            daily.claim_again(self.config, report, topup=self, roam_only=True)
            if self.total is None or self.blocked(report):
                reason, failed, advice = self.blocked(report) or '足迹总数未读清', None, ''
                break
            if self.total <= self.before or self.steps.get(key) == step:
                reason, failed, advice = '足迹或任务进度没有变化', key, ''
                break
            done.append(DONE[key])
            reason, failed, advice = '', None, ''
        if self.total is None:
            text = reason or '足迹总数未读清'
        else:
            parts = [f'{start} → {self.total}'] if self.total != start else []
            if done:
                parts.append('、'.join(done))
            if self.total < TARGET_POINTS:
                why = reason or '没有允许的补法'
                detail = f'{FAILED[failed]}没做成：{why}' if failed else why
                parts.extend((f'还差 {TARGET_POINTS-self.total}', detail))
                _update_roam_note(report, TARGET_POINTS-self.total, failed, why, advice)
            text = '，'.join(parts)
        report.notes.append('足迹补满：' + text)
        daily.info_set('结果 · 足迹补满', text)
