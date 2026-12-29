"""自动刷狼人：照「侦破高危人员」的地图一个巡逻点接一个走，小地图外圈变红就追到跟前，按住右键把附近的人一个个对过去，
冒出红色线索的就揭发、打完，再按设置领奖励，然后去下一个巡逻点。

街上藏着的有狼人、蜡尸、女妖三种，都装成路人在巡逻点附近走动，不一定在。传送落脚处对得上就照走过的路走。
12-25 在国服实机跑过：4K 全屏和 2K 窗口里揭发并打完八个，4K 下领奖两次；1080p 窗口和夜里还没有跑过。"""
from dataclasses import dataclass
from math import dist, inf
from src.daily_flow.reconnect import monotonic, release_on_reconnect

from src.daily_flow import reward_budget, turn_rate
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.key_runtime import hold_keys
from src.daily_flow.modules import bounty_ui as ui, combat, fight_icon, people, street_map, street_ui
from src.daily_flow.modules.bounty import AGAIN, FIGHT, FIGHT_LOST, BountyRun
from src.daily_flow.modules.marker_vision import PATROL, Stillness, find_marker
from src.daily_flow.modules.marker_walk import ARRIVED, LAND, SLANT, Eyes, Limits, Sight, Walker, walk_to, wrap
from src.daily_flow.modules.reward_types import HOME, MENU
from src.daily_flow.modules.street_aim import SHOWN, Aim
from src.daily_flow.modules.street_ground import Ground
from src.daily_flow.modules.street_routes import Route
from src.daily_flow.modules.street_ui import SPOTS
from src.daily_flow.modules.street_vision import (BESIDE, FAR, GOLD, LOCK, NEAR, PLAIN, RED, Ring, can_expose, read_ring,
                                                  targeted, watching)
from src.daily_flow.modules.street_way import DRIFT, WATCH, Way
from src.resolution import scale_point

LIMIT, CLAIMS, WHERE = '抓几个就停', '领取次数', '去哪些巡逻点'
DEFAULTS = {LIMIT: 3, CLAIMS: 0, WHERE: []}
DESCRIPTIONS = {LIMIT: '抓到这么多个就停。0 表示不限，巡逻点走过一遍才停。',
                CLAIMS: '0 只抓不领。一次花 10 或 20 点空闲行程，领够次数也停。',
                WHERE: '「侦破高危人员」地图上的点。一个都不选就是 16 个都去。'}
PROGRESS, WALKED, DONE, CLAIMED = '抓捕进度', '走过', '抓到', '领奖'
HERE = '身边的可疑人物'      # 还没打开地图就在身边的

CHEAPEST, DEAREST = 10, 20  # 领一次最少、最多花多少空闲行程；每 1 点换 1000 古董币
WORTH = 1000
SAME = 12                   # 两次认出的「领取」相差不到这么多像素，算同一个按钮（12-25 两次实领，光标移上去前后最多差 2）
AT, GONE = 5, 25            # 离巡逻点这么多米算到了；标记走到约 15 米内会消失，最后读到的在 GONE 以内也算
LINGER, LAP = 15., 60.      # 在一个巡逻点附近找多少秒：以前到了以后才看到的人，九个里七个在头 14 秒；有现成的一圈就走完它，最多多少秒
PACES = 15, 60              # 找的时候每趟最少、最多往外走多少米，也看活动范围
BROAD, ROUND = 75, 25.      # 绕着巡逻点走时让它在侧面多少度；绕不开一排房子时贴着走多少秒
SPEED, LEG = 4.2, 6.        # 走路每秒多少米（12-25 实机量过）；按一次 W 最多几秒
NEARER = 100., 140.         # 这么多秒没有离巡逻点再近 10 米，就算走不到，去下一个：自己找路时、照标记走时；太短会来不及绕过一排房子
STRAIGHT, SHARP, LOST, CLOSE = 4, 45, 3., 20.   # 差不到这么多度就不转；超过这么多度，松开 W 站着转；小地图这么多秒对不上，改照标记走；离得够近而这么多秒没有更近，就算走不进去
STUCK, ASIDE = 1., 80       # 按着 W 而画面不动，这么多秒算被挡住；被挡住、走回来以后都转这么多度，换个方向
ABOUT = {FAR: 14, NEAR: 5, BESIDE: 2}       # 尖角只分远近两档，走路时各按这么多米算
KEEP, CHASE = 3., 45.       # 外圈暂时看不出方向（漏读一张，或人走出了范围），还照原来的方向走这么多秒；最多追多少秒
DOUBT = 1.                  # 小尖角一伸一缩，压在红叶上更难认，没认出来就像是人在身边。刚才还不在七米以内的，连着看这么多秒都没有尖角才信
TRIES = 3                   # 一次没对上人，最多重新靠近、观察几次
CLOSER = 1.2                # 人在走，不一定追得到身边：离得近了再追这么多秒，也停下来看
PACE = .45                  # 隔这么多秒才转下一下：一下约 .35 秒才转完。12-25 实机隔 .1 秒连着转，叠起来又被放大（见 turn_rate），5 度转成 60 度
HORSE = 3.                  # 开走和跳过以后这么多秒内，留意有没有骑上马
LOOK, RISE, BLIND = 12., .1, 1.     # 一次最多看多少秒，超过就走近再看；准星出现后多少秒镜头才停稳；准星和徽记最多多少秒认不出来
SWAY = .15                  # 松开右键转向下一个人，多少秒以后再按
ZOOM = .3                   # 松开右键以后，镜头多少秒才退回去；没退完就比两张画面，转角会算错
TEAR, PART = 35, .5         # 按着右键一下转开这么多度，对上的人就松开了（12-26 实机转 40 度，七次都行）；最多要等多少秒
LOCKED = 6.                 # 对上后最多等多少秒「揭发」：伪装者约 4 秒就出现
STRIKE, CLOSED = .3, 2.     # 「揭发」一出现就按，还在就隔这么多秒再按：晚半秒他可能又走开了；最多按多少秒
FADE = .3                   # 刚出现时一闪一闪的，这么多秒都没有才算点成了
CHANGE, REVEAL = 3., 15     # 揭发后这么多秒内换成战斗形态，还看得到大世界的小地图；最多等多少秒开打


@dataclass(frozen=True)
class Plan:
    limit: int
    claims: int
    spots: tuple[street_ui.Spot, ...]


