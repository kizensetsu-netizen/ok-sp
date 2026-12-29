"""自动刷狼人独立入口。只抓时什么都不花；设了领取次数才花空闲行程领古董币。"""
from src.daily_flow import battle_mode
from src import task_settings
from src.daily_flow import minimap_lock, stop_outcome
from src.daily_flow.modules import combat, street_hunt
from src.daily_flow.modules.street_ui import SPOTS
from src.daily_flow.player_input import PlayerInput
from src.tasks.CombatTask import TIMEOUT, CombatTask


class StreetHuntTask(CombatTask):
    evidence = ((street_hunt.WALKED, '走过'), (street_hunt.DONE, '抓到'), (street_hunt.CLAIMED, '领奖'),
                (street_hunt.PROGRESS, '最后进度'), *CombatTask.evidence)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = '自动刷狼人（实验）'
        self.description = '去地图上的巡逻点找装成路人的狼人、蜡尸、女妖，揭发并打完。按住 F10 停止。'
        self.instructions = ('从大世界或主菜单开始，先把要打的队伍配好。照「侦破高危人员」的地图一个巡逻点接一个走，'
                             '小地图外圈变红就追过去，按住右键把人对上后揭发，再打完。'
                             '默认只抓，什么都不花；领取次数大于 0 时，打完会走到奖励跟前，花 10 或 20 点空闲行程领古董币。'
                             '一个点附近最多找一分半，没有就去下一个；路上有敌人扑上来就先打完；打不过或认不出画面时停下并写明原因。'
                             '走路和打斗中窗口失焦、被挡住，手动操作或按住 F10 时停止并松开按键。只能在前台运行。')
        self.default_config.pop(combat.SINGLE, None)  # 街上的战斗都没有倒计时，不需要这个开关
        self.default_config.update({**street_hunt.DEFAULTS, minimap_lock.ALLOW: False, TIMEOUT: 600})
        self.config_type.update({street_hunt.LIMIT: {'min': 0, 'max': 99}, street_hunt.CLAIMS: {'min': 0, 'max': 30},
                                 street_hunt.WHERE: {'type': 'multi_selection', 'options': sorted(map(str, SPOTS))}})    # 按街区排在一起
        self.arrange_settings()

    def arrange_settings(self):
        common = [*street_hunt.DEFAULTS, minimap_lock.ALLOW]
        fighting = [key for key in self.default_config if key not in common and not key.startswith('_')]
        task_settings.arrange(
            self, common, [*fighting, battle_mode.restore_option(self)],  # 怎么打沿用自动战斗的设置，平时不用改，收在高级里
            descriptions={**combat.DESCRIPTIONS, **street_hunt.DESCRIPTIONS, TIMEOUT: '一场战斗最多打多久。',
                          minimap_lock.ALLOW: minimap_lock.DESCRIPTION},
            tips={**combat.TIPS, minimap_lock.ALLOW: minimap_lock.TIP})

    def describe(self, outcome, info, run):
        return stop_outcome.hunt_result(self.name, outcome, info, run)

    @property
    def will_claim(self):
        return street_hunt.settings(self.config).claims > 0

    def task_journal(self, journal):
        return journal.for_module('street') if self.will_claim else journal

    def run_flow(self, native, lease, journal):
        if getattr(native, 'is_child_session', False):
            raise RuntimeError('自动刷狼人只能在前台运行，不支持子会话')
        with PlayerInput() as person:
            run = street_hunt.HuntRun(self, native, lease, journal, street_hunt.settings(self.config), person=person)
            minimap_lock.prepare(run)
            return run.run()
