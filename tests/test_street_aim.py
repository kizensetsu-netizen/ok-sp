"""按住右键以后往哪转：框换算成方向、两张画面比出转了多少、线索怎么断定是谁。画面现画，不含游戏截图。

整条街上一个个对过去的流程在 test_street_hunt 里。"""
from hashlib import sha256
from importlib.util import find_spec
from math import atan2, cos, degrees, radians, sin
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow.modules import people, street_aim as aim
from src.daily_flow.modules.people import Person
from src.daily_flow.modules.street_vision import PLAIN, RED


def person(angle, far, tall=1.65, eye=1.36):
    """从角色看在 angle 方向、far 米外，多高的人在画面里的框。镜头离地 eye 米，平视。"""
    deep, right = far*cos(radians(angle))+aim.BACK, far*sin(radians(angle))-aim.SIDE
    x, top, bottom = 960+aim.FOCAL*right/deep, 540-aim.FOCAL*(tall-eye)/deep, 540+aim.FOCAL*eye/deep
    half = .17*(bottom-top)
    return Person(x-half, top, x+half, bottom, .7)


class ModelTests(unittest.TestCase):
    def test_the_model_is_the_published_file(self):
        """THIRD_PARTY.md 里写的是官方文件，未改动。"""
        self.assertEqual(sha256(people.MODEL.read_bytes()).hexdigest(),
                         'c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d')

    @unittest.skipIf(find_spec('openvino') is None, '需要 OpenVINO')
    def test_an_empty_street_has_nobody_in_it(self):
        self.assertEqual(people.find(np.full((1080, 1920, 3), 90, np.uint8)), [])


class PlaceTests(unittest.TestCase):
    def test_a_box_gives_the_direction_from_the_character(self):
        """镜头在角色右后方：画面正中的人，从角色看偏右几度，离得越近偏得越多。"""
        for angle in (-5, 0, 10, 30, 40):
            for far in (3, 5, 8, 14):
                (seen, near, down, on), = aim.others([person(angle, far)])
                with self.subTest(angle=angle, far=far):
                    self.assertAlmostEqual(seen, angle, delta=.5)
                    self.assertAlmostEqual(near, far, delta=.1)
                    self.assertAlmostEqual(down, degrees(atan2(1.36-.83*1.65, (far*far-aim.SIDE**2)**.5)), delta=.5)
                    self.assertEqual(on, abs(far*sin(radians(angle))-aim.SIDE) < aim.TOUCH)

    def test_the_crosshair_ends_up_on_the_body(self):
        for angle, far in ((25, 3), (-20, 6), (40, 10)):
            (seen, near, *_), = aim.others([person(angle, far)])
            turn = seen-aim.ahead(near)
            box = person(angle-turn, far)
            self.assertAlmostEqual((box.left+box.right)/2, 960, delta=8)
            self.assertAlmostEqual(aim.across(angle, far), (person(angle, far).left+person(angle, far).right)/2, delta=1)
        self.assertIsNone(aim.across(180, 5))

    def test_the_own_character_is_not_someone_else(self):
        """12-25 实机的框：她常常只框出右半边身子，或一大一小两个；她身后远处的路人另算。"""
        other = person(20, 6)
        for boxes, count in (([(230, 250, 780, 1075)], 0), ([(716, 773, 832, 1078)], 0), ([(243, 246, 824, 1073), (592, 285, 824, 1074)], 0),
                             ([(142, 248, 752, 1069), (32, 371, 139, 662)], 1), ([], 0)):
            found = [Person(*box, .6) for box in boxes]
            self.assertEqual(len(aim.others(found+[other])), count+1, boxes)
        self.assertEqual(aim.others([Person(1200, 300, 1230, 700, .5)]), [])       # 灯杆
        self.assertEqual(aim.others([Person(423, 73, 605, 309, .3)]), [])           # 她的帽子

    def test_one_right_in_front_whose_feet_are_out_of_the_picture_counts(self):
        """12-26 实机：男孩就站在跟前，头在画面上方，脚在画面外，被当成不是人，转了一整圈没有看他。"""
        for box in (1184, 298, 1410, 1016), (1205, 265, 1474, 1073), (1266, 210, 1557, 1079), (1069, 40, 1605, 1074):
            (angle, far, down, _), = aim.others([Person(*box, .86)])
            self.assertTrue(20 < angle < 100 and far < 2.5 and -30 < down < 0, box)


class TurnTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """一整圈街景，每度 20 个像素，从中看出去任意一个方向的画面。"""
        luck = np.random.default_rng(3)
        cls.around = np.full((1800, 7200, 3), 90, np.uint8)
        for x, y, w, h, *colour in luck.integers((0, 0, 8, 8, 0, 0, 0), (7200, 1800, 90, 120, 255, 255, 255), (5000, 7)).tolist():
            cv2.rectangle(cls.around, (x, y), (x+w, y+h), colour, -1)

    def view(self, right, down=0):
        x, y = np.meshgrid((np.arange(1920)-960)/aim.FOCAL, (np.arange(1080)-540)/aim.FOCAL)
        c, s = cos(radians(down)), sin(radians(down))
        y, z = y*c+s, c-y*s
        across, below = np.degrees(np.arctan2(x, z))+right+180, np.degrees(np.arctan2(y, np.hypot(x, z)))
        return cv2.remap(self.around, np.float32(across*20), np.float32(below*20+900), cv2.INTER_LINEAR)

    def test_the_turn_is_read_from_two_pictures(self):
        before = self.view(0)
        for right, down in ((0, 0), (3, 0), (-6, 2), (12, -4), (25, 5), (-25, 0)):
            found = aim.moved(before, self.view(right, down))
            with self.subTest(right=right, down=down):
                self.assertIsNotNone(found)
                self.assertAlmostEqual(found[0]/aim.ORBIT, right, delta=.5+abs(right)*.04)
                self.assertAlmostEqual(found[1]/aim.ORBIT, down, delta=1)

    def test_pictures_that_have_nothing_in_common_give_no_answer(self):
        before = self.view(0)
        for after in (self.view(120), np.full_like(before, 60), np.zeros_like(before)):
            self.assertIsNone(aim.moved(before, after))
            self.assertIsNone(aim.moved(after, before))


    def test_the_rate_is_changed_only_when_two_turns_agree(self):
        """画面自己也在动，偶尔量错一次：转得准不准已经量过，就要两次都差这么多才改。"""
        one = aim.Aim()
        one.rate, one.most = [.006, .003], list(aim.MOST)
        for real, rate, heading in ((30., .006, 20.), (20., .006, 20.), (30., .006, 20.), (30., .009, 30.)):
            one.base, one.heading, one.sent, one.last = (None, 0., 0.), 20., (0., True), None
            with patch.object(aim, 'moved', lambda *_: (real, 0.)):
                while not one.settle(None):
                    pass
            self.assertAlmostEqual(one.rate[0], rate)
            self.assertEqual(one.heading, heading)


class LockTests(unittest.TestCase):
    def test_the_near_one_is_locked_not_the_one_behind_him(self):
        """12-26 实机：身后还有一个人，方向更对得上，对上的却是前面这个；再远的游戏不认。"""
        one = aim.Aim()
        for heading, near, behind in ((-9., (0., 2.7), (-7., 7.1)), (21., (44., 1.6), (33., 3.8))):
            one.known = [aim.Someone([(0., angle)], far) for angle, far in (behind, near)]
            one.heading = heading
            one.lock(None, 1.)
            self.assertEqual(one.who.far, near[1])
        one.known, one.heading = [aim.Someone([(0., -7.)], 7.1)], -9.
        one.lock(None, 1.)
        self.assertEqual((one.who.far, len(one.known)), (3, 2))         # 对上的人没框出来，也记下


class ClueTests(unittest.TestCase):
    def test_the_one_with_a_red_clue_is_not_given_up(self):
        """12-26 实机：准星在他身上走了一秒多才对上，丢了以后就当他已经看过。"""
        one = aim.Aim()
        one.known = [aim.Someone([(1., 20.)], 3, on=True, since=0., turns=4), aim.Someone([(1., 50.)], 2)]
        one.who, one.target = one.known
        with patch.object(aim, 'clues', lambda frame: (RED, None, None)):
            self.assertEqual(one.judge(None), RED)
        with patch.object(aim.people, 'find', lambda frame: [person(20, 3), person(50, 2)]):
            for now in 6., 6.1, 6.2, 6.6, 6.7:
                one.step(None, None, now)
                self.assertIs(one.target, one.known[0])
                self.assertFalse(one.target.checked)

    def decide(self, *seen, card=False):
        one = aim.Aim()
        one.who = aim.Someone([(0., 0.)], 3)
        for clues in seen:
            with patch.object(aim, 'clues', lambda frame: clues), patch.object(aim, 'cleared', lambda frame: card):
                who = one.judge(None)
        return who

    def test_red_is_the_disguised_one_and_two_white_ones_are_a_passer_by(self):
        W, no = PLAIN, None
        for seen, card, who in (([(no, no, no)], False, None), ([(W, no, no)], False, None), ([(no, W, W)], False, PLAIN),
                                ([(RED, no, no)], False, RED), ([(W, no, no), (W, RED, no)], False, RED),
                                ([(W, no, no), (no, W, no)], False, PLAIN),                    # 有一张没认出来，以前认出的还算
                                ([(W, W, W)], False, PLAIN), ([(no, no, no)], True, PLAIN), ([(RED, W, W)], False, RED)):
            self.assertEqual(self.decide(*seen, card=card), who, seen)


if __name__ == '__main__':
    unittest.main()
