"""走向任务标记的连续合成轨迹。只用模拟时钟和替身输入，不读截图、不连游戏。

平面几何、墙、转角、跑动速度和取帧耗时都是合成假设，不代表实机；只用来核对同一套决定在挡路、转过头、
左右镜像、读数跳变、标记消失、目标在另一层等情况下会不会到达，或在限定时间内说明原因停下。

复跑：python tests/marker_walk_sim.py
"""
from dataclasses import dataclass, replace
from math import atan2, cos, degrees, hypot, radians, sin
from pathlib import Path
from types import SimpleNamespace
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.child_session_runtime import ChildInputBase
from src.daily_flow import turn_rate
from src.daily_flow.modules import marker_walk as mw
from src.daily_flow.modules.marker_vision import screen_bearing

TURNED = 2*turn_rate.START         # 没动过鼠标、灵敏度 5 时，转向的一步转多少度
BODY = .4                          # 角色半径（米）
PITCH, FOCAL, BACK, HIGH = 14., 975, 3., 1.8   # 镜头俯角、焦距、在角色身后和高出地面多少米
SIDE = .5                          # 镜头在角色右侧多少米：录像里跑动时约 0.45，站定时约 1


@dataclass
class Case:
    name: str
    target: tuple                  # (横向, 纵深) 米；角色起点 (0,0)，朝向 0 度
    walls: tuple = ()              # 每面墙是一条线段 ((x1,z1),(x2,z2))
    low: tuple = ()                # 可以跳过的墙
    missed: int = 0                # 前几次跳没有效果
    height: float = 0.             # 目标比脚下高多少米
    yaw: float = 0.
    gain: float = 1.               # 实际转角与程序起始估计之比
    coast: float = 0.              # 每次转视角后多滑过去的比例
    speed: float = 6.
    ramp: float = .2               # 从起步到全速要多少秒
    glide: float = .4              # 松键后还滑多远（米）
    side: float = SIDE
    lag: float = .3                # 每张画面从截取到认完的秒数
    noise: float = 1.              # 方位读数误差（度）
    busy: bool = False             # 人群、雨雪使画面一直在变
    no_map: bool = False           # 小地图认不出，画面外的目标只能粗估方向
    star: bool = False             # 悬赏目标：距离写在标记下方，假定目标在画面外时没有距离
    tip: float | None = None       # 离目标多近时出现调用方要等的到达提示；None 为不等提示，只看距离
    stroll: tuple = (0., 0.)       # 目标自己走动的速度
    lost: tuple = ()               # (起始秒, 秒数)：看不到标记
    cover: float | None = None     # 这个方向的极远处有另一个标记：和它几乎重合时看不到目标标记，挨得近时读不到距离
    dark: tuple = ()               # (起始秒, 秒数)：读不到距离
    jump: tuple = ()               # (起始秒, 张数, 读数)：距离读错
    moved: tuple = ()              # (起始秒, 新目标)
    frozen: float | None = None    # 从这一秒起截图不再更新
    expect: str = ''               # 空为到达；否则为停下原因里的字样
    flip: int = 1                  # 镜像时为 -1，使读数误差也镜像


def driver_accepts(keys, seconds, release_when):
    """按真实输入驱动的参数规则核对一次 activity_keys，不发送按键。"""
    try:
        ChildInputBase.activity_keys(SimpleNamespace(_guarded_activity_keys=lambda *a: None),
                                     keys, seconds, lambda: None, release_when)
    except RuntimeError:
        return False
    return True


