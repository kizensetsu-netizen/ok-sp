"""旅馆里走进下一间房，或走到房间里的东西旁边：每张新画面里的标记 → 转视角、往哪边跑、绕开、穿门、停手。

没有固定路线。DoorWalker 是纯决策，不读画面、不发输入；hotel_sight.DoorEyes 把新画面认成 Look；
walk_through 把决定交给现有的输入函数。用法：

    end = walk_through(native, DoorEyes(capture, task), guard)
    if end.action != PASSED: 停下并告诉用户 end.reason
    end = walk_to(native, DoorEyes(capture, task, kind), guard, kind)       # 走到出现 F 提示为止，返回 ARRIVED

门在哪、哪里挡过路都记在以起点为原点的平面上，自己转了多少、跑了多少按时间推算，看到门标时校正，
所以门标被头、人或别的标记盖住时照样往前走。镜头一直朝着门，对正和绕路靠斜着跑、横着跑和后退。
"""
from dataclasses import dataclass, field
from heapq import heappop, heappush
from math import atan, atan2, cos, degrees, exp, hypot, radians, sin, tan
import time

from src.daily_flow import turn_rate
from src.daily_flow.camera_turn import RUN_LIMITS
from src.daily_flow.walk_intent import ARRIVED, LOOK, STOP, TURN, Intent, stop, wrap

PASSED = 'passed'
GONE = 'gone'            # 读不到房号了，也没见它变成下一间：可能走过去了，也可能只是一时读不出

KINDS = '战斗门', '精英门', '首领门', '补给门', '事件门'     # 几扇门都看得到时先走哪种
FIGHTS = KINDS[:3]                                           # 看到这几种就直接去，不再环视
GATE = '门洞'                                                # 图标和名字都认不出来，只看到门洞的门

RUNS = {'w': 0, 'wd': 45, 'd': 90, 's': 180, 'a': -90, 'wa': -45}   # 按住哪些键、往镜头正前方偏右多少度跑
FOCAL, BOOM, SHOULDER = 960, 2.3, .73   # 焦距；镜头在角色身后、右侧多少米
VIEWS = [(tilt, high) for high in (2.21, 1.8, 1.35) for tilt in range(10)]   # 镜头往下看多少度、门标比镜头高多少米：各间房不同
SPEED, GAIN, SLOW = 4.3, 12., 8.4    # 每秒跑多少米；起步、换方向时和松键后，每秒能变多少（画面还会往前滑约 1.1 米）
LEAD = .2                # 角色跑在画面前面约 .1 秒，按键再过约 .1 秒才起作用：决定往哪边跑时按这么多秒以后的位置算
SETTLE = .35             # 转视角有时一下到位，有时要这么多秒才转完
UNSURE = 8.              # 起跑时要转多过这么多度，先站着转好、核对过再跑
FIRST = 3.               # 不用转就能起跑时，也先转这么多度，核对比例
DRAG = 15.               # 横着、斜着跑过 .35 秒以后镜头每秒跟着转多少度，松键后约一秒才转完
STUCK = .15              # 按着键而画面不动，累计这么多秒算被挡住
NEAR = 2.6               # 离要去的东西这么近以后，只一下一下地走
CLOSE = 3.3              # 离门这么近时，门标已经到了画面顶上，看不到是正常的
SCAN = -34, 54, 108, 162, 216, 268   # 环视时依次看哪些方向。先往左一点：门可能正好在自己的头后面
TRIES = 5                # 一个方向最多认几张：图标、名字每张重新认；门洞要几张放在一起看，头两张里什么都没动就不再看
LEG, LEGS = 5., 12       # 朝门洞每走这么多米，停下重新认一次图标和名字；最多走几段
FLOOR, LEAN = 1.2, 8     # 按门洞底边算远近时，当作镜头平视时离地 1.2 米、往下看 8 度。各间房不同，只算得出大概
LIGHT = 1.2              # 碰到门口的光、房号变成下一间时，人离门约多少米
MOVES = 0, 180, 90, -90, 0   # 看完一圈什么都没有时，依次往开始时的哪个方向换地方


@dataclass(frozen=True)
class Door:
    """一张画面里认准的一个门标。"""
    kind: str
    x: float         # 门名字样中心，1920×1080 画面坐标
    y: float
    size: float = field(default=0., compare=False)      # 每个字多少像素；0 为没量


@dataclass(frozen=True)
class Look:
    """一张新画面里看到的内容。"""
    t: float                     # 捕获时间（秒）
    frame: int                   # 递增帧号，重复或倒退的不作证据
    here: bool = True            # 看得到房号；False 表示弹出了别的页面，或已经开打
    doors: tuple = ()            # 认准的门标（Door）；full 为 False 时只含正在跟的那一扇
    full: bool = False           # 是否认过整张画面。只有 True 时，doors 为空才说明这个方向没有门
    still: bool = False          # 与上一张新画面相比，人物以外的场景几乎没动
    gates: tuple | None = ()     # 看准的门洞（hotel_gate.Gate），近的在前；None 表示要在原地再给一张才说得准
    saw: tuple = ()              # 图标、名字、门洞各有多像，写日志用
    picture: object = field(default=None, repr=False, compare=False)
    prompt: bool = False         # 有要找的那样东西的 F 提示；只在找物品标记时看
    next: bool = False           # 房号已经变成下一间。碰到门口的光就变，人可能还在门外
    fresh: object = field(default=None, repr=False, compare=False)  # 转完后重新取图、核对房号


@dataclass
class Place:
    """记住的一扇门。"""
    kind: str
    spot: tuple
    t: float                     # 上次看到它的时刻
    turned: float                # 那时 DoorWalker.turned 是多少


def rotate(right, ahead, yaw):
    """朝向 yaw 时右边、前方各多少米 → 平面上的位移；yaw 取负就是反过来换算。"""
    r = radians(yaw)
    return right*cos(r)+ahead*sin(r), ahead*cos(r)-right*sin(r)


def bearing(spot):
    """右边、前方各多少米 → 偏右多少度。"""
    return degrees(atan2(*spot))


def ground(door, view):
    """门标的画面位置 → 门在角色右边、前方各多少米。view 是 VIEWS 里的一种；它不准时远近会偏，方向仍大致准。"""
    tilt, high = radians(view[0]), view[1]
    rise = max(.06, atan((540-door.y)/FOCAL)-tilt)
    depth = (high-BOOM*sin(tilt))/tan(rise)
    return (door.x-960)/FOCAL*depth+SHOULDER, depth-BOOM


def sized(door):
    """字越大离得越近：6 米以内按字的大小算在镜头前方多少米，很准；再远字都差不多大，返回 None。"""
    slant = hypot(FOCAL, door.x-960)/FOCAL
    size = door.size/slant
    return 60/(size-11.5)/slant if size > 21.5 else None


