"""走到画面里标出的目标：逐张新画面里的方位和距离 → 转视角、往前走、绕开、挪一步、到达或停手。

没有固定路线，每一步只看当前画面。Walker 是纯决策，不读画面、不发输入；Eyes 把新画面认成 Sight；
walk_to 把决定交给现有的输入函数。方位和距离目前由 marker_vision 从画面读出，以后有了地图定位，
由坐标算出同样两个数即可，这里不用改。用法：

    end = walk_to(native, Eyes(capture, task, BOUNTY), guard, arrived=lambda sight: 有宣战提示(sight.picture), jump=jump)
    if end.action != ARRIVED: 停下并告诉用户 end.reason

跑动速度取自录像；绕行已在街上实测，跳跃时机还需实机校准。
"""
import time
from dataclasses import dataclass, field, replace
from math import asin, degrees

from src.daily_flow import turn_rate
from src.daily_flow.modules.marker_vision import QUEST, Stillness, find_marker

TURN = 'turn'            # 松键，按 step 横移鼠标转视角，右为正
WALK = 'walk'            # 按住 W 往前走，边走边看新画面，最多 seconds 秒
JUMP = 'jump'            # 按着 W 短按空格，step 是先转多少度
STEP = 'step'            # 离目标近或取帧慢：按 W 走 seconds 秒，松键再看
SIDE = 'side'            # 松键，按 step 下 D 横着挪开，负数按 A
LOOK = 'look'            # 松键，等下一张新画面
ARRIVED = 'arrived'
STOP = 'stop'            # 松键并放弃，reason 说明原因

SPEED = 7.               # 录像里跑动最快约每秒 7 米：估算该按多久，也用来判断读数是否可能
LAND = 1.                # 跳起后跑多久再判断有没有过去
SLANT = 25               # 第二跳偏向一侧多少度
DETOUR = ((60, 1.2), (75, 2.4), (90, 4.5), (100, 7.), (120, 10.))  # 每次绕行偏离目标的角度和前进秒数
ASIDE = 1, 2, -6         # 标记被远处的另一个标记盖住时每次挪几下。实机里单独一下约 1 米，13 米外的目标就错开了


@dataclass(frozen=True)
class Limits:
    arrive: int = 3          # 不超过这么多米算到达；实机里悬赏的「宣战」、对决强敌的交互提示在 2～3 米处出现
    nudges: int = 8          # 已经这么近而调用方的到达提示没出现，再小步靠近几次
    patience: float = 6.     # 已到跟前还没有提示，原地再等这么多秒：目标侧着身子时没有「宣战」，转过来才有
    front: float = 10.       # 远处偏离不超过这么多度就往前走
    swerve: float = 25.      # 走动中偏离超过这么多度才松键重转，之内边走边微调
    stuck: float = 1.2       # 按着 W 而画面几乎不变，累计这么多秒算被挡住
    idle: float = 6.         # 按着 W 而距离没有变近，累计这么多秒也算被挡住
    hidden: float = 1.2      # 标记或距离连续这么多秒看不到，先往旁边挪
    lost: float = 4.         # 都挪过了，仍连续这么多秒看不到就停下
    passes: int = 3          # 走过目标这么多次仍未到达就停下
    total: float = 240.      # 总时长


@dataclass(frozen=True)
class Sight:
    """一张新画面里看到的内容。"""
    t: float                     # 捕获时间
    frame: int                   # 递增帧号，重复或倒退的不作证据
    bearing: float | None        # 目标在镜头正前方左右多少度，右为正；看不到标记为 None
    metres: int | None = None    # 距离；读不到为 None，不当作进展
    still: bool = False          # 与上一张新画面几乎相同
    rough: bool = False          # 方位只是粗估，不用来修正转角
    arrived: bool | None = None  # 调用方的到达判断；None 表示没有另外的判断，只看距离
    picture: object = field(default=None, repr=False, compare=False)   # 这张画面，供调用方判断用
    by_motion: bool = False      # 沿街绕圈或追尖角时只有远近档，看画面有没有继续移动


@dataclass(frozen=True)
class Intent:
    action: str
    reason: str
    step: int = 0                # TURN、WALK：横移量；JUMP：偏转角度；SIDE：挪几下
    seconds: float = 0.          # WALK、STEP、JUMP：最多按住 W 多久

    @property
    def release(self):
        """执行前须松开 W。"""
        return self.action not in (WALK, JUMP)


def stop(reason):
    return Intent(STOP, reason)


