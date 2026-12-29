"""自动刷狼人：读页面的规则，以及在一条模拟的街上走完整流程。画面和输入都是替身，不启动游戏，不发真实输入。

走路的决定、等画面、停手和领取记录都是真代码。街上人走多快、镜头在哪、对上人要多久、线索什么时候冒出来照录像量的数写；
跑通只说明流程对得上，不代表实机能用。"""
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
from importlib.util import find_spec
from math import atan2, cos, degrees, hypot, radians, sin
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

try:
    import numpy as np
    from src.daily_flow import page_run, stop_outcome
    from src.daily_flow.failure import Kind
    from src.daily_flow.idle_balance import Balance
    from src.daily_flow.journal import ActionJournal
    from src.daily_flow.modules import (bounty, bounty_ui as ui, marker_walk, pc_ui, people, street_aim, street_hunt as hunt,
                                        street_map, street_ui)
    from src.daily_flow import turn_rate
    from src.daily_flow.camera_turn import check_run
    from src.daily_flow.modules.marker_vision import PATROL
    from src.daily_flow.modules.reward_ui import HOME, MENU
    from src.daily_flow.modules.street_ui import SPOTS
    from src.daily_flow.modules.street_vision import AIM, BESIDE, FAR, GOLD, LOCK, NEAR, PLAIN, RED, Ring
    from src.daily_flow.window_retry import WindowTemporarilyBlocked
    from tests.marker_walk_sim import driver_accepts
except ModuleNotFoundError as error:
    if error.name not in ('numpy', 'cv2'):
        raise
    hunt = None

SIZE = 3840, 2160
SPEED, CREEP = 4.2, 1.8     # 走路每秒多少米；按着右键走就慢得多
REACH, NECK, TOUCH = 4.2, .83, .35      # 游戏只认这么多米以内的人；脖子在身高的几成；准星离它不到这么多米就对上（12-26 实机）
RIGHT, BEHIND, EYE = .73, 1.5, 1.36     # 按住右键时镜头在角色右边、后面多少米，离地多高
FOCAL = 969                 # 按住右键时 1920×1080 画面的焦距


def wrap(angle):
    return (angle+180) % 360-180


@unittest.skipIf(hunt is None, '需要 NumPy 与 OpenCV')
class ReadingTests(unittest.TestCase):
    """画面用坐标当像素值，替身 OCR 由此知道读的是哪一块。words：[(文字, x, y)]。"""

    def setUp(self):
        y, x = np.mgrid[0:1080, 0:1920]
        self.frame = np.dstack((x, y, x)).astype(np.uint16)
        self.light(212)                     # 实录里地图上「探索度」和说明的标题有多亮
        self.words = []
        self.task = NS(ocr=self.ocr)

    def ocr(self, *, frame, threshold, log, screenshot):
        (left, top), (right, bottom) = frame[0, 0, :2].astype(int), frame[-1, -1, :2].astype(int)
        return [NS(name=text, x=x-left-10, y=y-top-5, width=20, height=10)
                for text, x, y in self.words if left <= x <= right and top <= y <= bottom]

    def light(self, value):
        for x0, y0, x1, y1 in street_ui.MAP_WORD, street_ui.PANEL_WORD:
            self.frame[y0:y1, x0:x1] = value

    def page(self, *words):
        self.words = list(words)
        return street_ui.page(self.frame, self.task)

    def test_only_the_space_action_says_climb(self):
        from src.resolution import normalize_frame
        import cv2
        for width, height in (1920, 1080), (2560, 1440), (3840, 2160):
            frame = normalize_frame(cv2.resize(self.frame, (width, height)))
            for word, expected in (('跳跃', False), ('翻越', True)):
                self.words = [(word, 1794, 911), ('翻越', 1794, 870)]
                self.assertEqual(street_ui.can_climb(frame, self.task), expected)

    def test_dismount_prompt_on_ground_and_in_the_air(self):
        for y, text, expected in ((869, '下马', True), (911, '下马', True), (953, '下马', False),
                                  (869, '上马', False), (911, '翻越', False)):
            self.words = [(text, 1800, y)]
            self.assertEqual(street_ui.mounted(self.frame, self.task), expected)

    def test_pages_on_the_way_and_where_to_click(self):
        self.assertIsNone(self.page())
        self.assertEqual(self.page(('城中动向', 180, 60)), street_ui.CITY)
        self.assertEqual(self.page(('城中动向', 180, 60), ('万能事务', 380, 60)), street_ui.AFFAIRS)
        self.assertEqual(self.page(('福荣区', 162, 50), ('探索度30.25%', 216, 90)), street_ui.MAP)
        self.words = [('城中动向', 448, 598), ('万能事务', 962, 403), ('侦破高危人员', 1091, 783)]
        for here, point in ((MENU, (448, 598)), (street_ui.CITY, (962, 403)), (street_ui.AFFAIRS, (1091, 600))):
            self.assertEqual(street_ui.onward(self.frame, self.task, here), point)
        self.words = []
        self.assertIsNone(street_ui.onward(self.frame, self.task, MENU))

    def test_the_map_must_be_seen_before_it_is_touched(self):
        spot, area, percent = SPOTS[0], ('福荣区', 162, 50), ('探索度30.25%', 216, 90)
        panel = [('凶戾狼人', 1480, 61), ('爵区白日大道福荣区', 1504, 134)]
        for light, edge, words, shown in (
                (212, False, [area, percent], None),        # 说明收着
                (212, True, panel, spot),                   # 说明开着
                (148, False, [area, percent], 'dark'), (106, False, [area, percent], 'dark'), (20, False, [area, percent], 'dark'),
                (148, True, panel, 'dark'), (106, True, panel, 'dark'), (20, True, panel, 'dark'),      # 压暗了，字还读得出来
                (212, False, [area], 'covered'), (212, False, panel, 'covered'), (212, True, [], 'covered'),
                (212, True, [('思维图钉', 1480, 61), ('爵区莫戈街临河区', 1504, 134)], 'other place'),
                (212, True, [('悬赏缉录', 130, 65), ('安保部员“铁心多莉”', 1520, 61)], 'bounty')):   # 也有那条金线
            self.light(light)
            self.words = words
            with self.subTest(shown=str(shown), light=light, edge=edge), patch.object(street_ui, 'panel_open', lambda frame: edge):
                self.assertEqual([bool(street_ui.ready(self.frame, self.task, one)) for one in (None, spot, SPOTS[1])],
                                 [shown is None, shown is spot, False])

    def test_spare_trips_are_read_only_from_their_own_line(self):
        for text, left in (('262/300', (262, 300)), ('300/300+', (300, 300)), ('117/350十', (117, 350)), ('117/35O', None), ('5/300', (5, 300)),
                           ('262', None), ('1262/300', None), ('66/240', (66, 240)), ('117/350', (117, 350))):
            self.words = [(text, 1650, 60)]
            self.assertEqual(street_ui.balance(self.frame, self.task), left)
            self.words = [(text, 1788, 60)]
            self.assertEqual(street_ui.balance(self.frame, self.task, street_ui.PURSE_AREA), left)

        for extra in ('1', '117/300', '117/35O'):
            self.words = [('117/350', 1788, 60), (extra, 1750, 60)]
            self.assertIsNone(street_ui.balance(self.frame, self.task, street_ui.PURSE_AREA))

    def test_the_panel_names_one_of_sixteen_spots(self):
        self.assertEqual(len({(spot.kind, spot.area) for spot in SPOTS}), 16)
        for spot in SPOTS:
            self.words = [(f'凶戾{spot.kind}', 1478, 62), (f'爵区莫戈街{spot.area}', 1504, 134)]
            self.assertEqual(street_ui.spot(self.frame, self.task), spot)
        self.words = [('思维图钉', 1480, 61), ('爵区莫戈街临河区', 1504, 134)]
        self.assertIsNone(street_ui.spot(self.frame, self.task))

    def test_only_the_exact_reward_window_is_paid_for(self):
        window = [('可消耗空闲行程领取对应的奖励，是否确认领取？', 960, 420), ('放弃领取', 777, 776), ('领取奖励', 1164, 776),
                  ('x20', 1041, 776), ('20000', 972, 612)]          # 12-25 实机
        self.words = window
        self.assertEqual(street_ui.offer(self.frame, self.task), (20, (1164, 776)))
        for change in ({3: ('x40', 1041, 776)}, {3: None}, {0: ('可消耗稳定剂领取对应的奖励，是否确认领取？', 960, 420)}, {1: None},
                       {1: ('领取奖励', 777, 776)}, {2: ('领取奖励', 1164, 500)}):
            self.words = [word for i, old in enumerate(window) if (word := change.get(i, old))]
            self.assertIsNone(street_ui.offer(self.frame, self.task), self.words)

    def test_the_receipt_must_show_the_full_amount(self):
        for name, amount, paid in (('古董币', 'x20000', True), ('古董币', '×20,000', True), ('古董币', 'x10000', False),
                                   ('古董币', 'x200000', False), ('玛那', 'x20000', False)):
            self.words = [(name, 1703, 409), (amount, 1816, 409)]
            self.assertEqual(street_ui.receipt(self.frame, self.task, 20000), paid, (name, amount))

    def test_f_is_only_for_the_reward(self):
        loot, machine, bench = '拾取', '自动贩卖机', '坐下'
        for prompt, names, ours in ((True, (loot,), True), (True, (loot, bench), True), (True, (machine,), False),
                                    (True, (machine, loot), False), (False, (loot,), False), (True, (), False)):
            self.words = [(name, 1082, 526+75*i) for i, name in enumerate(names)][::-1]
            with patch.object(street_ui, 'f_prompt', lambda frame: prompt):
                self.assertEqual(street_ui.loot(self.frame, self.task), ours, names)

    def test_the_kind_on_the_panel(self):
        for text, kind in (('狼人', '狼人'), ('鹰身女妖', '女妖'), ('蜡态异物蜡尸', '蜡尸'), ('蜡态异物', None)):
            self.words = [(text, 1200, 374)]
            self.assertEqual(street_ui.kind(self.frame, self.task), kind)

    def test_whether_the_spot_is_tracked(self):
        for text, state in (('追踪', False), ('取消追踪', True), ('前往', None)):
            self.words = [(text, 1752, 988)]
            self.assertIs(street_ui.tracked(self.frame, self.task), state)

    def test_one_drag_brings_the_next_spot_within_reach(self):
        for here, there in zip(SPOTS, SPOTS[1:]+SPOTS[:1]):
            right, down = street_ui.offset(here, there)
            across, along = (max(-most, min(most, far)) for most, far in zip(street_ui.DRAG, (right, down)))
            self.assertTrue(street_ui.clear(960+right, 540+down, True) or street_ui.clear(960+right-across, 540+down-along, False), there)


