"""OK 原生一键日常入口：每次点击运行执行一轮。"""
from ok import og
from src.tasks.BaseSPTask import BaseSPTask
from ok.task.exceptions import FinishedException, TaskDisabledException
from ok.ui.qt.kit import icon

from src.daily_flow.actions import ActionGateway
from src.daily_flow import battle_mode, daily_order, extras, reward_budget
from src.daily_flow.journal import ActionJournal
from src.daily_flow.local_profile import load_local_profiles
from src.daily_flow.modules.estate import EstateModule
from src.daily_flow.modules.detective import DetectiveModule
from src.daily_flow.modules import estate_assist, gift, gift_plan
from src.daily_flow.modules.mail import MailModule
from src.daily_flow.modules.menu_rewards import AchievementModule, ReputationModule
from src.daily_flow.modules.roam import RoamModule
from src import task_settings, weekly_ledger_ui
from src.daily_flow import consumption_plan as consumption
from src.daily_flow.modules import (combat, energy_refill, training_run, weekly_plan_runner, weekly_review,
                                    weekly_review_runner)
from src.daily_flow.modules.daily_training import DailyTraining, DailyTrainingAll, DailyTrainingCount
from src.daily_flow.orchestrator import DailyOrchestrator
from src.daily_flow.contracts import ModuleResult, ModuleStatus
from src.daily_flow.daily_checkpoint_runtime import create_recorder_for_task, plan_order_and_digest
from src.daily_flow.report import (HEADLINE, PENDING_ROW, RESULT_COUNTS, RESULT_PREFIX, display_reason, insert_skipped,
                                   report_failure, result_rows)
from src.daily_flow.window_retry import INTERRUPTIONS


# 弹窗或失焦后等待窗口恢复的上限（秒）。超时则停止后续自动输入。
RESUME_WAIT_SECONDS = 60
TIMEOUT = '总超时（秒）'
WEEKLY_TOGGLE = '自动重案回顾'


def _insert_build_skips(report, skippeds, config, orders):
    """把未启动的历练/周本按各自模块的实际先后补进报告。"""
    for skipped in skippeds:
        key, default = (
            (daily_order.MODULES[skipped.module_id], weekly_plan_runner.WeeklyPlanModule.order)
            if skipped.module_id == weekly_plan_runner.WeeklyPlanModule.module_id
            else (training_run.training_options.AUTO, DailyTraining.order))
        order = daily_order.place(key, config, default)
        # 后续补项（如周本排在历练前）也必须看得见已经插入的跳过项。
        orders[skipped.module_id] = order
        insert_skipped(report, skipped, order, orders)


def migrate_config(raw, config):
    """迁移旧版历练设置并补上新消耗计划；原有预算、倍率、预留与明确授权保留，只收紧不放宽。

    旧版（没有「历练精力消耗」但有旧历练键）标记为「旧版预算」，仍按旧预算/倍率/预留/授权执行；
    全新配置保留默认「全部消耗」（自动历练总开关仍默认关闭）。
    """
    # 单独的「自动重案回顾」没有历练设置。照历练的旧文件处理，每次启动都会误报已关闭历练和消费授权。
    training = training_run.training_options.AUTO in config
    notes = list(training_run.migrate_daily(raw, config) or []) if training else []
    if '重案回顾（每周）' in raw:
        # config 已合并了新默认值；只有旧文件里还没有新键时才继承旧开关。
        if WEEKLY_TOGGLE not in raw:
            config[WEEKLY_TOGGLE] = raw.get('重案回顾（每周）') is True
            notes.append('已将旧重案回顾设置「重案回顾（每周）」迁移为「自动重案回顾」')
        raw.pop('重案回顾（每周）', None)
        config.pop('重案回顾（每周）', None)
    for old, new in (
        (consumption.LEGACY_WEEK_MODE_KEY, consumption.WEEK_MODE_KEY),
        (consumption.LEGACY_WEEK_PREVIEW_KEY, consumption.WEEK_PREVIEW_KEY),
        (weekly_review.LEGACY_LEDGER_UI_KEY, weekly_review.LEDGER_UI_KEY),
        (weekly_review_runner.LEGACY_ASSEMBLE_KEY, weekly_review_runner.ASSEMBLE_KEY),
    ):
        if old in raw:
            # 旧公开键改名：仅当新键未保存且类型与新默认一致时继承旧值，旧键不再落盘。
            notes += task_settings.rename(raw, config, {old: new})
            raw.pop(old, None)
            config.pop(old, None)
    if training:
        notes += consumption.migrate_training(raw, config)
    return notes + consumption.migrate_weekly(raw, config)