def jump_forward(native, guard, log, angle=0):
    """只在按住 W 的回调里用，转向和空格各自再检查一次能否输入。"""
    guard()
    if angle:
        native.view_turn(max(-20000, min(20000, turn_rate.TURN.units(angle))), guard)
    guard()
    log('被挡住，跳一下')
    native.activity_keys(('space',), .07, guard)


def start_gain():
    """转向的一步约转多少度：一步是两个鼠标单位。只作起始值，之后按实际转角修正。"""
    return 2*turn_rate.TURN.value


def wrap(angle):
    return (angle+180) % 360-180


class Walker:
    def __init__(self, limits=None):
        self.limits = limits or Limits()
        self.gain, self.learned = start_gain(), False
        self.last = self.start = self.blind = self.done = None
        self.sent, self.walking = Intent(LOOK, ''), False
        self.metres = self.read_at = None        # 最近一次可信的距离和时间
        self.jumped = []                         # 与上次对不上、等待核实的距离
        self.leg = self.best = None              # 这一段走动里、全程里最近的距离
        self.pushed = self.held_still = 0.       # 按着 W 没有变近、画面没有变化的累计秒数
        self.extra = 0.                          # 上一小步没有变近（目标自己在走），下一步多走这么多秒
        self.detour = None                       # [方向, 角度, 剩余秒数, 已转到位]
        self.side, self.tries, self.blocked_at = 1, 0, None
        self.jump_at = self.landing = None       # 起跳时离目标多远；什么时候再看是否被挡
        self.jumps = self.moving = 0             # 同一处已经跳了几次；这一段走动了多少秒
        self.lean, self.asides = 1, 0            # 先往哪一侧挪；为了看到标记已经挪过几次
        self.error = self.way = 0
        self.stale = self.near = self.nudged = self.passed = self.turns = self.misses = 0
        self.beside = None                       # 从什么时候起已到跟前
        self.lag = 1.                            # 两张新画面之间的间隔

    # ---- 内部 ----
    def _end(self, intent):
        self.done = self.sent = intent
        return intent

    def _send(self, intent):
        if intent.action != TURN:
            self.way = 0
        self.sent = intent
        return intent

    def _blind(self, t, what):
        """标记或距离看不到：松键等一会儿，再往旁边挪几次，仍看不到就停下。

        任务标记和目标在同一方向时会叠在一起，图标和距离都认不出；挪开一两米，近的目标就和远处的标记错开了。"""
        self.landing = None                     # 丢标后重新看是否受阻，不补跳
        self.blind = t if self.blind is None else self.blind
        if self.asides < len(ASIDE) and t-self.blind >= self.limits.hidden:
            step, self.blind, self.asides = ASIDE[self.asides]*self.lean, None, self.asides+1
            return self._send(Intent(SIDE, what, step=step))
        if t-self.blind >= self.limits.lost:
            return self._end(stop(f'{what}超过 {self.limits.lost:g} 秒，已松键停下'))
        return self._send(Intent(LOOK, what))

    def _read(self, sight):
        """可信的距离，或 None。与上次相差超过跑动可能的距离时，连续三张互相一致才改用新值。"""
        if sight.metres is None:
            return None
        def possible(old, t):
            return abs(sight.metres-old) <= SPEED*1.3*(sight.t-t)+3
        if self.metres is not None and not possible(self.metres, self.read_at):
            if not self.jumped or not possible(*self.jumped[-1]):
                self.jumped = []
            self.jumped.append((sight.metres, sight.t))
            if len(self.jumped) < 3:
                return None
            self.leg = self.best = self.blocked_at = self.detour = None   # 目标换了，从头计
            self.tries = self.passed = 0
            self.jump_at = self.landing = None
            self.jumps = 0
        self.jumped = []
        self.metres, self.read_at = sight.metres, sight.t
        self.best = sight.metres if self.best is None else min(self.best, sight.metres)
        return sight.metres

    def _after_turn(self, before, sight):
        """按实际转角修正一步转多少度，并数连续没有改善的次数。"""
        turned = wrap(before.bearing-sight.bearing)
        if not before.rough and not sight.rough and turned*self.sent.step > 0 and abs(turned) >= 3:
            measured = min(.2, max(.002, turned/self.sent.step))
            self.gain += (measured-self.gain)*(.5 if self.learned else 1)
            self.learned = True
        better = abs(wrap(sight.bearing-self.aim)) <= abs(self.error)-2
        self.misses = 0 if better else self.misses+1

    @property
    def aim(self):
        """希望目标出现在镜头的哪个方位：平时是正前方，绕行时在另一侧。"""
        return -self.detour[0]*self.detour[1] if self.detour else 0

    def _restart(self):
        """开始新的一段直走。"""
        self.detour, self.leg = None, self.metres
        self.pushed = self.held_still = self.extra = self.moving = 0.

    def _can_jump(self, sight, metres):
        return metres is not None and metres > 5 and not sight.rough

    def _jump(self, sight):
        angle = 0
        if not self.detour:
            if not self.jumps:
                self.side = -1 if sight.bearing < 0 else 1
            else:
                angle = self.side*SLANT
            self.jumps += 1
            self.jump_at = self.metres
        # 短步走时不能按整秒跑过目标，之前被挡时多加的步长也不再用。
        seconds = round(min(LAND, (self.metres-self.limits.arrive+.5)/SPEED), 2)
        self.landing = sight.t+seconds
        self.pushed = self.held_still = self.moving = self.extra = 0.
        return self._send(Intent(JUMP, '被挡住，跳一下', step=angle, seconds=seconds))

    def _blocked(self, bearing):
        """换边绕行，一次比一次远。比上次被挡处近 5 米以上才算绕过去了，重新从头计。"""
        if self.blocked_at is not None and self.metres > self.blocked_at-5:
            self.tries += 1
            self.side = -self.side
            self.blocked_at = min(self.blocked_at, self.metres)
        else:
            self.tries, self.blocked_at = 1, self.metres
            self.side = -1 if bearing < 0 else 1
        if self.tries > len(DETOUR):
            return self._end(stop(f'左右绕行 {len(DETOUR)} 次仍被挡住，离目标 {self.metres} 米，已停下'))
        self.detour = [self.side, *DETOUR[self.tries-1], False]
        self.pushed = self.held_still = self.moving = 0.
        return None

    def _close(self, sight):
        """已到到达距离。调用方另有到达提示而提示没出现时，对准后小步靠近几次，仍没有就停下。"""
        if self.near == 1 and (sight.arrived is None or self.walking):
            return self._send(Intent(LOOK, '松键核对是否到达'))
        if sight.arrived is None:
            return self._end(Intent(ARRIVED, f'距离 {self.metres} 米'))
        if self.metres > 1 and abs(sight.bearing) > self.limits.front:
            return self._turn(sight.bearing, '对准目标')
        if self.metres <= 1:
            self.beside = sight.t if self.beside is None else self.beside
            if sight.t-self.beside < self.limits.patience:
                return self._send(Intent(LOOK, '已到跟前，等到达提示'))
        else:
            self.nudged += 1
            if self.nudged <= self.limits.nudges:
                return self._go(max(.12, self.extra), '再靠近一点')
        return self._end(stop(f'离目标只剩 {self.metres} 米，但一直没有出现到达提示，已停下'))

    def _turn(self, error, why):
        self.turns += 1
        if self.misses >= 5 or self.turns >= 50:         # 灵敏度最低时一次只转 4 度，转半圈要四十多次
            left = '' if self.metres is None else f'，离目标 {self.metres} 米'
            return self._end(stop(f'反复转动视角仍对不准目标{left}，已停下'))
        # 目标几乎在正后方时左右读数会来回跳，沿用上次的方向。
        self.way = self.way if self.way and abs(error) > 150 else (1 if error > 0 else -1)
        self.error = error
        # 第一次最多试转 20 度，放大九倍也不会越过半圈，能从标记看出转了多少。
        limit = 1600 if self.learned else min(1600, int(20/self.gain))
        size = max(30, min(limit, round(abs(error)*.9/self.gain)))
        return self._send(Intent(TURN, why, step=self.way*size))

    # ---- 主入口 ----
    def decide(self, sight, walking=False):
        """walking 表示截取这张画面时 W 正按着。"""
        lim, last, sent = self.limits, self.last, self.sent
        if self.done is not None:
            return self.done
        if last is not None and (sight.frame <= last.frame or sight.t <= last.t):
            self.landing = None
            self.stale += 1
            if self.stale >= 5:
                return self._end(stop('画面一直没有更新，已松键停下'))
            return self._send(Intent(LOOK, '画面没有更新'))
        passed = sight.t-last.t if last is not None else 0.
        # 只有两张画面都在按着 W 时截取，中间才算走过；刚按下时画面还没动，不能当作被挡住。
        held = sent.seconds if sent.action == STEP else passed if walking and self.walking else 0.
        self.stale, self.last, self.walking = 0, sight, walking
        self.start = sight.t if self.start is None else self.start
        if sight.arrived:
            return self._end(Intent(ARRIVED, '到达提示已出现'))
        if sent.action in (WALK, JUMP, LOOK) and passed:
            self.lag += (passed-self.lag)*.5
        if sight.t-self.start >= lim.total:
            left = '' if self.metres is None else f'，离目标还有 {self.metres} 米'
            return self._end(stop(f'走向目标超过 {lim.total:g} 秒{left}，已停下'))

        if sight.bearing is None:
            return self._blind(sight.t, '看不到目标标记')
        if not self.asides:
            self.lean = -1 if sight.bearing < 0 else 1
        if sent.action == TURN:
            self._after_turn(last, sight)
        before, metres = self.metres, self._read(sight)
        if sent.action == STEP and not self.detour and metres is not None and before is not None:
            self.extra = self.extra/2 if metres < before else min(.6, self.extra+.15)
        # 走动中偶尔漏读一两张不停步，读数对不上则先松键核实。绕行时目标在画面外，可能一直没有距离，
        # 按时间走完这一侧。都不算进展。
        if metres is None and not self.detour and (
                self.landing is not None or sent.action != WALK or self.jumped or sight.t-self.read_at > 1):
            self.landing = None
            if abs(sight.bearing) > lim.swerve:
                self.blind = None
                return self._turn(sight.bearing, '对准目标')   # 先把目标转到画面里，距离才看得到
            return self._blind(sight.t, '读不到目标距离')
        if metres is not None:
            self.blind, self.asides = None, 0
            if self.landing is None and self.jump_at is not None and metres <= self.jump_at-5:
                self.jumps, self.jump_at = 0, None
            # 只看距离时要连着两张都近；核对那一下目标可能又走开一步。
            self.near = self.near+1 if metres <= lim.arrive+(self.near > 0 and sight.arrived is None) else 0
            if self.near:
                return self._close(sight)
        if self.leg is None:
            self._restart()

        # 起跳和转向也会让画面动，等落地后再决定。途中一直看新画面，接近目标就交回原来的小步走。
        failed = False
        if self.landing is not None:
            if sight.t < self.landing and metres is not None and metres > 5:
                return self._send(Intent(WALK, '跳过后继续走', seconds=round(max(.12, self.landing-sight.t), 2)))
            self.landing = None
            failed = metres is not None and metres > 5 and (
                sight.still if sight.by_motion or self.detour else metres >= self.jump_at)
            held = 0.

        self.pushed += held
        self.held_still = self.held_still+held if sight.still else 0.
        if not sight.still:
            self.moving += held
            if sight.by_motion and not self.detour and self.moving >= 2:
                self.jumps = 0
        if metres is not None and metres < self.leg:
            self.leg, self.pushed, self.held_still = metres, 0., 0.
        can_jump = self._can_jump(sight, metres)
        if self.detour:
            self.detour[2] -= held
            if can_jump and self.held_still >= lim.stuck and self.moving >= lim.stuck:
                self.detour[2] = 0                   # 已沿侧面走出一段，又被挡住。只试一次就重新对准目标
                return self._jump(sight)
            if failed or self.detour[2] <= 0 or self.held_still >= lim.stuck:
                self._restart()                      # 这一侧走完或也被挡住，重新对准目标
        elif failed or self.held_still >= lim.stuck or self.pushed >= lim.idle:
            if can_jump and self.jumps < 2 and (failed or not sight.by_motion or self.held_still >= lim.stuck):
                return self._jump(sight)
            ended = self._blocked(self.side if failed else sight.bearing)
            if ended:
                return ended
        elif held and (abs(sight.bearing) > 100 or self.metres >= self.leg+5):
            self.passed += 1
            if self.passed >= lim.passes:
                return self._end(stop(f'已 {self.passed} 次走过目标，最近仍有 {self.best} 米，'
                                      '目标可能在楼上或楼下，已停下'))
            self._restart()

        error = wrap(sight.bearing-self.aim)
        if self.detour:
            side, _, left, ready = self.detour
            name = '向右绕行' if side > 0 else '向左绕行'
            if not ready and abs(error) > 15:
                return self._turn(error, name)
            self.detour[3] = True                    # 转到位后笔直走，不再跟着目标转
            return self._go(max(.12, left), name)
        # 站着时重新对准：直走下去会从目标旁边 2 米以外经过才算偏，所以近处不必对得很准。
        off = min(30., max(lim.front, degrees(asin(min(1., 2/max(1, self.metres))))))
        if abs(error) > (lim.swerve if sent.action == WALK else off):
            return self._turn(error, '对准目标')
        # 距离是前几张画面读到的，就按最快速度扣掉这段时间里可能已走的路。
        return self._go((self.metres-lim.arrive+.5)/SPEED-(sight.t-self.read_at)+self.extra, '走向目标', error)

    def _go(self, reach, why, error=0.):
        """reach 是从这张画面算起，按最快速度还能走多少秒。认图期间 W 仍按着，那段时间要扣掉，否则会走过头。"""
        self.misses = self.turns = 0
        if reach >= max(1.2, 2*self.lag):
            step = 0 if abs(error) < 3 else max(-60, min(60, round(error*.5/self.gain)))
            return self._send(Intent(WALK, why, step=step, seconds=round(min(6., reach-self.lag), 2)))
        if self.walking:
            reach -= self.lag
        if reach < .12:
            return self._send(Intent(LOOK, '松键再看还有多远'))
        return self._send(Intent(STEP, why, seconds=round(min(2.5, reach), 2)))


