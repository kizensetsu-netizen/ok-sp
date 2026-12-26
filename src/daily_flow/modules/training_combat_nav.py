"""历练战斗局部寻敌。记录器只看小地图，决策只写意图，不转向、不走动。"""
from dataclasses import dataclass, field
from math import isfinite
from numbers import Real

from src.daily_flow.modules.training_combat_map import CONTACT, read_map

HAND_BACK = 'hand_back_to_combat'   # 已接敌，交还现有战斗逻辑
TURN_LEFT = 'turn_left'             # 小幅左转视角
TURN_RIGHT = 'turn_right'           # 小幅右转视角
STEP = 'step_forward'               # 短距离前进
REOBSERVE = 'reobserve'             # 不动，等新帧
YIELD = 'yield'                     # 格挡或闪避提示，让出控制并松开本流程的键
STOP = 'stop'                       # 停手并说明原因
BATTLE_OVER = 'battle_over_candidate'  # 已见完成标记，交回外层复核，不等于已领奖

MOVES = (TURN_LEFT, TURN_RIGHT, STEP)
FRONT_BAND = .15     # |x| 不超过此值视为正前方，小地图按相对镜头的角度除以 180
MIN_GAIN = .05       # 转向后 |x| 至少缩小这么多才算进展

OPTION = '历练寻敌（实验，仅记录意图）'
MOVE_TEXT = {TURN_LEFT: '计划左转', TURN_RIGHT: '计划右转', STEP: '计划短走'}


@dataclass(frozen=True)
class Limits:
    """默认值待实机校准。"""
    confirm_frames: int = 3       # 同一方向连续几帧才允许计划动作
    max_gap: float = .5           # 连续帧之间的最大间隔（秒），断帧则重新计数
    settle: float = .8            # 动作后等新帧确认进展的时间窗（秒）
    max_actions: int = 6          # 一次寻敌（从失去目标到接敌）最多动作次数
    search_seconds: float = 20.   # 一次寻敌最长时间
    blind_seconds: float = 12.    # 战斗仍在但无方向证据时最长等待
    lost_seconds: float = 12.     # 战斗 HUD 和倒计时都不在时最长等待
    conflict_frames: int = 10     # 左右同时有敌的连续帧上限
    total_seconds: float = 200.   # 本流程总时长上限（历练限时 180 秒另加余量），演出不重置


@dataclass(frozen=True)
class Observation:
    t: float                  # 新帧的单调时间
    frame: int                # 递增帧号，重复或倒退的帧不能作证据
    page: str = 'unknown'     # combat / unknown / settlement / error / cinematic
    clock: bool = False       # 倒计时可见：只说明战斗可能仍在
    enemies: tuple | None = ()  # -1 左，1 右。空元组为未见目标，None 为读不清
    engaged: bool = False     # 小地图上有点紧贴箭头，仅作接敌估计，不能证明命中
    parry: bool = False
    dodge: bool = False
    reward: bool = False      # 领奖提示：永远不当作敌人
    victory: bool = False     # 已核实的完成标记（如 objective_done），倒计时消失不算
    user_input: bool = False  # 用户接管


@dataclass(frozen=True)
class Intent:
    action: str
    reason: str
    release: bool = False     # 调用方须松开本流程持有的键


def _side(x):
    return 'front' if abs(x) <= FRONT_BAND else ('left' if x < 0 else 'right')


