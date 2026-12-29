"""自动悬赏独立入口。不耗精力和空闲行程，不买东西。"""
from src.daily_flow import battle_mode
from src import task_settings
from src.daily_flow import minimap_lock, stop_outcome
from src.daily_flow.modules import bounty, combat
from src.tasks.CombatTask import TIMEOUT, CombatTask


class BountyTask(CombatTask):
    evidence = ((bounty.DONE, '已完成'), (bounty.PROGRESS, '最后进度'), *CombatTask.evidence)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = '自动悬赏'
        self.description = '去万事公契栏接悬赏，走到目标跟前打完，再接下一个。不耗精力。按住 F10 停止。'
        self.instructions = ('从大世界、主菜单、万事公契栏或悬赏缉录开始；手上已有悬赏就先做完它。'
                             '目标在哪由游戏在地图上标出，快速移动过去后照画面里的星标走到跟前，再宣战。'
                             '前置目标有好几个时先挑要打的；只有问话的就去问话、跳过剧情，再把人物身上的线索找齐。'
                             '走不到、打不过或线索没找齐时会停下并写明卡在哪里。'
                             '窗口短暂失焦或被挡住时等约 6 秒，恢复后接着做；打斗中失焦、手动操作或按住 F10 时停止并松开按键。')
        self.default_config.pop(combat.SINGLE, None)  # 悬赏都没有倒计时，不需要这个开关
        self.default_config.update({**bounty.DEFAULTS, minimap_lock.ALLOW: False, TIMEOUT: 600})  # S 级目标只靠普攻也要打 3 分钟以上
        self.config_type[bounty.LIMIT] = {'min': 0, 'max': 99}
        self.arrange_settings()

    def arrange_settings(self):
        common = [*bounty.DEFAULTS, minimap_lock.ALLOW]
        fighting = [key for key in self.default_config if key not in common and not key.startswith('_')]
        task_settings.arrange(
            self, common, [*fighting, battle_mode.restore_option(self)],  # 怎么打沿用自动战斗的设置，平时不用改，收在高级里
            descriptions={**combat.DESCRIPTIONS, **bounty.DESCRIPTIONS, TIMEOUT: '一场战斗最多打多久。',
                          minimap_lock.ALLOW: minimap_lock.DESCRIPTION},
            tips={**combat.TIPS, minimap_lock.ALLOW: minimap_lock.TIP})

    def describe(self, outcome, info, run):
        return stop_outcome.bounty_result(self.name, outcome, info, run)

    def run_flow(self, native, lease, journal):
        run = bounty.BountyRun(self, native, lease, journal, bounty.settings(self.config))
        minimap_lock.prepare(run)
        return run.run()
