"""走进下一间房、走到房间里的东西旁边。房间是合成的（见 hotel_walk_sim.py），时钟和输入是替身，不读截图、不连游戏。"""
from dataclasses import replace
from itertools import product
from math import cos, radians, sin
from statistics import median
from types import SimpleNamespace as NS
from unittest.mock import patch
import unittest

from src.daily_flow.key_runtime import hold_keys
from src.daily_flow.modules import hotel_walk as hw
from src.daily_flow.modules.hotel_gate import Gate
from src.daily_flow.modules.hotel_walk import ARRIVED, FIGHTS, GONE, PASSED, STOP, Door, Look, walk_through, walk_to
from tests import hotel_walk_sim as sim


class SimulatedWalkTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(hw.turn_rate, 'TURN', hw.turn_rate.TurnRate()))
        hw.turn_rate.TURN.learn(1, hw.turn_rate.START)

    def walk(self, room, seconds, limit=25.):
        """走得到，每次输入都合规，也没有拖太久。"""
        result = sim.run(room, limit=limit)
        self.assertTrue(result.passed, f'{result.reason}，用了 {result.seconds} 秒')
        self.assertEqual(result.violations, 0)
        self.assertLess(result.seconds, seconds)
        return result

    # ---- 门 ----
    def test_door_straight_ahead_takes_one_run(self):
        result = self.walk(sim.hall('空房间直走'), 4)
        self.assertEqual([keys for keys, _ in result.calls if keys not in ('see', 'turn')], ['w'])

    def test_open_double_doors_from_the_front_and_along_the_wall(self):
        for room in sim.double_doors():
            with self.subTest(room.name):
                result = self.walk(room, 30)
                self.assertEqual(result.through.kind, '战斗门')
                self.assertLessEqual(result.walker.misses, 3)
                if len(room.exits) > 1:          # 两次实录的起点
                    self.assertLessEqual(result.walker.misses, 1)
                if not room.at[0]:
                    self.assertEqual(result.walker.misses, 0)
                    self.assertEqual([k for k, _ in result.calls if k in hw.RUNS], ['w'])

    def test_room_9_finds_the_door_again_after_turning_towards_the_wall(self):
        """12 月 25 日第 9 间，特意贴右墙起步。按日志估算，补给门在起点左边 6.8 米、前方 5.7 米。"""
        door = sim.exit_far(0, 10, '补给门')
        blocks = (*sim.closed(-20, -14, 20, 10, (door,)), sim.wing(door, 1),
                  sim.pillar(1.4, 9.7, .2), sim.pillar(-1.4, 9.7, .2))
        room = sim.Room('第 9 间', (door,), blocks, at=(8.8, 9.6), yaw=-37, down=9, high=1.8, full=.08, touch=.7)
        result = self.walk(room, 40)
        self.assertEqual(result.through, door)
        self.assertGreater(result.walker.misses, 0)

    def test_detour_after_a_new_search_avoids_the_last_direction(self):
        walker = hw.DoorWalker()
        walker.goal = hw.Place('补给门', (0., 8.), 0., 0.)
        walker.doors = [walker.goal]
        walker.failed = -55.
        walker._around_door()
        first = walker.front
        walker._go(Look(.5, 1))
        walker._around_door()                    # 准备换边，还没走就丢了门标
        walker.turned = 40.
        walker._go(Look(1., 2, full=True))
        self.assertIsNone(walker.goal)
        walker.goal = hw.Place('补给门', (0., 8.), 2., 40.)
        walker.failed = 290.
        walker._around_door()
        self.assertGreater(abs(hw.wrap(walker.front-first)), 90)

    def test_mark_above_the_picture_is_not_lost(self):
        """离门三米以内，门标已经到了画面顶上外面：看不到也接着往门里走，不原地环视。"""
        walker = hw.DoorWalker()
        walker.goal = goal = hw.Place('战斗门', (0., 3.), 0., 0.)
        walker.doors, walker.ran = [goal], (0., 6.)
        for n in (1, 2, 3):
            intent = walker._go(Look(float(n), n, full=True))
            self.assertEqual((intent.action, walker.goal, walker.lost), ('w', goal, 0))

    def test_steps_back_once_before_looking_around(self):
        """离门还有几米却看不到门标：先退几步让它回到画面里，看到就接着走，不当成走错了门去绕路。"""
        walker = hw.DoorWalker()
        walker.goal = goal = hw.Place('战斗门', (0., 4.5), 0., 0.)
        walker.doors, walker.ran = [goal], (0., 6.)
        self.assertEqual(walker._go(Look(1., 1, full=True)).action, 's')
        self.assertEqual(walker._go(Look(1.1, 2)).action, 's')
        goal.t = 1.2                             # 看到了
        self.assertEqual(walker._go(Look(1.2, 3)).action, 'w')
        self.assertEqual((walker.goal, walker.front, walker.misses), (goal, None, 0))
        walker = hw.DoorWalker()                 # 刚起步，背后可能是墙，退了也没用
        walker.goal = hw.Place('战斗门', (0., 4.5), 0., 0.)
        walker.doors = [walker.goal]
        self.assertNotEqual(walker._go(Look(1., 1, full=True)).action, 's')

    def test_slide_after_letting_go_is_counted(self):
        """全速时松键还要滑一米多。停下来量转角要两三秒，这一米多漏算，就以为离门还远。"""
        walker = hw.DoorWalker()
        walker.last, walker.v = Look(0., 1), (0., hw.SPEED)
        walker._moved(Look(2., 2), False)
        self.assertAlmostEqual(walker.at[1], hw.SPEED**2/2/hw.SLOW, delta=.01)

    def test_door_mark_after_backing_up_guides_the_detour(self):
        """两次实录里，推算已经过了门，退开后门标都在来路左边。也测左右对调。"""
        for x, y, key in ((644, 31, 'a'), (632, 26, 'a'), (900, 31, 'd')):
            with self.subTest(x=x):
                walker = hw.DoorWalker()
                walker.goal = hw.Place('战斗门', (0., 0.), 0., 0.)
                walker.doors = [walker.goal]
                walker.at, walker.line, walker.keys = (0., 2.1), 0., 'w'
                self.assertEqual(walker.decide(Look(1., 1)).action, 's')
                mark = Door('战斗门', x, y, 28.)
                intent = walker.decide(Look(1.7, 2, doors=(mark,)), walking=True)
                self.assertEqual(intent.action, key)

    def test_blocked_detour_uses_the_other_side(self):
        walker = hw.DoorWalker()
        walker.goal = hw.Place('战斗门', (0., 2.), 1., 0.)
        walker.at, walker.line, walker.keys = (0., 4.1), 0., 'w'
        walker._go(Look(.5, 1))
        walker.at, walker.keys, walker.astray = (0., 0.), 's', 0.
        walker._go(Look(1., 2))
        first = walker.front
        self.assertIsNotNone(first)
        walker.keys, walker.held = walker.sent.action, hw.STUCK
        walker._go(Look(1.5, 3, still=True))
        self.assertEqual(walker.front, -first)
        self.assertGreater(abs(walker.front), 45)

    def test_losing_the_mark_during_a_detour_does_not_prove_she_moved(self):
        walker = hw.DoorWalker()
        walker.goal = hw.Place('战斗门', (0., 2.8), 0., 0.)
        walker.failed, walker.angle, walker.front = -70., 70., 0.
        walker.keys, walker.blind = 'a', 1.9
        walker.way = (0., 1.)                   # 上一侧没走完的拐点
        self.assertEqual(walker._go(Look(1., 1)).action, hw.LOOK)
        self.assertEqual(walker.front, -140.)
        self.assertIsNone(walker.way)

    def test_door_40_metres_away_is_not_taken_for_an_obstacle(self):
        """第 5 间：门标远得跑半秒也看不出靠近，那不是被挡住。"""
        for x, seed in product((0, 6, -8), range(3)):
            with self.subTest(x=x, seed=seed):
                room = sim.real(1, at=(x, 40), down=8, high=2.21, noise=1.2, seed=seed)
                self.assertFalse([text for _, text in self.walk(room, 13).notes if '挡' in text])

    def test_door_behind_is_found_and_reached(self):
        for yaw in (100, 170, -120):
            with self.subTest(yaw=yaw):
                self.walk(sim.real(1, at=(0, 19), yaw=yaw, down=5), 12)

    def test_every_measured_room_is_left_through_a_fight_door_when_there_is_one(self):
        for room in sim.cases():
            for room in (room, sim.mirror(room)):
                with self.subTest(room.name):
                    door = self.walk(room, 15).through.kind
                    self.assertTrue(door in FIGHTS or not any(e.kind in FIGHTS for e in room.exits), door)

    def test_nearer_door_of_the_wrong_kind_is_not_taken(self):
        side = sim.exit_far(0, 10, '事件门'), sim.Exit('战斗门', -7, 5, 90)            # 战斗门在侧墙上，转过去才看得到
        both = sim.exit_far(1, 6, '补给门'), sim.exit_far(-4, 6, '首领门')              # 两扇都看得到
        for doors, at in ((side, (0, 0)), (both, (1, -3))):
            room = sim.Room(doors[1].kind, doors, sim.closed(-7, -8, 7, doors[0].z, doors), at=at)
            for room in (room, sim.mirror(room)):
                with self.subTest(room.name):
                    self.assertIn(self.walk(room, 15).through.kind, FIGHTS)
        self.assertEqual(self.walk(sim.hall('只有事件门', door=sim.exit_far(0, 10, '事件门')), 10).through.kind, '事件门')

    def test_doors_are_reached_under_bad_conditions(self):
        for name, more in (('游戏放大了一次转动', dict(burst=1)), ('取帧慢', dict(full=1.5, quick=.15)), ('视角一下转到位', dict(smooth=0.)),
                           ('画面一直在动', dict(busy=True)), ('常常漏认', dict(miss=.2))):
            for room in sim.cases()[::3]:
                if more.get('busy') and '门扇' in room.name:     # 看不出画面停没停，就不知道被门扇挡住了
                    continue
                with self.subTest(name, room=room.name):
                    self.walk(replace(room, **more), 30)

    def test_detour_is_searched_nearby_only(self):
        """按着键跑的时候也要算绕路，搜得太远就有几秒没人看路。"""
        wall = [(x*1.5, 5., (0., 1.)) for x in range(-6, 7)]
        with patch.object(hw, 'heappop', wraps=hw.heappop) as steps:
            self.assertNotEqual(hw.detour((0., 4.), (0., 10.), wall), (0., 10.))
        self.assertLess(steps.call_count, 4000)

    def test_hopeless_rooms_end_with_a_reason_and_no_key_down(self):
        fence = sim.Block(-7, 5, 7, 5, .3)
        for room, reason in ((replace(sim.hall('没有门'), exits=()), '换了几个地方环视，都没看到门标，已停下'),
                             (sim.hall('矮栏杆从墙到墙', fence), '绕了 16 次仍被挡住|走向门超过 60 秒，已停下')):
            with self.subTest(room.name):
                world = sim.World(room)
                end = walk_through(world, world.see, lambda: None, wait=world.advance)
                self.assertRegex(end.reason, reason)
                self.assertEqual((end.action, world.keys, world.violations), (STOP, (), 0))

    # ---- 门标认不出来，只看得到门洞 ----
    def test_hall_sign_beats_nearby_false_doorways(self):
        """大厅里背对或侧对首领门，正前方的灯饰像门洞。先转到能读出门标，一步也不朝灯饰走。"""
        doors = (sim.exit_far(0, 22, '首领门'),)
        walls = sim.closed(-16, -16, 16, 22, doors)
        for yaw in (180, 85, -85):
            fakes = tuple(hw.rotate(x, 10, yaw) for x in (-5, 3))
            room = sim.Room('大厅', doors, walls, yaw=yaw, down=7, dim=60., miss=0., fakes=fakes)
            with self.subTest(yaw=yaw):
                result = self.walk(room, 20)
                self.assertEqual(result.walker.legs, 0)

    def test_scan_again_after_missing_a_doorway(self):
        """退开后，撞过的近门洞和没试过的远门洞同时出现。看完一圈再试远的。"""
        walker = hw.DoorWalker()
        near, far = Gate(960., 700., 200., .9), Gate(1400., 540., 120., .9)
        walker.vain.append((.73, 2.5))
        for n in range(len(hw.SCAN)+1):
            walker.decide(Look(1.+n, n, full=True, gates=(near, far) if n == 0 else ()))
            if n < len(hw.SCAN):
                self.assertIsNone(walker.goal)
        self.assertEqual(walker.goal.kind, hw.GATE)
        self.assertGreater(walker.goal.spot[0], 4.)

    def test_unreadable_marks_lead_through_the_open_doorway(self):
        """门标走到 6 米以内才认得出，或一直认不出；镜头往下看 7 度，和实机一样。"""
        for dim, rooms in ((6., sim.cases()[::2]), (.01, [room for room in sim.cases()[1::2] if '门扇' not in room.name])):
            for room in rooms:
                with self.subTest(room.name, dim=dim):
                    self.walk(replace(room, dim=dim, down=7), 30)

    def test_mark_that_becomes_readable_decides(self):
        """走近以后认得出两扇门的门标：去战斗门，不管一开始朝哪个门洞走。"""
        for x in (-3.5, 3.5):
            doors = sim.exit_far(0, 10, '事件门'), sim.exit_far(x, 10)
            room = sim.Room(f'战斗门在 {x}', doors, sim.closed(-7, -1.5, 7, 10, doors), dim=9., down=7)
            with self.subTest(room.name):
                self.assertEqual(self.walk(room, 25).through.kind, '战斗门')

    def test_known_mark_is_preferred_to_a_nearer_doorway(self):
        walker = hw.DoorWalker()
        walker.decide(Look(1., 1, True, (Door('战斗门', 1300, 300, 18),), True, gates=(Gate(900., 700., 200., .9),)))
        self.assertEqual(walker.goal.kind, '战斗门')

    def test_something_like_a_doorway_is_given_up(self):
        """墙边有别的东西看着像门洞，还离得更近：走不进去就去找别的门洞。"""
        for x, z, door in ((-5., 6., 0.), (-3., 9.8, 3.), (3., 6., -3.), (5., 9., 0.)):
            room = replace(sim.hall(f'假门洞在右 {x} 前 {z}', door=sim.exit_far(door, 10)), dim=6., down=7, fakes=((x, z),))
            with self.subTest(room.name):
                self.walk(room, 45)

    def test_every_direction_gets_its_tries_and_one_line_in_the_log(self):
        """什么都没动：每个方向认两张。镜头一直停不稳：最多认五张。几个地方都看过才停下。"""
        for shots, looks in (((), 1), (None, hw.TRIES)):
            room = replace(sim.hall('没有门'), exits=(), dim=6.)
            with self.subTest(shots=shots), patch.object(sim.World, 'openings', lambda world, camera: shots):
                result = sim.run(room)
                self.assertIn(result.reason, ('换了几个地方环视，都没看到门标，已停下', '走向门超过 60 秒，已停下'))
                lines = [text for _, text in result.notes if text.startswith('第 ')]
                self.assertEqual(lines[0], '第 1 处第 1 个方向：图标最像 0.50，名字最像 0.60，门洞最像 0.00')
                first = [keys for keys, _ in result.calls].index('turn')
                self.assertEqual([keys for keys, _ in result.calls[:first]], ['see']*looks)

    def test_passed_means_she_is_through_not_only_the_new_number(self):
        """碰到门口的光房号就变。斜着走来被门框或门扇挡住时，人还在门外。"""
        for angle, (touch, seed) in product((-50, -35, 40, 55), ((1.3, 1), (1.2, 2), (.7, 3))):
            room = sim.hall(f'偏 {angle} 度走向门', sim.table(1.55, 9.3, .4), width=12., touch=touch, seed=seed,
                            at=(9*sin(radians(angle)), 10-9*cos(radians(angle))), yaw=-angle)
            with self.subTest(room.name, touch=touch):
                self.walk(room, 14)

    def test_starting_device_behind_the_door(self):
        """它的标记和门标一样。正常穿过门以后去，或人还在门外、右边门框旁边时去。"""
        for seed in range(4):
            room = sim.beyond(sim.hall('开战点', seed=seed), 3+.3*seed, .3*(seed-1), .4*(seed % 2))
            with self.subTest('穿过门以后', seed=seed):
                world = sim.World(room)
                self.assertEqual(walk_through(world, world.see, lambda: None, wait=world.advance).action, PASSED)
                world.thing = room.device
                before = world.t
                sim.press(world, sim.START)
                self.assertTrue(world.pressed_f)
                self.assertLess(world.t-before, 14)
            with self.subTest('还在门外', seed=seed):
                world = sim.World(replace(room, at=(1.+.1*seed, 9.1), yaw=20*seed, thing=room.device))
                sim.press(world, sim.START)
                self.assertTrue(world.pressed_f)

    # ---- 东西 ----
    def test_things_are_reached_and_f_lands_in_time(self):
        for kind in ('住宿激励', '退房离店', '补给商店', '恢复生命值'):
            for x, z, yaw, down in ((0, 6, 0, 0), (3, 5, 0, 5), (-4, 7, 170, 5), (.5, 4, -60, 8)):
                for room in (sim.with_thing(kind, x, z, yaw=yaw, down=down), sim.mirror(sim.with_thing(kind, x, z, yaw=yaw, down=down))):
                    with self.subTest(room.name, yaw=room.yaw):
                        self.walk(room, 12)

    def test_exit_at_the_other_end_of_the_hall(self):
        """12-25 实机：首领倒在大厅另一头，离退房离店四十米，名字过了十来秒才显出来。

        把它当成九米外的东西，跑到半路就以为到了，转头去对时把它转出画面，之后只在原地一步一步地挪。"""
        for x, z, yaw, late in product((-9, 4), (22, 39), (0, 40, 160), (0, 10)):
            room = sim.with_thing('退房离店', x, z, 42, late, yaw=yaw, down=5, seed=z+yaw)
            with self.subTest(x=x, z=z, yaw=yaw, late=late):
                self.walk(room, 17+late, 60.)

    def test_name_that_comes_very_late_is_still_found(self):
        """名字过很久才显出来：时限没到就一直换地方找。"""
        self.walk(sim.with_thing('退房离店', 4, 30, 42, 35, down=5), 55, 60.)

    def test_resumed_chest_search_checks_all_directions_and_moves_before_giving_up(self):
        for gain in (.4, 1., 2., 4.2):
            for late in (18, 99):
                with self.subTest(gain=gain, late=late):
                    room = sim.with_thing('住宿激励', 0, 6, 12, late, down=5, yaw=180, gain=gain)
                    walker = hw.ChestSearch()
                    result = sim.run(room, walker, 60., rate=hw.turn_rate.TurnRate())
                    self.assertEqual(result.violations, 0)
                    self.assertEqual(result.passed, late == 18)
                    self.assertGreater(walker.scans, 0)
                    if late == 99:
                        self.assertIs(walker.done, walker.unseen)
                        self.assertEqual(walker.scans, 5)
                        self.assertLess(result.seconds, 35)

    def test_unconfirmed_turns_cannot_rule_out_a_chest(self):
        for known, still in ((True, True), (False, False)):
            hw.turn_rate.TURN.known = known
            walker = hw.ChestSearch()
            for i in range(180):
                look = Look(i*.35, i, full=walker.door is None, still=still)
                walker.decide(look, walking=walker.sent.action in hw.RUNS)
            self.assertEqual(walker.scans, 0)
            self.assertIsNot(walker.done, walker.unseen)

    def test_overshot_thing_is_looked_for_again(self):
        """跑过了头、身边看不到它：停几下就重新环视，不能一直当作就在眼前。"""
        room = sim.with_thing('退房离店', 0, 9, 20)
        walker = hw.ThingWalker('退房离店')
        walker.goal = hw.Place('退房离店', (-.25, 2.), 0., 0.)        # 以为就在两米外，名字正好被自己的头挡着
        walker.doors = [walker.goal]
        result = sim.run(replace(room, yaw=170), walker)
        self.assertTrue(result.passed, result.reason)
        self.assertLess(result.seconds, 14)

    def test_thing_right_next_to_her_at_the_start(self):
        """刚才那下 F 没按上，或一开始就站在旁边：前后左右都行，也可能站在它里面。时限和旅馆流程给的一样。"""
        around = (0, 0), (0, .6), (.6, 0), (-.6, 0), (0, -.6), (0, 1.2), (-1.2, 0), (0, -1.2)
        for kind, limit, longest, spots in (('住宿激励', 25., 14, around), ('补给商店', 12., 14, around), ('退房离店', 25., 18, around[1:]),
                                            ('恢复生命值', 12., 5.5, ((0, 1.4), (1.4, 0), (-1.4, 0), (0, -1.4)))):
            for (x, z), seed in product(spots, range(4)):
                with self.subTest(kind, x=x, z=z, seed=seed):
                    self.walk(sim.with_thing(kind, x, z, seed=seed), longest, limit)

    def test_supply_room_from_table_to_merchant_to_door(self):
        for seed in range(6):
            room = replace(sim.real(4, yaw=(0, 27, -20)[seed % 3]), seed=seed)
            table, merchant = sim.Thing('恢复生命值', -.1, 3.3, .33, 2.3), sim.Thing('补给商店', -1.3, 3.55, .8, 1.45)
            for thing in (table, merchant, None):
                with self.subTest(seed=seed, to=thing and thing.kind):
                    hw.turn_rate.TURN.learn(1, hw.turn_rate.START)
                    world = sim.World(replace(room, thing=thing))
                    if thing:
                        sim.press(world, thing.kind, seconds=12.)
                        self.assertTrue(world.pressed_f)
                    else:
                        self.assertEqual(walk_through(world, world.see, lambda: None, wait=world.advance).action, PASSED)
                    self.assertEqual(world.violations, 0)
                    room = replace(room, at=(world.x, world.z), yaw=world.yaw)