class Eyes:
    """给 walk_to 用的 see：取一张新画面，认出要跟的标记和距离，再与上一张比较有没有动。

    capture() 返回归一化后的新画面；取不到、重复或过期时由它抛异常（例如 FrameGate.accept）。
    kind 和 name 的含义同 find_marker。"""

    def __init__(self, capture, task, kind=QUEST, name='', clock=time.monotonic):
        self.capture, self.task, self.kind, self.name, self.clock = capture, task, kind, name, clock
        self.count, self.stillness = 0, Stillness()

    def __call__(self):
        picture, self.count = self.capture(), self.count+1
        t, still = self.clock(), self.stillness(picture)
        marker = find_marker(picture, self.task, self.name, self.kind)
        if marker is None:
            return Sight(t, self.count, None, still=still, picture=picture)
        return Sight(t, self.count, marker.bearing, marker.metres, still, marker.rough, picture=picture)


def walk_to(native, see, guard, walker=None, arrived=None, *, jump):
    """照 Walker 的决定走到目标，返回 ARRIVED 或 STOP。

    see() 取一张新画面并认成 Sight；取不到时可抛异常，按键由 activity_keys 退出时松开。
    guard 与其他任务相同，用户接管、失焦或 F10 时抛异常。
    jump(画面, 偏转角度) 只在按着 W 时调用，由调用方核对大世界和观察状态。
    arrived(sight) 是调用方自己的到达判断，每张新画面问一次，返回 True 立即停下；
    给了它就以它为准，走到 3 米内它仍为 False 时会小步靠近，几次后仍没有就停手。"""
    walker = walker or Walker()

    def look(walking=False):
        sight = see()
        if arrived is not None:
            sight = replace(sight, arrived=bool(arrived(sight)))
        return walker.decide(sight, walking)
    return follow(native, look, guard, lambda step, check: native.hotel_turn_step(step, check),
                  lambda step, check: native.hotel_steer(step, check), lambda step: jump(walker.last.picture, step))


