"""战后只跟本场宝箱。沿用标记寻路的进度判断、绕行和持键松键，屏边只给转向。"""
from math import asin, copysign, degrees, radians, sin

import numpy as np

from src.daily_flow import turn_rate
from src.daily_flow.modules import marker_walk as mw
from src.daily_flow.modules.marker_vision import Stillness, screen_bearing
from src.daily_flow.modules.training_vision import Scene


def bearing(view):
    point = view.reward_marker or view.reward_edge
    angle = screen_bearing(*point, edge=bool(view.reward_edge))
    if view.reward_edge:
        # 宝箱悬在高处，转到身后图标也可能在上半圈。两场录像逐段量转角，
        # y=346、392 时还差约 43、60～75 度，432～452 时约 100～155 度。
        # 只在这一段粗估，转后看新帧，不能靠屏边读数校正灵敏度。
        if 346 <= point[1] <= 452:
            return copysign(np.interp(point[1], (346, 392, 432), (43, 65, 120)), angle)
        return angle
    # 画内的角度是从镜头看的。角色在镜头前面，近处需要转得更多。
    if view.reward_distance:
        offset = turn_rate.BOOM * sin(radians(angle))
        angle += degrees(asin(max(-1., min(1., offset/view.reward_distance))))
    return angle


class RewardWalker(mw.Walker):
    def _can_jump(self, sight, metres):
        return False    # 量过转角后沿用宝箱绕行，只有未量到时的小步接近才试跳。

    def _blocked(self, bearing):
        end = super()._blocked(bearing)
        if not end:
            # 宝箱不能靠小地图复核。绕行也要让它留在画内，退到屏边就松键重新对准。
            self.detour[1] = 25
        return end

    def _turn(self, error, why):
        units = max(-20000, min(20000, turn_rate.TURN.units(error)))
        return self._send(mw.Intent(mw.TURN, why, step=units))

    def _go(self, reach, why, error=0.):
        # 包括最后几米也要边走边看，第一张交互提示就松键。
        if abs(error) > (self.limits.swerve if self.walking else self.limits.front):
            return self._turn(error, why)
        step = 0 if abs(error) < 2 else turn_rate.TURN.units(max(-3., min(3., error*.6)))
        return self._send(mw.Intent(mw.WALK, why, step=step, seconds=max(.12, min(6., reach))))

    def decide(self, sight, walking=False):
        if self.detour and (sight.rough or self.detour[3] and self.detour[2] <= self.lag):
            self._restart()
        if sight.rough:
            self.last = sight
            return self._turn(sight.bearing, '屏边转向')
        if sight.metres is None and not self.detour:
            # 强光下近点常常读不到米数。只认连续出现的宝箱，短按后重看。
            self.last, self.walking = sight, walking
            return self._go(.12, '核对宝箱位置', sight.bearing)
        return super().decide(sight, walking)


def _apart(a, b):
    return max(abs(a[0]-b[0]), abs(a[1]-b[1]))


class _Spots:
    """标记先后停过的位置。在两处之间来回换，是旁边还有一个标记。

    两个标记也会成对出现（甲、甲、乙、乙），只看两张会以为已经站稳，所以同一处连着 4 张才算。"""
    STEADY = 4

    def __init__(self):
        self.trail, self.held, self.steady = [], 0, False

    def forget(self):
        """自己转了视角，或标记不见了：旧位置不能再拿来比。"""
        self.trail, self.held = [], 0

    def add(self, point):
        """记下这一张。分不清是哪一个标记时返回 True。"""
        trail = self.trail
        if trail and _apart(point, trail[-1]) <= 42:
            trail[-1] = point
            self.held += 1
        else:
            self.steady = self.steady and not trail
            trail.append(point)
            self.held = 1
        if self.held >= self.STEADY:
            self.steady, self.trail = True, [point]
        return (len(trail) >= 4 and _apart(trail[-1], trail[-3]) <= 42
                and _apart(trail[-2], trail[-4]) <= 42)


