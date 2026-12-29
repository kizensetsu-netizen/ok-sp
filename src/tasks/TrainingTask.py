"""已验证布局的历练，复用战斗入口的窗口检查与配置。默认单场，可按场数和总预算连续挑战。"""
from dataclasses import replace

from src.daily_flow.actions import acquire_window_lease
from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import (
    combat, energy_refill, training_goal, training_options, training_queue, training_run)
from src.daily_flow.modules.training_nav import prepare
from src.daily_flow import battle_mode
from src import task_settings
from src.daily_flow import stop_outcome
from src.tasks.CombatTask import TIMEOUT, CombatTask


class TrainingTask(CombatTask):
    evidence = ((training_run.EFFECTIVE, '有效场数'), ('历练导航', '最后导航状态'), ('历练补找', '补找'), *CombatTask.evidence)
    _receipt = _queue = None  # 本轮回执和队列进度，只供停止说明读取
    _potions = None  # 本次运行已用的体力药，按培养目标换副本时合并计数

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = '自动历练'
        self.description = '从大世界、主菜单或历练页开始，打最高已解锁难度。授权后才消耗精力。按住 F10 停止。'
        self.instructions = ('从大世界、主菜单或历练页开始。自动打最高已解锁难度，默认一场。授权后默认单倍 30 精力，可选双倍 60 精力。'
                             '可设连续挑战场数、本轮总预算（含首场）和预留精力。运行开始时显示本轮预计最多消耗。战斗中接手不领奖，也不续战。'
                             '也可编排多个副本的队列，各项共用本轮预算。窗口失焦、遮挡、手动操作或按住 F10 时停止并松开按键。')
        self.default_config.pop(combat.SINGLE, None)
        training_run.configure(self)
        training_queue.configure(self)
        self.default_config.update({training_goal.GOAL: True, training_goal.ONLY: False})
        self.config_type[training_goal.GOAL] = {'sub_configs': {True: [training_goal.ONLY]}}
        self.arrange_settings()

    def arrange_settings(self):
        ENABLE, QUEUE = training_queue.ENABLE, training_queue.QUEUE
        descriptions = getattr(self, 'config_description', {})
        tips = {key: descriptions[key] for key in (ENABLE, QUEUE) if key in descriptions}
        task_settings.arrange(
            self, [training_run.TARGET, training_goal.GOAL, training_run.ALLOW, training_run.RATE, energy_refill.LIMIT],
            [combat.ATTACK, combat.OPTIONAL['parry'], combat.OPTIONAL['dodge'], combat.FINISH, combat.LOCK_ONCE,
             '大招 Q', '技能 E', training_run.RUNS, training_run.BUDGET, training_run.RESERVE,
             ENABLE, QUEUE, battle_mode.restore_option(self), TIMEOUT],
            descriptions={**combat.DESCRIPTIONS,
                          training_goal.GOAL: '打培养目标列表里第一个能自动打的，没有才打上方副本。',
                          training_goal.ONLY: '关：看全部材料。开：只看当前危情等级用得上的材料。',
                          ENABLE: '开启后按队列执行，忽略上方副本。',
                          QUEUE: '点「修改」添加「分类 · 副本 · 场数」，最多 8 项。',
                          TIMEOUT: '整轮合计（队列按每项算），连打多场时要调大。'},
            tips={**combat.TIPS, **tips,
                  training_goal.GOAL: '每次运行开始时读一次历练页的「培养目标」，整轮打同一个副本；'
                                      '周本、采集、大世界敌人和还不能快速移动的副本会跳过。'
                                      '未允许消耗精力、启用历练队列，或从战斗中、副本入口页开始时不生效。',
                  training_goal.ONLY: '读列表前会把游戏里的同名开关拨成和这里一致，之后不拨回。'})

    def migrate_config(self, raw, config):
        notes = super().migrate_config(raw, config)
        # 升级前自己选过别的副本或在用队列的，保持原来的打法。
        if training_goal.GOAL not in raw and (raw.get(training_queue.ENABLE) is True
                                              or training_options.selected(config) != training_run.EXERCISE):
            dict.__setitem__(config, training_goal.GOAL, False)
            notes.append(f'已选过副本，「{training_goal.GOAL}」保持关闭')
        return notes

    def describe(self, outcome, info, run):
        if self._queue is not None:
            return stop_outcome.queue_result(self.name, outcome, info, run, self._queue)
        found = stop_outcome.training_result(self.name, outcome, info, run, self._receipt)
        fee = training_run.cost(self)
        if found.quiet and not found.action and fee and self.config.get(training_run.RUNS) == 1:
            # 场数默认 1，藏在高级设置里；只填预算也还是一场。
            budget = '' if self.config.get(training_run.BUDGET) >= 2*fee else f'，并填写「{training_run.BUDGET}」'
            return replace(found, action=f'想多打几场，在高级设置调大「{training_run.RUNS}」{budget}')
        return found

    def extra_lines(self, outcome, info, run):
        lines = super().extra_lines(outcome, info, run)
        if self._queue is not None:
            chain = stop_outcome._chain(outcome if isinstance(outcome, BaseException) else None)
            return ['', *stop_outcome.queue_lines(self._queue, chain, run, outcome), '', *lines]
        return lines

    def _show_rounds(self, receipt, reason):
        if receipt.planned_runs is None:  # 场数或预算设置未通过，未读出计划场数
            self.info_set(training_run.VERIFIED, '未开始')
        else:
            verified = sum(r.verified for r in receipt.rounds)
            self.info_set(training_run.VERIFIED, f'{verified}/{receipt.planned_runs}')
        if reason:
            self.info_set(training_run.STOP, stop_outcome.shown_text(reason))

    def _refuse(self, reason):
        # 设置无法唯一解析或不允许消费：只写原因，不做任何输入。
        self.info_set(training_run.ESTIMATE, f'不消耗精力：{reason}')
        self.info_set(training_run.VERIFIED, '未开始')
        self.info_set(training_run.STOP, stop_outcome.shown_text(reason))
        self.show_outcome(training_run.TrainingSkip(reason), reason)

    def _show_queue(self, report, reason):
        self.info_set(training_run.VERIFIED, f'{report.verified}/{report.planned}')
        self.info_set(training_queue.RESULT, stop_outcome.shown_text(report.text()))
        if reason:
            self.info_set(training_run.STOP, stop_outcome.shown_text(reason))

    def _run_queue(self, native, lease, journal):
        plan = training_queue.estimate(self.config)
        if plan.reason:
            self._refuse(plan.reason)
            return
        self.info_set(training_run.ESTIMATE, plan.text())
        self.info_set(training_queue.PLAN, plan.plan_text())
        report = training_queue.QueueReport.of(plan.items)  # 展示与执行共用同一份计划快照
        self._queue = report
        try:
            result = training_queue.run_queue(self, native, lease, journal, plan, report, prepare=prepare)
        except training_run.TrainingSkip as error:
            self._show_queue(report, report.stop or str(error))
            self.show_outcome(error, f'未继续历练队列，{error}')
            return
        except Exception as error:
            # 结果不明、失焦或手动停止：显示逐项进度后照常上抛，不继续下一项，不重试。
            self._show_queue(report, report.stop or str(error) or type(error).__name__)
            raise
        self._show_queue(report, report.stop)
        self.check_exit_policy()
        if not report.stop:
            battle_mode.put_back(self, native, lease, journal)
        self.show_outcome(result)

    def _run_goal(self, native, lease, journal):
        """按培养目标打。确认没有能打的返回 False，由调用方改打上方副本。"""
        # 副本运行时才读出，场数和费用与具体副本无关，先用默认副本预估。
        group = training_options.DEFAULT_GROUP
        plan = training_run.estimate({**self.config, training_run.TARGET: group, group: training_run.EXERCISE})
        if plan.reason:
            self._refuse(plan.reason)
            return True
        self.info_set(training_run.ESTIMATE, plan.text())

        def play(target):
            return self._run_target(native, lease, journal, target, goal=True)

        selection = training_goal.Selection()
        try:
            selection.run(self, native, lease, journal, prepare, play)
        except training_goal.ReturnFailed as error:
            self.show_outcome(error, str(error))
        except training_run.TrainingSkip as error:
            self._refuse(str(error))
        if selection.fallback is not None:
            self.info_set(training_goal.RESULT, stop_outcome.shown_text(f'{selection.fallback}，改打上方副本'))
            return False
        return True

    def _run_target(self, native, lease, journal, target, *, goal=False):
        """打一个副本。按培养目标运行时，未入场且确认不能直达则返回原因，由调用方换下一个。"""
        def chosen():
            return target if self.config.get(training_goal.GOAL) is True else None

        receipt = training_run.TrainingReceipt(planned_runs=None)  # run_training 读出策略后写入
        self._receipt, skipped = receipt, None
        try:
            result = training_run.run_training(self, native, lease, journal, prepare=prepare, target=target,
                                               receipt=receipt, potions=self._potions, **({'chosen': chosen} if goal else {}))
        except training_run.TrainingSkip as error:
            if goal and training_goal.can_retry(error, journal, receipt):
                return str(error)
            result, skipped = f'未继续历练，{error}', error
            if receipt.planned_runs is None:
                self._show_rounds(receipt, str(error))
        except Exception as error:
            # 窗口失效、用户停止或回执不明：只显示进度和原因，异常照常上抛，不重试。
            self._show_rounds(receipt, str(error) or type(error).__name__)
            raise
        if receipt.planned_runs is not None:
            verified = sum(r.verified for r in receipt.rounds)
            self._show_rounds(receipt, None if verified >= receipt.planned_runs
                              else str(result).splitlines()[-1])
        self.check_exit_policy()
        if not skipped:
            battle_mode.put_back(self, native, lease, journal)
        self.show_outcome(skipped or result, result)
        return None

    @stop_outcome.reported
    def run(self):
        self._receipt = self._queue = None
        self._potions = []
        self.check_exit_policy()
        journal = ActionJournal()
        with acquire_window_lease() as lease:
            self.note_start(journal)
            journal = journal.for_module('training')
            journal.assert_clear()
            native = self.executor.interaction.foreground_input()
            battle_mode.begin(self)
            try:
                try:
                    queue = training_queue.read(self.config)
                except training_queue.QueueError as error:
                    self._refuse(str(error))
                    return
                if queue:
                    self._run_queue(native, lease, journal)
                    return
                if (self.config.get(training_goal.GOAL) is True and training_run.authorized(self)
                        and self._run_goal(native, lease, journal)):
                    return
                self.info_set(training_run.ESTIMATE, training_run.estimate(self.config).text())
                target = training_options.selected(self.config)
                if target not in training_run.TARGETS:
                    reason = '重案回顾目前不自动进入编队' if target == '永恒与瞬息' else '请先选择分类和副本'
                    self.show_outcome(training_run.TrainingSkip(reason), reason)
                    return
                self._run_target(native, lease, journal, target)
            finally:
                battle_mode.put_back(self)
                monitors = native.hwnd_window.visible_monitors
                if native in monitors:
                    monitors.remove(native)