class Street:
    """代替游戏：菜单、地图、街道和装成路人的伪装者。位置单位米，往东、往南为正；朝向 0 度是正北，顺时针为正。"""
    reach = 50

    def __init__(self, *people, tracked=None, page='world', land=(30., -40.)):
        self.people, self.things, self.gold, self.walls = list(people), [], [], []     # things：打完后地上还有的别的东西
        self.page, self.now, self.due = page, 0., None
        self.tracked, self.land = tracked or SPOTS[0], land     # 正在追踪的巡逻点；传送落在巡逻点旁边多远
        self.crowd = []                     # 普通路人；邮筒、雕像也在里面，对不上，只是也会被框出来
        self.x, self.y, self.yaw, self.pitch = self.tracked.x+500, self.tracked.y+500, 0., 0.       # pitch：往下看多少度
        self.centre = self.panel = None
        self.shift = 0., 0.
        self.held, self.legs = None, False      # 按着什么；按着右键时是不是同时按着 W
        self.strafe = 0                     # 斜走只改变脚下的方向，镜头不动
        self.raised = self.locked_at = 0.
        self.torn = None                    # 对着人时转开了一大下，什么时候松开他
        self.outed = set()                  # 已经亮出职业的普通人，再对上马上又亮
        self.locked = self.freed = self.caught = None
        self.cap = 300
        self.trips, self.visited, self.log = 262, [], []
        self.lag, self.flicker, self.luck = .1, 0., Random(1)   # 认一张画面多久；多大比例的画面认不出外圈
        self.swings = 0
        self.lost, self.deaf = set(), set()     # 第一次会被吞掉的点击；点不开的巡逻点
        self.pinned = False                 # 地图拖不动
        self.fights = self.rounds = 1
        self.beaten = False
        self.price, self.odd, self.silent, self.unpaid = 20, False, False, False    # 领奖要花多少；窗口和预想不一样；没显示到账；没扣
        self.told = -9.                     # 什么时候显示的到账，两秒就没了
        self.near_already = False           # 人比思维图钉离巡逻点近，游戏会再问一次
        self.ambush = None                  # 从什么时候起，走着走着有别的敌人扑上来
        self.unmarked = 0                   # 头几次揭发后红标没锁在正中：没人打他，他就接着走路，这场散了
        self.rate, self.aim, self.dive = turn_rate.START, 1., .52   # 每个鼠标单位转多少度；按住右键时往右、往下各再乘几倍
        self.skew = 0.                      # 小地图的尖角偏了多少度
        self.leaves = 0.                    # 远处的小尖角有多大比例压在红叶上认不出来，看着像人就在身边
        self.unseen = 0.                    # 画面里的人有多大比例没框出来
        self.stages = []                    # 按住右键以后哪一步在什么时候：[(时间, 步骤)]
        self.left = 0., 0., 0.              # 视角还没转完的：往右、往下多少度，到什么时候转完
        self.nudge, self.loud = None, 0     # 玩家什么时候动一下鼠标；动过以后还要来回动几小下，游戏才不再放大
        self.dark = False                   # 两张画面怎么也比不出转了多少
        self.unmapped = False               # 从小地图上看不出自己走到了哪里
        self.shade = False                  # 树影一直在晃：站着没走动，前后两张画面也不一样
        self.swing, self.unturned = 0., (0., 0.)        # 视角转过去要花多少秒；还有多少度没转完、什么时候转完
        self.vague = False                  # 标记旁边写着几米，怎么也读不出来
        self.observed = []
        self.turned = -9.                   # 上次转视角的时候
        self.slips = False                  # 「揭发」亮着，准星却已经不在人身上
        self.stiff = False                  # 按着右键时点左键没有反应，松开马上点才行
        self.breaks = 0                     # 头几次刚对上就又丢了
        self.grip = 99.                     # 对上以后多少秒他就走出了范围，又丢了
        self.flees = False                  # 第一次没对上，他就走远了
        self.grasp, self.slide = 2., 0.     # 离奖励多近才有 F 提示；松开 W 后还往前滑多远
        self.glimpse, self.lit = 1e9, None  # F 提示出现后只亮多少秒；什么时候开始亮的
        self.button, self.sudden = (1131, 700), {}      # 「领取」在哪；光标移到它上面的那一下，忽然变了什么
        self.closes = 0                     # 头几次拖动时地图自己关了
        self.fade, self.hazy = 0., -9.      # 拖完以后多少秒认不出地图；认不出到什么时候
        self.mistaken = False               # 点图标，打开的却是别的地点的说明
        self.taken = None                   # 玩家从什么时候起自己操作
        self.away = None                    # 窗口从什么时候起不在前台
        self.shaken = set()                 # 头一次做这几个动作时，窗口正好被挡住或失焦

    def acting(self):
        return self.taken is not None and self.now >= self.taken

    def check(self):
        if self.away is not None and self.now >= self.away:
            raise WindowTemporarilyBlocked('所选窗口不在前台，已停止输入。')

    def sleep(self, seconds):
        assert self.held is None, '按着键不能干等'
        self.pass_time(seconds)

    # ---- 场地 ----
    def bearing(self, x, y):
        return wrap(degrees(atan2(x-self.x, self.y-y))-self.yaw)

    def pass_time(self, seconds):
        while seconds > 1e-9:
            dt = min(.05, seconds)
            seconds -= dt
            self.now += dt
            left, done = self.unturned
            part = left*min(1, dt/max(dt, done-self.now+dt))
            self.yaw, self.unturned = wrap(self.yaw+part), (left-part, done)
            if self.due and self.now >= self.due[0]:
                self.page, self.due = self.due[1], None
            right, down, end = self.left
            part = min(1, dt/max(dt, end-self.now+dt))
            self.yaw, self.pitch, self.left = wrap(self.yaw+right*part), self.pitch+down*part, (right*(1-part), down*(1-part), end)
            slow = .1 if self.locked else 1     # 对上人以后时间变慢
            for one in self.people+self.crowd:      # 在活动范围里来回走
                x, y = one.x+one.pace[0]*dt*slow, one.y+one.pace[1]*dt*slow
                if hypot(x-one.home.x, y-one.home.y) > max(one.home.reach, hypot(one.x-one.home.x, one.y-one.home.y)):
                    one.pace = -one.pace[0], -one.pace[1]
                else:
                    one.x, one.y = x, y
            if self.page == 'world' and self.held == 'w' and self.ambush is not None and self.now >= self.ambush:
                self.page, self.ambush, self.caught = 'fight', None, None
            if self.page == 'stance' and self.now-self.exposed > 8:
                self.page = 'world'
            if self.page == 'world':
                speed = SPEED if self.strafe else {'w': SPEED, 's': -SPEED}.get(self.held, 0)
                self.go((speed+CREEP*(self.legs and not self.locked))*dt)
                self.observe()

    def go(self, far):
        """往前走一步；碰到墙就贴着墙滑，人也挡路。"""
        angle = radians(self.yaw+self.strafe)
        x, y = self.x+sin(angle)*far, self.y-cos(angle)*far
        for x, y in ((x, y), (x, self.y), (self.x, y)):
            if (not any(left < x < right and top < y < bottom for left, top, right, bottom in self.walls)
                    and not any(hypot(one.x-x, one.y-y) < min(.7, hypot(one.x-self.x, one.y-self.y)) for one in self.people+self.crowd)):
                self.x, self.y = x, y
                return

    def shot(self, x, y, high):
        """按住右键时，街上离地 high 米的一点：(离镜头往前多少米, 画面里横着、竖着在第几个像素)。镜头绕着角色转。"""
        turn, dive = radians(self.yaw), radians(self.pitch)
        ahead, right = (x-self.x)*sin(turn)-(y-self.y)*cos(turn), (x-self.x)*cos(turn)+(y-self.y)*sin(turn)-RIGHT
        deep, up = ahead*cos(dive)-(high-EYE)*sin(dive)+BEHIND, ahead*sin(dive)+(high-EYE)*cos(dive)
        return deep, 960+FOCAL*right/max(deep, .1), 540-FOCAL*up/max(deep, .1)

    def boxes(self):
        """画面里框得出来的人，还有角色自己。被角色挡住的、出了画面的没有。"""
        found = [people.Person(230., 250., 780., 1075., .85)]
        for one in self.people+self.crowd:
            (deep, x, top), (_, _, bottom) = (self.shot(one.x, one.y, high) for high in (one.tall, 0))
            half = .17*(bottom-top)
            if deep > .5 and -half < x < 1920+half and not (deep > BEHIND and 250 < x < 760) and top < 1000 and not one.hidden and one.framed:
                found.append(people.Person(max(0., x-half), max(0., top), min(1920., x+half), min(1080., bottom), .7))
        return found

    def under(self, one):
        """准星扫过他的脖子，而且他就在跟前。"""
        deep, x, y = self.shot(one.x, one.y, NECK*one.tall)
        return (hypot(one.x-self.x, one.y-self.y) < REACH and deep > .5 and hypot(x-960, y-540)*deep < TOUCH*FOCAL
                and not (one.hidden or one.post))

    def observe(self):
        """准星一碰到人就对上，伪装者和普通人一样；对上以后镜头自己跟着他，转开一大下才松开。"""
        if self.locked and self.breaks and self.now-self.locked_at >= .4:       # 他正好走出了范围
            one, far = self.locked, hypot(self.locked.x-self.x, self.locked.y-self.y)
            one.x, one.y = (at+(at-ours)*max(0, REACH+.5-far)/far for at, ours in ((one.x, self.x), (one.y, self.y)))
        if self.locked and (self.now-self.locked_at >= (.4 if self.breaks else self.grip) or self.torn and self.now >= self.torn):
            self.breaks, self.locked, self.torn = max(0, self.breaks-1), None, None
            self.stages.append((self.now, '转开'))
        if self.held != 'right' or self.now-self.raised < .2 or self.locked:
            return
        one = next(filter(self.under, self.people+self.crowd), None)
        if one:
            self.locked, self.locked_at, self.left = one, self.now, (0., 0., 0.)
            self.stages.append((self.now, '对上'))

    def revealed(self):
        """对上的人，要到能揭发的时候。"""
        return self.locked if self.locked and self.locked.guilty and self.now-self.locked_at >= 4.3 else None

    def clues(self):
        """对上以后冒出的三处线索，每条隔 .65 秒；一轮之后伪装者的会消失再来一轮，普通人的留着，右边亮出职业。"""
        if not self.locked:
            return (None,)*3, False
        since, one = self.now-self.locked_at, self.locked
        since = since % 2 if one.guilty else since
        card = not one.guilty and since >= (.3 if id(one) in self.outed else 2.1)
        return tuple(clue if since >= .1+.65*i else None for i, clue in enumerate(one.clues)), card

    def ring(self):
        """小地图外圈：20 米内有伪装者变红，打完后变金指着奖励。"""
        if self.page != 'world' or self.locked or self.luck.random() < self.flicker:
            return None
        goals = [(GOLD, *goal) for goal in self.gold]+[(RED, one.x, one.y) for one in self.people]
        color, x, y = min(goals, key=lambda goal: hypot(goal[1]-self.x, goal[2]-self.y), default=(PLAIN, 0., 0.))
        far = hypot(x-self.x, y-self.y)
        if color == PLAIN or far > 20:
            return Ring(PLAIN)
        if far < 3 or far > 7 and self.luck.random() < self.leaves:
            return Ring(color, BESIDE)
        return Ring(color, NEAR if far < 7 else FAR, wrap(self.bearing(x, y)+self.skew))

    def mark(self):
        """正在追踪的巡逻点：15 米内没有标记，35 米内小地图上量得出距离，再远只有方向，看得见它时才读得到距离。"""
        far = hypot(self.tracked.x-self.x, self.tracked.y-self.y)
        if self.page != 'world' or far < 15:
            return None
        angle = self.bearing(self.tracked.x, self.tracked.y)
        if self.vague:
            return NS(bearing=angle, metres=None, rough=False, seen=None)
        return NS(bearing=angle, metres=round(far) if far <= 35 else None, rough=False, seen=round(far) if abs(angle) < 35 else None)

    def look(self):
        """此刻的画面。"""
        ready, aiming = self.revealed(), self.page == 'world' and self.held == 'right' and self.now-self.raised >= .1
        if self.locked and self.locked.guilty and 4 < self.now-self.locked_at < 4.3:    # 「揭发」刚出来时一闪一闪的，按了也没有用
            ready = self.locked if int(self.now*20) % 2 else None
        watch = LOCK if self.locked and not (ready and self.slips) else AIM
        if self.locked and self.now-self.locked_at < .3:       # 刚对上时，准星和徽记都在变
            watch = None
        clues, card = self.clues()
        return NS(page=self.page, ring=self.ring(), mark=self.mark(), place=(self.x, self.y, self.yaw), ready=ready, kind=ready and ready.kind, at=self.now,
                  told=self.page == 'world' and self.now-self.told < 2, marked=self.page == 'stance' and not self.hid, loot=self.prompt(),
                  watch=watch if aiming else None, clues=clues, card=card, people=self.boxes() if aiming else [], pitch=self.pitch)

    def prompt(self):
        """F 旁边写着「拾取」。"""
        if self.page != 'world' or not any(map(self.near, self.gold)):
            return False
        self.lit = self.now if self.lit is None else self.lit
        return self.now-self.lit < self.glimpse

    # ---- 输入 ----
    def click(self, name, point, guard):
        """和真的一样：先问一次 guard，光标移过去停稳，按下之前再问一次。"""
        self.native.point = None
        guard()
        self.pass_time(.1)
        if name == 'street_claim':
            vars(self).update(self.sudden)
        self.native.point = point
        guard()
        self.shake(name)
        self.log.append(name.removeprefix('street_'))
        if name in self.lost:
            self.lost.discard(name)
            return
        getattr(self, 'on_'+name.removeprefix('street_'))(point)

    def shake(self, name):
        if name in self.shaken:
            self.shaken.discard(name)
            raise WindowTemporarilyBlocked('点击位置被遮挡，未点击。')

    def on_next(self, point):
        self.page = {'menu': 'city', 'city': 'affairs', 'affairs': 'map'}[self.page]
        if self.page == 'map':
            self.centre = self.panel = self.tracked
            self.shift = 0, 0

    def on_spot(self, point):
        assert self.page == 'map' and street_ui.clear(*point, self.panel is not None), (self.page, point)
        if self.mistaken:
            self.panel = '思维图钉'
            return
        self.panel = next((spot for spot in SPOTS if spot not in self.deaf
                           and max(abs(at-moved-to) for at, moved, to in zip(point, self.shift, self.spot_at(spot))) <= 12), None)

    def spot_at(self, spot):
        right, down = street_ui.offset(self.centre, spot)
        return 960+right, 540+down

    def on_goto(self, _): self.page = 'asked'

    def on_confirm(self, _):
        if self.near_already:
            self.page = 'nearer'
            return
        self.page, self.due, self.tracked = 'loading', (self.now+3, 'world'), self.panel
        self.x, self.y, self.yaw = self.tracked.x+self.land[0], self.tracked.y+self.land[1], 0.
        self.visited.append(self.tracked)

    def on_cancel(self, _): self.page = 'map'

    def on_track(self, _):
        self.tracked = self.panel
        self.visited.append(self.tracked)

    def on_claim(self, _):
        self.trips -= 0 if self.unpaid else self.price
        self.page, self.gold, self.told = 'world', [], -9. if self.silent else self.now

    def on_giveup(self, _): self.page, self.gold = 'world', []

    def on_revive(self, _): self.page, self.due = 'loading', (self.now+5, 'world')

    def drag(self, x1, y1, x2, y2, duration, settle_time):
        """拖多少像素，图就动多少像素；说明开着时也一样，同时它会关掉。"""
        assert self.page == 'map' and street_ui.clear(x1/2, y1/2, True) and street_ui.clear(x2/2, y2/2, True)
        self.log.append('drag')
        self.panel = None
        if not self.pinned:
            self.shift = tuple(old+(b-a)*1920/SIZE[0] for old, a, b in zip(self.shift, (x1, y1), (x2, y2)))
        self.shake('street_drag')
        if self.closes:
            self.closes, self.page = self.closes-1, 'affairs'
        self.pass_time(duration/1000+settle_time)
        self.hazy = self.now+self.fade

    def esc(self, guard):
        self.log.append('esc')
        self.page, self.panel = {'world': 'menu', 'map': 'affairs', 'affairs': 'city', 'city': 'menu'}.get(self.page, 'world'), None

    def run(self, keys, seconds, guard, release_when):
        check_run(keys, seconds, release_when)
        assert keys in (('w', 'a'), ('w', 'd'))
        self.keys(keys, seconds, guard, release_when)

    def keys(self, keys, seconds, guard, release_when=None):
        if keys == ('space',):
            assert self.held == 'w' and self.page == 'world' and seconds == .07
            guard()
            self.log.append('space')
            self.pass_time(seconds)
            return
        assert self.held is None and driver_accepts(keys, seconds, release_when), keys
        if keys == ('f',):
            assert self.prompt(), '没有「拾取」也按了 F'
            self.log.append('f')
            return self.take()
        self.held, end = keys[0], self.now+seconds
        if keys[-1] in ('a', 'd'):
            angle = 45 if self.held == 'w' else 90
            self.strafe = angle if keys[-1] == 'd' else -angle
        try:
            while self.now < end and not (release_when and release_when()):
                guard()
                self.pass_time(.02)
        finally:
            self.held = None
            self.strafe = 0
        self.go(self.slide if keys == ('w',) else 0)

    def near(self, goal):
        return hypot(goal[0]-self.x, goal[1]-self.y) < self.grasp

    def take(self):
        """按 F：伪装者留下的要花行程领，别的捡起来就没了。"""
        found = next(filter(self.near, self.gold), None)
        if found in self.things:
            self.gold.remove(found)
        elif found:
            self.due = self.now+.6, 'odd' if self.odd else 'offer'

    def hold(self, controller, buttons, seconds, guard, release_when=None):
        assert self.page in ('world', 'stance')
        if buttons == ('w',):               # 按着右键往前走
            assert self.held == 'right' and not self.legs
            self.legs, end = True, self.now+seconds
            try:
                while self.now < end and not release_when():
                    guard()
                    self.pass_time(.005)
            finally:
                self.legs = False
            return
        if self.page == 'stance':           # 打一下，逼他现形
            self.people.remove(self.caught)
            self.page, self.due = 'cutscene', (self.now+3, 'fight')
        elif buttons == ('left',):
            self.caught = self.revealed() if self.held else self.freed and self.now-self.freed[1] < .1 and self.freed[0]
            if not self.caught:
                self.swings += not (self.locked and self.locked.guilty and self.now-self.locked_at > 4)
            elif not (self.held and self.stiff):
                self.locked, self.exposed, self.page, self.due = None, self.now, 'cutscene', (self.now+2, 'stance')
                self.unmarked, self.hid = max(0, self.unmarked-1), self.unmarked > 0
        if buttons == ('left',):
            return
        assert self.held is None
        self.held, self.raised, end = 'right', self.now, self.now+seconds
        self.stages.append((self.now, '按下'))
        try:
            while self.now < end and not release_when():
                guard()
                self.pass_time(.005)
        finally:
            self.freed = (self.revealed(), self.now)
            self.outed |= {id(self.locked)} if self.clues()[1] else set()
            self.stages.append((self.now, '松开'))
            self.held = self.locked = None
        if self.flees:
            self.flees = False
            for one in self.people:
                one.x, one.y, one.hidden = self.x+sin(radians(self.yaw))*35, self.y-cos(radians(self.yaw))*35, False

    def turn(self, units, guard, *, observing=False, down=0):
        assert observing == (self.held == 'right') and (units or down) and max(abs(units), abs(down)) <= 20000
        if observing:
            self.observed.append((self.now, units, down))
            self.swivel(units*self.rate*self.aim, down*self.rate*self.dive)
            return
        loud = self.amplified()
        if abs(units) == 2:
            self.loud = max(0, self.loud-1)
            return
        late = self.now-self.turned < .3        # 上一下还没转完又转，叠在一起
        full = units*self.rate*loud*(6 if late else 1)
        self.unturned, self.turned = (self.unturned[0]+full, self.now+self.swing), self.now
        if not self.swing:
            self.yaw, self.unturned = wrap(self.yaw+full), (0., 0.)
        self.pitch += down*self.rate*.52*loud

    def swivel(self, right, down):
        """按住右键时转一下：.15 秒转完，连着转也一下不少。对着人时转不动，要转开一大下，过一会儿才松开他。"""
        loud, still = self.amplified(), self.left if self.now < self.left[2] else (0., 0., 0.)
        self.turned = self.now
        if not self.locked or abs(right*loud) >= 35:
            self.left = still[0]+right*loud, still[1]+down*loud, self.now+.15
            self.torn = self.now+.35 if self.locked else None

    def steer(self, step, guard):
        """一步两个单位，分成 120 个单位一片连着发：放大时只有头一片被放大。"""
        assert self.held in (None, 'w') and 0 < abs(step) <= 1600
        self.yaw = wrap(self.yaw+(2*step+(self.amplified()-1)*max(-120, min(120, 2*step)))*self.rate)

    def amplified(self):
        """玩家动过鼠标以后，游戏把单独的一下放大约 4.2 倍。"""
        if self.nudge is not None and self.now >= self.nudge:
            self.nudge, self.loud = None, len(turn_rate.CALM)
        return 4.2 if self.loud else 1

    # ---- 战斗 ----
    def combat(self, task, native, lease, journal, **options):
        assert self.page == 'fight' and options == {'untimed': True, 'lost_after': bounty.FIGHT_LOST, 'person': self}, (self.page, options)
        for _ in range(200):
            self.pass_time(.1)
            if self.acting():
                raise RuntimeError('检测到手动操作键盘或鼠标')
        self.rounds -= 1
        if not self.rounds:
            self.rounds, self.page = self.fights, 'beaten' if self.beaten else 'world'
            if self.caught:
                self.gold = [(self.caught.x+4, self.caught.y)]*self.caught.loot+self.things

    # ---- 读画面 ----
    def readers(self):
        def find_marker(frame, task=None, name='', kind=None):
            assert kind == PATROL
            mark = frame.mark
            return mark and NS(bearing=mark.bearing, rough=False, metres=mark.metres or (mark.seen if task else None))

        class Stillness:
            street = self

            def __init__(self):
                self.before = None

            def __call__(self, frame):
                before, self.before = self.before, frame.place
                return before == frame.place and not self.street.shade
        def turned(before, after):
            angle = wrap(after.place[2]-before.place[2])
            if self.freed and before.at-self.freed[1] < .3:     # 刚松开右键，镜头还在往后退，两张画面对得上，角度却是错的
                angle *= 2
            return None if self.dark or abs(angle) > turn_rate.FURTHEST else angle

        def moved(before, after):
            self.pass_time(.05)
            right, down = wrap(after.place[2]-before.place[2]), after.pitch-before.pitch
            return None if self.dark or abs(right) > 35 or abs(down) > 20 else (right, down)

        def find(frame):
            self.pass_time(.03)
            found = [one for one in frame.people if self.luck.random() >= self.unseen]
            if len(found) > 1:
                self.stages.append((self.now, '框出'))
            return found

        def ground(frame, t):
            (x, y, yaw), known = frame.place, frame.page == 'world' and not self.unmapped
            return (x, -y, yaw) if known else None
        clock = lambda: self.now
        pages = {'city': street_ui.CITY, 'affairs': street_ui.AFFAIRS, 'map': street_ui.MAP}
        shown = lambda name, point: lambda frame, *_: point if frame.page == name else None
        return (
            (turn_rate, dict(TURN=turn_rate.TurnRate(), turned=turned)),
            (people, dict(find=find, load=lambda: None)),
            (street_aim, dict(moved=moved, clues=lambda frame: frame.clues, cleared=lambda frame: frame.card)),
            (pc_ui, dict(read_pc=lambda frame, *_: NS(page={'world': HOME, 'menu': MENU}.get(frame.page)))),
            (bounty, dict(monotonic=clock)), (page_run, dict(monotonic=clock)),
            (bounty.street_vision, dict(watching=lambda frame: frame.watch)),
            (marker_walk, dict(find_marker=find_marker, Stillness=Stillness)),
            (street_map, dict(read=lambda frame: None)),
            (hunt, dict(monotonic=clock, find_marker=find_marker, Stillness=Stillness, hold_keys=self.hold, Ground=lambda: ground,
                        Eyes=partial(marker_walk.Eyes, clock=clock), read_ring=lambda frame: frame.ring, watching=lambda frame: frame.watch,
                        can_expose=lambda frame: frame.ready, targeted=lambda frame: frame.marked)),
            (hunt.combat, dict(run_combat=self.combat, _controller=lambda native, guard: None)),
            (hunt.fight_icon, dict(visible=lambda frame: frame.page == 'fight')),
            (street_ui, dict(mounted=lambda frame, task: False,
                             page=lambda frame, task: pages.get(frame.page), onward=lambda frame, task, here: (1000, 500),
                             ready=lambda frame, task, shown: frame.page == 'map' and self.panel == shown and self.now >= self.hazy,
                             balance=lambda frame, task, area=None: Balance(self.trips, self.cap) if frame.page == ('offer' if area else 'city') else None,
                             spot=lambda frame, task: self.panel if frame.page == 'map' else None,
                             tracked=lambda frame, task: self.panel == self.tracked if frame.page == 'map' and self.panel else None,
                             kind=lambda frame, task: frame.kind, loot=lambda frame, task: frame.loot,
                             offer=lambda frame, task: (self.price, self.button) if frame.page == 'offer' else None,
                             give_up=lambda frame, task: (777, 776) if frame.page == 'offer' else None,
                             receipt=lambda frame, task, coins: frame.told and coins == self.price*1000)),
            (ui, dict(confirm=shown('asked', (1131, 640)), nearer=shown('nearer', ((788, 642), (1130, 645))),
                      outcome=shown('beaten', (ui.BEATEN, (960, 985))), remaining=shown('fight', 1),
                      button=lambda frame, task, name: (1491, 989) if frame.page == 'map' and self.panel and name == ui.GOTO else None)))