def detour(start, goal, bumps):
    """避开挡过路的地方从 start 到 goal，返回第一段直走到哪里。越靠近挡过路的地方越不划算，但不会算作走不通。

    bumps 每处是 (x, z, 当时往哪边跑)。她站过的地方是空的：从挡住的地方往回退、往旁边让都不算靠近。"""
    wide, cell = min(1.6, .75+.08*len(bumps)), .6

    def toll(x, z):
        total = 0.
        for a, b, (u, v) in bumps:
            ahead = (x-a)*u+(z-b)*v+.5           # 比当时站的地方往前多少米
            if ahead > 0:
                total += min(1, ahead/.3)*exp(-((x-a)**2+(z-b)**2)/wide**2)
        return 15*total

    def straight(x, z):
        size = hypot(x-start[0], z-start[1])
        n = int(size/.3)+1
        return size*(1+sum(toll(start[0]+(x-start[0])*(k+.5)/n, start[1]+(z-start[1])*(k+.5)/n) for k in range(n))/n)
    if straight(*goal) < 1.1*hypot(goal[0]-start[0], goal[1]-start[1])+.2:
        return goal
    # 从 goal 往回搜到 start，沿途每一格都知道离 goal 还要多少。只搜附近：按着键时也要算，不能超过几十毫秒
    xs, zs = zip(start, goal, *(bump[:2] for bump in bumps))
    left, right, near, far = min(xs)-5, max(xs)+5, min(zs)-5, max(zs)+5
    end = round((start[0]-goal[0])/cell), round((start[1]-goal[1])/cell)
    cost, after, heap, tolls = {(0, 0): 0.}, {}, [(0., 0., (0, 0))], {}
    while heap:
        _, here, (i, j) = heappop(heap)
        if (i, j) == end:
            break
        if here > cost[i, j]:
            continue
        for di, dj in (0, 1), (1, 0), (0, -1), (-1, 0), (1, 1), (1, -1), (-1, 1), (-1, -1):
            n = i+di, j+dj
            if n not in tolls:
                x, z = goal[0]+n[0]*cell, goal[1]+n[1]*cell
                tolls[n] = 1+toll(x, z) if left < x < right and near < z < far else 1e9
            total = here+hypot(di, dj)*cell*tolls[n]
            if total < cost.get(n, 1e9):
                cost[n], after[n] = total, (i, j)
                heappush(heap, (total+hypot(n[0]-end[0], n[1]-end[1])*cell, total, n))
    path = [end]
    while path[-1] in after:
        path.append(after[path[-1]])
    for n in reversed(path[1:]):
        spot = goal[0]+n[0]*cell, goal[1]+n[1]*cell
        if straight(*spot) < 1.1*(cost[end]-cost[n])+.4:
            return spot
    return spot if path[1:] else goal            # 都要擦着挡过路的地方走：先走一格