def follow(native, look, guard, turn, steer, jump=None):
    """执行每张新画面的决定。原地转向和持键纠偏由各入口按自己的步长发送；会给出 JUMP 的入口要传 jump。"""
    intent = look()
    while intent.action not in (ARRIVED, STOP):
        guard()
        following = None
        if intent.action == TURN:
            turn(intent.step, guard)
        elif intent.action in (STEP, JUMP):
            # 近处或取帧慢时和小步走一样，松键再认图，避免认图期间走过头。
            first = intent.action == JUMP

            def step():
                nonlocal first
                if first:
                    first = False
                    jump(intent.step)
                return False
            native.activity_keys(('w',), intent.seconds, guard, release_when=step)
        elif intent.action == SIDE:
            for _ in range(abs(intent.step)):
                native.activity_keys(('d' if intent.step > 0 else 'a',), .12, guard)
        elif intent.action == WALK:
            def release():
                nonlocal following
                following = look(walking=True)
                if following.action == JUMP:
                    jump(following.step)
                elif following.action == WALK and following.step:
                    steer(following.step, guard)
                return following.release
            native.activity_keys(('w',), intent.seconds, guard, release_when=release)
        # 走动中已经看过新画面并决定松键时，直接执行那个决定。
        intent = following if following is not None and following.release else look()
    return intent