HINT = '。如果打过希尔伯特旅馆，返回登录界面再进来试试'


def end(reason, walked, seen, caught, claimed=0, chosen=16, skipped=''):
    return f'{reason}。选了 {chosen} 个巡逻点，走到 {walked} 个，看到 {seen} 个可疑的人，抓到 {caught} 个，领奖 {claimed} 次{skipped}'


def wolf(spot, right=8., down=10., pace=(0., 0.), loot=True, hidden=False, kind='狼人', tall=1.65, framed=True, clues=(RED, PLAIN, PLAIN)):
    """巡逻点附近的一个伪装者。hidden：外圈会红，但人怎么也对不上，例如在屋里。framed 为 False：画面里框不出来，例如戴着大帽子。"""
    return NS(home=spot, x=spot.x+right, y=spot.y+down, pace=pace, loot=loot, hidden=hidden, kind=kind, tall=tall, framed=framed,
              clues=clues, guilty=True, post=False)


def passer(spot, right, down, pace=(0., 0.), tall=1.65, post=False):
    """普通路人。post：是个邮筒，框得出来，对不上。"""
    return NS(home=spot, x=spot.x+right, y=spot.y+down, pace=pace, hidden=False, tall=tall, framed=True, clues=(PLAIN,)*3,
              guilty=False, post=post)