class DoorWalker:
    name, drift = '门', .1                       # drift：每跑一米，推算的位置可能错多少米
    learns = True                                # 门标的远近算得准，看转角对不对就改转角比例
    close = False                                # 就在旁边，一下一下地点着走：每下之前不必先核对转角
    above = CLOSE                                # 离得这么近时标记会在画面外面，看不到不算丢了
    slides = True                                # 松键后滑的一米多算进位置：停下来再看时常常已经看不到门标
    unseen = stop('换了几个地方环视，都没看到门标，已停下')
    left = Intent(PASSED, '已离开这间房')
    unsure = Intent(GONE, '读不到房号，停下看看在哪')

    def __init__(self):
        self.at, self.ran = (0., 0.), (0., 0.)   # 镜头跟着的位置；同样按时间推算、但不用门标校正的位置
        self.v, self.steady = (0., 0.), False    # 现在往哪边跑、多快；是不是已经全速
        self.yaw = self.final = 0.               # 画面现在的朝向（度）；转完以后的朝向
        self.turned, self.quiet = 0., 0.         # 只按比例推算、没有量过的，一共转过多少度；到什么时候一定转完
        self.swing, self.swung = 0., -1.         # 横着跑以后镜头还要跟着转多少度；到什么时候转完
        self.fixed = 0.                          # 朝向一共被门标校正过多少度
        self.vague, self.astray = 0., 0.         # 推算的朝向可能错多少度；推算的位置可能错多少米
        self.odd = 0.                            # 上一次转得和推算的差很多时，实际是推算的多少倍
        self.strange = False                     # 门标挪得和推算的差太多：转视角的比例多半变了
        self.proven = False                      # 上一次转了多少度是比较画面量出来的，不是按比例推算的
        self.keys, self.since = '', 0.           # 正按着的键、从什么时候起
        self.held = 0.                           # 按着键而画面不动的累计秒数
        self.view = VIEWS[0]                     # 现在当作哪一种；每一种有多不像
        self.doubt = {view: .02*view[0]+.1*(2.21-view[1]) for view in VIEWS}
        self.base = None                         # 用来比较的上一次：(门标, 推算的位置, 朝向, 校正过的位置, 朝向校正过多少)
        self.doors, self.goal = [], None         # 见过的各扇门；要去的那一扇
        self.want = len(FIGHTS)                  # 只去 KINDS 里前几种；转完一圈才放宽
        self.blind, self.lost = 0., 0            # 上次看到要去的门以后跑了多远；该看到而没看到几次
        self.bumps, self.fresh = [], 0           # 挡过路的地方；其中几处是上次看到门以前记下的
        self.way, self.blocks = None, 0          # 绕路时的下一个拐点；一共被挡住几次
        self.misses, self.back = 0, None         # 到了门口没进去几次；正在退开：(从哪里, 退多少米)
        self.retreat = False                     # 这次退开只为让门标回到画面里，不是没走进去
        self.failed, self.front = 0., None       # 第一次没进去时朝哪个方向；再试时该从哪个方向进门
        self.angle = 0.                          # 从第一次没进去的方向转多少度，能正对着门
        self.align = False                       # 已经绕到门前，等上一次转视角结束
        self.wrong = None                        # 上次绕到哪个方向进门，重新找门时也记着
        self.line = None                         # 到了门口就一直朝着这个方向
        self.scan, self.moves = None, 0          # 环视：(开始时的朝向, 看过几个方向)；换过几次地方
        self.peeks = iter((-20, -28))            # 起步前丢了门标，逐次往左多看一点，都在能核对转角的 30 度内
        self.looks, self.saw = 0, ()             # 这个方向认过几张；各样最像的有多像
        self.legs, self.vain = 0, []             # 朝门洞走过几段；走不进去的门洞在哪
        self.sight, self.lit = None, None        # 刚才看到的门洞在哪个方向；房号变的时候人在哪
        self.hole = None                         # 这一圈里最值得试的门洞：(优先顺序, 位置)
        self.report = ''                         # 要写进日志的一句话
        self.leave = None                        # 正在换地方：(从哪里, 朝哪个方向)
        self.last = self.start = self.done = None
        self.counted = self.clear = None         # 房号从什么时候起变成下一间；从什么时候起算过了门、又没被挡住
        self.light = None                        # 在哪里碰到门口的光
        self.sent, self.stale = Intent(LOOK, ''), 0
        self.missing, self.missing_since = 0, 0.
        self.seen = False                        # 看到过这间房的房号

    # ---- 记住的位置 ----
    def _ahead(self, spot, yaw, lead=0.):
        """镜头朝着 yaw 时，某处在自己右边、前方各多少米；lead 为按多少秒以后的位置算。"""
        return rotate(spot[0]-self.at[0]-lead*self.v[0], spot[1]-self.at[1]-lead*self.v[1], -yaw)

    def _ground(self, door):
        depth = sized(door)
        return ground(door, self.view) if depth is None else ((door.x-960)/FOCAL*depth+SHOULDER, depth-BOOM)

    def _spot(self, right, ahead):
        dx, dz = rotate(right, ahead, self.yaw)
        return self.at[0]+dx, self.at[1]+dz

    @property
    def door(self):
        """下一张画面里要跟的门标和它该在的位置；None 表示要认整张画面。"""
        if self.goal is None:                    # 按着键时不认整张画面
            return Door('', -1, -1) if self.sent.action in RUNS else None
        if self.sent.action == LOOK:
            return None
        turn = self.final+self.sent.step*turn_rate.TURN.value-self.yaw
        door = self._expect(self.yaw+(.5*turn if self.sent.action in RUNS else turn))
        # 只大致知道自己在哪时，总在画面里找
        return door if self.astray < 1 else Door(door.kind, max(200, min(1700, door.x)), max(60, door.y))

    def _expect(self, yaw):
        right, ahead = self._ahead(self.goal.spot, yaw)
        depth, tilt, high = ahead+BOOM, radians(self.view[0]), self.view[1]
        if depth < .5:
            return Door(self.goal.kind, -1, -1)
        return Door(self.goal.kind, 960+FOCAL*(right-SHOULDER)/depth,
                    540-FOCAL*tan(atan((high-BOOM*sin(tilt))/depth)+tilt))

    # ---- 推算和校正 ----
    def _moved(self, look, walking):
        """按发出去的动作推算自己转了多少、跑到了哪里。"""
        sent, dt = self.sent, look.t-self.last.t
        if sent.step:
            angle = sent.step*turn_rate.TURN.value
            self.final += angle
            if not self.proven:
                self.turned += angle
            self.vague = hypot(self.vague, .02*angle if self.proven else .06*angle)
            self.proven = False
            self.quiet = look.t+SETTLE*(sent.action in RUNS)      # 站着转时已经等过了
        shift = self.swing*(1-exp(-dt/.4))
        self.swing, self.final, self.yaw = self.swing-shift, self.final+shift, self.yaw+shift
        self.vague = hypot(self.vague, .5*shift)
        self.yaw = self.final if look.t >= self.quiet else self.yaw+(self.final-self.yaw)*(1-exp(-dt/.08))
        want, back = (0., 0.), 0.
        if walking and sent.action in RUNS:
            if self.keys != sent.action:
                if not self.keys:                # 上一张还没按键：认完它才按下去的
                    dt = min(dt, .06)
                self.keys, self.since, self.held = sent.action, look.t, 0.
            stuck = look.still and look.t-self.since > .25
            self.held = self.held+dt if stuck else 0.
            if stuck:                            # 停住以后还多算了一段
                back, self.v = min(.8, self.blind) if any(self.v) else 0., (0., 0.)
            else:
                want = rotate(0, SPEED, self.yaw+RUNS[self.keys])
            if look.t-self.since > .35 and self.keys not in 'ws':
                self.swing += DRAG*dt*(1 if RUNS[self.keys] > 0 else -1)
                self.swung = look.t+.9
        else:
            self.keys, self.held = '', 0.
        dx, dz = want[0]-self.v[0], want[1]-self.v[1]
        ramp = hypot(dx, dz)/(GAIN if self.keys else SLOW)       # 变到想要的速度要多少秒
        k = min(1., dt/(ramp or 1e-9))
        old, self.v = self.v, (self.v[0]+dx*k, self.v[1]+dz*k)
        self.steady, ramp = k == 1 and any(want), min(dt, ramp)
        # 变速那一段按平均速度算：停下来以后两张画面隔得久，中间滑的也要算
        run = [(a+b)/2*ramp+b*(dt-ramp) for a, b in zip(old, self.v)] if self.slides else [v*dt for v in self.v]
        size = hypot(*run)
        self.blind, self.astray = self.blind+size, self.astray+self.drift*size
        dx, dz = rotate(0, -back, self.yaw+RUNS.get(self.keys, 0))
        dx, dz = dx+run[0], dz+run[1]
        self.at = self.at[0]+dx, self.at[1]+dz
        self.ran = self.ran[0]+dx, self.ran[1]+dz

    def _notice(self, look):
        """把看到的门标对到记住的各扇门上，校正朝向和位置；没见过的门记下来。"""
        left = list(self.doors)
        for d in look.doors:
            spot = self._ground(d)
            if look.next and self.goal and hypot(*(a-b for a, b in zip(self._spot(*spot), self.goal.spot))) > 2:
                continue                         # 下一间里开打用的东西，标记和门标一样

            def off(door):
                return wrap(bearing(self._ahead(door.spot, self.yaw))-bearing(spot))
            door = min((k for k in left if k.kind == d.kind), key=lambda k: abs(off(k)), default=None)
            error, turned = (off(door), self.turned-door.turned) if door else (999., 0.)
            # 方向差有两个来源，按各自可能错多少来分：画面转得比推算的多或少；自己的位置推算得不准（离门越近影响越大）
            turning = .1+hypot(self.vague, .4*(self.final-self.yaw))
            place = degrees(atan2(.1+self.astray, hypot(*spot)))
            if abs(error) > 4+3*hypot(turning, place):
                times = 1+error/turned if abs(turned) > 4 else 0.
                if not .2 < times < 5 or place > 15:
                    if look.full or self.goal and self.goal.kind == GATE:
                        self.doors.append(Place(d.kind, self._spot(*spot), look.t, self.turned))
                    continue
                # 只错一次是游戏放大了这次转动；连着两次错得一样，才是比例不同
                if self.learns and .8 < times/(self.odd or 1e9) < 1.25:
                    rate = turn_rate.TURN.value*times
                    turn_rate.TURN.learn(1, max(turn_rate.LOWEST, min(turn_rate.HIGHEST, rate)))
                    times = 0.
                self.odd, self.base, place = times, None, 0.
                self.strange = self.strange or bool(times) and not .7 < times < 1.4
            left.remove(door)
            share = turning**2/(turning**2+place**2)
            self.yaw, self.fixed = self.yaw+share*error, self.fixed+share*error
            if look.t >= self.quiet:
                self.final = self.yaw
            door.t, door.turned = look.t, self.turned-(self.final-self.yaw)      # 还没转完的不算
            if door is not self.goal:
                door.spot = self._spot(*spot)
                continue
            self.vague = turning*place/hypot(turning, place)
            self.blind, self.astray, self.lost = 0., 0., 0
            depth = sized(d)
            if depth:                            # 走近了：按字的大小就知道哪一种对
                for view in VIEWS:
                    self.doubt[view] += min(1, abs((ground(d, view)[1]+BOOM)/depth-1))
                self.view = min(VIEWS, key=self.doubt.__getitem__)
            elif self.steady:
                self._level(d, look.t < self.swung)
            else:
                self.base = None
            self._settle(door, self._spot(*self._ground(d)))

    def _settle(self, door, now):
        """看到要去的门在 now：门不会动，是自己的位置推算错了。看不到门标那段时间里记下的地方也一样错。"""
        dx, dz = door.spot[0]-now[0], door.spot[1]-now[1]
        self.at = self.at[0]+dx, self.at[1]+dz
        self.bumps[self.fresh:] = [(x+dx, z+dz, way) for x, z, way in self.bumps[self.fresh:]]
        self.fresh = len(self.bumps)

    def _level(self, door, swings):
        """推算跑出 2 米以后，看镜头往下看多少度、门标多高时，前后两次看到的门标正好在同一处。"""
        now = door, self.ran, self.yaw, self.at, self.fixed
        if self.base is None:
            self.base = now
            return
        old, ran, yaw, at, fixed = self.base
        dx, dz = self.ran[0]-ran[0], self.ran[1]-ran[1]
        size = hypot(dx, dz)
        if size < max(2, hypot(*ground(door, self.view))/6):
            return
        self.base = now
        wrong, moved, turn = {}, False, fixed-self.fixed
        for view in VIEWS:
            a, b, c = rotate(*ground(old, view), yaw), rotate(*ground(door, view), self.yaw), rotate(*ground(door, view), self.yaw+turn)
            wrong[view] = min(1, hypot(a[0]-b[0]-dx, a[1]-b[1]-dz)/size)
            moved |= hypot(a[0]-c[0], a[1]-c[1]) > .4*size       # 贴着东西滑过去也算走了
        if not moved and door.size > 15.5:       # 画面还在动，人却几乎没走：其实被挡住了，这段时间的校正都不对。15 米以内才看得出
            self.held, self.at = STUCK, at
            self.yaw, self.final, self.fixed = self.yaw+turn, self.final+turn, fixed
            return
        if swings or min(wrong.values()) > .3:   # 镜头还在转，或贴着东西滑行
            return
        for view in VIEWS:
            self.doubt[view] += wrong[view]
        best = min(VIEWS, key=self.doubt.__getitem__)
        if self.doubt[best] < self.doubt[self.view]-.3:
            old = hypot(*ground(door, self.view))
            self.view, self.way = best, None
            self.goal.spot = self._spot(*ground(door, best))
            if not .75 < hypot(*ground(door, best))/old < 1.33:      # 原来记下的地方都按错的远近算的
                self.bumps, self.fresh = [], 0

    # ---- 主入口 ----
    def _end(self, intent):
        self.done = self.sent = intent
        return intent

    def _send(self, action, reason, turn=0.):
        step = turn_rate.TURN.units(turn)
        if action in RUNS:                       # 跑动中一次只能发这么多
            step = max(-20000, min(20000, step))
        self.sent = Intent(action, reason, step, RUN_LIMITS.get(tuple(action), 0.))
        return self.sent

    def decide(self, look, walking=False):
        """walking 表示截取这张画面时正按着方向键。"""
        if self.done is not None:
            return self.done
        last = self.last
        if last is not None and (look.frame <= last.frame or look.t <= last.t):
            self.stale += 1
            if self.stale >= 5:
                return self._end(stop('画面一直没有更新，已松键停下'))
            return self._send(LOOK, '画面没有更新')
        self.stale = 0
        if not look.here and self.seen and self.ran != (0., 0.):         # 还没走动就看不到，只是没认出来
            if not self.missing:
                self.missing_since = look.t
            self.missing += 1
            if self.missing >= 3 and look.t >= self.missing_since + .35:
                if self.counted is None and self.unsure:         # 不当作走过去了：房号又出现时可以接着走
                    self.missing = 0
                    self._send(LOOK, self.unsure.reason)
                    return self.unsure
                return self._end(self.left)
        else:
            self.missing = 0
        self.seen |= look.here
        if last is None:
            self.start = look.t
        else:
            self._moved(look, walking)
        self.last = look
        if look.t-self.start > 60:
            return self._end(stop('走向门超过 60 秒，已停下'))
        self._notice(look)
        if look.next and self._through(look):
            return self._end(self.left)
        if self.missing and not look.doors and not look.prompt:
            return self._send(LOOK, '没看到标记，停下重新认')
        return self._next(look, walking)

    def _next(self, look, walking):
        if self.goal is None:
            return self._search(look)
        return self._toward(look) if self.goal.kind == GATE else self._go(look)

    def _through(self, look):
        """房号变了以后，人是不是真的进去了：碰到门口的光房号就变，那时可能还在门外，被门框挡着，或正在往回退。"""
        if self.light is None:
            self.light = self.ran
            if self.leave:                       # 找门时碰到的：可能正好穿过去了，再往前跑一段才看
                self.leave = self.ran, self.leave[1]
        if self.counted is None or self.goal is None:
            self.counted = self.clear = look.t
            return False
        if self.line is None or look.still or self._ahead(self.goal.spot, self.line)[1] > 0:
            self.clear = look.t                  # 被挡住要过 .3 秒才看得出来，所以算过了门还要再顺利跑一会儿
        return (look.t-self.clear > .45 or look.t-self.counted > 14        # 说不准时最多再试 14 秒，绕开门扇再进门要十来秒
                or self.lost and look.full and self._hidden(look))         # 该看得到门标却两次都没有：门在身后了

    # ---- 找门 ----
    def _rank(self, door):
        return KINDS.index(door.kind), abs(bearing(self._ahead(door.spot, self.final)))

    def _search(self, look):
        """看得到战斗门就去；否则原地看一圈，记下每扇门，再去最想去的那扇。"""
        if self.leave:
            (x, z), way = self.leave
            gone = hypot(self.ran[0]-x, self.ran[1]-z)
            if self.held < STUCK and gone < 3.5:
                turn = wrap(way-self.final)
                return self._send(TURN if abs(turn) > 5 else 'w', f'没看到{self.name}，换个地方再看', turn)
            self.leave = None
            if gone < 1.5 and self.moves < len(MOVES):       # 这边走不开，换个方向
                return self._move(look)
        if self.back:                            # 门洞没走进去
            (x, z), size = self.back
            if self.held < STUCK and hypot(self.ran[0]-x, self.ran[1]-z) < size:
                return self._send('s', '没走进门，退开重新对准')
            self.back, way, self.sight = None, self.sight, None
            return self._send(TURN, '停下再认一次门标', wrap(way-15-self.final))
        if not look.full and not look.doors:
            return self._send(LOOK, f'环视找{self.name}')

        best = min(self.doors, key=self._rank, default=None)
        start, seen = self.scan or (self.final, 0)
        if best and (self._rank(best)[0] < self.want or seen == len(SCAN)):
            self.goal, self.scan, self.blind, self.lost, self.base = best, None, 0., 0, None
            self.want = max(self.want, self._rank(best)[0]+1)
            self.looks, self.saw, self.sight = 0, (), None
            return self._go(look)
        if best is None:
            self.looks, self.saw = self.looks+1, tuple(map(max, look.saw, self.saw or look.saw))
            if look.gates is None and self.looks < TRIES:
                return self._send(LOOK, f'环视找{self.name}')
            if self.saw:
                self.report = '第 {} 处第 {} 个方向：图标最像 {:.2f}，名字最像 {:.2f}，门洞最像 {:.2f}'.format(
                    self.moves+1, seen+1, *self.saw)
            if not seen:
                self.hole = None
            if self.legs < LEGS:
                self._remember_gates(look)
            # 灯饰也像门洞，先看完一圈找门标。走到半路或碰过门口的光，就接着走。
            if self.hole and (seen == len(SCAN) or self.sight is not None or self.lit is not None):
                self.goal = self.hole[1]
            elif self.sight is not None:         # 刚才还看得到，现在被挡住或太近了：朝那边再走一段
                self.goal = Place(GATE, self._along(self.sight, LEG+1), 0., self.turned)
            if self.goal:
                self.sight, self.scan, self.blind = None, None, 0.
                self.looks, self.saw, self.legs, self.way = 0, (), self.legs+1, None
                self.report += f'，朝门洞走，大约 {hypot(*self._ahead(self.goal.spot, 0)):.0f} 米'
                return self._toward(look)
        self.looks, self.saw = 0, ()
        if seen < len(SCAN):
            self.scan = start, seen+1
            return self._send(TURN, f'环视找{self.name}', wrap(start+SCAN[seen]-self.final))
        if look.next and hypot(self.ran[0]-self.light[0], self.ran[1]-self.light[1]) > 2:
            return self._end(self.left)          # 离开碰到光的地方以后哪边都没有门标：已经在里面了
        if self.moves == len(MOVES):
            return self._end(self.unseen)
        self.scan = None
        return self._move(look)

    def _move(self, look):
        self.leave, self.moves, self.held = (self.ran, MOVES[self.moves]), self.moves+1, 0.
        return self._search(look)

    def _remember_gates(self, look):
        """先试没撞过的门洞，再比远近。房号已经变了时，只算碰到光的那一扇。"""
        for gate in look.gates or ():
            fall = max(.1, atan((gate.y-540)/FOCAL)+radians(LEAN))
            # 房号已经变了，再走一次时往里多算一米半：远近只估得出大概，算近了会以为已经进去了
            depth = (FLOOR+BOOM*sin(radians(LEAN)))/tan(fall)+1.5*(self.lit is not None)
            x, z = self._spot((gate.x-960)/FOCAL*depth+SHOULDER, depth-BOOM)
            misses = sum(hypot(x-a, z-b) < 3 for a, b in self.vain)
            if misses >= 2 or self.lit is not None and hypot(x-self.lit[0], z-self.lit[1]) >= 5:
                continue
            rank = misses, hypot(*self._ahead((x, z), 0))
            if self.hole is None or rank < self.hole[0]:
                self.hole = rank, Place(GATE, (x, z), look.t, self.turned)
            if not misses:                       # 这一张里的门洞已经按从近到远排好了
                break

    def _along(self, way, far):
        dx, dz = rotate(0, far, way)
        return self.at[0]+dx, self.at[1]+dz

    def _toward(self, look):
        """朝门洞走。远近算不准，走一段就停下重新认；一认出图标或名字就照它们的来。"""
        ahead = self._ahead(self.goal.spot, self.final, LEAD)
        way = self.final+bearing(ahead) if self.line is None else self.line
        if look.next and self.lit is None:       # 碰到门口的光：门就在前面
            self.lit, self.line, self.goal.spot = self.at, way, self._along(way, LIGHT)
            if abs(wrap(way-self.final)) > 15:   # 斜着跑时镜头一直在转，被门框挡住也看不出来
                return self._send(TURN, '转向门', wrap(way-self.final))
        elif hypot(*ahead) < 1.5 and self.keys:
            self.line = way
        # 到了门口却走不进去；或过了它一米半房号还没变：不是门，或贴着墙滑开了
        missed = self.line is not None and not look.next and self._ahead(self.goal.spot, self.line)[1] < -1.5
        if self.held >= STUCK:
            missed = self.line is not None or self.blocks > 15
            self.way, self.held, self.blocks = None, 0., self.blocks+1
            self._bump()
        if look.doors or missed or self.blind > LEG and not look.next:
            self.sight = way if self.goal.t else None    # 上次也没看到它，就不再往那边走
            if missed:
                self.vain.append(self.goal.spot)
                self.back, self.sight, self.blocks = (self.ran, 3.), way, 0
            self.goal = self.line = None
            if look.doors or missed:
                return self._search(look)
            return self._send(TURN, '停下再认一次门标', wrap(way-15-self.final))      # 让门洞落在人物右边，不被挡住
        door = wrap(way-self.final)
        if self.line is not None:
            return self._head(look, door, door, hypot(*ahead), '走向门洞')
        return self._pass(look, self.goal.spot, door, hypot(*ahead))

    def _hidden(self, look):
        """门标该看得到却没看到。被自己的头或左上角的字盖住的不算，离得太近、门标在画面顶上的也不算。"""
        x, y = self._expect(self.final).x, self._expect(self.final).y
        return (self.goal.t < look.t and look.t >= self.quiet and 150 < x < 1770 and y > 40
                and hypot(*self._ahead(self.goal.spot, self.final)) > self.above
                and not (540 < x < 760 and y > 290) and not (x < 330 and 90 < y < 350))

    # ---- 走 ----
    def _bump(self):
        """记下挡路的地方：在现在跑的方向前面半米。"""
        way = rotate(0, 1, self.yaw+RUNS[self.keys])
        x, z = self.at[0]+.5*way[0], self.at[1]+.5*way[1]
        if self.bumps:                           # 挨着上次挡住的地方：可能是一道墙，当它还要延伸这么远
            u, v, _ = self.bumps[-1]
            if .5 < hypot(x-u, z-v) < 4:
                self.bumps.append((2*x-u, 2*z-v, way))
        self.bumps.append((x, z, way))

    def _around_door(self):
        """贴墙跑会撞在门扇外侧。退开后门标偏到来路哪边，就从哪边绕，再转回来进门。"""
        if self.angle:                           # 另一边也要绕够一整扇门
            self.angle = -70 if self.angle > 0 else 70
        elif self.wrong is not None:             # 重新找到门时来路可能变了，选离上次方向更远的一边
            self.angle = max((-70, 70), key=lambda angle: abs(wrap(self.failed+angle-self.wrong)))
        else:
            side, _ = self._ahead(self.goal.spot, self.failed)
            if abs(side) > .3:
                self.angle = -55 if side > 0 else 55
            else:
                # 门标没偏多少。看同一排门在哪边，只有一扇时往来路那边让。
                side = wrap(bearing(self.ran)-self.failed)
                for other in self.doors:
                    if other is not self.goal:
                        x, z = self.goal.spot
                        right, ahead = rotate(other.spot[0]-x, other.spot[1]-z, -self.failed)
                        side = right*ahead
                        break
                self.angle = -70 if side > 0 else 70
        self.front, self.way = self.failed+self.angle, None   # 换了方向，旧的拐点也要丢掉

    def _go(self, look):
        right, ahead = self._ahead(self.goal.spot, self.final, LEAD)
        far, door, blocked = hypot(right, ahead), bearing((right, ahead)), self.held >= STUCK
        if blocked:
            self.way, self.held, self.blocks = None, 0., self.blocks+1
            if self.blocks > 15:
                return self._end(stop(f'绕了 {self.blocks} 次仍被挡住，离门还有 {far:.0f} 米，已停下'))
        if self.back:
            (x, z), size = self.back
            if not blocked and hypot(self.ran[0]-x, self.ran[1]-z) < size and not self.goal.t == look.t:     # 看到门标就够远了
                return self._send('s', '没看到门标，退几步再看' if self.retreat else '没走进门，退开重新对准')
            if self.astray > 1 and not look.full:
                self.back = self.ran, 0.         # 退完了，等看过整张画面再选方向
                return self._send(LOOK, '没看到门标，停下重新认')
            self.back = None
            if self.retreat:
                self.retreat = False
            else:
                self._around_door()
        elif self.keys and (blocked and far < 2.6 and abs(wrap(door-RUNS[self.keys])) < 35
                            or self.line is not None and (blocked or ahead < -2 and not look.next)):
            self.misses += 1
            if self.misses > 5:
                return self._end(stop('在门口试了几次都没走进去，已停下'))
            way = self.final+door if self.line is None else self.line
            if not self.angle:
                self.failed = way
            self.front = self.line = None
            dx, dz = rotate(0, 1, way)           # 推算的位置常常已经过了门，其实还在门前一米左右
            self.at, self.astray = (self.goal.spot[0]-dx, self.goal.spot[1]-dz), 1.5
            self.back = self.ran, 3.
            return self._send('s', '没走进门，退开重新对准')
        elif blocked:
            if self.front is not None:
                self._around_door()
            else:
                self._bump()
        turned = abs(self.turned-self.goal.turned)
        if self._hidden(look) and not self.held and (look.full or self.sent.action == TURN or self.blind > (1.5 if turned > 8 else 5)):
            if not look.full:
                return self._send(LOOK, '没看到门标，停下重新认')
            self.blind, self.lost = 0., self.lost+1
            if far < 6 and self.lost == 1 and hypot(*self.ran) > 2.5:       # 可能其实已经到了门口：退几步，门标就回到画面里
                self.back, self.retreat = (self.ran, 2.5), True
                return self._send('s', '没看到门标，退几步再看')
            if turned > 20 or self.lost > 1:     # 记住的位置不可靠，重新找
                self.doors.remove(self.goal)
                self.goal = self.line = self.front = None
                self.angle, self.align = 0., False
                # 靠墙时转正会被自己挡住。让门标露在右边，免得每次都从同一角度重找。
                if look.here and not look.next and not self.doors and self.ran == (0., 0.):
                    if turn := next(self.peeks, None):
                        return self._send(TURN, '停下再认一次门标', turn)
                return self._search(look)
        way = self.final+door                    # 门在平面上的哪个方向
        if self.front is not None and (self.align or abs(wrap(way-self.front)) < 15):
            if not self.align and self.blind > 1.5:    # 横移这一段一直没见到门标，可能顶着墙空跑
                self._around_door()
                return self._send(LOOK, '没看到门标，停下重新认')
            if self.sent.step:                   # 两次转视角不能挨得太近
                self.align = True
                return self._send(LOOK, '绕到门前，重新对准')
            turn = wrap(self.front-self.final)
            self.front, self.align = None, False
            return self._send(TURN, '绕到门前，重新对准', turn)
        if far < 1.5 and self.line is None and self.keys and self.front is None:
            self.line = way
        elif ahead > 2.5:
            self.line = None
        if self.line is not None:
            aim = wrap(self.line-self.final)     # 跑过头时门在身后，不回头看
            return self._head(look, aim, aim, far, '穿门')
        spot = self.goal.spot
        if self.front is not None:               # 先到门的正前方
            self.wrong = self.front              # 确实往这边绕才记，换边后还在等画面时不算
            dx, dz = rotate(0, 2.8, self.front)   # 留够横移一扇门再加身位的距离
            spot = spot[0]-dx, spot[1]-dz
        return self._pass(look, spot, door, far)

    def _pass(self, look, spot, door, far):
        """跑向 spot，绕开挡过路的地方；门在偏右 door 度、far 米。"""
        if self.bumps and (far > 2.6 or spot != self.goal.spot):
            if self.way is None or hypot(*self._ahead(self.way, 0, LEAD)) < .8:
                self.way = detour(self.at, spot, self.bumps)
            spot = self.way
        aim = bearing(self._ahead(spot, self.final, LEAD))
        side = wrap(aim-door)
        return self._head(look, aim, door, far, f'走向{GATE if self.goal.kind == GATE else self.name}' if spot == self.goal.spot or abs(side) < 10
                          else '前面挡住了，往右绕' if side > 0 else '前面挡住了，往左绕')

    def _head(self, look, aim, door, far, reason):
        """往偏右 aim 度跑：挑一个方向，再转一点镜头让它正好对着，同时门（偏右 door 度）还留在画面里。"""
        def cost(keys):
            turn = wrap(aim-RUNS[keys])
            away = 3*max(0, abs(wrap(door-turn)-2)-33) if far > 1.5 else 0
            keep = (10 if look.t-self.since > .5 else 40)*(keys == self.keys)      # 刚换过键又换，人就一直跑不起来
            return (away+(.4 if far > 3 else 1)*abs(turn)+abs(RUNS[keys])/11-keep, abs(turn))
        keys = min(RUNS, key=cost)
        turn = wrap(aim-RUNS[keys])
        if abs(turn) > (90 if self.keys else 45):
            return self._send(TURN, f'转向{self.name}', turn)
        return self._send(keys, reason, turn if look.t >= self.quiet and abs(turn) > 1.5 else 0.)


