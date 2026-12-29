"""地产协助：用一个小状态机代替游戏走完整流程，再单独核对几条读画面的规则。不启动游戏，不发真实输入。"""
from contextlib import ExitStack
from dataclasses import replace
from functools import cache
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

try:
    import numpy as np
    from src.daily_flow.actions import ActionGateway
    from src.daily_flow.contracts import ModuleResult, ModuleStatus
    from src.daily_flow.failure import note_cause
    from src.daily_flow.frame_gate import FrameGate, read_frame
    from src.daily_flow.journal import ARCHIVE_DIR_NAME, ActionJournal, _ACTION_CHECK
    from src.daily_flow import estate_runner
    from src.daily_flow.modules import estate, estate_assist as assist, estate_assist_ui as ui, gift_ui
    from src.daily_flow.orchestrator import DailyOrchestrator
    from src.daily_flow.report import DailyReport
    from src.daily_flow.window_retry import INTERRUPTIONS, blocked, hard_stop
    from src.estate import CITY, ESTATE, HOME, MENU, UNKNOWN, View
    from src.estate_run import ESC, INCOME, INCOME_STATE, REJECT
    from tests.test_daily_flow_estate import load_task
except ModuleNotFoundError as error:
    if error.name not in ('numpy', 'cv2'):
        raise
    assist = None

ESTATES = '滨河公园', '仲夏夜宴会厅', '第三处', '第四处'
PLAIN = '该角色没有额外收益'
STEP = 197.5
NONE, NO_PLACE = '协助领取：没有可领的', '协助派遣：没有空着的协助位'


@cache
def picture(seed):
    """一张谁都不像的小图，代替头像和奖励。"""
    return np.random.default_rng(seed).integers(0, 255, (76, 76, 3), np.uint8)


def stamp(frame, point, seed):
    x, y = point
    frame[y-38:y+38, x-38:x+38] = picture(seed)