@contextmanager
def stage(street):
    """把读画面和输入都换成 street 的，给出代替输入的对象。"""
    def frame(run):
        run.guard()
        seen = street.look()
        street.pass_time(street.lag)
        return seen
    with ExitStack() as patches:
        for owner, names in ((bounty.BountyRun, dict(frame=frame, guard=lambda run: street.check())), *street.readers()):
            for name, stub in names.items():
                patches.enter_context(patch.object(owner, name, stub))
        street.native = NS(size=SIZE, point=None, click_client=street.click, swipe=street.drag, send_reward_esc=street.esc,
                           run=street.run, activity_keys=street.keys, hotel_turn_step=street.steer, hotel_steer=street.steer, view_turn=street.turn,
                           _check_binding=lambda: None)
        yield street.native


class Records(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.journal = ActionJournal(Path(folder.name)/'daily-pending.json', Path(folder.name)/'estate-pending.txt')


@unittest.skipIf(hunt is None, '需要 NumPy 与 OpenCV')
class FlowTests(Records):
    def play(self, street, **config):
        self.info, self.said = {}, []
        task = NS(config=config, sleep=street.sleep, info_set=self.info.__setitem__, log_info=self.said.append,
                  executor=NS(feature_set=None))
        task.main_page = lambda frame, *_: pc_ui.read_pc(frame).page
        task.in_world = lambda frame, *_: frame.page == 'world'
        with stage(street) as native:
            try:
                return hunt.HuntRun(task, native, NS(), self.journal, hunt.settings(config), person=street).run()
            finally:
                self.assertEqual(street.swings, 0)      # 左键只在能揭发时按

    def test_from_the_street_to_the_reward(self):
        street = Street(wolf(SPOTS[0]))
        self.assertEqual(self.play(street, **{hunt.CLAIMS: 1}), end('已领到设定的次数', 1, 1, 1, 1))
        self.assertEqual((street.trips, street.visited, street.log.count('claim')), (242, [SPOTS[0]], 1))
        self.assertEqual(self.info[hunt.DONE], '1 个：狼人（福荣区）')
        self.assertEqual(self.info[hunt.CLAIMED], '1 次，花了 20 点空闲行程')
        self.assertFalse(self.journal.has_pending())

    def test_nothing_is_spent_unless_asked(self):
        street = Street(wolf(SPOTS[0]))
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))
        self.assertEqual((street.trips, street.log.count('f')), (262, 0))

    def test_an_empty_city_is_walked_once_around(self):
        street = Street(tracked=SPOTS[5])
        text = self.play(street)
        self.assertEqual(text, end('选的巡逻点走完一圈了', 16, 0, 0)+HINT)
        result = stop_outcome.hunt_result('自动刷狼人', text, self.info, stop_outcome.Run())
        self.assertEqual(result.kind, Kind.FINISHED)
        self.assertIn(HINT, result.brief())
        self.assertEqual(street.visited, list(SPOTS[5:]+SPOTS[:5]))
        self.assertLess(street.now, 45*60)

    def test_goes_on_to_the_next_one(self):
        street = Street(wolf(SPOTS[0]), wolf(SPOTS[2], -12, 3), wolf(SPOTS[3], 20, -20))
        self.assertEqual(self.play(street, **{hunt.LIMIT: 2}), end('已抓到设定的个数', 3, 2, 2))
        self.assertEqual(street.visited, list(SPOTS[:3]))
        self.assertEqual(self.info[hunt.DONE], '2 个：狼人（福荣区）、狼人（公司分部）')

    def test_the_kind_is_read_from_the_picture_not_from_the_map(self):
        for kind, name, result in (('女妖', '女妖（福荣区）', '：女妖（福荣区）'), (None, '可疑的人（福荣区）', '（在福荣区）')):
            self.play(Street(wolf(SPOTS[0], kind=kind)), **{hunt.LIMIT: 1})
            self.assertEqual((self.info[hunt.DONE], self.info['结果 · 抓捕']), ('1 个：'+name, '已完成：抓到第 1 个'+result))

    def test_a_walking_one_is_followed_even_when_reading_is_slow(self):
        for pace in ((1.2, 0.), (-.8, .8), (0., -1.2)):
            street = Street(wolf(SPOTS[0], 0, -12, pace=pace))
            street.lag, street.flicker = .3, .2
            self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1), pace)

    def look_around(self, wolves, crowd=(), **change):
        """站在街上按一次右键找人。人写成 (方向, 多远, 其他)。返回这条街和从开始到每一次对上人用了多少秒。"""
        street = Street()
        vars(street).update(change)
        for place, kind, who in (street.people, wolf, wolves), (street.crowd, passer, crowd):
            for angle, far, *more in who:
                place.append(kind(street, far*sin(radians(angle)), -far*cos(radians(angle)), **(more[0] if more else {})))
        with stage(street) as native:
            street.run = self.hunter(street, native)
            street.found = street.run.expose()
        self.assertEqual(street.swings, 0)
        return street, [at for at, step in street.stages if step == '对上']

    def test_the_ones_that_used_to_get_away_are_locked_within_seconds(self):
        """12-25 实机漏掉的：矮个子（准星从头顶上过去了）、走着的、就在身边的、尖角指偏了的；左右乱扫也太慢。"""
        for name, one, change, limit in (
                ('正前方', (8, 4), {}, 1), ('右边', (35, 4), {}, 1.5), ('被自己挡住', (-25, 4), {}, 1.5),
                ('矮', (15, 4, dict(tall=1.2)), {}, 1.5), ('小孩', (-10, 3.5, dict(tall=1.)), {}, 1.5),
                ('往右走', (12, 3.5, dict(pace=(1.3, 0.))), {}, 1.5), ('往左走', (25, 4, dict(pace=(-1.3, 0.))), {}, 1.5),
                ('朝这边走', (-15, 5, dict(pace=(.4, 1.2))), {}, 1.5), ('身边右侧', (60, 2), {}, 1.5), ('身后', (170, 2), {}, 3),
                ('身边左侧', (-80, 2), {}, 1.5), ('尖角偏右', (0, 4), dict(skew=25.), 1.5), ('尖角偏左', (10, 4), dict(skew=-25.), 1.5),
                ('戴大帽子框不出来', (18, 4, dict(framed=False)), dict(skew=8.), 2.5), ('常常漏掉', (20, 4), dict(unseen=.3), 2.5),
                ('还有六米', (10, 6), {}, 2), ('往前走着，还有五米', (0, 5, dict(pace=(0., -1.))), {}, 3)):
            with self.subTest(name):
                street, locks = self.look_around([one], **change)
                self.assertTrue(street.found)
                self.assertEqual(len(locks), 1)
                self.assertLess(locks[0], limit)

    def test_passers_by_are_let_go_after_two_white_clues(self):
        """路人也会对上：两条线索是白字就松开，转向下一个，不等 6 秒，也不会一按下又对上他。"""
        for name, wolves, crowd, change in (
                ('挡在前面', (20, 6), [(5, 5), (38, 5.5)], dict(skew=-12.)), ('走着的', (20, 6), [(5, 5, dict(pace=(1.2, 0.)))], dict(skew=-12.)),
                ('都在身边', (120, 2.4), [(20, 1.8), (-60, 2.5)], {}), ('转过去的路上', (38, 6), [(8, 5), (22, 5.5)], dict(skew=8.)),
                ('一群', (20, 6), [(-5, 6), (8, 5), (33, 5), (45, 6), (12, 9)], dict(skew=-10.)),
                ('红字出在第二条', (20, 6, dict(clues=(PLAIN, RED, PLAIN))), [(5, 5)], dict(skew=-12.))):
            with self.subTest(name):
                street, locks = self.look_around([wolves], crowd, **change)
                self.assertIs(street.found, True)
                self.assertLessEqual(len(locks), len(crowd)+1)
                freed = [at for at, step in street.stages if step in ('松开', '转开')]
                for at, off, on in zip(locks, freed, locks[1:]):
                    self.assertLess(off-at, 1.4)
                    self.assertLess(on-off, 1.5)

    def test_the_prompt_is_answered_at_once(self):
        """12-26 实机：「揭发」出现后又等了半秒，他正好走出范围，白等了四秒。"""
        street, locks = self.look_around([(20, 3)], grip=4.5)
        self.assertTrue(street.found)
        self.assertEqual(len(locks), 1)

    def test_one_seen_with_a_red_clue_is_aimed_at_again_when_he_is_lost(self):
        """12-26 实机：冒出红字以后又丢了，却当他已经看过，转去看别人。"""
        street, locks = self.look_around([(20, 3.5)], [(50, 2.5), (80, 2)], breaks=1, skew=20.)
        self.assertTrue(street.found)
        self.assertEqual(len(locks), 2)

    def test_a_letter_box_is_not_waited_for(self):
        street, locks = self.look_around([(20, 6)], [(6, 4, dict(post=True))], skew=-10.)
        self.assertTrue(street.found)
        self.assertLess(locks[0], 2.5)

    def test_the_turn_is_measured_on_the_picture_whatever_the_settings(self):
        """按住右键时转得快慢各人不同，也可能忽然变：看景物挪了多少来量，人自己在走也不会算错，不会甩出去一大圈。"""
        for aim in (.4, 1, 2, 4.2):
            for pace in ((0., 0.), (1.2, 0.), (-1., -.6)):
                with self.subTest(aim=aim, pace=pace):
                    street, locks = self.look_around([(30, 4, dict(pace=pace))], aim=aim, dive=.52*aim)
                    self.assertTrue(street.found)
                    self.assertLess(locks[0], 3 if aim == 1 else 5)
                    self.assertLess(max(abs(right)*street.rate*aim for _, right, _ in street.observed), 80)

    def test_the_rate_of_the_aim_does_not_follow_the_other_one(self):
        """12-26 实机：平时的转角一次量错了三倍，按着右键也跟着转过头。量过以后两边各记各的。"""
        for wrong in 3, .3:
            street = Street()
            street.people.append(wolf(street, 2., -3., hidden=True))
            with self.subTest(wrong), stage(street) as native:
                run = self.hunter(street, native)
                self.assertFalse(run.expose())
                street.people[0].hidden, turn_rate.TURN.value, street.yaw = False, street.rate*wrong, 0.
                street.observed.clear()
                self.assertTrue(run.expose())
                self.assertLess(sum(abs(right)*street.rate for _, right, _ in street.observed), 60)

    def test_the_view_has_settled_before_the_next_turn_is_measured(self):
        """12-26 实机：松开右键镜头还在往后退，这时量转角量错了三倍，接下来每一下都转过头，还要重新核对四秒。"""
        street = Street()
        street.people.append(wolf(street, 2., -3., hidden=True))
        with stage(street) as native:
            run = self.hunter(street, native)
            run.turn(10)
            self.assertFalse(run.expose())
            run.turn(10)
            self.assertAlmostEqual(turn_rate.TURN.value, street.rate)

    def test_the_chase_goes_on_until_the_game_can_lock_on_him(self):
        """外圈七米就换成大尖角，游戏却只认约 4 米以内的人：走到跟前再按右键。"""
        for pace in ((0., 0.), (0., -1.2), (1., .5)):
            street, far, begin = Street(tracked=SPOTS[0]), [], street_aim.Aim.begin
            street.people.append(wolf(street, 5., -14., pace=pace))

            def look(aim, ring):
                far.append(hypot(street.people[0].x-street.x, street.people[0].y-street.y))
                return begin(aim, ring)
            with self.subTest(pace), stage(street) as native:
                run = self.hunter(street, native)
                with patch.object(street_aim.Aim, 'begin', look):
                    self.assertTrue(run.catch(SPOTS[0]))
                self.assertEqual(len(far), 1)
                self.assertLess(far[0], 5)

    def test_the_only_one_in_sight_is_not_followed_when_the_pointer_shows_elsewhere(self):
        """12-26 实机：尖角指着左边，却跟着右边唯一框得出来的路人走了一秒多；人就在身后，却朝前面 5 米的路人走了两秒。"""
        for one, other in ((-25, 5), (8, 6.3, dict(pace=(.3, -1.2)))), ((175, .9), (0, 4.5)):
            with self.subTest(one):
                street, locks = self.look_around([one], [other])
                self.assertTrue(street.found)
                self.assertEqual(len(locks), 1)
                self.assertLess(locks[0], 3)

    def test_one_a_little_too_far_is_walked_up_to_without_letting_go(self):
        """游戏只认约 4 米以内的人：准星已经在他身上也对不上，就按着右键朝他走。"""
        street, locks = self.look_around([(10, 6)])
        self.assertTrue(street.found)
        self.assertEqual([step for _, step in street.stages if step == '按下'], ['按下'])
        self.assertGreater(hypot(street.x-street.tracked.x-500, street.y-street.tracked.y-500), 1)

    def test_a_passer_by_is_left_with_the_button_held(self):
        street, locks = self.look_around([(120, 2.4)], [(20, 1.8), (-60, 2.5)])
        self.assertTrue(street.found)
        self.assertEqual(len(locks), 3)
        self.assertEqual([step for _, step in street.stages if step in ('按下', '转开')], ['按下', '按下', '转开'])      # 头一个时还没量过转角，不敢一下转那么多

    def test_a_tip_lost_against_the_leaves_does_not_stop_the_walk(self):
        """12-26 实机：人还在七米外，尖角压在红叶上认不出来，就当成到了身边，停下来白找了两次。"""
        street, far = Street(tracked=SPOTS[0]), []
        street.leaves = .5
        real = street_aim.Aim.begin

        def begin(aim, ring):
            far.append(hypot(street.people[0].x-street.x, street.people[0].y-street.y))
            return real(aim, ring)
        with stage(street) as native:
            run = self.hunter(street, native)
            self.assertFalse(run.alarmed(run.frame()))
            street.people.append(wolf(street, 9., -15.))
            with patch.object(street_aim.Aim, 'begin', begin):
                self.assertTrue(run.catch(SPOTS[0]))
        self.assertLess(max(far), 7.5)

    def test_the_view_is_level_again_when_nobody_was_there(self):
        street, locks = self.look_around([(15, 4, dict(tall=1.2, hidden=True))])
        self.assertFalse(street.found or locks)
        self.assertAlmostEqual(street.pitch, 0, delta=1)
        self.assertGreater(max(down for *_, down in street.observed), 0)
        self.assertLess(street.now, hunt.LOOK+2)

    def test_the_view_is_level_again_after_the_last_passer_by(self):
        """对着最后一个路人松开右键，没有人可看了：松开以后也要转平，不然接着低着头走。"""
        street, locks = self.look_around([(8, 5, dict(hidden=True))], [(8, 2.2, dict(tall=1.1)), (-2, 2.6, dict(tall=1.1)), (20, 2.4, dict(tall=1.1))])
        self.assertFalse(street.found)
        self.assertTrue(locks)
        self.assertAlmostEqual(street.pitch, 0, delta=1.5)

    def test_first_walk_to_a_patrol_point_uses_the_measurement(self):
        street = Street(wolf(SPOTS[0]))
        street.rate *= 4.2
        gains = []

        real = hunt.HuntRun.checked

        def checked(run, *args):
            gains.append(turn_rate.TURN.value)
            return real(run, *args)
        with patch.object(turn_rate, 'measure', wraps=turn_rate.measure) as measure, patch.object(hunt.HuntRun, 'checked', checked):
            self.play(street, **{hunt.LIMIT: 1})
        self.assertAlmostEqual(gains[0], street.rate)
        self.assertEqual(measure.call_count, 1)

    def hunter(self, street, native):
        task = NS(sleep=street.sleep, info_set=lambda *_: None, log_info=lambda *_: None, executor=NS(feature_set=None),
                  main_page=lambda frame, *_: pc_ui.read_pc(frame).page, in_world=lambda frame, *_: frame.page == 'world')
        return hunt.HuntRun(task, native, NS(), self.journal, hunt.settings({}), person=street)

    def test_every_walk_to_a_patrol_point_checks_the_turn_once(self):
        street = Street()
        with stage(street) as native, patch.object(turn_rate, 'ready', wraps=turn_rate.ready) as ready:
            run = self.hunter(street, native)
            for walks in (1, 2):
                street.x, street.y = SPOTS[0].x+30, SPOTS[0].y-60
                self.assertIsNotNone(run.approach(SPOTS[0].reach))
                self.assertEqual(ready.call_count, walks)

    def test_get_off_before_walking_and_after_a_late_jump(self):
        street = Street()
        street.x, street.y = street.tracked.x, street.tracked.y+60
        riding, events = True, []

        def keys(keys, seconds, guard, release_when=None):
            nonlocal riding
            if keys == ('v',):
                self.assertEqual((street.held, seconds, release_when), (None, .06, None))
                guard()
                self.assertTrue(riding)
                events.append('下马')
                riding = False
                return
            self.assertFalse(riding)
            if keys == ('space',):
                self.assertGreater(street.now, 3)
                events.append('跳')
                riding = True
                street.walls.clear()
            street.keys(keys, seconds, guard, release_when)

        x, y = street.x, street.y       # 四面有墙，只能跳出去
        street.walls = [(x-6, y-21, x+6, y-20), (x-6, y-20, x-4, y+4), (x+4, y-20, x+6, y+4), (x-6, y+3, x+6, y+4)]
        with stage(street) as native, patch.object(street_ui, 'mounted', lambda *_: riding):
            native.activity_keys = keys
            self.assertEqual(self.hunter(street, native).approach(12), 0)
        self.assertEqual(events, ['下马', '跳', '下马'])
        self.assertIsNone(street.held)

    def test_get_off_stops_if_both_presses_fail(self):
        street = Street()
        pressed = []
        with stage(street) as native, patch.object(street_ui, 'mounted', lambda *_: True):
            native.activity_keys = lambda keys, seconds, guard: pressed.append((keys, seconds))
            with self.assertRaisesRegex(RuntimeError, '骑着马下不来，已停下'):
                self.hunter(street, native).approach(12)
        self.assertEqual(set(pressed), {(('v',), .06)})
        self.assertIn(len(pressed), range(5, 10))       # 约十二秒，每一秒半按一次

    def test_get_off_does_not_press_again_on_an_unknown_page(self):
        street = Street()
        pressed = []
        def press(keys, seconds, guard):
            pressed.append(keys)
            street.page = 'menu'
        with stage(street) as native, patch.object(street_ui, 'mounted', lambda *_: True):
            native.activity_keys = press
            with self.assertRaisesRegex(RuntimeError, '骑着马下不来，已停下'):
                self.hunter(street, native).approach(12)
        self.assertEqual(pressed, [('v',)])

    def test_a_moved_mouse_is_noticed_and_made_good(self):
        """玩家动过鼠标，下一次转会转过头：看得出真的转了多少，大转补回来；再下一次转之前先让游戏恢复、重新量。"""
        for degrees in (5, -12, 20, 25, 26, -80, 180):
            street = Street()
            with self.subTest(degrees), stage(street) as native:
                run = self.hunter(street, native)
                run.turn(10)
                street.loud, start = 8, street.yaw
                run.turn(degrees)
                louder = 1 if abs(degrees) > 25 else 4.2
                self.assertAlmostEqual(wrap(street.yaw-start-degrees*louder), 0, delta=.2)
                self.assertAlmostEqual(turn_rate.TURN.value, street.rate*louder, places=4)      # 记下了，重新量不成时就照这个转
                start = street.yaw
                run.turn(-10)
                self.assertAlmostEqual(wrap(street.yaw-start), -10, delta=.1)
                self.assertAlmostEqual(turn_rate.TURN.value, street.rate)

    def test_a_rate_settled_before_needs_no_new_check(self):
        """30 帧时比例在两种之间变来变去：转完看出变成了量定过的另一种，就照它转，不停下来恢复。"""
        for degrees in (5, 20):
            street = Street()
            with self.subTest(degrees), stage(street) as native, patch.object(turn_rate, 'ready', wraps=turn_rate.ready) as ready:
                run = self.hunter(street, native)
                run.turn(10)
                turn_rate.TURN.settled = [street.rate, 4.2*street.rate]
                street.loud, start = 8, street.yaw
                run.turn(degrees)
                run.turn(-10)
                self.assertAlmostEqual(wrap(street.yaw-start), degrees*4.2-10, delta=.2)
                self.assertEqual((ready.call_count, street.loud), (1, 8))

    def test_the_direction_is_read_after_the_turn_is_checked(self):
        """核对转角要一两秒，人会走开：先核对，再看他在哪边。"""
        street = Street()
        street.people.append(wolf(street, 0, -10, pace=(1.2, 0.)))
        with stage(street) as native:
            self.hunter(street, native).face()
        self.assertLess(abs(street.bearing(street.people[0].x, street.people[0].y)), 8)

    def test_a_mouse_moved_at_any_moment_does_not_spoil_the_hunt(self):
        whole = Street(wolf(SPOTS[0]))
        self.play(whole, **{hunt.LIMIT: 1})
        for nudge in np.linspace(0, whole.now-22, 30):
            street = Street(wolf(SPOTS[0]))
            street.nudge = nudge
            with self.subTest(nudge=nudge):
                self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))

    def test_the_hunt_goes_on_when_nothing_can_be_compared(self):
        """认不出大世界、偶尔一张认不出、夜里两张画面对不上：照原来的比例转，不因此停下。"""
        real, luck = hunt.HuntRun.picture, Random(1)
        for name, picture, dark in (('都认不出', lambda run: None, False), ('时好时坏', lambda run: luck.choice((None, real(run))), False),
                                    ('对不上', real, True)):
            street = Street(wolf(SPOTS[0]))
            street.dark = dark
            with (self.subTest(name), patch.object(hunt.HuntRun, 'picture', picture),
                  patch.object(turn_rate, 'measure', wraps=turn_rate.measure) as measure,
                  patch.object(hunt.HuntRun, 'approach', autospec=True, side_effect=hunt.HuntRun.approach) as walks):
                self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))
                if dark:            # 比不出来就不再每转一下都量，下次出发时才再试
                    self.assertLessEqual(measure.call_count, walks.call_count)

    def test_no_turn_while_the_world_is_not_on_the_screen(self):
        for degrees in (10, 90):
            street = Street(page='menu')
            with self.subTest(degrees), stage(street) as native:
                run = self.hunter(street, native)
                run.turn(degrees)
                self.assertEqual((street.yaw, run.sure), (0, None))
                street.page = 'world'
                run.turn(degrees)
                self.assertAlmostEqual(street.yaw, degrees, delta=.2)

    def test_one_right_here_is_caught_before_the_map_is_opened(self):
        for right, down in ((9, 0), (0, 5), (-1, 1), (0, -15)):
            street = Street(tracked=SPOTS[0])
            street.people.append(wolf(street, right, down))
            self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 0, 1, 1), (right, down))
            self.assertEqual((street.log, self.info[hunt.DONE]), ([], '1 个：狼人（身边）'))

    def test_the_next_one_close_by_comes_before_the_map(self):
        street = Street(wolf(SPOTS[0], loot=False), wolf(SPOTS[0], 14, 18, loot=False))
        self.assertEqual(self.play(street, **{hunt.LIMIT: 2}), end('已抓到设定的个数', 1, 2, 2))
        self.assertEqual((street.visited, self.info[hunt.DONE]), ([SPOTS[0]], '2 个：狼人（福荣区）、狼人（身边）'))

    def test_only_the_chosen_spots_are_visited(self):
        street = Street(tracked=SPOTS[5])
        self.assertEqual(self.play(street, **{hunt.WHERE: [str(SPOTS[2]), str(SPOTS[9])]}), end('选的巡逻点走完一圈了', 2, 0, 0, chosen=2)+HINT)
        self.assertEqual(street.visited, [SPOTS[9], SPOTS[2]])

    def test_no_login_hint_for_one_visit_or_someone_seen_but_not_caught(self):
        chosen = {hunt.WHERE: list(map(str, SPOTS[:2]))}
        street = Street()
        street.deaf = {SPOTS[1]}
        self.assertNotIn('返回登录界面', self.play(street, **chosen))
        street = Street(wolf(SPOTS[0], hidden=True))
        text = self.play(street, **chosen)
        self.assertIn('走到 2 个，看到 1 个可疑的人，抓到 0 个', text)
        self.assertNotIn('返回登录界面', text)

    def test_settings_that_make_no_sense_fall_back_to_the_defaults(self):
        for config in ({}, {hunt.LIMIT: None, hunt.CLAIMS: '3', hunt.WHERE: None}, {hunt.LIMIT: True, hunt.WHERE: ['海边的狼人']}):
            self.assertEqual(hunt.settings(config), hunt.Plan(3, 0, SPOTS))
        self.assertEqual(hunt.settings({hunt.LIMIT: -1, hunt.CLAIMS: 2, hunt.WHERE: ['福荣区的狼人']}), hunt.Plan(0, 2, SPOTS[:1]))

    def test_nobody_is_exposed_when_the_reticle_is_no_longer_on_them(self):
        street = Street(wolf(SPOTS[0]))
        street.slips = True
        self.assertEqual(self.play(street, **{hunt.WHERE: ['福荣区的狼人']}), end('选的巡逻点走完一圈了', 1, 1, 0, chosen=1))
        self.assertEqual((street.caught, street.swings), (None, 0))

    def test_the_click_also_works_right_after_letting_go(self):
        street = Street(wolf(SPOTS[0]))
        street.stiff = True
        with patch.object(hunt, 'TRIES', 1):
            self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))

    def test_one_that_walks_on_after_being_exposed_is_exposed_again(self):
        street = Street(wolf(SPOTS[0], pace=(1.2, 0.)))
        street.unmarked = 1
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))

    def test_one_that_got_away_is_looked_for_once_more(self):
        street = Street(wolf(SPOTS[0], hidden=True))
        street.flees = True
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))
        self.assertFalse(street.flees)

    def test_other_enemies_on_the_way_are_fought_first(self):
        for rounds in (1, 2):               # 一场打完，或还要再打一场
            street = Street(wolf(SPOTS[0]))
            street.ambush, street.rounds = 15., rounds
            self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1), rounds)
            self.assertIsNone(street.ambush)
        street = Street(tracked=SPOTS[0])
        street.ambush = 30.
        self.assertEqual(self.play(street, **{hunt.WHERE: [str(SPOTS[0])]}), end('选的巡逻点走完一圈了', 1, 0, 0, chosen=1))
        self.assertIsNone(street.ambush)

    def test_walks_from_here_when_that_is_nearer_than_the_teleport(self):
        for tracked in SPOTS[:2]:           # 已经在追踪它，或还在追踪别的
            street = Street(wolf(SPOTS[0]), tracked=tracked)
            street.x, street.y, street.near_already = SPOTS[0].x+60, SPOTS[0].y+60, True
            self.assertEqual(self.play(street, **{hunt.LIMIT: 1, hunt.WHERE: [str(SPOTS[0])]}),
                             end('已抓到设定的个数', 1, 1, 1, chosen=1))
            self.assertEqual((street.log.count('cancel'), street.log.count('track')), (1, tracked != SPOTS[0]))

    def test_a_lock_that_is_lost_again_is_searched_for_at_once(self):
        street = Street(wolf(SPOTS[0]))
        street.breaks = 2
        with patch.object(hunt, 'TRIES', 1):
            self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))

    def test_the_player_takes_over_at_any_moment(self):
        whole = Street(wolf(SPOTS[0]))
        self.play(whole, **{hunt.LIMIT: 1})
        for taken in np.linspace(0, whole.now-1, 60):
            street = Street(wolf(SPOTS[0]))
            street.taken = taken
            with self.subTest(taken=taken), self.assertRaisesRegex(RuntimeError, '检测到手动操作键盘或鼠标'):
                self.play(street, **{hunt.LIMIT: 1})
            self.assertIsNone(street.held)
            self.assertLess(street.now, taken+1.5)

    def test_keys_are_let_go_the_moment_the_window_is_lost(self):
        whole = Street(wolf(SPOTS[0]))
        self.play(whole, **{hunt.LIMIT: 1})
        for away in np.linspace(0, whole.now-22, 60):       # 最后 20 秒在打，那段由战斗自己管
            street = Street(wolf(SPOTS[0]))
            street.away = away
            with self.subTest(away=away), self.assertRaisesRegex(RuntimeError, '所选窗口不在前台'):
                self.play(street, **{hunt.LIMIT: 1})
            self.assertIsNone(street.held)

    def test_one_that_cannot_be_reached_is_given_up(self):
        street = Street(wolf(SPOTS[0], hidden=True), wolf(SPOTS[1]))
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 2, 2, 1))
        self.assertEqual(street.visited, list(SPOTS[:2]))

    def test_the_way_around_a_house(self):
        street = Street(wolf(SPOTS[0]))
        street.walls = [(SPOTS[0].x+5, SPOTS[0].y-30, SPOTS[0].x+35, SPOTS[0].y-20)]
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))

    def test_jump_checks_the_current_picture_and_the_player_before_turning_or_pressing_space(self):
        street = Street()
        with stage(street) as native:
            run = self.hunter(street, native)
            for page, watch in (('menu', None), ('world', AIM), ('world', LOCK)):
                with self.assertRaisesRegex(RuntimeError, '大世界画面'):
                    run.jump(NS(page=page, watch=watch), 25)
            street.taken = street.now
            with self.assertRaisesRegex(RuntimeError, '手动操作'):
                run.jump(NS(page='world', watch=None), 25)
            self.assertNotIn('space', street.log)

    def test_terrace_without_metres_jumps_twice_then_routes_around(self):
        # 16:47:32 起。图标在外圈，镜头在动，位置没变。定位中间漏读几张。
        places = [(3.910, -4.661, 111.5), (3.883, -4.661, 112.), (3.911, -4.655, 111.5),
                  (3.883, -4.658, 112.), (3.908, -4.646, 111.5)]
        for hint in (True, False):
            street = Street()
            street.shade = True
            street.go = lambda _: None
            street.mark = lambda: NS(bearing=53.130, metres=None, seen=None)
            reads, jumps, blocked = [], [], []

            def ground(frame, now):
                if .5 < now < 1.1:
                    return None
                return places[round(now*10) % len(places)]

            def plan(grid, bearing, far, stops):
                if stops:
                    blocked.append(stops)
                return street_map.Route(0, 40, 1, ())

            def log(note):
                if note == '被挡住，跳一下':
                    jumps.append(street.now)

            with (stage(street) as native, patch.object(hunt, 'Ground', lambda: ground), patch.object(street_map, 'plan', plan),
                  patch.object(street_ui, 'can_climb', lambda frame, task: reads.append(street.now) or hint)):
                run = self.hunter(street, native)
                run.task.log_info = log
                run.check_turn = lambda: None
                run.alarmed = lambda frame: street.now > 9
                run.approach(78)
            self.assertEqual(len(jumps), 2)
            self.assertEqual(len(reads), 1)
            self.assertLess(reads[0], 3)
            if hint:
                self.assertEqual(reads, jumps[:1])
            else:
                # 没有翻越提示，左右都试过、后退也走不动，才照原来的办法跳。
                self.assertGreaterEqual(jumps[0]-reads[0], 1.1)
                self.assertLess(jumps[0]-reads[0], 2)
            self.assertTrue(blocked)
            self.assertIsNone(street.held)

    def test_search_and_chase_see_a_stop_even_when_the_picture_moves(self):
        for phase in ('ahead', 'along', 'follow', 'approach_by_mark'):
            street = Street()
            street.go = lambda _: None
            street.shade = True
            street.mark = lambda: NS(bearing=wrap(-hunt.BROAD-street.yaw), metres=None, seen=60)
            jumps, walking = [], []

            def keys(keys, seconds, guard, release_when=None):
                if keys == ('w',):
                    walking.append(street.now)
                street.keys(keys, seconds, guard, release_when)

            with stage(street) as native:
                native.activity_keys = keys
                run = self.hunter(street, native)
                run.task.log_info = lambda note: jumps.append(street.now) if note == '被挡住，跳一下' else None
                if phase == 'ahead':
                    self.assertTrue(run.ahead(6))
                elif phase == 'along':
                    run.along(1, 8)
                elif phase == 'approach_by_mark':
                    street.unmapped = True
                    street.yaw = -hunt.BROAD
                    run.alarmed = lambda frame: len(jumps) == 2 or street.now > 12
                    run.approach_by_mark(12)
                else:
                    run.ring = lambda frame: Ring(RED, FAR, wrap(-street.yaw))
                    run.follow(RED, lambda frame, ring: street.now >= 8)
            self.assertEqual(len(jumps), 2, phase)
            self.assertLess(jumps[0]-walking[0], 3.3, phase)
            self.assertIsNone(street.held)

    def test_an_occasional_missing_position_does_not_restart_the_search_timer(self):
        street = Street()
        street.shade = True
        street.go = lambda _: None
        cycle = iter([0., .02, .01, None, None]*12)

        def ground(frame, now):
            x = next(cycle)
            return (x, 0., 0.) if x is not None else None

        with stage(street) as native, patch.object(hunt, 'Ground', lambda: ground):
            self.assertTrue(self.hunter(street, native).ahead(6))
        self.assertEqual(street.log.count('space'), 2)

    def test_slow_progress_while_the_arrow_still_says_far_does_not_start_a_detour(self):
        street = Street()
        street.go = lambda far: setattr(street, 'y', street.y-far*.6/SPEED)
        with stage(street) as native:
            run = self.hunter(street, native)
            run.face = lambda color: None
            run.ring = lambda frame: Ring(RED, FAR, wrap(-street.yaw))
            run.follow(RED, lambda frame, ring: street.now >= 9)
        self.assertEqual(street.yaw, 0)
        self.assertNotIn('space', street.log)

    def test_search_does_not_jump_near_a_marker_or_on_slow_stairs(self):
        for metres, speed in ((5, 0.), (40, .6)):
            street = Street()
            street.go = lambda far: setattr(street, 'y', street.y-far*speed/SPEED)
            street.mark = lambda: NS(bearing=0., metres=metres, seen=None)
            with stage(street) as native:
                self.assertEqual(self.hunter(street, native).ahead(6), not speed)
            self.assertNotIn('space', street.log)

    def test_circling_uses_the_map_instead_of_the_fixed_step_distance_for_jumps(self):
        # 日志里绕圈时总显示 20 米。外圈图标只有方向，进圈后则有实测距离。
        for metres, count in ((None, 2), (5, 0)):
            street = Street()
            street.go = lambda _: None
            street.mark = lambda: NS(bearing=wrap(-hunt.BROAD-street.yaw), metres=metres, seen=None)
            with stage(street) as native:
                self.hunter(street, native).along(1, 20)
                self.assertEqual(street.log.count('space'), count)
                self.assertIsNone(street.held)

    def test_the_minimap_route_jumps_before_walking_around_with_a_climb_prompt(self):
        spot = SPOTS[0]
        street = Street(tracked=spot)
        street.x, street.y = spot.x, spot.y-90
        street.walls = [(spot.x-6, spot.y-60, spot.x+6, spot.y-50)]
        with stage(street) as native, patch.object(street_ui, 'can_climb', lambda *_: True):
            run = self.hunter(street, native)
            notes = []
            run.task.log_info = notes.append
            self.assertEqual(run.approach(spot.reach), 0)
            self.assertEqual(notes[:4], ['小地图看不清，直接朝目标走', '被挡住，跳一下', '被挡住，跳一下', '这里过不去，换条路'])
            self.assertEqual(street.log.count('space'), 2)
            self.assertIsNone(street.held)

    def test_map_steers_while_holding_w_and_falls_back_on_the_next_bad_picture(self):
        street = Street()
        street.x, street.y = street.tracked.x, street.tracked.y+60
        turns, notes, frames = [], [], []

        def read(frame):
            self.assertIs(frame, street.latest)
            frames.append(frame.at)
            return len(frames) in (2, 3)

        def look():
            street.latest = original()
            return street.latest

        def turn(units, guard):
            turns.append((street.held, units*street.rate))
            street.turn(units, guard)

        original, street.look = street.look, look
        with stage(street) as native, patch.object(street_map, 'read', read), patch.object(
                street_map, 'plan', lambda grid, *args: street_map.Route(28, 60, 1, ()) if grid else None):
            run = self.hunter(street, native)
            native.view_turn, run.task.log_info = turn, notes.append
            run.check_turn = lambda: None
            self.assertEqual(run.approach(12), 0)
            self.assertEqual(turns[0][0], 'w')
            self.assertAlmostEqual(turns[0][1], 28, delta=.1)
            self.assertIsNone(turns[2][0])         # 转回去超过 45 度，先松开 W
            self.assertEqual(notes, ['小地图看不清，直接朝目标走', '照小地图绕开房子', '小地图看不清，直接朝目标走'])
            self.assertIsNone(street.held)

    def test_route_stops_for_an_unknown_page_or_takeover_during_reading(self):
        for reason in ('大世界画面', '手动操作', 'F10'):
            street = Street()
            street.x, street.y = street.tracked.x, street.tracked.y+60

            def stop():
                raise RuntimeError('F10')

            def read(frame):
                if street.held:
                    if reason == '大世界画面':
                        street.page = 'menu'
                    elif reason == '手动操作':
                        street.taken = street.now
                    else:
                        street.check = stop

            with stage(street) as native, patch.object(street_map, 'read', read):
                run = self.hunter(street, native)
                with self.assertRaisesRegex(RuntimeError, reason):
                    run.approach(12)
                self.assertIsNone(street.held)

    def test_a_picture_that_is_not_the_street_only_releases_w(self):
        street = Street()
        street.x, street.y = street.tracked.x, street.tracked.y+60
        original, held, gone = street.look, [], []

        def look():
            frame = original()
            if street.held and not gone:
                gone.append(street.now)
            if gone and street.now-gone[0] < .5:
                frame.page = None
                held.append(street.held)
            return frame

        street.look = look
        with stage(street) as native:
            self.assertEqual(self.hunter(street, native).approach(12), 0)
        self.assertEqual(held[0], 'w')
        self.assertEqual(set(held[1:]), {None})     # 先松开 W，看清了再接着走
        self.assertIsNone(street.held)

    def test_lost_marker_releases_w_before_checking_again_and_cancels_the_second_jump(self):
        street = Street()
        street.x, street.y = street.tracked.x, street.tracked.y+60
        street.go = lambda far: None
        seen, mark = [], street.mark

        def lost():
            if 'space' not in street.log:
                return mark()
            street.unmapped = True              # 标记和位置都没了才停下看
            seen.append(street.held)

        street.mark = lost
        with stage(street) as native:
            self.assertIsNone(self.hunter(street, native).approach(12))
        self.assertEqual(street.log.count('space'), 1)
        self.assertEqual(seen[0], 'w')
        self.assertEqual(set(seen[1:]), {None})

    def test_no_map_steering_or_jump_in_the_last_five_metres(self):
        street = Street()
        street.mark = lambda: NS(bearing=90, metres=5, seen=5)
        with stage(street) as native, patch.object(street_map, 'read', lambda frame: self.fail('已经到达')):
            self.assertEqual(self.hunter(street, native).approach(12), 0)
            self.assertNotIn('space', street.log)
            self.assertIsNone(street.held)

    def test_nobody_near_a_spot_in_the_middle_of_a_block_means_the_next_one(self):
        """走到了没看到人，沿来路退回去一段再回来，就去下一个点，不绕着房子转。"""
        spot = SPOTS[2]
        street = Street(tracked=spot)
        street.walls = [(spot.x-45, spot.y-35, spot.x+45, spot.y+35)]
        said = []
        with patch.object(hunt.HuntRun, 'say', autospec=True, side_effect=lambda run, text: said.append((street.now, text))):
            self.assertEqual(self.play(street, **{hunt.WHERE: [str(spot)]}), end('选的巡逻点走完一圈了', 1, 0, 0, chosen=1))
        near, = (at for at, text in said if text.endswith('附近找'))
        self.assertLess(street.now-near, 45)

    def test_a_long_row_of_houses_on_the_way(self):
        street = Street(wolf(SPOTS[0]), land=(0., -90.))
        street.walls = [(SPOTS[0].x-60, SPOTS[0].y-60, SPOTS[0].x+60, SPOTS[0].y-50)]
        street.unmapped = True
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))
        with patch.object(hunt.HuntRun, 'along', lambda run, side, until: run.task.sleep(9)):
            street = Street(wolf(SPOTS[0]), land=(0., -90.))
            street.walls = [(SPOTS[0].x-60, SPOTS[0].y-60, SPOTS[0].x+60, SPOTS[0].y-50)]
            street.unmapped = True
            self.assertIn('没走到', self.play(street, **{hunt.WHERE: [str(SPOTS[0])]}))

    def arrive(self, *walls, land=(0., -90.), spot=SPOTS[0], **odd):
        """只走到巡逻点，返回 (离它还有几米, 用了多少秒)。墙的位置从巡逻点算起。
        和 12-25 实录里一样：树影一直在晃，看懂一张画面要四分之一秒，视角也要这么久才转到位。"""
        street = Street(tracked=spot, land=land)
        street.lag = street.swing = .25
        street.walls = [(spot.x+left, spot.y+top, spot.x+right, spot.y+bottom) for left, top, right, bottom in walls]
        street.x, street.y, street.shade = spot.x+land[0], spot.y+land[1], True
        vars(street).update(odd)
        with stage(street) as native:
            return self.hunter(street, native).approach(spot.reach), street.now

    def test_nothing_in_the_way_takes_no_longer_than_walking_there(self):
        for land in (0., -90.), (60., 20.), (-40., 70.):
            metres, seconds = self.arrive(land=land)
            self.assertEqual(metres, 0)
            self.assertLess(seconds, hypot(*land)/SPEED+3)

    def test_out_of_a_dead_end_without_trying_the_same_wall_again_and_again(self):
        """12-25 教堂北区：走进房子和石栏杆之间的死胡同，里面来回撞了一分多钟。出口在来的那边。"""
        corner = (-50., -4., -32., -2.), (-34., -4., -32., 4.), (-50., 2., -32., 4.)
        alley = (90., -20., 120., -3.), (90., 3., 120., 20.), (88., -20., 91., 20.)     # 离标记两百米的一条深巷子
        for land, walls, gain, limit in (((-80., 0.), corner, 1, 65), ((200., 0.), alley, 1, 135), ((200., 0.), alley, 2, 135),
                                         ((-80., 0.), corner, .2, 95)):     # 镜头灵敏度最低时，掉一次头要分八下
            with self.subTest(land=land, gain=gain):
                metres, seconds = self.arrive(*walls, land=land, yaw=90, rate=gain*turn_rate.START)
                self.assertEqual(metres, 0)
                self.assertLess(seconds, limit)

    def test_a_long_row_of_houses_is_followed_to_its_end(self):
        metres, seconds = self.arrive((-60., -60., 60., -50.))
        self.assertEqual(metres, 0)
        self.assertLess(seconds, 90)

    def test_a_mark_without_a_readable_distance_is_walked_to(self):
        metres, seconds = self.arrive(vague=True)
        self.assertEqual(metres, 0)
        self.assertLess(seconds, 30)

    def test_a_spot_walled_in_on_all_sides_is_given_up(self):
        metres, seconds = self.arrive((-22., -22., 22., -20.), (-22., 20., 22., 22.), (-22., -22., -20., 22.), (20., -22., 22., 22.))
        self.assertIsNone(metres)
        self.assertLess(seconds, 135)

    def test_spots_that_do_not_open_on_the_map_are_skipped_and_counted(self):
        street = Street()
        street.deaf = {SPOTS[1], SPOTS[4]}
        skipped = f'。{SPOTS[1]}在地图上点不开、{SPOTS[4]}在地图上点不开'
        self.assertEqual(self.play(street), end('选的巡逻点走完一圈了', 14, 0, 0)+HINT+skipped)
        self.assertEqual(street.visited, [spot for spot in SPOTS if spot not in street.deaf])

    def test_a_map_that_closes_by_itself_gets_no_click(self):
        street = Street(wolf(SPOTS[3]))
        street.closes = 1                   # 去第三个时要拖一次
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 3, 1, 1, skipped=f'。{SPOTS[2]}在地图上点不开'))
        self.assertEqual(street.visited, [SPOTS[0], SPOTS[1], SPOTS[3]])

    def test_something_unknown_over_the_map_gets_no_drag_and_no_click(self):
        """地图刚打开、刚拖完，就盖上了一层认不出来的东西。"""
        for step, spot, drags in (('open_map', SPOTS[2], 0), ('open_map', SPOTS[1], 0), ('drag', SPOTS[2], 1)):     # 去第三个要拖，去第二个不用
            street = Street(tracked=SPOTS[1] if spot is SPOTS[2] else SPOTS[0])
            real = getattr(hunt.HuntRun, step)

            def covered(run, *args):
                result, street.page = real(run, *args), 'unknown'
                return result
            with self.subTest(step=step, spot=str(spot)), patch.object(hunt.HuntRun, step, covered):
                with self.assertRaisesRegex(RuntimeError, '没有认出大世界'):
                    self.play(street, **{hunt.WHERE: [str(spot)]})
                self.assertEqual((street.log.count('drag'), street.log.count('spot'), street.visited), (drags, 0, []))
                self.assertIn(f'地图上点不开{spot}', self.info[hunt.PROGRESS])

    def test_the_click_waits_until_the_map_is_seen_again_but_not_for_long(self):
        for fade, walked in (.1, 1), (1., 1), (5., 0):      # 实录里拖完以后一直认得出
            with self.subTest(fade=fade):
                street = Street(tracked=SPOTS[1])
                street.fade = fade
                skipped = '' if walked else f'。{SPOTS[2]}在地图上点不开'
                self.assertEqual(self.play(street, **{hunt.WHERE: [str(SPOTS[2])]}),
                                 end('选的巡逻点走完一圈了', walked, 0, 0, chosen=1, skipped=skipped))
                self.assertEqual(street.log.count('spot'), walked)

    def test_another_place_opened_by_mistake_gets_no_second_click(self):
        """它的说明右下角也有「快速移动」，再点一次可能正好点在上面。"""
        for spot, here in (SPOTS[1], SPOTS[0]), (SPOTS[2], SPOTS[1]):
            street = Street(tracked=here)
            street.mistaken = True
            with self.subTest(spot=str(spot)):
                self.assertEqual(self.play(street, **{hunt.WHERE: [str(spot)]}),
                                 end('选的巡逻点走完一圈了', 0, 0, 0, chosen=1, skipped=f'。{spot}在地图上点不开'))
                self.assertEqual(street.log.count('spot'), 1)

    def test_a_window_covered_for_a_moment_on_the_map(self):
        """点图标时被挡住：等一会儿，认出地图再点。拖的时候被打断：不知道拖到了哪里，不点，放弃这个点。"""
        for name, walked in ('spot', 1), ('drag', 0):
            with self.subTest(name=name):
                street = Street(tracked=SPOTS[1])
                street.shaken = {'street_'+name}
                skipped = '' if walked else f'。{SPOTS[2]}在地图上点不开'
                self.assertEqual(self.play(street, **{hunt.WHERE: [str(SPOTS[2])]}),
                                 end('选的巡逻点走完一圈了', walked, 0, 0, chosen=1, skipped=skipped))
                self.assertEqual((street.log.count('spot'), street.shaken), (walked, set()))

    def test_a_map_that_does_not_move_loses_only_the_far_spots(self):
        street = Street()
        street.pinned = True
        said = self.play(street)
        self.assertIn(f'选了 16 个巡逻点，走到 {len(street.visited)} 个', said)
        self.assertEqual(said.count('在地图上点不开'), 16-len(street.visited))
        self.assertTrue(street.visited)

    def test_swallowed_clicks_are_repeated(self):
        street = Street(wolf(SPOTS[2], 30., -20.))
        street.lost = {'street_next', 'street_spot', 'street_goto', 'street_confirm'}
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 3, 1, 1))
        self.assertFalse(street.lost)

    def test_an_unknown_screen_gets_no_input(self):
        street = Street(page='login')
        with self.assertRaisesRegex(RuntimeError, '没有认出大世界'):
            self.play(street)
        self.assertEqual(street.log, [])

    def test_a_fight_that_is_not_over_goes_on(self):
        street = Street(wolf(SPOTS[0]))
        street.fights = street.rounds = 3
        self.assertEqual(self.play(street, **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))

    def test_a_lost_fight_goes_back_to_the_world_and_says_so(self):
        street = Street(wolf(SPOTS[0]))
        street.beaten = True
        with self.assertRaisesRegex(RuntimeError, '没打过福荣区的狼人，已复苏回到大世界'):
            self.play(street)
        self.assertEqual((street.page, self.info.get(hunt.DONE)), ('world', None))

    # ---- 领奖 ----
    def test_other_things_under_the_gold_ring_are_picked_up_on_the_way(self):
        street = Street(wolf(SPOTS[0]))
        street.things = [(SPOTS[0].x+8, SPOTS[0].y+8)]
        self.assertEqual(self.play(street, **{hunt.CLAIMS: 1}), end('已领到设定的次数', 1, 1, 1, 1))
        self.assertEqual((street.log.count('f'), street.trips), (2, 242))

    def test_walking_past_the_light_is_made_good(self):
        street = Street(wolf(SPOTS[0]))
        street.grasp, street.slide, street.lag = 1., 1.5, .3
        self.assertEqual(self.play(street, **{hunt.CLAIMS: 1}), end('已领到设定的次数', 1, 1, 1, 1))
        self.assertEqual(street.log.count('f'), 1)

    def test_without_the_prompt_f_is_not_pressed_and_the_hunt_goes_on(self):
        x, y = SPOTS[0].x+12, SPOTS[0].y+10     # 奖励掉在这里
        for name, change in (('提示闪一下就没了', dict(glimpse=.15)), ('走不到跟前', dict(walls=[(x-2.5, y-2.5, x+2.5, y+2.5)]))):
            street = Street(wolf(SPOTS[0]), wolf(SPOTS[1], loot=False))
            vars(street).update(change)
            with self.subTest(name):
                self.assertEqual(self.play(street, **{hunt.LIMIT: 2, hunt.CLAIMS: 1}),
                                 end('已抓到设定的个数', 2, 2, 2, skipped='。福荣区的奖励没捡到（没花空闲行程）'))
                self.assertEqual((street.log.count('f'), street.trips), (0, 262))

    def test_one_that_leaves_nothing_counts_as_caught_only(self):
        street = Street(wolf(SPOTS[0], loot=False), wolf(SPOTS[1]))
        street.price = 10
        self.assertEqual(self.play(street, **{hunt.CLAIMS: 1}), end('已领到设定的次数', 2, 2, 2, 1))
        self.assertEqual(street.trips, 252)

    def test_ends_before_the_hunt_when_there_are_not_enough_trips(self):
        street = Street(wolf(SPOTS[0]))
        street.trips = 19
        self.assertEqual(self.play(street, **{hunt.CLAIMS: 2}), end('空闲行程不到 20 点，不够领奖', 0, 0, 0))
        self.assertEqual(street.visited, [])
        self.assertEqual(self.play(Street(wolf(SPOTS[0])), **{hunt.LIMIT: 1}), end('已抓到设定的个数', 1, 1, 1))

    def test_a_window_that_looks_different_is_left_alone(self):
        street = Street(wolf(SPOTS[0]))
        street.odd = True
        with self.assertRaisesRegex(RuntimeError, '没有领，请手动处理'):
            self.play(street, **{hunt.CLAIMS: 1})
        self.assertEqual((street.page, street.trips, street.log.count('claim')), ('odd', 262, 0))
        self.assertFalse(self.journal.has_pending())

    def test_a_window_that_changes_just_before_the_press_is_not_clicked(self):
        for change in (dict(price=10), dict(button=(777, 700)), dict(page='odd'), dict(page='world')):
            street = Street(wolf(SPOTS[0]))
            street.sudden = change
            with self.subTest(change):
                with self.assertRaisesRegex(RuntimeError, '点「领取」前窗口变了，没有领，请手动处理'):
                    self.play(street, **{hunt.CLAIMS: 1})
                self.assertEqual((street.trips, street.log.count('claim')), (262, 0))
                self.assertFalse(self.journal.has_pending())

    def test_stopping_before_the_press_leaves_no_record(self):
        for change, reason in ((dict(taken=0.), '检测到手动操作键盘或鼠标'), (dict(away=0.), '所选窗口不在前台')):
            street = Street(wolf(SPOTS[0]))
            street.sudden = change
            with self.subTest(reason):
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.play(street, **{hunt.CLAIMS: 1})
                self.assertEqual((street.trips, street.log.count('claim')), (262, 0))
                self.assertFalse(self.journal.has_pending())

    def test_a_claim_without_a_receipt_keeps_its_record_and_is_not_repeated(self):
        street = Street(wolf(SPOTS[0]))
        street.silent = street.unpaid = True
        with self.assertRaisesRegex(RuntimeError, '自动刷狼人领奖结果不明，保留待核验记录，不重试'):
            self.play(street, **{hunt.CLAIMS: 1})
        self.assertEqual(street.log.count('claim'), 1)
        self.assertIn('自动刷狼人领奖', self.journal.for_module('street').pending_message())
        self.assertTrue(self.journal.coffee_reward().has_pending())
        self.assertFalse(self.journal.has_pending())
        with self.assertRaisesRegex(RuntimeError, 'daily-pending-street'):
            self.play(street, **{hunt.CLAIMS: 1})
        self.assertEqual(street.log.count('claim'), 1)

    def test_cap_is_checked_again_before_click_and_after_payment(self):
        for when in ('before', 'unchanged', 'after'):
            with self.subTest(when):
                street = Street(wolf(SPOTS[0]))
                street.trips, street.cap, street.silent = 117, 350, True
                if when == 'before':
                    street.sudden = dict(cap=300)
                    with self.assertRaisesRegex(RuntimeError, '窗口变了'):
                        self.play(street, **{hunt.CLAIMS: 1})
                    self.assertNotIn('claim', street.log)
                elif when == 'after':
                    def claim(point):
                        Street.on_claim(street, point)
                        street.cap = 300
                    street.on_claim = claim
                    with self.assertRaisesRegex(RuntimeError, '结果不明'):
                        self.play(street, **{hunt.CLAIMS: 1})
                    self.assertTrue(self.journal.for_module('street').has_pending())
                else:
                    self.play(street, **{hunt.CLAIMS: 1})
                    self.assertEqual((street.trips, street.log.count('claim')), (97, 1))

    def test_a_receipt_that_was_missed_is_replaced_by_the_balance(self):
        street = Street(wolf(SPOTS[0]))
        street.silent = True
        self.assertEqual(self.play(street, **{hunt.CLAIMS: 1}), end('已领到设定的次数', 1, 1, 1, 1))
        self.assertEqual((street.trips, street.log.count('claim')), (242, 1))
        self.assertFalse(self.journal.has_pending())

    # ---- 说明 ----
    def test_how_the_end_is_reported(self):
        for text, info, kind in ((end('已抓到设定的个数', 3, 2, 1), {hunt.DONE: '1 个：狼人（福荣区）'}, Kind.VERIFIED),
                                 (end('选的巡逻点走完一圈了', 14, 0, 0, skipped='。临河区的狼人没走到、福荣区的蜡尸没走到'), {}, Kind.FINISHED),
                                 (RuntimeError('没打过福荣区的狼人，已复苏回到大世界'), {}, Kind.PARTIAL),
                                 (RuntimeError('检测到手动操作键盘或鼠标'), {}, Kind.TAKEOVER)):
            found = stop_outcome.hunt_result('自动刷狼人', text, {hunt.PROGRESS: '在福荣区的狼人附近找', **info}, stop_outcome.Run())
            self.assertEqual((found.kind, found.reason), (kind, str(text)))
        self.assertIn('抓到 1 个：狼人（福荣区）', stop_outcome.hunt_result(
            '自动刷狼人', end('已抓到设定的个数', 3, 2, 1), {hunt.DONE: '1 个：狼人（福荣区）'}, stop_outcome.Run()).retries)