class ThingWalker(DoorWalker):
    """走到房间里的一样东西旁边，一看到 F 提示就停，由调用方马上按。

    提示只在约 1.4 米以内、脸朝着它时才有，而东西多半能穿过去，跑着看到时常常已经来不及按。
    所以快到时每次只点一下键（约走一米），停稳了再看：脸朝着它还没有提示就是还远，再点一下；
    不然先退到一米半以外，再朝它点。"""
    above, slides = 0., False                    # 看不到标记时宁可当作还没走到，再点一下
    unseen = stop('换了几个地方环视，都没看到要找的标记，已停下')
    left, unsure = stop('画面换了，没有走到要去的东西旁边，已停下'), None
    drift, learns = .4, False

    def __init__(self, kind, seconds=25.):
        super().__init__()
        self.name, self.y = kind, 300.           # 要去的东西；上次看到的标记有多高
        self.seconds = seconds
        self.moves = 0 if seconds > 20 else len(MOVES)       # 时间短的只原地看一圈，不换地方再找
        self.waits, self.backs = 0, 0            # 停下以后看过几张；连着退了几下
        self.faced = False                       # 上一下是不是朝着它走的
        self.close = True

    def _ground(self, door):
        """6 米以外按字的大小只看得出大概。远的不能当成近的：以为快到了就会转头去对，把它转出画面。"""
        depth = sized(door) or min(25., 60/max(1., door.size/(hypot(FOCAL, door.x-960)/FOCAL)-11.5))
        self.y = door.y
        return (door.x-960)/FOCAL*depth+SHOULDER, depth-BOOM

    def _notice(self, look):
        """离得近时挪一点方向就差很多，对不上记住的位置；这种标记只有一个，看到在哪就算在哪。"""
        if self.goal is None or hypot(*self._ahead(self.goal.spot, self.final)) > NEAR:
            return super()._notice(look)
        for d in look.doors[:1]:
            self.goal.spot, self.goal.t, self.goal.turned = self._spot(*self._ground(d)), look.t, self.turned
            self.blind, self.astray, self.lost = 0., 0., 0

    def _settle(self, door, now):
        door.spot = now

    def _level(self, door, swings):
        """这种标记不用来看镜头高低。"""

    def _expect(self, yaw):
        right, ahead = self._ahead(self.goal.spot, yaw)
        return Door(self.name, 960+FOCAL*(right-SHOULDER)/max(.5, ahead+BOOM), self.y if ahead > .3 else -1)

    def _rank(self, door):
        return 0, abs(bearing(self._ahead(door.spot, self.final)))

    def _move(self, look):
        intent = super()._move(look)
        self.moves %= len(MOVES)                 # 名字可能过一二十秒才显出来：时限没到就一直换地方找
        return intent

    @property
    def door(self):
        door = super().door                      # 这种标记只有一个，总在画面里找
        return Door(door.kind, max(200, min(1700, door.x)), max(60, door.y)) if self.goal and door else door

    def _next(self, look, walking):
        if look.prompt:
            return self._end(Intent(ARRIVED, '出现 F 提示'))
        if look.t-self.start > self.seconds:
            return self._end(stop(f'走了 {self.seconds:.0f} 秒还没有出现 F 提示，已停下'))
        if self.goal is None and self.ran == (0., 0.) and not look.doors and self.waits < 2:
            self.waits += 1                      # 提示可能马上就出来；还没有，多半是离得太近，标记在头顶上
            return self._send(*((LOOK, '停稳了看有没有 F 提示') if self.waits == 1 else ('s', '没看到标记，先退一步')))
        return super()._next(look, walking)

    def _go(self, look):
        right, ahead = self._ahead(self.goal.spot, self.final)
        far, side = hypot(right, ahead), bearing((right, ahead))
        if self.held >= STUCK:
            self.way, self.held = None, 0.
            self._bump()
        near = self.close = far < NEAR
        if look.full and near and self.goal.t < look.t or self._hidden(look) and (look.full or self.sent.action == TURN or self.blind > 2.5):
            if not look.full:
                return self._send(LOOK, '没看到标记，停下重新认')
            self.lost += 1
            if self.lost > 1+near:               # 以为到了旁边，停着看了几次都没有它：走过头了，重新找
                self.doors.remove(self.goal)
                self.goal = None
                return self._search(look)
        if near:
            return self._near(look, ahead, side)
        self.waits = self.backs = 0
        spot = self.goal.spot
        if self.bumps:
            if self.way is None or hypot(*self._ahead(self.way, 0, LEAD)) < .8:
                self.way = detour(self.at, spot, self.bumps)
            spot = self.way
        return self._head(look, bearing(self._ahead(spot, self.final, LEAD)), side, far,
                          f'走向{self.name}' if spot == self.goal.spot else f'绕着走向{self.name}')

    def _near(self, look, ahead, side):
        if self.keys:
            speed = hypot(*self.v)               # 现在松键还会往前多少米：只点一下也有一米多
            slip = max(speed*(.1+speed/2/SLOW), 1.2-speed**2/2/GAIN)
            if self.keys != 'w' or ahead-slip < .9:
                return self._send(LOOK, '停下看有没有 F 提示')
            return self._send('w', f'走向{self.name}')
        self.waits += 1
        if self.waits < (4 if self.ran == (0., 0.) and .2 < ahead < 1.6 else 2):       # 刚按过 F 时提示会藏一会儿
            return self._send(LOOK, '停稳了看有没有 F 提示')
        if ahead < (.4 if self.faced else 1.5) and self.backs < 2:
            self.waits, self.backs, self.faced = 0, self.backs+1, False
            return self._send('s', '没有 F 提示，退一步')
        if ahead < 1.5 and self.backs == 2 and look.doors:       # 退了也没变远：背后是墙，镜头被顶到了身上，它离镜头多远就离人多远
            right, ahead = self._ground(look.doors[0])
            self.goal.spot = self._spot(right-SHOULDER, ahead+BOOM)
            side = bearing(self._ahead(self.goal.spot, self.final))
        if abs(side) > 10:
            return self._send(TURN, f'转向{self.name}', side)
        self.waits, self.backs, self.faced = 0, 0, True
        return self._send('w', f'走向{self.name}')


