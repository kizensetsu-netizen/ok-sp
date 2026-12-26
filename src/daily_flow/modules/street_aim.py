"""按住右键以后，把附近的人一个个对过去：谁在哪个方向、多远，先看谁，准星还差多少度，对上的是不是普通人。只算，不发输入。

小地图的尖角只说个大概，有时差二十多度，人在身边时干脆没有。所以把画面里的人框出来，准星横着竖着都对到脖子上，
对上以后看游戏自己给的线索：冒出红字的是伪装者。游戏只认约 4 米以内的人，远一点的就按着右键朝他走过去；
摊主、站着聊天的人怎么对也对不上，换下一个。
方向都从角色算起，和尖角一个意思：右为正，开始观察时的正前方为 0，视角怎么转都不变。镜头在角色的右后方，
人在画面里的位置要换算过来才和尖角对得上。坐标为 1920×1080，数值量自 12-25、12-26 的 4K 录像和截图。"""
from dataclasses import dataclass, field
from math import asin, atan2, cos, degrees, dist, hypot, radians, sin

import cv2
import numpy as np

from src.daily_flow import turn_rate
from src.daily_flow.modules import people
from src.daily_flow.modules.marker_walk import wrap
from src.daily_flow.modules.street_vision import FAR, PLAIN, RED, cleared, clues

FOCAL = 969.                    # 按住右键时的焦距
SIDE, BACK = .73, 1.5           # 镜头在角色右边、后面多少米
BODY, NECK = 1.65, .17          # 人按多少米高算；脖子在从头顶往下几成的地方，游戏认的是这里
TOUCH, SLIM = .3, .2            # 准星离脖子不到这么多米就会对上（实机 .35 米以内一碰就对上，.39 米不行）；框比身高的几成还窄就不是人
MINE = 930, 940                 # 自己的框右边不过 930，下边低过 940
STEEP = 1., .15                 # 脖子比镜头高或低这么多米以外的框不是人；离得越远放得越宽，每米再加这么多，街上有坡和台阶
CLOSE, STRAIGHT = 3.3, 12.      # 游戏只认约 4 米以内的人，矮的人估得偏远：估着比这远，而且差不多在正前方，就按着右键朝他走
SHOWN = .2                      # 转一下，多少秒以后才全看得到（转本身约 .13 秒）
ONTO, TURNS, WALK = .3, 5, 4.   # 走到跟前、准星在他身上这么多秒还没对上（能对上的一碰就对上），或转了这么多下、走了这么多秒，就看下一个
LEAD, FAST = .25, 25.           # 人在走，照他每秒走过多少度提前这么多秒；最多按每秒多少度算
FIRST, MOST = 8., (90., 25.)    # 还不知道转得准不准时，一次最多转多少度；知道以后往右、往下各最多转多少度
UNITS, DOWN = 20000, .52        # 一次最多发多少单位；同样多的单位往下只转往右的几成（12-26 实机）
ORBIT = 1.1                     # 镜头绕着角色转，远处的景物看起来少转一点，要乘回来
SAME, FORGET = 1.2, 8.          # 离原来的地方不到这么多米是同一个人；多少秒没看到就忘掉
MISSED = 3                      # 该看得到他的画面里连着几张没有他，就当他不在那里了
AWAY = 5.                       # 有尖角的人按这么多米算
LIMIT, FIRSTLY = 60., 42.       # 只看分数在这以内的人；没有尖角时先转一圈，只看这以内的，都不是再看远一点的
SWING, DIP = (0, 10, -10), .15  # 有尖角却框不出人：准星放到它指的地方，再往两边各挪一次，每次多少度；比平视低多少米，高的矮的才都碰得到
STRIDE = -45                    # 没有尖角时一次转多少度：角色挡住左边，右边一次看得到 50 度，所以往左转着看