class World:
    """既是场地，也是 walk_to 看到的输入驱动。"""

    def __init__(self, case):
        self.c, self.target = case, case.target
        self.x = self.z = self.t = 0.
        self.yaw = case.yaw
        self.v, self.down = 0., False
        self.frames = self.jumps = 0
        self.airborne = 0.
        self.leaps = []
        self.seen = self.before = None
        self.calls, self.path = [], [(0., 0.)]
        self.violations = self.blind_walk = 0
        self.nearest = self.distance()

    # ---- 场地 ----
    def push_out(self, x, z):
        """碰到墙就沿法线退出来，因此斜着走会贴墙滑行。"""
        for _ in range(4):
            hit = False
            for (ax, az), (bx, bz) in self.c.walls + (() if self.t < self.airborne else self.c.low):
                size = (bx-ax)**2+(bz-az)**2
                k = max(0., min(1., ((x-ax)*(bx-ax)+(z-az)*(bz-az))/size))
                nx, nz = x-ax-k*(bx-ax), z-az-k*(bz-az)
                far = hypot(nx, nz)
                if far < BODY-1e-9:
                    hit = True
                    x, z = x+nx/far*(BODY-far), z+nz/far*(BODY-far)
            if not hit:
                return x, z
        return self.x, self.z

    def advance(self, seconds):
        c = self.c
        while seconds > 1e-9:
            dt = min(.02, seconds)
            seconds -= dt
            self.t += dt
            if self.down:
                self.blind_walk += self.seen is not None and self.seen.bearing is None
                self.v = min(c.speed, self.v+c.speed*dt/c.ramp)
            else:
                self.v = max(0., self.v-c.speed**2/(2*c.glide)*dt)
            r = radians(self.yaw)
            self.x, self.z = self.push_out(self.x+sin(r)*self.v*dt, self.z+cos(r)*self.v*dt)
            self.target = self.target[0]+c.stroll[0]*dt, self.target[1]+c.stroll[1]*dt
            self.nearest = min(self.nearest, self.distance())
        if c.moved and self.t >= c.moved[0]:
            self.target = c.moved[1]
        self.path.append((self.x, self.z))

    def distance(self):
        return hypot(self.target[0]-self.x, self.target[1]-self.z, self.c.height)

    def bearing(self):
        return mw.wrap(degrees(atan2(self.target[0]-self.x, self.target[1]-self.z))-self.yaw)

    def on_screen(self):
        """标记落在画面哪里：镜头在身后上方、略向下看；目标在画面外时贴着椭圆。"""
        angle, flat = radians(self.bearing()), hypot(self.target[0]-self.x, self.target[1]-self.z)
        right, ahead, up = sin(angle)*flat-self.c.side, cos(angle)*flat+BACK, self.c.height+1-HIGH
        p = radians(PITCH)
        depth, rise = ahead*cos(p)-up*sin(p), ahead*sin(p)+up*cos(p)
        dx, dy = right, -rise
        if depth > .1:
            x, y = 960+FOCAL*dx/depth, 540+FOCAL*dy/depth
            if hypot((x-960)/701, (y-497)/324) < .985:
                return x, y, False
        k = hypot(dx/701, dy/324) or 1.
        return 960+dx/k, 497+dy/k, True

    # ---- 取帧 ----
    def see(self):
        c, now = self.c, self.t
        if c.frozen is None or now < c.frozen:
            self.frames += 1
            wobble = c.noise*sin(self.frames*12.9898)*c.flip
            x, y, edge = self.on_screen()
            metres = None if c.star and edge else round(self.distance())
            # 画面里的标记按离镜头中线的偏移算方位；画面外的靠小地图，认不出或被自己的箭头盖住时粗估。
            rough = edge and (c.no_map or c.star and self.distance() < 8)
            bearing = mw.wrap((self.bearing() if edge and not rough else screen_bearing(x, y, edge))+wobble)
            if c.jump and now >= c.jump[0] and self.jumps < c.jump[1]:
                self.jumps += 1
                metres = c.jump[2]
            if c.dark and c.dark[0] <= now < sum(c.dark):
                metres = None
            if c.lost and c.lost[0] <= now < sum(c.lost):
                bearing = metres = None
            apart = 180 if c.cover is None else abs(mw.wrap(self.bearing()+self.yaw-c.cover))
            metres = None if apart < 4.3 else metres
            bearing = None if apart < 1.6 else bearing
            place = self.x, self.z, self.yaw
            still = (not c.busy and self.before is not None
                     and hypot(place[0]-self.before[0], place[1]-self.before[1]) < .05
                     and abs(place[2]-self.before[2]) < .2)
            self.before = place
            fresh = mw.Sight(now, self.frames, bearing, metres, still, rough, picture=self.distance())
        else:
            fresh = self.seen
        self.advance(c.lag)
        self.seen = fresh
        return fresh

    # ---- 输入 ----
    def view_turn(self, units, guard):
        guard()
        self.violations += not self.down or not 0 < abs(units) <= 20000
        self.calls.append(('turning', units))
        self.yaw += units*TURNED*self.c.gain/2

    def hotel_turn_step(self, step, guard):
        self.violations += type(step) is not int or step == 0 or abs(step) > 1600
        guard()
        self.calls.append(('turn', step))
        self.yaw += step*TURNED*self.c.gain*(1+self.c.coast)
        self.advance(abs(step)/60*.018)

    def hotel_steer(self, step, guard):
        self.violations += type(step) is not int or step == 0 or abs(step) > 60 or not self.down
        guard()
        self.calls.append(('steer', step))
        self.yaw += step*TURNED*self.c.gain

    def activity_keys(self, keys, seconds, guard, release_when=None):
        self.violations += keys not in (('w',), ('a',), ('d',), ('space',)) or not driver_accepts(keys, seconds, release_when)
        guard()
        if keys == ('space',):
            self.violations += not self.down or seconds != .07 or self.distance() <= 5
            self.calls.append(('space', seconds))
            self.leaps.append((self.t, self.yaw, self.x, self.z))
            if len(self.leaps) > self.c.missed:
                self.airborne = self.t+.5
            self.advance(seconds)
            return
        if keys != ('w',):
            return self.shuffle(1 if keys == ('d',) else -1)
        self.calls.append(('w', seconds))
        end, self.down = self.t+seconds, True
        try:
            while self.t < end and not release_when():
                self.advance(.02)
        finally:
            self.down = False

    def shuffle(self, side):
        """横着挪一下，实机里约 0.7～1.3 米。"""
        self.calls.append(('side', side))
        r = radians(self.yaw+90*side)
        for _ in range(9):
            self.x, self.z = self.push_out(self.x+sin(r)*.1, self.z+cos(r)*.1)
        self.advance(.12)