class Game:
    """状态机代替游戏：按现在的画面给出文字和图，按坐标判断点到了什么。点错地方直接报错。"""

    def __init__(self, *buttons, total=2, cards=(PLAIN,)*9, idle=range(9), icon='overview', start='overview', opens=True,
                 tab='assist', lost=(), income='可领', price=None, opened=None, swap=None, moved=None, done=(),
                 again='estate', one_key='一键协助'):
        self.page, self.now = 'world', 0.
        self.blank = np.full((1080, 1920, 3), 46, np.uint8)
        # 已经在外面的人编号从 50 起，和选人页上的不重复
        self.rows = [NS(name=name, button=button, timed=button == '召回', team=[50+2*i, 51+2*i] if button == '召回' else [])
                     for i, (name, button) in enumerate(zip(ESTATES, buttons))]
        self.total, self.cards, self.idle = total, cards, set(idle)     # idle 是能选上的角色
        self.icon, self.start, self.opens, self.tab = icon, start, opens, tab
        self.lost = set(lost)                   # 第一次会被吞掉的点击
        self.income, self.price = income, price     # 普通收益的状态；选人页或协助报告上多出来的字
        self.opened = opened                    # 点开后其实是哪一行的选人页
        self.swap, self.moved = swap, moved     # 开始计时后换成了别人；人是从哪一行调来的，那一行空了
        self.done, self.back, self.shown = done, (), 0.     # 哪几行完成了等着领；协助报告上的几行，什么时候弹出来的
        self.again, self.one_key = again, one_key   # 点「一键协助」以后到哪一页；那个按钮上的字
        self.trouble = None                     # (什么时候, 异常)，只出一次
        self.shoot = None                       # 要试真的取帧时，从这里取画面
        self.late, self.tries = None, []        # (哪个点击, 第几次, 点击途中的哪一刻, 变化)；开始过的点击，没按下去的也算
        self.row, self.team = None, []
        self.clicks, self.escapes, self.sent = [], 0, []

    # ---- 画面 ----
    def words(self):
        busy = sum(row.button == '召回' for row in self.rows)
        if self.page == 'estate':
            return [('地图上的字', 1400, 400)] + (     # 有完成的时，图标下面只有一个数字
                [(str(len(self.done)), 1838, 206), ('协助完成，可领取奖', 1682, 156), ('励', 1599, 182)] if self.done else
                [(f'{busy}/{self.total}', 1826, 207)])
        if self.page == 'report':
            return [('协助报告', 958, 242), ('关闭', 706, 989), (self.one_key, 1214, 992), ('后面地图上的地名', 733, 330)] + [
                (self.rows[row].name, 601, 307+y) for row, y in self.report()] + ([self.price] if self.price else [])
        if self.page == 'overview' and self.tab == 'salon':
            return [('城市地产', 130, 50), ('协助总览', 158, 78), ('滨河公园', 388, 232), ('1/1', 1694, 268), ('请选择参与人员', 1694, 319)]
        if self.page == 'overview':
            words = [('城市地产', 130, 50), ('协助总览', 158, 78),
                     (f'{"已达到" if busy == self.total else ""}协助上限:{busy}/{self.total}', 1740, 150)]
            for i, row in enumerate(self.rows):
                y = round(STEP*i)
                words += [(row.name, 388, 232+y), ('2000', 452, 341+y), (row.button, 1697, 320+y)]
                words += [('11:59:59', 1698, 256+y)] if row.timed else []
            return [word for word in words if word[0]]
        if self.page == 'pick':
            return [('角色列表', 152, 58), ('开始协助', 1623, 989), ('协助奖励', 1434, 486), ('2000', 1843, 510)] + [
                (text, 334+424*(i % 3), 274+255*(i//3)) for i, text in enumerate(self.cards)] + ([self.price] if self.price else [])
        return []

    def read(self, frame, task, area):
        return [(text, (x, y)) for text, x, y in self.words() if area[0] <= x < area[2] and area[1] <= y < area[3]]

    def read_estate(self, task, frame, threshold):
        page = {'world': HOME, 'menu': MENU, 'city': CITY, 'estate': ESTATE}.get(self.page, UNKNOWN)
        logs = []
        if page == ESTATE and self.income == '认不出':
            page, logs = UNKNOWN, [REJECT + INCOME_STATE]
        return NS(page=page), [NS(name=name, center=lambda x=x: (x, 588)) for name, x in ((CITY, 412), ('地产', 522))], logs

    def report(self):
        """协助报告上已经显示出来的行，和比第一行低多少。后一行晚半秒出来。"""
        return [(row, 165*i) for i, row in enumerate(self.back) if self.now >= self.shown + .5*i]

    def picture(self):
        if self.page not in ('overview', 'pick', 'report'):
            return self.blank
        frame = self.blank.copy()
        if self.page == 'overview':
            for i, row in enumerate(self.rows):
                stamp(frame, (344, 318+round(STEP*i)), 100+i)
                for x, person in zip((1245, 1365), row.team if row.timed else ()):
                    stamp(frame, (x, 290+round(STEP*i)), person)
            return frame
        if self.page == 'report':
            for row, y in self.report():
                frame[296+y:320+y, 557:645] = 255       # 地产名是亮的
                stamp(frame, (556, 376+y), 100+row)
                for x, person in zip((1089, 1209), self.rows[row].team):
                    stamp(frame, (x, 351+y), person)
            return frame
        stamp(frame, (1751, 487), 100+(self.row if self.opened is None else self.opened))
        for x, person in zip((1570, 1690), self.team):
            stamp(frame, (x, 324), person)
        if len(self.team) == 2:
            frame[960:1020, 1410:1840] = 200, 228, 239
        return frame

    # ---- 输入 ----
    def esc(self, guard):
        guard()
        self.escapes += 1
        self.team = []
        self.page = {'world': 'menu', 'menu': 'world', 'city': 'menu', 'estate': 'city', 'overview': 'estate',
                     'pick': 'overview'}[self.page]

    def moment(self, when):
        """点击途中的一刻，late 说的变化在这时发生。"""
        if self.late and self.late[:3] == (self.tries[-1], self.tries.count(self.tries[-1]), when):
            self.late[3]()

    def click(self, name, point):
        self.clicks.append(name.removeprefix('assist_'))
        if name in self.lost:
            self.lost.discard(name)
            return
        x, y = point
        at = lambda left, top, right, bottom: left < x < right and top < y < bottom
        if self.page == 'menu' and at(318, 552, 507, 623):
            self.page = 'city'
        elif self.page == 'city' and at(414, 556, 631, 619):
            self.page = 'estate'
        elif self.page == 'estate' and at(1810, 130, 1866, 185):
            self.enter()
        elif self.page == 'report' and at(1055, 960, 1372, 1017):
            self.repeat()
        elif self.page == 'report' and at(547, 960, 865, 1017):
            self.page = 'estate'
        elif self.page == 'overview' and at(110, 130, 220, 172):
            self.tab = 'assist'
        elif self.page == 'overview' and at(1580, 290, 1815, 1000) and (y-290) % STEP < 60:
            self.row = int((y-290) // STEP)
            assert (self.rows[self.row].button, self.rows[self.row].timed) == ('协助', False), '点了不该点的按钮'
            self.page = 'pick' if self.opens else 'overview'
        elif self.page == 'pick' and at(170, 110, 1335, 870):
            self.choose(3*((y-110)//255) + (x-170)//424)
        elif self.page == 'pick' and at(1410, 960, 1838, 1018) and len(self.team) == 2:
            self.begin()
        else:
            raise AssertionError(f'在「{self.page}」点了没有东西的地方：{name} {point}')

    def enter(self):
        """点协助图标。有完成的就是领取：人回来了，那几行空出来。"""
        self.page = self.icon
        if self.done and self.icon == 'overview':
            self.back, self.done, self.page, self.shown = self.done, (), 'report', self.now
            for i in self.back:
                self.rows[i].button, self.rows[i].timed = '协助', False

    def repeat(self):
        """点「一键协助」：同样的人回到同样的地产。"""
        if self.again == 'swallowed':
            return
        self.page = self.again
        for i in self.back:
            self.rows[i].button, self.rows[i].timed = '召回', True
        if self.swap:
            self.rows[self.back[-1]].team = self.swap

    def choose(self, card):
        if card in self.team:
            self.team.remove(card)
        elif card in self.idle:
            self.team.append(card)
            assert len(self.team) <= 2, '人满了还在点'

    def begin(self):
        if self.start == 'swallowed':
            return
        row = self.rows[self.row]
        self.sent.append((row.name, self.team))
        self.idle -= set(self.team)
        if self.start != 'popup':
            row.button, row.timed, row.team = '召回', True, self.swap or self.team
            if self.moved is not None:
                self.rows[self.moved].button, self.rows[self.moved].timed = '协助', False
        self.page, self.team = self.start, []


class Fakes(unittest.TestCase):
    """真的模块、流程、识别规则、输入入口和待核验记录，只换掉时间、截图、文字识别和键鼠。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.journal = ActionJournal(Path(folder.name) / 'daily.json', Path(folder.name) / 'estate.txt')
        self.own = self.journal.for_module('estate_assist')     # 协助的记录单独放，只锁自己
        self.info = {}
        self.logs = []
        INTERRUPTIONS.clear()
        self.addCleanup(INTERRUPTIONS.clear)

    def native(self, game):
        def click(name, point, guard):
            """先后和真的点击一样：移动光标前查一次，光标落稳后、按下前再查一次。"""
            game.tries.append(name)
            native.point = None
            game.moment('移动前')
            guard()
            native.point = point
            game.moment('落稳后')
            guard()
            assert name != 'assist_icon' or not game.done, '没留记录就要点领取'
            game.moment('看完后')
            game.click(name, point)
        window = NS(hwnd=7, visible_monitors=[])
        native = NS(click_client=click, send_reward_esc=game.esc, hwnd_window=window, target=7, size=(3840, 2160),
                    check=lambda: None, point=None)
        window.visible_monitors.append(native)
        return native

    def fakes(self, game, config=None):
        def sleep(seconds):
            game.now += seconds
        native = self.native(game)
        task = NS(config={assist.ENABLED: True} if config is None else config, sleep=sleep, info_set=self.info.__setitem__,
                  log_info=self.logs.append, check_exit_policy=lambda: None,
                  executor=NS(interaction=NS(foreground_input=lambda: native), method=NS(hwnd_window=native.hwnd_window)))
        return task, native, NS(assert_valid=lambda: None), ActionGateway(task, self.own)

    def patched(self, game):
        def frame(run):
            run.guard()
            game.now += .1
            if game.trouble and game.trouble[0]():
                (_, signal), game.trouble = game.trouble, None
                raise signal()
            return game.shoot(run.gate, run.task, run.native, run.guard) if game.shoot else game.picture()
        patches = ExitStack()
        for owner, names in ((assist, dict(monotonic=lambda: game.now, check_key_runtime=lambda task: None)),
                             (assist.EstateAssistRun, dict(frame=frame)), (ui, dict(read=game.read)), (gift_ui, dict(read=game.read))):
            for name, stub in names.items():
                patches.enter_context(patch.object(owner, name, stub))
        patches.enter_context(patch.dict(sys.modules, {'src.estate_reader': NS(read_estate=game.read_estate)}))
        return patches

    def play(self, game):
        task, native, lease, gateway = self.fakes(game)
        with self.patched(game):
            result = assist.EstateAssistModule().run(task, lease, gateway)
        self.assertEqual(native.hwnd_window.visible_monitors, [])
        if result.status in (ModuleStatus.FAILED, ModuleStatus.PARTIAL, ModuleStatus.UNCERTAIN):
            self.assertIsNotNone(note_cause(result.note), result.note)  # 报告里要说得出原因
        self.assertEqual(result.returned_home, game.page == 'world')
        self.assertEqual(self.own.has_pending(), result.status is ModuleStatus.UNCERTAIN)  # 只有结果不明才留着记录
        return result

    def check(self, result, status, note, actions=0, verified=0):
        self.assertEqual((result.status, result.note, result.actions, result.verified_actions), (status, note, actions, verified))

    def kept(self):
        """留下的那笔记录：是哪个动作，待核验记录里怎么说明。"""
        record = json.loads(self.own.path.read_text('utf8'))
        self.assertTrue(record['uncertain'])
        self.assertIn(f'{record["module_id"]}:{record["action_id"]}', _ACTION_CHECK)
        self.own.path.unlink()
        return record['action_id'], record['expected_effect']


@unittest.skipIf(assist is None, '需要 NumPy 与 OpenCV')
class DispatchTests(Fakes):
    def test_everything_busy_ends_without_opening_the_overview(self):
        game = Game('召回', '召回')
        self.check(self.play(game), ModuleStatus.SKIPPED_NO_WORK, f'{NONE}；{NO_PLACE}')
        self.assertEqual(game.clicks, ['city', 'estate'])

    def test_one_free_estate_gets_two_characters(self):
        game = Game('召回', '协助')
        self.check(self.play(game), ModuleStatus.COMPLETED, f'{NONE}；协助派遣：派人去了仲夏夜宴会厅', 1, 1)
        self.assertEqual(game.sent, [('仲夏夜宴会厅', [0, 1])])
        self.assertEqual(game.clicks, ['city', 'estate', 'icon', 'open', 'card', 'card', 'start'])
        self.assertEqual(self.info, {'协助领取': '没有可领的', '协助派遣': '派人去了仲夏夜宴会厅'})

    def test_two_free_estates_get_different_characters(self):
        game = Game('协助', '协助')
        self.check(self.play(game), ModuleStatus.COMPLETED, f'{NONE}；协助派遣：派人去了滨河公园、仲夏夜宴会厅', 2, 2)
        self.assertEqual(game.sent, [('滨河公园', [0, 1]), ('仲夏夜宴会厅', [2, 3])])  # 已经派出去的点了没反应，换后面的

    def test_the_limit_leaves_the_other_estates_free(self):
        game = Game('协助', '召回', '协助')
        self.check(self.play(game), ModuleStatus.COMPLETED, f'{NONE}；协助派遣：派人去了滨河公园', 1, 1)
        self.assertEqual(game.rows[2].button, '协助')

    def test_more_places_than_estates(self):
        self.check(self.play(Game('召回', '召回', total=3)), ModuleStatus.SKIPPED_NO_WORK, f'{NONE}；协助派遣：没有空着的地产')

    def test_the_ordinary_income_does_not_matter(self):
        for income in ('可领', '冷却', '认不出'):
            with self.subTest(income):
                self.check(self.play(Game('召回', '召回', income=income)), ModuleStatus.SKIPPED_NO_WORK, f'{NONE}；{NO_PLACE}')
                self.check(self.play(Game('召回', '协助', income=income)), ModuleStatus.COMPLETED,
                           f'{NONE}；协助派遣：派人去了仲夏夜宴会厅', 1, 1)

    def test_people_already_out_stay_where_they_are(self):
        game = Game('召回', '协助', '召回', total=4)
        before = [vars(row).copy() for row in game.rows]
        self.play(game)
        self.assertEqual([vars(game.rows[i]) for i in (0, 2)], [before[0], before[2]])

    def test_a_start_without_a_result_is_kept_and_not_pressed_again(self):
        # 点了没反应；弹出认不出的画面；开始计时的不是选好的那两个人；人是从别处调来的，次数没有变多
        for case in (dict(start='swallowed'), dict(start='popup'), dict(swap=[0, 7]), dict(moved=0)):
            with self.subTest(**case):
                game = Game('召回', '协助', **case)
                self.check(self.play(game), ModuleStatus.UNCERTAIN, '点了「开始协助」，没看到「仲夏夜宴会厅」开始计时，没有再点；'
                           f'领取或派遣结果不明，已保留待核验记录；{NONE}', 1, 0)
                self.assertEqual((game.clicks.count('start'), game.escapes), (1, 1))  # 只在大世界按过一次 Esc
                self.assertIn('结果不明', self.info['协助派遣'])
                self.assertEqual(self.kept(), ('assist_start', '「仲夏夜宴会厅」开始计时，协助次数 1/2 → 2'))

    def test_the_first_success_is_kept_in_the_result_when_the_second_fails(self):
        game = Game('协助', '协助', idle=range(3))
        self.check(self.play(game), ModuleStatus.PARTIAL,
                   f'「仲夏夜宴会厅」没有站满人，没有派出；{NONE}；协助派遣：派人去了滨河公园', 1, 1)
        self.assertEqual(game.clicks.count('start'), 1)
        self.assertEqual(self.info['协助派遣'], '派人去了滨河公园；「仲夏夜宴会厅」没有站满人，没有派出')

    def test_a_state_that_is_not_known_is_left_alone(self):
        for button, timed in (('领取', False), ('', False), ('协助', True), ('召回', False),
                              ('￥协助', False), ('协助$', False)):  # 别的字、没读到字、前后矛盾、价格符号
            with self.subTest(button, timed=timed):
                game = Game(button, '协助', total=3)
                game.rows[0].timed = timed
                self.check(self.play(game), ModuleStatus.PARTIAL,
                           f'{NONE}；协助派遣：派人去了仲夏夜宴会厅；「滨河公园」的状态没认出来，没有动', 1, 1)

    def test_currency_symbol_row_buttons_never_open_pick_page(self):
        for button in ('￥协助', '协助$'):
            with self.subTest(button=button):
                game = Game(button, '召回')
                self.check(self.play(game), ModuleStatus.PARTIAL,
                           f'{NONE}；协助派遣：没有空着的地产；「滨河公园」的状态没认出来，没有动', 0, 0)
                self.assertNotIn('open', game.clicks)

    def test_nothing_is_sent_when_it_could_cost_something(self):
        for price in (('50', 1560, 900), ('消耗', 1500, 989)):      # 按钮上方，或就在按钮上
            with self.subTest(price):
                game = Game('召回', '协助', price=price)
                self.check(self.play(game), ModuleStatus.FAILED,
                           f'「仲夏夜宴会厅」的选人页多了没见过的字，可能要花东西，没有派出；{NONE}')
                self.assertNotIn('start', game.clicks)

    def test_the_picking_page_of_another_estate_is_left(self):
        game = Game('协助', '召回', opened=1)
        self.check(self.play(game), ModuleStatus.FAILED, f'选人页的奖励和「滨河公园」对不上，没有派出；{NONE}')
        self.assertNotIn('card', game.clicks)

    def test_the_team_is_read_once_more_right_before_the_start(self):
        """选好以后人变了，或突然要花东西：不点，也不留记录。"""
        def other(game): game.team[1] = 7
        def fewer(game): game.team.pop()
        def price(game): game.price = ('50', 1560, 900)
        for change in (other, fewer, price):
            with self.subTest(change.__name__):
                game = Game('召回', '协助')
                submit = assist.EstateAssistRun.submit

                def late(run, *args):
                    change(game)
                    return submit(run, *args)
                with patch.object(assist.EstateAssistRun, 'submit', late):
                    self.check(self.play(game), ModuleStatus.FAILED, f'动作前页面或目标变化，本次未发送；{NONE}')
                self.assertNotIn('start', game.clicks)

    def test_an_unreadable_counter_stops_before_the_icon(self):
        game = Game('召回', '协助', total='')
        self.check(self.play(game), ModuleStatus.FAILED, '没有读到地产页右上角的协助次数')
        self.assertEqual((game.clicks, game.page), (['city', 'estate'], 'world'))
        self.assertEqual(self.info, {'协助领取': '没有走到这一步', '协助派遣': '没有走到这一步'})

    def test_an_unknown_page_behind_the_icon_gets_no_input(self):
        game = Game('召回', '协助', icon='popup')
        self.check(self.play(game), ModuleStatus.FAILED, f'没有打开协助总览；{NONE}')
        self.assertEqual((game.clicks.count('icon'), game.page, game.escapes), (1, 'popup', 1))  # 只在大世界按过一次 Esc

    def test_a_picking_page_that_does_not_open_stops(self):
        game = Game('召回', '协助', opens=False)
        self.check(self.play(game), ModuleStatus.FAILED, f'没有打开「仲夏夜宴会厅」的选人页；{NONE}')
        self.assertGreater(game.clicks.count('open'), 1)
        self.assertEqual(game.sent, [])

    def test_lost_clicks_are_repeated(self):
        game = Game('召回', '协助', tab='salon', lost={'assist_' + name for name in ('city', 'estate', 'icon', 'tab', 'open', 'card')})
        self.check(self.play(game), ModuleStatus.COMPLETED, f'{NONE}；协助派遣：派人去了仲夏夜宴会厅', 1, 1)
        self.assertEqual((game.lost, game.sent), (set(), [('仲夏夜宴会厅', [1, 2])]))  # 角色不重复点，直接换下一个

    def test_nothing_is_pressed_when_the_page_changes_under_the_pointer(self):
        for name in ('city', 'estate', 'icon', 'tab', 'open', 'card', 'close'):
            with self.subTest(name):
                game = Game('召回', '协助', tab='salon', one_key='确认', done=(0,) if name == 'close' else ())
                game.late = 'assist_' + name, 1, '落稳后', lambda: setattr(game, 'page', 'popup')
                self.assertIn(self.play(game).status, (ModuleStatus.FAILED, ModuleStatus.PARTIAL))
                self.assertNotIn(name, game.clicks)

    def test_a_row_that_changes_before_the_press_is_not_pressed(self):
        """正要点「协助」时，那一行变成了别的按钮。"""
        for when in ('移动前', '落稳后'):
            for button, timed in (('召回', True), ('领取', False)):
                with self.subTest(button, when=when):
                    game = Game('召回', '协助')
                    game.late = 'assist_open', 1, when, lambda: vars(game.rows[1]).update(button=button, timed=timed)
                    self.check(self.play(game), ModuleStatus.FAILED, f'没有打开「仲夏夜宴会厅」的选人页；{NONE}')
                    self.assertNotIn('open', game.clicks)

    def test_the_overview_is_opened_again_when_the_start_lands_on_the_estate_page(self):
        game = Game('协助', '协助', start='estate')
        self.check(self.play(game), ModuleStatus.COMPLETED, f'{NONE}；协助派遣：派人去了滨河公园、仲夏夜宴会厅', 2, 2)
        self.assertEqual(game.clicks.count('icon'), 3)

    def test_characters_with_a_benefit_go_first(self):
        game = Game('召回', '协助', cards=(PLAIN, '没见过的说明', PLAIN, PLAIN, '该角色有额外收益'))
        self.play(game)
        self.assertEqual(game.sent, [('仲夏夜宴会厅', [4, 0])])
        game = Game('召回', '协助', cards=(PLAIN, '没见过的说明', PLAIN))
        self.play(game)
        self.assertEqual(game.sent, [('仲夏夜宴会厅', [0, 2])])

    def test_it_can_go_on_from_the_page_where_it_was_interrupted(self):
        for page in ('menu', 'city', 'estate', 'overview', 'pick', 'report'):
            with self.subTest(page):
                game = Game('召回', '协助')
                game.page, game.row = page, 1
                self.check(self.play(game), ModuleStatus.COMPLETED, f'{NONE}；协助派遣：派人去了仲夏夜宴会厅', 1, 1)


@unittest.skipIf(assist is None, '需要 NumPy 与 OpenCV')
class ClaimTests(Fakes):
    def test_claimed_and_the_same_people_go_again(self):
        for done, names in (((0,), '滨河公园'), ((0, 1), '滨河公园、仲夏夜宴会厅')):
            with self.subTest(names):
                game = Game('召回', '召回', done=done)
                teams = [row.team for row in game.rows]
                claimed = f'已领取{names}，原来的人接着去了'
                self.check(self.play(game), ModuleStatus.COMPLETED, f'协助领取：{claimed}；{NO_PLACE}', 2, 2)
                self.assertEqual(self.info, {'协助领取': claimed, '协助派遣': '没有空着的协助位'})
                self.assertEqual(game.clicks, ['city', 'estate', 'claim', 'again', 'icon'])
                self.assertEqual(([row.team for row in game.rows], game.sent), (teams, []))

    def test_single_character_assist_claims_and_repeats_without_uncertain_lock(self):
        for bg in (46, (40, 55, 70)):
            with self.subTest(bg=bg):
                game = Game('召回', '召回', done=(0,))
                game.blank = np.full((1080, 1920, 3), bg, np.uint8)
                game.rows[0].team = [50]
                claimed = '已领取滨河公园，原来的人接着去了'
                self.check(self.play(game), ModuleStatus.COMPLETED, f'协助领取：{claimed}；{NO_PLACE}', 2, 2)
                self.assertEqual(game.clicks, ['city', 'estate', 'claim', 'again', 'icon'])
                self.assertEqual(game.rows[0].team, [50])

    def test_repeat_can_land_directly_on_a_full_overview(self):
        game = Game('召回', '召回', '召回', total=3, done=(0, 1), again='overview')
        result = self.play(game)
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.COMPLETED, 2))
        self.assertEqual(game.clicks, ['city', 'estate', 'claim', 'again'])

    def test_repeat_return_matches_overview_or_settled_estate(self):
        run = assist.EstateAssistRun(NS(log_info=self.logs.append), None, None, None)
        report = [NS(name=ESTATES[0])]
        run.wait = Mock(side_effect=[report, report, True, ui.OVERVIEW, None])
        run.submit = lambda *args: args[-1]()
        run.claim()
        back = run.wait.call_args_list[-2].args[0]
        frame = object()
        for page in (ui.OVERVIEW, ESTATE, ui.REPORT, ui.PICK, CITY, MENU, HOME, None):
            for state in (ui.FREE, ui.FULL, ui.CLAIMABLE, ui.UNKNOWN):
                with self.subTest(page=page, state=state), patch.object(ui, 'entrance', return_value=state):
                    run.place = lambda _: page
                    original = run.at(ui.OVERVIEW)(frame) or run.settled(frame) and ESTATE
                    self.assertEqual(back(frame) or None, original or None)

    def test_three_repeats_require_all_original_teams_and_diagnose_mismatch(self):
        for swap in (None, [7, 8]):
            with self.subTest(swap=swap):
                game = Game('召回', '召回', '召回', total=3, done=(1, 0, 2), again='overview', swap=swap)
                game.report = lambda: [(row, 165*i) for i, row in enumerate(game.back)]  # 三行同时出现
                self.logs.clear()
                result = self.play(game)
                logs = self.logs
                self.assertTrue(logs)
                self.assertIn('一键协助核验 +0.0秒', logs[0])
                self.assertTrue(any('看到协助总览' in line for line in logs))
                self.assertEqual(game.clicks.count('again'), 1)
                if swap:
                    self.assertIs(result.status, ModuleStatus.UNCERTAIN)
                    self.assertEqual(self.kept()[0], 'assist_again')
                    self.assertIn('总览 3/3', logs[-1])
                    self.assertIn('奖励和头像均吻合 2 处', logs[-1])
                    self.assertIn('报告第3处奖励吻合、头像不符', logs[-1])
                else:
                    self.assertEqual((result.status, result.verified_actions), (ModuleStatus.COMPLETED, 2))
                    self.assertIn('已连续确认原队伍计时', logs[-1])

    def test_full_overview_alone_does_not_confirm_repeat(self):
        game = Game('召回', '召回', '召回', total=3, done=(0, 1), again='overview', swap=[7, 8])
        result = self.play(game)
        self.assertEqual((result.status, result.verified_actions), (ModuleStatus.UNCERTAIN, 1))
        self.assertEqual(game.clicks, ['city', 'estate', 'claim', 'again'])
        self.assertEqual(self.kept()[0], 'assist_again')

    def test_after_claiming_the_estate_that_is_still_free_gets_people(self):
        game = Game('召回', '协助', done=(0,))
        self.check(self.play(game), ModuleStatus.COMPLETED,
                   '协助领取：已领取滨河公园，原来的人接着去了；协助派遣：派人去了仲夏夜宴会厅', 3, 3)
        self.assertEqual((game.sent, game.clicks.count('icon')), ([('仲夏夜宴会厅', [0, 1])], 1))

    def test_a_help_that_finishes_right_before_the_icon_is_pressed_is_claimed_with_a_record(self):
        """先看到还有空位，点图标打开总览之前正好有一处完成：这一下不点，改走留记录的领取，再接着派人。"""
        for turn, when in ((1, '移动前'), (2, '移动前'), (1, '落稳后')):   # 第一次点；第一次被吞掉，再点时；光标已经落在图标上
            with self.subTest(turn, when=when):
                game = Game('召回', '协助', lost={'assist_icon'} if turn == 2 else ())
                game.late = 'assist_icon', turn, when, lambda: setattr(game, 'done', (0,))
                self.check(self.play(game), ModuleStatus.COMPLETED,
                           '协助领取：已领取滨河公园，原来的人接着去了；协助派遣：派人去了仲夏夜宴会厅', 3, 3)
                self.assertEqual(game.clicks, ['city', 'estate', *['icon']*(turn-1), 'claim', 'again', 'icon', 'open', 'card', 'card', 'start'])

    def test_a_help_that_finishes_between_the_last_look_and_the_press_is_not_claimed_twice(self):
        """按下去才变成领取，报告已经弹出来：照报告接着做。"""
        game = Game('召回', '协助')
        game.late = 'assist_icon', 1, '看完后', lambda: setattr(game, 'done', (0,))
        self.check(self.play(game), ModuleStatus.COMPLETED,
                   '协助领取：已领取滨河公园，原来的人接着去了；协助派遣：派人去了仲夏夜宴会厅', 2, 2)
        self.assertNotIn('claim', game.clicks)

    def test_while_a_record_waits_for_the_overview_a_finished_help_is_left_alone(self):
        """已满，等着打开总览核对上一笔时，又有一处完成：不点图标，上一笔的记录留着。"""
        for press, game, done in (('again', lambda: Game('召回', '召回', done=(0,)), (1,)),
                                  ('start', lambda: Game('协助', '召回', start='estate'), (1,))):
            for when in ('移动前', '落稳后'):
                with self.subTest(press, when=when):
                    now = game()
                    before = press == 'start'       # 派人之前已经打开过一次总览
                    now.late = 'assist_icon', 1 + before, when, lambda: setattr(now, 'done', done)
                    self.assertIs(self.play(now).status, ModuleStatus.UNCERTAIN)
                    self.assertEqual((now.clicks.count('icon'), now.done, self.kept()[0]), (before, done, 'assist_' + press))

    def test_a_claim_without_a_result_is_kept_and_not_repeated(self):
        game = Game('召回', '召回', done=(0,), icon='popup')
        self.check(self.play(game), ModuleStatus.UNCERTAIN, '点了协助图标，没看到协助报告；领取或派遣结果不明，已保留待核验记录', 1, 0)
        self.assertEqual((game.clicks.count('claim'), self.kept()), (1, ('assist_claim', '协助奖励已领取')))

    def test_going_again_without_a_result_is_kept_and_not_repeated(self):
        for case in (dict(again='swallowed'), dict(again='popup'), dict(swap=[7, 8])):  # 没反应；认不出的画面；回去的是别人
            with self.subTest(**case):
                game = Game('召回', '召回', done=(0,), **case)
                self.check(self.play(game), ModuleStatus.UNCERTAIN, '点了「一键协助」，没看到原来的人开始计时，没有再点；'
                           '领取或派遣结果不明，已保留待核验记录；协助领取：已领取滨河公园', 2, 1)
                self.assertEqual((game.clicks.count('again'), self.kept()), (1, ('assist_again', '原来的人接着去协助')))
                self.assertEqual(self.info['协助领取'], '已领取滨河公园；点了「一键协助」，没看到原来的人开始计时，没有再点；'
                                 '领取或派遣结果不明，已保留待核验记录')

    def test_every_help_on_the_report_must_be_counting_again(self):
        game = Game('召回', '召回', done=(0, 1), swap=[7, 8])
        self.assertIs(self.play(game).status, ModuleStatus.UNCERTAIN)
        self.assertEqual(self.kept(), ('assist_again', '原来的人接着去协助'))

    def test_a_button_that_says_anything_else_is_not_pressed(self):
        for case in (dict(one_key='确认'), dict(price=('50', 1100, 989))):
            with self.subTest(**case):
                game = Game('召回', '召回', done=(0,), **case)
                self.check(self.play(game), ModuleStatus.PARTIAL,
                           '协助报告上没认出「一键协助」，没有让原来的人接着去；协助领取：已领取滨河公园', 1, 1)
                self.assertEqual(game.clicks, ['city', 'estate', 'claim', 'close'])

    def test_the_page_is_read_once_more_right_before_each_press(self):
        def claimed(game): game.done = ()       # 玩家自己先领了，这时点图标只会打开总览
        def other(game): game.rows[0].team = [50, 7]
        def fewer(game): game.back = game.back[:1]
        def price(game): game.price = ('50', 1100, 989)
        for press, change, status, note, count in (
                ('claim', claimed, ModuleStatus.FAILED, '', 0),
                *(('again', change, ModuleStatus.PARTIAL, '；协助领取：已领取滨河公园、仲夏夜宴会厅', 1) for change in (other, fewer, price))):
            with self.subTest(change.__name__):
                game = Game('召回', '召回', done=(0, 1))
                submit = assist.EstateAssistRun.submit

                def late(run, action, *args):
                    if action == 'assist_' + press:
                        change(game)
                    return submit(run, action, *args)
                with patch.object(assist.EstateAssistRun, 'submit', late):
                    self.check(self.play(game), status, '动作前页面或目标变化，本次未发送' + note, count, count)
                self.assertNotIn(press, game.clicks)


@unittest.skipIf(assist is None, '需要 NumPy 与 OpenCV')
class DailyTests(Fakes):
    """真的任务设置、模块列表和总调度：默认关闭；中断后不重复派遣。"""

    def daily(self, game, **config):
        """跑一轮日常，返回报告和各项被调用的顺序。协助以外的项目都是假的。"""
        task, _ = load_task()
        native = self.native(game)
        task.executor.interaction = NS(foreground_input=lambda: native)
        task.executor.method = NS(hwnd_window=native.hwnd_window)
        task.info_set, task.check_exit_policy = self.info.__setitem__, lambda: None
        task.wait_window_ready, task.sleep = lambda *_: True, lambda seconds: setattr(game, 'now', game.now + seconds)
        task.config.update({'自动执行授权': True, '声望奖励': False, '成就奖励': False,
                            '侦探行令': False, '城中漫游/足迹': False, **config})
        order = []

        def fake(module):
            def run(*_, **__):
                order.append(module.module_id)
                return ModuleResult(module.module_id, ModuleStatus.COMPLETED, module.title, returned_home=True)
            return run
        modules = task.build_modules()
        for module in modules:
            if module.module_id != 'estate_assist':
                module.run = fake(module)
        with self.patched(game):
            report = DailyOrchestrator(task, modules, ActionGateway(task, self.journal), config=task.config).run()
        return report, order

    def result(self, report):
        return next(module for module in report.modules if module.module_id == 'estate_assist')

    def test_switched_off_by_default(self):
        self.assertIs(load_task()[0].default_config[assist.ENABLED], False)
        for config in ({}, {assist.ENABLED: False}):
            game = Game('召回', '协助')
            report, order = self.daily(game, **config)
            self.assertEqual((order, game.clicks, game.escapes), (['estate', 'mail'], [], 0))
            self.assertNotIn('estate_assist', [module.module_id for module in report.modules
                                               if module.status is not ModuleStatus.NOT_AUTHORIZED])

    def test_old_settings_without_the_switch_stay_off(self):
        """旧设置里没有这一项时，任务自己补成关闭，不能当成开启。"""
        task, _ = load_task()
        task.config['保存执行报告'] = False
        task.config.pop(assist.ENABLED)
        seen = []

        def start(*_, config, **__):
            seen.append(config)
            return NS(run=lambda: DailyReport.create().finish('completed'))
        with patch.dict(type(task).run.__globals__, {'DailyOrchestrator': start}):
            task.run()
        self.assertIs(seen[0][assist.ENABLED], False)

    def test_the_switch_is_checked_before_every_input(self):
        game = Game()
        with self.patched(game):
            for config in ({}, {assist.ENABLED: False}, {assist.ENABLED: 'true'}):
                self.assertRaisesRegex(RuntimeError, '地产协助已关闭', assist.EstateAssistRun(*self.fakes(game, config)).back)
        self.assertEqual(game.escapes, 0)

    def test_income_claim_and_dispatch_are_reported_apart(self):
        report, order = self.daily(Game('召回', '协助'), **{assist.ENABLED: True})
        self.assertEqual(order, ['estate', 'mail'])
        self.assertEqual([module.title for module in report.modules][:2], ['城市地产', '地产协助'])
        self.assertEqual(self.result(report).note, f'{NONE}；协助派遣：派人去了仲夏夜宴会厅')
        self.assertEqual(self.info['协助派遣'], '派人去了仲夏夜宴会厅')
        task, _ = load_task()
        task.info = self.info
        task.clear_results()    # 下一轮开始时不留着上一轮的结果
        self.assertFalse({'协助领取', '协助派遣'} & set(self.info))

    def test_covered_before_the_start_it_goes_on_and_sends_once(self):
        for message in ('目标被遮挡，停止点击。', '所选窗口不在前台，已停止输入。'):
            with self.subTest(message):
                game = Game('召回', '协助')
                game.trouble = lambda: len(game.team) == 2, lambda: blocked(message)
                report, order = self.daily(game, **{assist.ENABLED: True})
                self.assertEqual((game.clicks.count('start'), len(game.sent), order), (1, 1, ['estate', 'mail']))
                self.assertIs(self.result(report).status, ModuleStatus.COMPLETED)
                self.assertFalse(self.own.has_pending())

    def test_covered_after_the_start_nothing_is_sent_again(self):
        game = Game('协助', '协助')
        game.trouble = lambda: game.sent, lambda: blocked('所选窗口不在前台，已停止输入。')
        report, order = self.daily(game, **{assist.ENABLED: True})
        self.assertEqual((game.clicks.count('start'), len(game.sent), order), (1, 1, ['estate']))  # 后面的项目也不做
        self.assertIs(self.result(report).status, ModuleStatus.UNCERTAIN)
        self.assertTrue(report.pending)
        # 没核对以前再跑一轮，协助什么都不点，其他项目照做
        clicks = len(game.clicks)
        report, order = self.daily(game, **{assist.ENABLED: True})
        self.assertEqual((len(game.clicks), order), (clicks, ['estate', 'mail']))
        self.assertIs(self.result(report).status, ModuleStatus.SKIPPED_PENDING)
        self.assertTrue(report.pending)
        self.assertEqual(self.kept()[0], 'assist_start')

    def test_covered_after_the_claim_it_goes_on_without_claiming_again(self):
        game = Game('召回', '召回', done=(0,))
        game.trouble = lambda: game.page == 'report' and not self.own.has_pending(), lambda: blocked('目标被遮挡，停止点击。')
        report, _ = self.daily(game, **{assist.ENABLED: True})
        self.assertEqual((game.clicks.count('claim'), game.clicks.count('again'), game.sent), (1, 0, [('滨河公园', [0, 1])]))
        self.assertIs(self.result(report).status, ModuleStatus.COMPLETED)

    def test_taken_over_by_the_player_everything_stops(self):
        for signal in ('光标偏移，停止点击。', '按下 F10，停止本次前台操作'):
            for when, kept in ((lambda: len(game.team) == 2, False), (lambda: game.sent, True)):
                with self.subTest(signal, kept=kept):
                    game = Game('召回', '协助')
                    game.trouble = when, lambda: hard_stop(signal)
                    report, order = self.daily(game, **{assist.ENABLED: True})
                    self.assertEqual((order, game.escapes, game.clicks.count('start')), (['estate'], 1, int(kept)))
                    self.assertEqual(self.own.has_pending(), kept)
                    if kept:
                        self.kept()

    def test_a_plain_failure_goes_back_and_the_rest_is_done(self):
        game = Game('召回', '协助', idle=())
        report, order = self.daily(game, **{assist.ENABLED: True})
        self.assertEqual((order, game.page), (['estate', 'mail'], 'world'))
        self.assertIs(self.result(report).status, ModuleStatus.FAILED)


class Town(Game if assist else object):
    """两项都是真的时用的游戏：地产页带完整读数，记下依次到过哪些页面。"""

    def __init__(self, *buttons, view='ready', **more):
        self.pages, self.view = [], view
        self.missing = 0                        # 停在地产页时，接下来几次看画面认不出来
        super().__init__(*buttons, **more)

    @property
    def page(self):
        return self.pages[-1]

    @page.setter
    def page(self, value):
        self.pages.append(value)

    def read_estate(self, task, frame, threshold):
        if self.missing and self.page == 'estate':
            self.missing -= 1
            return NS(page=UNKNOWN), [], []
        view, boxes, logs = super().read_estate(task, frame, threshold)
        if view.page == ESTATE:
            view = reading(self.view)
            boxes = [NS(name=INCOME, center=lambda: (360, 112))]
        else:
            view = View(view.page)
        return view, boxes, logs

    def press(self, action):
        """城市地产那一项的输入。"""
        if action == ESC:
            self.esc(lambda: None)
        elif action == INCOME:
            assert self.page == 'estate' and self.view == 'ready', '不该领取'
            self.view = 'paid'
        else:
            self.click(action, (400, 588) if action == CITY else (522, 588))


def reading(name):
    """地产页的读数：可领、刚领完、冷却中、里程碑没读到。"""
    ready = View(ESTATE, (33, 0), (1, 0), (90, 40), True, None, (10, 30), 1, False, False)
    return {'ready': ready,
            'paid': replace(ready, amount=(0, 0), balance=(123, 40), available=False, cooldown=299),
            'cooling': replace(ready, amount=(0, 0), available=False, cooldown=150),
            'vague': replace(ready, amount=(0, 0), available=False, cooldown=150, milestone_ready=None)}[name]


THERE = ['world', 'menu', 'city', 'estate']
HOMEWARD = ['city', 'menu', 'world']


@unittest.skipIf(assist is None, '需要 NumPy 与 OpenCV')
class HandoverTests(Fakes):
    """城市地产和地产协助都是真的，由总调度挨着跑：只进一次、只退一次。"""

    def daily(self, game, order=('estate', 'estate_assist', 'mail'), on=('estate', 'estate_assist', 'mail'), after=None, limit=0):
        """按 order 的先后跑一轮，返回报告。after 在第一项做完时调用，用来换掉画面。"""
        native = self.native(game)
        task, _ = load_task()
        native.confirmed = lambda action: setattr(native, 'pending', None)
        native.pending = None

        def send(action, _boxes):
            native.pending = action if action == INCOME else None
            game.press(action)
        native.send = send
        task.executor.interaction = NS(foreground_input=lambda: native, estate_input=lambda: native)
        task.executor.method = NS(hwnd_window=native.hwnd_window)
        task.info_set, task.check_exit_policy = self.info.__setitem__, lambda: None
        task.wait_window_ready = lambda *_: True
        task.sleep = lambda seconds: setattr(game, 'now', game.now + seconds)
        task.recover_daily = self.recover = Mock(return_value=None)
        task.config.update({'自动执行授权': True, assist.ENABLED: True, '城市地产': True, '邮件': True, '总超时（秒）': limit})
        self.mail, self.options = [], {}
        modules = [module for module in task.build_modules() if module.module_id in on]
        for module in modules:
            module.order = order.index(module.module_id)
            if module.module_id == 'mail':
                module.run = lambda *_, **__: self.mail.append(game.page) or ModuleResult(
                    'mail', ModuleStatus.COMPLETED, '邮件', returned_home=True)
                continue

            def run(*args, real=module.run, name=module.module_id, **options):
                self.options[name] = options
                result = real(*args, **options)
                if after and name == order[0]:
                    after()
                return result
            module.run = run

        def reader(_task, driver):
            gate = FrameGate()

            def next_image():
                driver.check()
                game.now += .1
                if game.shoot:
                    game.shoot(gate, _task, driver, driver.check)
                next_image.frame, next_image.result = game.blank, game.read_estate(None, None, .75)
                return next_image.result
            return next_image
        clock = lambda: game.now
        with (self.patched(game), patch.object(estate.EstateModule, '_next_image', staticmethod(reader)),
              patch.object(estate, 'monotonic', clock), patch.object(estate_runner, 'monotonic', clock)):
            return DailyOrchestrator(task, modules, ActionGateway(task, self.journal), config=task.config, clock=clock).run()

    def statuses(self, report):
        return [module.status for module in report.modules]

    def test_income_then_assist_enters_and_leaves_once(self):
        for view in ('ready', 'cooling'):
            with self.subTest(view):
                game = Town('召回', '协助', view=view)
                report = self.daily(game)
                self.assertEqual(game.pages, THERE + ['overview', 'pick', 'overview', 'estate'] + HOMEWARD)
                self.assertEqual(self.statuses(report), [
                    ModuleStatus.COMPLETED if view == 'ready' else ModuleStatus.SKIPPED_COOLDOWN,
                    ModuleStatus.COMPLETED, ModuleStatus.COMPLETED])
                self.assertEqual((game.sent, self.mail), ([('仲夏夜宴会厅', [0, 1])], ['world']))
                self.assertEqual((report.overall_status, report.returned_home), ('completed', True))
                self.assertFalse(self.recover.called)

    def test_assist_then_income_enters_and_leaves_once(self):
        """玩家把先后换过来也一样。"""
        for buttons, between in ((('召回', '召回'), []), (('召回', '协助'), ['overview', 'pick', 'overview', 'estate'])):
            with self.subTest(buttons):
                game = Town(*buttons)
                report = self.daily(game, ('estate_assist', 'estate', 'mail'))
                self.assertEqual(game.pages, THERE + between + HOMEWARD)
                self.assertEqual((game.view, self.mail, report.overall_status), ('paid', ['world'], 'completed'))

    def test_alone_or_apart_each_goes_home_by_itself(self):
        for order, on, trips in ((('estate', 'mail', 'estate_assist'), None, 2), (('estate_assist', 'mail', 'estate'), None, 2),
                                 (('estate', 'mail'), None, 1), (('estate_assist', 'mail'), None, 1),
                                 (('estate',), None, 1), (('estate_assist',), None, 1)):
            with self.subTest(order):
                game = Town('召回', '召回')
                report = self.daily(game, order, on or order)
                self.assertEqual(game.pages, ['world'] + (THERE[1:] + HOMEWARD)*trips)
                self.assertEqual((set(map(str, self.options.values())), report.returned_home), ({'{}'}, True))

    def test_incomplete_income_goes_home_first(self):
        game = Town('召回', '召回', view='vague')
        report = self.daily(game)
        self.assertEqual(game.pages, ['world'] + (THERE[1:] + HOMEWARD)*2)
        self.assertEqual(self.statuses(report)[:2], [ModuleStatus.UNCONFIRMED, ModuleStatus.SKIPPED_NO_WORK])
        self.assertNotIn('start_page', self.options['estate_assist'])

    def test_assist_that_left_something_goes_home_first(self):
        game = Town('召回', '看不清', total=3)
        report = self.daily(game, ('estate_assist', 'estate', 'mail'))
        self.assertIs(report.modules[0].status, ModuleStatus.PARTIAL)
        self.assertEqual(game.pages.count('world'), 3)
        self.assertNotIn('start_page', self.options['estate'])

    def test_locked_assist_is_not_waited_for(self):
        self.play(Game('召回', '协助', start='swallowed'))     # 留下一笔没核清的派遣
        self.assertTrue(self.own.has_pending())
        game = Town('召回', '召回')
        report = self.daily(game)
        self.assertEqual(game.pages, THERE + HOMEWARD)
        self.assertIs(report.modules[1].status, ModuleStatus.SKIPPED_PENDING)
        self.assertEqual(self.options, {'estate': {}})

    def test_the_second_looks_again_and_walks_when_it_is_elsewhere(self):
        for order in (('estate', 'estate_assist', 'mail'), ('estate_assist', 'estate', 'mail')):
            with self.subTest(order):
                game = Town('召回', '召回')
                report = self.daily(game, order, after=lambda: setattr(game, 'page', 'world'))
                self.assertEqual(game.pages, THERE + ['world'] + THERE[1:] + HOMEWARD)
                self.assertEqual((self.options[order[1]], report.overall_status), ({'start_page': ESTATE}, 'completed'))

    def test_the_assist_walks_again_when_the_page_is_not_recognised(self):
        game = Town('召回', '召回')
        report = self.daily(game, after=lambda: setattr(game, 'missing', 30))
        self.assertEqual(game.pages, THERE + HOMEWARD + THERE[1:] + HOMEWARD)
        self.assertEqual((game.missing, report.overall_status), (0, 'completed'))

    def test_autofile_preserves_completed_shared_page_and_fresh_handover_guards(self):
        self.journal.auto_file = True
        game = Town('召回', '召回')
        report = self.daily(game)
        self.assertEqual(game.pages, THERE + HOMEWARD)
        self.assertEqual(self.options['estate_assist'], {'start_page': ESTATE})
        self.assertEqual(report.overall_status, 'completed')

        game = Town('召回', '召回', view='vague')
        report = self.daily(game)
        self.assertIn(ModuleStatus.UNCONFIRMED, self.statuses(report))
        self.assertNotIn('start_page', self.options['estate_assist'])

        game = Town('召回', '召回')
        report = self.daily(game, after=lambda: setattr(game, 'page', 'world'))
        self.assertEqual(game.pages, THERE + ['world'] + THERE[1:] + HOMEWARD)
        self.assertEqual(report.overall_status, 'completed')

        self.play(Game('召回', '协助', start='swallowed'))
        # 上轮有效旧记录可留档，但它在交接决策时仍是锁，不得跳过独立进页与新证据。
        original = self.own.path.read_bytes()
        self.assertTrue(self.own.has_pending())
        game = Town('召回', '召回')
        report = self.daily(game)
        self.assertEqual(game.pages, ['world'] + (THERE[1:] + HOMEWARD)*2)
        self.assertIs(report.modules[1].status, ModuleStatus.SKIPPED_NO_WORK)
        self.assertEqual(self.options, {'estate': {}, 'estate_assist': {}})
        self.assertFalse(self.own.path.exists())
        folder = self.own.path.parent / ARCHIVE_DIR_NAME
        result, = folder.glob('*.result.json')
        archived = json.loads(result.read_text(encoding='utf8'))
        self.assertEqual(archived['status'], '已归档，结果未核对')
        self.assertEqual((folder / archived['archived_file']).read_bytes(), original)

    def test_autofile_current_uncertain_income_never_hands_over_or_repeats(self):
        self.journal.auto_file = True
        game = Town('召回', '召回')
        sent = []
        original = game.press

        def lost(action):
            sent.append(action)
            original(action)
            if action == INCOME:
                game.view = 'ready'  # 模拟提交未生效或迟到，不能确认冷却。
        game.press = lost
        report = self.daily(game)
        self.assertEqual(sent.count(INCOME), 1)
        self.assertEqual(game.pages, THERE)
        self.assertIs(report.modules[0].status, ModuleStatus.UNCERTAIN)
        self.assertEqual(self.statuses(report)[1:], [ModuleStatus.PENDING]*2)
        self.assertNotIn('estate_assist', self.options)
        self.assertTrue(report.pending)

    def test_a_gap_right_after_the_handover_confirms_the_page_again(self):
        """交接后第二眼没取到画面：恢复后重新用两张新画面确认。还在地产页就接着做，已经换了页就重新走进去。"""
        for order, buttons, between in ((('estate', 'estate_assist', 'mail'), ('召回', '协助'), ['overview', 'pick', 'overview', 'estate']),
                                        (('estate_assist', 'estate', 'mail'), ('召回', '召回'), [])):
            for left in (False, True):
                with self.subTest(order[0], left=left):
                    game, seen = Town(*buttons), []

                    def shoot(gate, task, native, guard):
                        def capture():
                            if left and seen == ['交接', '画面', '停顿', '画面']:
                                game.page = 'world'     # 恢复后第一张还是地产页，下一张已经不是
                            lost = seen == ['交接', '画面']
                            if seen:
                                seen.append('停顿' if lost else '画面')
                            if lost:
                                return None
                            game.now += .1
                            task.executor._last_frame_time = game.now
                            return game.picture().copy()
                        native.size = 1920, 1080
                        return read_frame(gate, task, native, guard, capture=capture)

                    game.shoot = shoot
                    report = self.daily(game, order, after=lambda: seen.append('交接'))
                    self.assertEqual(game.pages, THERE + (['world'] + THERE[1:] if left else []) + between + HOMEWARD)
                    self.assertEqual((report.overall_status, self.mail, seen[2]), ('completed', ['world'], '停顿'))

    def test_out_of_time_between_the_two_sends_nothing_more(self):
        game = Town('召回', '召回')
        report = self.daily(game, after=lambda: setattr(game, 'now', game.now + 1000), limit=900)
        self.assertEqual((game.pages, self.mail), (THERE, []))
        self.assertEqual(self.statuses(report)[1:], [ModuleStatus.PENDING]*2)
        self.assertEqual((report.overall_status, report.returned_home), ('timed_out', False))


@unittest.skipIf(assist is None, '需要 NumPy 与 OpenCV')
class ReadingTests(unittest.TestCase):
    def read(self, function, *words, frame=None):
        inside = lambda _frame, _task, area: [(text, (x, y)) for text, x, y in words if area[0] <= x < area[2] and area[1] <= y < area[3]]
        with patch.object(ui, 'read', inside), patch.object(gift_ui, 'read', inside):
            return function(np.full((1080, 1920, 3), 46, np.uint8) if frame is None else frame, None)

    def test_the_state_on_the_estate_page(self):
        for words, state in (((('1/2', 1826, 207),), ui.FREE), ((('2/2', 1826, 207),), ui.FULL), ((), ui.UNKNOWN),
                             ((('3/2', 1826, 207),), ui.UNKNOWN), ((('1', 1838, 206),), ui.UNKNOWN),
                             ((('协助完成，可领取奖', 1682, 156), ('励', 1599, 182), ('1', 1838, 206)), ui.CLAIMABLE),
                             ((('别的协助提示', 1682, 156), ('1/2', 1826, 207)), ui.FREE)):
            with self.subTest(words):
                self.assertEqual(self.read(ui.entrance, *words), state)

    def test_the_count_is_only_taken_from_a_complete_text(self):
        for text, count in (('协助上限：1/2', ui.Count(1, 2)), ('已达到协助上限:2/2', ui.Count(2, 2)), ('协助上限:1', None), ('1/2', None)):
            with self.subTest(text):
                view = self.read(ui.overview, ('协助总览', 158, 78), (text, 1740, 150), ('滨河公园', 388, 232), ('协助', 1697, 320))
                self.assertEqual(view and view.count, count)
        self.assertEqual(str(self.read(ui.badge, ('0/2', 1826, 207))), '0/2')

    def test_a_row_without_a_readable_time_is_not_counting(self):
        words = ('协助总览', 158, 78), ('协助上限:1/2', 1740, 150), ('滨河公园', 388, 430), ('召回', 1697, 517)
        row = self.read(ui.overview, *words).rows[0]
        self.assertEqual((row, row.state), (ui.Row('滨河公园', '召回', False, (1697, 518)), ui.UNKNOWN))
        self.assertEqual(self.read(ui.overview, *words, ('0:05:09', 1698, 454)).rows[0].state, ui.RUNNING)

    def test_only_lit_names_beside_two_lit_portraits_count_on_the_report(self):
        frame = np.full((1080, 1920, 3), 20, np.uint8)
        frame[290:420, 557:690] = 255
        for x in (1089, 1209):
            stamp(frame, (x, 351), x)
        title, name = ('协助报告', 958, 242), ('滨河公园', 601, 307)
        for others in ((), (('2000', 663, 330),), (('后面地图上的地名', 733, 330),),  # 奖励的数量；透出来的字是暗的
                       (('旁边没有头像的字', 601, 415),)):
            with self.subTest(others):
                self.assertEqual([row.name for row in self.read(ui.report, title, name, *others, frame=frame)], ['滨河公园'])
        self.assertEqual(self.read(ui.report, title, name, frame=frame//2), ())     # 还没完全显示出来
        self.assertEqual(self.read(ui.report, name, frame=frame), ())       # 不在协助报告上

    def test_the_same_people_must_be_counting_at_the_same_estate(self):
        cut = lambda seed: picture(seed)[20:56, 20:56]
        done = ui.Done('滨河公园', cut(100), (cut(1), cut(2)))
        row = lambda button='召回', reward=100, team=(1, 2): ui.Row('读得不一样的名字', button, button == '召回', (0, 0), cut(reward),
                                                                    tuple(map(cut, team)))
        for case, same in ((row(), True), (row(button='协助'), False), (row(reward=101), False), (row(team=(2, 1)), False),
                           (row(team=(1, 3)), False)):
            with self.subTest(case):
                self.assertIs(ui.running(ui.Overview(ui.Count(1, 2), (row(reward=101, team=(5, 6)), case)), done), same)

    def test_the_team_is_read_only_on_the_picking_page(self):
        frame = np.full((1080, 1920, 3), 46, np.uint8)
        frame[310:338, 1567:1573] = frame[321:327, 1556:1584] = 200     # 空位中间的「＋」
        title, start = ('角色列表', 152, 58), ('开始协助', 1623, 989)
        self.assertEqual(self.read(ui.team, title, start, frame=frame), ui.Team(0, False))
        stamp(frame, (1690, 324), 1)
        self.assertEqual(self.read(ui.team, title, start, frame=frame), ui.Team(1, False))
        self.assertIsNone(self.read(ui.team, title, frame=frame))
        self.assertIsNone(self.read(ui.team, start, frame=frame))

    def test_the_same_person_is_found_a_few_pixels_off_in_other_light_or_covered_at_the_edge(self):
        frame = np.zeros((200, 400, 3), np.uint8)
        stamp(frame, (100, 100), 1)
        stamp(frame, (300, 100), 2)
        one = ui._cut(frame, 100, 100)
        covered = frame.copy()
        covered[:, :82] = covered[118:] = 200      # 「协助开始」的动画盖到左边和下边
        self.assertTrue(ui.alike(ui._cut(covered, 100, 100), one))
        self.assertTrue(ui.alike(one, ui._cut(frame, 103, 98)))
        self.assertTrue(ui.alike(one, ui._cut(frame // 2, 100, 100)))
        self.assertFalse(ui.alike(one, ui._cut(frame, 300, 100)))
        for pair in ((100, 200), (200, 100), (200, 200)):   # 200 那里没有人
            self.assertFalse(ui.alike(*(ui._cut(frame, x, 100) for x in pair)))

    def test_nfkc_two_digit_counts_optional_colon_and_guards(self):
        for words, state in (
            ((('１／２', 1826, 207),), ui.FREE),
            ((('10/12', 1826, 207),), ui.FREE),
            ((('１０／１２', 1826, 207),), ui.FREE),
            ((('10/10', 1826, 207),), ui.FULL),
            ((('0/10', 1826, 207),), ui.FREE),
            ((('0/0', 1826, 207),), ui.UNKNOWN),
            ((('100/200', 1826, 207),), ui.UNKNOWN),
            ((('12/10', 1826, 207),), ui.UNKNOWN),
        ):
            with self.subTest(badge=words):
                self.assertEqual(self.read(ui.entrance, *words), state)
        for limit_words, expected in (
            ((('协助上限：10/12', 1740, 150),), ui.Count(10, 12)),
            ((('已达到协助上限：１０／１０', 1740, 150),), ui.Count(10, 10)),
            ((('协助上限10/12', 1740, 150),), ui.Count(10, 12)),
            ((('10/12', 1820, 150), ('协助上限：', 1680, 150)), ui.Count(10, 12)),
            ((('协助上限:0/0', 1740, 150),), None),
            ((('协助上限:12/10', 1740, 150),), None),
            ((('协助上限:100/10', 1740, 150),), None),
            ((('协助上限:1/2消耗50', 1740, 150),), None),
        ):
            with self.subTest(limit=limit_words):
                view = self.read(ui.overview, ('协助总览', 158, 78), *limit_words, ('滨河公园', 388, 232), ('协助', 1697, 320))
                self.assertEqual(view and view.count, expected)

    def test_page_split_reversed_icon_and_overview_row_redlines(self):
        for words, expected in (
            ((('协助', 130, 78), ('总览', 180, 78)), ui.OVERVIEW),
            ((('总览', 180, 78), ('协助', 130, 78)), ui.OVERVIEW),
            ((('|协助总览', 158, 78),), ui.OVERVIEW),
            ((('协助', 920, 242), ('报告', 980, 242)), ui.REPORT),
            ((('◎协助报告', 958, 242),), ui.REPORT),
            ((('协助总览说明', 158, 78),), None),
            ((('协助报告', 920, 242), ('详情', 1010, 242)), None),
        ):
            with self.subTest(page=words):
                self.assertEqual(self.read(ui.page, *words), expected)
        base = (('协助总览', 158, 78), ('协助上限:1/2', 1740, 150), ('滨河公园', 388, 248))
        # 全角/带图标计时 + 16px 行漂移容差 + 按钮已知竖线噪点
        ok_row = self.read(ui.overview, *base, ('|召回', 1697, 336), ('⏰０３：５９：５９', 1698, 272)).rows[0]
        self.assertEqual(ok_row.state, ui.RUNNING)
        for bar_btn in ('|协助', '丨协助', '｜协助'):
            self.assertEqual(self.read(ui.overview, *base, (bar_btn, 1697, 320)).rows[0].state, ui.FREE)
        for bad_time in ('11:99:99', '123:00:00'):
            row = self.read(ui.overview, *base, ('召回', 1697, 320), (bad_time, 1698, 256)).rows[0]
            self.assertEqual(row.state, ui.UNKNOWN)
        for bad_btn in ('取消协助', '付费协助', '协助中', '50协助', '领取', '￥协助', '¥协助', '协助$', '$协助', '€协助'):
            row = self.read(ui.overview, *base, (bad_btn, 1697, 320)).rows[0]
            self.assertEqual(row.state, ui.UNKNOWN)
        for bad_start in ('￥开始协助', '开始协助$'):
            self.assertIsNone(self.read(ui.team, ('角色列表', 152, 58), (bad_start, 1623, 989)))
        # 消费红线：支持拆框但不放松价格文字
        self.assertTrue(self.read(ui.again, ('一键', 1180, 992), ('协助', 1240, 992)))
        self.assertFalse(self.read(ui.again, ('50一键协助', 1214, 992)))
        self.assertTrue(self.read(ui.free_of_charge, ('开始', 1580, 989), ('协助', 1660, 989)))
        self.assertFalse(self.read(ui.free_of_charge, ('消耗开始协助', 1623, 989)))
        self.assertFalse(self.read(ui.free_of_charge, ('开始协助', 1623, 989), ('50', 1560, 900)))

    def test_report_single_portrait_zero_char_guard_formatted_numbers_and_bgra(self):
        title, name = ('协助报告', 958, 242), ('滨河公园', 601, 307)
        # 1) 单人协助（左槽或右槽仅 1 个头像）可识别，且 4 通道 BGRA 不崩溃
        for slot_x in (1089, 1209):
            with self.subTest(slot_x=slot_x):
                frame = np.full((1080, 1920, 4), 20, np.uint8)
                frame[290:325, 557:690, :3] = 255
                frame[351-38:351+38, slot_x-38:slot_x+38, :3] = picture(slot_x)
                rows = self.read(ui.report, title, name, ('2,000', 663, 330), ('x2000', 663, 330),
                                 ('×2000', 663, 330), ('２，０００', 663, 330), frame=frame)
                self.assertEqual(([r.name for r in rows], len(rows[0].faces)), (['滨河公园'], 1))
        # 2) 0 人纯色亮底（含彩色纯色底）不能误判为有头像；总览彩色空槽无头像；空队 same_team((), ()) 为 False
        for blank_color in (200, (180, 200, 220)):
            bright_blank = np.full((1080, 1920, 3), blank_color, np.uint8)
            self.assertEqual(self.read(ui.report, title, name, frame=bright_blank), ())
        colored_empty = np.full((1080, 1920, 3), (40, 55, 70), np.uint8)
        ov = self.read(ui.overview, ('协助总览', 158, 78), ('协助上限:1/2', 1740, 150),
                       ('滨河公园', 388, 232), ('召回', 1697, 320), ('11:59:59', 1698, 256), frame=colored_empty)
        self.assertEqual(ov.rows[0].faces, ())
        self.assertFalse(ui.same_team((), ()))
        # 3) 单人队与双人队不能混配
        cut = lambda seed: picture(seed)[20:56, 20:56]
        self.assertFalse(ui.same_team((cut(1),), (cut(1), cut(2))))
        self.assertFalse(ui.same_team((cut(1), cut(2)), (cut(1),)))


if __name__ == '__main__':
    unittest.main()