class ChestSearch(ThingWalker):
    """接手已打完的房间。看过宝箱标记就照常找到底，没走到不能当作没有。"""
    def __init__(self):
        super().__init__('住宿激励', 60.)
        self.found = False
        self.scans = 0

    def _next(self, look, walking):
        self.found |= bool(look.doors or look.prompt)
        if not self.scan:
            self.clear_view = look.here
        elif look.still or not look.here:
            self.clear_view = False
        return super()._next(look, walking)

    def _move(self, look):
        # 每处看正前方和 SCAN 的六个方向。前、后、右、左各走约 3.5 米，回来时再看一遍。
        # 被挡住临时换方向时没认整张，不算看完一圈。
        if look.full and self.clear_view and turn_rate.TURN.known and not self.found:
            self.scans += 1
            if self.scans == 5:
                return self._end(self.unseen)
        return super()._move(look)


def walk_through(native, see, guard, walker=None, note=None, wait=time.sleep):
    """照 DoorWalker 的决定走到门、穿过去，返回 PASSED、STOP 或 GONE。GONE 时由调用处看画面：
    还是原来的房号，就用同一个 see 和 walker 再调用一次，接着走；是别的画面，就是走过去了。

    see(door) 取一张新画面并认成 Look；取不到时可抛异常，按键由 native.run 退出时松开。
    guard 与其他任务相同，用户接管、失焦或 F10 时抛异常。note(text) 在换做法时收到一句进度。"""
    return _walk(native, see, guard, walker or DoorWalker(), note, wait)