class TurnTest(unittest.TestCase):
    def setUp(self):
        self.rate = hw.turn_rate.TurnRate()
        self.enterContext(patch.object(hw.turn_rate, 'TURN', self.rate))

    def test_room_gains(self):
        for gain, results in sim.gains():
            with self.subTest(gain=gain):
                good = [r.seconds for r in results if r.passed]
                self.assertFalse(any(r.violations for r in results))
                self.assertGreaterEqual(len(good), len(results)-(2 if '一半' in str(gain) else 1))
                if gain == 1:
                    self.assertLessEqual(median(good), 5.8+2)      # 每间起步前核对一次，约 .6 秒

    def test_mouse_touched(self):
        """玩家开始前、走到一半碰过鼠标，转角变成四倍多；恢复得了和恢复不了都要走得到。"""
        for name, at in (('第 1 间', 0), ('第 2 间打完朝左看', 4), ('第 4 间', 0), ('门在左边 5 米', 1)):
            room = next(r for r in sim.cases() if r.name == name)
            for heals in (True, False):
                with self.subTest(room=name, heals=heals):
                    self.rate.__init__()
                    if at:
                        self.rate.learn(1, sim.RATE)
                    result = sim.run(replace(room, jump=at, heals=heals), rate=self.rate)
                    self.assertTrue(result.passed, result.reason)
                    self.assertLessEqual(result.seconds, 14)
                    if not at:                    # 走到一半才碰的，剩下的路可能不用再转
                        self.assertAlmostEqual(self.rate.value, sim.RATE*(1 if heals else 4.2), delta=.001)

    def test_losing_the_mark_while_standing_does_not_check_forever(self):
        """12-25 实机：门就在眼前，却在门口原地打转。站着看不到门标就又去核对转角，要转一下，又看不到，没有尽头。"""
        for name, down, high in (('门在右边 2.5 米', 7, 1.8), ('门在右边 2.5 米', 3, 2.21), ('门在右边 5 米', 7, 1.8)):
            room = next(r for r in sim.cases() if r.name == name)
            with self.subTest(room=name, down=down):
                self.rate.__init__()
                self.rate.learn(1, sim.RATE)
                result = sim.run(replace(room, down=down, high=high), rate=self.rate)
                self.assertTrue(result.passed, result.reason)
                self.assertLess(result.seconds, 20)

    def test_after_chest_near_wall_turning_to_the_door_hides_its_mark(self):
        """领完箱靠墙，镜头被顶近。侧看能认门，转正就被人挡住，不能反复转回同一个角度。"""
        for room in (sim.hall('箱子靠墙，前面有桌', sim.table(0, 5, 1.1), at=(0, -.6), down=7),
                     sim.hall('更靠墙，背对门', sim.table(0, 5, 1.1), at=(0, -.82), yaw=180, down=7),
                     sim.hall('背对事件门', door=sim.exit_far(0, 10, '事件门'), yaw=160, down=7)):
            with self.subTest(room.name):
                self.rate.learn(1, sim.RATE)
                result = sim.run(room, rate=self.rate)
                self.assertTrue(result.passed, result.reason)
                self.assertEqual(result.violations, 0)
                self.assertLess(result.seconds, 20)

    def test_only_two_extra_looks_before_the_first_step(self):
        walker = hw.DoorWalker()
        for n in range(3):
            walker.goal = hw.Place('战斗门', (0., 8.), 0., 0.)
            walker.doors = [walker.goal]
            walker.turned = 45.
            intent = walker._go(Look(1.+n, n, full=True, gates=None))
            self.assertIsNone(walker.goal)
            self.assertEqual(intent.action, hw.TURN if n < 2 else hw.LOOK)

    def test_mouse_touched_right_before_the_door(self):
        """快到门口时玩家碰了鼠标，一下转过了头，门标也出了画面：仍要走得进去。"""
        for name, down, high in (('空房间直走', 7, 1.8), ('第 2 间打完朝左看', 3, 2.21), ('门在左边 5 米', 3, 2.21)):
            room = replace(next(r for r in sim.cases() if r.name == name), down=down, high=high)
            self.rate.__init__()
            self.rate.learn(1, sim.RATE)
            usual = sim.run(room, rate=self.rate).seconds
            for left, heals in product((.7, 1.4, 2.4), (True, False)):
                with self.subTest(room=name, left=left, heals=heals):
                    self.rate.__init__()
                    self.rate.learn(1, sim.RATE)
                    self.rate.settled = [sim.RATE]
                    result = sim.run(replace(room, jump=max(.1, usual-1-left), heals=heals), rate=self.rate)
                    self.assertTrue(result.passed, result.reason)
                    self.assertLess(result.seconds, usual+10)

    def test_rates_met_before_are_used_at_once(self):
        """30 帧时恢复动作常常不管用，比例在两种之间变来变去。两种都量定过以后，转一下就认得出，不再花时间恢复。"""
        room = next(r for r in sim.cases() if r.name == '第 2 间打完朝左看')
        for start, now in ((1, 4.2), (4.2, 1)):
            with self.subTest(start=start):
                self.rate.settled = [sim.RATE, 4.2*sim.RATE]
                self.rate.learn(1, start*sim.RATE)
                result = sim.run(replace(room, gain=now, heals=False), rate=self.rate)
                self.assertTrue(result.passed, result.reason)
                self.assertFalse([u for action, u in result.calls if action == 'turn' and abs(u) == 2])
                self.assertAlmostEqual(self.rate.value, now*sim.RATE, delta=.001)

    def test_one_measurement_for_door_and_thing(self):
        for room in (sim.hall('空房间直走', gain=4.2), sim.with_thing('退房离店', 3, 5, gain=4.2)):
            first = not self.rate.known
            result = sim.run(room, rate=self.rate)
            self.assertTrue(result.passed)
            turns = [u for action, u in result.calls if action == 'turn' and abs(u) > 2]
            self.assertEqual(turns[:2] == [hw.turn_rate.PROBE, -hw.turn_rate.PROBE], first)
            self.assertAlmostEqual(self.rate.value, 4.2*sim.RATE, delta=.001)

    def test_thing_straight_ahead_is_walked_up_to_at_once(self):
        """12-25 实机：正对着商人、差一两米。每走一下之前都去核对转角，就原地转一下、看一下，十来下都不往前走。"""
        self.rate.learn(1, sim.RATE)
        for kind, z, seed in product(('补给商店', '住宿激励', '退房离店'), (1.6, 1.9, 2.6), range(3)):
            with self.subTest(kind, z=z, seed=seed):
                self.rate.known = True
                result = sim.run(sim.with_thing(kind, 0, z, seed=seed), limit=12., rate=self.rate)
                self.assertTrue(result.passed, result.reason)
                self.assertLess(result.seconds, 5)

    def walk(self, degrees, gain, here=True):
        world = sim.World(sim.hall('原地转向', gain=gain, smooth=0.))
        walker = hw.DoorWalker()
        notes = []

        def decide(look):
            if look.frame == 1:
                walker.last = look
                return walker._send(hw.TURN, '转向门', degrees)
            walker._moved(look, False)
            return walker.left

        walker.decide = decide
        world.read = world.picture
        self.enterContext(patch.object(hw.turn_rate, 'turned', world.turned))
        walk_through(world, lambda door: replace(world.see(door), here=here), lambda: None,
                     walker, notes.append, world.advance)
        self.assertAlmostEqual(walker.final, world.yaw, delta=.1+.04*abs(world.yaw))
        return [u for action, u in world.calls if action == 'turn' and abs(u) > 2], notes

    def test_door_correction_is_shared_at_both_limits(self):
        for initial, factor, limit in ((.001, .5, hw.turn_rate.LOWEST), (.05, 2, hw.turn_rate.HIGHEST)):
            self.rate.learn(1, initial)
            walker = hw.DoorWalker()
            mark = Door('战斗门', 960, 380)
            walker.turned, walker.odd = 20, factor
            spot = hw.rotate(*walker._ground(mark), 20*(factor-1))
            walker.doors = [hw.Place(mark.kind, spot, 0, 0)]
            walker._notice(Look(1., 1, doors=(mark,)))
            self.assertEqual(self.rate.value, limit)
            thing = hw.ThingWalker('退房离店')
            self.assertEqual(thing._send(hw.TURN, '转向退房离店', 10).step, round(10/limit))

    def test_short_turn_books_measured_angle(self):
        self.rate.learn(1, sim.RATE)
        steps, _ = self.walk(-12, 2)
        self.assertEqual(len(steps), 1)
        self.assertAlmostEqual(self.rate.value, 2*sim.RATE, delta=.0005)

    def test_large_turn_corrects_remainder_after_losing_picture(self):
        self.rate.learn(1, sim.RATE)
        steps, _ = self.walk(120, 4.2)
        self.assertLessEqual(abs(steps[0]*sim.RATE), 30)
        self.assertEqual(steps[1:3], [hw.turn_rate.PROBE, -hw.turn_rate.PROBE])
        self.assertAlmostEqual((steps[0]+steps[-1])*self.rate.value, 120, delta=4)

    def test_covered_before_probe_does_not_send_input(self):
        with patch.object(sim.World, 'picture', lambda world: None):
            steps, _ = self.walk(10, 1)
        self.assertEqual(steps, [])

    def test_number_gone_after_letting_go_sends_no_turn(self):
        """跑着时要站住转视角，松键后房号却没了（切了页面，或已经进了门）：不转，先重新认；房号回来再转。"""
        for back in (False, True):
            with self.subTest(back=back):
                self.rate.__init__()
                self.rate.learn(1, sim.RATE)
                world, walker = sim.World(sim.hall('原地转向', smooth=0.)), hw.DoorWalker()
                plan = iter([('w', 0), ('w', 0), (hw.TURN, 20)]+[(hw.TURN, 20)]*back)
                shown = iter((True, False))       # 起步前那次核对看得到房号，松键后看不到

                def decide(look, walking=False):
                    walker.last = look
                    action, degrees = next(plan, (None, 0))
                    return walker._send(action, '走向门', degrees) if action else walker.left
                walker.decide = decide
                world.read = lambda: world.picture() if next(shown, True) else None
                with patch.object(hw.turn_rate, 'turned', world.turned):
                    walk_through(world, world.see, lambda: None, walker, None, world.advance)
                turns = [round(u*sim.RATE) for action, u in world.calls if action == 'turn' and abs(u) > 2]
                self.assertEqual(turns, [3]+[20]*back)

    def test_failed_measure_keeps_rate_and_reports_once(self):
        with patch.object(hw.turn_rate, 'measure', lambda native, picture, guard, wait, steady: picture() is None):
            steps, notes = self.walk(10, hw.turn_rate.START/sim.RATE)
        self.assertEqual(len(steps), 1)
        self.assertEqual(notes.count('没量出转角，沿用原来的比例'), 1)
        self.assertFalse(self.rate.known)

    def test_no_measure_without_room_number(self):
        with patch.object(hw.turn_rate, 'measure', side_effect=AssertionError):
            self.walk(10, hw.turn_rate.START/sim.RATE, here=False)


