"""聚集区合成图和整轮读数回放。不连游戏。"""
from collections import Counter
from contextlib import nullcontext
from importlib.util import find_spec
from math import atan2, cos, degrees, dist, radians, sin
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.daily_flow import minimap_lock, page_run
from src.daily_flow.failure import Kind, known_cause
from src.daily_flow.modules import bounty, herd, herd_drops as loot, herd_goal as goal, herd_vision as vision
from src.daily_flow.modules import street_hunt as street
from src.daily_flow.window_retry import WindowTemporarilyBlocked
from src.resolution import normalize_frame


def diamond(frame, x, y, scale, colour=255):
    """截掉尖角的白框，中央任意花纹。"""
    points = np.array([(3, -12), (12, -3), (12, 3), (3, 12), (-3, 12), (-12, 3), (-12, -3), (-3, -12)])
    shape = np.round((points*scale+(x, y))*16).astype('int32')
    cv2.polylines(frame, [shape], True, (colour,)*3 if isinstance(colour, int) else colour, 2, cv2.LINE_AA, 4)
    cv2.circle(frame, (int(x), int(y)), 5, (100, 180, 60), -1)


def digit(frame, x, y, n):
    block = frame[y-21:y-6, x+8:x+20]
    block[:] = 40
    strokes = [(2, 3), (4, 2), (8, 2), (8, 5)]
    if n == 2:
        strokes += [(8, 7), (3, 13), (9, 13)]
    else:
        strokes += [(5, 7), (8, 9), (8, 12), (5, 13), (2, 12)]
    cv2.polylines(block, [np.int32(strokes)], False, (177, 232, 246), 1, cv2.LINE_AA)