def walk_to(native, see, guard, kind, walker=None, note=None, wait=time.sleep, seconds=25.):
    """走到 kind 旁边，返回 ARRIVED 或 STOP。see 只看 kind，prompt 也只在提示属于 kind 时为真。

    有一张画面带提示就返回，那时人可能还在滑行：要马上按 F；没按上就在原地再调用一次。
    seconds 秒内没走到就停；给得不到 20 秒时，原地看一圈没看到也停。"""
    return _walk(native, see, guard, walker or ThingWalker(kind, seconds), note, wait)


def _walk(native, see, guard, walker, note, wait):
    rate = turn_rate.TURN
    ready = rate.known           # 比例量过，后来也没发现变了
    checked = moving = False     # checked：比例核对过，后来也没跟丢；moving：刚松开方向键，人还在滑
    said = None

    def measure(steady=True):
        last = None

        def picture():
            nonlocal last
            last = walker.last.fresh()
            return last

        if not turn_rate.measure(native, picture, guard, wait, steady=steady) and note:
            note('没量出转角，沿用原来的比例')
        return last

    def send(left):
        while left:
            part = max(-20000, min(20000, left))
            native.view_turn(part, guard)
            left -= part
            if left:
                wait(.07)

    def check(before, units):
        """转 units，返回 (新画面, 实际转了多少度)；量不出转了多少度时为 None。"""
        nonlocal ready
        send(units)
        wait(SETTLE)
        after = walker.last.fresh()
        if after is None:
            return None, None
        expected = units*rate.value
        angle = turn_rate.turned(before, after)
        # 差得多，多半是玩家刚碰过鼠标。先按这一下实际转的记账；不是量定过的比例，下一步再恢复、重新量。
        if angle is None:                         # 多半是转得太多，两张画面里没有同样的东西
            rate.known = False
            after = measure(steady=False)
            ready = rate.known = rate.known and rate.usual
        elif abs(angle-expected) > max(1.5, .2*abs(expected)):
            ready = rate.known = rate.learn(units, angle) and rate.usual
        return after, angle

    def turn(before, units):
        nonlocal checked
        degrees = units*rate.value
        done = angle = 0.
        if not checked and abs(degrees) > 30:
            # 先转一小段。比例变了时，剩下的按新比例算。
            first = rate.units(20 if units > 0 else -20)
            before, angle = check(before, first)
            checked = True
            done = first*rate.value if angle is None else angle
            units = rate.units(degrees-done) if before is not None else 0
        proven = angle is not None
        if units and abs(units*rate.value) <= 30:
            _, angle = check(before, units)
            checked = True
            proven = proven and angle is not None
            done += units*rate.value if angle is None else angle
        elif units:
            send(units)
            wait(SETTLE)
            proven = False
            done += units*rate.value
        walker._send(TURN, intent.reason, done)
        walker.proven = proven

    intent = walker.decide(see(walker.door))
    while intent.action not in (PASSED, ARRIVED, STOP, GONE):
        guard()
        if note and walker.report:
            note(walker.report)
            walker.report = ''
        if note and intent.reason != said:
            said = intent.reason
            note(said)
        look = walker.last
        before = look.picture
        visible = look.here and look.fresh is not None
        if walker.strange and visible:
            walker.strange = ready = rate.known = checked = False
        if not ready and visible:
            ready = True
            degrees = intent.step*rate.value
            before = measure()
            if before is None:                    # 测量中途房号消失，先重新认画面
                intent = walker._send(LOOK, '没看到标记，停下重新认')
            else:
                intent = walker._send(intent.action, intent.reason, degrees)
        # 还没核对过，或者要转得多，先站着转好、核对过再跑：转错了会一下跑偏，门标也看不到了。
        if visible and intent.action in RUNS:
            degrees = intent.step*rate.value
            if abs(degrees) > UNSURE or not (checked or walker.close) and (degrees or not moving):
                intent = walker._send(TURN, intent.reason, degrees or FIRST)
        if intent.action == TURN and intent.step and visible:
            if moving:
                wait(SETTLE)                      # 停稳了再比，走着的时候远近的东西挪得不一样多
                before = look.fresh()
            if before is None:                    # 松键后房号没了，可能已经切了页面：不转，先重新认画面
                intent = walker._send(LOOK, '没看到标记，停下重新认')
            else:
                turn(before, intent.step)
        else:
            send(intent.step)
            if intent.action in (TURN, LOOK):
                wait(.1 if walker.missing and intent.action == LOOK else SETTLE)
        if intent.action == LOOK and moving and not walker.close:       # 跑着跑着跟丢了
            checked = False
        moving = intent.action in RUNS
        following = None
        if intent.action in RUNS:
            previous = intent.step

            def release():
                nonlocal following, previous
                following = walker.decide(see(walker.door), walking=True)
                if walker.strange and walker.last.fresh:
                    following = walker._send(LOOK, '转得和预计的不一样，停下重新量')
                if following.action != intent.action:
                    return True
                if following.step:
                    # 直跑中刚微调过，却要往回转好几倍。先松键，站着核对这次转角。
                    angle = following.step*rate.value
                    if (intent.action == 'w' and previous*following.step < 0 and walker.last.fresh
                            and abs(angle) > max(4, 2*abs(previous)*rate.value)):
                        following = walker._send(TURN, following.reason, angle)
                        return True
                    previous = following.step
                    native.view_turn(following.step, guard)
                return False
            native.run(tuple(intent.action), intent.seconds, guard, release)
        intent = following if following is not None and following.action != intent.action else walker.decide(see(walker.door))
    return intent
