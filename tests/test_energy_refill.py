import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import energy_refill as er


class RefillTest(unittest.TestCase):
    def test_obtained_hint(self):
        words = {(890, 208, 1030, 262): '已获得'}
        with patch.object(er, '_text', lambda f, t, box: words.get(box, '')):
            for hint, page in (('点击空白区域关闭', 'obtained'), ('点击空自区域关闭', 'obtained'),
                               ('点击空白区域查看', 'unknown'), ('点击空白处继续', 'unknown')):
                words[850, 970, 1070, 1012] = hint
                self.assertEqual(er.read(None, None).page, page, hint)

    def test_bottles(self):
        for args, expected in (((41, 30, 2, 0, 1), 1), ((41, 30, 1, 0, 5), 0), ((10, 60, 3, 0, 3), 3),
                               ((10, 60, 3, 0, 0), 0), ((200, 60, 4, 0, 5), 0), ((10, 30, 6, 100, 1), 0),
                               ((70, 60, 2, 0, 5), 1)):
            self.assertEqual(er.bottles(*args), expected, args)

    def test_bottles_follow_cost_order_and_stop_at_full(self):
        for balance, costs, reserve, limit, expected in (
                (30, (60, 30), 0, 3, 1),
                (0, (60, 30), 0, 3, 2),
                (30, (60, 30), 90, 1, 0),
                (30, (60, 30), 60, 1, 0),  # 不能跳过付不起的首场去打单倍
                (30, (30, 60), 60, 1, 1),
                (120, (60,) * 5, 0, 3, 2),
                (121, (60,) * 5, 0, 3, 1)):
            with self.subTest(balance=balance, costs=costs, reserve=reserve):
                self.assertEqual(er.bottles_for_costs(balance, costs, reserve, limit), expected)

    def test_count_refill_obeys_runs_budget_and_reserves(self):
        task = SimpleNamespace(config={er.LIMIT: 3}, sleep=Mock(), info_set=Mock())
        for runs, budget, reserve, shared_reserve, expected in (
                (1, 90, 0, 0, 0), (2, 89, 0, 0, 0), (2, 90, 0, 0, 1),
                (2, 90, 60, 0, 2), (2, 90, 0, 90, 0)):
            policy = SimpleNamespace(cost=60, runs=runs, budget=budget, reserve=reserve)
            with self.subTest(policy=policy, shared=shared_reserve), patch.object(er, 'refill') as use:
                er.before_training(task, Mock(), Mock(), lambda: SimpleNamespace(page='list', energy=60),
                                   Mock(), policy, costs=(60, 30), shared_reserve=shared_reserve)
                self.assertEqual(use.call_args.args[-2] if use.called else 0, expected)

    def run_refill(self, views, close=True):
        views = iter(views)
        last = [None]
        def read(*_):
            last[0] = next(views, last[0])
            return last[0]
        journal, native = Mock(spec=ActionJournal), Mock()
        task = SimpleNamespace(sleep=lambda s: None, info_set=Mock())
        with patch.object(er, 'read', read), patch.object(er, '_text', lambda *a: '70/240'):
            try:
                result = er.refill(task, native, journal, Mock(), Mock(), (1682, 61), 10, 1)
            except RuntimeError as error:
                result = str(error)
        return result, journal, [c.args[0] for c in native.click_client.call_args_list]

    def test_uses_one_and_confirms(self):
        a, b, c, o, n = (er.Refill('choose', 10, 10), er.Refill('amount', 10, 10), er.Refill('choose', 9, 70),
                         er.Refill('obtained'), er.Refill())
        result, journal, clicks = self.run_refill([a, a, b, b, c, c, o, n])
        self.assertEqual(result, 70)
        journal.confirm.assert_called_once()
        self.assertEqual(clicks, ['energy_plus', 'energy_choose', 'energy_confirm', 'energy_close', 'energy_obtained'])

    def test_off_by_default_and_only_for_more_fights(self):
        policy = SimpleNamespace(cost=30, budget=60, runs=2, reserve=0)
        size, window = (1920, 1080), SimpleNamespace(hwnd=7)
        native = SimpleNamespace(size=size, hwnd_window=window, target=7)
        for limit, energy, page, used in ((0, 10, 'list', None), (None, 10, 'list', None), (True, 10, 'list', None),
                                          (3, 60, 'list', None), (3, 10, 'portal', None), (3, 10, 'list', 1)):
            now = [0.]
            task = SimpleNamespace(config={} if limit is None else {er.LIMIT: limit}, info_set=Mock(),
                                   sleep=lambda s: now.__setitem__(0, now[0]+s))
            with self.subTest(limit=limit, energy=energy, page=page), patch.object(er, 'refill') as refill, \
                    patch.object(er, 'monotonic', lambda: now[0]):
                er.before_training(task, native, Mock(), lambda: SimpleNamespace(page=page, energy=energy), Mock(), policy)
                self.assertEqual(refill.call_args and refill.call_args.args[-2], used)

    def test_limit_is_shared_when_moving_to_another_dungeon(self):
        """第一个副本补过药却不能直达，换下一个时只能用剩下的额度。"""
        policy = SimpleNamespace(cost=60, budget=240, runs=4, reserve=0)
        window = SimpleNamespace(hwnd=7)
        native = SimpleNamespace(size=(1920, 1080), hwnd_window=window, target=7)

        def refill(*args):
            args[-1].extend(['t']*args[-2])
        for limit, expected in ((1, [1]), (3, [3]), (4, [3, 1])):
            used, calls = [], []
            task = SimpleNamespace(config={er.LIMIT: limit}, info_set=Mock(), sleep=lambda s: None)
            with self.subTest(limit=limit), patch.object(er, 'refill', side_effect=refill) as mock:
                for _ in range(3):  # 每次都像刚打开列表一样，余额不够
                    er.before_training(task, native, Mock(), lambda: SimpleNamespace(page='list', energy=10), Mock(),
                                       policy, used)
                calls = [c.args[-2] for c in mock.call_args_list]
            self.assertEqual((calls, len(used)), (expected, limit))

    def test_potion_counts_once_it_is_pressed_even_if_the_result_is_unknown(self):
        a, b = er.Refill('choose', 10, 10), er.Refill('amount', 10, 10)
        used, views, last, now = [], iter([a, a, b, b]), [None], [0.]

        def read(*_):
            last[0] = next(views, er.Refill())
            return last[0]
        task = SimpleNamespace(sleep=lambda s: now.__setitem__(0, now[0]+s), info_set=Mock())
        journal = Mock(spec=ActionJournal)
        with patch.object(er, 'read', read), patch.object(er, 'monotonic', lambda: now[0]), \
                self.assertRaises(RuntimeError):
            er.refill(task, Mock(), journal, Mock(), Mock(), (1682, 61), 10, 1, used)
        self.assertEqual(len(used), 1)
        journal.mark_uncertain.assert_called_once()

    def test_mismatched_energy_uses_nothing(self):
        a = er.Refill('choose', 10, 30)
        result, journal, clicks = self.run_refill([a, a])
        self.assertIn('未使用', result)
        journal.begin.assert_not_called()
        self.assertEqual(clicks, ['energy_plus'])


if __name__ == '__main__':
    unittest.main()
