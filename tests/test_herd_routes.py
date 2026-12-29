"""去聚集区的路：录下来、认出是哪一处、照着走。"""
from collections import deque
from itertools import count
import json
from math import dist
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch

from src.daily_flow.modules import gather, herd, herd_goal as goal, herd_routes as routes, street_hunt as street
from src.daily_flow.modules.gather_walk import Trail

NAMES = [['许普诺斯花房', 265, -181], ['福荣区', 484, -157]]
TRACK = [dict(位置=[0, 0]), dict(位置=[0.0, 3.0]), dict(位置=[1.0, 6.0])]


def road(**more):
    return {'怪物': '狼人', '地名': NAMES, '落点': [-20.5, 31], '日期': '2026-12-29 04:00:00', '录制秒数': 12.5,
            '轨迹': TRACK, '原始轨迹': TRACK, **more}


class Store(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))/routes.FILE
        self.shipped = routes.BUILTIN
        self.enterContext(patch.object(routes, 'BUILTIN', ()))      # 随包的路单独测

    def test_a_place_is_known_by_one_name_at_the_same_distance(self):
        """地图停的位置不同，看得到的地名也不同。连锁店同名，位置不一样就不是同一处。"""
        self.assertTrue(routes.same(NAMES, [['丰草区', -615, -227], ['许普诺斯花房', 258, -182]]))
        for other in ([['许普诺斯花房', -100, 40]], [['时尚步行街', 265, -181]], []):
            self.assertFalse(routes.same(NAMES, other))

    def test_two_views_without_a_common_name_still_agree(self):
        """录的时候只看到许普诺斯花房，这次只看到丰草区。两个地名在城里的位置是量过的，算出来是同一处。"""
        x, y = routes.where(NAMES)
        a, b = routes.PLACES['丰草区']
        self.assertTrue(routes.same(NAMES, [['丰草区', a-x+3, b-y-4]]))
        self.assertFalse(routes.same(NAMES, [['丰草区', a-x+40, b-y]]))
        self.assertIsNone(routes.where([['没听过的地方', 1, 2]]))
        # 有一个读错了位置，跟着多数走
        self.assertEqual(routes.where([['丰草区', a-x+300, b-y], *NAMES]), (x, y))

    def test_a_place_name_with_one_character_missing_or_wrong_is_still_known(self):
        """12-29 实机：图上只看得见「教堂北区」，中间一个字被挡住读成「教北区」，整处就认不出在哪。"""
        for read, name, shift in (('教北区', '教堂北区', 0), ('时报亭', '及时报亭', -10), ('教党北区', '教堂北区', 0),
                                  ('许普诺斯花', '许普诺斯花房', 10), ('教堂西区', '教堂西区', 0), ('桥前', None, 0),
                                  ('桥前路', '桥前路', 0), ('自由人广场', '自由人广场', 0)):
            with self.subTest(read), patch.object(routes, 'read', lambda *_: [(read, (900, 700))]):
                self.assertEqual(routes.words(None, None), [(name, (900+shift, 700))] if name else [])

    def test_log_window_and_short_words_are_not_place_names(self):
        words = [('开始找狼人聚集区', (200, 600)), ('福荣区', (700, 300)), ('LV12', (900, 300)), ('前往', (800, 700))]
        with patch.object(routes, 'read', lambda *_: words):
            found = routes.words(None, None)
        self.assertEqual(routes.landmarks(found, (500, 500)), [['福荣区', 200, -200]])

    def test_saved_again_replaces_the_same_place_only(self):
        store = routes.Routes(self.path)
        self.assertFalse(store.known('狼人'))
        store.add(road())
        store.add(road(怪物='女妖'))
        store.add(road(地名=[['公司分部', 10, 20]]))
        store.add(road(录制秒数=9))
        again = routes.Routes(self.path)
        self.assertEqual([(r['怪物'], r['录制秒数']) for r in again.saved], [('女妖', 12.5), ('狼人', 12.5), ('狼人', 9)])
        self.assertEqual(again.find('狼人', NAMES)['录制秒数'], 9)
        self.assertIsNone(again.find('蜡尸', NAMES))

    def test_broken_file_is_kept(self):
        for text in ('坏文件', json.dumps({'版本': 1, '路线': [road(轨迹=[])]}), json.dumps({'版本': 1, '路线': [road(落点='北')]})):
            self.path.write_text(text, encoding='utf8')
            with self.assertRaisesRegex(RuntimeError, '已保留原文件'):
                routes.Routes(self.path)
            self.assertEqual(self.path.read_text(encoding='utf8'), text)


    def test_shipped_roads_are_whole_and_told_apart(self):
        """随包的路线只写拐弯处，读出来和自己录的一样能用；同一处只收一条，自己录过的先用自己的。"""
        line = routes.road('狼人', routes.where(NAMES), (3, 4), [(0, 0), (0, 9, 1), (-6, 9)])
        self.assertTrue(routes.valid(line))
        self.assertEqual([p['位置'] for p in line['轨迹']], [[0, 0], [0.0, 3.0], [0.0, 6.0], [0, 9], [-3.0, 9.0], [-6, 9]])
        self.assertEqual([p['位置'] for p in line['轨迹'] if '空格' in p], [[0, 9]])
        self.assertTrue(self.shipped)
        for i, one in enumerate(self.shipped):
            with self.subTest(one['落点']):
                self.assertTrue(routes.valid(one))
                self.assertFalse([o for o in self.shipped[i+1:] if o['怪物'] == one['怪物'] and routes.same(o['地名'], one['地名'])])
                track = [p['位置'] for p in one['轨迹']]
                self.assertEqual(track[0], [0, 0])
                self.assertLess(dist(track[-1], [-v for v in one['落点']]), 14)        # 走完就在标记旁边
                self.assertLessEqual(max(map(dist, track, track[1:])), 4)
        with patch.object(routes, 'BUILTIN', (line,)):
            store = routes.Routes(self.path)
            self.assertEqual(store.find('狼人', NAMES), line)
            store.add(road())
            self.assertEqual(store.find('狼人', NAMES), road())