def preview(daily, config, shared, estimate):
    """只读单项配置，按已授权次数与最贵档位估算。没有游戏余额时只展示上界。"""
    from src.daily_flow.modules import coffee_reward, vine_reward, street_hunt, hotel_reward, hotel_special

    energy = shared.energy
    cost = estimate.cost or 1
    maximum = min(estimate.max_energy, energy.limit // cost * cost)
    total = 0
    for key in extras.chosen(config):
        other = extras.task_of(daily, key)
        if other is None:
            continue
        settings = other.config
        count = settings.get('领取次数', 0)
        if key == '希尔伯特旅馆' and settings.get(hotel_special.CFG_CLAIM_REWARD) is True:
            runs = settings.get('刷取次数', 1)
            multiple = settings.get(hotel_special.CFG_REWARD_MULT, hotel_special.REWARD_MULT_SINGLE)
            if type(runs) is int and 1 <= runs <= 99 and multiple in hotel_reward.BUTTONS:
                fee = hotel_reward.BUTTONS[multiple][0]
                maximum = min(energy.limit, maximum + min(2 * runs, energy.limit // fee) * fee)
        elif key == '速清空闲行程':
            total += reward_budget.idle_limit(settings) * coffee_reward.COST
        elif key == '自动刷狼人':
            total += street_hunt.settings(settings).claims * street_hunt.DEAREST
        elif key in ('咖啡工坊', '红藤秘弈') and type(count) is int and 0 <= count <= 10:
            total += count * (coffee_reward.COST if key == '咖啡工坊' else vine_reward.COST)
    if energy.journal_locked:
        maximum = 0
    yield f'精力上限 {energy.limit}，预留 {energy.reserve}，预计最多消耗 {maximum}'
    trip = shared.idle_trip
    if trip.journal_locked:
        total = 0
    yield f'空闲行程上限 {trip.limit}，预留 {trip.reserve}，预计最多消耗 {min(total, trip.limit)}'


class DailyUnifiedTask(BaseSPTask):
    manual_daily = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = icon('scan')
        self.name = '一键日常'
        self.description = '从大世界或主菜单开始。历练默认关闭，开启并授权后才消耗精力。按住 F10 停止。'
        self.instructions = ('从大世界或主菜单开始，依次处理城市地产、地产协助、邮件、声望奖励、成就奖励、历练、每日送礼、城中漫游/足迹和侦探行令。'
                             '地产协助默认关闭；开启后领取完成的协助，让原来的人接着去，再给空着的地产派角色，不花东西。'
                             '每日送礼默认关闭；开启后给同伴送他喜欢的礼物，不够时用古董币买，可以关掉购买或限制花费。'
                             '历练默认关闭；开启后按分类选择直达副本，另行授权才消耗精力。默认最高已解锁难度、单倍 30 精力，'
                             '可选双倍 60。不设固定场数：按实际余额、领取倍率、剩余预算和预留精力逐场决定，'
                             '每场结算核验后才继续。运行开始时显示本轮预计最多消耗。'
                             '还可以勾上旅馆、咖啡、红藤、刷狼人、悬赏和速清空闲行程：日常做完后依次接着跑，'
                             '用它们各自的设置，做完退回大世界，最后再领一次足迹和行令。这几项默认都关闭。'
                             '窗口失焦、遮挡、手动操作或按住 F10 时停止并松开按键。')
        self.default_config.update({
            '城市地产': True,
            estate_assist.ENABLED: False,
            '邮件': True,
            '声望奖励': True,
            '成就奖励': True,
        })
        training_run.configure(self, daily=True)
        from src import consumption_ui
        consumption_ui.configure_training(self)
        consumption_ui.configure_weekly(self)
        self.default_config.update({
            WEEKLY_TOGGLE: False,
            combat.ATTACK: True,
            combat.OPTIONAL['parry']: True,
            combat.OPTIONAL['dodge']: True,
            combat.FINISH: False,
            '城中漫游/足迹': True,
            '侦探行令': True,
            **gift_plan.DEFAULTS,
            **reward_budget.DEFAULTS,
            **dict.fromkeys(extras.TASKS, False),
            '保存执行报告': True,
            TIMEOUT: 600,
            weekly_review_runner.STAGE_KEY: weekly_review_runner.STAGE,
            weekly_review_runner.ASSEMBLE_KEY: False,
            daily_order.KEY: [],
        })
        self.config_type[TIMEOUT] = {'min': 60, 'max': 3600}
        self.config_type.update(gift_plan.CONFIG_TYPE)
        self.config_type.update(reward_budget.CONFIG_TYPE)
        self.config_type[WEEKLY_TOGGLE] = {
            'sub_configs': {True: [consumption.WEEK_MODE_KEY,
                                    weekly_review_runner.STAGE_KEY, weekly_review_runner.ASSEMBLE_KEY]},
        }
        self.config_type[weekly_review.LEDGER_UI_KEY] = {
            'type': 'button', 'buttons': weekly_ledger_ui.ledger_buttons()}
        self.config_type[weekly_review_runner.STAGE_KEY] = {
            'type': 'drop_down', 'options': [weekly_review_runner.STAGE, *weekly_review_runner.STAGE_NAMES]}
        task_settings.arrange(
            self, [training_run.training_options.AUTO],
            [WEEKLY_TOGGLE, '城市地产', estate_assist.ENABLED,
             '邮件', '声望奖励', '成就奖励', '城中漫游/足迹', '侦探行令', gift_plan.ENABLED, combat.ATTACK, combat.OPTIONAL['parry'],
             combat.OPTIONAL['dodge'], combat.FINISH, *extras.TASKS, '保存执行报告', training_run.RATE, training_run.BUDGET,
             training_run.RESERVE, energy_refill.LIMIT, reward_budget.ENABLED, consumption.TRAIN_MODE_KEY,
             consumption.EDIT_TRAIN_PLAN_KEY, consumption.TRAIN_PREVIEW_KEY, TIMEOUT, weekly_review.LEDGER_UI_KEY],
            descriptions={reward_budget.ENABLED: reward_budget.DESCRIPTION,
                          **combat.DESCRIPTIONS, combat.ATTACK: '仅在本轮开启并授权的历练战斗中生效。',
                          WEEKLY_TOGGLE: '开启后自动处理重案回顾每周奖励。',
                          weekly_review_runner.STAGE_KEY: '选择要挑战的阶段；最高已解锁需要进入副本后确认。',
                          weekly_review_runner.ASSEMBLE_KEY: '默认不改反应釜。尚未适配，开启时重案回顾会拒绝执行。',
                          weekly_review.LEDGER_UI_KEY: '查看或清除本机本周的重案回顾耗尽缓存；清除后会重新向游戏确认次数。',
                          **estate_assist.DESCRIPTIONS, **gift_plan.DESCRIPTIONS, **extras.DESCRIPTIONS},
            tips=combat.TIPS)

    def load_config(self):
        # 迁移出错时关闭消费授权，等用户重新确认。
        task_settings.load(self, super().load_config, migrate_config, {training_run.ALLOW: False})

    def build_modules(self):
        try:
            profiles = load_local_profiles()
        except ValueError as error:
            self.log_warning(f'本地配置无效，邮件、声望奖励、成就奖励、漫游和行令不运行：{error}', screenshot=False)
            profiles = {}
        config = getattr(self, 'config', None) or self.default_config
        estimate = training_run.estimate(config, daily=True)
        shared = getattr(self, 'shared_budget', None)
        if shared is not None:
            for name, line in zip(('共享精力预览', '共享行程预览'), preview(self, config, shared, estimate)):
                self.info_set(name, line)
        self.info_set(training_run.ESTIMATE, ('单项上限，仍受共享预算限制。' if shared else '') + estimate.text())
        options = training_run.training_options
        target = options.selected(config, daily=True)
        self._build_skips = []
        training = []
        auto = config.get(options.AUTO) is True
        new_plan = training_run.new_plan_active(config)
        if auto and new_plan:
            # 一键日常的新消耗计划：次数消耗按每个副本的预算与倍率逐场执行；
            # 全部消耗按进入任务时实读的精力分配。两者都要求原有的「允许消耗精力领奖」。
            mode = config.get(consumption.TRAIN_MODE_KEY)
            title, reason, entries = '历练', None, ()
            if mode == consumption.MODE_COUNT:
                entries = consumption.training_count_entries_from_config(config) or ()
                chosen = ' / '.join(name for name, _ in entries)
                title = f'历练 · 次数消耗 · {chosen}' if chosen else '历练 · 次数消耗'
                reason = consumption.execution_reason_for_training(config)
            elif mode == consumption.MODE_ALL:
                title = '历练 · 全部消耗'
                reason = consumption.execution_reason_for_training(config)
            else:
                reason = consumption.execution_reason_for_training(config) or '未选择精力消耗方式，不会自动历练'
            if not reason and config.get(training_run.ALLOW) is not True:
                reason = f'未授权消耗精力（「{training_run.ALLOW}」未开启）'
            if reason:
                self.info_set('历练', reason)
                self._build_skips.append(ModuleResult(DailyTraining.module_id, ModuleStatus.NOT_AUTHORIZED,
                                                      title, DailyTraining.evidence_level, note=reason))
            elif mode == consumption.MODE_COUNT:
                training = [DailyTrainingCount(config.get(consumption.RATE_KEY, consumption.RATE_AUTO), entries)]
            else:
                training = [DailyTrainingAll(consumption.training_all_targets_from_config(config))]
        else:
            target = options.selected(config, daily=True)
            if target != training_run.OFF and (target not in training_run.TARGETS or not training_run.authorized(self)):
                reason = ('跳过重案回顾，尚未适配编队' if target == '永恒与瞬息'
                          else '已跳过，请选择分类和副本，并允许消耗精力领奖')
                self.info_set('历练', reason)
                title = f'历练 · {target}' if target in training_run.TARGETS else '历练'
                self._build_skips.append(ModuleResult(DailyTraining.module_id, ModuleStatus.NOT_AUTHORIZED,
                                                      title, DailyTraining.evidence_level,
                                                      note=reason.removeprefix('已跳过，')))
                target = training_run.OFF
            training = [DailyTraining(target)] if target != training_run.OFF else []
        weekly_enabled = config.get(WEEKLY_TOGGLE) is True
        weekly_reason = consumption.execution_reason_for_weekly(config) if weekly_enabled else None
        if weekly_reason:
            self.info_set('重案回顾（每周）', weekly_reason)
            self._build_skips.append(ModuleResult(weekly_review_runner.WeeklyReviewModule.module_id,
                                                  ModuleStatus.NOT_AUTHORIZED, '重案回顾（每周）',
                                                  weekly_review_runner.WeeklyReviewModule.evidence_level,
                                                  note=weekly_reason))
        return daily_order.apply([
            EstateModule(),
            estate_assist.EstateAssistModule(),
            MailModule(profiles.get('mail')),
            ReputationModule(profiles.get('reputation')),
            AchievementModule(profiles.get('achievement')),
            *([weekly_plan_runner.WeeklyPlanModule(consumption.weekly_plan(config).allocations)]
              if weekly_enabled and not weekly_reason else []),
            *training,
            gift.GiftModule(),  # 足迹里有「向任意角色送出1份礼物」，先送再领
            RoamModule(profiles.get('roam')),
            DetectiveModule(profiles.get('detective')),
        ], config)

    def check_exit_policy(self):
        if self.executor.exit_event.is_set():
            raise FinishedException()
        if (getattr(self, 'exit_after_task', False) or getattr(self.executor, 'exit_after_task', False)
                or getattr(self, 'config', {}).get('Exit After Task')):
            self.log_warning('一键日常不允许完成后退出游戏，请先关闭该设置。', screenshot=False)
            raise TaskDisabledException()
        gateway = getattr(self, '_training_gateway', None)
        if gateway is not None and gateway.expired():
            raise RuntimeError('一键日常总超时，停止历练')

    def check_runtime(self):
        self.check_exit_policy()
        self.executor.check_enabled()
        shared = getattr(self, 'shared_budget', None)
        if shared is not None:
            shared.check(self.config)

    def prepare_daily(self, lease, journal):
        self._daily_simple_confirmed = False
        if not battle_mode.available():
            self.info_set('操作模式', '缺少设置模板，未切换')
            return
        self.check_runtime()
        journal.assert_clear()
        native = self.executor.interaction.foreground_input()
        try:
            battle_mode.ensure_simple(self, native, lease, journal)
            self._daily_simple_confirmed = True
        finally:
            if native in native.hwnd_window.visible_monitors:
                native.hwnd_window.visible_monitors.remove(native)

    def recover_daily(self, next_module, lease, gateway):
        # 不按键。用下一项的原生识别器确认入口；有待核验记录时不试图恢复。
        from src.daily_flow.modules.pc_ui import ENTRY
        from src.daily_flow.modules.reward_ui import HOME, MENU, PC, NativeReader, NativeRewardDriver, Profile
        self.check_runtime()
        gateway.journal.assert_clear()
        mode = getattr(next_module, 'mode', 'roam')
        if mode not in ENTRY:
            return None
        native = self.executor.interaction.foreground_input()
        try:
            driver = NativeRewardDriver(native, self, lease, gateway, allowed_actions=())
            read = NativeReader(self, driver, Profile(execution_scope=PC), mode,
                                page_reader=getattr(next_module, 'page_reader', None))
            previous = None
            # 首轮加三轮只读复核，保留同一窗口和独立新帧检查。
            from src.daily_flow.window_retry import INTERRUPTIONS
            for index in range(24):
                if INTERRUPTIONS.hard_stop is not None or INTERRUPTIONS.blocked is not None:
                    return None
                if index and index % 6 == 0:
                    self.info_set('返回复核', f'{index // 6}/3')
                gateway.journal.assert_clear()
                if gateway.expired():
                    return None
                view = read()
                confirmed = ('home' if view.page == HOME else 'menu' if
                             view.page == MENU and getattr(next_module, 'supports_menu', False)
                             and view.target(ENTRY[mode]) is not None else None)
                if confirmed and previous == view:
                    return confirmed
                previous = view if confirmed else None
                self.sleep(.15)
            return None
        finally:
            monitors = native.hwnd_window.visible_monitors
            if native in monitors:
                monitors.remove(native)

    def wait_window_ready(self, lease, gateway):
        """弹窗或失焦后只读等待：不切前台、不发送输入。窗口连续 2 秒可用才继续。"""
        from time import monotonic
        from src.estate_live import window_ready
        from src.daily_flow.window_retry import wait_until_ready

        def check():
            self.check_runtime()
            lease.assert_valid()
            if gateway.journal.has_pending() or gateway.expired():
                raise RuntimeError('有待核验记录或已超时，不再等待')

        try:
            return wait_until_ready(window_ready, check=check, sleep=self.sleep, clock=monotonic,
                                    timeout=RESUME_WAIT_SECONDS)
        except RuntimeError as error:
            self.info_set('窗口打断', f'停止等待：{error}')
            return False

    def preview_checkpoint_identity(self, path, cancelled):
        from src.daily_checkpoint_context import preview_identity
        return preview_identity(self, path, cancelled)

    def run(self):
        config = dict(getattr(self, 'config', None) or self.default_config)
        # 一次性手动任务。显式禁用始终优先，旧设置无需迁移。
        config.setdefault('自动执行授权', True)
        config.setdefault('侦探行令', False)
        config.setdefault(gift_plan.ENABLED, False)
        config.setdefault(estate_assist.ENABLED, False)
        if not getattr(self, 'weekly_only', False):
            config.setdefault(WEEKLY_TOGGLE, False)
        # 同一任务实例可能仍在执行。取得轮次权之前不能替换它的预算或重置进度。
        weekly_only = getattr(self, 'weekly_only', False) is True
        # 单独运行周本只借用共享轮次权与待核检查，不写一键日常断点。
        recorder = create_recorder_for_task(self, config, persist=not weekly_only)
        if not recorder.try_begin():
            self.log_warning('已有正在执行的一键日常，跳过重复启动以保护旧断点', screenshot=False)
            return
        last_report = None
        journal = None

        def _started():
            # 主流程与仅追加玩法共用这次核对。必须先取得各自的窗口租约、通过待核检查。
            if recorder.activated:
                return
            from src.daily_checkpoint_context import read_bound_identity
            recorder.activate()
            if recorder.persist:
                identity = read_bound_identity(self, recorder.store.path, create=True)
                recorder.account_digest = identity.account_digest
                recorder.cycle_key = identity.cycle_key

        def _on_progress(rep, stage, exc=None):
            nonlocal last_report
            last_report = rep
            if stage == 'acquired':
                _started()
                return
            if self.shared_budget is not None:
                self.shared_budget.check_records(journal)
            recorder.on_progress(rep, exc=exc)

        try:
            self.shared_budget = reward_budget.SharedBudget.start(config)
            self.check_runtime()
            self._daily_simple_confirmed = False
            journal = ActionJournal()
            if self.shared_budget is not None:
                self.shared_budget.check_records(journal)
            gateway = ActionGateway(self, journal)
            self.clear_results()
            modules = self.build_modules()
            if not recorder.order:
                recorder.order, recorder.config_digest = plan_order_and_digest(
                    config, daily=self, fallback_order=[m.module_id for m in modules])
            self.checkpoint_journal = journal
            self._checkpoint_progress = _on_progress
            self._extra_started = _started
            orchestrator = DailyOrchestrator(
                self, modules, gateway, config=config,
                propagate_exceptions=(FinishedException, TaskDisabledException),
                on_progress=_on_progress)
            report = orchestrator.run()
            last_report = report
            orders = {module.module_id: getattr(module, 'order', 0) for module in modules}
            _insert_build_skips(report, getattr(self, '_build_skips', ()), config, orders)
            recorder.on_progress(report)
            more = extras.chosen(config)
            if more and extras.run(self, report, more):
                self.claim_again(config, report)
            if self.shared_budget is not None:
                self.shared_budget.check_records(journal)
                for name, note in zip(('共享精力结算', '共享行程结算'), self.shared_budget.summary()):
                    report.notes.append(note)
                    self.info_set(name, note)
                recorder.on_progress(report)
            self.show_results(report)
        except BaseException as exc:
            if last_report is not None:
                if self.shared_budget is not None and journal is not None:
                    self.shared_budget.check_records(journal)
                recorder.on_progress(last_report, exc=exc)
            raise
        finally:
            self._extra_started = None
            self._checkpoint_progress = None
            self.checkpoint_journal = None
            recorder.close()
        try:
            if config.get('保存执行报告', True):
                try:
                    path = report.save()
                    self.info_set('执行报告', str(path))
                except OSError as error:
                    report.notes.append(f'报告保存失败：{type(error).__name__}')
                    self.log_warning(f'执行报告写入失败：{type(error).__name__}', screenshot=False)
        finally:
            self.info_set('任务结果', report.summary())
            og.my_app.ready.emit(None, report.to_observation())

    def claim_again(self, config, report):
        """接着跑的任务也会推进足迹和行令，最后再领一次。没有新的可领时，保留前面那次的结果；没领成时两次都写明。"""
        if INTERRUPTIONS.hard_stop or extras.stopped(report):
            return
        modules = [module for module in self.build_modules() if module.module_id in ('roam', 'detective')
                   and config.get(daily_order.MODULES[module.module_id]) is True]
        if not modules:
            return
        with daily_order.aside(self):
            again = DailyOrchestrator(self, modules, ActionGateway(self, ActionJournal()), config=config,
                                      propagate_exceptions=(FinishedException, TaskDisabledException)).run()
        fine = ModuleStatus.COMPLETED, ModuleStatus.SKIPPED_NO_WORK
        earlier = {module.module_id for module in report.modules if module.status in fine}
        for module in again.modules:
            if module.status not in (*fine, ModuleStatus.UNCERTAIN) and module.module_id in earlier:
                module.status, module.note = ModuleStatus.PARTIAL, f'前面已经领过，最后再领一次没有做成：{display_reason(module)}'
        report.modules += [module for module in again.modules if module.status is not ModuleStatus.SKIPPED_NO_WORK]
        report.notes += again.notes
        report.action_count += again.action_count
        report.verified_count += again.verified_count
        report.returned_home, report.returned_menu = again.returned_home, again.returned_menu
        report.pending = report.pending or again.pending
        status = report.overall_status
        if again.pending:
            status = again.overall_status
        elif status == 'completed' and again.overall_status != 'completed':
            status = 'not_returned' if again.overall_status == 'not_returned' else 'partial'
        report.finish(status)
        cb = getattr(self, '_checkpoint_progress', None)
        if callable(cb):
            cb(report, 'claim_again_done')

    def clear_results(self):
        """去掉上一轮的逐项结果，避免本轮未出现的项目残留。"""
        info = getattr(self, 'info', None)
        if isinstance(info, dict):
            for key in [key for key in info if key in (HEADLINE, RESULT_COUNTS, PENDING_ROW, *estate_assist.RESULTS,
                                                      '共享精力预览', '共享行程预览', '共享精力结算', '共享行程结算')
                        or str(key).startswith(RESULT_PREFIX)]:
                del info[key]
        daily_order.forget(self)

    def show_results(self, report):
        # 逐项写入任务信息，保存报告关闭或失败时也能在任务页查看。
        try:
            line = report_failure(report).headline()
        except Exception as error:  # 说明出错时退回原来的摘要，照常显示、保存和弹出结果
            line = report.summary()
            self.log_warning(f'结论未能生成：{type(error).__name__}', screenshot=False)
        self.info_set(HEADLINE, line)
        for key, value in result_rows(report):
            self.info_set(key, value)
