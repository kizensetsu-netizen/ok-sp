"""从角色培养页单独启动，沿用街道任务的前台和接管检查。"""
from src import task_settings
from src.daily_flow import minimap_lock, stop_outcome
from src.daily_flow.modules import combat, herd, herd_goal, herd_routes, street_hunt
from src.daily_flow.modules.herd import RoundOver
from src.daily_flow.player_input import PlayerInput
from src.daily_flow.reconnect import monotonic
from src.tasks.CombatTask import TIMEOUT, CombatTask


class HerdTask(CombatTask):
    evidence = ((herd.COUNT, '本轮收获'), (herd.PROGRESS, '最后进度'), *CombatTask.evidence)
    deadline = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = '自动刷怪物材料（实验）'
        self.description = '照录好的路去聚集区打怪，统计掉落。按住 F10 停止。'
        self.instructions = ('先开简化模式，在历练里设好培养目标，从大世界或主菜单启动。'
                             f'狼人自带 {len(herd_routes.BUILTIN)} 处的路。别的怪要先自己录：打开「录一条去聚集区的路」再运行，'
                             '传送落地后自己走到怪跟前按 F10，打起来也算录好。'
                             '想换一处，落地后离落点不到 3 米时短按 F10，下次录路就会跳过这里。'
                             '刷的时候从同一个落点照着走，打完换下一处，每处一轮打一次。打过的地方要过很久才会再有怪。'
                             '只统计右侧看清的掉落，不花精力和空闲行程。只能在前台运行，持续操作键鼠或按住 F10 会停止。')
        self.default_config.pop(combat.SINGLE)
        common = {herd.MATERIAL: herd_goal.AUTO, herd.LIMIT: 5, herd.RECORD: False, TIMEOUT: 900,
                  minimap_lock.ALLOW: False}
        self.default_config.update(common)
        self.config_type[herd.LIMIT] = {'min': 1}
        self.config_type[TIMEOUT] = {'min': 10}
        fighting = [key for key in self.default_config if key not in common and not key.startswith('_')]
        task_settings.arrange(self, common, fighting, descriptions={
            **combat.DESCRIPTIONS, herd.MATERIAL: '按培养目标从上往下打，或填列表里的怪物名，如狼人。',
            herd.LIMIT: '打完这么多处就停，走不到或没人不算。',
            herd.RECORD: '传送到还没录过的一处，走到怪跟前按 F10，打起来也算。',
            TIMEOUT: '看目标、赶路和战斗合计的最长时间。',
            minimap_lock.ALLOW: minimap_lock.DESCRIPTION},
            tips={**combat.TIPS, minimap_lock.ALLOW: minimap_lock.TIP})

    def check_exit_policy(self):
        super().check_exit_policy()
        if self.deadline is not None and monotonic() >= self.deadline:
            raise RoundOver('自动刷怪物材料达到总超时')

    def describe(self, outcome, info, run):
        return stop_outcome.progress_result(self.name, outcome, info, run, herd.PROGRESS)

    def run_flow(self, native, lease, journal):
        if getattr(native, 'is_child_session', False):
            raise RuntimeError('自动刷怪物材料只能在前台运行，不支持子会话')
        with PlayerInput() as person:
            run = herd.HerdRun(self, native, lease, journal, street_hunt.settings({}), person=person)
            self.deadline = monotonic()+self.config[TIMEOUT]
            try:
                minimap_lock.prepare(run, change_mode=False)
                return run.run()
            except RoundOver as error:
                run.say(str(error))
                result = f'{error}，{run.summary()}'
                self.info_set(herd.COUNT, result)
                return result
            finally:
                self.deadline = None
