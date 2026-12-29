"""采集只看路和拾取文字。录制时由玩家走，回走时只有遭遇袭击才接战。"""
from collections import Counter, deque
from functools import partial
from math import atan2, degrees, dist
import re
from unicodedata import normalize

from src.daily_flow import turn_rate
from src.daily_flow.axis_keys import Watch
from src.daily_flow.frame_gate import read_frame
from src.daily_flow.modules import street_hunt as street
from src.daily_flow.modules.bounty import BountyRun
from src.daily_flow.modules.gather_routes import ITEM, SPOT, clean, now
from src.daily_flow.modules.gather_walk import Trail, TrailWay
from src.daily_flow.modules.street_way import ahead
from src.daily_flow.ocr import read
from src.daily_flow.reconnect import offline, recoveries, release_on_reconnect

RECORD, START, ROADS, ROUNDS = '录一条新路线', '起点巡逻点', '采集路线', '轮数'
PROGRESS = '采集进度'
READY = '可以走了，走完按 F10'
F10 = '按下 F10，停止本次前台操作'
JITTER = 6     # 同一行的文字框中心允许上下浮动的像素数


class SpaceWatch(Watch):
    codes = {'space': 0x20}


def lines(frame, task):
    """右侧文字从图标右边读起。名字和数量可能分成几个框，只拼同一行。"""
    return pickup_rows(read(frame, task, (1672, 378, 1916, 574), scale=2))


def pickup_rows(words):
    rows = []
    for text, (x, y) in sorted(words, key=lambda word: word[1][1]):
        if not rows or y-rows[-1][0] > 12:
            rows.append((y, []))
        rows[-1][1].append((x, text))
    result = []
    for y, row in rows:
        text = normalize('NFKC', ''.join(word for _, word in sorted(row)))
        match = re.fullmatch(f'({ITEM})[xX×]([0-9]+)', text)
        if match and (count := int(match[2])):
            result.append((y, (match[1], count)))
    return result


class Pickups:
    def __init__(self):
        self.before = []
        self.total = Counter()

    def see(self, frame, task):
        return self.update(lines(frame, task))

    def update(self, current):
        """旧行只会停留、下移或从底部消失。满屏同名时，靠纵坐标认出上方的新行。"""
        # 淡出时中间一行可能暂时读不全。其余行还在原位就保留夹在中间的旧行。
        if 0 < len(current) < len(self.before) and all(
                any(item == old and abs(y-last) <= JITTER for last, old in self.before) for y, item in current):
            self.before = [row for row in self.before if current[0][0]-JITTER <= row[0] <= current[-1][0]+JITTER]
            return []
        n = min(len(current), len(self.before))
        while n:
            # 隔了几张画面，旧行也可能已经下移了不止一行。
            if all(item == old and y >= last-JITTER for (y, item), (last, old) in zip(current[-n:], self.before)):
                break
            n -= 1
        fresh = [item for _, item in current[:len(current)-n]]
        self.before = current
        for name, count in fresh:
            self.total[name] += count
        return fresh


def summary(total):
    return '捡到'+'、'.join(f'{name} {count} 个' for name, count in total.items()) if total else '没有捡到材料'