class Vision(unittest.TestCase):
    def test_known_goal_but_unread_rows(self):
        with (patch.object(goal.combat, 'frame_hit', lambda *_: None),
              patch.object(goal.training_goal, 'read_goal',
                           lambda *_: NS(page='goal', texts=(('大世界击败【狼人】类敌人后获取', 693),))),
              patch.object(goal, 'rows', lambda *_: None)):
            self.assertEqual(goal.page(None, NS(executor=NS(feature_set=None)))[0], 'unread')

    def test_world_map_and_minimap_at_three_sizes(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        diamond(frame, 982, 520, 1)
        diamond(frame, 930, 600, 1, (255, 248, 183))
        diamond(frame, 191, 74, .88)
        large = np.zeros_like(frame)
        for x, n in ((680, 3), (960, 2)):
            diamond(large, x, 537, 1.14)
            digit(large, x, 537, n)
        diamond(large, 340, 640, 1.14)
        for turn in range(0, 360, 90):
            cv2.ellipse(large, (960, 540), (36, 36), turn, -23, 23, (195, 231, 240), 2)
        for size in ((1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                def scale(f):
                    return normalize_frame(cv2.resize(f, size))
                with patch.object(vision, '_metres', lambda f, t, box: 153 if box[0] < 982 < box[2] else None):
                    mark = vision.marker(scale(frame), object())
                    self.assertEqual(mark.metres, 153)
                    self.assertAlmostEqual(mark.bearing, .85, delta=1)
                self.assertEqual([(a.count, a.selected) for a in vision.areas(scale(large))], [(3, False), (2, True)])

    def test_a_dim_rim_between_two_pixels_is_seen_as_well_as_on_one(self):
        for scale in (vision.WORLD, vision.LARGE):
            for dx in (0, .25, .5, .75):
                for dy in (0, .25, .5, .75):
                    with self.subTest(scale=scale, dx=dx, dy=dy):
                        frame = np.zeros((1080, 1920, 3), np.uint8)
                        diamond(frame, 850+dx, 527+dy, scale, 154)
                        (x, y), = vision.diamonds(frame, (20, 90, 1920, 1040), scale)
                        self.assertLessEqual(max(abs(x-850-dx), abs(y-527-dy)), 1)

    def test_a_two_half_a_pixel_to_the_right_is_still_a_two(self):
        """同一个 2 落在两个像素之间时，斜笔会往右半边多占一格，实录里整处标记因此看不见。"""
        frame = np.zeros((1080, 1920, 3), np.uint8)
        diamond(frame, 850, 527, 1.14)
        block = frame[506:521, 858:870]
        block[:] = 40
        block[np.array([[c == '#' for c in row] for row in (
            '............', '....####....', '...######...', '..##...###..', '........##..',
            '........##..', '........##..', '.......###..', '.......##...', '......###...',
            '.....###....', '....###.....', '...####.....', '..#########.', '..########..')])] = 150, 215, 230
        self.assertEqual([a.count for a in vision.areas(frame)], [2])

    def test_arrow_over_a_corner_excludes_even_a_readable_icon(self):
        image = np.zeros((1080, 1920, 3), np.uint8)
        for x in (760, 960):
            diamond(image, x, 537, 1.14)
            digit(image, x, 537, 2)
        self.assertEqual(len(vision.areas(image)), 2)
        cv2.fillConvexPoly(image, np.int32([(938, 514), (956, 528), (936, 527)]), (156, 222, 240))
        self.assertEqual([a.point for a in vision.areas(image)], [(760, 537)])

    def test_selected_ring_is_told_by_its_shape(self):
        """点中的是四段圆弧，压暗或被任务标记盖住一段仍算。追踪中的是一整圈，放大到同样大小也不算。"""
        def ring(colour, sides=range(0, 360, 90)):
            large = np.zeros((1080, 1920, 3), np.uint8)
            diamond(large, 960, 537, 1.14)
            digit(large, 960, 537, 2)
            for turn in sides:
                cv2.ellipse(large, (960, 540), (36, 36), turn, -23, 23, colour, 2)
            return large
        light, dim, glow = (195, 231, 240), (138, 163, 170), (150, 205, 235)
        whole, hazy = ring(light, ()), ring(light)
        cv2.circle(whole, (960, 540), 36, light, 2)
        cv2.circle(hazy, (960, 540), 33, glow, 1)
        for name, frame, chosen in (('亮', ring(light), True), ('暗', ring(dim), True), ('外面有光圈', hazy, True),
                                    ('盖住一段', ring(light, (90, 180, 270)), True),
                                    ('只剩两段', ring(light, (90, 270)), False), ('偏黄的光圈', ring(glow), False),
                                    ('一整圈', whole, False), ('没有圈', ring(light, ()), False)):
            with self.subTest(name):
                self.assertEqual([a.selected for a in vision.areas(frame)], [chosen])

    def test_hidden_edge_and_two_world_marks(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        diamond(frame, 226, 113, .88)
        self.assertAlmostEqual(vision.marker(frame).bearing, 52, delta=2)   # 小地图上只有一处，就是正在追踪的
        diamond(frame, 160, 170, .88)
        self.assertIsNone(vision.marker(frame))                             # 有两处，又没有金圈
        cv2.circle(frame, (226, 114), 29, (133, 190, 210), 2)
        mark = vision.marker(frame)
        self.assertTrue(mark.edge)
        self.assertAlmostEqual(mark.bearing, 52, delta=2)
        self.assertEqual(mark.metres, 26)
        for x in (600, 1000):
            diamond(frame, x, 500, 1)
        self.assertIsNone(vision.marker(frame))

    def test_dim_map_frame_needs_a_digit_and_cannot_be_a_street_target(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        diamond(frame, 850, 527, 1.14, 154)  # 抗锯齿后白边平均约 146
        self.assertFalse(vision.areas(frame))
        digit(frame, 850, 527, 2)
        self.assertEqual(vision.areas(frame), (vision.Area((850, 527), 2, False),))
        self.assertIsNone(vision.marker(frame))

    def test_two_minimap_targets_in_front_are_ambiguous(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        diamond(frame, 960, 520, 1)
        for y in (77, 109):
            diamond(frame, 190, y, .88)
        self.assertIsNone(vision.marker(frame))

    def test_panel_requires_herd_name_and_button(self):
        with (patch.object(vision.map_travel, 'panel_open', lambda _: True),
              patch.object(vision.street_ui, 'lit', lambda *_: True),
              patch.object(vision.street_ui, 'tracked', lambda *_: False),
              patch.object(vision, 'read_region_words', lambda *_: ['女仆', '聚集区']),
              patch.object(vision.map_travel, 'panel_button', lambda frame: (frame, (1492, 987)))):
            self.assertEqual(vision.panel('前往', None, '女仆'), ('前往', (1492, 987)))
            self.assertIsNone(vision.panel('前往', None, '狼人'))
            self.assertIsNone(vision.panel('快速移动', None, '女仆'))

    def test_rows_match_exact_goto_and_amounts(self):
        names = [('大世界击败【狼人】类敌人后获取', (745, 738)), ('燃烧实验', (654, 450)),
                 ('大世界击败', (680, 790)),
                 ('类敌人后获取', (830, 592)), ('大世界击败[女仆]', (680, 592))]
        buttons = [('前往', (1523, y)) for y in (450, 592, 738)]
        amounts = [('13', (1287, 760)), ('5', (1383, 760))]
        def read(frame, task, area, **opts):
            if area == goal.training_goal.LIST:
                return names
            if area[0] == 1440:
                return buttons
            return amounts if area[1] > 700 else [('0', (1383, 618))]
        with patch.object(goal, 'read', read):
            self.assertEqual(goal.rows(None, None), (goal.Row('女仆', (0,), (1523, 592)),
                                                      goal.Row('狼人', (13, 5), (1523, 738))))
            amounts[:] = [('0', (1287, 760)), ('S', (1383, 760))]
            self.assertIsNone(goal.rows(None, None))
            amounts.clear()
            self.assertIsNone(goal.rows(None, None))
            amounts.append(('3', (1383, 760)))
            buttons.append(buttons[-1])
            self.assertIsNone(goal.rows(None, None))

    def test_a_label_folded_onto_a_second_line_is_one_label(self):
        """12-29 实机 2560×1440：字略大，「取」折到了下一行，整页就读不出来。"""
        names = [('于采集区获取', (682, 398)), ('大世界击败【狼人】类敌人后获', (740, 527)), ('取', (614, 553)), ('凶手的执意', (669, 736))]
        areas = []

        def read(frame, task, area, **opts):
            areas.append(area)
            return names if area == goal.training_goal.LIST else [('前往', (1522, 540)), ('前往', (1522, 737))] if area[0] == 1440 else [
                ('1', (1287, 562)), ('5', (1383, 562))]
        with patch.object(goal, 'read', read):
            self.assertEqual(goal.rows(None, None), (goal.Row('狼人', (1, 5), (1522, 540)),))
            self.assertEqual(areas[-1], (1030, 545, 1415, 584))     # 缺口数写在图标下面，按两行的正中往下找
            names[2] = ('凶手的执意', (669, 553))
            self.assertIsNone(goal.rows(None, None))

    def test_hover_moves_the_goal_page_by_a_few_pixels_only(self):
        from src.daily_flow.modules.herd_goal import Row, same
        row = lambda kind='狼人', counts=(3,), point=(1530, 420): ('goal', (Row(kind, counts, point),), ('文字',))
        self.assertTrue(same(('roam', (664, 239)), ('roam', (666, 240))))
        self.assertTrue(same(row(), ('goal', (Row('狼人', (3,), (1532, 421)),), ('文宇',))))
        for other in (None, ('menu', (664, 239)), ('roam', (700, 239))):
            self.assertFalse(same(('roam', (664, 239)), other))
        for other in (row('女仆'), row(counts=(2,)), row(point=(1530, 460)), ('goal', (), ('文字',))):
            self.assertFalse(same(row(), other))

    def test_ticker_stops_at_the_letters_it_saw(self):
        self.assertEqual(loot.ticker(['整的铁血爪牙', '铁血爪牙', '血爪牙完']), '完整的铁血爪牙')
        self.assertEqual(loot.ticker(['完整的铁血爪', '整的铁血爪牙', '爪牙完']), '完整的铁血爪牙')
        self.assertEqual(loot.ticker(['铁血爪牙', '血爪牙']), '铁血爪牙')
        self.assertEqual(loot.ticker(['整的铁血爪牙', '血爪牙完', '爪牙完整', '牙完整的']), '完整的铁血爪牙')

    def test_overlapping_whole_characters_vote_and_ties_stay_unknown(self):
        parts = ['正式女仆的…', '…女仆的针…', '…仆的铭牌']
        self.assertEqual(loot.ticker(parts), '正式女仆的…牌')
        self.assertEqual(loot.ticker(parts+['…的铭牌']), '正式女仆的铭牌')
        self.assertEqual(loot.ticker(['…女仆的…', '…的铭牌']), '…女仆的…')
        self.assertEqual(loot.ticker(['…牌', '…女仆的铭牌', '…铭牌见']), '…女仆的铭牌')
        self.assertEqual(loot.ticker(['铁血铁血…', '…铁血爪牙']), '铁血铁血…')

    def lines(self, pictures):
        """依次看几张有材料名的画面，每张给出一行行读到的字。"""
        drops = loot.Drops(None)
        for words, edges in pictures:
            frame = np.zeros((1080, 1920, 3), np.uint8)
            frame[400:416, 1690:1700] = 220
            for x, on in zip((1676, 1773), edges):
                frame[449:493, x] = 220 if on else 0
            drops.see(frame)
        reads = iter([[(text, (x-1672, y-378)) for text, (x, y) in words] for words, _ in pictures])
        with patch.object(loot, 'read', lambda *_a, **_k: next(reads)):
            return drops.result()

    def test_scroll_across_gap_and_missing_first_character(self):
        # 七个不同的字形，间隔两格后从头滚动。数量始终不动。
        strip = np.zeros((18, 162), np.uint8)
        for i, char in enumerate('ABCDEFG'):
            cv2.putText(strip, char, (18*i+1, 16), cv2.FONT_HERSHEY_SIMPLEX, .6, 255, 2)
        for count, shift, expected in [(22, 11, '完整的铁血爪牙'), (22, 18, '完整的铁血爪牙'), (7, 11, '…整的铁血爪牙')]:
            drops = loot.Drops(None)
            # 一行刚出现时先闪白，不能拿亮斑当作定位笔画。
            flash = np.zeros((196, 218, 3), np.uint8)
            flash[60:84, 4:16] = 255
            drops.shots[0].append(flash)
            for i in range(count):
                shot = np.zeros((196, 218, 3), np.uint8)
                for y in (30, 72, 114, 156):
                    shot[y-9:y+9, 4:102] = np.roll(strip, -shift-5*i, axis=1)[:, :98, None]
                    shot[y-6:y+6, 112:116] = 255
                drops.shots[0].append(shot)

            def recognize(image, *_args, **_kwargs):
                words = []
                for y in (30, 72, 114, 156):
                    band = image[y-9:y+9, :, 0]
                    target = strip[:, 0 if count > 7 else 18:126]
                    score, _, loc, _ = cv2.minMaxLoc(cv2.matchTemplate(band, target, cv2.TM_SQDIFF_NORMED))
                    if score < .12 and band[:, loc[0]+target.shape[1]:].max() == 255:
                        words.append((expected.strip('…')+'x2', (90, y)))
                return words

            with patch.object(loot, 'read', recognize):
                self.assertEqual(drops.result(), (0, {expected: 8}))

    def test_clipped_characters_are_removed_before_joining(self):
        def seen(first, second, *edges):
            return [(first+'x1', (1740, 449)), (second, (1720, 492)), ('x1', (1791, 492))], edges
        start = seen('正式女仆的针', '见习女仆的钅', False, True)
        end = seen('弋女仆的铭牌', 'ζ仆的铭牌', True, False)
        self.assertEqual(self.lines([start]), (0, {'正式女仆的…': 1, '见习女仆的…': 1}))
        self.assertEqual(self.lines([start, seen('弋女仆的铭片', '习女仆的铭片', True, True), end]),
                         (0, {'正式女仆的铭牌': 1, '见习女仆的铭牌': 1}))
        self.assertEqual(self.lines([end]), (0, {'…女仆的铭牌': 1, '…仆的铭牌': 1}))

    def test_four_rows_overlap_hint_and_repeat(self):
        rows = [('整的铁血爪', '质的铁血爪'), ('的铁血爪牙', '的铁血爪牙'), ('铁血爪牙', '血爪牙劣'), ('铁血爪牙', '血爪牙劣')]
        self.assertEqual(self.lines([([('盎司x180', (1750, 410)), (first+'×1', (1750, 452)), (name, (1720, 494)), ('x1', (1790, 494)),
                                       ('简化模式', (1850, 502)), ('碎片x2', (1750, 536))], (False, False)) for first, name in rows]),
                         (0, {'盎司': 180, '整的铁血爪牙': 1, '劣质的铁血爪牙': 1, '碎片': 2}))

    def test_only_missing_visible_rows_need_fragments(self):
        shot = np.zeros((196, 218, 3), np.uint8)
        shot[24:36, 20:32] = shot[66:78, 20:32] = 230
        drops = loot.Drops(None)
        drops.shots = [[shot]*5]
        rows = {30: [('盎司', 210)]}
        with (patch.object(loot, 'stitched', return_value=rows),
              patch.object(loot, 'fragments', return_value=[(40, ('盎司', 180)), (73, ('爪牙', 2))]) as read):
            self.assertEqual(drops.result(), (0, {'盎司': 210, '爪牙': 2}))
            read.reset_mock()
            rows[72] = [('爪牙', 2)]
            self.assertEqual(drops.result(), (0, {'盎司': 210, '爪牙': 2}))
            read.assert_not_called()

    def test_pictures_are_kept_during_the_fight_and_read_after_it(self):
        """12-29 实机：材料名和交叉剑同时在，三秒就没了，等看清打完再读只剩后半截。"""
        plain, listed, bright = np.zeros((3, 1080, 1920, 3), np.uint8)
        listed[400:416, 1690:1700] = 220
        bright[:] = 230                     # 整片发白的景物不算字
        seen = []
        drops = loot.Drops(None)
        with (patch.object(loot, 'read', lambda *_a, **_k: seen.append(1) or [('盎司x210', (78, 32))]),
              patch.object(loot.fight_icon, 'progress', return_value=('0', '2')), patch.object(loot.fight_icon, 'full', return_value=None)):
            for i, frame in enumerate([plain, listed, bright, plain]+[listed]*30+[plain]*5):
                drops.watch(dict(page='combat', frame=frame), i*.05)     # 一秒最多存十张
            self.assertEqual((seen, [len(s) for s in drops.shots]), ([], [14, 0]))
            self.assertEqual(drops.result(), (2, {'盎司': 210}))
        self.assertEqual(len(seen), 8)

    def test_uncertain_end_never_credits_a_herd(self):
        drops = loot.Drops(None)
        drops.goal.update([2, 2])
        for seen in ([], [2], [3, 3, 2]):
            with self.subTest(seen=seen):
                drops.full = Counter(seen)
                self.assertIsNone(drops.result())
        drops.full = Counter([2, 2])
        self.assertEqual(drops.result(), (2, {}))

    def test_herd_beaten_with_one_blow_is_counted_by_its_total_and_the_drops(self):
        """12-28 实机：两只一招全倒，计数停在 0/2 就消失，右边滚出掉落。"""
        reads = [('0', '2'), None, ('0', '2'), ('0', '9')]
        with patch.object(loot.fight_icon, 'progress', side_effect=lambda *_: reads.pop(0)):
            drops = loot.Drops(None)
            for i in range(20):
                drops.watch(dict(page='combat', frame=np.zeros((1080, 1920, 3), np.uint8)), i*.1)
        self.assertEqual((drops.goal, len(reads)), ({2: 2}, 1))      # 读到两次就不再读，不耽误格挡
        self.assertIsNone(drops.result())                            # 没有掉落，说不清打没打完
        drops.rows = lambda: {400: [('盎司', 180)]}
        self.assertEqual(drops.result(), (2, {'盎司': 180}))
        drops.goal.clear()
        self.assertEqual(drops.result(), (0, {'盎司': 180}))


def road(kind, x):
    """聚集区在「临河区」三个字正下方时 x 是 0，偏左 200 像素时是 200。"""
    track = [dict(位置=[0, 0]), dict(位置=[0, 4])]
    return {'怪物': kind, '地名': [['临河区', x, -437]], '落点': [0, 0], '日期': '2026-12-29 05:00:00', '录制秒数': 9, '轨迹': track, '原始轨迹': track}


class Round(unittest.TestCase):
    def setUp(self):
        self.now, self.step, self.point = 0, 'world', None
        self.log, self.info, self.fights = [], {}, 0
        self.selection, self.filtered, self.hovering = 0, False, False
        self.prompts = ['抓取', '宣战', '宣战', '宣战']
        self.people = [(0, 6, 0, False)]
        self.goals = [goal.Row('女仆', (0,), (1523, 500)), goal.Row('狼人', (5, 3), (1523, 730))]
        self.task = NS(info_set=self.info.__setitem__, log_info=self.log.append, sleep=self.advance,
                       in_world=lambda f, mode: f == 'world', config={herd.MATERIAL: goal.AUTO, herd.LIMIT: 2})
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.run = herd.HerdRun(self.task, self, None, NS(path=folder/'日常.json'), street.settings({}), person=self)
        self.enterContext(patch.object(herd.herd_routes, 'BUILTIN', ()))
        self.run.routes.saved = [road(kind, x) for kind in ('狼人', '女仆') for x in (0, 200)]
        self.run.turn, self.run.landing = self.turn, [0., 0.]
        self.run.guard = lambda: None
        self.run.walkable = lambda frame: frame == 'world'
        self.run.walk, self.run.ground = self.walk, lambda frame, now: (now % 1/1000, 0, 0)     # 读数每次都差一点点
        self.run.drag, self.dragged, self.moves = self.drag, [0, 0], []
        for obj, attrs in (
                (bounty.BountyRun, dict(frame=lambda run: self.frame())),
                (bounty, dict(monotonic=lambda: self.now)),
                (page_run, dict(monotonic=lambda: self.now)),
                (herd, dict(monotonic=lambda: self.now, others=lambda _: list(self.people),
                            read=lambda *_a, **_k: [(self.prompts.pop(0) if self.prompts else '抓取', (1824, 785))])),
                (herd.people, dict(load=lambda: None)),
                (herd.herd_routes, dict(words=lambda *_: [('临河区', (960-self.dragged[0], 100-self.dragged[1]))])),
                (herd.street_ui, dict(ready=lambda f, *_: f == 'map')),
                (goal, dict(page=self.page, listed=lambda f, _: f == 'goal', tab=lambda f, _: (353, 326) if f == 'roam' else None,
                            only=lambda f, _: self.filtered if f == 'goal' and not self.hovering else None)),
                (vision, dict(named=lambda f, *_: f == 'panel',
                              panel=lambda f, t, k: ('前往', (1492, 987)) if f == 'panel' else None,
                              areas=self.icons, covered=lambda *_: False, marker=lambda *_: None)),
                (herd.ui, dict(confirm=lambda f, _: (1130, 640) if f == 'ask' else None, nearer=lambda *_: None,
                               outcome=lambda f, _: (herd.ui.BEATEN, (880, 600)) if f == 'dead' else None)),
                (herd.fight_icon, dict(visible=lambda f: f == 'fight', full=lambda *_: '3')),
                (herd.combat, dict(run_combat=self.combat)),
                (loot, dict(fragments=self.drops, glimpse=lambda f: None if f == 'world' else f))):
            for name, fn in attrs.items():
                self.enterContext(patch.object(obj, name, fn))

    def page(self, frame, task):
        if frame == 'goal':
            return 'goal', tuple(self.goals), ()
        if frame == 'roam' and self.point:      # 实机：鼠标停在「历练」上，底色变亮，按颜色就认不出这一页
            return None
        if frame in ('world', 'menu', 'roam', 'other'):
            return frame, (352, 326)

    def drag(self, right, down):
        self.moves.append((right, down))
        self.dragged = [self.dragged[0]+right, self.dragged[1]+down]

    def icons(self, frame):
        return tuple(vision.Area((960-i*200-self.dragged[0], 537-self.dragged[1]), 3, self.selection == i) for i in range(2))

    def advance(self, dt):
        self.now += dt
        if self.now > 240:
            raise AssertionError('流程没有停下')

    def frame(self):
        self.advance(.1)
        return self.step

    def click_client(self, name, point, guard):
        self.point = None
        guard()
        self.point = point
        guard()
        self.log.append((name, point))
        if name == 'herd_row':
            self.dragged = [0, 0]
        if name == 'herd_area':
            self.selection = int(point[0]+self.dragged[0] < 960)
        elif name == 'herd_only':
            self.filtered = not self.filtered
            self.hovering = True
        else:
            self.step = {'herd_menu': 'roam', 'herd_roam': 'other', 'herd_other': 'goal',
                         'herd_row': 'panel', 'herd_goto': 'ask', 'herd_confirm': 'world', 'herd_challenge': 'fight'}[name]
        self.point = None

    def center_cursor(self, units, guard):
        self.hovering = False

    def goal_scroll(self, guard, ticks, check):
        self.assertTrue(check())
        self.log.append('下翻')
        return ticks

    def send_reward_esc(self, guard):
        self.log.append('返回')
        self.step = {'panel': 'goal', 'map': 'goal', 'ask': 'panel', 'title': 'map'}.get(self.step, 'menu')

    def turn(self, angle):
        self.log.append('转向')
        self.advance(.5)

    def activity_keys(self, keys, seconds, guard, release_when):
        self.log.append(keys)
        self.advance(seconds)
        if self.people:
            self.prompts = ['宣战']*3

    def walk(self, road):
        self.log.append(('走路', road['地名'][0][1]))
        self.run.missed = []

    def combat(self, task, native, lease, journal, *, untimed, lost_after, person, watch):
        self.assertEqual((self.step, untimed, lost_after, person), ('fight', True, bounty.FIGHT_LOST, self))
        self.fights += 1
        for part in ['整的铁血爪牙', '铁血爪牙', '血爪牙完']:
            self.advance(.31)
            watch(dict(page='cleared', frame=part), self.now)
        self.step = 'world'
        self.prompts = ['宣战']*3

    def drops(self, frame, task):
        return [(32, ('盎司', 180)), (74, (frame, 1))]

    def walked(self):
        return [where for name, where in (item for item in self.log if type(item) is tuple and len(item) == 2) if name == '走路']

    def test_every_recorded_place_is_visited_once(self):
        self.task.config[herd.LIMIT] = 5
        result = self.run.run()
        self.assertEqual(result, '打了 2 处 6 只，掉落 完整的铁血爪牙 2 个、盎司 360')
        self.assertEqual(self.walked(), [0, 200])
        self.assertEqual(self.log.count(('herd_row', (1523, 730))), 3)          # 每处都重新传送，最后一次看到没有要去的了
        self.assertEqual(self.log.count(('herd_challenge', (960, 540))), 2)
        self.assertEqual(self.info[herd.COUNT], result)
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)

    def test_attack_during_walk_does_not_declare(self):
        def ambush(road):
            self.step = 'fight'
            self.run.frame()
        self.run.walk = ambush
        self.task.config[herd.LIMIT] = 1
        self.assertIn('打了 1 处 3 只', self.run.run())
        self.assertNotIn(('herd_challenge', (960, 540)), self.log)

    def test_prompt_that_blinks_right_before_the_click_is_tried_again(self):
        """12-29 实机：走到跟前出现了「宣战」，鼠标移过去时提示闪了一下，整处就放弃了。"""
        self.prompts = ['宣战', '宣战', '宣战', '抓取', '抓取', *['宣战']*9]
        self.task.config[herd.LIMIT] = 1
        self.assertEqual(self.run.run(), '打了 1 处 3 只，掉落 完整的铁血爪牙 1 个、盎司 180')
        self.assertEqual(self.log.count(('herd_challenge', (960, 540))), 1)
        self.assertEqual(self.walked(), [0])

    def test_missing_teleport_dialog_skips_only_the_selected_place(self):
        click = self.click_client
        def stuck(name, point, guard):
            click(name, point, guard)
            if name == 'herd_goto' and self.selection == 0:
                self.step = 'panel'
        self.click_client = stuck
        self.assertIn('打了 1 处 3 只', self.run.run())
        self.assertEqual(self.log.count(('herd_confirm', (1130, 640))), 1)
        self.assertEqual(self.selection, 1)

    def test_unread_button_and_map_close_only_known_pages(self):
        click = self.click_client
        def unread(name, point, guard):
            click(name, point, guard)
            if name == 'herd_row':
                self.step = 'title'
        self.click_client = unread
        with patch.object(vision, 'named', lambda f, *_: f == 'title'):
            result = self.run.run()
        self.assertEqual(self.log.count('返回'), 1+2*herd.SKIP_LIMIT)
        self.assertEqual(result, '打了 0 处 0 只，没读到掉落，有 6 处没打成')
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)
        self.assertFalse(self.walked())

    def test_no_fight_and_no_world_after_fight_do_not_count_drops(self):
        click, battle = self.click_client, self.combat
        def no_battle(name, point, guard):
            click(name, point, guard)
            if name == 'herd_challenge' and self.selection == 0:
                self.step = 'world'
        def no_world(*args, **opts):
            battle(*args, **opts)
            self.step = 'ask'
        self.click_client = no_battle
        with patch.object(herd.combat, 'run_combat', no_world):
            self.assertEqual(self.run.run(), '打了 0 处 0 只，没读到掉落，有 2 处没打成')
        self.assertEqual(self.fights, 1)
        self.assertEqual(self.walked(), [0, 200])
        self.assertIn('下翻', self.log)

    def test_unknown_screen_cannot_be_dismissed(self):
        def unknown():
            self.step = 'unknown'
            raise RuntimeError(goal.MAP_ERROR)
        self.run.visit_area = unknown
        with self.assertRaisesRegex(RuntimeError, goal.MAP_ERROR):
            self.run.run()
        self.assertEqual(self.log.count('返回'), 1)

    def test_real_stops_are_not_misses(self):
        for error in (RuntimeError('F10'), RuntimeError('检测到手动操作键盘或鼠标'), WindowTemporarilyBlocked('失焦')):
            self.step = 'goal'
            with patch.object(self.run, 'visit_area', side_effect=error), self.assertRaises(type(error)) as raised:
                self.run.run()
            self.assertIs(raised.exception, error)
        self.assertNotIn('返回', self.log)

    def far(self, right, down):
        """只留一条狼人的路，那一处离眼前正中这么远。"""
        place = 208+right, 404+down
        self.run.routes.saved = [{**road('狼人', 0), '地名': [['滨河公园', -931-place[0], -110-place[1]]]}]
        self.task.config.update({herd.LIMIT: 1, herd.MATERIAL: '狼人'})

        def icons(frame):
            x, y = 960+right-self.dragged[0], 537+down-self.dragged[1]
            return (vision.Area((x, y), 3, self.selection == 1),) if 0 < x < 1920 and 0 < y < 1080 else ()
        return icons

    def test_drag_from_covered_herd_rechecks_the_new_panel(self):
        icons, click = self.far(-1500, 200), self.click_client

        def drag(*ways):
            self.drag(*ways)
            self.step = 'map'

        def select(name, point, guard):
            click(name, point, guard)
            if name == 'herd_area':
                self.step = 'panel'
        self.run.drag, self.click_client = drag, select
        with patch.object(vision, 'areas', icons):
            self.assertIn('打了 1 处', self.run.run())
        self.assertEqual(self.moves, [(-1100, 197)])        # 拖一次就进了视野，不用拖到正中
        self.assertLess(self.log.index(('herd_area', (560, 540))), self.log.index(('herd_goto', (1492, 987))))

    def test_arrow_hides_only_the_road_under_it(self):
        self.step, self.run.recording = 'panel', False
        with patch.object(vision, 'areas', return_value=()), patch.object(vision, 'covered', lambda f, x, y: x == 960):
            self.assertFalse(goal.pick(self.run, '狼人'))
        self.assertEqual(self.run.gone, 1)
        self.assertEqual([r['地名'] for r, _ in self.run.left('狼人')], [road('狼人', 0)['地名']])
        self.assertEqual(self.moves, [])

    def test_no_icon_in_sight_moves_to_next_kind(self):
        self.goals[0] = goal.Row('女仆', (1,), (1523, 500))
        self.task.config[herd.LIMIT] = 1
        def icons(f):
            return self.icons(f) if ('herd_row', (1523, 730)) in self.log else ()
        with patch.object(vision, 'areas', icons):
            result = self.run.run()
        self.assertIn('打了 1 处', result)
        self.assertIn('有 2 处的怪还没刷新', result)
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)
        self.assertEqual(self.moves, [])        # 两处都在眼前，不用一处处拖过去看
        self.assertEqual(self.log.count(('herd_goto', (1492, 987))), 1)

    def test_map_goes_straight_to_a_road_out_of_sight(self):
        """12-29 实机：换个地方打开地图，看不到录路时记下的地名，就说没有要去的。照地名表拖过去。"""
        with patch.object(vision, 'areas', self.far(-2300, 900)):
            self.assertIn('打了 1 处 3 只', self.run.run())
        self.assertEqual(self.moves, [(-1100, 700), (-1100, 197)])
        self.assertEqual(self.run.road['地名'][0][0], '滨河公园')

    def test_place_the_panel_would_cover_is_looked_at_from_elsewhere(self):
        """12-29 实机：点了地图右边的一处，图没有滑动，说明栏出来正好盖住它，核对不了就停了。"""
        self.task.config[herd.RECORD] = True
        self.run.record_road = lambda: '录好了，去这处狼人聚集区的路 21 秒'
        click, first = self.click_client, vision.Area((960, 537), 3, False)

        def drag(*ways):
            self.drag(*ways)
            self.step = 'map'

        def pressed(name, point, guard):
            click(name, point, guard)
            if name == 'herd_area':
                self.step = 'panel'

        def icons(frame):
            x, y = 326-self.dragged[0], -272-self.dragged[1]
            shown = 0 < x < (1320 if frame == 'panel' else 1920) and 0 < y < 1080
            return (vision.Area((x, y), 2, frame == 'panel'),) if shown else (first,) if not any(self.dragged) else ()
        self.run.drag, self.click_client = drag, pressed
        with patch.object(vision, 'areas', icons):
            self.assertIn('录好了', self.run.run())
        self.assertEqual(self.moves, [(-1100, 0), (0, -700), (1100, 0)])

    def test_map_that_does_not_follow_the_hand_is_not_dragged_forever(self):
        self.run.drag = lambda *step: self.moves.append(step)
        self.run.routes.saved = [{**road('狼人', 0), '地名': [['金融区', 0, 0]]}]
        self.task.config[herd.MATERIAL] = '狼人'
        with patch.object(vision, 'areas', lambda f: ()):
            self.assertIn('打了 0 处', self.run.run())
        self.assertLessEqual(len(self.moves), 9)

    def test_no_drag_or_click_when_the_map_is_lost(self):
        def drag(*step):
            self.log.append('拖图')
            self.step = 'unknown'
        self.run.drag = drag
        self.far(-2300, 900)
        with patch.object(vision, 'areas', lambda _: ()), self.assertRaisesRegex(RuntimeError, goal.MAP_ERROR):
            self.run.run()
        self.assertEqual(self.log[-1], '拖图')
        self.assertEqual(self.log.count('拖图'), 1)

    def test_defeat_stops_without_pressing_escape_or_counting_the_battle(self):
        def lost(*args, **opts):
            self.step = 'dead'
        with patch.object(herd.combat, 'run_combat', lost), self.assertRaisesRegex(RuntimeError, '战斗失败') as caught:
            self.run.run()
        self.assertEqual(known_cause(str(caught.exception)).kind, Kind.PARTIAL)
        self.assertEqual(self.log[-1][0], 'herd_challenge')
        self.assertEqual(self.run.areas, 0)

    def test_unconfirmed_map_after_m_does_not_send_escape(self):
        self.step = 'unknown'
        self.activity_keys = lambda keys, *_: self.log.append(keys)
        with (patch.object(herd.street_ui, 'page', lambda *_: herd.street_ui.MAP),
              patch.object(vision.map_travel, 'panel_open', lambda _: False),
              self.assertRaisesRegex(RuntimeError, '大世界')):
            herd.herd_walk.look_around(self.run)
        self.assertEqual(self.log, [('m',)])

    def test_known_map_that_does_not_close_stops_after_one_escape(self):
        self.step = 'panel'
        self.send_reward_esc = lambda guard: self.log.append('返回')
        with self.assertRaisesRegex(RuntimeError, goal.MAP_ERROR):
            self.run.leave_map('狼人')
        self.assertEqual(self.log, ['返回'])

    def test_unread_goal_closes_and_reopens_before_selecting(self):
        self.step = 'unread'
        with patch.object(goal, 'page', lambda f, t: ('unread', None) if f == 'unread' else self.page(f, t)):
            self.assertIn('打了 2 处', self.run.run())
        self.assertLess(self.log.index('返回'), self.log.index(('herd_menu', (352, 326))))

    def test_one_read_is_not_enough_and_empty_areas_are_skipped(self):
        self.prompts = ['宣战', '抓取']
        self.people = []
        self.assertEqual(self.run.run(), '打了 0 处 0 只，没读到掉落，有 2 处没打成')
        self.assertEqual(self.walked(), [0, 200])
        self.assertGreaterEqual(self.now, 50)
        self.assertIn('转向', self.log)
        self.assertIn(('w',), self.log)
        self.assertFalse(self.fights)

    def test_walks_up_to_the_marker_and_ignores_people_on_the_way(self):
        """标记右前方 9 米，左边三米有个路人。先转向标记，走到跟前才宣战。"""
        self.prompts.clear()
        place = [0., 6.]
        def seen(*_):
            left = 9-(place[1]-6)
            return NS(x=1100, y=600, metres=round(left), bearing=20 if '转向' not in self.log else 0)
        def step(keys, seconds, guard, release_when=None):
            self.log.append(keys)
            place[1] += 7*seconds
            if 9-(place[1]-6) <= 3.5:
                self.prompts = ['宣战']*9
        self.run.native.activity_keys = step
        with patch.object(vision, 'marker', seen), patch.object(herd, 'others', lambda _: [(-40, 3)]):
            self.assertEqual(self.run.search_area(lambda *_: (0, 6, 0), (0, 0)), herd.FIGHT)
        self.assertEqual(self.log[0], '转向')
        self.assertLessEqual(self.log.count(('w',)), 3)

    def test_bystanders_are_left_alone_and_the_group_further_off_is_found(self):
        """12-29 实机：身边站着两个工人，十三米外才是狼人。原来一直对着工人转，说没找到人。"""
        me, folk, pack = [0., 0., 45.], [(-1.4, .6), (-1., 1.5)], (5., 12.)

        def seen(*_):
            found = []
            for x, y in (*folk, pack):
                far = dist(me[:2], (x, y))
                bearing = (degrees(atan2(x-me[0], y-me[1]))-me[2]+180) % 360-180
                if abs(bearing) < 45:
                    found.append((bearing, far, 0, False))
            return found

        def turn(angle):
            self.advance(.3)
            me[2] += angle

        def step(keys, seconds, guard, release_when=None):
            self.advance(seconds)
            me[0] += 7*seconds*sin(radians(me[2]))
            me[1] += 7*seconds*cos(radians(me[2]))

        def words(*_a, **_k):
            near = any(far < 3 and abs(bearing) < 30 for bearing, far, *_ in seen() if far == dist(me[:2], pack))
            return [('宣战' if near else '抓取', (1824, 785))]
        self.run.turn, self.run.native.activity_keys = turn, step
        mark = lambda *_: NS(x=1000, y=600, metres=round(dist(me[:2], (1., 1.))), bearing=0)
        with patch.object(vision, 'marker', mark), patch.object(herd, 'others', seen), patch.object(herd, 'read', words):
            self.assertEqual(self.run.search_area(lambda *_: tuple(me), (0, 0)), herd.FIGHT)
        self.assertLess(dist(me[:2], pack), 3)
        self.assertLess(self.now, 20)

    def test_those_who_stand_together_come_before_a_nearer_passer_by(self):
        """12-29 实机：广场上人来人往，狼人三个一起在墙边。原来谁近找谁，跟着路人转了二十多秒。"""
        self.prompts.clear()
        folk = [(-31, 6.9, 0, False), (24, 8.4, 0, False), (44, 12.7, 0, False), (2, 14.2, 0, False), (11, 16.9, 0, False)]
        turned = []

        def step(keys, seconds, guard, release_when=None):
            self.log.append((keys, turned[:]))
            self.prompts = ['宣战']*9
        self.run.turn, self.run.native.activity_keys = turned.append, step
        with patch.object(herd, 'others', lambda _: folk):
            self.assertEqual(self.run.search_area(lambda *_: (0, 0, 0), (0, 0)), herd.FIGHT)
        self.assertEqual(turned, [])        # 狼人就在正前方，不转向身边的路人
        self.assertEqual(self.log[0], (('w',), []))

    def test_pack_that_attacks_while_the_picture_flashes_is_fought(self):
        """12-29 实机：怪扑上来时画面一闪，认不出站在哪，被当成走不到，接着去点培养目标，整轮停下。"""
        self.prompts, self.people = [], []
        places = iter([(0, 0, 0)]*4)

        def ground(frame, now):
            at = next(places, None)
            if not at:
                self.step = 'fight'
            return at
        self.run.ground, self.task.config[herd.LIMIT] = ground, 1
        self.assertEqual(self.run.run(), '打了 1 处 3 只，掉落 完整的铁血爪牙 1 个、盎司 180')
        self.assertNotIn(('herd_challenge', (960, 540)), self.log)

    def test_pack_that_attacks_after_giving_up_is_fought_too(self):
        page, asked = self.page, []

        def attacked(frame, task):
            if frame == 'world' and self.run.missed_roads and not asked:
                asked.append(self.now)
                self.step = 'fight'
            return page(frame, task)
        self.run.approach_area = lambda: herd.MISSED if not asked else herd.EMPTY
        self.task.config[herd.LIMIT] = 1
        with patch.object(goal, 'page', attacked):
            self.assertIn('打了 1 处 3 只', self.run.run())

    def test_wont_step_out_of_the_search_circle(self):
        self.prompts.clear()
        self.assertEqual(self.run.search_area(lambda *_: (0, 13, 0), (0, 0)), herd.EMPTY)
        self.assertNotIn(('w',), self.log)
        self.assertEqual(self.run.search_area(lambda *_: (0, 16, 0), (0, 0)), herd.MISSED)

    def test_blocked_road_is_tried_once_more_after_the_others(self):
        """走不到的那处排到最后再试一次，两次都不行就不再去。"""
        walk = self.walk
        def blocked(road):
            walk(road)
            if road['地名'][0][1] == 0:
                self.run.missed = ['第 1 到 2 点']
        self.run.walk = blocked
        self.assertIn('打了 1 处 3 只', result := self.run.run())
        self.assertIn('有 2 处没打成', result)
        self.assertEqual(self.walked(), [0, 200, 0])

    def test_other_landing_is_left_out_at_once(self):
        def walk(road):
            self.log.append(('走路', road['地名'][0][1]))
            raise RuntimeError('落点和录的时候不一样，没有照着走')
        self.run.walk = walk
        self.assertEqual(self.run.run(), '打了 0 处 0 只，没读到掉落，有 2 处没打成')
        self.assertEqual(self.walked(), [0, 200])

    def test_wrong_dialog_or_different_selected_icon_blocks_travel(self):
        self.step = 'panel'
        self.run.destination = '狼人', self.icons('panel')[1]
        with self.assertRaisesRegex(RuntimeError, '点击前'):
            self.run.click('goto', (1492, 987))
        with self.assertRaisesRegex(RuntimeError, '点击前'):
            self.run.click('confirm', (1130, 640))
        self.assertEqual(self.log, [])

    def test_button_that_moved_a_few_pixels_is_still_clicked(self):
        for name, seen in (('goto', (1492, 984)), ('confirm', (1130, 645))):
            for point, pressed in ((seen, True), ((seen[0], seen[1]+30), False)):
                checks = []
                self.run.native.click_client = lambda label, at, check: checks.append(check)
                self.run.offered = lambda _: (herd.ui.GOTO, point)
                with self.subTest(name, pressed=pressed), \
                        patch.object(herd.ui, 'confirm', lambda *_: point), patch.object(self.run.native, 'point', (1, 1)):
                    self.run.click(name, (1492, 987) if name == 'goto' else (1130, 640))
                    if pressed:
                        checks[0]()
                    else:
                        with self.assertRaisesRegex(RuntimeError, '点击前'):
                            checks[0]()

    def test_attack_during_a_short_step_releases_before_combat(self):
        self.task.config[herd.LIMIT] = 1
        def attacked(keys, seconds, guard, release_when):
            self.step = 'fight'
            try:
                release_when()
            finally:
                self.log.append('已松开')
        self.activity_keys = attacked
        self.assertIn('打了 1 处', self.run.run())
        self.assertIn('已松开', self.log)
        self.assertNotIn(('herd_challenge', (960, 540)), self.log)

    def test_goal_order_after_first_kind_is_full(self):
        self.goals[0] = goal.Row('女仆', (1,), (1523, 500))
        battle = self.combat
        def full(*args, **opts):
            battle(*args, **opts)
            self.goals[0] = goal.Row('女仆', (0,), (1523, 500))
        with patch.object(herd.combat, 'run_combat', full):
            self.assertIn('打了 2 处', self.run.run())
        self.assertEqual([item[1] for item in self.log if item[0] == 'herd_row'], [(1523, 500), (1523, 730)])

    def test_kinds_without_a_road_are_named_not_opened(self):
        """没录过路的怪不开地图，收尾时说出来。一条路都没有就不开始。"""
        self.goals[0] = goal.Row('女仆', (1,), (1523, 500))
        self.run.routes.saved = [road('狼人', 200)]
        result = self.run.run()
        self.assertEqual(result, '打了 1 处 3 只，掉落 完整的铁血爪牙 1 个、盎司 180，女仆还没有录好的路')
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)
        self.assertNotIn(('herd_row', (1523, 500)), self.log)
        self.assertEqual(self.walked(), [200])
        self.log.clear()
        self.run.routes.saved = []
        with self.assertRaisesRegex(RuntimeError, '还没有去聚集区的路') as caught:
            self.run.run()
        self.assertEqual((known_cause(str(caught.exception)).kind, self.log), (Kind.NOT_SUBMITTED, []))

    def test_skip_landing_then_indoor_then_reset(self):
        from src.daily_flow import player_input
        self.task.config[herd.RECORD] = True
        self.run.routes.saved = []
        self.task.start_time = self.task._f10_run = object()
        self.run.start = lambda _: ('路', '地')
        with (patch.object(player_input, 'f10_down', return_value=False),
              patch.object(self.run, 'take', side_effect=RuntimeError('没有录到可走的路段，未保存路线'))):
            result = self.run.run()
        self.assertIn('先不录', result)
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)
        first = self.run.road
        self.task.start_time = object()
        self.run.routes = herd.herd_routes.Routes(self.run.routes.path)
        self.assertFalse(self.run.routes.saved)
        self.assertTrue(self.run.wanted('女仆', first['地名']))
        with patch.object(self.run, 'start', side_effect=RuntimeError('传送后没有认出落点')):
            result = self.run.run()
        self.assertIn('没有认出落点，这一处先不录', result)
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)
        self.assertNotEqual(first, self.run.road)
        result = self.run.run()
        self.assertIn('已清空跳过名单', result)
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)
        self.run.routes = herd.herd_routes.Routes(self.run.routes.path)
        self.assertEqual(self.run.wanted('狼人', first['地名']), first)

    def test_recording_goes_to_a_place_without_a_road_and_ends_there(self):
        self.task.config[herd.RECORD] = True
        self.run.routes.saved = [road('狼人', 0)]
        self.run.start = lambda road: setattr(self.run, 'landing', [3., 4.]) or ('路', '地')
        self.run.take = lambda *_, ready: (road('狼人', 0)['轨迹'], None, 21.4, False)
        result = self.run.run()
        self.assertEqual((result, self.selection), ('录好了，去这处狼人聚集区的路 21 秒', 1))
        self.assertEqual(known_cause(result).kind, Kind.FINISHED)
        self.assertEqual([r['地名'] for r in herd.herd_routes.Routes(self.run.routes.path).saved][-1], [['临河区', 200, -437]])
        self.run.take = lambda *_, ready: self.fail('都录过了')
        self.selection = 0
        self.assertIn('打了 0 处', self.run.run())

    def test_third_filter_click_is_checked(self):
        with patch.object(self.run, 'wait', side_effect=[(True,)]*3+[(False,)]), patch.object(self.run, 'checked_click') as click:
            goal.show_all(self.run)
            self.assertEqual(click.call_count, 3)

    def test_a_named_monster_hidden_by_the_game_filter_is_shown_first(self):
        # 12-29 实机：跑过历练后游戏里的筛选开着，列表里只剩一个副本，填了狼人也说没有要去的。
        everything = tuple(self.goals)
        self.filtered = True

        def page(frame, task):
            if frame == 'goal':
                return 'goal', () if self.filtered else everything, ()
            return self.page(frame, task)
        click = self.click_client

        def hovers(name, point, guard):
            self.hovering = name == 'herd_only'     # 鼠标一停上去就看不清了
            click(name, point, guard)
        self.click_client = hovers
        with patch.object(goal, 'page', page):
            self.task.config[herd.LIMIT] = 1
            result = self.run.run()     # 按培养目标刷：筛选是玩家自己的选择，不去动它
            self.assertIn('培养目标里没有要打的怪物', result)
            self.assertIn('仅显示当前危情等级所需材料', result)
            self.assertEqual(known_cause(result).kind, Kind.FINISHED)
            self.assertTrue(self.filtered)
            self.task.config[herd.MATERIAL] = '狼人'
            self.assertIn('打了 1 处 3 只', self.run.run())
        self.assertFalse(self.filtered)
        self.assertEqual([p for name, p in filter(lambda one: one[0] == 'herd_only', self.log)], [(1619, 316)])

    def test_monsters_at_the_end_of_a_long_goal_list(self):
        """开头几行都不是怪物时照样往下翻，看到的字不再变才算到底。"""
        lines = '资金筹集', '实战锻炼', '燃烧实验', '于采集区获取', '大世界击败【狼人】类敌人后获取'
        for monsters in (True, False):
            with self.subTest(monsters=monsters):
                self.log.clear()
                self.step, top = 'goal', [0]
                last = lines if monsters else lines[:4]

                def scroll(guard, ticks, check):
                    self.log.append('下翻')
                    top[0] = min(top[0]+1, len(last)-2)
                    return ticks

                def page(frame, task):
                    if frame != 'goal':
                        return self.page(frame, task)
                    shown = last[top[0]:top[0]+2]
                    rows = tuple(goal.Row('狼人', (5, 5), (1523, 730)) for text in shown if '狼人' in text)
                    return 'goal', rows, tuple((text, 400+145*i) for i, text in enumerate(shown))
                self.goal_scroll = scroll
                with patch.object(goal, 'page', page):
                    self.assertEqual(goal.choose(self.run, goal.AUTO, set()), '狼人' if monsters else None)
                self.assertEqual(self.log.count('下翻'), 3)

    def test_specific_kind_and_scroll(self):
        self.step = 'goal'
        before, self.goals = self.goals, [self.goals[1]]
        def scroll(*args):
            self.goals = before
            return 2
        self.goal_scroll = scroll
        self.assertEqual(goal.choose(self.run, '女仆', set()), '女仆')
        self.assertIn(('herd_row', (1523, 500)), self.log)


