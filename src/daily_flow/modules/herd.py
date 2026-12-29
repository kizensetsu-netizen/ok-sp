"""按培养目标去聚集区打怪。传送后照自己走过的路走到跟前，宣战前复核左键提示。"""
from collections import Counter
from functools import cached_property
from math import dist
from time import sleep

from src.daily_flow import player_input
from src.daily_flow.modules import bounty_ui as ui, combat, fight_icon, herd_drops, herd_goal, herd_routes, herd_vision
from src.daily_flow.modules import herd_walk, people, street_aim, street_hunt as street, street_ui
from src.daily_flow.modules.bounty import BountyRun, FIGHT_LOST
from src.daily_flow.modules.gather import GatherRun, Pickups
from src.daily_flow.modules.gather_routes import clean, now
from src.daily_flow.modules.gather_walk import Trail
from src.daily_flow.modules.street_way import ahead
from src.daily_flow.modules.training_options import ONLY
from src.daily_flow.ocr import read
from src.daily_flow.reconnect import monotonic, release_on_reconnect

MATERIAL, LIMIT, PROGRESS, COUNT = '刷哪种材料', '打几处就停', '刷怪进度', '本轮收获'
RECORD = '录一条去聚集区的路'
RANGE, SEARCH = 15, 40
CLOSE, ASK, SAME = 2.5, .6, 2.      # 正对着这么近的人，过了这么多秒还没有「宣战」，就是路人；离他站的地方这么多米以内不再理
TOGETHER = 5    # 隔这么多米以内的算站在一起
SKIP_LIMIT = 6
NEAR = 3        # 离标记不到这么多米，就在身边找人
MISSED, EMPTY, FIGHT, UNSURE = '走不到', '没找到人', '开战', '没看清打没打完'
MOVED = '点击前页面或目标变化，本次未点击'
RECOVER = (herd_goal.UNREAD, herd_goal.MAP_ERROR, MOVED,
           '点了「前往」没有出现确认框', '点了「确认」没有反应', '传送后没有回到大世界',
           '没有确认能自由走动的大世界画面，已停下', '骑着马下不来，已停下',
           '没有确认聚集区开战，已停下', '聚集区战斗后没有回到大世界，已停下',
           '采集路线走不通或定位丢失，已停下', '传送后没有认出落点', '落点和录的时候不一样，没有照着走')
MARKED = 2.     # 看清点中了哪一处以后，这么久以内仍算数
NOTHING = f'培养目标里没有要打的怪物。游戏里开着「{ONLY}」时，以后才用得上的不会列出来'


class RoundOver(Exception):
    """到时先松键，再汇总本轮。"""


def others(frame):
    """身边的人，除了自己。"""
    boxes = people.find(frame)
    # 贴墙时镜头会推近，只有自己入镜，人物框右边可到 1108，超出了街道的判断范围。
    if len(boxes) == 1:
        one = boxes[0]
        if one.tall >= 550 and one.bottom >= 960 and one.left < 780 and one.right <= 1120:
            return []
    return street_aim.others(boxes)


class NoPickups(Pickups):
    """去聚集区的路上不捡东西，不用读右边的字。"""
    def see(self, frame, task):
        return []