class GatherRun(street.HuntRun):
    NAME = '自动采集'
    pickups = Pickups
    leap = 5        # 录制时相邻两张画面隔开更多米，就当作定位丢了
    linger = 1      # 走完再等多少秒，最后一步的文字可能在松开 W 后才出现
    by_f10 = False  # 录制是按 F10 收的尾
    # 即使人比图钉近，也要从同一落点开始。
    already_near = BountyRun.already_near

    def say(self, text):
        self.task.info_set(PROGRESS, text)

    def arrived(self, frame):
        """录制时不用按 F10 也该收尾的画面。"""
        return False

    def land(self, spot):
        self.say(f'前往{spot}')
        if not self.travel(self.open_map(), spot):
            raise RuntimeError('地图上点不开采集路线的巡逻点')
        ground = street.Ground()
        route = Trail(self.say)
        previous = None

        def placed(frame):
            nonlocal previous
            if not self.walkable(frame):
                return False
            marker = street.find_marker(frame, self.task, kind=street.PATROL)
            at = ground(frame, street.monotonic())
            if marker is None or at is None:
                return False
            angle = at[2]+marker.bearing
            steady = previous is not None and abs(street.wrap(angle-previous)) <= street.STRAIGHT
            previous = angle
            if steady:
                route.locate(at, None)
                route.axis = angle
            return steady
        self.wait(placed, 8, '传送后没有认出落点和巡逻点方向')
        self.sure = None
        return route, ground

    def take(self, route, ground, ready=READY):
        """玩家从落点走，按 F10 结束。返回走过的点、捡到的、用时，和是不是丢了定位。"""
        points, pickups = [dict(位置=[0, 0])], self.pickups()
        presses = deque()
        watch = SpaceWatch(lambda _, t: presses.append(t), lambda *_: None)
        try:
            self.say(ready)
            began = street.monotonic()
            lost = self.capture(route, ground, points, pickups, presses, began)
            seconds = street.monotonic()-began
        finally:
            watch.stop()
        if lost:
            self.say('小地图定位丢失，已停下')
        if len(points) == 1:
            raise RuntimeError('没有录到可走的路段，未保存路线')
        return points, pickups, round(seconds, 2), lost

    def record(self, routes, spot):
        points, pickups, seconds, lost = self.take(*self.land(spot))
        stamp = now()
        name = f'{spot} {stamp}'
        routes.saved[name] = dict(巡逻点=str(spot), 日期=stamp, 轨迹=clean(points), 原始轨迹=points, 录制秒数=seconds)
        routes.save()
        if lost:
            return f'小地图定位丢失，已保存前面的路段「{name}」'
        return f'已录好路线「{name}」，{summary(pickups.total)}'

    def capture(self, route, ground, points, pickups, presses, seen):
        previous = None
        marks = []
        self.by_f10 = False

        def mark(sample):
            frame, xy, yaw, index = sample
            marks.append((index, dict(位置=xy, 朝向=round(float(street.wrap(yaw-route.axis)), 1),
                                      翻越=bool(street.street_ui.can_climb(frame, self.task)))))

        while True:
            try:
                # 保留租约、窗口和急停检查。直接取帧，避免任务的取帧入口自动点击弹窗。断线时等它恢复，接着录。
                check = partial(BountyRun.guard, self)
                check()
                frame = read_frame(self.gate, self.task, self.native, check, capture=self.task.executor.next_frame)
            except Exception as error:
                # 开了 F10 快捷开关时框架会直接停用任务。这里和点停止一样，只保存，不再输入。
                if str(error) != F10 and type(error).__name__ != 'TaskDisabledException':
                    raise
                self.by_f10 = str(error) == F10
                finished = True
            else:
                finished = self.arrived(frame)
            if finished:
                if presses and previous:
                    mark(previous)
                lost = False
                break
            t = street.monotonic()
            at = ground(frame, t) if self.walkable(frame) else None
            if at is None:
                previous = None
                presses.clear()
                if t-seen < street.LOST:
                    continue
                lost = True
                break
            xy = [round(float(v), 2) for v in route.local(at)]     # 小地图给的是 numpy 数，不转就存不了盘
            gap = dist(xy, points[-1]['位置'])
            if gap > self.leap:
                lost = True
                break
            found = pickups.see(frame, self.task)
            if found or gap >= .7:
                point = dict(位置=xy)
                if found:
                    point['拾取'] = found
                    self.task.info_set('沿途拾取', summary(pickups.total))
                points.append(point)
            sample = frame, xy, at[2], len(points)-1
            # 按键记的是实际时间，这里的时钟不含断线。
            while presses and presses[0]-offline() <= t:
                pressed = presses.popleft()-offline()
                mark(previous if previous and pressed-seen < t-pressed else sample)
            previous, seen = sample, t
        # 按键时下一点可能还没录到。只比较当时前后两点，免得记到折返时经过的同一处。
        for index, jump in marks:
            point = min(points[index:index+2], key=lambda p: dist(jump['位置'], p['位置']))
            point['空格'] = jump
        return lost

    def cross(self, route, ground, observe, point, target):
        """在记下的地方朝下一段跳。只算沿路前进的距离，贴墙横滑不算翻过。"""
        x, y = point['位置']
        angle = point['空格']['朝向']
        # 剪掉折返后，相邻点可能比录制间距还近，沿用按键时的朝向。
        if dist(target, (x, y)) >= .7:
            angle = degrees(atan2(target[0]-x, target[1]-y))
        u, v = ahead(angle)

        def look():
            frame = self.frame()
            at = ground(frame, street.monotonic()) if self.walkable(frame) else None
            if at is None:
                raise RuntimeError('采集路线走不通或定位丢失，已停下')
            observe(frame)
            return frame, at

        def forward():
            nonlocal jumped
            frame, at = look()
            if not jumped:
                if abs(street.wrap(route.axis+angle-at[2])) > street.STRAIGHT:
                    return True
                self.jump(frame, 0)
                jumped = True
                return False
            return past(at)

        def past(at):
            a, b = route.local(at)
            return (a-x)*u+(b-y)*v > .55 and (a-x0)*u+(b-y0)*v > street.DRIFT

        self.check_turn()
        self.task.sleep(turn_rate.SETTLE)
        _, at = look()
        if dist(route.local(at), (x, y)) > 1:
            return
        attempt = 0
        while attempt < 2:
            attempt += 1
            turn = street.wrap(route.axis+angle-at[2])
            if abs(turn) > street.STRAIGHT:
                self.shift(turn_rate.TURN.units(turn))
                self.task.sleep(turn_rate.SETTLE)
                _, at = look()
            if abs(street.wrap(route.axis+angle-at[2])) > street.STRAIGHT:
                continue
            x0, y0 = route.local(at)
            jumped, before = False, recoveries()
            with release_on_reconnect():
                self.native.activity_keys(('w',), street.LAND, self.guard, release_when=forward)
            _, at = look()
            if past(at):
                return
            if recoveries() != before:
                attempt -= 1        # 断线打断的这一跳不算，恢复后重新跳
            elif jumped and attempt == 1:
                route.blocked.append(route.offset+route.index-1)
                self.native.activity_keys(('s',), .18, self.guard)
                _, at = look()
        return (*at[:2], *ahead(route.axis+angle))

    def start(self, road):
        """到录这条路时的落点。"""
        return self.land(SPOT[road['巡逻点']])

    def picked(self, text):
        self.task.info_set('本条拾取', text)

    def walk(self, road):
        route, ground = self.start(road)
        self.say('沿录好的路线走')
        self.picked('还没捡到材料')
        pickups = self.pickups()
        began = since = street.monotonic()
        self.stretches, self.missed = [], []
        passed = 0

        def progress(index):
            nonlocal passed, since
            if index > passed:
                t = street.monotonic()
                self.stretches.append((passed, index, t-since))
                passed, since = index, t

        def observe(frame):
            if route.path and route.index > 1:
                progress(route.offset+route.index-1)
            if pickups.see(frame, self.task):
                self.picked(summary(pickups.total))

        # 旧文件只在走的时候剪，保留文件里的原路。
        points = road['轨迹'] if '原始轨迹' in road else clean(road['轨迹'])
        start, wall = 0, None
        failed = []

        def follow(route):
            nonlocal wall
            if route.path:
                way = TrailWay(route)
                way.checked.extend(failed)
                if wall:
                    way.walls.append(wall)
                reached = self.walk_street(route, ground, observe=observe, way=way, timeout=12)
                wall = None
                if not reached:
                    return reached
            if '空格' in point:
                target = points[min(i+1, len(points)-1)]['位置']
                wall = self.cross(route, ground, observe, point, target)
                if wall:
                    route.blocked.append(i)
                    failed.append(wall[:2])
            return True

        i = 0
        while i < len(points):
            point = points[i]
            if '空格' not in point and not point.get('拾取') and i < len(points)-1:
                i += 1
                continue
            route.path = [p['位置'] for p in points[start:i+1]] if start < i else []
            route.index, route.offset = 1, start
            done = self.warily(follow, route)
            if done is None:
                raise RuntimeError('采集路线走不通或定位丢失，已停下')
            end = i if done else start+route.index
            progress(end)
            if not done:
                self.missed.append(f'第 {end-1} 到 {end} 点')
                self.say(self.missed[-1]+'走不通，跳过这一段')
                i = end+1
                while i < len(points)-1 and not points[i].get('拾取'):
                    i += 1
                start = i-1
            else:
                start, i = i, i+1
        self.elapsed = street.monotonic()-began
        self.task.log_info('路段用时 ' + '、'.join(f'{a} 到 {b} 点 {t:.1f} 秒' for a, b, t in self.stretches))
        self.blocked = list(dict.fromkeys(route.blocked))
        end = street.monotonic()+self.linger
        while street.monotonic() < end:
            frame = self.frame()
            if self.walkable(frame):
                observe(frame)
        return pickups.total

    def check_settings(self, routes):
        config = self.task.config
        self.record_start = None
        if config.get(RECORD) is True:
            self.record_start = SPOT.get(config.get(START))
            if not self.record_start:
                raise RuntimeError('请先选择录制的起点巡逻点')
            return
        chosen, roads = config.get(ROADS), routes.all
        if not isinstance(chosen, list) or not chosen or any(not isinstance(n, str) or n not in roads for n in chosen):
            raise RuntimeError('请先录制或选择已有的采集路线')
        self.chosen = [(n, roads[n]) for n in chosen]
        self.rounds = config.get(ROUNDS, 1)
        if type(self.rounds) is not int or self.rounds < 1:
            raise RuntimeError('采集轮数要填正整数')

    def run(self, routes):
        self.task.info_set('当前模块', self.NAME)
        if self.record_start:
            return self.record(routes, self.record_start)
        total, walked, skipped = Counter(), 0, []
        for _ in range(self.rounds):
            for name, road in self.chosen:
                self.say(routes.description(name))
                found = self.walk(road)
                total.update(found)
                walked += 1
                timing = f'回走 {self.elapsed:.1f} 秒，' + (f'录制 {road["录制秒数"]:.1f} 秒' if '录制秒数' in road else '录制用时未知')
                if self.blocked:
                    timing += '，受阻点 ' + '、'.join(map(str, self.blocked))
                if self.missed:
                    missing = '、'.join(self.missed)
                    skipped.append(f'第 {walked} 条路线的{missing}')
                    timing += '，跳过'+missing
                else:
                    routes.last[name] = now()
                    routes.save()
                self.task.info_set(f'第 {walked} 条路线', f'{name}，{summary(found)}，{timing}')
        detail = '，'+timing if walked == 1 else ''
        if skipped:
            return f'采集有路段未走完，{summary(total)}' + (detail or '，跳过'+'、'.join(skipped))
        return f'走完 {walked} 条路线，{summary(total)}{detail}'