class Others(unittest.TestCase):
    def test_people_around_exclude_the_player(self):
        boxes = [herd.people.Person(520, 430, 780, 1030, .99), herd.people.Person(970, 497, 1020, 600, .9),
                 herd.people.Person(1170, 475, 1260, 730, .85)]
        with patch.object(herd.people, 'find', lambda f: boxes):
            self.assertEqual(min(herd.others(None), key=lambda one: one[1]), herd.street_aim.others(boxes[-1:])[0])

    def test_the_player_alone_against_a_wall_is_not_the_herd(self):
        for box in (herd.people.Person(759, 362, 1023, 994, .8), herd.people.Person(572, 245, 1108, 1081, .83)):
            with patch.object(herd.people, 'find', lambda _: [box]):
                self.assertEqual(herd.others(None), [])


@unittest.skipUnless(find_spec('ok'), '需要任务框架')
class Entry(unittest.TestCase):
    def test_timeout_keeps_seen_drops_without_crediting_starting_count(self):
        from src.tasks import HerdTask as entry
        task = entry.HerdTask(executor=NS(scene=None), app=None)
        task.config = dict(task.default_config)

        def fight(*args, watch, **kwargs):
            for now in (1., 2.):
                watch(dict(page='combat', frame='掉落'), now)
            raise entry.RoundOver('自动刷怪物材料达到总超时')

        with (patch.object(entry, 'PlayerInput', nullcontext), patch.object(minimap_lock, 'prepare'),
              patch.object(herd.HerdRun, 'run', herd.HerdRun.fought), patch.object(herd.HerdRun, 'wait', return_value=True),
              patch.object(herd.combat, 'run_combat', fight), patch.object(loot, 'glimpse', lambda f: f),
              patch.object(loot.fight_icon, 'progress', return_value=('0', '3')),
              patch.object(loot, 'fragments', return_value=[(30, ('盎司', 210))])):
            result = task.run_flow(NS(), None, None)
        self.assertIn('打了 0 处 0 只，掉落 盎司 210', result)

    def test_settings_and_timeout_in_combat(self):
        from src.tasks import HerdTask as entry
        task = entry.HerdTask(executor=NS(scene=None), app=None)
        task.config = dict(task.default_config)
        self.assertEqual((task.config[herd.MATERIAL], task.config[herd.LIMIT]), (goal.AUTO, 5))
        self.assertNotIn('领取次数', task.config)
        self.assertNotIn('允许消耗精力领奖', task.config)
        self.assertNotIn(herd.combat.SINGLE, task.config)
        with self.assertRaisesRegex(RuntimeError, '前台'):
            task.run_flow(NS(is_child_session=True), None, None)
        def timeout(run):
            run.areas, run.enemies = 2, 5
            run.total['盎司'] = 180
            with patch.object(entry, 'monotonic', lambda: task.deadline):
                task.check_exit_policy()
        with (patch.object(entry, 'PlayerInput', nullcontext), patch.object(minimap_lock, 'prepare') as prepare,
              patch.object(herd.HerdRun, 'run', timeout)):
            result = task.run_flow(NS(), None, None)
            self.assertIn('达到总超时', result)
            self.assertIn('打了 2 处 5 只，掉落 盎司 180', known_cause(result).reason)
            self.assertEqual(known_cause(result).kind, Kind.TIMEOUT)
        self.assertEqual(prepare.call_args.kwargs, {'change_mode': False})
        self.assertIsNone(task.deadline)