class Roads(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.now, self.log = 0., []
        self.task = NS(info_set=lambda k, v: self.log.append(v), log_info=self.log.append, sleep=self.sleep,
                       config={herd.MATERIAL: goal.AUTO, herd.LIMIT: 1})
        self.run = herd.HerdRun(self.task, None, None, NS(path=self.folder/'日常.json'), street.settings({}), person=None)

    def sleep(self, seconds):
        self.now += seconds

    def land(self, saved, found=True):
        """大地图上落在 (400, 300)，聚集区在 (500, 200)。"""
        self.run.map_image, self.run.destination = object(), ('狼人', NS(point=(500, 200)))
        at = 400, 300
        with patch.object(herd.herd_walk, 'land', lambda run, image: (NS(last=at), at) if found else None):
            return self.run.start(saved)

    def test_landing_is_the_origin_and_must_be_the_recorded_one(self):
        route, _ = self.land({})
        self.assertEqual((self.run.landing, route.axis, tuple(route.local((3., 4., 90.)))), ([-38.2, -38.2], 0, (3., 4.)))
        self.land(road(落点=[-36, -40]))
        for saved, found, why in ((road(落点=[-32, -38]), True, '落点和录的时候不一样'), ({}, False, '没有认出落点')):
            with self.assertRaisesRegex(RuntimeError, why):
                self.land(saved, found)
        self.run.map_image = None
        with self.assertRaisesRegex(RuntimeError, '没有认出落点'):
            self.run.start({})

    def test_recording_wants_places_without_a_road_and_farming_those_with_one(self):
        other = [['公司分部', 10, 20]]
        self.run.routes.add(road())
        self.assertEqual(self.run.wanted('狼人', NAMES), road())
        self.assertIsNone(self.run.wanted('狼人', other))
        self.assertIsNone(self.run.wanted('女妖', NAMES))
        self.run.over.append(road())
        self.assertIsNone(self.run.wanted('狼人', NAMES))
        self.run.recording = True
        self.assertIsNone(self.run.wanted('狼人', NAMES))
        self.assertEqual(self.run.wanted('狼人', other), {'怪物': '狼人', '地名': other})
        self.assertIsNone(self.run.wanted('狼人', []))          # 周围认不出地名，以后就找不回这一处

    def test_skip_only_on_short_f10_near_landing(self):
        from src.daily_flow import player_input
        run = self.run
        run.start = lambda _: ('路', '地')
        run.destination = '狼人', NS(point=(500, 500))
        run.road = {'怪物': '狼人', '地名': NAMES}
        run.landing = [0, 0]
        self.enterContext(patch.object(routes, 'words', return_value=[]))
        self.task.start_time = self.task._f10_run = object()
        run.take = lambda *a, **kw: ([TRACK[0], dict(位置=[0, 2.99])], None, 1, False)
        with patch.object(player_input, 'f10_down', return_value=True):
            with self.assertRaisesRegex(RuntimeError, '按下 F10'):
                run.record_road()
        self.assertFalse(run.routes.path.exists())
        with patch.object(player_input, 'f10_down', return_value=False):
            self.assertIn('先不录', run.record_road())
            run.take = lambda *a, **kw: (TRACK[:2], None, 1, False)
            self.assertIn('录好了', run.record_road())
        run.routes = routes.Routes(run.routes.path)
        self.assertTrue(run.routes.skipped)
        self.assertTrue(run.wanted('狼人', NAMES))

    def test_f10_seen_before_it_is_noted_in_the_background_still_skips(self):
        """按下的那一刻先被取帧前的检查看到，后台每 40 毫秒才记一次，这时还没记上。"""
        from src.daily_flow import player_input
        run = self.run
        run.start, run.destination, run.landing = lambda _: (Trail(run.say), None), ('狼人', NS(point=(500, 500))), [0, 0]
        run.road = {'怪物': '狼人', '地名': NAMES}
        self.assertFalse(player_input.stopped_by_f10(self.task))
        with (patch.object(routes, 'words', return_value=[]), patch.object(gather, 'SpaceWatch', return_value=NS(stop=lambda: None)),
              patch.object(gather.BountyRun, 'guard', side_effect=RuntimeError(gather.F10)),
              patch.object(player_input, 'f10_down', return_value=False)):
            self.assertIn('先不录', run.record_road())
        self.assertTrue(run.routes.skipped)

    def test_legacy_and_broken_skip_list(self):
        data = {'版本': 1, '路线': [road()]}
        self.path = self.folder/routes.FILE
        self.path.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(routes.Routes(self.path).find('狼人', NAMES), road())
        for bad in ({}, [{'怪物': '狼人', '地名': [['临河区', 2, None]]}]):
            text = json.dumps(dict(data, 暂不录=bad))
            self.path.write_text(text, encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, '保留原文件'):
                routes.Routes(self.path)
            self.assertEqual(self.path.read_text(encoding='utf-8'), text)

    def test_a_gap_is_filled_and_a_road_lost_halfway_is_not_saved(self):
        def start(saved):
            self.run.landing = [-20.5, 31]
            return '路', '地'
        self.run.start, self.run.road = start, {'怪物': '狼人', '地名': NAMES[:1]}
        self.run.destination = '狼人', NS(point=(500, 500))
        self.enterContext(patch.object(routes, 'words', lambda *_: [('福荣区', (984, 343))]))      # 点中以后才看得到的地名
        far = [dict(位置=[0, 0]), dict(位置=[0.0, 3.0]), dict(位置=[9.0, 15.0])]     # 画面卡了一下，隔开十五米
        self.run.take = lambda *_, ready: (far, None, 12.5, True)
        self.assertIn('没有保存', self.run.record_road())
        self.assertFalse((self.folder/routes.FILE).exists())
        self.run.take = lambda *_, ready: (far, None, 12.5, False)
        self.assertEqual(self.run.record_road(), '录好了，去这处狼人聚集区的路 12 秒')
        saved = routes.Routes(self.folder/routes.FILE).find('狼人', NAMES[1:])
        self.assertCountEqual(saved['地名'], NAMES)
        self.assertEqual([p['位置'] for p in saved['轨迹']], [[0, 0], [0.0, 3.0], [2.25, 6.0], [4.5, 9.0], [6.75, 12.0], [9.0, 15.0]])


    def test_being_attacked_ends_the_recording(self):
        """有的怪看见人就扑上来，来不及按 F10。打起来就收尾，不算走丢。"""
        frames, clock = iter(['路']*6+['开打']), count(0, .2)
        run, points = self.run, [dict(位置=[0, 0])]
        run.walkable, run.task.executor = lambda frame: frame == '路', NS(next_frame=None)
        route = Trail(run.say)
        route.locate((0, 0), None)
        route.axis = 0
        with (patch.object(gather, 'read_frame', lambda *_, **__: next(frames)), patch.object(street, 'monotonic', lambda: next(clock)),
              patch.object(gather.BountyRun, 'guard', lambda run: None), patch.object(herd.fight_icon, 'visible', lambda frame: frame == '开打')):
            with patch.object(street.street_ui, 'can_climb', return_value=False), patch.object(gather, 'offline', return_value=0):
                lost = run.capture(route, lambda frame, t: (0., 5*t, 0.), points, herd.NoPickups(), deque([1.1]), 0.)
        self.assertEqual(points[-1]['空格']['位置'], [0., 5.])
        self.assertEqual((lost, points[-1]['位置']), (False, [0., 5.]))


class Places(unittest.TestCase):
    def setUp(self):
        self.near, self.far = [], []        # 推算的位置；大地图上认出的位置
        self.locator = NS(last=(100., 100.), find=lambda frame, now: self.far.pop(0))
        self.where = herd.herd_walk.Where(self.locator, lambda frame, now: self.near.pop(0))
        self.metres = herd.street_ui.METRES

    def at(self, near, far):
        self.near.append(near)
        self.far.append(far)
        return self.where(None, 0.)

    def test_the_big_map_comes_first_and_the_last_known_place_carries_on(self):
        k = self.metres
        self.assertIsNone(self.at((0., 0., 0.), None))                  # 还没认出过
        self.assertEqual(self.at((5., 5., 10.), (100., 100., 100.)), (0., 0., 100.))
        # 推算的坐标比正北偏 90 度：往它的正前方走 4 米，就是往东 4 米
        x, y, yaw = self.at((5., 9., 30.), None)
        self.assertAlmostEqual(x, 4.)
        self.assertAlmostEqual(y, 0.)
        self.assertEqual(yaw, 120.)
        self.assertAlmostEqual(self.locator.last[0], 100+4/k)       # 接着在这附近认
        self.assertEqual(self.at(None, (110., 90., -170.)), (10*k, 10*k, -170.))
        self.assertIsNone(self.at(None, None))


if __name__ == '__main__':
    unittest.main()
