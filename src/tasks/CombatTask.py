"""单场战斗的高级入口和命令行入口。"""
from src.tasks.BaseSPTask import BaseSPTask
from ok.task.exceptions import TaskDisabledException
from ok.ui.qt.kit import icon

from src import task_registry, task_settings
from src.daily_flow import extras, stop_outcome
from src.daily_flow.actions import acquire_window_lease
from src.daily_flow import battle_mode
from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import combat
from src.daily_flow.modules.combat import ATTACK, LOCK_ONCE, OPTIONAL, SINGLE, run_combat

TIMEOUT = '总超时（秒）'


class CombatTask(stop_outcome.StopReport, BaseSPTask):
    evidence = (('取帧过慢', '取帧过慢'), ('普攻释放', '普攻释放'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = icon('scan')
        self.name = '自动战斗'
        self.entry_text = '打完这一场就停，开打前会自己切成简化模式'
        self.description = self.entry_text + '。按住 F10 停止。'
        self.instructions = ('从主菜单或大世界启动时会先检查并切换到简化模式。已在战斗中请先切好简化模式。默认长按左键普攻，'
                             '看到时缓中央的化解或闪避提示时按一次右键或 Shift；Q/E 默认交给游戏处理。'
                             '窗口失焦、遮挡、手动操作或按住 F10 时停止并松开按键。')
        # 普攻、格挡、闪避默认开启；开场锁敌、无计时战斗和 Q/E 默认关闭。已保存的选择保持不变。
        self.default_config.update({ATTACK: True, OPTIONAL['parry']: True, OPTIONAL['dodge']: True,
                                    combat.FINISH: False, LOCK_ONCE: False, SINGLE: False, '大招 Q': False, '技能 E': False,
                                    TIMEOUT: 300})
        self.config_type[TIMEOUT] = {'min': 10, 'max': 900}
        if type(self) is CombatTask:  # 子类改完自身设置后再排
            self.entry_title = '只打一场'
            self.arrange_settings()

    def post_init(self):
        super().post_init()
        if type(self) is CombatTask:
            host = task_registry.definition(self).advanced_for
            self.visible = not any(type(t).__name__ == host and t.visible for t in self.executor.trigger_tasks)

    def arrange_settings(self):
        task_settings.arrange(
            self, [ATTACK, OPTIONAL['parry'], OPTIONAL['dodge']],
            [battle_mode.restore_option(self), combat.FINISH, LOCK_ONCE, SINGLE, '大招 Q', '技能 E', TIMEOUT],
            descriptions=combat.DESCRIPTIONS, tips=combat.TIPS)

    def load_config(self):
        task_settings.load(self, super().load_config, self.migrate_config)

    def migrate_config(self, raw, config):
        return task_settings.rename(raw, config, combat.RENAMED)

    def check_exit_policy(self):
        if (getattr(self, 'exit_after_task', False)
                or getattr(self.executor, 'exit_after_task', False)
                or self.config.get('Exit After Task')):
            self.log_warning('战斗任务不允许完成后退出游戏，请先关闭该设置。', screenshot=False)
            raise TaskDisabledException()

    def describe(self, outcome, info, run):
        return stop_outcome.combat_result(self.name, outcome, info, run)

    def task_journal(self, journal):
        return journal

    @stop_outcome.reported
    def run(self):
        self.check_exit_policy()
        journal = ActionJournal()
        with acquire_window_lease() as lease:
            self.note_start(journal)
            journal = self.task_journal(journal)
            journal.assert_clear()
            native = self.executor.interaction.foreground_input()
            battle_mode.begin(self)
            try:
                extras.notify_started(self)
                result = self.run_flow(native, lease, journal)
                self.check_exit_policy()
                battle_mode.put_back(self, native, lease, journal)
                self.show_outcome(result)
            finally:
                battle_mode.put_back(self)
                monitors = native.hwnd_window.visible_monitors
                if native in monitors:
                    monitors.remove(native)

    def run_flow(self, native, lease, journal):
        if battle_mode.available():
            battle_mode.ensure_simple(self, native, lease, journal, combat=True)
        return run_combat(self, native, lease, journal)