class HerdRun(GatherRun):
    NAME, KEY = '自动刷怪物材料', 'herd'
    pickups = NoPickups
    leap = 15       # 位置是在大地图上认的，画面卡一下也不会飘
    linger = 0
    marked_at = float('-inf')
    map_image = road = None
    recording = False
    already_near = BountyRun.already_near

    def __init__(self, *args, person):
        super().__init__(*args, person=person)
        self.areas = self.enemies = 0
        self.total = Counter()
        self.over, self.missed_roads = [], []       # 这一轮不用再去的；走不到过一次的
        self.gone = 0                               # 几处的怪还没刷新
        self.unknown = {}                           # 培养目标里有，还没录过路的怪

    def say(self, text):
        self.task.info_set(PROGRESS, text)

    @cached_property
    def routes(self):
        return herd_routes.Routes(self.journal.path.with_name(herd_routes.FILE))

    def picked(self, text):
        pass

    def arrived(self, frame):
        return fight_icon.visible(frame)    # 有的怪看见人就扑上来，来不及按 F10

    def warily(self, work, spot):
        return work(spot)       # 路上扑上来的就是要打的那群，交给 visit_area

    def goes(self, kind):
        """这种怪有没有录好的路。"""
        if self.recording or self.routes.known(kind):
            return True
        self.unknown.setdefault(kind)

    def wanted(self, kind, names):
        """地图上这一处要不要去。录的时候去还没有路的，刷的时候去有路、这一轮没打过的。返回那条路。"""
        road = self.routes.find(kind, names)
        if self.recording:
            if any(s['怪物'] == kind and herd_routes.same(s['地名'], names) for s in self.routes.skipped):
                return None
            return {'怪物': kind, '地名': names} if names and not road else None
        return road if road not in self.over else None

    def left(self, kind):
        """还要去的几处和它们在城里的位置。"""
        return [(road, at) for road in self.routes.every(kind)
                if road not in self.over and (at := herd_routes.where(road['地名']))]

    def next_road(self, kind, here, hidden):
        """还要去的里，离地图正中最近的一处。走不到过一次的最后再去。"""
        if self.recording:
            return None
        left = [(road in self.missed_roads, dist(at, here), road) for road, at in self.left(kind) if at not in hidden]
        return min(left, key=lambda one: one[:2], default=(None,))[-1]

    def nobody(self, road):
        self.over.append(road)
        self.gone += 1

    def nobody_near(self, kind, shown):
        """图上看得见的地方都没有标记。"""
        if not self.recording:
            for road, at in self.left(kind):
                if shown(*at):
                    self.nobody(road)

    def start(self, road):
        """传送落地后在大地图上认出人站在哪，从那里开始记米数。"""
        image, self.map_image = self.map_image, None
        self.sure = None
        found = image is not None and herd_walk.land(self, image)
        if not found:
            raise RuntimeError('传送后没有认出落点')
        locator, at = found
        self.landing = [round(float(v), 1) for v in herd_walk.metres(at, self.destination[1].point)]
        if '落点' in road and dist(self.landing, road['落点']) > 4:
            raise RuntimeError('落点和录的时候不一样，没有照着走')
        route, self.ground = Trail(self.say), herd_walk.Where(locator, street.Ground())
        route.locate((0, 0), None)
        route.axis = 0
        return route, self.ground

    def ended_by_f10(self):
        """录制是按 F10 收的尾。按下的那一刻先被取帧前的检查看到，后台记下来要晚几十毫秒，两处都看。"""
        return self.by_f10 or player_input.stopped_by_f10(self.task)

    def record_road(self):
        # 点中以后地图以它为中心，周围的地名看得更全。以后从别的位置看过来，对得上一个就认得出
        names = {name: [name, x, y] for name, x, y in (*herd_routes.landmarks(
            herd_routes.words(self.map_image, self.task), self.destination[1].point), *self.road['地名'])}
        kind = self.road['怪物']
        try:
            start = self.start(self.road)
        except RuntimeError as error:
            if str(error) != '传送后没有认出落点':
                raise
            self.routes.skip(kind, list(names.values()))
            return '传送后没有认出落点，这一处先不录，下次换一处'
        try:
            points, _, seconds, lost = self.take(*start, ready='走到怪跟前按 F10，打起来也算录好')
        except RuntimeError as error:
            if str(error) != '没有录到可走的路段，未保存路线' or not self.ended_by_f10():
                raise
            points, lost = [], False
        if lost:
            return '走到一半认不出位置了，这条路没有保存'
        if self.ended_by_f10():
            # 录制已经停止，不再输入。沿用快捷键的长按时长，按住时保留急停。
            if player_input.f10_down():
                sleep(.6)
                if player_input.f10_down():
                    player_input.check_f10(self.task)
            if all(dist(p['位置'], (0, 0)) < 3 for p in points):
                self.routes.skip(kind, list(names.values()))
                return '这一处先不录，下次换一处'
        points = herd_routes.filled(points)
        self.routes.add({**self.road, '地名': [*names.values()], '落点': self.landing, '日期': now(), '录制秒数': seconds,
                         '轨迹': clean(points), '原始轨迹': points})
        return f'录好了，去这处{self.road["怪物"]}聚集区的路 {seconds:.0f} 秒'

    def forward(self, seconds, halt):
        """往前走一小段，断线时先松开。"""
        with release_on_reconnect():
            self.native.activity_keys(('w',), seconds, self.guard, release_when=halt)

    def checked_click(self, name, point, still):
        def check():
            self.guard()
            if self.native.point is not None and not still(self.frame()):
                raise RuntimeError(MOVED)
        self.native.click_client('herd_'+name, point, check)

    def offered(self, frame):
        kind, choice = self.destination
        button = herd_vision.panel(frame, self.task, kind)
        if button:
            marked = [a.point for a in herd_vision.areas(frame) if a.selected]
            if marked == [choice.point]:
                self.marked_at = monotonic()
            # 点中的这处正在追踪时，放大的圈会盖过圆弧，隔一会儿才又看得清。期间没有点过别的。
            if marked in ([], [choice.point]) and monotonic()-self.marked_at < MARKED:
                return button

    def click(self, name, point):
        # 面板和提示框弹出时字会挪几个像素，还在按钮上就算没变
        def here(found):
            return bool(found) and dist(found, point) <= 8
        if name == 'goto':
            return self.checked_click(name, point, lambda f: (shown := self.offered(f)) and shown[0] == ui.GOTO and here(shown[1]))
        if name == 'confirm':
            def asked(frame):
                return (here(ui.confirm(frame, self.task)) or
                        (buttons := ui.nearer(frame, self.task)) and here(buttons[1]))
            return self.checked_click(name, point, asked)
        super().click(name, point)

    def leave_map(self, kind):
        """只退已认出的页面，每次都要看到换页。"""
        def place(frame):
            if ui.confirm(frame, self.task) or ui.nearer(frame, self.task):
                return 'ask'
            if kind and herd_vision.named(frame, self.task, kind):
                return 'panel'
            if street_ui.ready(frame, self.task, None):
                return 'map'
            if view := herd_goal.page(frame, self.task):
                return view[0]

        for _ in range(6):
            here = self.wait(place, 6, herd_goal.MAP_ERROR)
            if here in ('goal', 'world', 'menu'):
                return
            self.native.send_reward_esc(self.guard)
            self.wait(lambda f: (next_page := place(f)) and next_page != here, 6, herd_goal.MAP_ERROR)
        raise RuntimeError(herd_goal.MAP_ERROR)

    def on(self, *pages):
        return lambda frame: (view := herd_goal.page(frame, self.task)) and view[0] in pages

    def alarmed(self, frame):
        # 侦破高危人员的红圈和这里的聚集区无关。
        return False

    def declare(self, frame):
        if not self.walkable(frame):
            return False
        words = read(frame, self.task, ui.MOUSE_AREA, scale=2)
        return [word for word, _ in words] == ['宣战']

    def challenge(self):
        """点「宣战」。人在走动，提示会闪一下，没点到就接着找。"""
        try:
            self.checked_click('challenge', ui.GROUND, self.declare)
        except RuntimeError as error:
            if str(error) != MOVED:
                raise
            return False
        return True

    def approach_area(self):
        self.walk(self.road)
        at = None

        def standing(frame):
            nonlocal at     # 每次读到的米数都差一点点，只看认没认出来
            at = self.walkable(frame) and self.ground(frame, monotonic())
            return bool(at)
        if self.missed or not self.wait(standing, 3):
            return MISSED
        return self.search_area(self.ground, tuple(-v for v in self.landing))      # 围着标记找，不是围着路走完的地方

    def search_area(self, ground, centre):
        """在 centre 周围找人。怪会来回走，看见标记就往标记走，没看见就转着找。"""
        self.say('在聚集区找人')
        end = monotonic()+SEARCH
        turns = 0
        passers, asked = [], None       # 路人站在哪；正对着谁、从什么时候起
        reached = False                 # 到过标记旁边以后只找人，走远一点去找也不再回头

        def position(frame):
            if self.walkable(frame):
                return ground(frame, monotonic())

        def halt():
            nonlocal stopped
            frame = self.frame()
            at = position(frame)
            stopped = not at or dist(at[:2], centre) >= RANGE-1 or self.declare(frame)
            return stopped

        while monotonic() < end:
            frame = self.fresh()
            at = position(frame)
            if not at:
                # 怪先扑上来时，画面一闪认不出站在哪，战斗图标还没出来
                if self.wait(position, 2):
                    continue
                return MISSED
            if dist(at[:2], centre) > RANGE:
                return MISSED
            if self.declare(frame):
                if self.declare(self.frame()) and not self.gate.resumed and self.challenge():
                    return FIGHT
                continue
            mark = None if reached else herd_vision.marker(frame, self.task)
            if mark and mark.metres is not None and mark.metres <= NEAR:
                reached = True
            elif mark and mark.metres is not None and mark.metres <= RANGE+5 and 220 < mark.y < 774:
                # 标记就在这群怪站的地方。先走到跟前，路上的行人不理。米数对不上的是别处的标记。
                if abs(mark.bearing) > 8 and turns < 3:
                    self.turn(mark.bearing)
                    turns += 1
                    continue
                stopped = False
                self.forward(min(.8, (mark.metres-2)/7), halt)
                turns = 0
                continue
            found = []
            for bearing, far, *_ in others(frame):
                dx, dy = ahead(at[2]+bearing, far)
                spot = at[0]+dx, at[1]+dy
                if dist(spot, centre) < RANGE+CLOSE and all(dist(spot, one) > SAME for one in passers):
                    found.append((far, bearing, spot))
            # 要打的一群站在一起，路人多半是一个人走。先去有同伴的那几个，再看近的
            far, bearing, spot = min(found, default=(0, 0, None), key=lambda one: (
                all(other is one or dist(other[2], one[2]) > TOGETHER for other in found), one[0]))
            if spot and abs(bearing) > 10 and turns < 3:
                self.turn(bearing)
                turns += 1
                continue
            turns = 0
            if spot and far < CLOSE:
                if not asked or dist(spot, asked[0]) > SAME:
                    asked = spot, monotonic()
                elif monotonic()-asked[1] >= ASK:
                    passers.append(spot)
                continue
            # 没人时边走边转一小圈。先按两米估算下一步，临近边界只转不走。
            dx, dy = ahead(at[2], 2)
            if dist((at[0]+dx, at[1]+dy), centre) >= RANGE-1:
                self.turn(-45)
                continue
            stopped = False
            self.forward(min(.8, max(.28, (far-CLOSE)/7)), halt)
            if not spot and not stopped and monotonic() < end:
                self.turn(-45)
        return EMPTY

    def fight_area(self, drops):
        self.say('确认开战')
        self.wait(fight_icon.visible, 10, '没有确认聚集区开战，已停下')

        def after(frame):
            if fight_icon.visible(frame):
                return 'fight'
            if self.world(frame):
                drops.see(frame)
                return 'world'
            if (result := ui.outcome(frame, self.task)) and result[0] == ui.BEATEN:
                raise RuntimeError('聚集区战斗失败，已停下')

        while True:
            self.say('战斗中，留意右侧掉落')
            combat.run_combat(self.task, self.native, self.lease, self.journal, untimed=True,
                              lost_after=FIGHT_LOST, person=self.person, watch=drops.watch)
            if self.wait(after, 20, '聚集区战斗后没有回到大世界，已停下') == 'world':
                return drops.result()

    def fought(self):
        """打完眼前这群，数清掉了什么。"""
        self.wary = False       # 打的时候不再当成有人扑上来
        drops = herd_drops.Drops(self.task)
        try:
            counted = self.fight_area(drops)
        except RoundOver:
            if counted := drops.result(interrupted=True):
                enemies, items = counted
                self.total.update(items)
                if enemies:
                    self.areas += 1
                    self.enemies += enemies
            raise
        finally:
            self.wary = True
        if counted is None:
            return UNSURE
        enemies, drops = counted
        self.areas += 1
        self.enemies += enemies
        self.total.update(drops)
        self.task.info_set(COUNT, self.summary())
        return FIGHT

    def visit_area(self):
        result = self.approach_area()
        return self.fought() if result == FIGHT else result

    def summary(self):
        return herd_drops.summary(self.areas, self.enemies, self.total)

    def close_goals(self):
        self.act(lambda: self.native.send_reward_esc(self.guard), self.on('goal'), self.on('world', 'menu'), '没有退回大世界')

    def visit(self, wanted, skipped):
        """从培养目标选一处，走过去打完。没有要去的返回 None，换一种怪返回空字。"""
        kind = None
        try:
            self.say('查看培养目标')
            kind = herd_goal.choose(self, wanted, skipped)
            if not kind:
                self.close_goals()
                return None
            if not herd_goal.pick(self, kind):
                skipped.add(kind)
                self.leave_map(kind)
                return ''
            return self.record_road() if self.recording else self.visit_area()
        except RuntimeError as error:
            if self.recording or str(error) not in RECOVER:
                raise
            self.leave_map(kind)
            return str(error).removesuffix('，已停下')

    def run(self):
        task = self.task
        task.info_set('当前模块', self.NAME)
        wanted, limit = task.config[MATERIAL].strip(), task.config[LIMIT]
        if not wanted or type(limit) is not int or limit < 1:
            raise RuntimeError('请填培养目标里的怪物名，打几处就停要填正整数')
        self.recording = task.config.get(RECORD) is True
        if not self.recording and not self.routes.known(wanted if wanted != herd_goal.AUTO else None):
            raise RuntimeError('还没有去聚集区的路，先打开「录一条去聚集区的路」自己走一遍')
        people.load()
        skipped, failures = set(), 0
        self.wary = not self.recording      # 刚说找不到、正要去下一处时，怪也会扑上来
        while self.areas < limit and failures < SKIP_LIMIT:
            self.road = None
            try:
                result = self.visit(wanted, skipped)
            except street.Ambushed:
                result = self.fought()
            if result is None:
                if self.recording and self.routes.reset_skips(skipped):
                    return '能录的聚集区都已录过或跳过，已清空跳过名单，再运行可重录跳过的地方'
                if not skipped and not self.over and not self.unknown:
                    self.say('没有要打的怪物')
                    return NOTHING
                self.say('没有还要去的聚集区')
                break
            if not result:
                continue
            if self.recording:
                return result
            if result != FIGHT:
                failures += 1
                task.log_info(f'去{self.road["怪物"] if self.road else ""}聚集区，{result}，换下一处')
            # 走不到的再试一次。打过的、没人的，这一轮不再去。
            if self.road and (result != MISSED or self.road in self.missed_roads):
                self.over.append(self.road)
            elif self.road:
                self.missed_roads.append(self.road)
        result = self.summary()+(f'，有 {failures} 处没打成' if failures else '')+(
            f'，有 {self.gone} 处的怪还没刷新' if self.gone else '')
        if self.unknown:
            result += f'，{"、".join(self.unknown)}还没有录好的路'
        task.info_set(COUNT, result)
        return result