@dataclass(eq=False)
class Someone:
    """附近的一个人。"""
    trail: list = field(default_factory=list)       # 最近在什么时候、哪个方向看到他
    far: float = 0.                 # 离角色多少米
    low: float = 0.                 # 准星对到他身上，视角要比开始时往下多少度
    on: bool = False                # 准星已经在他身上
    pace: float = 0.                # 每秒走过多少度
    missed: int = 0
    turns: int = 0                  # 为他转过几下
    begun: float | None = None      # 什么时候开始去对他
    since: float | None = None      # 准星从什么时候起一直在他身上
    checked: bool = False           # 不用再看了
    guilty: bool = False            # 冒出过红字：就是他，丢了也只找他

    @property
    def bearing(self):
        return self.trail[-1][1]

    def now(self, now):
        """照他刚才走的样子，现在该到了哪个方向。"""
        return self.bearing+self.pace*min(1., now-self.trail[-1][0])

    @property
    def way(self):
        """准星对着他时，视角朝哪个方向：镜头在角色右边，所以比他的方向偏左一点。"""
        return self.bearing-ahead(self.far)


def ahead(far):
    """准星对着 far 米外的人时，从角色看他在正前方右边多少度。"""
    return degrees(asin(min(1, SIDE/max(far, SIDE))))


def across(angle, far):
    """angle 方向、far 米外的人横着在画面第几个像素；在镜头后面为 None。"""
    deep = far*cos(radians(angle))+BACK
    return 960+FOCAL*(far*sin(radians(angle))-SIDE)/deep if deep > 1 else None


def others(found):
    """除了自己以外的人：(方向, 多远, 准星还要往下多少度, 准星是不是已经在他脖子上)，方向从视角正前方算。
    自己的框常常只有半边身子，也会框成几个，都在画面左下。"""
    seen = []
    for one in found:
        if one.right-one.left < SLIM*one.tall or one.right < MINE[0] and one.bottom > MINE[1]:
            continue
        deep = FOCAL*BODY/one.tall          # 在镜头前面多少米
        aside, low = (deep*part/FOCAL for part in ((one.left+one.right)/2-960, one.top+NECK*one.tall-540))
        right, front = aside+SIDE, deep-BACK
        far = hypot(right, front)
        if abs(low) < STEEP[0]+STEEP[1]*far:        # 转到对着他以后，他在正前方 far 米，偏右 SIDE 米
            seen.append((degrees(atan2(right, front)), far, degrees(atan2(low, max(.5, far*far-SIDE*SIDE)**.5)), hypot(aside, low) < TOUCH))
    return seen