@dataclass
class Seeker:
    limits: Limits = field(default_factory=Limits)

    def __post_init__(self):
        self.last = None
        self.done = None
        self.found = 0
        self.actions = []            # (frame, action)
        self.no_progress = 0
        self.longest_no_progress = 0
        self.engaged = False
        self.ever_engaged = False
        self.search_start = None
        self.search_actions = 0
        self.blocked = set()
        self.streak = (None, 0, None)  # (方向, 连续帧, 上一帧时间)
        self.pending = None            # (动作, 开始时间, 基线 |x|)
        self.blind_since = None
        self.lost_since = None
        self.conflicts = 0
        self.first_t = None

    # ---- 内部 ----
    def _end(self, action, reason):
        self.done = Intent(action, reason, release=True)
        self.pending = None
        return self.done

    def _reset_streak(self):
        self.streak = (None, 0, None)

    def _wait_for_target(self, obs, reason):
        self._reset_streak()
        if self.blind_since is None:
            self.blind_since = obs.t
        if obs.t - self.blind_since >= self.limits.blind_seconds:
            return self._end(STOP, '缺少可靠敌人方向，停手')
        return Intent(REOBSERVE, reason)

    def _stalled(self):
        kind = self.pending[0]
        self.blocked.add(kind)
        self.no_progress += 1
        self.longest_no_progress = max(self.longest_no_progress, self.no_progress)
        self.pending = None

    def _progress(self):
        # 只结算当前动作；其他已停滞的方向在本次寻敌结束（接敌）前保持封锁。
        self.no_progress = 0
        self.pending = None

    def _tick_pending(self, obs):
        """无法核验进展的帧（丢失、演出、防御、非战斗页）只推进时间，不清除待核动作。"""
        if self.pending is not None and obs.t - self.pending[1] >= self.limits.settle:
            self._stalled()

    def _check_pending(self, obs, target):
        if self.pending is None:
            return
        kind, started, base = self.pending
        if obs.engaged:
            self._progress()
        elif kind in (TURN_LEFT, TURN_RIGHT) and target is not None and (
                _side(target) == 'front' or abs(target) <= base - MIN_GAIN):
            self._progress()
        elif obs.t - started >= self.limits.settle:
            self._stalled()

    # ---- 主入口 ----
    def decide(self, obs):
        if self.done is not None:
            return self.done
        lim = self.limits
        if self.last is not None and (obs.frame <= self.last.frame or obs.t < self.last.t):
            return self._end(STOP, '重复或过期的画面，停止输入')
        gap = obs.t - self.last.t if self.last is not None else 0
        self.last = obs
        conflicts, self.conflicts = self.conflicts, 0   # 冲突只按连续帧计数，任何别的帧都打断
        if gap > lim.max_gap:
            self._reset_streak()
        if self.first_t is None:
            self.first_t = obs.t
        if obs.t - self.first_t >= lim.total_seconds:
            return self._end(STOP, '寻敌流程达到总时长上限')
        if obs.user_input:
            return self._end(STOP, '用户接管，松开本流程的键')
        if obs.page == 'error':
            return self._end(STOP, '异常页面')
        if obs.page == 'settlement' or obs.victory:
            return self._end(BATTLE_OVER, '已见完成标记，交回外层复核')
        if obs.parry or obs.dodge:
            self._reset_streak()
            self._tick_pending(obs)
            return Intent(YIELD, '格挡或闪避提示，让出控制', release=True)
        if obs.page == 'cinematic':
            # 明确的演出打断「连续丢失」，但总时长上限照算。
            self._reset_streak()
            self._tick_pending(obs)
            self.lost_since = None
            return Intent(REOBSERVE, '技能演出，等待新帧')

        if obs.page != 'combat':
            self._reset_streak()
            self._tick_pending(obs)
            if obs.clock:
                # 倒计时只说明战斗可能仍在，不能代替战斗页确认，不产生任何动作意图。
                self.lost_since = None
                self.blind_since = obs.t if self.blind_since is None else self.blind_since
                if obs.t - self.blind_since >= lim.blind_seconds:
                    return self._end(STOP, '只见倒计时、未确认战斗页，停手')
                return Intent(REOBSERVE, '只见倒计时，未确认战斗页，不移动')
            self.lost_since = obs.t if self.lost_since is None else self.lost_since
            if obs.t - self.lost_since >= lim.lost_seconds:
                return self._end(STOP, '战斗提示和倒计时都已消失，结果未确认，不当作胜利')
            return Intent(REOBSERVE, '未见战斗提示或倒计时，等待；倒计时消失不算胜利')
        self.lost_since = None

        if obs.engaged:
            if self.pending is not None:
                self._progress()
            if not self.engaged and self.search_start is not None:
                self.found += 1
            self.engaged = self.ever_engaged = True
            self.search_start = self.blind_since = None
            self.search_actions = self.no_progress = 0
            self.blocked.clear()
            self._reset_streak()
            return Intent(HAND_BACK, '目标在近处，交还现有战斗逻辑')

        if self.search_start is not None and obs.t - self.search_start >= lim.search_seconds:
            return self._end(STOP, '寻敌超时，停手')
        if obs.enemies is None:
            # 读不清不能证明近敌已消失，也不能接着累计同向帧。
            self._tick_pending(obs)
            return self._wait_for_target(obs, '小地图读不清，等待新帧')

        if self.engaged or self.search_start is None:
            self.engaged = False
            self.search_start = obs.t
            self.search_actions = 0
            conflicts = 0

        if obs.reward:
            # 领奖提示可能带方向箭头，但它不是敌人；战斗中出现时视为冲突。
            self._reset_streak()
            self._tick_pending(obs)
            return Intent(REOBSERVE, '看到领奖提示，不当作敌人，也不当作胜利')

        if not all(isinstance(x, Real) and not isinstance(x, bool) and isfinite(x) and -1 <= x <= 1
                   for x in obs.enemies):
            # 坐标无效的整帧都不作证据，并打断连续方向证据。
            self._reset_streak()
            self._tick_pending(obs)
            return Intent(REOBSERVE, '敌人坐标无效，不作方向证据')
        sides = {_side(x) for x in obs.enemies}
        target = None
        if 'front' in sides:
            target = min(obs.enemies, key=abs)
        elif sides == {'left', 'right'}:
            self._reset_streak()
            self._tick_pending(obs)
            self.conflicts = conflicts + 1
            if self.conflicts >= lim.conflict_frames:
                return self._end(STOP, '左右同时出现目标，方向冲突')
            return Intent(REOBSERVE, '多个目标方向冲突，不移动')
        elif sides:
            target = min(obs.enemies, key=abs)

        self._check_pending(obs, target)
        if self.pending is not None:
            return Intent(REOBSERVE, '等待新帧确认上一动作的进展')
        if self.search_actions >= lim.max_actions:
            return self._end(STOP, f'寻敌已动作 {self.search_actions} 次仍未接敌')

        if target is None:
            label = '换波空窗' if self.ever_engaged else '入场未见目标'
            return self._wait_for_target(obs, f'{label}，无方向证据，不移动不空挥')
        self.blind_since = None

        side = _side(target)
        previous, count, _ = self.streak
        count = count + 1 if previous == side else 1
        self.streak = (side, count, obs.t)
        if count < lim.confirm_frames:
            return Intent(REOBSERVE, f'方向证据 {count}/{lim.confirm_frames}')
        action = {'left': TURN_LEFT, 'right': TURN_RIGHT, 'front': STEP}[side]
        if set(MOVES) <= self.blocked:
            return self._end(STOP, '左转、右转和前进均无进展，停手')
        if action in self.blocked:
            return Intent(REOBSERVE, '该方向上次无进展，不重复同向动作')
        self._reset_streak()
        self.search_actions += 1
        self.pending = (action, obs.t, abs(target))
        self.actions.append((obs.frame, action))
        return Intent(action, '连续方向证据一致')


