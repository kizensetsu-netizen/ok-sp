"""自动悬赏：读画面的规则，以及用一个小状态机代替游戏走完整流程。不启动游戏，不发真实输入。"""
from contextlib import ExitStack
from math import radians, tan
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

try:
    import cv2
    import numpy as np
    from src.daily_flow import stop_outcome, turn_rate
    from src.daily_flow.failure import Kind, known_cause
    from src.daily_flow.modules import bounty, bounty_ui as ui
    from src.daily_flow.modules.marker_walk import ARRIVED
    from src.daily_flow.modules.reward_ui import HOME, MENU
    from src.daily_flow.window_retry import RetryExhausted, WindowTemporarilyBlocked
except ModuleNotFoundError as error:
    if error.name not in ('numpy', 'cv2'):
        raise
    bounty = None


@unittest.skipIf(bounty is None, '需要 NumPy 与 OpenCV')
class ReadingTests(unittest.TestCase):
    """画面用坐标当像素值，替身 OCR 由此知道读的是哪一块。words：[(文字, x, y)]。"""

    def setUp(self):
        y, x = np.mgrid[0:1080, 0:1920]
        self.frame = np.dstack((x, y, x)).astype(np.uint16)
        self.words = []
        self.task = NS(ocr=self.ocr)

    def ocr(self, *, frame, threshold, log, screenshot):
        high, wide = frame.shape[:2]
        scale = round(wide / (int(frame[0, -1, 0]) - int(frame[0, 0, 0]) + 1))
        left, top = (int(value) - size//2/scale for value, size in zip(frame[high//2, wide//2], (wide, high)))  # 转平时中心不动
        return [NS(name=text, x=(x-left)*scale-10, y=(y-top)*scale-5, width=20, height=10)
                for text, x, y in self.words if 0 <= (x-left)*scale < wide and 0 <= (y-top)*scale < high]

    def test_page_names_and_entries(self):
        self.assertIsNone(ui.title(self.frame, self.task))
        self.words = [('悬赏缉录', 180, 64), ('前往万事公契栏', 961, 569)]
        self.assertEqual(ui.title(self.frame, self.task), ui.CASE)
        self.assertEqual(ui.vacant(self.frame, self.task), (961, 569))
        self.words = [('回悬赏缉录', 448, 470)]  # 图标有时被读成一个字粘在前面
        self.assertEqual(ui.menu_entry(self.frame, self.task), (448, 470))

    def test_a_name_split_at_the_quotes_is_joined_and_foreign_text_is_left_out(self):
        self.words = [('“狼来了”', 1040, 610), ('非法债主', 860, 612), ('icense', 960, 600)]
        self.assertEqual(ui.target(self.frame, self.task), '非法债主“狼来了”')
        self.words = [('安保部员', 860, 612), ('员“铁心多莉”', 1040, 610)]  # 交界的字两段里都有
        self.assertEqual(ui.target(self.frame, self.task), '安保部员“铁心多莉”')

    def test_panel_tells_locked_targets_and_talk_leads_apart(self):
        self.assertIsNone(ui.panel(self.frame, self.task))
        self.words = [('催债打手', 1500, 60), ('未发现悬赏目标', 1621, 988)]
        self.assertEqual(ui.panel(self.frame, self.task), ui.Panel('催债打手', False, False))
        self.words = [('催债打手', 1500, 60), ('追踪调查', 1621, 988)]
        self.assertEqual(ui.panel(self.frame, self.task), ui.Panel('催债打手', True, False))
        for y in (300, 436):  # A 级悬赏多一段「额外效果」，敌人预览会往下移
            self.words[2:] = [('敌人预览', 1420, y)]
            self.assertEqual(ui.panel(self.frame, self.task), ui.Panel('催债打手', True, True))

    def test_only_the_travel_question_is_confirmed(self):
        self.words = [('确认', 1131, 640), ('是否返回登录界面', 960, 530)]
        self.assertIsNone(ui.confirm(self.frame, self.task))
        self.words = [('确认', 1131, 640), ('是否快速移动到距离最近的思维', 960, 510), ('图钉处并追踪目标？', 960, 545)]
        self.assertEqual(ui.confirm(self.frame, self.task), (1131, 640))
        self.assertIsNone(ui.nearer(self.frame, self.task))
        self.words = [('取消', 788, 642), ('确认', 1130, 645), ('当前位置更接近目标点,是否确认使用快速移动?', 960, 530)]
        self.assertIsNone(ui.confirm(self.frame, self.task))
        self.assertEqual(ui.nearer(self.frame, self.task), ((788, 642), (1130, 645)))

    def test_board_slots(self):
        self.words = [('哈曼特', 540, 675), ('银刃', 1400, 675), ('刷新时间00:04:07', 945, 795)]
        self.assertEqual(ui.slots(self.frame, self.task), ())  # 不在告示板上
        self.words.append(('万事公契栏', 190, 64))
        self.assertEqual(ui.slots(self.frame, self.task), (ui.Slot('哈曼特'), ui.Slot(None, 247), ui.Slot('银刃')))

    def test_a_bounty_called_three_question_marks_is_not_an_empty_slot(self):
        self.words = [('万事公契栏', 190, 64), ('？？？', 540, 675), ('？？？', 945, 675), ('???', 1400, 675), ('刷新时间00:04:59', 1400, 795)]
        self.assertEqual(ui.slots(self.frame, self.task), (ui.Slot(None), ui.Slot(None), ui.Slot(None, 299)))  # 海报还没翻完
        for x0, y0, x1, y1 in ui.RANK_AREAS[1:]:
            self.frame[y0+40:y1-40, x0+50:x1-50] = 70, 70, 210     # 红色的等级字母
        self.assertEqual(ui.slots(self.frame, self.task), (ui.Slot(None), ui.Slot(ui.SECRET), ui.Slot(None, 299)))

    def test_the_opened_poster_gives_its_name_and_the_accept_button(self):
        self.words = [('接取悬赏令', 1098, 714)]
        self.assertIsNone(ui.offer(self.frame, self.task))      # 海报还没展开，名字没读到
        self.words.append(('？？？', 600, 692))
        self.assertEqual(ui.offer(self.frame, self.task), (ui.SECRET, (1098, 714)))
        self.words[1:] = [('长刀专家', 560, 692), ('“红心”', 680, 692)]
        self.assertEqual(ui.offer(self.frame, self.task), ('长刀专家“红心”', (1098, 714)))
        self.words[0] = ('接取', 1098, 718)     # 前往告示板时弹出来的悬赏令，按钮只写两个字
        self.assertEqual(ui.offer(self.frame, self.task), ('长刀专家“红心”', (1098, 718)))
        self.words[0] = ('已接取', 1098, 718)
        self.assertIsNone(ui.offer(self.frame, self.task))
        del self.words[0]
        self.assertIsNone(ui.offer(self.frame, self.task))

    def test_two_readings_of_one_name_are_told_from_two_names(self):
        for name, other, same in (('劫匪头目“银刃”', '劫匪头目银刃', True), ('劫匪头目“银刃”', '劫匪头目“银刀”', True),
                                  (ui.SECRET, ui.SECRET, True), (ui.SECRET, '哈曼特', False),
                                  ('银刃', '银刀', False), ('哈曼特', '狼来了', False), ('安保队长“西格玛”', '安保部员“铁心多莉”', False)):
            with self.subTest(name=name, other=other):
                self.assertEqual((ui.same(name, other), ui.same(other, name)), (same, same))

    def test_all_names_seen_on_the_board_are_told_apart(self):
        names = ['堕落大哥', '神秘来宾', '放贷者哈曼特', '公司经理马克', '邪恶偷窥者', '非法债主“狼来了”', '安保部员“铁心多莉”', '劫匪头目“银刃”',
                 '自律机械“玩耍杰克”', '安保队长“西格玛”', '长刀专家“红心”', '扫除专家“终结者”', '吞噬者“强食”', '校园乱党“叛逆三人组”', ui.SECRET]
        misread = [('邪惡偷窥者', '邪恶偷窥者'), ('安保队张“西格玛”', '安保队长“西格玛”'), ('长刀专家“红心', '长刀专家“红心”')]   # 实际读错过的
        for seen, name in [*zip(names, names), *misread]:
            self.assertEqual([other for other in names if ui.same(seen, other)], [name])

    def test_tilted_names_are_levelled_before_reading(self):
        """框架会丢掉太斜的字：告示板第一格的名字往右上斜约 14 度，以前一直读不到。"""
        x0, y0, x1, y1 = ui.SLOT_AREAS[0]
        x, y, seen = (x0+x1)//2, (y0+y1)//2, []
        frame = np.zeros((1080, 1920, 3), np.uint8)
        cv2.line(frame, (x-100, y+25), (x+100, y-25), (255, 255, 255), 3)
        ui.read(frame, NS(ocr=lambda frame, **_: seen.append(frame)), ui.SLOT_AREAS[0], tilt=ui.TILTS[0])
        self.assertEqual(seen[0].shape, (y1-y0, x1-x0, 3))
        rows = np.nonzero(seen[0][..., 0] > 128)[0]
        self.assertGreater(len(rows), 300)
        self.assertLess(np.ptp(rows), 8)

    def test_prompt_and_clue_counter(self):
        self.words = [('对话', 1079, 562)]
        self.assertEqual(ui.prompt(self.frame, self.task, ui.TALK), (1079, 562))
        self.assertIsNone(ui.prompt(self.frame, self.task, ui.BOARD))
        self.assertIsNone(ui.clues(self.frame, self.task))
        self.words = [('点击收集线索', 1600, 165), ('1/3', 1780, 165)]
        self.assertEqual(ui.clues(self.frame, self.task), '1/3')
        self.words = [('点击收集线索3/3', 1600, 165)]     # 按钮要过一会儿才出现
        self.assertIsNone(ui.clues(self.frame, self.task))
        self.words = [('继续观察', 1417, 989), ('结束观察', 1726, 988)]
        self.assertEqual(ui.clues(self.frame, self.task), ui.FINISH)

    def test_clue_icons_are_found_on_any_clothes(self):
        def icon(frame, x, y, cloth):   # 白色眼眶，里面透出衣服，中间一颗横的菱形
            t = np.linspace(-1, 1, 65)
            for wide, high, color in ((31, 16, 250), (23, 14, cloth)):
                lid = [np.stack((x+t*wide, y+side*high*(1+np.cos(np.pi*t))/2), 1)[::side] for side in (-1, 1)]
                cv2.fillPoly(frame, [np.round(np.concatenate(lid)*16).astype(np.int32)], (color,)*3, cv2.LINE_AA, 4)
            cv2.fillPoly(frame, [np.array([(x-11, y), (x, y-4), (x+11, y), (x, y+4)])], (250,)*3, cv2.LINE_AA)
        for cloth in (15, 90, 170):
            with self.subTest(cloth):
                frame = np.random.default_rng(1).normal(cloth, 6, (1080, 1920, 3)).clip(0, 255).astype(np.uint8)
                cv2.circle(frame, (500, 300), 25, (250,)*3, 4, cv2.LINE_AA)     # 别的白色圆圈和字不算
                cv2.putText(frame, 'WANTED', (400, 700), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (250,)*3, 4, cv2.LINE_AA)
                self.assertEqual(ui.eyes(frame), [])
                places = [(740, 579), (1317, 1040), (1363, 570)]
                for place in places:
                    icon(frame, *place, cloth)
                found = ui.eyes(frame)
                self.assertEqual(len(found), 3, found)
                for (x, y), (ex, ey) in zip(found, places):
                    self.assertLessEqual(abs(x-ex) + abs(y-ey), 3)

    def test_challenge_objective_and_result(self):
        self.assertFalse(ui.challenge(self.frame, self.task))
        self.assertIsNone(ui.remaining(self.frame, self.task))
        self.words = [('宣战', 1830, 785), ('击败所有敌人：1/3', 190, 270)]
        self.assertTrue(ui.challenge(self.frame, self.task))
        self.assertEqual(ui.remaining(self.frame, self.task), 2)
        self.words = [('悬赏目标已达成', 960, 290), ('查看其他悬赏', 960, 985)]
        self.assertIsNone(ui.outcome(self.frame, self.task))  # 没有「挑战成功」不算
        self.words.append(('挑战成功', 960, 240))
        self.assertEqual(ui.outcome(self.frame, self.task), (ui.CAUGHT, (960, 985)))
        for name in (ui.FOUND, ui.SOLVED):
            self.words = [('挑战成功', 960, 240), (name, 960, 290), ('前往', 960, 985)]
            self.assertEqual(ui.outcome(self.frame, self.task), (name, (960, 985)))
        self.words = [('战斗失败', 958, 242), ('提示', 959, 310), ('复苏', 960, 989)]
        self.assertEqual(ui.outcome(self.frame, self.task), (ui.BEATEN, (960, 989)))

    def test_leads_are_the_circles_around_the_target_with_finished_ones_last(self):
        frame = np.full((1080, 1920, 3), 60, np.uint8)
        for point in ((770, 789), (1168, 786), (966, 640)):  # 最后一个离中间太近，是大头像的花边
            cv2.circle(frame, point, 80, (235, 235, 235), 5, cv2.LINE_AA)
        near = lambda area, point: area[0] < point[0] < area[2] and area[1] < point[1] < area[3]
        with patch.object(ui, 'read', lambda _frame, _task, area: [('Completed', (0, 0))] if near(area, (770, 789)) else []):
            found = ui.leads(frame, None)
        self.assertEqual([complete for _, complete in found], [False, True])
        for (x, y), (ex, ey) in zip((point for point, _ in found), ((1168, 786), (770, 789))):
            self.assertLess(abs(x-ex) + abs(y-ey), 8)


def case(name, *leads, secret=False):
    """接在手上的悬赏。leads 是没做的前置：fight 打、watch 问完话还要找线索、talk 问完话就行。
    做完一个前置就能追踪悬赏目标；secret 的目标起初是问号，前置都做完再点一下才揭晓，并换一批前置。"""
    return NS(name=name, leads=[NS(kind=kind, complete=False) for kind in leads], secret=secret)


class Game:
    """状态机代替游戏。lost 里的点击第一次会被吞掉，和切页时一样。"""

    def __init__(self, board=(), held=None, *, anchored=True, lost=(), walks=()):
        self.page, self.now, self.near = 'world', 0., None
        self.board, self.held = [NS(name=name, wait=None) for name in board], held
        self.anchored, self.lost, self.walks = anchored, set(lost), list(walks)
        self.panel, self.map, self.steps, self.log, self.fights = None, None, 0, [], 0
        self.rounds, self.dealt, self.lag = 1, 0., .05
        self.lines, self.view = [], 0
        self.clues = [1, 3, 3]      # 三条线索各在镜头往下移几次后才看得到
        self.left = []
        self.fierce = False         # 目标会自己扑上来，走近就开打
        self.beaten = False         # 打不过
        self.away = lambda: False   # 窗口这一刻是不是不在前台
        self.covered = {}           # 哪个点击的位置被挡住，还要挡几次
        self.swapped = []           # 点开海报时，那一格已经换成了谁
        self.poster = lambda name: name     # 点开的海报上把名字读成了什么
        self.eyed = self.gap = 0.   # 上次看 F10 的时刻，两次之间最长隔了几秒
        self.closer = False         # 人比最近的思维图钉离目标还近
        self.below = 'board'        # 关掉悬赏令后露出告示板还是地图
        self.rated = 0              # 站着核对过几次转角，走一段路用掉

    # ---- 画面 ----
    def f10(self):
        self.gap, self.eyed = max(self.gap, self.now-self.eyed), self.now

    def check(self):
        self.f10()
        if self.away():
            raise WindowTemporarilyBlocked('所选窗口不在前台，已停止输入。')

    def place(self):
        return {'world': HOME, 'menu': MENU, 'case': ui.CASE, 'panel': ui.CASE, 'board': ui.BOARD}.get(self.page)

    def spots(self):
        """前置目标的位置和做完了没有，没做完的在前。"""
        return sorted((((600 + 180*i, 789), lead.complete) for i, lead in enumerate(self.held.leads)), key=lambda lead: lead[1])

    def kind(self, lead):
        return 'fight' if lead == 'big' else self.held.leads[lead].kind

    def look(self):
        if self.page != 'panel':
            return None
        if self.panel == 'big':
            ready = not self.held.leads or any(lead.complete for lead in self.held.leads)
            return ui.Panel(self.held.name, ready, True)
        return ui.Panel(f'前置{self.panel}', True, self.kind(self.panel) == 'fight')

    def at(self, *kinds):
        return self.page == 'world' and self.near not in (None, 'board') and self.kind(self.near) in kinds

    def line(self, kind):
        return self.page == 'talk' and self.lines[0] == kind

    def slots(self):
        for slot in self.board:
            if slot.name is None and slot.wait is not None and self.now >= slot.wait:
                slot.name, slot.wait = '补上的新悬赏', None
        if self.now < self.dealt:  # 海报还没翻完
            return tuple(ui.Slot(None, None) for _ in self.board)
        return tuple(ui.Slot(slot.name, None if slot.wait is None else round(slot.wait - self.now)) for slot in self.board)

    # ---- 输入 ----
    def click(self, name, point, guard):
        guard()
        if self.covered.get(name):
            self.covered[name] -= 1
            raise WindowTemporarilyBlocked('点击位置被遮挡，未点击。')
        self.log.append(name)
        if name in self.lost:
            self.lost.discard(name)
            return
        getattr(self, 'on_' + name.removeprefix('bounty_'))(point)

    def on_next(self, _): self.page = 'second'
    def on_case(self, _): self.page = 'case'
    def on_back(self, _):  # 没开说明时，同一处是整页的关闭键
        self.page = 'case' if self.page == 'panel' else self.below
        self.map = 'board' if self.page == 'map' else self.map


    def on_portrait(self, point):
        if self.page == 'panel':  # 说明开着时点头像只会把它关掉
            self.page = 'case'
        elif point == ui.BIG and self.held.secret:
            if all(lead.complete for lead in self.held.leads):
                self.held = case(self.held.name, 'fight', 'fight')
        else:
            self.page, self.panel = 'panel', 'big' if point == ui.BIG else (point[0]-600)//180

    def on_board(self, _): self.page, self.map = 'map', 'board'
    def on_track(self, _): self.page, self.map = 'map', self.panel
    def on_travel(self, _): self.page, self.near, self.steps = 'world', self.map, 0
    def on_goto(self, _): self.page = 'asked'
    def on_confirm(self, _):
        if self.page == 'talk':
            self.speak('confirm')
        elif self.page == 'asked' and self.closer:      # 人比思维图钉离得近，再问一次
            self.page = 'closer'
        else:
            self.page, self.near, self.steps = 'world', self.map, 0

    def on_poster(self, point):
        self.page, self.panel = 'poster', ui.POSTERS.index(point)
        if self.swapped:
            self.board[self.panel].name = self.swapped.pop(0)

    def on_accept(self, _):
        slot = self.board[self.panel]
        self.held = case('玩耍杰克', 'watch', secret=True) if slot.name == ui.SECRET else case(slot.name, 'fight')
        slot.name, slot.wait, self.page = None, self.now + 300, 'board'

    def on_challenge(self, _): self.page = 'fight'

    def on_settled(self, _):
        self.page = 'case'
        if self.near == 'big':
            self.held = None
        else:
            self.held.leads[self.near].complete = True

    def on_revive(self, _): self.page = 'world'
    def on_skip(self, _): self.speak('skip')
    def on_finish(self, _): self.page = 'result'

    def on_clue(self, point):
        self.left.remove(self.clues.index(self.view) if self.clues.index(self.view) in self.left else point[0])

    def speak(self, how):
        """剧情往下走一句；说完后按前置的种类接着观察或结算。"""
        assert self.lines.pop(0) == how, how
        if not self.lines:
            self.page = 'watch' if self.kind(self.near) == 'watch' else 'result'
            self.left, self.view = list(range(len(self.clues))), 0

    def keys(self, keys, seconds, guard, release_when=None):
        guard()
        self.log.append(keys[0])
        if self.page == 'watch':
            self.view = max(0, min(6, self.view + {'s': 1, 'w': -1}[keys[0]]))
        elif self.page == 'talk':
            self.speak('option')
        elif keys == ('w',):
            self.steps += 1
        elif keys == ('f',) and self.near == 'board':
            self.page, self.dealt = 'board', self.now + 1.5
        elif keys == ('f',):
            self.page, self.lines = 'talk', ['option', 'skip', 'confirm']

    def esc(self, guard):
        guard()
        self.log.append('esc')
        self.page = {'world': 'menu', 'panel': 'case', 'case': 'second'}.get(self.page, 'world')

    # ---- 走路和战斗 ----
    def rate(self, native, picture, guard, wait):
        guard()
        if self.covered.get('rate'):
            self.covered['rate'] -= 1
            raise WindowTemporarilyBlocked('所选窗口不在前台，已停止输入。')
        assert picture() is self
        self.rated += 1

    def walk(self, native, see, guard, *, arrived, jump):
        guard()
        assert self.rated == 1, '每次走之前核对一次转角'
        self.rated = 0
        assert not arrived(NS(metres=30, picture=self))
        if self.fierce and self.kind(self.near) == 'fight' and not self.walks:
            self.page = 'fight'
            assert arrived(NS(metres=None, picture=self))   # 开打后星标没了，读不到距离
        else:
            assert arrived(NS(metres=3, picture=self))
        return self.walks.pop(0) if self.walks else NS(action=ARRIVED, reason='')

    def combat(self, task, native, lease, journal, **options):
        assert options == {'untimed': True, 'lost_after': bounty.FIGHT_LOST}, options
        self.fights += 1
        if self.fights >= self.rounds:
            self.page = 'result'

    def readers(self):
        on = lambda *pages: self.page in pages
        return {
            'title': lambda f, t: place if (place := self.place()) in (ui.CASE, ui.BOARD) else None,
            'menu_entry': lambda f, t: (448, 470) if on('second') else None,
            'vacant': lambda f, t: (961, 569) if on('case') and self.held is None else None,
            'target': lambda f, t: self.held.name if on('case', 'panel') and self.held and not self.held.secret else None,
            'leads': lambda f, t: self.spots() if on('case') and self.held else [],
            'panel': lambda f, t: self.look(),
            'button': lambda f, t, name: (1621, 988) if (
                name == ui.TRACK and on('panel') or name == (ui.TRAVEL if self.anchored else ui.GOTO) and on('map')
                or name == ui.FINISH and on('watch') and not self.left) else None,
            'confirm': lambda f, t: (1131, 640) if on('asked') else None,
            'nearer': lambda f, t: ((788, 642), (1130, 645)) if on('closer') else None,
            'slots': lambda f, t: self.slots() if on('board') else (),
            'accept': lambda f, t: (1097, 714) if on('poster') else None,
            'offer': lambda f, t: (self.poster(self.board[self.panel].name), (1097, 714)) if on('poster') else None,
            'prompt': lambda f, t, name: (1088, 563) if (
                on('world') and self.near == 'board' and self.steps >= 2 if name == ui.BOARD else self.at('talk', 'watch')) else None,
            'board_label': lambda f, t: None,
            'challenge': lambda f, t: self.at('fight'),
            'remaining': lambda f, t: 1 if on('fight') else None,
            'outcome': lambda f, t: ((ui.BEATEN if self.beaten else ui.CAUGHT if self.near == 'big' else
                                      ui.FOUND if self.kind(self.near) == 'fight' else ui.SOLVED), (960, 985)) if on('result') else None,
            'clues': lambda f, t: (f'{len(self.clues)-len(self.left)}/{len(self.clues)}' if self.left else ui.FINISH) if on('watch') else None,
            'eyes': lambda f: [(i, 500) for i in self.left if self.clues[i] == self.view] if on('watch') else [],
        }

    def talking(self):
        """剧情里的三种按钮。"""
        return {'skip_button': lambda f: (.9, (1842, 77)) if self.page == 'talk' else (.3, None),
                'option_key': lambda f: (.9 if self.line('option') else .3, None),
                'summary_skip': lambda f, t: (1254, 845) if self.line('confirm') else None}


@unittest.skipIf(bounty is None, '需要 NumPy 与 OpenCV')
class FlowTests(unittest.TestCase):
    def play(self, game, start=lambda run: run.run(), **config):
        def sleep(seconds):
            game.now += seconds
        self.info = {}
        task = NS(config=config, sleep=sleep, info_set=self.info.__setitem__, check_exit_policy=lambda: None,
                  executor=NS(feature_set=None))
        native = NS(click_client=game.click, activity_keys=game.keys, send_reward_esc=game.esc,
                    hotel_turn_step=lambda step, guard: None, _check_binding=game.f10)

        def frame(run):
            run.guard()
            game.now += game.lag
            return game
        task.main_page = lambda *_: game.place() if game.page in ('world', 'menu') else None
        task.in_world = lambda *_: game.page == 'world'
        stubs = [(bounty, dict(monotonic=lambda: game.now, walk_to=game.walk, Eyes=Mock(), run_combat=game.combat)),
                 (bounty.BountyRun, dict(frame=frame, guard=lambda run: game.check())), (ui, game.readers()), (bounty.story, game.talking()),
                 (turn_rate, dict(TURN=turn_rate.TurnRate(), ready=game.rate))]
        with ExitStack() as patches:
            for owner, names in stubs:
                for name, stub in names.items():
                    patches.enter_context(patch.object(owner, name, stub))
            return start(bounty.BountyRun(task, native, NS(), NS(), bounty.settings(config)))

    def test_board_is_faced_by_the_rate_checked_on_the_spot(self):
        """要对准告示板时先站着核对一次转角，再照核对出来的比例转；窗口这时失焦就等它恢复再核对。"""
        game, steps = Game(), []
        game.near, game.covered, check = 'board', {'rate': 1}, game.rate

        def rate(*args):
            check(*args)
            turn_rate.TURN.learn(1000, 26)

        def open_board(run):
            run.native.hotel_turn_step = lambda step, guard: steps.append(step)
            label = lambda *_: (960+bounty.FOCAL*tan(radians(20)), 500) if len(steps) < 2 else None
            with patch.object(ui, 'board_label', label):
                run.open_board()

        game.rate = rate
        self.play(game, open_board)
        self.assertEqual((steps, game.rated, game.page), ([round(20*.9/(2*.026))]*2, 1, 'board'))

    def test_a_blocked_window_while_checking_the_turn_only_waits(self):
        game = Game(held=case('狼来了', 'fight'))
        game.covered = {'rate': 3}
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))

    def test_turns_are_only_measured_in_the_world(self):
        for page in ('world', 'menu', 'case'):
            with self.subTest(page):
                game = Game()
                game.page = page
                self.assertIs(self.play(game, lambda run: run.picture()), game if page == 'world' else None)

    def test_takes_every_bounty_on_the_board_then_ends(self):
        game = Game(['哈曼特', '银刃'])
        self.assertEqual(self.play(game, **{bounty.WAIT: False}), '万事公契栏上没有可接的悬赏了，本次完成 2 个悬赏')
        self.assertEqual(game.fights, 4)  # 每个悬赏先打一个前置，再打目标
        self.assertEqual(self.info[bounty.DONE], '2 个：哈曼特、银刃')
        self.assertEqual(game.page, 'world')

    def test_board_opens_without_travel(self):
        game = Game(['哈曼特', '银刃'])
        game.page = 'case'
        game.on_board = lambda _: setattr(game, 'page', 'board')
        self.assertEqual(self.play(game, bounty.BountyRun.take), '哈曼特')
        self.assertEqual(game.log, ['bounty_board', 'bounty_poster', 'bounty_accept', 'bounty_case'])

    def test_go_to_board_opens_a_skipped_poster(self):
        game = Game(['哈曼特', '银刃'])
        game.page = 'case'
        game.on_board = lambda _: game.on_poster(ui.POSTERS[1])
        self.assertEqual(self.play(game, bounty.BountyRun.take, **{bounty.SKIP: '银刃'}), '哈曼特')
        self.assertEqual(game.log, ['bounty_board', 'bounty_back', 'bounty_poster', 'bounty_accept', 'bounty_case'])
        self.assertEqual(game.board[1].name, '银刃')

    def test_a_poster_over_the_map_is_closed_and_the_trip_goes_on(self):
        for start in ('case', 'poster'):
            with self.subTest(start=start):
                game = Game(['哈曼特', '银刃'])
                game.below = 'map'
                game.on_board = lambda _: game.on_poster(ui.POSTERS[1])
                if start == 'case':
                    game.page = 'case'
                    self.assertEqual(self.play(game, bounty.BountyRun.take), '哈曼特')
                    self.assertEqual(game.log[:3], ['bounty_board', 'bounty_back', 'bounty_travel'])
                else:
                    game.on_poster(ui.POSTERS[1])
                    self.play(game, bounty.BountyRun.leave)
                    self.assertEqual((game.log, game.page), (['bounty_back', 'bounty_travel'], 'world'))

    def test_starts_on_a_poster_and_picks_again(self):
        game = Game(['哈曼特', '银刃'])
        game.on_poster(ui.POSTERS[1])
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual(game.log[:2], ['bounty_back', 'bounty_case'])
        self.assertEqual(self.info[bounty.DONE], '1 个：哈曼特')
        self.assertEqual(game.page, 'world')

    def test_starts_on_a_poster_with_nothing_to_take(self):
        game = Game(['哈曼特'])
        game.on_poster(ui.POSTERS[0])
        self.assertIn('完成 0 个悬赏', self.play(game, **{bounty.SKIP: '哈曼特'}))
        self.assertNotIn('bounty_accept', game.log)
        self.assertEqual(game.page, 'world')

    def test_leaves_a_poster_with_only_the_accept_button_visible(self):
        game = Game(['哈曼特'])
        game.on_poster(ui.POSTERS[0])
        readers = game.readers()
        game.readers = lambda: dict(readers, offer=lambda f, t: None)
        self.play(game, bounty.BountyRun.leave)
        self.assertEqual(game.log, ['bounty_back', 'esc'])
        self.assertEqual(game.page, 'world')

    def test_goes_back_to_the_world_before_the_settings_check(self):
        for page in ('panel', 'case', 'board', 'second'):
            with self.subTest(page):
                game = Game(held=case('狼来了', 'fight'))
                game.page, game.panel = page, 'big'
                self.play(game, bounty.BountyRun.leave)
                self.assertEqual(game.page, 'world')
                self.assertEqual(set(game.log), {'esc'})
        for page in ('world', 'menu'):
            with self.subTest(page):
                game = Game()
                game.page = page
                self.play(game, bounty.BountyRun.leave)
                self.assertEqual(game.log, [])

    def test_goes_on_with_the_bounty_already_held(self):
        game = Game(held=case('狼来了'))
        self.assertEqual(self.play(game, **{bounty.LIMIT: 1}), '已做到设定的个数，本次完成 1 个悬赏')
        self.assertNotIn('bounty_accept', game.log)
        self.assertEqual(game.fights, 1)

    def test_without_an_anchor_nearby_it_goes_to_the_nearest_one(self):
        game = Game(held=case('狼来了', 'fight'), anchored=False)
        self.play(game, **{bounty.LIMIT: 1})
        self.assertEqual(game.log.count('bounty_goto'), 2)
        self.assertEqual(game.log.count('bounty_confirm'), 2)
        self.assertNotIn('bounty_travel', game.log)

    def test_being_nearer_than_the_anchor_is_confirmed_once_more(self):
        game = Game(held=case('狼来了', 'fight'), anchored=False)
        game.closer = True
        self.play(game, **{bounty.LIMIT: 1})
        self.assertEqual((game.log.count('bounty_goto'), game.log.count('bounty_confirm')), (2, 4))

    def test_swallowed_clicks_are_repeated(self):
        names = ('next', 'case', 'portrait', 'back', 'track', 'travel', 'challenge', 'settled', 'board', 'poster', 'accept')
        game = Game(['哈曼特'], lost={'bounty_' + name for name in names})
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual(game.lost, set())

    def test_slow_reading_changes_nothing(self):
        game = Game(['哈曼特'], lost={'bounty_portrait', 'bounty_accept'})
        game.lag = .7
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual(game.log.count('bounty_back'), 1)  # 悬赏目标还没解锁，看完它的说明关掉一次

    def test_waits_for_a_new_one_only_when_asked(self):
        game = Game(['哈曼特'])
        self.assertIn('完成 2 个悬赏', self.play(game, **{bounty.LIMIT: 2}))
        self.assertGreater(game.now, 250)
        self.assertEqual(self.info[bounty.DONE], '2 个：哈曼特、补上的新悬赏')

    def test_skipped_names_are_left_on_the_board(self):
        game = Game(['哈曼特', '劫匪头目“银刃”'])
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.WAIT: False, bounty.SKIP: '哈曼特'}))
        self.assertEqual([slot.name for slot in game.board], ['哈曼特', None])

    def test_a_poster_that_changed_after_choosing_is_not_taken_blindly(self):
        game = Game(['哈曼特', '银刃'])
        game.swapped = ['劫匪头目']     # 点开第一张时，它已经换成跳过名单里的人
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.WAIT: False, bounty.SKIP: '劫匪'}))
        self.assertEqual([slot.name for slot in game.board], ['劫匪头目', None])
        self.assertEqual(self.info[bounty.DONE], '1 个：银刃')
        game = Game(['哈曼特'])
        game.swapped = ['狼来了']       # 换成了别的也能做的：退回去看清楚再接
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual((game.log.count('bounty_poster'), game.log.count('bounty_accept')), (2, 1))
        self.assertEqual(self.info[bounty.DONE], '1 个：狼来了')

    def test_names_that_never_match_stop_without_accepting(self):
        game = Game(['哈曼特'])
        game.swapped = ['狼来了', '银刃', '玩耍杰克']
        with self.assertRaisesRegex(RuntimeError, '点开的悬赏令和告示板上的名字对不上，已重挑 3 次，没有接') as caught:
            self.play(game)
        self.assertEqual(known_cause(str(caught.exception)).kind, Kind.UNRECOGNIZED)
        self.assertNotIn('bounty_accept', game.log)

    def test_short_loss_of_focus_anywhere_changes_nothing(self):
        """窗口每隔 7 秒失焦 2.5 秒，落在哪一步都能接着做，不会多接也不会多打。"""
        for phase in range(7):
            with self.subTest(phase=phase):
                game = Game([ui.SECRET, '银刃'])
                game.away = lambda: (game.now + phase) % 7 < 2.5
                self.assertIn('完成 2 个悬赏', self.play(game, **{bounty.WAIT: False}))
                self.assertEqual((game.log.count('bounty_accept'), game.fights, game.page), (2, 4, 'world'))

    def test_a_window_that_does_not_come_back_stops_the_run(self):
        for since in (0, 3, 6, 10, 20, 30):
            with self.subTest(since=since):
                game = Game(['哈曼特'])
                game.away = lambda: game.now >= since
                with self.assertRaisesRegex(RetryExhausted, '已复核 3 次：所选窗口不在前台') as caught:
                    self.play(game)
                self.assertEqual(known_cause(str(caught.exception)).kind, Kind.FOCUS)
                self.assertLess(game.now, since + 11)       # 一次输入加一次读画面，各等 3 次以内

    def test_a_window_that_keeps_flickering_stops_the_run(self):
        """每次刚恢复又失焦：走路、等画面和重复点击都只来有限几次，不会一直重来。"""
        game = Game(held=case('狼来了'))
        game.walk = Mock(side_effect=[WindowTemporarilyBlocked('所选窗口不在前台，已停止输入。')]*9)
        with self.assertRaisesRegex(RetryExhausted, '已复核 3 次'):
            self.play(game)
        self.assertEqual(game.walk.call_count, 4)
        game, flicker = Game(), iter([False, True]*9)
        game.page, game.away = 'login', lambda: next(flicker)
        with self.assertRaisesRegex(RetryExhausted, '已复核 3 次'):
            self.play(game)
        game, tries = Game(['哈曼特']), []

        def useless(name, point, guard, click=game.click):
            if name != 'bounty_poster':
                return click(name, point, guard)
            tries.append(name)
            self.assertLess(len(tries), 60)
            if len(tries) % 2:      # 一次被挡住，一次点了没反应
                raise WindowTemporarilyBlocked('点击位置被遮挡，未点击。')
        game.click = useless
        with self.assertRaisesRegex(RuntimeError, '没有打开「哈曼特」的悬赏令'):
            self.play(game)

    def test_f10_is_looked_at_every_second_even_while_waiting(self):
        """等窗口恢复和等告示板补新的时候，按住 F10 一样在一秒内停下。"""
        game = Game(['哈曼特'])
        game.away = lambda: game.now % 20 < 5
        self.assertIn('完成 2 个悬赏', self.play(game, **{bounty.LIMIT: 2}))
        self.assertLess(game.gap, 1)

    def test_accept_is_not_repeated_on_another_poster(self):
        """「接取悬赏令」被挡住没点出去，等的时候开着的换成了另一张：按钮还在同一处，也不接着点，退回去重新挑。"""
        game = Game(['哈曼特', '银刃'])
        game.covered, click = {'bounty_accept': 1}, game.click

        def changed(name, point, guard):
            try:
                click(name, point, guard)
            except WindowTemporarilyBlocked:
                game.panel = 1
                raise
        game.click = changed
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual(self.info[bounty.DONE], '1 个：哈曼特')
        self.assertEqual((game.log.count('bounty_poster'), game.log.count('bounty_accept')), (2, 1))

    def test_a_skipped_name_misread_at_first_is_not_taken_after_the_wait(self):
        """名单写「邪恶」，板上和点开时都读成「邪惡偷窥者」，接取被挡住，等完才读对：不接，去接下一个。"""
        for names, end in ((['邪惡偷窥者', '哈曼特'], '1 个：哈曼特'), (['邪惡偷窥者'], None)):
            with self.subTest(names=names):
                game = Game(names)
                game.covered = {'bounty_accept': 1}
                game.poster = lambda name: name if game.covered['bounty_accept'] else name.replace('惡', '恶')
                self.assertIn('没有可接的悬赏了', self.play(game, **{bounty.WAIT: False, bounty.SKIP: '邪恶'}))
                self.assertEqual(self.info.get(bounty.DONE), end)
                self.assertEqual(game.board[0].name, '邪惡偷窥者')
                self.assertEqual(game.log.count('bounty_accept'), len(names)-1)

    def test_accept_is_never_sent_after_a_skipped_name_was_read_right(self):
        """接取被挡住以后，不管哪一刻才读对，读对了就不会再点；一直读错才会接下。"""
        ends = set()
        for step in range(100):
            game, blocked, clear = Game(['邪惡偷窥者']), [], []

            def poster(name):
                if not blocked or game.now < blocked[0] + step*.05:
                    return name
                clear.append(game.now)
                return '邪恶偷窥者'

            def click(name, point, guard, click=game.click):
                if name == 'bounty_accept' and not blocked:
                    blocked.append(game.now)
                    raise WindowTemporarilyBlocked('点击位置被遮挡，未点击。')
                self.assertFalse(name == 'bounty_accept' and clear, step)
                click(name, point, guard)
            game.poster, game.click = poster, click
            self.play(game, **{bounty.WAIT: False, bounty.SKIP: '邪恶'})
            ends.add(self.info.get(bounty.DONE))
        self.assertEqual(ends, {None, '1 个：邪惡偷窥者'})

    def test_one_clear_reading_of_a_skipped_name_is_enough(self):
        """只读对过一次，或者名单里写的是全名：之后一直读错一个字也不接。"""
        first = iter(['邪恶偷窥者'])
        for skip, poster in (('邪恶', lambda name: next(first, name)), ('邪恶偷窥者', lambda name: name)):
            with self.subTest(skip=skip):
                game = Game(['邪惡偷窥者'])
                game.poster = poster
                self.assertIn('完成 0 个悬赏', self.play(game, **{bounty.WAIT: False, bounty.SKIP: skip}))
                self.assertNotIn('bounty_accept', game.log)

    def test_a_wanted_name_misread_at_first_is_still_taken_after_the_wait(self):
        for times in (1, 3, 99):
            with self.subTest(times=times):
                game = Game(['安保队张“西格玛”'])
                game.covered = {'bounty_accept': times}
                game.poster = lambda name: name if game.covered['bounty_accept'] == times else '安保队长“西格玛”'
                config = {bounty.LIMIT: 1, bounty.SKIP: '邪恶'}
                if times > 3:       # 一直挡着：还是等 3 次就停
                    with self.assertRaisesRegex(RetryExhausted, '已复核 3 次：点击位置被遮挡'):
                        self.play(game, **config)
                    self.assertNotIn('bounty_accept', game.log)
                else:
                    self.assertIn('完成 1 个悬赏', self.play(game, **config))
                    self.assertEqual((game.log.count('bounty_poster'), game.log.count('bounty_accept')), (1, 1))

    def test_a_covered_button_is_clicked_after_it_is_free_or_named_as_the_reason(self):
        for name in ('bounty_poster', 'bounty_accept', 'bounty_travel', 'bounty_settled'):
            with self.subTest(name):
                game = Game(['哈曼特'])
                game.covered = {name: 3}
                self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
                self.assertEqual(game.log.count('bounty_accept'), 1)
                game = Game(['哈曼特'])
                game.covered = {name: 99}
                with self.assertRaisesRegex(RetryExhausted, '已复核 3 次：点击位置被遮挡'):
                    self.play(game)
                self.assertNotIn(name, game.log)

    def test_fight_leads_come_before_talk_leads(self):
        game = Game(held=case('狼来了', 'watch', 'fight', 'talk'))
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual((game.fights, game.log.count('f')), (2, 0))

    def test_talk_leads_are_questioned(self):
        game = Game(held=case('狼来了', 'talk'))
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual((game.fights, game.log.count('f')), (1, 2))  # 开口一次，选项一次

    def test_an_unnamed_target_is_revealed_by_finding_clues(self):
        """告示板上写着三个问号的悬赏：问话、找齐三条线索、揭晓名字，再打前置和目标。"""
        for lost in ((), {'bounty_clue', 'bounty_skip', 'bounty_confirm', 'bounty_finish', 'bounty_settled', 'bounty_portrait'}):
            with self.subTest(lost):
                game = Game([ui.SECRET], lost=lost)
                self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
                self.assertEqual(self.info[bounty.DONE], '1 个：玩耍杰克')
                self.assertEqual((game.fights, game.log.count('bounty_clue')), (2, 4 if lost else 3))
                self.assertFalse(game.lost)

    def test_clues_that_stay_out_of_sight_stop_the_run(self):
        game = Game(held=case('狼来了', 'watch'))
        game.clues = [1, 3, 99]
        with self.assertRaisesRegex(RuntimeError, r'「前置0」身上的线索没找齐（2/3），请手动找完再启动') as caught:
            self.play(game)
        self.assertEqual(known_cause(str(caught.exception)).kind, Kind.PARTIAL)
        self.assertNotIn('bounty_finish', game.log)

    def test_a_talk_that_never_ends_stops_the_run(self):
        game = Game(held=case('狼来了', 'talk'))
        game.speak = lambda how: None
        with self.assertRaisesRegex(RuntimeError, '对话一直没有结束') as caught:
            self.play(game)
        self.assertEqual(known_cause(str(caught.exception)).kind, Kind.PARTIAL)
        self.assertLess(game.now, 200)

    def test_walks_again_once_and_then_stops_with_the_reason(self):
        lost = NS(action='lost', reason='看不到目标标记超过 4 秒，已松键停下')
        self.assertIn('完成 1 个悬赏', self.play(Game(held=case('狼来了'), walks=[lost]), **{bounty.LIMIT: 1}))
        game = Game(held=case('狼来了'), walks=[lost, lost])
        with self.assertRaisesRegex(RuntimeError, '没走到「狼来了」跟前：看不到目标标记超过 4 秒'):
            self.play(game)
        self.assertNotIn('bounty_challenge', game.log)

    def test_a_target_that_attacks_first_is_fought_without_a_challenge(self):
        game = Game(held=case('赤背蛛', 'talk'))
        game.fierce = True
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual(game.fights, 1)
        self.assertNotIn('bounty_challenge', game.log)

    def test_a_lost_fight_goes_back_to_the_world_and_says_so(self):
        game = Game(held=case('赤背蛛'), lost={'bounty_revive'})
        game.beaten = True
        with self.assertRaisesRegex(RuntimeError, '没打过「赤背蛛」，已复苏回到大世界，悬赏还留着') as caught:
            self.play(game)
        self.assertEqual(known_cause(str(caught.exception)).kind, Kind.PARTIAL)
        self.assertEqual((game.page, game.fights, game.held.name), ('world', 1, '赤背蛛'))

    def test_a_fight_that_is_not_over_goes_on(self):
        game = Game(held=case('狼来了'))
        game.rounds = 3
        self.assertIn('完成 1 个悬赏', self.play(game, **{bounty.LIMIT: 1}))
        self.assertEqual(game.fights, 3)

    def test_an_unknown_screen_gets_no_input(self):
        game = Game()
        game.page = 'login'
        with self.assertRaisesRegex(RuntimeError, '没有认出大世界'):
            self.play(game)
        self.assertEqual(game.log, [])


@unittest.skipIf(bounty is None, '需要 NumPy 与 OpenCV')
class SettingsAndResultTests(unittest.TestCase):
    def test_settings_are_tidied(self):
        self.assertEqual(bounty.settings({}), bounty.Plan(0, True, ()))
        self.assertEqual(bounty.settings({bounty.LIMIT: -3, bounty.WAIT: False, bounty.SKIP: '哈曼特，银刃、 狼来了;'}),
                         bounty.Plan(0, False, ('哈曼特', '银刃', '狼来了')))

    def test_result_says_which_ones_are_done(self):
        run = NS(fresh=lambda: [], start=(), blocked_at_start=lambda name: False, stop=None)
        found = stop_outcome.bounty_result('自动悬赏', '已做到设定的个数，本次完成 1 个悬赏', {bounty.DONE: '1 个：狼来了'}, run)
        self.assertEqual((found.kind, found.retries), (Kind.VERIFIED, '完成 1 个：狼来了'))
        found = stop_outcome.bounty_result('自动悬赏', '万事公契栏上没有可接的悬赏了，本次完成 0 个悬赏', {}, run)
        self.assertEqual(found.kind, Kind.FINISHED)


if __name__ == '__main__':
    unittest.main()
