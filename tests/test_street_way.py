"""在街上绕开过不去的地方：只看决定，不启动游戏，不读画面，不发输入。"""
from math import cos, hypot, radians, sin
import unittest

from src.daily_flow.modules import street_map
from src.daily_flow.modules.street_way import SPEED, Way
from tests.test_street_map import blank


def push(way, start, heading, moves, seconds=1.):
    """从 start 起按着 W 朝 heading 推；moves 是 (每秒往右几米, 往上几米)。返回记下了几处。"""
    known, (x, z) = len(way.walls), start
    way.rest()
    for k in range(round(seconds*10)+1):
        way.blocked(k*.1, (x+moves[0]*k*.1, z+moves[1]*k*.1, heading))
    return len(way.walls)-known


def steps(heading, speed):
    return speed*sin(radians(heading)), speed*cos(radians(heading))


class WayTest(unittest.TestCase):
    def test_repeated_turnarounds_leave_the_uncertain_area_by_marker(self):
        way = Way(read_map=lambda frame: frame)
        grid = blank()
        c = street_map.RADIUS
        grid[c-30:c+12, c-10] = grid[c-30:c+12, c+10] = street_map.BLOCKED
        grid[c-30, c-10:c+11] = street_map.BLOCKED
        at = 0., 0., 0.
        way.mark(at, 0, 60)
        self.assertGreater(abs(way.turn(0, at, grid, 0)), 90)
        back = 0., -2., 180.
        way.mark(back, -180, 62)
        self.assertEqual(way.turn(1, back, blank(), -180), -180)
        self.assertEqual(way.note, '小地图看不清，直接朝目标走')
        outside = 0., 20., 0.
        way.mark(outside, 0, 40)
        self.assertGreater(abs(way.turn(2, outside, grid, 0)), 90)

    def test_map_is_optional_and_an_uncertain_route_is_discarded(self):
        at = 0., 0., 0.
        road = blank()
        c = street_map.RADIUS
        road[c-24:c-8, c-4:c+35] = street_map.BLOCKED
        plain, guided = Way(), Way(read_map=lambda frame: frame)
        for way in plain, guided:
            way.mark(at, 0, 26)
        self.assertEqual(plain.turn(0, at, road, 0), 0)
        self.assertLess(guided.turn(0, at, road, 0), -10)
        fog = road.copy()
        fog[:c-22] = street_map.UNKNOWN
        closed = road.copy()
        closed[c-round(26/street_map.CELL), c] = street_map.BLOCKED
        for grid in (fog, closed, None):
            self.assertEqual(guided.turn(.5, at, grid, 0), 0)
        self.assertLess(guided.turn(1, at, road, 0), -10)

    def test_only_two_failed_jumps_block_the_same_place_after_walking_and_turning(self):
        for progress in (0, 4):
            way = Way(read_map=lambda frame: frame)
            here = 8., 11., 90.
            way.mark(here, 0., 40.)
            way.turn(0., here, blank(), 0.)
            way.jump(0., here, True)
            self.assertEqual(way.jump(1., here, True), 0)
            self.assertEqual(way.walls, [])
            self.assertEqual(abs(way.jump(2., here, True)), 25)
            self.assertIsNone(way.next)       # 有小地图路线，第二跳也用不上老绕行
            self.assertEqual(way.obstacles(here), [])
            self.assertIsNone(way.jump(3., (8.+progress, 11., 115.), True))
            if progress:
                self.assertEqual(way.obstacles(here), [])
                self.assertEqual(way.walls, [])
            else:
                self.assertGreater(abs(way.turn(3., here, blank(), 0)), 30)
                moved = 6., 14., 180.
                way.mark(moved, -90., 42.)
                (right, forward), = way.obstacles(moved)
                self.assertAlmostEqual(right, -4)
                self.assertAlmostEqual(forward, 3)

    def test_the_same_railing_keeps_the_map_unreliable_until_clear(self):
        way = Way(read_map=lambda frame: frame)
        for x in (0., 5., 10., 15., 20.):
            at = x, 0., 0.
            way.mark(at, 0., 60.)
            way.rest()
            way.jump(x, at, True)
            angle = way.jump(x+1, at, True)
            if x == 0:
                self.assertEqual(angle, 0)
                way.jump(2., at, True)
                way.jump(3., at, True)
            else:
                self.assertIsNone(angle)
                self.assertGreater(abs(way.turn(x+2, at, blank(), 0.)), 30)
        self.assertEqual(len(way.stops), 1)

    def test_jump_clears_the_wall_only_after_crossing_it(self):
        for crossed in (True, False):
            way = Way()
            here = 0., 0., 0.
            way.mark(here, 0., 40.)
            self.assertIsNone(way.jump(0., here, True))
            self.assertEqual(way.jump(.9, here, True), 0)
            self.assertIsNone(way.jump(1.5, here, True))
            if crossed:
                self.assertIsNone(way.jump(2., (0., 4., 0.), True))
                self.assertEqual(way.walls, [])
            else:
                self.assertEqual(abs(way.jump(2., here, True)), 25)
                self.assertIsNone(way.jump(3.1, (3., 0., 25.), True))    # 只沿着墙滑了几米
                self.assertEqual(len(way.walls), 1)
                for t in (4., 5., 6., 7.):
                    self.assertIsNone(way.jump(t, here, True))

    def test_a_new_block_during_a_detour_gets_only_one_jump(self):
        way = Way()
        way.mark((0., 0., 0.), 0., 40.)
        push(way, (0., 0.), 0., (0., 0.))
        way.turn(2., (0., 0., 0.))
        here = 8., 0., 90.
        self.assertIsNone(way.jump(3., here, True))
        self.assertEqual(way.jump(4., here, True), 0)
        self.assertIsNone(way.jump(5., here, True))
        self.assertEqual(len(way.walls), 2)

    def test_no_jump_without_permission_or_while_moving(self):
        for allowed, speed in ((False, 0.), (True, SPEED)):
            way = Way()
            for t in range(5):
                self.assertIsNone(way.jump(t, (0., speed*t, 0.), allowed))

    def test_nothing_in_the_way_is_a_straight_walk(self):
        way = Way()
        way.mark((3., 4., 20.), 30., 50.)
        self.assertAlmostEqual(way.turn(0., (3., 4., 20.)), 30)
        self.assertAlmostEqual(way.far, 50)
        self.assertEqual(push(way, (3., 4.), 50, steps(50, SPEED)), 0)
        self.assertEqual(push(way, (3., 4.), 50, steps(50, .7*SPEED)), 0)       # 上台阶慢一点，不是墙
        self.assertEqual(push(way, (3., 4.), 50, steps(70, SPEED)), 0)          # 擦着什么走，几乎没慢

    def test_slow_steps_towards_the_goal_do_not_make_a_wall(self):
        for speed in (.6, 1., 1.8):
            way = Way()
            self.assertEqual(push(way, (3., 4.), 50, steps(50, speed), 6.), 0)

    def test_terrace_with_a_gap_and_a_wall_next_to_the_railing(self):
        way = Way(read_map=lambda frame: frame)
        here = 3.910, -4.661, 111.5
        way.mark(here, 51.892)
        way.walls.append((4., -5., .93, -.37))
        reads = []

        def climb():
            reads.append(True)
            return True

        self.assertIsNone(way.jump(0., here, True, climb))
        self.assertEqual(reads, [])
        self.assertEqual(way.jump(1.61, (3.911, -4.655, 111.5), True, climb), 0)
        self.assertEqual(abs(way.jump(3.21, here, True, climb)), 25)
        for t in range(5, 10):
            self.assertIsNone(way.jump(t, here, True, climb))
        self.assertEqual(len(reads), 1)
        self.assertEqual(len(way.stops), 1)

    def test_a_wall_without_a_climb_prompt_is_checked_only_once(self):
        way = Way()
        here = 3.910, -4.661, 111.5
        way.walls.append((4., -5., .93, -.37))
        reads = []
        for t in range(8):
            self.assertIsNone(way.jump(t, here, True, lambda: reads.append(t)))
        self.assertEqual(reads, [1])
        self.assertEqual(way.unsure, here[:2])

    def test_a_turn_on_the_way_is_no_wall(self):
        """边走边转 45 度：前半秒是照原来的朝向走的，不是被挡住了。"""
        way, (x, z) = Way(), (0., 0.)
        for k in range(16):
            yaw = 45 if k >= 6 else 0
            self.assertFalse(way.blocked(k*.25, (x, z, yaw)), k)
            dx, dz = steps(yaw, SPEED*.25)
            x, z = x+dx, z+dz

    def test_a_wall_ahead_is_walked_around(self):
        way = Way()
        way.mark((0., 0., 0.), 0., 40.)
        self.assertEqual(push(way, (0., 10.), 0, (0, 0)), 1)
        x, z, u, v = way.walls[0]
        self.assertEqual((x, z, round(u, 6), round(v, 6)), (0, 10, 0, 1))
        self.assertGreater(abs(way.turn(1., (0., 10., 0.))), 30)

    def test_sliding_along_a_wall_tells_on_which_side_it_is(self):
        """朝东北推，只往东走：墙在北边。"""
        way = Way()
        self.assertGreaterEqual(push(way, (0., 0.), 45, (SPEED*sin(radians(45)), 0)), 1)
        _, _, u, v = way.walls[0]
        self.assertAlmostEqual(u, 0, delta=.1)
        self.assertAlmostEqual(v, 1, delta=.1)

    def test_out_of_a_dead_end_the_way_it_came(self):
        """标记在正北，北、东、西都撞过了，从南边进来的：往南退出去。"""
        way = Way()
        for k in range(12):
            way.blocked(k*.25, (0., -12.+k, 0.))
        way.mark((0., 0., 0.), 0., 40.)
        for spot, heading in (((0., 0.), 0), ((2., 0.), 0), ((-2., 0.), 0), ((3., -2.), 90), ((-3., -2.), -90), ((3., -5.), 90), ((-3., -5.), -90)):
            self.assertEqual(push(way, spot, heading, (0, 0)), 1)
        x, z = way.plan((0., -1.))
        self.assertLess(z, -4)

    def test_a_long_wall_is_not_forgotten_from_afar(self):
        """往回走到看不见那排房子了，也不能掉头再走回去。"""
        way = Way()
        way.mark((0., 0., 0.), 0., 200.)
        for x in range(-30, 31, 5):
            self.assertEqual(push(way, (x, 80.), 0, (0, 0)), 1)
        for z in range(5, 60, 5):
            way.planned = -9.
            self.assertGreater(abs(way.turn(0., (0., z, 0.))), 10, z)

    def test_one_wrong_distance_does_not_move_the_goal(self):
        way = Way()
        here = 0., 0., 0.
        way.mark(here, 0., 60.)
        way.mark(here, 0., 6.)
        self.assertAlmostEqual(way.far, 60)
        way.mark(here, 0., None)
        way.mark(here, 0., 60.)
        self.assertAlmostEqual(way.far, 60)
        for _ in range(3):                  # 一直读到同一个数，就是原来记错了
            way.mark(here, 0., 20.)
        self.assertAlmostEqual(hypot(*way.goal), 20)

    def test_the_mark_out_of_sight_is_remembered(self):
        way = Way()
        way.mark((0., 0., 0.), 90., 30.)
        way.mark((10., 0., 0.))
        self.assertAlmostEqual(way.far, 20)


if __name__ == '__main__':
    unittest.main()