class Keyboard:
    def __init__(self):
        self.down, self.presses = set(), 0

    def press(self, code):
        self.down.add(code)
        self.presses += 1

    def release(self, code):
        self.down.discard(code)


class InputTest(unittest.TestCase):
    """配上程序真实的持键函数，只替换最底层的键盘、鼠标和取帧。"""

    def setUp(self):
        self.keyboard, self.turned, self.waits, self.held = Keyboard(), [], [], []
        self.native = NS(view_turn=lambda units, guard: self.turned.append(units),
                         run=lambda keys, seconds, guard, release: hold_keys(lambda key: (self.keyboard, key), keys, .5, guard, release))

    def feed(self, looks):
        """依次给出这些画面，记下取每一张时有没有按着键。"""
        looks = iter(looks)

        def see(door):
            self.held.append(bool(self.keyboard.down))
            look = next(looks)
            if isinstance(look, Exception):
                raise look
            return look
        return see

    def ahead(self, kind, every=.1, **last):
        """标记一直在正前方很远的地方；last 是第 3 张起多出来的内容。"""
        n = 0
        while True:
            n += 1
            yield Look(n*every, n, doors=(Door(kind, 900, 440, 16),), full=not self.keyboard.down, **(last if n >= 3 else {}))

    def to_thing(self, looks, guard=lambda: None, **more):
        return walk_to(self.native, self.feed(looks), guard, '补给商店', wait=self.waits.append, **more)

    def test_prompt_in_the_first_picture_needs_no_input_and_no_wait(self):
        end = self.to_thing([Look(1., 1, full=True, prompt=True)])
        self.assertEqual((end.action, self.held, self.keyboard.presses, self.turned, self.waits), (ARRIVED, [False], 0, [], []))

    def test_prompt_while_running_returns_at_once_with_the_key_up(self):
        end = self.to_thing(self.ahead('补给商店', prompt=True))
        self.assertEqual((end.action, self.held, self.waits), (ARRIVED, [False, True, True], []))      # 之后没有再取画面，也没有等
        self.assertEqual((self.keyboard.presses, self.keyboard.down), (1, set()))

    def test_time_limit_is_named_in_the_reason_and_the_key_is_up(self):
        for more, reason in (({}, '走了 25 秒还没有出现 F 提示，已停下'), (dict(seconds=12.), '走了 12 秒还没有出现 F 提示，已停下')):
            with self.subTest(reason):
                end = self.to_thing(self.ahead('补给商店', .5), **more)
                self.assertEqual((end.action, end.reason, self.held[-1], self.keyboard.down), (STOP, reason, True, set()))

    def test_missing_number_needs_three_new_pictures_over_350_ms(self):
        for walker, kind in ((hw.DoorWalker(), '战斗门'), (hw.ThingWalker('补给商店'), '补给商店')):
            with self.subTest(kind):
                door = (Door(kind, 900, 440, 16),)
                walker.decide(Look(0., 1, doors=door, full=True))
                walker.decide(Look(.1, 2, doors=door), walking=True)
                walker.blocks = 2
                for n, t in enumerate((.2, .3, .4, .8, .9, 1., 1.1, 1.2), 3):
                    before = walker.ran
                    step = walker.decide(Look(t, n, here=n in (4, 7), doors=door), walking=True)
                    self.assertIn(step.action, hw.RUNS)
                    self.assertNotEqual(walker.ran, before)
                    self.assertEqual(walker.blocks, 2)
                self.assertEqual(walker.decide(Look(1.35, 11, here=False)), walker.unsure or walker.left)

    def test_missing_number_without_a_mark_waits_for_a_new_picture(self):
        walker = hw.DoorWalker()
        looks = self.ahead('战斗门')
        walker.decide(next(looks))
        walker.decide(next(looks), walking=True)
        for n, t in ((3, .3), (3, .5), (4, .7)):
            self.assertEqual(walker.decide(Look(t, n, here=False)).action, hw.LOOK)
        self.assertEqual(walker.decide(Look(.75, 5, here=False)).action, GONE)

    def test_page_change_releases_keys_and_finishes_within_half_a_second(self):
        looks = self.ahead('战斗门')
        frames = [next(looks), next(looks)]+[Look(n*.13, n, here=False) for n in range(3, 7)]
        end = walk_through(self.native, self.feed(frames), lambda: None, wait=self.waits.append)
        self.assertEqual(end.action, GONE)
        self.assertEqual(self.held, [False, True, True, False, False, False])
        self.assertLessEqual(sum(self.waits), .5)

    def test_missing_number_before_moving_does_not_end_the_walk(self):
        walker = hw.DoorWalker()
        for n in range(5):
            walker.decide(Look(n*.2, n, here=n == 0, full=True))
        self.assertIsNone(walker.done)

    def test_original_number_back_after_a_long_gap_goes_on_with_the_same_walk(self):
        """房号连着几秒读不出，再读到的还是原来的：记住的门还在，接着走过去，不从头找。"""
        door, walker = (Door('战斗门', 900, 440, 16),), hw.DoorWalker()
        looks = [Look(.1, 1, doors=door, full=True), Look(.2, 2, doors=door), *(Look(.2+.15*n, 2+n, here=False) for n in range(1, 5))]
        see = self.feed(looks)
        self.assertEqual(walk_through(self.native, see, lambda: None, walker, wait=self.waits.append), walker.unsure)
        self.assertEqual((self.keyboard.down, walker.done), (set(), None))
        goal, presses = walker.goal, self.keyboard.presses
        looks = [Look(6., 40, full=True), *(Look(6.+.1*n, 40+n, doors=door, next=n > 3) for n in range(1, 9)),
                 *(Look(7.+.15*n, 50+n, here=False) for n in range(4))]
        end = walk_through(self.native, self.feed(looks), lambda: None, walker, wait=self.waits.append)
        self.assertEqual((end.action, self.keyboard.presses), (PASSED, presses+1))
        self.assertIs(walker.goal, goal)

    def test_leaving_the_room_passes_a_door_but_not_a_thing(self):
        """房号变成过下一间，再看不到才是走过去了；从来没变过，就要调用处看是不是真的换了地方。"""
        for seen_next, action in ((False, GONE), (True, PASSED)):
            with self.subTest(seen_next=seen_next):
                self.setUp()
                looks = [Look(n*.1, n, doors=(Door('战斗门', 900, 440, 16),), full=n == 1, next=seen_next and n in (3, 4), here=n < 5)
                         for n in range(1, 12)]
                end = walk_through(self.native, self.feed(looks), lambda: None, wait=self.waits.append)
                self.assertEqual((end.action, self.keyboard.down), (action, set()))
        end = self.to_thing(self.ahead('补给商店', here=False))
        self.assertEqual((end.action, end.reason, self.keyboard.down), (STOP, '画面换了，没有走到要去的东西旁边，已停下', set()))

    def test_leaving_means_she_walked_and_the_number_was_there_before(self):
        """一步没走就看不到房号，是没认出来：照样去找门、走过去，不能说已经过门。"""
        door = (Door('战斗门', 900, 440, 16),)
        for name, here, doors in (('第一张就没认出来', (3, 4), 1), ('站着找门时没认出来', (1, 3, 4), 3)):
            with self.subTest(name):
                self.setUp()
                looks = [Look(n*.1, n, here=n in here, doors=door if n >= doors else (), full=n <= doors) for n in range(1, 10)]
                end = walk_through(self.native, self.feed(looks), lambda: None, wait=self.waits.append)
                self.assertEqual((end.action, self.held, self.keyboard.down), (GONE, [False]*doors+[True]*(9-doors), set()))

    def test_frozen_picture_stops_with_the_key_up(self):
        looks = self.ahead('战斗门')
        same = [next(looks)]*9
        end = walk_through(self.native, self.feed(same), lambda: None, wait=self.waits.append)
        self.assertEqual((end.action, end.reason, self.keyboard.down), (STOP, '画面一直没有更新，已松键停下', set()))

    def test_key_is_up_when_the_picture_or_the_guard_fails(self):
        looks = self.ahead('补给商店')
        with self.assertRaisesRegex(RuntimeError, '未取得画面'):
            self.to_thing([next(looks), next(looks), RuntimeError('未取得画面')])
        self.assertEqual((self.held, self.keyboard.down), ([False, True, True], set()))

        def guard():
            if self.keyboard.down:
                raise RuntimeError('按下 F10')
        with self.assertRaisesRegex(RuntimeError, 'F10'):
            self.to_thing(self.ahead('补给商店'), guard)
        self.assertEqual((self.keyboard.presses, self.keyboard.down), (2, set()))


if __name__ == '__main__':
    unittest.main()