def replay(observations, limits=None):
    """可复跑：返回每帧意图及统计，供测试和日后录像标注对照。"""
    seeker = Seeker(limits or Limits())
    intents = [seeker.decide(o) for o in observations]
    return dict(intents=[i.action for i in intents], reasons=[i.reason for i in intents],
                found=seeker.found, longest_no_progress=seeker.longest_no_progress,
                actions=list(seeker.actions), final=intents[-1] if intents else None)


def mirror(obs):
    if obs.enemies is None:
        return obs
    return Observation(**{**obs.__dict__, 'enemies': tuple(-x for x in obs.enemies)})


MIRROR_ACTION = {TURN_LEFT: TURN_RIGHT, TURN_RIGHT: TURN_LEFT}


class ShadowRecorder:
    """只在历练确认战斗后读同一帧，优先看圆点，没有圆点才看远处的弧。"""
    def __init__(self, task):
        self.task = task
        self.seeker = Seeker()
        self.frame = 0
        self.last = None

    def record(self, state, now):
        self.frame += 1
        page = state.get('page', 'unknown')
        enemies, engaged = None, False
        if page == 'combat' and state.get('frame') is not None:
            targets = read_map(state['frame'])
            if targets is not None:
                dots = [e for e in targets if e.distance is not None]
                enemies = tuple(e.bearing/180 for e in dots or targets)
                engaged = any(e.distance <= CONTACT for e in dots)
        obs = Observation(t=now, frame=self.frame, page=page,
                          enemies=enemies, engaged=engaged,
                          clock=bool(page == 'combat' and state.get('timed')),
                          parry=bool(state.get('parry')), dodge=bool(state.get('dodge')))
        intent = self.seeker.decide(obs)
        text = MOVE_TEXT.get(intent.action, intent.reason)
        if text != self.last:
            self.last = text
            self.task.info_set(OPTION, text)
        return intent


def recorder(task):
    """历练开打时交给 run_combat 的 watch。默认关闭，返回 None。"""
    return ShadowRecorder(task).record if task.config.get(OPTION) is True else None