@unittest.skipIf(hunt is None or find_spec('ok') is None, '需要 NumPy、OpenCV 与 ok-script')
class TaskTests(Records):
    """从「开始」按钮到结果的整条路：任务类、设置、租约和结果说明都是真的，只有画面和输入是替身。"""

    def start(self, street, child=False, **config):
        from src.tasks import CombatTask, StreetHuntTask as entry
        with stage(street) as native:
            native.hwnd_window, native.is_child_session = NS(visible_monitors=[]), child
            executor = NS(scene=None, feature_set=None, interaction=NS(foreground_input=lambda: native))
            task = entry.StreetHuntTask(executor=executor, app=None)
            task.config = {**task.default_config, **config}
            task.sleep = street.sleep
            self.checked = []
            with (patch.object(CombatTask, 'ActionJournal', lambda: self.journal),
                  patch.object(entry, 'PlayerInput', lambda: nullcontext(street)),
                  patch.object(entry.minimap_lock.battle_mode, 'available', lambda: True),
                  patch.object(entry.minimap_lock, 'rotating', lambda frame: False),
                  patch.object(entry.minimap_lock.battle_mode, 'ensure_simple',
                               lambda *args, **kwargs: self.checked.append(street.page))):
                try:
                    task.run()
                except RuntimeError as error:
                    self.assertTrue(child, error)
        return task.info

    def test_from_the_start_button_to_the_result(self):
        info = self.start(Street(wolf(SPOTS[0]), page='map'), **{hunt.LIMIT: 1})
        self.assertEqual(self.checked, ['menu'])        # 先退出地图，再检查战斗设置
        self.assertIn('抓到 1 个：狼人（福荣区）', info['结果'])
        self.assertEqual(info[hunt.WALKED], '1 个巡逻点，看到 1 个可疑的人')

    def test_a_background_session_is_refused_before_any_input(self):
        street = Street(wolf(SPOTS[0]))
        self.assertIn('不支持子会话', self.start(street, child=True)['结果'])
        self.assertEqual((street.log, self.checked), ([], []))


if __name__ == '__main__':
    unittest.main()