def settings(config):
    """整理设置。负数按 0 算；一个巡逻点都没选就是全部。"""
    limit, claims = (max(0, value) if type(value := config.get(key)) is int else DEFAULTS[key] for key in (LIMIT, CLAIMS))
    chosen = config.get(WHERE) or ()
    return Plan(limit, claims, tuple(spot for spot in SPOTS if str(spot) in chosen) or SPOTS)


class Ambushed(Exception):
    """走着走着，有别的敌人扑上来开打了。"""


class Still:
    """绕圈、找人和追尖角没有连续米数。和上次走开的地方比，慢走的小步也要累加。"""

    def __init__(self):
        self.ground, self.picture = Ground(), Stillness()
        self.anchor, self.seen, self.still = None, -inf, False

    def __call__(self, frame):
        now = monotonic()
        at, quiet = self.ground(frame, now), self.picture(frame)
        if at is None:
            return quiet or self.still and now-self.seen <= WATCH
        self.seen = now
        self.still = self.anchor is not None and dist(self.anchor, at[:2]) <= DRIFT
        if not self.still:
            self.anchor = at[:2]
        return self.still


class HuntRun(BountyRun):
    """一轮抓捕。等画面、点击、传送和退回大世界都沿用自动悬赏的做法。"""
    NAME, KEY = '自动刷狼人', 'street'

    def __init__(self, *args, person):
        super().__init__(*args)
        if self.plan.claims:
            self.journal = self.journal.for_module(self.KEY)
            self.journal.assert_clear()
        self.person = person        # 玩家自己的键盘和鼠标，持续操作就停
        self.walked = self.seen = 0         # 走到几个巡逻点，看到几个可疑的人
        self.skipped = []                   # 哪些巡逻点没去成，为什么
        self.claimed, self.poor = [], False
        self.short = ''                     # 共享额度或预留不够再领一次的原因
        self.met, self.wary = 0, False      # 在这个巡逻点追过几次；正在走路找人，有敌人扑上来要停下
        self.near, self.bare = False, None  # 上次看到尖角时人在不在七米以内；从那以后，什么时候起一直没有尖角
        self.sure = None                    # 转角核对过没有：None 还没有，False 是两张画面比不出来，照原来的比例转
        self.aim = Aim()                    # 按住右键以后准星怎么走
        self.panel = None                   # 能揭发时的画面，右侧写着他是哪一种
        self.departure = self.patrol = None     # 刚传送去哪个点；找人时接着走的路线和地面

    def frame(self):
        frame = super().frame()
        if self.wary and fight_icon.visible(frame):
            raise Ambushed
        return frame

    def guard(self):
        super().guard()
        if self.person.acting():
            raise RuntimeError('检测到手动操作键盘或鼠标')

    def say(self, text):
        self.task.info_set(PROGRESS, text)

    def count(self, walked=0, seen=0):
        self.walked, self.seen = self.walked+walked, self.seen+seen
        self.task.info_set(WALKED, f'{self.walked} 个巡逻点，看到 {self.seen} 个可疑的人')

    # ---- 地图 ----
    def place(self, frame):
        """现在在哪：大世界、主菜单、城中动向、万能事务或高危人员地图，其他画面为 None。"""
        page = self.task.main_page(frame, 'detective')
        return page or street_ui.page(frame, self.task)

    def where(self):
        return self.wait(self.place, 15, '没有认出大世界、主菜单或高危人员地图，请回到大世界再启动')

    def home(self):
        """一页页退回大世界。"""
        while (here := self.where()) != HOME:
            self.act(lambda: self.native.send_reward_esc(self.guard), lambda frame: self.place(frame) == here,
                     lambda frame: self.place(frame) not in (None, here), '没有退回大世界')

    def already_near(self, asked, cancel, confirm):
        """人已经比最近的思维图钉离得近：不传送，盯住这个目标，从这里走过去。"""
        self.departure = None
        self.act(lambda: self.click('cancel', cancel), asked, lambda frame: street_ui.spot(frame, self.task), '点了「取消」没有反应')
        state = lambda frame: {True: 'on', False: 'off'}.get(street_ui.tracked(frame, self.task))
        if self.wait(state, 3, '高危人员地图上没有「追踪」') == 'off':
            self.act(lambda: self.click('track', street_ui.TRACK), lambda frame: state(frame) == 'off',
                     lambda frame: state(frame) == 'on', '点了「追踪」没有反应')
        self.home()

    def onward(self, here):
        """从大世界往高危人员地图走一页。"""
        if here == street_ui.CITY and self.plan.claims:
            balance = self.wait(lambda frame: street_ui.balance(frame, self.task), 0)
            self.poor = balance is not None and balance.amount < DEAREST
            if reward_budget.shared_resource(self.task, 'idle_trip') is not None:
                self.short = self.exhausted(balance.amount if balance else None)
        point = None if here == HOME else self.wait(lambda frame: street_ui.onward(frame, self.task, here), 6,
                                                    '菜单里没找到「侦破高危人员」')
        self.act((lambda: self.click('next', point)) if point else lambda: self.native.send_reward_esc(self.guard),
                 lambda frame: self.place(frame) == here, lambda frame: self.place(frame) not in (None, here),
                 '没有打开高危人员地图')

    def open_map(self):
        """打开高危人员地图，返回地图右侧说明里的巡逻点。"""
        while (here := self.where()) != street_ui.MAP:
            self.onward(here)
        return self.wait(lambda frame: street_ui.spot(frame, self.task), 5, '高危人员地图上没有选中的巡逻点')

    def drag(self, right, down):
        """把地图上往右、往下这么多像素的地方拖到正中。"""
        self.native.point = None
        self.guard()
        x, y = street_ui.GRIP
        start, end = (scale_point((x+k*right//2, y+k*down//2), self.native.size) for k in (1, -1))
        self.native.swipe(*start, *end, 600, .3)
        self.task.sleep(.3)

    def ready(self, shown):
        """拖动、点图标之前再看一眼：认得出是地图、说明还是 shown 才行。说明收起来后不到 0.2 秒就认得出，最多等 2 秒。"""
        return self.wait(lambda frame: street_ui.ready(frame, self.task, shown), 2)

    def select(self, here, spot):
        """在地图上点开 spot 的说明。正中是 here，别的巡逻点在哪算得出来，太远时把它往正中拖。
        点不开、认不出地图、拖的时候窗口失焦（不知道拖到了哪里）返回 False。"""
        chosen = lambda frame: street_ui.spot(frame, self.task) == spot
        if here == spot:
            return True
        (x, y), (right, down), shown = street_ui.CENTRE, street_ui.offset(here, spot), here
        while not street_ui.clear(x+right, y+down, shown):
            step = [max(-most, min(most, far)) for most, far in zip(street_ui.DRAG, (right, down))]
            if not self.ready(shown) or not self.send(lambda: self.drag(*step)):
                return False
            right, down, shown = right-step[0], down-step[1], None      # 一拖，右侧的说明就自己关了
        for _ in range(2):
            if not self.ready(shown):
                return False
            if self.send(lambda: self.click('spot', (x+right, y+down))) and self.wait(chosen, 2.5):
                return True
        return False

    def travel(self, here, spot):
        if not self.select(here, spot):
            return False
        self.departure = spot
        self.depart(*self.wait(self.offered, 5, '地图上没有「快速移动」或「前往」'))
        return True

    # ---- 找人 ----
    def ring(self, frame):
        """小地图外圈现在的样子。刚才还在远处，忽然没有了尖角，先当作没看清他在哪：人不会一下子就到身边。"""
        ring, now = read_ring(frame), monotonic()
        if ring and ring.reach != BESIDE:
            self.near, self.bare = ring.reach == NEAR, None
        elif ring:
            self.bare = self.bare or now
        return Ring(RED) if ring == Ring(RED, BESIDE) and not self.near and now-self.bare < DOUBT else ring

    def alarmed(self, frame):
        ring = self.ring(frame)
        return ring is not None and ring.color == RED

    def marked(self, frame):
        return find_marker(frame, kind=PATROL) is not None

    def check_turn(self):
        """站着核对一次转角。核对过就不再做，直到下一次去巡逻点，或转完发现对不上。"""
        if self.sure is None:
            self.sure = turn_rate.ready(self.native, self.picture, self.guard, self.task.sleep)

    def turn(self, degrees):
        """站着转视角，右正左负。转得多了两张画面比不出来，所以超过 25 度就先转 20 度，再照真的转了多少转完剩下的。"""
        if abs(degrees) > 25:
            degrees -= self.turn_once(20 if degrees > 0 else -20)
        self.turn_once(degrees)

    def turn_once(self, degrees):
        """转一下，返回真的转了多少度。和画面比一比，对不上就记下，下次转之前重新核对。"""
        if self.picture() is None and not self.wait(self.world, 1):
            return 0.               # 切了页面，不在大世界了，不转
        self.check_turn()
        rate = turn_rate.TURN
        units = rate.units(degrees)
        if not units:
            return 0.
        before = self.picture() if abs(degrees) <= 25 else None
        self.shift(units)
        self.task.sleep(turn_rate.SETTLE)
        after = None if before is None else self.picture()
        if after is None:
            return degrees
        actual = turn_rate.turned(before, after)
        # 刚才还比得出来，现在转过了 35 度：玩家动过鼠标，这一下放大了约 4.2 倍。量它是按什么比例转的。
        if actual is None and self.sure and abs(degrees) > 8:
            self.sure = turn_rate.measure(self.native, self.picture, self.guard, self.task.sleep, steady=False)
            actual = units*rate.value if self.sure else None
        if actual is None:
            return degrees
        if abs(actual-degrees) > max(1.5, .2*abs(degrees)):
            rate.known = rate.learn(units, actual) and rate.usual       # 变成了量定过的另一种就直接用，不必重新核对
            self.sure = rate.known or None
        return actual

    def shift(self, left):
        """一次最多转约 120 度，分几次时隔开一点。"""
        while left:
            part = max(-20000, min(20000, left))
            self.native.view_turn(part, self.guard)
            left -= part
            if left:
                self.task.sleep(PACE)

    def approach(self, reach, until=None):
        """照标记往巡逻点走，路上外圈变红也算走到；reach 是伪装者在它周围多少米以内活动。返回离它还有几米：走到跟前是 0；
        它在房子中间走不进去也停，是这时的距离。一直没有走近算走不到，为 None。

        找人时传入截止时间 until，沿原路接着走。红圈返回 True，到时返回 False，定位丢了或走不通返回 None。"""
        searching = until is not None
        if searching:
            route, ground = self.patrol
            route.circle()
        else:
            spot, self.departure = self.departure, None
            self.sure = None        # 玩家随时可能动一下鼠标，每次出发都核对
            clear = 0

            def look(frame):
                nonlocal clear
                clear = clear+1 if self.walkable(frame) and read_ring(frame) is not None else 0
                return self.marked(frame)
            if not self.wait(look, 3):
                return 0 if clear > 1 else None     # 近处标记会消失。最后两帧小地图也看不清时，不能据此开始找人
            route = Route(str(spot) if spot else None, self.journal.path.with_name('street-routes.json'), self.say)
            ground = Ground()
        return self.walk_street(route, ground, reach, until)

    def get_off(self):
        """高处往下跳时多按一下空格会叫出马。骑着马没有「宣战」，路也不好认，下来再走。"""
        end = monotonic()+12
        while monotonic() < end:
            # 刚叫出来的一两秒里按了没反应，看见还骑着就再按
            frame = self.fresh()
            if self.walkable(frame) and street_ui.mounted(frame, self.task):
                self.native.activity_keys(('v',), .06, self.guard)
            if self.wait(lambda f: self.walkable(f) and not street_ui.mounted(f, self.task), 1.5):
                return
        raise RuntimeError('骑着马下不来，已停下')

    def walk_street(self, route, ground, reach=None, until=None, observe=None, *, way=None, timeout=NEARER[0]):
        """不给巡逻范围时只走传入的路线。到达返回 True，路点超时返回 False，定位丢失返回 None。"""
        searching, fixed = until is not None, reach is None
        self.check_turn()
        if way is None:
            way = Way(read_map=None if searching or fixed else street_map.read)
        note = ''
        last, best, now = None, inf, monotonic()
        end, placed, shown, result = now+NEARER[0], now, now, inf
        at = facing = sent = bend = None        # 自己在哪；上一张画面的朝向；上一次什么时候转的视角、转之前朝哪、转多少单位；松开 W 后要转多少单位

        began, walked = now, 0.             # 只累计按着 W 的时间，定位偶尔对不上时松键等，不把等待算进去
        riding, watch_horse = False, now+HORSE  # 开始时可能就骑着马，跳过以后也可能

        def look(walking=False, backing=False):
            """看一张新画面，往该走的方向转一点。该松开 W 了返回 True。"""
            nonlocal last, best, end, placed, shown, result, at, facing, sent, bend, note, marker, lost, close
            nonlocal riding, watch_horse
            frame, now = self.frame(), monotonic()
            lost = not self.walkable(frame)
            riding = not lost and now < watch_horse and street_ui.mounted(frame, self.task)
            if riding:
                way.landing = None
                return True
            if searching and not lost:
                # 找人时巡逻标记会消失，仍要看清外圈。
                ring = self.ring(frame)
                lost = ring is None
            if lost:
                way.landing = None             # 先松键。一张认不出不算数，外面再等两秒看看
                return True
            marker = None if fixed else find_marker(frame, self.task, kind=PATROL)
            at = ground(frame, now)
            if at:
                placed = now
                way.mark(at, *(marker.bearing, marker.metres) if marker else ())
                last = way.far
                if route:
                    route.locate(at, marker)
                if observe:
                    observe(frame)
            if last is not None and last <= best-10:
                best, end = last, now+NEARER[0]
            shown = now if marker else shown
            # 标记快到跟前会消失，路上冒出别的事件时也会换掉，照记着的地方接着走；小地图偶尔几张对不上，停下等一等
            close = last is not None and now-placed < LOST
            # 没读到过米数，只有小地图还能定位，才把标记消失当作走到了附近。
            if last is None:
                near = at is not None and now-shown >= LOST
            else:
                near = last <= AT or last <= GONE and marker is None and at is None
            if fixed:
                if route.index != best:
                    best, end = route.index, now+timeout
                if now-placed >= LOST:
                    result = None
                elif at and now >= end:
                    result = False
            elif searching:
                if ring.color == RED:
                    result = True
                elif now >= until:
                    result = False
                elif now-placed >= LOST:
                    result = None
            elif near or self.alarmed(frame) or last is not None and last <= reach and now >= end-NEARER[0]+CLOSE:
                result = round(last) if marker and last is not None and AT < last <= reach else 0
            elif now >= end or now-shown >= LOST and not close:
                result = 0 if marker is None and last is not None and last <= GONE else None
            if result is not inf or at is None or marker is None and not (fixed or searching or close):
                way.landing = None             # 丢了标记或定位就松键，恢复时不补跳
                return True
            stops, walls = len(way.stops), len(way.walls)
            # 巡逻点在小地图外圈时只有方向也能确认不在跟前。两种距离只要有一个近就不跳。
            allowed = (last is None or last > AT) and (not marker or marker.metres is None or marker.metres > AT)
            if backing:
                return not allowed
            if way.back:
                way.backed(at, route.path and not route.lost)
                if way.retry:
                    return False
            if walking:
                t = walked+now-start
                side = way.dodge
                if not side:
                    angle = way.jump(t, at, allowed, lambda: street_ui.can_climb(frame, self.task))
                    if angle is not None:
                        self.jump(frame, angle)
                        sent, watch_horse = None, monotonic()+HORSE
                        return False
                if way.dodge:
                    if not allowed:
                        way.rest()
                        return True
                    way.step(t, at, route.room)
                    return way.dodge != side or bool(way.back)
            if way.landing is not None:
                return False
            if marker is None and not searching and last is not None and last <= GONE and len(way.walls) > walls:
                result = 0                      # 剩下几步有东西挡着，这里就算到了
                return True
            heading = None
            if route and route.path:
                heading = route.turn(at, len(way.walls) > walls, fixed or searching or last is not None and last <= max(GONE, reach))
                if heading is not None:
                    way.slant = SLANT if marker and wrap(marker.bearing-heading) > 0 else -SLANT
                    heading = way.aside(at, heading)
            if (fixed or searching) and heading is None:
                result = True if fixed and not route.path and not route.lost else None
                return True
            if route and route.arrived:
                result = round(last) if marker else 0       # 去程走完了，接下来绕圈找人
                return True
            if len(way.stops) > stops and note != '这里过不去，换条路':
                note = '这里过不去，换条路'
                self.task.log_info(note)
            turning, facing = facing is not None and abs(wrap(at[2]-facing)) > 2, at[2]
            if not turning and (sent is None or now-sent[0] >= PACE):
                if heading is None:
                    heading = way.turn(now, at, frame, marker.bearing if marker else way.side(at))
                turn = self.checked(way.steer(at, heading, route.room), at, sent)
                if way.note and way.note != note:
                    self.task.log_info(way.note)
                note = way.note
                units = turn_rate.TURN.units(turn) if abs(turn) >= STRAIGHT else 0
                if abs(turn) > SHARP or abs(units) > 20000:
                    bend = units
                    return True
                if units:
                    self.native.view_turn(units, self.guard)
                sent = monotonic(), at[2], units        # 看完画面、想好往哪走也要零点几秒：从真的转的时候算起
            return False
        marker, lost, close = None, False, False
        look()
        while result is inf:
            if riding:
                self.task.log_info('骑上了马，先下来')
                self.get_off()
                way.rest()
                look()
                continue
            if lost:
                if not self.wait(lambda f: self.walkable(f) and (not searching or self.ring(f) is not None), 2):
                    if searching and self.wait(self.walkable, 0):
                        return None             # 只是外圈一直认不出，换个找法
                    raise RuntimeError('没有确认能自由走动的大世界画面，已停下')
                way.rest()
                look()
                continue
            if at is None or marker is None and not (fixed or searching or close):
                if monotonic()-placed >= LOST and marker is not None and not searching:
                    self.task.log_info('小地图对不上，照标记的方向走')
                    if route and route.path:
                        route.fail()
                    return self.approach_by_mark(reach, last)
                way.rest()
                look()
                continue
            if way.back:
                self.native.activity_keys(('s',), .3, self.guard, release_when=lambda: look(backing=True))
                if result is inf and not lost and at is not None:
                    look()
                continue
            if bend:
                if searching and until-monotonic() <= PACE+turn_rate.SETTLE:
                    return False
                way.rest()
                self.shift(bend)
                sent, bend = (monotonic(), at[2], bend), None
                self.task.sleep(turn_rate.SETTLE)
                if fixed:
                    facing = None
                    look()
                    continue
            facing, placed = None, monotonic()
            start = placed
            with release_on_reconnect():
                if way.dodge:
                    # 前台的 activity_keys 只在起步时按侧键，run 才会一直按住两键。
                    self.native.run(('w', 'd' if way.dodge > 0 else 'a'), LEG, self.guard, lambda: look(True))
                else:
                    self.native.activity_keys(('w',), LEG, self.guard, release_when=lambda: look(True))
            walked += monotonic()-start
            if self.gate.resumed:
                sent = facing = None
                way.rest()
                look()
        if fixed:
            return result
        if route and not searching:
            if result is None:
                if route.path:
                    route.fail()
            elif at and last is not None and last <= max(GONE, reach):
                route.remember(monotonic()-began, reach, [point for point, _ in way.pillars])
                if route.path and route.lap and not route.lost:
                    self.patrol = route, ground
        return result

    def walkable(self, frame):
        return self.world(frame) and not watching(frame)

    def checked(self, degrees, at, sent):
        """要转 degrees 度之前，先看上一次真的转了多少：和想的不一样就改比例；看不出来的，这次最多转 40 度。"""
        rate = turn_rate.TURN
        if sent and sent[2]:
            expected, actual = sent[2]*rate.value, wrap(at[2]-sent[1])
            if abs(wrap(actual-expected)) > max(8, .3*abs(expected)) and (abs(expected) > 40 or not rate.learn(sent[2], actual)):
                return max(-40, min(40, degrees))
        return degrees

    def approach_by_mark(self, reach, last=None):
        """认不出自己走到了哪里时的走法：照标记直着走，走不动就往旁边绕，两边轮着来。返回的和 approach 一样。"""
        best, end, side = inf, monotonic()+NEARER[1], 1

        def near(sight):
            nonlocal last, best, end
            last = last if sight.metres is None else sight.metres
            if last is not None and last <= best-10:
                best, end = last, monotonic()+NEARER[1]
            return (self.alarmed(sight.picture) or monotonic() >= end
                    or last is not None and (last <= AT or sight.bearing is None and last <= GONE))
        while monotonic() < end:
            if not self.wait(self.marked, 3):
                # 刚从小地图切过来就丢标，不能把远处的巡逻点算成已到。
                return 0 if last is not None and last <= GONE else None
            self.check_turn()
            # 对不上小地图时，画面里的动作也会变。按住 W 快 3 秒仍没近一米就试跳。
            way = walk_to(self.native, Eyes(self.frame, self.task, PATROL), self.guard, Walker(Limits(idle=2.7)), near,
                          jump=self.jump)
            if last is not None and AT < last <= reach and self.wait(self.marked, 0):
                return last
            if way.action == ARRIVED and monotonic() < end:
                return 0
            self.along(side, min(end, monotonic()+ROUND))       # 一整排房子挡着，几步绕不开：贴着墙走一大段再来
            side = -side
        return None

    def along(self, side, until):
        """让巡逻点一直在左手边（side 为 1）或右手边，绕着它走。外圈变红、到时间、走到它跟前或怎么也走不动就停。"""
        still, count, seen = Still(), 0, monotonic()

        def see():
            nonlocal count, seen
            frame, now, count = self.frame(), monotonic(), count+1
            marker = find_marker(frame, kind=PATROL)
            seen = now if marker else seen
            # 20 只用来控制步长。图标在小地图外圈时没有米数，进圈后用实际距离排除近点。
            close = marker is None or marker.metres is not None and marker.metres <= AT
            return Sight(now, count, (marker.bearing+side*BROAD+180) % 360-180 if marker else 0, 20, still(frame), rough=close,
                         arrived=now >= until or now-seen > 1 or self.alarmed(frame), picture=frame, by_motion=True)
        return walk_to(self.native, see, self.guard, Walker(Limits(total=300., idle=1e9)), jump=self.jump)

    def visit(self, spot):
        """去一个巡逻点找人，抓到一个就走。"""
        reached = self.warily(self.search, spot)
        if reached:
            self.count(walked=1)
        else:
            self.skipped.append(f'{spot}没走到' if reached is False else f'{spot}附近敌人太多')

    def warily(self, work, spot):
        """找人时有别的敌人扑上来，就先打完再接着找。一再被打断就算了，返回 None。"""
        self.met = 0
        for _ in range(TRIES):
            self.wary = True
            try:
                return work(spot)
            except Ambushed:
                self.wary = False       # 打的时候不再当成有人扑上来，一场没打完要接着打
                self.fight('扑上来的敌人', '有敌人扑上来，先打完')
            finally:
                self.wary = False
        return None

    def search(self, spot):
        """走到巡逻点，在附近找。路上或附近外圈红了就去抓，抓到为止。没走到返回 False。"""
        self.patrol = None
        while True:
            self.say(f'去{spot}')
            far = self.approach(spot.reach)
            if far is None:
                self.say(f'没走到{spot}')
                return False
            if self.met >= TRIES or not self.wait(self.alarmed, 0):
                break
            if self.chase(spot):
                return True
            if self.patrol:
                break
        self.say(f'在{spot}附近找')
        until = monotonic()+(LAP if self.patrol else LINGER)
        while monotonic() < until and self.stroll(spot, until, far > 0):
            if self.chase(spot) or self.met >= TRIES:
                break
        return True

    def chase(self, spot):
        """外圈红了就追。抓到返回 True；追丢了往他去的方向走几步、再走回来，又看到了就再追。"""
        if not self.met:
            self.count(seen=1)
        while self.met < TRIES:
            self.met += 1
            if self.catch(spot):
                return True
            if not (self.wait(self.alarmed, 1) or self.look_again() or self.look_again()):
                break
        return False

    def look_again(self):
        """往前走一段，没看到就转身。外圈变红返回 True。"""
        self.ahead(LEG)
        if self.wait(self.alarmed, 0):
            return True
        self.turn(180)
        return False

    def stroll(self, spot, until, around):
        """在巡逻点周围找。外圈变红返回 True，到时间返回 False。
        around：巡逻点多半在一片房子中间，伪装者是绕着房子走的，就也绕着它走，慢慢往里收；走不通就掉头，到了跟前就往外走一段再绕。
        不用绕的，往外走一段，照标记走回来，转个方向再走，一趟趟像花瓣。"""
        if self.patrol:
            began = monotonic()
            found = self.approach(spot.reach, until)
            if found is not None:
                return found
            self.patrol, until = None, min(until, began+LINGER)         # 走了一圈没看到人，多半就不在这里
        side = 1
        while not self.wait(self.alarmed, 1):
            if monotonic() >= until:
                return False
            seen = around and self.wait(self.marked, 1)
            if seen and self.along(side, until).action == ARRIVED:
                continue
            side, out = -side, monotonic()+(LEG if seen else max(PACES[0], min(PACES[1], spot.reach))/SPEED)
            while (left := out-monotonic()) > 0 and not self.wait(self.alarmed, 0):
                if self.ahead(min(LEG, left)):
                    self.turn(ASIDE)
            if not around:
                self.approach(spot.reach)
                self.turn(ASIDE)
        return True

    def walk_for(self, key, seconds, halt, resume):
        """只在重连打断持键时核对能否继续。目标变了就提前结束这一趟。"""
        while seconds > 0:
            start = monotonic()
            with release_on_reconnect():
                self.native.activity_keys((key,), seconds, self.guard, release_when=halt)
                return False
            seconds -= monotonic()-start
            frame = self.frame()
            if not self.walkable(frame):
                raise RuntimeError('没有确认能自由走动的大世界画面，已停下')
            if not resume(frame):
                return True
        return False

    def ahead(self, seconds):
        """往前走，外圈变红就停。跳不过去返回 True，让找人的一方换方向。"""
        still, since, jumps, blocked = Still(), None, 0, False

        def halt():
            nonlocal since, jumps, blocked
            frame, now = self.frame(), monotonic()
            if self.alarmed(frame):
                return True
            if not still(frame):
                since = None
                return False
            since = now if since is None else since
            if now-since < (LAND if jumps else STUCK):
                return False
            marker = find_marker(frame, kind=PATROL)
            if jumps == 2 or marker and marker.metres is not None and marker.metres <= AT:
                blocked = True
                return True
            self.jump(frame, SLANT if jumps else 0)
            jumps, since = jumps+1, now
            return False

        def resume(frame):
            nonlocal still, since
            still, since = Still(), None
            return not self.alarmed(frame)

        self.walk_for('w', seconds, halt, resume)
        return blocked

    def face(self, color=RED):
        """转到外圈尖角所指的方向。"""
        self.check_turn()       # 要核对就在看外圈之前，免得量完人已经走开
        looks = (self.ring(self.frame()) for _ in range(4))     # 偶尔一张认不出，多看几张
        ring = next((ring for ring in looks if ring and ring.angle is not None), None)
        if ring and ring.color == color:
            self.turn(ring.angle)

    def follow(self, color, there):
        """照外圈的尖角走过去，there(画面, 外圈) 说到了就停，返回走路的结果。"""
        self.face(color)
        still, count, ring, seen = Still(), 0, None, 0.

        def see():
            nonlocal count, ring, seen
            frame, now, count = self.frame(), monotonic(), count+1
            found = self.ring(frame)
            if found and found.color == color and found.reach:
                ring, seen = found, now
            else:
                ring = Ring(color, ring.reach) if ring and now-seen <= KEEP else None
            return Sight(now, count, None if ring is None else ring.angle or 0, ring and ABOUT[ring.reach], still(frame),
                         rough=ring is not None and ring.angle is None, arrived=there(frame, ring), picture=frame, by_motion=True)
        return walk_to(self.native, see, self.guard, Walker(Limits(total=CHASE, idle=CHASE)), jump=self.jump)

    # ---- 抓 ----
    def catch(self, spot):
        """追到跟前，揭发，打完，领奖励。没抓到返回 False。"""
        for _ in range(TRIES):
            self.say('外圈变红，追过去')
            near = None

            def close(frame, ring):
                """走到身边再看：游戏只认约 4 米以内的人，外圈却只分得出七米和三米。"""
                nonlocal near
                near = None if ring is None or ring.reach == FAR else near or monotonic()
                return near is not None and (ring.reach == BESIDE or monotonic()-near >= CLOSER)
            if self.follow(RED, close).action != ARRIVED:
                return False
            if self.expose():
                self.fight(spot)
                kind, place = street_ui.kind(self.panel, self.task), str(spot).split('的')[0]       # 遇到的不一定是地图上写的那种
                self.done.append(f'{kind or "可疑的人"}（{place}）')
                self.task.info_set(DONE, f'{len(self.done)} 个：' + '、'.join(self.done))
                self.task.info_set('结果 · 抓捕', f'已完成：抓到第 {len(self.done)} 个'      # 小窗里标绿
                                   + (f'：{self.done[-1]}' if kind else f'（在{place}）'))
                if self.plan.claims:
                    self.collect(place)
                return True
        return False

    def expose(self):
        """按住右键，把附近的人一个个对过去，找出伪装者揭发。开打了返回 True；没找到、没等到「揭发」时返回 False。"""
        self.say('按住右键看是谁')
        self.aim.begin(self.ring(self.frame()))
        until = monotonic()+LOOK
        while not self.aim.over and monotonic() < until:
            if self.observe(until):
                return self.provoke()
        self.task.sleep(ZOOM)
        if down := self.aim.level(aiming=False):        # 对着最后一个人松开的，还没有转平
            self.native.view_turn(0, self.guard, down=down)
        return False

    def observe(self, until):
        """按住右键，准星朝着附近的人一个个转过去，离得还远就按着右键朝他走。对上的是伪装者，就等「揭发」出现后按左键，返回 True；
        是普通人就转开看下一个，转得少甩不开他，先松开右键再转。没有人可看了、到时间了也松开。都返回 False。"""
        aim, press, seen, away = self.aim, combat._controller(self.native, self.guard), monotonic(), 0
        raised = locked = ready = shown = struck = leaving = parted = None
        walking = done = False

        def scan():
            """看一张画面，说可以松开右键没有。同一张画面里既对着人又写着「揭发」才按左键。"""
            nonlocal seen, away, raised, locked, ready, shown, struck, leaving, parted
            now, frame = monotonic(), self.frame()
            state = watching(frame)
            if state == LOCK and can_expose(frame):
                self.panel, ready, shown = frame, ready or now, now
                if not struck or now-struck >= STRIKE:
                    hold_keys(press, ('left',), .08, self.guard)
                    struck = now
                return now-ready >= CLOSED
            if struck:
                ready = None
                return now-shown >= FADE
            if leaving:
                return now-leaving >= SHOWN
            if state is None:           # 刚按下还没有准星；刚对上人时，准星和徽记也会有一下认不出来
                return now-seen >= BLIND
            seen, raised = now, raised or now
            if state == LOCK:
                if parted and now-parted < PART:        # 刚转开，还没松开他
                    return False
                if not locked:
                    locked = now
                    aim.lock(frame, now)
                who = aim.judge(frame)
                if who != PLAIN and now-locked < LOCKED:
                    return False
                self.say('这个是普通人，看下一个' if who == PLAIN else '没等到「揭发」，看下一个')
                right = aim.drop(now)
                if parted or min(abs(right), aim.most[0]) < TEAR:
                    away = aim.turn(right, 0, now, aiming=False)[0]
                    return True
                self.native.view_turn(aim.turn(right, 0, now)[0], self.guard, observing=True)
                parted, locked = now, None
                return False
            locked = parted = None
            if now-raised < RISE:
                return False
            move = aim.step(frame, self.ring(frame), now)
            aim.over = aim.over or now >= until
            if aim.over:                # 先把往下转的转回来
                leaving, move, aim.walk = now, (0, aim.level()), False
            if move and any(move):
                self.native.view_turn(move[0], self.guard, observing=True, down=move[1])
            return False

        def look():
            """看一张画面；离得还远，就按着 W 一边走一边看。"""
            nonlocal walking, done
            done = done or scan()
            if aim.walk and not (walking or done):
                walking = True
                hold_keys(press, ('w',), LOOK, self.guard, lambda: look() or not aim.walk)
                walking = False
            return done
        interrupted = True
        with release_on_reconnect():
            hold_keys(press, ('right',), 2*LOOK+LOCKED, self.guard, look)
            interrupted = False
        if interrupted:
            if not struck and not self.wait(self.walkable, 2):
                raise RuntimeError('没有确认能自由走动的大世界画面，已停下')
            return bool(struck)
        if struck and ready:        # 按着右键点没有反应，就松开马上再点一次：12-23 成功的那次是这样点的
            hold_keys(press, ('left',), .08, self.guard)
        if away:
            self.native.view_turn(away, self.guard)
            self.task.sleep(SWAY)
        return bool(struck)

    def provoke(self):
        """揭发以后有的自己现形动手，有的接着走路，几秒没人打他这场就散了：红标锁在正中就打，逼他现形。没打起来返回 False。"""
        press, begin = combat._controller(self.native, self.guard), monotonic()

        def state(frame):
            if targeted(frame):
                hold_keys(press, ('left',), .08, self.guard)
            return AGAIN if self.fighting(frame) else HOME if monotonic()-begin > CHANGE and self.world(frame) else None
        wary, self.wary = self.wary, False
        begun = self.wait(state, REVEAL) == AGAIN
        self.wary = wary and not begun
        return begun

    def fight(self, spot, text='揭发了，开打'):
        """一直打到回到大世界。"""
        task, end = self.task, monotonic()+FIGHT
        self.say(text)

        def state(frame):
            return ui.outcome(frame, task) or (AGAIN if ui.remaining(frame, task) else HOME if self.world(frame) else None)
        while True:
            combat.run_combat(task, self.native, self.lease, self.journal, untimed=True, lost_after=FIGHT_LOST, person=self.person)
            result = self.wait(state, 25, f'和{spot}打完后没有回到大世界，请看看停在哪里')
            if result == HOME:
                return
            if result != AGAIN:
                self.revive(result[1])
                raise RuntimeError(f'没打过{spot}，已复苏回到大世界')
            if monotonic() >= end:
                raise RuntimeError(f'{spot}打了太久还没打完')

    # ---- 领奖 ----
    def collect(self, place):
        """打完后外圈变金，指着掉下来的奖励：走过去按 F，核对价钱，领一次。有的不掉奖励；金圈也可能指着别的能捡的东西。
        按 F 之前一刻没看到「拾取」就不按，再找一遍；还是捡不到就留在地上，写进结果，接着找下一个。"""
        task, left = self.task, False
        loot = lambda frame: street_ui.loot(frame, task)

        def gilded(frame):
            ring = read_ring(frame)
            return ring is not None and ring.color == GOLD

        for _ in range(TRIES):
            # 人常常就站在奖励跟前，已经能按 F；旁边还有伪装者时外圈是红的
            if not self.wait(lambda frame: loot(frame) or gilded(frame), 5):
                break
            self.say('去拿奖励')
            if not self.wait(loot, 0):
                self.follow(GOLD, lambda frame, ring: loot(frame))
                for _ in range(4):      # 松开 W 还会滑出一步，走过头就一点点往回退
                    if self.wait(loot, .5):
                        break
                    if self.walk_for('s', .3, lambda: loot(self.frame()),
                                     lambda frame: not loot(frame) and gilded(frame)):
                        break
            left = not self.wait(loot, .5)
            if left:
                continue
            self.native.activity_keys(('f',), .06, self.guard)
            offer = self.wait(lambda frame: street_ui.offer(frame, task), 4)
            if offer:
                return self.claim(*offer)
            if not self.wait(self.world, 2):
                raise RuntimeError('按 F 后没有看到认得的领奖窗口，没有领，请手动处理')
        if left:
            self.skipped.append(f'{place}的奖励没捡到（没花空闲行程）')

    def exhausted(self, balance=None, price=CHEAPEST):
        """共享额度或预留已确认不够领一次的原因。还没看到价钱时按最便宜的算。"""
        shared = reward_budget.shared_resource(self.task, 'idle_trip')
        return shared.exhausted(price, balance) if shared is not None else ''

    def decline(self):
        """共享额度不够领眼前这一份：点「放弃」关掉窗口，不碰「领取」。"""
        point = self.wait(lambda frame: street_ui.give_up(frame, self.task), 3, '领奖窗口里没找到「放弃」，没有领，请手动处理')

        def last_look():
            self.guard()
            if self.native.point is not None:
                now = street_ui.give_up(self.frame(), self.task)
                if not now or dist(now, point) > SAME:
                    raise RuntimeError('点「放弃」前窗口变了，没有领，请手动处理')
        self.act(lambda: self.native.click_client(f'{self.KEY}_giveup', point, last_look),
                 lambda frame: street_ui.give_up(frame, self.task), self.world, '点了「放弃」没有关掉领奖窗口，没有领，请手动处理')

    def claim(self, price, point):
        """窗口里的价钱核对过才来。点一次「领取」，看到到账才算领到；看不清就保留记录并停下，不再点。"""
        task, coins = self.task, price*WORTH
        purse = self.wait(lambda frame: street_ui.balance(frame, task, street_ui.PURSE_AREA), 3)
        before = purse.amount if purse else None
        budget = reward_budget.shared_resource(task, 'idle_trip')

        def authorization():
            claims = min(self.plan.claims, settings(task.config).claims)
            return max(0, claims - len(self.claimed)) * DEAREST

        if budget is not None:
            authorized = authorization()
            if budget.available(balance=before, authorized=authorized) < price:
                reason = budget.blocked(price, balance=before, authorized=authorized)
                if before is None or not budget.exhausted(price, before):
                    raise RuntimeError(reason)
                self.short = reason
                return self.decline()
        if before is None or before < price:
            raise RuntimeError('领奖窗口上没读到够用的空闲行程，没有领，请手动处理')
        plan = ActionPlan('street', 'street_reward', 'result', 'street_claim', f'空闲行程减少 {price}，获得古董币 {coins}',
                          mutating=True)
        token, looked = self.journal.begin(plan), False

        def last_look():
            """光标落稳以后、按下之前再看一张新画面：窗口、价钱、按钮都还是记下的那个才按。看过这一眼才会按下去。"""
            nonlocal looked
            looked = False
            self.guard()
            if self.native.point is None:       # 光标还没到
                return
            frame = self.frame()
            now = street_ui.offer(frame, task)
            if (not now or now[0] != price or dist(now[1], point) > SAME
                    or street_ui.balance(frame, task, street_ui.PURSE_AREA) != purse):
                raise RuntimeError('点「领取」前窗口变了，没有领，请手动处理')
            if budget is not None:
                # begin 已锁住本笔额度，按下前核对同一份预算、授权与余额。
                if (reward_budget.shared_resource(task, 'idle_trip') is not budget or budget.pending != token
                        or authorization() < price):
                    raise RuntimeError('点「领取」前空闲行程预算、授权或余额变了，没有领，请手动处理')
            looked = True
        try:
            if budget is not None and not budget.begin(token, price, balance=before, authorized=authorized):
                raise RuntimeError(budget.blocked(price, balance=before, authorized=authorized) or '单项授权不足')
            self.native.click_client(f'{self.KEY}_claim', point, last_look)
            if self.wait(lambda frame: street_ui.receipt(frame, task, coins), 4):
                verified = budget is None or budget.confirm_charge(token, price, verified=True)
            else:
                # 没赶上到账提示，回城中动向核对。独立运行时仍容许自然恢复 1 点。
                self.open_city()
                after = self.wait(lambda frame: street_ui.balance(frame, task), 5)
                if after is None or after.cap != purse.cap:
                    verified = False
                elif budget is None:
                    verified = after.amount in (before-price, before-price+1)
                else:
                    verified = before-price == after.amount and budget.confirm(token, balance=after.amount, verified=True)
            if not verified:
                raise RuntimeError('点了「领取」没有读到到账')
            self.journal.confirm(token, plan.expected_effect)
        except Exception as error:
            if not looked and self.journal.withdraw_unsent(token):      # 还没按就停下了，没有这一笔
                if budget is not None:
                    budget.withdraw_unsent(token)
                raise
            self.journal.mark_uncertain(token, '自动刷狼人领奖未核验：' + type(error).__name__)
            raise RuntimeError('自动刷狼人领奖结果不明，保留待核验记录，不重试') from error
        self.claimed.append(price)
        task.info_set(CLAIMED, f'{len(self.claimed)} 次，花了 {sum(self.claimed)} 点空闲行程')

    def open_city(self):
        while (here := self.where()) != street_ui.CITY:
            self.onward(here)

    # ---- 一轮 ----
    def run(self):
        """做到设定的上限，或把巡逻点走完一圈。返回本次的结果说明。"""
        plan, tour, checked = self.plan, None, -1
        self.task.info_set('当前模块', self.NAME)       # 日志小窗的标题
        people.load()                   # 头一次要约一秒，别等到人在跟前才读
        self.home()                     # 查完操作模式停在主菜单上
        while True:
            if plan.limit and len(self.done) >= plan.limit:
                return self.finish('已抓到设定的个数')
            if plan.claims and len(self.claimed) >= plan.claims:
                return self.finish('已领到设定的次数')
            if plan.claims and (why := self.short or self.exhausted()):
                return self.finish(f'{why}，不再领奖')
            if checked < len(self.done):        # 刚开始，或刚抓完一个：身边还有就先抓，再打开地图
                checked = len(self.done)
                if self.wait(self.alarmed, 1):
                    self.warily(self.chase, HERE)
                    continue
            here = self.open_map()
            if self.poor:
                return self.finish(f'空闲行程不到 {DEAREST} 点，不够领奖')
            if self.short:
                return self.finish(f'{self.short}，不再领奖')
            if tour is None:
                first = SPOTS.index(here)
                tour = (spot for spot in SPOTS[first:]+SPOTS[:first] if spot in plan.spots)
            spot = next(tour, None)
            if spot is None:
                return self.finish('选的巡逻点走完一圈了')
            if self.travel(here, spot):
                self.visit(spot)
            else:
                self.skipped.append(f'{spot}在地图上点不开')
                self.say(f'地图上点不开{spot}，换下一个')
                self.home()

    def finish(self, reason):
        """退回大世界，返回本次的结果说明。"""
        self.home()
        hint = '。如果打过希尔伯特旅馆，返回登录界面再进来试试' if self.walked >= 2 and not self.seen else ''
        return (f'{reason}。选了 {len(self.plan.spots)} 个巡逻点，走到 {self.walked} 个，看到 {self.seen} 个可疑的人，'
                f'抓到 {len(self.done)} 个，领奖 {len(self.claimed)} 次{hint}' + ('。' + '、'.join(self.skipped) if self.skipped else ''))