def _sights(picture, left):
    """景物上的特征点在哪个方向（往右、往下多少度）。角色、小地图和上下的字不看。"""
    grey = cv2.cvtColor(picture[90:645, left:1890, :3], cv2.COLOR_BGR2GRAY)
    grey = cv2.resize(grey, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
    keys, marks = cv2.ORB_create(1000, fastThreshold=10).detectAndCompute(grey, None)
    at = (np.float64([key.pt for key in keys]).reshape(-1, 2)*2+(left-960, 90-540))/FOCAL
    right = np.arctan(at[:, 0])
    return np.degrees(np.c_[right, np.arctan(at[:, 1]*np.cos(right))]), marks


def moved(before, after):
    """两张画面之间视角往右、往下转了多少度；对不上为 None。看景物挪了多少，走来走去的人只占一小部分，不影响。"""
    (p, a), (q, b) = _sights(before, 840), _sights(after, 570)
    if min(len(p), len(q)) < 12:
        return None
    pairs = [first for first, second in cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(a, b, k=2) if first.distance < .75*second.distance]
    if len(pairs) < 12:
        return None
    gone = p[[pair.queryIdx for pair in pairs]]-q[[pair.trainIdx for pair in pairs]]
    middle = np.median(gone, axis=0)
    agree = (abs(gone-middle) < 2).all(axis=1).sum()
    return tuple(ORBIT*middle) if agree >= max(12, len(pairs)/3) else None


class Aim:
    """准星怎么一个人一个人地对过去。转得准不准边转边量，整轮都用；看过谁只在一次观察里记着，走近以后重新看。"""
    def __init__(self):
        self.rate = None                # 按住右键时，一个移动单位往右、往下各转多少度。各人的设置不一样
        self.odd = [None, None]         # 上一次量出来和记着的差得多，是几倍
        self.most = [FIRST, FIRST]
        self.begin(None)

    def begin(self, ring):
        """开始一次观察。"""
        if self.most != list(MOST):     # 还没量过，先照平时的比例算
            self.rate = [turn_rate.TURN.value, DOWN*turn_rate.TURN.value]
        self.heading = self.tilt = 0.   # 视角现在的方向，比开始时往下多少度
        self.base = None                # 最近一张方向已经量准的画面：(画面, 方向, 往下多少度)
        self.sent = self.last = None    # 刚转的一下：(什么时候, 是不是按住右键转的)；上一张画面量出来它转了多少
        self.known, self.target, self.who = [], None, None      # 附近的人；准星正往谁身上去；对上的是谁
        self.point = self.reach = None  # 尖角指着哪个方向，远还是近
        self.swung = self.round = 0
        self.seen = [None]*3            # 对上的人冒出的三条线索
        self.walk = False               # 离得还远，要朝他走
        self.apart = 0                  # 连着几张画面里他在七米以外
        self.over = False               # 附近没有要看的人了
        self.note(ring)

    def note(self, ring):
        if ring and ring.reach:
            self.reach, self.point = ring.reach, None if ring.angle is None else self.heading+ring.angle

    # ---- 还没对上人 ----
    def step(self, frame, ring, now):
        """看一张画面，返回接下来往右、往下移多少单位，不用转为 None。now 是截图之前的时刻。"""
        if self.sent and (now-self.sent[0] < SHOWN or not self.settle(frame, ring)):
            return None
        self.sent, self.base = None, (frame, self.heading, self.tilt)
        self.note(ring)
        self.apart = self.apart+1 if self.reach == FAR else 0
        if self.apart >= 3:             # 他走远了，跑着追更快
            self.over = True
            return None
        self.meet(others(people.find(frame)), now)
        one = self.target = self.pick()
        if not one:
            self.walk, goal = False, self.elsewhere()
            return goal and self.turn(*goal, now)
        if one.missed:                  # 这张没框出来，再看一张
            return None
        one.begun = one.begun or now
        right = wrap(one.way+one.pace*LEAD-self.heading)
        self.walk = one.far > CLOSE and abs(right) < STRAIGHT
        one.checked = now-one.begun >= WALK
        if one.on:
            one.since = one.since or now
            one.checked = one.checked or not (self.walk or one.guilty) and now-one.since >= ONTO
            return None
        if len(one.trail) < 2 and not one.turns and one.trail[-1][0] == now:    # 再看一张，才知道他在往哪边走
            return None
        one.since, one.turns = None, one.turns+(not self.walk)
        one.checked = one.checked or one.turns >= TURNS
        return self.turn(right, one.low-self.tilt, now)

    def meet(self, bodies, now):
        """把画面里的人和知道的人对上号。"""
        self.known = [one for one in self.known if now-one.trail[-1][0] < FORGET and one.missed < MISSED]
        gaps, left, met = [], list(range(len(bodies))), set()
        for i, one in enumerate(self.known):
            for j, (angle, far, *_) in enumerate(bodies):
                beside = 2*sin(radians(wrap(one.now(now)-self.heading-angle)/2))*(one.far*far)**.5
                gaps.append((hypot((one.far-far)/2, beside), i, j))        # 离多远是照身高估的，不如方向准
        pairs = []
        for gap, i, j in sorted(gaps):
            if gap < SAME and i not in met and j in left:
                met.add(i)
                left.remove(j)
                pairs.append((self.known[i], bodies[j]))
        for i, one in enumerate(self.known):
            if i not in met:
                x = across(one.now(now)-self.heading, one.far)
                one.on = False
                one.missed += x is not None and 930 < x < 1860
        fresh = [Someone() for _ in left]
        self.known += fresh
        for one, (angle, far, down, on) in pairs+list(zip(fresh, [bodies[j] for j in left])):
            one.trail = [seen for seen in one.trail if now-seen[0] < .6]+[(now, self.heading+angle)]
            one.far, one.low, one.on, one.missed = far, self.tilt+down, on, 0
            (begin, old), (_, new) = one.trail[0], one.trail[-1]
            if now-begin > .05:
                one.pace = max(-FAST, min(FAST, wrap(new-old)/(now-begin)))

    def pick(self):
        """接着看谁：正在对的还没完就还是他，不然挑分数最小的。"""
        fits = [one for one in self.known if not one.checked
                and (one.guilty or self.score(one) <= (FIRSTLY if self.point is None and self.round < 360 else LIMIT)+10*(one is self.target))]
        return self.target if self.target in fits else min(fits, key=lambda one: (not one.guilty, self.score(one)), default=None)

    def score(self, one):
        """越小越先看：离尖角近、不用走过去的在前；没有尖角说明人在身边 3 米以内，先看离得近的。矮的人估得偏远，都多放一点。"""
        if self.point is None:
            return 10*one.far+abs(wrap(one.way-self.heading))/10
        return 1.5*abs(wrap(one.bearing-self.point))+8*max(0, one.far-CLOSE)

    def elsewhere(self):
        """画面里没有要看的人：准星接着往右、往下多少度，都看过了为 None。
        有尖角就把准星放到它指的地方左右找：戴大帽子的、露出半个身子的框不出来，准星碰到了照样对上。
        没有尖角就一块一块转一整圈。"""
        down = degrees(atan2(DIP, AWAY))-self.tilt
        while self.point is not None and self.swung < len(SWING):
            way = self.point+SWING[self.swung]-ahead(AWAY)
            right = wrap(way-self.heading)
            if any(one.checked and abs(wrap(one.way-way)) < 4 for one in self.known):
                self.swung += 1
                continue
            self.swung += abs(right) <= self.most[0]        # 还没量准时一次转不到，下一张接着转
            return right, down
        if self.point is None and self.round < 360:
            self.round += min(abs(STRIDE), self.most[0])
            return STRIDE, down
        self.over = True
        return None

    def turn(self, right, down, now, aiming=True):
        """要转多少度，换成移动单位，记下视角会朝哪。"""
        units, turned = [], []
        rates = self.rate if aiming else [turn_rate.TURN.value, DOWN*turn_rate.TURN.value]
        for part, most, rate in zip((wrap(right), down), self.most, rates):
            part = max(-most, min(most, part)) if aiming else part
            units.append(max(-UNITS, min(UNITS, round(part/rate))))
            turned.append(units[-1]*rate)
        self.heading, self.tilt = self.heading+turned[0], self.tilt+turned[1]
        self.sent, self.last = (now, aiming), None
        return units

    def settle(self, frame, ring=None, learn=True):
        """视角现在真的朝哪：和转之前的画面比，景物挪了多少就是转了多少，和算的差得多就改比例。返回转完没有。"""
        before, heading, tilt = self.base or (None, self.heading, self.tilt)
        asked = self.heading-heading, self.tilt-tilt
        sure = self.most == list(MOST)
        real = moved(before, frame) if max(map(abs, asked)) >= (2.5 if sure else 1) else None
        learn = learn and self.sent[1]
        if real and learn and dist(real, asked) > max(1, .15*hypot(*asked)) and (not self.last or dist(real, self.last) > 1):
            self.last = real            # 差得多也可能是还没转完：再看一张，两张一样才算数
            return False
        for axis, part in enumerate(asked):
            if not learn or abs(part) < (2.5 if sure else 1):
                continue
            times, before = real[axis]/part if real else 0, self.odd[axis]
            if abs(times-1) < .15:
                self.most[axis], self.odd[axis] = MOST[axis], None
            elif .1 <= times <= 10:
                if before and abs(times/before-1) < .2:     # 两次都差这么多，才是真的变了；只有一次多半是画面自己在动
                    for part in (axis, 1)[:1+(self.most[1] < MOST[1])]:     # 竖着还没量过，先跟着横着的改
                        self.rate[part] *= times
                    self.most[axis], self.odd[axis] = MOST[axis], None
                else:
                    self.odd[axis] = times
                    real = None if sure else real
            elif self.most[axis] < MOST[axis]:      # 比不出来，可能是转过头了：再小一点试一次，还不行就当作转对了
                self.most[axis] = FIRST/3 if self.most[axis] == FIRST else MOST[axis]
        if real:
            self.heading, self.tilt = heading+real[0], tilt+real[1]
        elif ring and ring.color == RED and None not in (ring.angle, self.point) and abs(asked[0]) > 8:
            drift = wrap(self.heading+ring.angle-self.point)
            if abs(drift) > 40:         # 尖角不在算好的方向，这一下转得太多，两张画面都比不出来：玩家动过鼠标以后会这样
                self.heading, self.known, self.most = self.heading-drift, [], [FIRST, FIRST]
        if abs(asked[0]) > 12:          # 转了一大下，以前看到的方向不够准，不再拿来算他走多快
            for one in self.known:
                del one.trail[:-1]
        return True

    def level(self, aiming=True):
        """把往下转的转回来，要移多少单位。"""
        return self.turn(0, -self.tilt, 0, aiming)[1] if abs(self.tilt) > 1 else 0

    # ---- 对上了一个人 ----
    def lock(self, frame, now):
        """游戏盯住了一个人：准星现在就在他身上。转到一半碰到别人也会对上，所以和对上之前的画面比一比，看到底是谁。"""
        if self.sent:
            self.settle(frame, learn=False)
        near = [one for one in self.known if one.far < 2*CLOSE and one.far*abs(sin(radians(one.way-self.heading))) < .8
                and abs(wrap(one.way-self.heading)) < 90]
        self.who = min(near, key=lambda one: one.far, default=None)     # 几个人叠在一起，对上的是前面那个
        if not self.who:                # 没框出来的人
            self.who = Someone([(now, self.heading+ahead(3))], 3)
            self.known.append(self.who)
        self.sent, self.seen, self.walk, self.held = None, [None]*3, False, now

    def judge(self, frame):
        """对上的是谁：RED 是伪装者，PLAIN 是普通人，还看不出来为 None。
        三条线索一条条冒出来：伪装者的红字在头一条（18 次里 17 次）或第二条，所以两条白字就不是他；看过的普通人一对上就亮出职业。"""
        self.seen = [new if new == RED else old or new for old, new in zip(self.seen, clues(frame))]
        if RED in self.seen:
            one = self.target = self.who
            one.guilty, one.checked, one.begun, one.since, one.turns = True, False, None, None, 0
            return RED
        return PLAIN if self.seen.count(PLAIN) >= 2 or cleared(frame) else None

    def drop(self, now):
        """不是他。返回往右转多少度去看下一个：不转开，准星又会对上他。"""
        self.who.checked = True
        for one in self.known:          # 对着人的时候时间几乎停住，这一段不算
            one.trail = [(at+now-self.held, bearing) for at, bearing in one.trail]
        one = self.target = self.pick()
        if not one:
            return (self.elsewhere() or (0, 0))[0]
        one.turns += 1                  # 转过去总是又对上前面这个，就不看他了
        one.checked = one.turns >= TURNS
        return wrap(one.way-self.heading)