def run(case, walker=None):
    world, walker = World(case), walker or mw.Walker()
    tip = None if case.tip is None else lambda sight: sight.picture <= case.tip
    def jump(picture, angle):
        mw.jump_forward(world, lambda: None, lambda text: None, angle)
    intent = mw.walk_to(world, world.see, lambda: None, walker, tip, jump=jump)
    return dict(arrived=intent.action == mw.ARRIVED, reason=intent.reason, seconds=round(world.t, 1),
                left=round(world.distance(), 1), nearest=round(world.nearest, 1), turns=sum(k == 'turn' for k, _ in world.calls),
                holds=sum(k == 'w' for k, _ in world.calls), calls=world.calls, gain=walker.gain,
                violations=world.violations, blind_walk=world.blind_walk, path=world.path, leaps=world.leaps)


def mirror(case):
    def flip(point):
        return -point[0], point[1]
    return replace(case, name=case.name+'（镜像）', target=flip(case.target), yaw=-case.yaw, flip=-case.flip,
                   side=-case.side, stroll=flip(case.stroll), cover=None if case.cover is None else -case.cover,
                   walls=tuple((flip(a), flip(b)) for a, b in case.walls),
                   low=tuple((flip(a), flip(b)) for a, b in case.low),
                   moved=(case.moved[0], flip(case.moved[1])) if case.moved else ())


def wall(x1, z1, x2, z2):
    return ((x1, z1), (x2, z2))


def rate_cases():
    for gain in (.2, .4, 1, 2, 4.2, 8.4, 9):
        yield Case(f'转角为初值的 {gain} 倍', (8, -50), gain=gain)