def walk_reward(task, native, sample, guard, measure_turn, search, clock, anchor):
    walker = RewardWalker(mw.Limits(front=5, swerve=12, arrive=2, total=60))
    stillness = Stillness()
    start = last_seen = clock()
    previous = Scene()
    pending = None
    frame = holds = misses = 0
    steered = start-turn_rate.SETTLE
    correction = None
    # 还没走近时，标记消失 5 秒就停。已经走近之后，被挡住可以再等一会儿。
    lost_before, lost_after = 5., 12.
    linked = approached = False
    trusted = None
    seen_point = farther = False
    spots = _Spots()

    def turn(units, check):
        nonlocal pending, previous, anchor
        search.before_turn(previous)
        if search.exhausted() or search.aimed >= 12:
            raise RuntimeError('接近目标未完成，未继续移动')
        native.view_turn(units, check)
        search.after_turn('turned', aimed=True)
        pending = previous, units
        previous, anchor = Scene(), None
        spots.forget()
        task.sleep(turn_rate.SETTLE)

    def steer(units, check):
        nonlocal steered, correction
        if clock()-steered >= turn_rate.SETTLE:
            native.view_turn(units, check)
            steered = clock()
            correction = bearing(previous), units*turn_rate.TURN.value

    def recheck():
        nonlocal previous, last_seen, correction
        measure_turn(guard)
        previous, correction = Scene(), None
        spots.forget()
        last_seen = clock()
        return mw.Intent(mw.LOOK, '重测后重新确认宝箱')

    def look(walking=False):
        nonlocal previous, anchor, last_seen, pending, frame, holds, misses, correction
        nonlocal linked, approached, trusted, seen_point, farther
        guard()
        now = clock()
        view = sample(True)
        guard()
        frame += 1
        old, previous = previous, view
        point = view.reward_marker or view.reward_edge
        if clock()-start >= walker.limits.total:
            return mw.stop(f'走向宝箱已达 {walker.limits.total:g} 秒')
        if clock()-last_seen >= (lost_after if approached else lost_before):
            # 这一段里一个标记点都没再出现，和「看见了但对不上」分开说。
            if point is None and view.page != 'reward_prompt' and not seen_point:
                return mw.stop('未重获同一领奖标记：完全没有领奖标记')
            return mw.stop('未重获同一领奖标记')
        if view.page == 'reward_prompt' and old.page == view.page:
            return mw.Intent(mw.ARRIVED, '已确认领取奖励')
        if not view.page.startswith('reward_') and view.page != 'unknown':
            return mw.stop('战后页面已变化')

        def wait():
            if not walking:
                task.sleep(.08)
            return mw.Intent(mw.LOOK, '原地复核宝箱')

        before = old.reward_marker or old.reward_edge
        if not point or view.page != old.page:
            linked = False
        if not point:
            spots.forget()
            return wait()
        seen_point = True
        if spots.add(point):
            return mw.stop('旁边多了一个领奖标记，分不清是哪一个，未按交互')
        if not before or view.page != old.page or not spots.steady:
            return wait()
        x, y = point
        if _apart(point, before) > 42:
            return wait()
        # 横 180、纵 140 的门限不动。标记一直没丢、只是跳离上次的位置时，换成新位置接着走。
        if anchor and (abs(x-anchor[0]) > 180 or abs(y-anchor[1]) > 140) and not linked:
            return wait()
        distance = view.reward_distance
        if distance is not None:
            if distance >= 100:
                return wait()
            # 和上一张差得多就先松键再看。回到上次可信的米数附近，说明刚才那张读错了，直接接着走。
            jumped = old.reward_distance is not None and abs(distance-old.reward_distance) > 3
            if jumped and (trusted is None or abs(distance-trusted) > 3):
                return wait()
            if not walker.detour and walker.leg is not None and distance > walker.leg and (walking or farther):
                if distance-walker.leg > 3:
                    # 真走过头是一米一米变远。一下多出三米以上，是先前把米数读小了，松键按现在的重新算。
                    walker.leg, farther = distance, False
                    return wait()
                if farther:
                    return mw.stop('前进后距离增大，疑似越过宝箱')
                # 只有一张变远可能是读错。先松键，下一张还是更远才算走过头。
                farther = True
                return wait()
            farther = False
        elif walking and not walker.detour and old.reward_distance is not None:
            # 短步不能缩短已经按下的 W，先松键再看。
            return wait()
        if trusted is not None and distance is not None and distance < trusted:
            approached = True
        if distance is not None:
            trusted = distance
        linked, seen_point = True, False
        last_seen, anchor = clock(), point
        angle = bearing(view)
        # 大转向碰巧对准了，行进微调仍可能被放大。走动中的位移不能拿来量转速，
        # 明显转过头时先松键，等宝箱重新稳定再站着量。
        if correction and (not walking or now-steered >= turn_rate.SETTLE):
            initial, expected = correction
            if (initial-angle)/expected > 2 and measure_turn:
                return wait() if walking else recheck()
            correction = None
        if pending:
            source, units = pending
            pending = None
            wanted = units*turn_rate.TURN.value
            actual = None
            if abs(wanted) <= turn_rate.FURTHEST and source.picture is not None and view.picture is not None:
                actual = turn_rate.turned(source.picture, view.picture)
            learned = actual is not None and abs(actual) >= 2 and turn_rate.TURN.learn(units, actual)
            error = abs(mw.wrap(angle-walker.aim))
            misses = misses+1 if error >= abs(mw.wrap(bearing(source)-walker.aim))-2 else 0
            measured = f'实转 {actual:+.1f} 度' if actual is not None else '转角未量出'
            task.info_set('历练转向诊断', f'预计转 {wanted:+.1f} 度，{measured}，宝箱还偏 {angle:+.1f} 度')
            if misses >= 3:
                return mw.stop('转向后宝箱仍未靠近正前方')
            remaining = mw.wrap(bearing(source)-wanted)
            off = not source.reward_edge and abs(mw.wrap(angle-remaining)) > 12
            if not learned and (misses or off) and measure_turn:
                # 两帧相差超过 35 度就比不出来。放大后可能连方向都变了，原地重测，旧图不再授权。
                return recheck()
        still = view.picture is not None and stillness(view.picture)
        sight = mw.Sight(now, frame, angle, distance, still, bool(view.reward_edge), arrived=False)
        intent = walker.decide(sight, walking)
        if intent.action == mw.SIDE or walking and intent.action == mw.TURN:
            # 丢标不横移。行进中需要大转向时先松键，站稳再看。
            return wait()
        if intent.action == mw.WALK and not walking:
            holds += 1
            if holds > 36:
                return mw.stop('前进已达本场上限')
            task.info_set('历练导航', intent.reason + (f'，距宝箱 {distance} 米' if distance is not None else ''))
        return intent

    end = mw.follow(native, look, guard, turn, steer)
    if end.action != mw.ARRIVED:
        # 宝箱还没领。退出副本会把这一场奖励丢掉，所以停在这里，不替玩家退出。
        raise RuntimeError(f'近点横移或前进未确认领奖：{end.reason}。退出副本会丢掉未领的奖励，所以不退出')
    return previous
