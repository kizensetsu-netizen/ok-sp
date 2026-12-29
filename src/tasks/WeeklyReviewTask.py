"""OK 原生手动入口：单独执行一次重案回顾（每周）。"""
from ok import BaseTask
from ok.ui.qt.kit import icon

from src.daily_flow import battle_mode
from src import task_settings, weekly_ledger_ui
from src import consumption_ui
from src.daily_flow import consumption_plan as consumption
from src.daily_flow.contracts import ModuleResult, ModuleStatus
from src.daily_flow.modules import combat, weekly_plan_runner, weekly_review, weekly_review_runner
from src.daily_flow.modules.weekly_review_runner import WeeklyReviewModule
from src.tasks.DailyUnifiedTask import TIMEOUT, WEEKLY_TOGGLE, DailyUnifiedTask


FIGHT = [combat.ATTACK, combat.OPTIONAL['parry'], combat.OPTIONAL['dodge'], combat.FINISH]


class WeeklyReviewTask(DailyUnifiedTask):
    """复用一键日常的窗口/超时/异常收尾，只执行重案回顾模块。"""

    weekly_only = True

    def __init__(self, *args, **kwargs):
        BaseTask.__init__(self, *args, **kwargs)
        self.icon = icon('scan')
        self.name = '自动重案回顾'
        self.description = '从大世界或主菜单开始，检查并挑战重案回顾；选择精力消耗方式后才执行；按住 F10 停止。'
        self.instructions = ('从大世界或主菜单开始，进入重案回顾并挑战所选阶段。次数用尽时跳过；'
                             '先选择次数消耗或全部消耗，未选择不会挑战或领奖。'
                             '窗口失焦、遮挡、手动操作或按住 F10 时停止并松开按键。')
        self.default_config.update({
            weekly_review_runner.STAGE_KEY: weekly_review_runner.STAGE,
            **{key: key != combat.FINISH for key in FIGHT},  # 和一键日常里打重案回顾时一样
            '保存执行报告': True,
            TIMEOUT: 600,
        })
        consumption_ui.configure_weekly(self)
        # 手动入口只跑重案回顾，视作已选择该玩法：不把日常的“自动重案回顾”开关带进断点摘要。
        self.default_config.pop(WEEKLY_TOGGLE, None)
        self.config_type.pop(WEEKLY_TOGGLE, None)
        self.config_type.update({
            weekly_review_runner.STAGE_KEY: {
                'type': 'drop_down', 'options': [weekly_review_runner.STAGE, *weekly_review_runner.STAGE_NAMES]},
            TIMEOUT: {'min': 60, 'max': 3600},
            weekly_review.LEDGER_UI_KEY: {'type': 'button', 'buttons': weekly_ledger_ui.ledger_buttons()},
        })
        task_settings.arrange(
            self,
            [consumption.WEEK_MODE_KEY, weekly_review_runner.STAGE_KEY],
            [*FIGHT, battle_mode.restore_option(self), '保存执行报告', TIMEOUT, weekly_review.LEDGER_UI_KEY],
            descriptions={
                **{key: combat.DESCRIPTIONS[key] for key in FIGHT},
                weekly_review_runner.STAGE_KEY: '选择要挑战的阶段；最高已解锁需要进入副本后确认。',
                weekly_review.LEDGER_UI_KEY: '查看或清除本机本周的重案回顾耗尽缓存；清除后会重新向游戏确认次数。',
            },
            tips={**{key: combat.TIPS[key] for key in FIGHT if key in combat.TIPS},
                  consumption.WEEK_MODE_KEY: '每次领奖固定消耗 60 精力；结果不明时保留待核验记录。'},
        )

    def build_modules(self):
        self._build_skips = []
        reason = consumption.execution_reason_for_weekly(self.config)
        if reason:
            self.info_set('重案回顾（每周）', reason)
            self._build_skips.append(ModuleResult(WeeklyReviewModule.module_id, ModuleStatus.NOT_AUTHORIZED,
                                                  '重案回顾（每周）', WeeklyReviewModule.evidence_level, note=reason))
            return []
        plan = consumption.weekly_plan(self.config)
        if not plan.ok:
            self.info_set('重案回顾（每周）', plan.error)
            self._build_skips.append(ModuleResult(WeeklyReviewModule.module_id, ModuleStatus.NOT_AUTHORIZED,
                                                  '重案回顾（每周）', WeeklyReviewModule.evidence_level, note=plan.error))
            return []
        return [weekly_plan_runner.WeeklyPlanModule(plan.allocations)]