def cases():
    box = (wall(-6, 14, -6, 24), wall(6, 14, 6, 24), wall(-6, 24, 6, 24))     # 开口朝向角色的死胡同
    room = (wall(20, 10, 40, 10), wall(40, 10, 40, 30), wall(40, 30, 20, 30), wall(20, 30, 20, 10))
    return [
        Case('正前方直行', (0, 60)),
        Case('右前方', (30, 40)),
        Case('正后方', (2, -40)),
        Case('很远，途中无阻挡', (150, 420)),
        Case('起点就在目标旁', (1, 2)),
        Case('转角是估计的 3 倍，会转过头', (30, 40), gain=3.),
        Case('转角只有估计的 0.4 倍', (-40, -10), gain=.4),
        Case('每次转完还多滑四成', (25, 30), coast=.4),
        Case('走得慢', (20, 30), speed=3.),
        Case('4K 取帧慢', (30, 60), lag=1.6),
        Case('方位读数抖动', (30, 60), noise=4.),
        Case('小地图认不出，目标在身后', (10, -40), no_map=True),
        Case('一根柱子挡路', (0, 40), walls=(wall(-.6, 15, .6, 15),)),
        Case('矮墙挡路', (2, 40), low=(wall(-5, 15, 5, 15),)),
        Case('第一跳没跳过', (2, 40), low=(wall(-5, 15, 5, 15),), missed=1),
        Case('短墙挡路', (2, 40), walls=(wall(-5, 15, 5, 15),)),
        Case('长墙，只有右侧能过', (3, 40), walls=(wall(-60, 15, 14, 15),)),
        Case('长墙，只有左侧能过', (3, 40), walls=(wall(-14, 15, 60, 15),)),
        Case('斜墙', (0, 45), walls=(wall(-12, 10, 8, 22),)),
        Case('墙多，画面一直在变', (2, 40), walls=(wall(-5, 15, 5, 15),), busy=True),
        Case('取帧慢，短墙挡路', (2, 60), walls=(wall(-5, 25, 5, 25),), lag=1.6),
        Case('接连两面墙', (0, 70), walls=(wall(-20, 20, 4, 20), wall(-4, 40, 20, 40))),
        Case('走进死胡同再绕出来', (0, 50), walls=box),
        Case('目标在四面围住的屋里', (30, 20), walls=room, expect='仍被挡住'),
        Case('目标在楼上', (5, 40), height=8, expect='楼上或楼下'),
        Case('目标在楼下', (-5, 40), height=-7, expect='楼上或楼下'),
        Case('目标在楼上，小地图认不出', (5, 40), height=8, no_map=True, expect='离目标|目标可能'),
        Case('目标在楼下，小地图认不出', (5, 40), height=-7, no_map=True, expect='离目标|目标可能'),
        Case('标记短暂消失', (10, 60), lost=(4, 2.)),
        Case('标记一直消失', (10, 60), lost=(4, 999), expect='看不到目标标记'),
        Case('距离短暂读不到', (10, 60), dark=(4, 2.)),
        Case('距离一直读不到', (10, 60), dark=(4, 999), expect='读不到目标距离'),
        Case('距离读错一张，像是已到达', (10, 60), jump=(4, 1, 2)),
        Case('距离连错两张', (10, 60), jump=(4, 2, 2)),
        Case('目标中途换地方', (10, 60), moved=(5, (-60, 10))),
        Case('截图不再更新', (10, 60), frozen=4., expect='画面一直没有更新'),
        Case('太远走不完', (0, 3000), expect='走向目标超过'),
        # 悬赏：快速移动后离目标 6～12 米、大致面向它；以调用方看到的提示为准
        Case('悬赏，12 米', (-1, 12), star=True, tip=3.4),
        Case('悬赏，6 米', (.5, 6), star=True, tip=3.4),
        Case('悬赏，取帧慢', (1, 12), star=True, tip=3.4, lag=1.6),
        Case('悬赏，提示要更近才出现', (-1, 9), star=True, tip=2.),
        Case('悬赏，提示一直不出现', (-1, 9), star=True, tip=0., expect='没有出现到达提示'),
        Case('悬赏，目标走开', (1, 10), star=True, tip=3.4, stroll=(.5, 1.2)),
        Case('悬赏，目标迎面走来', (1, 12), star=True, tip=3.4, stroll=(0., -1.2)),
        Case('悬赏，落地时背对目标', (3, -11), star=True, tip=3.4),
        Case('悬赏，隔着一段栏杆', (0, 12), star=True, tip=3.4, walls=(wall(-3, 6, 3, 6),)),
        Case('悬赏，第一张距离就读错', (0, 6), star=True, tip=3.4, speed=6.9, lag=.5, jump=(0, 1, 250)),
        Case('悬赏，快到时读不到距离', (0, 36), star=True, speed=6.9, lag=.5, dark=(4.4, 1.4)),
        Case('悬赏，星标被远处的标记盖住', (0, 13), star=True, tip=3.4, cover=0.),
        Case('悬赏，星标被盖住，右边是墙', (-1, 12), star=True, tip=3.4, cover=-4.8, walls=(wall(.6, -5, .6, 20),)),
        Case('悬赏，很远的星标被盖住，挪几步错不开', (4, 120), star=True, tip=3.4, cover=2., expect='目标'),
    ]


def main():
    print(f"{'轨迹':<26}{'到达':>4}{'剩余':>7}{'最近':>7}{'用时':>7}{'转':>4}{'走':>4}{'违约':>4}{'盲走':>4}  原因")
    for base in cases():
        for case in (base, mirror(base)):
            r = run(case)
            print(f"{case.name:<26}{int(r['arrived']):>4}{r['left']:>7}{r['nearest']:>7}{r['seconds']:>7}{r['turns']:>4}{r['holds']:>4}"
                  f"{r['violations']:>4}{r['blind_walk']:>4}  {r['reason']}")


if __name__ == '__main__':
    main()
