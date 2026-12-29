import unittest
from unittest.mock import patch, Mock

from src.daily_flow.battle_mode import classify, switch_mode


class BattleModeTest(unittest.TestCase):
    def test_dropdown_requires_current_and_both_confirmations(self):
        seen = {'title','battle_title','mode_row','classic_current','classic_selected',
                'simple_option','checked_upper','empty_lower','close'}
        def hit(name,*args):
            return (1630,708) if name.removeprefix('settings_') in seen else None
        self.assertEqual(classify(hit), ('pick_simple',(1630,708)))
        for key in ('checked_upper','empty_lower','classic_current','simple_option','classic_selected',
                    'mode_row', 'title', 'close'):
            seen.remove(key)
            self.assertIsNone(classify(hit), key)
            seen.add(key)
        seen.add('simple')
        self.assertIsNone(classify(hit))
        self.assertIsNone(classify(hit, hover=True))

    def test_hovered_option_only_ignores_its_own_ring(self):
        # 光标停到「简化模式」上，整行变亮，右边的空圈认不出。实机因此没有点下去。
        seen = {'title', 'battle_title', 'mode_row', 'classic_current', 'classic_selected', 'simple_option',
                'checked_upper', 'close'}
        def hit(name, *args):
            return (1630, 708) if name.removeprefix('settings_') in seen else None
        self.assertIsNone(classify(hit))
        self.assertEqual(classify(hit, hover=True), ('pick_simple', (1630, 708)))
        for key in sorted(seen):
            seen.remove(key)
            self.assertNotEqual((classify(hit, hover=True) or [''])[0], 'pick_simple', key)
            seen.add(key)

    def test_in_combat_rechecks_label_by_strokes(self):
        # 背景偏亮时右侧「简化模式」的模板分不够，由去掉背景只比笔画的判断补核；其余标志仍须都在。
        seen = {'combat_e_key', 'combat_shift'}
        def hit(name, *args):
            return (1, 1) if name in seen else None
        self.assertIsNone(classify(hit))
        self.assertIsNone(classify(hit, simple=lambda: False))
        self.assertEqual(classify(hit, simple=lambda: True), ('in_combat', None))
        for key in ('combat_e_key', 'combat_shift'):
            seen.remove(key)
            self.assertIsNone(classify(hit, simple=lambda: True), key)
            seen.add(key)

    def test_extra_e_key_only_replaces_a_missed_key(self):
        seen = {'settings_simple_hud', 'combat_shift'}
        hit = lambda name, *args: name in seen
        self.assertIsNone(classify(hit))
        self.assertEqual(classify(hit, e_key=lambda: True), ('in_combat', None))
        for missing in tuple(seen):
            seen.remove(missing)
            self.assertIsNone(classify(hit, e_key=lambda: True), missing)
            seen.add(missing)
        seen.add('combat_e_key')
        self.assertEqual(classify(hit, e_key=self.fail), ('in_combat', None))

    def simulate(self,path,**options):
        actions = []
        screens = iter((p,None) for p in path)
        current = next(screens)
        def send(key, _):
            nonlocal current
            actions.append(key)
            current = next(screens)
        switch_mode(lambda: current, send, lambda t:None, **options)
        return actions

    def test_switch_once_preserve_menu_and_battle(self):
        self.assertEqual(self.simulate(['world','menu','settings','classic','pick_simple','simple','menu']),
                         ['world','menu','settings','classic','pick_simple','simple'])
        self.assertEqual(self.simulate(['menu','settings','simple','menu','world'],return_world=True),
                         ['menu','settings','simple','menu'])
        self.assertEqual(self.simulate(['in_combat'], allow_combat=True), [])
        self.assertEqual(self.simulate(['fold','simple','world']), ['fold','simple'])

    def test_moved_target_or_unknown_never_retries(self):
        send = Mock()
        screens = iter([('classic',(1630,547)),('classic',(1630,547)),('simple',(1846,60))])
        with self.assertRaises(RuntimeError):
            switch_mode(lambda:next(screens),send,lambda t:None)
        send.assert_not_called()
        screens = iter([('pick_simple',(1630,708))]*3)
        now=[0.]
        with patch('src.daily_flow.battle_mode.monotonic',side_effect=lambda:now[0]), self.assertRaises(RuntimeError):
            switch_mode(lambda:next(screens,None),send,lambda t:now.__setitem__(0,now[0]+t))
        send.assert_called_once_with('pick_simple',(1630,708))

    def test_restore_requires_selected_simple_and_unique_classic(self):
        seen = {'title', 'battle_title', 'mode_row', 'simple', 'classic_selected',
                'simple_option', 'checked', 'empty', 'close'}

        def hit(name, *args):
            return (1630, 630) if name.removeprefix('settings_') in seen else None

        self.assertEqual(classify(hit, restore=True), ('pick_classic', (1630, 630)))
        for key in sorted(seen):
            seen.remove(key)
            self.assertIsNone(classify(hit, restore=True))
            seen.add(key)

    def test_restore_only_after_confirmed_change(self):
        changed = Mock()
        self.simulate(['menu', 'simple', 'menu'], changed_to_simple=changed)
        changed.assert_not_called()
        self.simulate(['classic', 'pick_simple', 'simple', 'menu'], changed_to_simple=changed)
        changed.assert_called_once_with()
        path = ['world', 'menu', 'settings', 'open_simple', 'pick_classic', 'close_classic', 'menu', 'world']
        self.assertEqual(self.simulate(path, restore=True), path[:-1])
        for page in ('in_combat', 'open_simple', 'settings'):
            with self.assertRaises(RuntimeError):
                self.simulate([page], restore=True)

    def test_no_attempt_after_takeover_or_window_change(self):
        from src.daily_flow import battle_mode as mode
        from src.daily_flow.window_retry import INTERRUPTIONS
        for identity, stop, motion in ((8, None, False), (7, 'F10', False), (7, None, True)):
            task = Mock(_restore_mode=7, config={mode.RESTORE: True}, paused=False)
            task.executor.exit_event = None
            task.executor.paused = False
            with (patch.object(INTERRUPTIONS, 'hard_stop', stop),
                  patch('src.daily_flow.player_input.PlayerInput') as listener,
                  patch.object(mode, 'ensure_simple') as switch):
                listener.return_value.__enter__.return_value.any_input = motion
                mode.put_back(task, Mock(identity=identity, is_child_session=False), Mock(), Mock())
                mode.put_back(task)
                switch.assert_not_called()
                task.info_set.assert_called_once_with('操作模式', mode.REMINDER)
