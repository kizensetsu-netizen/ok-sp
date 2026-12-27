"""Offline tests for the host-side child-session driver. No real agent or desktop input."""
from contextlib import nullcontext
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from src.config import GAME_CLASS, GAME_EXE, build_config, child_session_config
from src.estate_run import BONUS, ESC, INCOME
from src import child_session_runtime as rt
from tests.child_agent_fakes import FakeAgentClient, WireClient


class TrainingTurnTests(unittest.TestCase):
    def test_jump_while_running_releases_space_before_w_even_on_stop(self):
        from src.daily_flow.modules.marker_walk import jump_forward
        for stop in (False, True):
            adapter, client, _ = make_adapter()
            with self.subTest(stop=stop), patch.object(rt, '_f10_pressed', return_value=False):
                driver = adapter.foreground_input()
                def guard():
                    if stop and 'space' in driver._held_keys:
                        raise RuntimeError('按下 F10')
                def jump():
                    jump_forward(driver, guard, lambda text: None, 25)
                    return True
                with self.assertRaisesRegex(RuntimeError, 'F10') if stop else nullcontext():
                    driver.activity_keys(('w',), 1., guard, release_when=jump)
                self.assertEqual([(cmd, args['key']) for cmd, args in client.calls if cmd in ('key_down', 'key_up')],
                                 [('key_down', 'w'), ('key_down', 'space'), ('key_up', 'space'), ('key_up', 'w')])
                self.assertEqual(client.state['down'], [])
                self.assertFalse(driver._held_keys)

    def test_child_chest_turns_follow_measured_rate(self):
        from src.daily_flow import turn_rate
        driver = SimpleNamespace(size=(1920, 1080))
        with (patch.object(turn_rate, 'TURN', turn_rate.TurnRate()) as rate,
              patch.object(rt, 'turn') as send):
            for gain in (.2, .4, 1, 2, 4.2, 8.4):
                rate.learn(1000, 6.2*gain)
                for direction, angle, divisor in (('right_small', 6.2, 1), ('left_far', -18.6, 4)):
                    with self.subTest(gain=gain, direction=direction):
                        rt.ChildInputBase.training_turn(driver, direction, lambda: None, divisor=divisor)
                        self.assertAlmostEqual(send.call_args.args[1]*rate.value, angle/divisor, delta=.05)


class FakeClient(FakeAgentClient):
    def __init__(self):
        super().__init__()
        self.fail_cmd = None
        self.on_click = None
        self.closed = False

    def call(self, cmd, **kwargs):
        if self.fail_cmd == cmd:
            self.calls.append((cmd, dict(kwargs)))
            raise OSError(f"fake failure in {cmd}")
        reply = super().call(cmd, **kwargs)
        if cmd == "click" and self.on_click and not reply.get("error"):
            self.on_click(cmd, kwargs)
        return reply

    def close(self):
        super().close()
        self.closed = True


class FakeWindow:
    def __init__(self):
        self.hwnd = 0
        self.visible_monitors = []
        self.is_child_session = True


def make_adapter(client=None):
    client = client or FakeClient()
    window = FakeWindow()
    capture = SimpleNamespace(client=client, hwnd_window=window, capture_hwnd=0)
    adapter = rt.ChildSessionAdapter(capture, window, client)
    return adapter, client, window


APPLIED = dict(child_session_config={'resolution': (1920, 1080)}, _active_capture=lambda: 'ChildSession')


@unittest.skipUnless(importlib.util.find_spec("ok"), "需要 ok-script")
class WindowBindingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rt, "_f10_pressed", return_value=False))
        self.addCleanup(rt.INTERRUPTIONS.clear)

    def test_window_changes_after_last_probe(self):
        for field, value in (("hwnd", 202), ("game_pid", 89), ("width", 1280), ("height", 720)):
            with self.subTest(field=field):
                adapter, client, _ = make_adapter()
                driver = adapter.foreground_input()
                driver.send_key_down("w")
                original = client.call

                def call(cmd, **kwargs):
                    if cmd == "click":
                        client.state[field] = value
                    return original(cmd, **kwargs)

                client.call = call
                with self.assertRaisesRegex(rt.InputNotSent, "not sent:"):
                    driver.click_client("activity_hand", (600, 460), lambda: None)
                self.assertEqual(client.landed, ["key_down"])
                self.assertEqual(client.names().count("click"), 1)
                self.assertEqual(client.calls[-1], ("key_up", {"key": "w"}))
                self.assertNotIn("mouse_up", client.names())
                self.assertEqual(client.state["down"], [])
                self.assertFalse(driver.held_names())
                client.state.update(hwnd=101, game_pid=88, width=1920, height=1080)
                with self.assertRaises(RuntimeError):
                    driver.send_key_down("w")
                self.assertEqual(client.landed, ["key_down"])

    def test_bound_commands_land_once_and_release_after_window_change(self):
        adapter, client, _ = make_adapter()
        driver = adapter.foreground_input()
        driver.click_client("activity_hand", (600, 460), lambda: None)
        driver.send_key("esc")
        driver.mouse_down()
        client.state["hwnd"] = 202
        driver.mouse_up()
        self.assertEqual(client.landed, ["click", "key_down", "mouse_down"])
        self.assertEqual(client.calls[-1], ("mouse_up", {"key": "left"}))
        self.assertEqual(client.state["down"], [])
        self.assertEqual([kw.get("expected_window") for cmd, kw in client.calls
                          if cmd in ("move", "click", "key_down", "mouse_down")],
                         [dict(hwnd=101, game_pid=88, width=1920, height=1080)] * 4)

    def test_old_agent_or_missing_probe_confirmation_gets_no_input(self):
        for supported in (None, False, 1):
            with self.subTest(supported=supported):
                adapter, client, _ = make_adapter()
                driver = adapter.foreground_input()
                if supported is None:
                    client.state.pop("window_binding", None)
                else:
                    client.state["window_binding"] = supported
                with self.assertRaises(rt.InputNotSent):
                    driver.send_key_down("w")
                self.assertNotIn("key_down", client.names())

    def test_uncertain_reply_stops_without_repeating_the_press(self):
        for reply in ({}, {"ok": True}, {"ok": False, "window_checked": True},
                      {"ok": True, "window_checked": 1}):
            with self.subTest(reply=reply):
                adapter, client, _ = make_adapter()
                driver = adapter.foreground_input()
                original = client.call

                def call(cmd, **kwargs):
                    result = original(cmd, **kwargs)
                    return reply if cmd == "key_down" else result

                client.call = call
                with self.assertRaises(rt.InputUnclear):
                    driver.send_key_down("w")
                with self.assertRaises(rt.InputNotSent):
                    driver.send_key_down("w")
                self.assertEqual(client.landed, ["key_down"])
                self.assertEqual(client.state["down"], [])


class LauncherClient:
    """只有启动器命令的 agent 客户端；子类实现 call。"""
    def agent_info(self):
        return {"pid": 12, "session": 2}
    def try_call(self, cmd, **kwargs):
        return None if cmd in ("window_info", "ok_clear_stop") else self.call(cmd, **kwargs)


def start_parts(calls):
    """单次发送直接交给 call；等窗口只记录为 stable。两者的行为见 tests/test_child_start.py。"""
    return (patch("src.child_session_transport._send_once", lambda client, identity, cmd, kwargs: client.call(cmd, **kwargs)),
            patch("src.child_session_transport._ready_connection", lambda *args: nullcontext()),
            patch("src.child_start.wait_for_window", lambda *args: calls.append(("stable", {})) or (True, None)))


def fake_manager(config):
    """create_app 用到的设备管理器成员。"""
    dm = SimpleNamespace(child_session_config=config.get("child_session"), interaction=None, capture_method=None,
                         _temp_capture=None, config={"capture": "WGC"}, handler=Mock(), do_start=Mock(),
                         get_exe_path=lambda device: None)
    dm.get_preferred_capture = dm._active_capture = lambda: dm.config["capture"]
    dm._active_interaction = lambda: "地产前台键鼠"
    dm.set_capture = lambda capture: dm.config.update(capture=capture)
    dm.set_interaction = Mock()
    return dm


@unittest.skipIf(sys.platform != "win32", "Windows child-session runtime")
class ChildSessionRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.sleep = patch.object(rt.time, "sleep", return_value=None).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(rt.INTERRUPTIONS.clear)

    def test_opt_in_config_and_default_unchanged(self):
        self.assertNotIn("child_session", build_config("test.exe"))
        cfg = build_config("test.exe", child_session=child_session_config())
        self.assertEqual(cfg["child_session"], {"resolution": (1920, 1080)})
        self.assertFalse(cfg["windows"]["start_exe"])
        for bad in ((1280, 720), (1920,), "1920x1080", (1920, 1080, 1)):
            with self.assertRaises(ValueError):
                child_session_config(bad)
        from src.windows import connect_child_session
        full = connect_child_session()
        self.assertIn("child_session", full)
        self.assertTrue(full["windows"]["start_exe"])
        from src.windows import 地产前台键鼠
        self.assertEqual(full["windows"]["capture_method"], ["WGC"])
        self.assertEqual(full["windows"]["interaction"], [地产前台键鼠])
        self.assertIn(["src.tasks.DailyUnifiedTask", "DailyUnifiedTask"], full["onetime_tasks"])
        self.assertNotIn(["src.tasks.AutoEstateTask", "GameEstateTask"], full["onetime_tasks"])

    def test_child_driver_clicks_mapped_point_with_live_guard(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        self.assertIs(driver.target, window.hwnd)
        driver.size = (1280, 720)
        client.state["width"], client.state["height"] = driver.size
        seen = []
        def guard():
            seen.append(driver.point)
        driver.click_client("activity_hand", (691, 965), guard)
        self.assertEqual(seen[0], None)
        self.assertEqual(seen[-1], (461, 643))
        moves = [kw for cmd, kw in client.calls if cmd == "move"]
        clicks = [kw for cmd, kw in client.calls if cmd == "click"]
        self.assertEqual(moves[-1], {"x": 461, "y": 643, "expected_window": client.window()})
        self.assertEqual(len(clicks), 1)
        self.assertEqual((clicks[0]["x"], clicks[0]["y"], clicks[0]["key"], clicks[0]["down_time"]), (461, 643, "left", .06))
        self.assertEqual(client.state["down"], [])
        self.assertIn(driver, window.visible_monitors)
        adapter.on_destroy()
        self.assertNotIn(driver, window.visible_monitors)
        self.assertTrue(client.closed)

    def test_foreground_identity_and_manual_input_stop_before_any_input(self):
        for field, value, needle in [
                ("foreground", False, "安全停止"), ("match_count", 2, "匹配不唯一"),
                ("target_matches_spec", False, "身份不明"), ("visible", False, "不可见"),
                ("elevated", False, "管理员"), ("width", 1280, "客户区"),
                ("game_exe", "other.exe", "不匹配"), ("title", "Other", "不匹配"),
                ("game_class", "Other", "不匹配")]:
            with self.subTest(field=field):
                adapter, client, window = make_adapter()
                client.state[field] = value
                with self.assertRaisesRegex(RuntimeError, needle):
                    adapter.foreground_input()
                self.assertFalse(any(cmd in ("move", "click", "key_down", "mouse_down") for cmd in client.names()))
                self.assertEqual(window.visible_monitors, [])

    def test_manual_key_mouse_f10_and_agent_error_never_click(self):
        for down, needle in [([69], "手动"), ([81], "手动"), ([2], "手动"), ([0x79], "F10")]:
            with self.subTest(down=down):
                adapter, client, window = make_adapter()
                driver = adapter.foreground_input()
                client.state["down"] = list(down)
                with self.assertRaisesRegex(RuntimeError, needle):
                    driver.click_client("activity_entry", (100, 100), lambda: None)
                self.assertFalse(any(cmd == "click" for cmd in client.names()))
                adapter.on_destroy()
                self.assertNotIn(driver, window.visible_monitors)
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        client.fail_cmd = "click"
        with self.assertRaisesRegex(RuntimeError, "click"):
            driver.click_client("activity_entry", (100, 100), lambda: None)
        self.assertEqual(client.state["down"], [])
        self.assertEqual(driver._held_buttons, set())

    def test_occluded_or_drifted_target_never_clicks(self):
        for field in ("point_clear", "cursor_at_point", "cursor_on_game", "cursor_inside"):
            with self.subTest(field=field):
                adapter, client, window = make_adapter()
                driver = adapter.foreground_input()
                orig_move = client.call
                def fake_call(cmd, **kw):
                    result = orig_move(cmd, **kw)
                    if cmd == "move":
                        client.state[field] = False
                    return result
                client.call = fake_call
                with self.assertRaises(RuntimeError):
                    driver.click_client("activity_entry", (100, 100), lambda: None)
                self.assertFalse(any(cmd == "click" for cmd in client.names()))

    def test_reward_area_whitelist_and_unknown_action_rejected(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        with self.assertRaisesRegex(RuntimeError, "区域"):
            driver.send_reward_point("training_tab", (10, 10), lambda: None)
        with self.assertRaisesRegex(RuntimeError, "不支持"):
            driver.send_reward_point("not_an_action", (500, 500), lambda: None)
        self.assertFalse(any(cmd == "move" for cmd in client.names()))
        driver.send_reward_point("training_tab", (600, 230), lambda: None)
        self.assertEqual(client.names().count("click"), 1)

    def test_failed_key_down_always_releases_and_failure_is_not_swallowed(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        client.fail_cmd = "key_down"
        with self.assertRaisesRegex(RuntimeError, "key_down"):
            driver.send_key("esc", .06)
        self.assertEqual(client.names()[-2:], ["key_down", "key_up"])
        self.assertEqual(driver._held_keys, set())
        self.assertEqual(client.state["down"], [])
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        client.fail_cmd = "mouse_down"
        with self.assertRaisesRegex(RuntimeError, "mouse_down"):
            driver.mouse_down(10, 10, key="left")
        self.assertEqual(client.names()[-2:], ["mouse_down", "mouse_up"])
        self.assertEqual(driver._held_buttons, set())

    def test_hold_key_released_when_guard_stops_or_destroy(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        calls = []
        def guard():
            calls.append(1)
            if len(calls) >= 3:
                raise RuntimeError("暂停")
        with self.assertRaisesRegex(RuntimeError, "暂停"):
            driver.activity_keys(("w",), 5.0, guard, release_when=lambda: False)
        down = [i for i, cmd in enumerate(client.names()) if cmd == "key_down"]
        up = [i for i, cmd in enumerate(client.names()) if cmd == "key_up"]
        self.assertEqual(len(down), 1)
        self.assertGreater(up[0], down[0])
        self.assertEqual(driver._held_keys, set())
        self.assertEqual(client.state["down"], [])
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        driver.send_key_down("w")
        self.assertIn(87, client.state["down"])
        driver.check()
        adapter.on_destroy()
        self.assertEqual(client.state["down"], [])
        with self.assertRaisesRegex(RuntimeError, "关闭"):
            driver.check()

    def test_manual_key_interrupts_hold(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        def guard():
            if "key_down" in client.names():
                client.state["down"].append(69)
        with self.assertRaisesRegex(RuntimeError, "手动"):
            driver.activity_keys(("w",), 5.0, guard, release_when=lambda: False)
        # Only the owned key is released; a manual key that appeared is left alone.
        self.assertEqual(client.state["down"], [69])
        self.assertEqual(client.names().count("key_up"), 1)

    def test_controller_mouse_buttons_and_keyboard_use_agent(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        device, code = driver._key_controller("left")
        device.press(code)
        self.assertEqual(driver._held_buttons, {"left"})
        self.assertIn(1, client.state["down"])
        driver.check()
        with self.assertRaisesRegex(RuntimeError, "已按住"):
            device.press(code)
        device.release(code)
        self.assertEqual(driver._held_buttons, set())
        self.assertEqual(client.state["down"], [])
        kbd, key = driver._key_controller("shift")
        kbd.press(key)
        self.assertEqual(driver._held_keys, {"shift"})
        driver.check()
        kbd.release(key)
        self.assertEqual(client.state["down"], [])
        self.assertFalse(any(cmd in ("press", "release") for cmd in client.names()))

    def test_turn_scroll_and_recenter_validation(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        client.state["cursor_client"] = [960, 540]
        guard = Mock()
        def turned():
            return [kw["dx"] for cmd, kw in client.calls if cmd == "move_relative"]
        self.assertEqual(driver.training_turn("right", guard), "turned")
        self.assertEqual(turned(), [959, 41])
        driver.view_turn(-2400, guard)
        center = {"x": 960, "y": 540, "expected_window": client.window()}
        self.assertEqual(client.calls[-2:], [("move_relative", {"dx": -2400, "dy": 0, "expected_window": client.window()}),
                                             ("move", center)])
        looks = iter((False, True))
        driver.run(("w", "d"), 6, guard, lambda: next(looks))
        self.assertEqual([kw["key"] for cmd, kw in client.calls if cmd == "key_down"], ["w", "d"])
        self.assertEqual(client.state["down"], [])
        client.state["cursor_client"] = [10, 540]
        client.calls.clear()
        self.assertEqual(driver.training_turn("left_far", guard), "turned")
        self.assertEqual(turned(), [-959, -959, -959, -123])
        self.assertEqual([cmd for cmd in client.names() if cmd.startswith("move")], ["move", "move_relative", "move"]*4)
        self.assertTrue(all(kw == center for cmd, kw in client.calls if cmd == "move"))
        client.calls.clear()
        for field, why in (("point_clear", "covered"), ("cursor_at_point", "光标偏移"), ("cursor_on_game", "不在游戏客户区")):
            client.state[field] = False
            with self.assertRaisesRegex(RuntimeError, why):
                driver.training_turn("right", guard)
            client.state[field] = True
        probe = driver._probe
        with patch.object(driver, "_probe", side_effect=lambda x=None, y=None: dict(probe(x, y), point_clear=x == 960)):
            with self.assertRaisesRegex(RuntimeError, "落点被遮挡"):
                driver.training_turn("right", guard)
        self.assertEqual(turned(), [])
        client.state["cursor_client"] = [960, 540]
        driver.training_scroll((1160, 672), guard)
        with self.assertRaisesRegex(RuntimeError, "不重复"):
            driver.training_scroll((1160, 672), guard)
        for bad in ((100, 100), (1160, 672.0), (1200, 672)):
            with self.assertRaises(RuntimeError):
                adapter.foreground_input().training_scroll(bad, guard)

    def test_a_short_step_back_is_allowed_a_long_one_is_not(self):
        adapter, client, _ = make_adapter()
        driver = adapter.foreground_input()
        guard = Mock()
        driver.activity_keys(('s',), .12, guard)
        self.assertEqual([cmd for cmd, _ in client.calls if cmd.startswith('key_')], ['key_down','key_up'])
        self.assertEqual([kw['key'] for cmd, kw in client.calls if cmd.startswith('key_')], ['s','s'])
        client.calls.clear()
        with self.assertRaises(RuntimeError):
            driver.activity_keys(('s',), 1.5, guard)
        self.assertFalse(client.calls)

    def test_same_pid_different_window_blocks_input_before_pointer_moves(self):
        adapter, client, _ = make_adapter()
        driver = adapter.foreground_input()
        client.state.update(hwnd=202, match_hwnds=[202])
        with self.assertRaisesRegex(RuntimeError, '窗口身份'):
            driver.view_turn(500, Mock())
        self.assertNotIn('move', client.names())
        self.assertNotIn('move_relative', client.names())

    def test_estate_lock_written_before_click_and_pending_confirmation(self):
        adapter, client, window = make_adapter()
        driver = adapter.estate_input()
        btn = SimpleNamespace(name=BONUS, center=lambda: (110, 400))
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "pending.txt"
            with patch.object(rt, "LOCK", lock):
                seen = []
                def click(cmd, kw):
                    seen.append(lock.exists() and driver.pending == BONUS)
                client.on_click = click
                driver.send(BONUS, (btn,))
                self.assertEqual(seen, [True])
                self.assertTrue(lock.exists())
                self.assertEqual(driver.pending, BONUS)
                with self.assertRaises(RuntimeError):
                    driver.send(INCOME, (SimpleNamespace(name=INCOME, center=lambda: (330, 110)),))
                with self.assertRaises(RuntimeError):
                    driver.confirmed(INCOME)
                self.assertTrue(lock.exists())
                driver.confirmed(BONUS)
                self.assertFalse(lock.exists())
                self.assertIsNone(driver.pending)
                client.on_click = None
                client.fail_cmd = "click"
                with self.assertRaises(RuntimeError):
                    driver.send(BONUS, (btn,))
                self.assertTrue(lock.exists())
                self.assertEqual(driver.pending, BONUS)
                with self.assertRaisesRegex(RuntimeError, "尚未核验|不再发送输入"):
                    driver.send(BONUS, (btn,))

    def test_existing_lock_blocks_driver_creation(self):
        adapter, client, window = make_adapter()
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "pending.txt"
            lock.write_text("pending", encoding="utf8")
            with patch.object(rt, "LOCK", lock):
                with self.assertRaisesRegex(RuntimeError, "未核实"):
                    adapter.estate_input()
        self.assertFalse(any(cmd in ("move", "key_down", "mouse_down", "click") for cmd in client.names()))

    def test_send_reward_esc_and_receipt_guard(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        guard = Mock()
        driver.send_reward_esc(guard)
        self.assertEqual(client.names()[-2:], ["key_down", "key_up"])
        self.assertEqual([kw["key"] for cmd, kw in client.calls[-2:]], ["esc", "esc"])
        self.assertEqual(guard.call_count, 1)

    def test_host_f10_and_agent_latch_block_actions(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        with patch.object(rt, "_f10_pressed", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "F10"):
                driver.check()
        client.state["safety_stop"] = True
        with self.assertRaisesRegex(RuntimeError, "安全停止"):
            driver.check()
        client.state["safety_stop"] = False
        client.state["down"] = [87, 69]
        with self.assertRaisesRegex(RuntimeError, "手动"):
            driver.click_client("activity_entry", (100, 100), lambda: None)
        self.assertFalse(any(cmd == "click" for cmd in client.names()))

    def test_agent_wrapper_virtual_keys_own_state_and_latch(self):
        from src import child_session_agent as agent
        self.assertEqual(agent._vks_for(None, "w"), {87})
        self.assertEqual(agent._vks_for(None, "shift"), {16, 160})
        class FakeAgent:
            _ok_owned_vk = {87, 160}
            _ok_stop_latch = False
        fake = FakeAgent()
        with patch.object(agent, "_pressed_vks", return_value={87, 160}):
            self.assertEqual(agent._manual_pressed(fake), set())
        with patch.object(agent, "_pressed_vks", return_value={87, 160, 161}):
            self.assertEqual(agent._manual_pressed(fake), {161})
        with patch.object(agent, "_pressed_vks", return_value={87, 0x79}):
            self.assertEqual(agent._manual_pressed(fake), {0x79})
        result = {"exists": True, "foreground": True, "down": []}
        agent._latch_if_unsafe(fake, result)
        self.assertFalse(result["safety_stop"])
        result["foreground"] = False
        agent._latch_if_unsafe(fake, result)
        self.assertTrue(result["safety_stop"])
        result["foreground"] = True
        agent._latch_if_unsafe(fake, result)
        self.assertTrue(result["safety_stop"])

    def test_wgc_worker_persistent_sta_retry_and_close(self):
        from src import child_session_agent as aw
        class Capture:
            reset_once = True
            def __init__(self, fail):
                self.fail = fail
                self.closed = 0
            def do_get_frame_wait(self, timeout):
                if self.fail and Capture.reset_once:
                    Capture.reset_once = False
                    raise RuntimeError("reset")
                return "frame"
            def close(self):
                self.closed += 1
        class Win:
            hwnd = 1
        class Agent:
            window = Win()
            def log(self, message):
                pass
        captures = []
        def factory(window):
            capture = Capture(fail=True)
            captures.append(capture)
            return capture
        worker = aw._WgcCaptureWorker(Agent(), capture_factory=factory)
        with patch.object(aw, "_init_sta_apartment", return_value=lambda: None):
            try:
                self.assertEqual(worker.capture_frame(), "frame")
                self.assertEqual(worker.capture_frame(), "frame")
                self.assertEqual(len(captures), 2)
                self.assertEqual([c.closed for c in captures], [1, 0])
            finally:
                worker.close()
        self.assertEqual(captures[-1].closed, 1)
        with patch.object(aw, "_init_sta_apartment", return_value=lambda: None):
            self.assertIsNone(worker.capture_frame())

    def test_title_entry_recognizes_only_announcement_title_screen(self):
        import numpy as np
        frame = np.full((1080, 1920, 3), 60, np.uint8)
        frame[300:500, :, 0] = 110
        def box(name, x, y, width, height):
            return SimpleNamespace(name=name, x=x, y=y, width=width, height=height)
        class Task:
            executor = None
            def __init__(self, boxes): self.boxes = boxes
            def ocr(self, **kwargs): return self.boxes
        # Exact OCR output observed on the real post-launch screenshot.
        real_boxes = [
            box('公告', 1832, 256, 50, 32), box('设置', 1832, 357, 50, 30),
            box('白银之城', 737, 424, 420, 146), box('登出', 1827, 452, 56, 37),
            box('修复', 1830, 556, 52, 32),
            box('批准文号:国新出审(2025)2489号出版物号:ISBN978-7-498-16063-8', 686, 985, 544, 20),
            box('退出', 1830, 981, 52, 30),
            box('著作权人:上海乐元素世界科技有限公司出版单位:上海双盟网络科技有限公司', 656, 1009, 606, 19),
        ]
        self.assertTrue(rt._title_entry_snapshot(frame, Task(real_boxes)))
        # Black/loading frames, gameplay-looking frames, and weak partial OCR never match.
        self.assertFalse(rt._title_entry_snapshot(np.zeros((1080, 1920, 3), np.uint8), Task(real_boxes)))
        self.assertFalse(rt._title_entry_snapshot(None, Task(real_boxes)))
        self.assertFalse(rt._title_entry_snapshot(frame, Task([])))
        self.assertFalse(rt._title_entry_snapshot(frame, Task([box('主界面', 300, 300, 100, 30)])))
        self.assertFalse(rt._title_entry_snapshot(frame, Task([box('白银之城', 737, 424, 420, 146)])))
        self.assertFalse(rt._title_entry_snapshot(frame, Task([box('适龄提示', 1800, 90, 80, 30)])))
        self.assertFalse(rt._title_entry_snapshot(frame, Task([box('批准文号', 686, 985, 300, 20)])))
        # Real UI OCR failures fail closed (no click).
        class Broken:
            executor = None
            def ocr(self, **kwargs): raise RuntimeError('ocr unavailable')
        self.assertFalse(rt._title_entry_snapshot(frame, Broken()))
        # Guard failures and missing right-edge menu buttons never fall through to a click.
        class GuardError(Task):
            def ocr(self, **kwargs):
                raise AssertionError('must not OCR after an ambiguous gameplay guard')
        task = GuardError(real_boxes)
        task.executor = SimpleNamespace(feature_set=SimpleNamespace())
        with patch('src.daily_flow.template_match.unique_hit', side_effect=RuntimeError('ambiguous')):
            self.assertFalse(rt._title_entry_snapshot(frame, task))
        partial = [box('公告', 1832, 256, 50, 32), box('别处文字', 200, 200, 100, 30),
                   box('白银之城', 737, 424, 420, 146),
                   box('著作权人:上海乐元素世界科技有限公司', 656, 1009, 606, 19),
                   box('底部文字', 100, 950, 100, 20), box('其他文字', 100, 980, 100, 20)]
        self.assertFalse(rt._title_entry_snapshot(frame, Task(partial)))
        # Unknown dimensions are rejected before OCR.
        self.assertFalse(rt._title_entry_snapshot(np.zeros((720, 1280, 3), np.uint8), Task(real_boxes)))
        # Any positively recognized gameplay HUD suppresses a title click, even if title text was also present.
        task = Task(real_boxes)
        task.executor = SimpleNamespace(feature_set=SimpleNamespace())
        with patch("src.daily_flow.template_match.unique_hit", return_value=SimpleNamespace(x=1, y=1)) as find:
            self.assertFalse(rt._title_entry_snapshot(frame, task))
        self.assertTrue(find.called)

    @staticmethod
    def _foreground_task():
        class DailyUnifiedTask:
            __module__ = 'src.tasks.DailyUnifiedTask'
        class ActivityTask:
            __module__ = 'src.tasks.ActivityTask'
        class AutoEstateTask:
            __module__ = 'src.tasks.AutoEstateTask'
        class GameEstateTask:
            __module__ = 'src.tasks.AutoEstateTask'
        class PreviewTask:
            __module__ = 'src.tasks.PreviewTask'
        return DailyUnifiedTask, ActivityTask, AutoEstateTask, GameEstateTask, PreviewTask

    def test_title_entry_only_for_foreground_game_tasks(self):
        daily, activity, standalone, game_estate, preview = self._foreground_task()
        self.assertTrue(rt._task_needs_title_entry(daily()))
        self.assertTrue(rt._task_needs_title_entry(activity()))
        self.assertTrue(rt._task_needs_title_entry(game_estate()))
        self.assertFalse(rt._task_needs_title_entry(standalone()))
        self.assertFalse(rt._task_needs_title_entry(preview()))
        self.assertFalse(rt._task_needs_title_entry(None))

    def test_executor_prepare_hook_runs_title_entry_only_for_child_session(self):
        seen = []
        def original(executor, is_trigger_task):
            seen.append(('prepare', is_trigger_task, executor.current_task))
            return 'prepared'
        wrapped = rt._wrap_prepare_task_for_run(original)
        run, listener = Mock(), Mock()
        task = SimpleNamespace(run=run)
        child = rt.ChildSessionAdapter.__new__(rt.ChildSessionAdapter)
        executor = SimpleNamespace(current_task=task, interaction=child)
        self.enterContext(patch('src.child_start._listen_f10', return_value=listener))
        with patch('src.child_title.ensure_title_entered', return_value=True) as enter:
            self.assertEqual(wrapped(executor, False), 'prepared')
            enter.assert_called_once_with(child, task, ANY)
            # on_run preparation happened before the title-screen check.
            self.assertIs(seen[-1][1], False)
            # 准备结束后继续监听 F10；任务结束时恢复原来的 run，并只关闭一次监听。
            self.assertIsNot(task.run, run)
            listener.stop.assert_not_called()
            executor._ok_run_handover.close()
            executor._ok_run_handover.close()
            self.assertIs(task.run, run)
            listener.stop.assert_called_once_with()
            run.assert_not_called()
            enter.reset_mock()
            self.assertEqual(wrapped(executor, True), 'prepared')
            enter.assert_not_called()
        self.assertEqual([item[:2] for item in seen], [('prepare', False), ('prepare', True)])
        plain = SimpleNamespace(current_task=task, interaction=object())
        with patch('src.child_title.ensure_title_entered') as enter:
            self.assertEqual(wrapped(plain, False), 'prepared')
            enter.assert_not_called()
        with patch('src.child_title.ensure_title_entered') as enter:
            self.assertEqual(wrapped(SimpleNamespace(current_task=None, interaction=child), False), 'prepared')
            enter.assert_not_called()

    def test_agent_install_honors_custom_state_dir_with_host(self):
        import json, os, subprocess
        from src import child_session_paths as paths
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'project'; (project / 'src').mkdir(parents=True)
            # Isolate the default project-local state dir so this test cannot
            # observe leftover files from another run in the real checkout.
            source = Path(__file__).resolve().parents[1]
            (project / 'src' / '__init__.py').write_text('', encoding='utf8')
            for name in ('child_session_agent.py', 'child_session_paths.py', 'launcher_readonly.py'):
                (project / 'src' / name).write_bytes((source / 'src' / name).read_bytes())
            override = Path(tmp) / 'custom state dir'
            env = dict(os.environ)
            env[paths.ENV_NAME] = str(override)
            # The agent must run the real _install() path in a clean process, not
            # merely share the host's in-process protocol patch. Host expected
            # path is computed with the same environment contract.
            script = (
                'import json, os, sys; '
                'project = sys.argv[1]; '
                'sys.path.insert(0, project); os.chdir(project); '
                'from src import child_session_agent as aw; aw._PATCHED = False; aw._install(); '
                'from ok.child_session import protocol; '
                'print(json.dumps({"dir": protocol.state_dir(), '
                '"agent": protocol.agent_file(project), "config": protocol.config_file(project)}))'
            )
            child_env = dict(env); child_env['PYTHONPATH'] = str(project)
            proc = subprocess.run([sys.executable, '-X', 'utf8', '-c', script, str(project)],
                                  cwd=str(project), env=child_env, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            lines = [line for line in proc.stdout.splitlines() if line.startswith('{')]
            self.assertTrue(lines, proc.stdout[-2000:])
            agent_paths = json.loads(lines[-1])
            from ok.child_session import protocol
            old = protocol.state_dir
            try:
                with patch.dict(os.environ, {paths.ENV_NAME: str(override)}):
                    host_dir = Path(paths.configure(str(project)))
                    self.assertEqual(host_dir, override)
                    self.assertEqual(Path(agent_paths['dir']), host_dir)
                    self.assertEqual(Path(agent_paths['agent']).parent, host_dir)
                    self.assertEqual(Path(agent_paths['config']).parent, host_dir)
                    self.assertEqual(Path(protocol.agent_file(str(project))), Path(agent_paths['agent']))
                    self.assertEqual(Path(protocol.config_file(str(project))), Path(agent_paths['config']))
                    # The default project-local dir must not have been used.
                    self.assertFalse((project / paths.DIR_NAME).exists())
            finally:
                protocol.state_dir = old

    def test_child_session_state_dir_is_project_local_and_env_overridable(self):
        from src import child_session_paths as paths
        from ok.child_session import protocol
        old = protocol.state_dir
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "project"
                root.mkdir()
                target = paths.configure(str(root))
                self.assertEqual(Path(target), root / paths.DIR_NAME)
                self.assertEqual(Path(protocol.agent_file(str(root))).parent, Path(target))
                with patch.dict("os.environ", {paths.ENV_NAME: str(Path(tmp) / "env-state")}):
                    target2 = paths.configure(str(root))
                    self.assertEqual(Path(target2), Path(tmp) / "env-state")
                    self.assertEqual(Path(protocol.agent_file(str(root))).parent, Path(target2))
        finally:
            protocol.state_dir = old

    def test_find_launcher_from_game_tree_and_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "app" / "SilverPalace" / "Binaries" / "Win64"
            game_dir.mkdir(parents=True)
            game = game_dir / GAME_EXE
            game.write_bytes(b"")
            launcher_dir = root / "app" / "1.2.8"
            launcher_dir.mkdir()
            launcher = launcher_dir / "SilverPalaceLauncherCN.exe"
            launcher.write_bytes(b"")
            self.assertEqual(Path(rt.find_launcher(str(game), env={})), launcher)
            explicit = root / "Launcher.exe"
            explicit.write_bytes(b"")
            self.assertEqual(Path(rt.find_launcher(str(game), env={rt.LAUNCHER_ENV: str(explicit)})), explicit)
            bad = root / "notepad.exe"
            bad.write_bytes(b"")
            with self.assertRaises(RuntimeError):
                rt.find_launcher(str(game), env={rt.LAUNCHER_ENV: str(bad)})
            with tempfile.TemporaryDirectory() as empty_tmp:
                self.assertIsNone(rt.find_launcher(str(Path(empty_tmp) / "missing.exe"), env={}))
            self.assertIsNone(rt.find_launcher("", env={}))

    def test_launcher_start_flow_launches_waits_and_clicks_only_when_startable(self):
        calls = []
        for mocker in start_parts(calls):
            self.enterContext(mocker)
        class Client(LauncherClient):
            def __init__(self, infos):
                self.infos = list(infos)
                self.calls = calls
            def call(self, cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd == "launcher_info":
                    return self.infos.pop(0) if len(self.infos) > 1 else self.infos[0]
                if cmd == "launch":
                    return {"ok": True}
                if cmd == "launcher_start":
                    return {"ok": True, "invoked": True, "point": [1427, 738]}
                raise AssertionError(cmd)
        class Controller:
            start_timeout = 5
            exit_event = __import__("threading").Event()
            def _cancelled(self):
                return False
            def tr(self, m):
                return m
        device = {"device": "windows"}
        dm = SimpleNamespace(
            **APPLIED, get_exe_path=lambda d: "D:/Game/Silver Palace/SilverPalace/Binaries/Win64/" + GAME_EXE,
            do_refresh=lambda refresh: None,
            hwnd_window=SimpleNamespace(exists=True),
        )
        startable = {"ok": True, "launcher_found": True, "startable": True,
                     "status": "开始游戏", "invoked": False}
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp) / "SilverPalaceLauncherCN.exe"
            launcher.write_bytes(b"")
            self.enterContext(patch.object(rt, "find_launcher", return_value=str(launcher)))
            self.enterContext(patch.object(rt.time, "monotonic", side_effect=lambda: 100.0))
            self.enterContext(patch.object(rt.time, "sleep", return_value=None))
            import ok.core.events as events
            emitted = []
            self.enterContext(patch.object(events.communicate.starting_emulator, "emit",
                                           side_effect=lambda *a: emitted.append(a)))
            self.enterContext(patch("ok.og", SimpleNamespace(device_manager=dm)))
            # Not found -> launch launcher, then wait until startable, then click.
            client = Client([{"ok": True, "launcher_found": False}, startable])
            self.assertTrue(rt.start_game_via_launcher(Controller(), client, device))
            self.assertEqual([c[0] for c in calls], ["launcher_info", "launch", "launcher_info", "launcher_start", "stable"])
            self.assertEqual(calls[1][1]["path"], str(launcher))
            # Already idle -> no duplicate launcher launch; click once.
            calls.clear(); vars(dm).pop('_ok_game_start', None)  # 与上一次启动无关
            client = Client([startable])
            self.assertTrue(rt.start_game_via_launcher(Controller(), client, device))
            self.assertEqual([c[0] for c in calls], ["launcher_info", "launcher_start", "stable"])
            # Running -> never clicks start, proceeds to wait for existing game window.
            calls.clear(); vars(dm).pop('_ok_game_start', None)  # 与上一次启动无关
            running = {"ok": True, "launcher_found": True, "startable": False, "status": "游戏运行中", "invoked": False}
            client = Client([running])
            self.assertTrue(rt.start_game_via_launcher(Controller(), client, device))
            self.assertEqual([c[0] for c in calls], ["launcher_info", "stable"])
            # Covered/foreground refusal -> false, no stable wait.
            calls.clear(); vars(dm).pop('_ok_game_start', None)  # 与上一次启动无关
            refused = {"ok": True, "launcher_found": True, "startable": True, "status": "开始游戏", "invoked": False}
            class Refuse(Client):
                def call(self, cmd, **kwargs):
                    calls.append((cmd, kwargs))
                    if cmd == "launcher_info": return refused
                    if cmd == "launcher_start": return {"ok": True, "invoked": False, "reason": "launcher window is not in front"}
                    return {"ok": True}
            self.assertFalse(rt.start_game_via_launcher(Controller(), Refuse([refused]), device))
            self.assertNotIn("stable", [c[0] for c in calls])

    def test_launcher_start_flow_never_clicks_while_running_or_when_unavailable(self):
        calls = []
        clock = [0.0]
        def tick(seconds=0):
            clock[0] += seconds
        for mocker in start_parts(calls):
            self.enterContext(mocker)
        class Client(LauncherClient):
            def __init__(self, reply):
                self.reply = reply
            def call(self, cmd, **kwargs):
                calls.append((cmd, kwargs))
                if cmd == "launcher_info":
                    return self.reply
                if cmd == "launcher_start":
                    return {"ok": True, "invoked": False, "reason": "busy"}
                raise AssertionError(cmd)
        class Controller:
            start_timeout = 60
            exit_event = __import__("threading").Event()
            def _cancelled(self): return False
            def tr(self, m): return m
        device = {"device": "windows"}
        dm = SimpleNamespace(**APPLIED, get_exe_path=lambda d: "D:/Game/SilverPalace/" + GAME_EXE,
                             do_refresh=lambda refresh: None,
                             hwnd_window=SimpleNamespace(exists=True))
        with patch.object(rt, "find_launcher", return_value="D:/Game/Launcher.exe"), \
             patch("ok.og", SimpleNamespace(device_manager=dm)), \
             patch.object(rt.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(rt.time, "sleep", side_effect=tick):
            import ok.core.events as events
            emitted = []
            with patch.object(events.communicate.starting_emulator, "emit", side_effect=lambda *a: emitted.append(a)):
                clock[0] = 0.0
                # Running game: no launcher_start command, still wait for the actual game window.
                calls.clear()
                running = {"ok": True, "launcher_found": True, "startable": False, "status": "游戏运行中"}
                self.assertTrue(rt.start_game_via_launcher(Controller(), Client(running), device))
                self.assertEqual([c[0] for c in calls], ["launcher_info", "stable"])
                # Busy/not-startable: bounded wait expires, error is reported, no click.
                calls.clear()
                busy = {"ok": True, "launcher_found": True, "startable": False, "status": "正在更新"}
                self.assertFalse(rt.start_game_via_launcher(Controller(), Client(busy), device))
                self.assertTrue(calls and all(c[0] == "launcher_info" for c in calls))
                self.assertGreater(len(calls), 1)
                self.assertTrue(any("尚未就绪" in str(a[1]) for a in emitted))
                # Launcher missing and cannot be launched: report and do not wait for game.
                calls.clear()
                class Down(Client):
                    def call(self, cmd, **kwargs):
                        calls.append((cmd, kwargs))
                        if cmd == "launcher_info": return {"ok": False, "launcher_found": False}
                        if cmd == "launch": return {"ok": True}
                        return {"ok": True}
                self.assertFalse(rt.start_game_via_launcher(Controller(), Down({}), device))
                self.assertEqual(calls[0][0], "launcher_info")
                self.assertEqual(calls[1][0], "launch")
                self.assertTrue(all(c[0] in ("launcher_info", "launch") for c in calls))
                self.assertTrue(any("未就绪" in str(a[1]) for a in emitted))

    def test_start_controller_wrapper_extends_timeout_restores_it_and_delegates(self):
        seen = []
        def original(controller, device, initial_refresh_done):
            seen.append((controller.start_timeout, device, initial_refresh_done))
            return True
        wrapped = rt._wrap_start_child_session(original)
        class Client:
            def __init__(self, ping):
                self.ping = ping
            def try_call(self, cmd):
                self.assert_cmd = cmd
                return {"ok": True} if self.ping else None
            def wait_until_reachable(self, *args):
                self.ping = True
                return True
        class Controller:
            start_timeout = 60
            exit_event = __import__("threading").Event()
            def _cancelled(self): return False
            def _wait_until_device_ready(self): return True
            def tr(self, m): return m
        for exists, ping, launcher_ok, expected_original, expected_launcher in [
                (False, True, True, True, 1),
                (False, True, False, False, 1),
                (True, True, False, True, 0),
                (False, False, True, True, 1)]:
            with self.subTest(exists=exists, ping=ping, launcher_ok=launcher_ok):
                seen.clear()
                launches = []
                client = Client(ping)
                dm = SimpleNamespace(
                    child_session_client=lambda: client,
                    do_refresh=lambda refresh: None,
                    hwnd_window=SimpleNamespace(exists=exists))
                controller = Controller()
                def fake_launch(c, cl, device):
                    launches.append(c.start_timeout)
                    return launcher_ok
                with patch("ok.og", SimpleNamespace(device_manager=dm)), \
                     patch.object(rt, "start_game_via_launcher", fake_launch), \
                     patch("src.child_start._listen_f10", return_value=None), \
                     patch.object(rt, "request_entry") as entry:
                    result = wrapped(controller, {"device": "windows"}, True)
                self.assertEqual(result, expected_original)
                self.assertEqual(entry.call_count, 1 if expected_launcher and expected_original else 0)
                self.assertEqual(len(launches), expected_launcher)
                self.assertEqual(len(seen), 1 if expected_original else 0)
                if launches:
                    self.assertGreaterEqual(launches[0], rt.CHILD_START_TIMEOUT)
                if seen:
                    self.assertGreaterEqual(seen[0][0], rt.CHILD_START_TIMEOUT)
                self.assertEqual(controller.start_timeout, 60)

    def test_auto_start_game_once_after_ready_child_session_and_skip_other_states(self):
        import threading as _threading
        rt.install()
        spawned = []
        class FakeThread:
            def __init__(self, target=None, name=None, daemon=None):
                self.target = target
                self.name = name
                self.daemon = daemon
                self._alive = False
            def start(self):
                spawned.append(self)
            def is_alive(self):
                return self._alive
        class Client:
            pass
        class DM:
            def __init__(self):
                self.client = Client()
                self.device = {'device': 'windows'}
            def get_preferred_device(self): return self.device
            def get_exe_path(self, device): return 'D:/Game/' + GAME_EXE
            def child_session_client(self): return self.client
            child_session_config = {'resolution': (1920, 1080)}
            capture = 'ChildSession'
            def _active_capture(self): return self.capture
        class Controller:
            starting = False
        class Tab:
            _disposed = False
            _starting = False
            _agent_ready = True
            settings = {}
            _ok_user_connect = True
            _ok_consent_generation = None
            _launch_generation = None
            def __init__(self):
                self.view = SimpleNamespace(is_connected=True)
                self.device_manager = DM()
        status = {'session': 31, 'agent': {'exists': False, 'elevated': True}}
        tab = Tab(); tab._status = status
        fake_og = SimpleNamespace(app=SimpleNamespace(start_controller=Controller()), device_manager=tab.device_manager)
        with patch('ok.og', fake_og), patch.object(rt.threading, 'Thread', FakeThread):
            self.assertTrue(rt.maybe_auto_start_child_game(tab, status))
            self.assertEqual(len(spawned), 1)
            self.assertEqual(spawned[0].name, 'ChildSessionAutoGame-31')
            self.assertTrue(tab._ok_autostart_running)
            # One launch per session while the worker runs.
            self.assertFalse(rt.maybe_auto_start_child_game(tab, status))
            self.assertEqual(len(spawned), 1)
            # Still never twice even if the previous worker stopped for this session.
            tab._ok_autostart_running = False
            self.assertFalse(rt.maybe_auto_start_child_game(tab, status))
        # Other conditions never spawn.
        for mutate in (
                lambda t, s: setattr(t, '_disposed', True),
                lambda t, s: setattr(t, '_starting', True),
                lambda t, s: setattr(t, '_agent_ready', False),
                lambda t, s: setattr(t.view, 'is_connected', False),
                lambda t, s: setattr(t, '_status', {}),
                lambda t, s: setattr(t, 'settings', {'auto_start_game': False}),
                lambda t, s: s['agent'].update({'exists': True}),
                lambda t, s: s.update({'session': None}),
                lambda t, s: setattr(t, '_ok_autostart_session', 31)):
            t = Tab(); st = {'session': 31, 'agent': {'exists': False}}; t._status = st
            mutate(t, st)
            spawned.clear()
            with patch('ok.og', fake_og), patch.object(rt.threading, 'Thread', FakeThread):
                self.assertFalse(rt.maybe_auto_start_child_game(t, st))
            self.assertEqual(spawned, [])
        # While the host window is in use nothing is launched; switching back starts the game.
        t = Tab(); st = {'session': 31, 'agent': {'exists': False}}; t._status = st
        t.device_manager.capture = 'WGC'
        spawned.clear()
        with patch('ok.og', fake_og), patch.object(rt.threading, 'Thread', FakeThread):
            self.assertFalse(rt.maybe_auto_start_child_game(t, st))
            t.device_manager.capture = 'ChildSession'
            self.assertTrue(rt.maybe_auto_start_child_game(t, st))
        # Explicit StartController launch in progress: defer to it.
        t = Tab(); st = {'session': 32, 'agent': {'exists': False}}; t._status = st
        spawned.clear()
        with patch('ok.og', SimpleNamespace(app=SimpleNamespace(start_controller=SimpleNamespace(starting=True)), device_manager=t.device_manager)), patch.object(rt.threading, 'Thread', FakeThread):
            self.assertFalse(rt.maybe_auto_start_child_game(t, st))
        self.assertEqual(spawned, [])
        # Worker uses a silent controller so it never overwrites an explicit launch progress message.
        class EndController:
            _ok_silent_start = True
            exit_event = _threading.Event()
            start_timeout = 5
            def _cancelled(self): return False
            def tr(self, m): return m
        emitted = []
        calls = []
        class C(LauncherClient):
            def call(self, cmd, **kw):
                calls.append(cmd)
                if cmd == 'launcher_info':
                    return {'ok': True, 'launcher_found': True, 'startable': True, 'status': '开始游戏'}
                if cmd == 'launcher_start':
                    return {'ok': True, 'invoked': True, 'point': [10, 10]}
                raise AssertionError(cmd)
        import ok.core.events as events
        with patch.object(rt, 'find_launcher', return_value='D:/Game/Launcher.exe'), \
             patch.object(rt, 'start_game_via_launcher', wraps=rt.start_game_via_launcher), \
             patch('ok.og', SimpleNamespace(device_manager=SimpleNamespace(**APPLIED, get_exe_path=lambda d: 'D:/Game/' + GAME_EXE))), \
             patch.object(rt.time, 'monotonic', return_value=0.0), \
             start_parts([])[0], start_parts([])[1], start_parts([])[2], \
             patch.object(events.communicate.starting_emulator, 'emit', side_effect=lambda *a: emitted.append(a)):
            self.assertTrue(rt.start_game_via_launcher(EndController(), C(), {'device': 'windows'}))
        self.assertEqual(calls, ['launcher_info', 'launcher_start'])
        self.assertEqual(emitted, [])

    def test_child_session_startup_is_manual_not_automatic(self):
        rt.install()
        from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
        # app launch / periodic refresh: never auto sign in a child session.
        tab = ChildSessionTab.__new__(ChildSessionTab)
        tab._disposed = False; tab._auto_start_checked = False; tab._starting = False
        tab.view = SimpleNamespace(is_connected=False)
        tab.window = lambda: SimpleNamespace()
        tab.settings = {'auto_connect': True}
        tab._launch_generation = 0
        tab.device_manager = SimpleNamespace(
            get_preferred_device=lambda: {'device': 'windows'},
            uses_child_session=lambda: True, child_session_config={'resolution': (1920, 1080)},
            _active_capture=lambda: 'ChildSession',
            get_exe_path=lambda d: 'D:/Game/' + GAME_EXE,
            child_session_client=lambda: SimpleNamespace())
        tab.start_session = Mock(side_effect=AssertionError('must not auto start'))
        tab._maybe_auto_start()
        self.assertTrue(tab._auto_start_checked)
        tab.start_session.assert_not_called()
        self.assertFalse(getattr(tab, '_ok_user_connect', False))
        # A connected ChildSession page still cannot start the game without explicit user/task consent.
        status = {'session': 44, 'agent': {'exists': False}}
        tab._status = status; tab._agent_ready = True; tab.view.is_connected = True
        with patch('ok.og', SimpleNamespace(app=SimpleNamespace(start_controller=SimpleNamespace(starting=False)), device_manager=None)), patch.object(rt.threading, 'Thread') as thread:
            tab.device_manager.get_exe_path = lambda d: 'D:/Game/' + GAME_EXE
            self.assertFalse(rt.maybe_auto_start_child_game(tab, status))
            thread.assert_not_called()
        # Explicit Child Session page connect gives consent for the current launch generation only.
        tab._launch_generation = 7; tab._ok_user_connect = True; tab._ok_consent_generation = 7
        with patch('ok.og', SimpleNamespace(app=SimpleNamespace(start_controller=SimpleNamespace(starting=False)), device_manager=None)), patch.object(rt.threading, 'Thread') as thread:
            self.assertTrue(rt.maybe_auto_start_child_game(tab, status))
            self.assertEqual(thread.call_args.kwargs['name'], 'ChildSessionAutoGame-44')
            # The consent is consumed: a later reconnect/new status in another generation cannot reuse it.
            tab._ok_autostart_session = None; tab._ok_autostart_running = False
            tab._launch_generation = 8; status['session'] = 45
            self.assertFalse(rt.maybe_auto_start_child_game(tab, status))
            self.assertEqual(thread.call_count, 1)
        # Explicit task-start signal is consent for the next ready status only.
        tab._ok_explicit_task_start = True; tab._ok_user_connect = False; tab._ok_consent_generation = None
        status['agent'] = {'exists': False}
        with patch('ok.og', SimpleNamespace(app=SimpleNamespace(start_controller=SimpleNamespace(starting=False)), device_manager=None)), patch.object(rt.threading, 'Thread') as thread:
            self.assertTrue(rt.maybe_auto_start_child_game(tab, status))
            self.assertFalse(tab._ok_explicit_task_start)
        # User can disable automatic game launch after manual page connect.
        tab._ok_user_connect = True; tab._ok_consent_generation = tab._launch_generation; tab._ok_autostart_session = None; tab._ok_autostart_running = False; tab.settings = {'auto_start_game': False}; status['session'] = 46
        with patch('ok.og', SimpleNamespace(app=SimpleNamespace(start_controller=SimpleNamespace(starting=False)), device_manager=None)), patch.object(rt.threading, 'Thread') as thread:
            self.assertFalse(rt.maybe_auto_start_child_game(tab, status))
            thread.assert_not_called()
        # Calling the installed explicit Start/Stop hooks records consent for the
        # actual new launch generation and clears it on Stop or a disconnect.
        class FakeTab:
            _error_toast = None; _startup_guard = None; _asking_password = False
            _used_saved_password = False; _tried_passwordless = False; _logged_in = False
            settings_group = SimpleNamespace(setVisible=lambda visible: None)
            windows_config = {}; project = 'D:/Game/project'; resolution = (1920, 1080)
            _ok_explicit_task_start = False
            def __init__(self):
                self._launch_generation = 3; self._starting = False
                self._ok_user_connect = False; self._ok_consent_generation = None
                self.view = SimpleNamespace(is_connected=False, connect_session=Mock())
                self.device_manager = SimpleNamespace(mark_child_session_started=Mock())
                self.settings = {'view_only': True}
            def window(self): return SimpleNamespace()
            def _clear_error_toast(self): self._error_toast = None
            def _release_startup_guard(self): self._startup_guard = None
            def forget_password(self): pass
            def _release_audio(self): pass
            def refresh(self): pass
        tab2 = FakeTab()
        # Upstream start_session increments the launch generation and asks the view
        # to connect. The wrapper records consent against that actual new generation.
        with patch('ok.ui.qt.child_session.child_session_tab.win_api.is_enabled', return_value=True), \
             patch('ok.ui.qt.child_session.child_session_tab.host.sync_agent_config', return_value=None), \
             patch('ok.ui.qt.child_session.child_session_tab.host.remove_autostart', return_value=None), \
             patch('ok.ui.qt.child_session.child_session_tab.credentials.load_for_connect', return_value=(None, None)), \
             patch('ok.ui.qt.child_session.child_session_tab.host.StartupAppsLogonGuard', return_value=SimpleNamespace(restore=lambda: None)):
            ChildSessionTab.start_session(tab2)
            self.assertTrue(tab2._ok_user_connect)
            self.assertEqual(tab2._ok_consent_generation, tab2._launch_generation)
            self.assertEqual(tab2._launch_generation, 4)
            tab2.view.connect_session.assert_called_once()
        # Disconnect clears both flags and consent generation; no automatic reconnect.
        with patch('ok.ui.qt.child_session.child_session_tab._ensure_own_audio_muted', return_value=None), \
             patch('ok.ui.qt.child_session.child_session_tab.show_toast', return_value=None):
            ChildSessionTab._on_disconnected(tab2, 0)
        self.assertFalse(tab2._ok_user_connect)
        self.assertIsNone(tab2._ok_consent_generation)
        # Starting a task is explicit consent; the installed upstream signal wrapper
        # marks it and delegates to _on_start_requested (which calls start_session).
        tab3 = ChildSessionTab.__new__(ChildSessionTab)
        tab3._ok_explicit_task_start = False
        tab3.view = SimpleNamespace(is_connected=False)
        started = []
        tab3.start_session = lambda: started.append(True)
        ChildSessionTab._on_start_requested(tab3)
        self.assertTrue(tab3._ok_explicit_task_start)
        self.assertEqual(started, [True])
        # Clicking the toggle while already connected goes to upstream stop (not a new start).
        tab4 = FakeTab(); tab4._ok_user_connect = True; tab4._ok_consent_generation = 4; tab4._launch_generation = 4
        tab4.view.is_connected = True
        stopped = []
        tab4.stop_session = lambda: stopped.append(True)
        ChildSessionTab.toggle_session(tab4)
        self.assertEqual(stopped, [True])
        self.assertFalse(tab4._ok_user_connect)
        self.assertIsNone(tab4._ok_consent_generation)
        # The project page is a subclass; the framework class itself is left alone.
        native = ChildSessionTab.__base__
        self.assertEqual(native.__module__, "ok.ui.qt.child_session.child_session_tab")
        for name in ("start_session", "toggle_session", "_maybe_auto_start",
                     "_on_start_requested", "_on_disconnected", "_apply_status"):
            self.assertIsNot(getattr(ChildSessionTab, name), getattr(native, name))

    def test_launcher_window_discovery_requires_one_verified_visible_launcher(self):
        from src import child_session_agent as aw
        windows = {1: (True, 'Qt693QWindowOwnDCIcon', '白银之城'),
                   2: (True, 'Qt693QWindowOwnDCIcon', '白银之城 - 其他'),
                   3: (False, 'Qt693QWindowOwnDCIcon', '白银之城'),
                   4: (True, 'OtherClass', '白银之城')}
        def enum(callback, _):
            for hwnd in windows: callback(hwnd, None)
        gui = SimpleNamespace(EnumWindows=enum,
                              IsWindowVisible=lambda h: windows[h][0],
                              GetClassName=lambda h: windows[h][1],
                              GetWindowText=lambda h: windows[h][2])
        process = SimpleNamespace(GetWindowThreadProcessId=lambda h: (0, 100 + h))
        def proc(pid):
            if pid == 101: return SimpleNamespace(exe=lambda: r'C:\Game\SilverPalaceLauncherCN.exe')
            if pid == 102: return SimpleNamespace(exe=lambda: r'D:\Other\Launcher.exe')
            if pid == 105: raise OSError('process exited while enumerating')
            return SimpleNamespace(exe=lambda: r'C:\Game\SilverPalaceClient-Win64-Shipping.exe')
        ps = SimpleNamespace(Process=proc)
        found = aw._visible_launcher_windows(gui, process, ps)
        self.assertEqual([item[0] for item in found], [1, 2])
        self.assertEqual(found[0], (1, 'silverpalacelaunchercn.exe', '白银之城'))
        self.assertEqual(found[1], (2, 'launcher.exe', '白银之城 - 其他'))
        # A second window with matching class/title whose process identity cannot
        # be read is reported as a sentinel, which makes the target ambiguous.
        process5 = SimpleNamespace(GetWindowThreadProcessId=lambda h: (0, 101 if h == 1 else 105))
        def proc5(pid):
            if pid == 105: raise OSError('process exited while enumerating')
            return SimpleNamespace(exe=lambda: r'C:\Game\SilverPalaceLauncherCN.exe')
        found5 = aw._visible_launcher_windows(gui, process5, SimpleNamespace(Process=proc5))
        self.assertEqual(found5, [(1, 'silverpalacelaunchercn.exe', '白银之城'), (0, '', '')])
        # Two real launchers plus a non-launcher process: only the two launchers remain.
        process2 = SimpleNamespace(GetWindowThreadProcessId=lambda h: (0, 101 if h in (1, 2) else 105))
        def proc2(pid): return SimpleNamespace(exe=lambda: r'C:\Game\SilverPalaceLauncherCN.exe')
        found2 = aw._visible_launcher_windows(gui, process2, SimpleNamespace(Process=proc2))
        self.assertEqual(len(found2), 2)
        self.assertEqual({item[0] for item in found2}, {1, 2})
        # Zero matches.
        process3 = SimpleNamespace(GetWindowThreadProcessId=lambda h: (0, 999))
        proc3 = lambda pid: SimpleNamespace(exe=lambda: r'C:\Game\other.exe')
        self.assertEqual(aw._visible_launcher_windows(gui, process3, SimpleNamespace(Process=proc3)), [])

    def test_agent_launcher_control_refuses_ambiguous_windows_before_uia_or_click(self):
        from src import child_session_agent as aw
        invoked = []
        two = [(101, 'silverpalacelaunchercn.exe', '白银之城'), (202, 'launcher.exe', '白银之城')]
        with patch.object(aw, '_visible_launcher_windows', return_value=two), \
             patch('comtypes.client.GetModule', side_effect=AssertionError('must not touch UIAutomation when ambiguous')), \
             patch('ctypes.windll.user32.mouse_event', side_effect=lambda *a: invoked.append(a)):
            for want_click in (False, True):
                result = aw._launcher_control_on_sta(want_click)
                self.assertFalse(result['ok'])
                self.assertTrue(result['ambiguous'])
                self.assertEqual(result['match_count'], 2)
                self.assertEqual(result['hwnds'], [101, 202])
                self.assertFalse(result['invoked'])
                self.assertIn('multiple matching', result['reason'])
        self.assertEqual(invoked, [])
        # Malformed/unreadable identity is also refused rather than picking another window.
        malformed = [(101, 'silverpalacelaunchercn.exe', '白银之城'), (0, '', '')]
        with patch.object(aw, '_visible_launcher_windows', return_value=malformed), \
             patch('comtypes.client.GetModule', side_effect=AssertionError('must not touch UIAutomation')), \
             patch('ctypes.windll.user32.mouse_event', side_effect=lambda *a: invoked.append(a)):
            result = aw._launcher_control_on_sta(True)
            self.assertFalse(result['ok']); self.assertTrue(result['ambiguous']); self.assertFalse(result['invoked'])
        self.assertEqual(invoked, [])

    def test_start_flow_stops_on_ambiguous_launcher_without_launch_or_click(self):
        calls = []
        for mocker in start_parts(calls):
            self.enterContext(mocker)
        class Client(LauncherClient):
            def __init__(self, reply): self.reply = reply
            def call(self, cmd, **kwargs): calls.append(cmd); return self.reply
        class Controller:
            start_timeout = 60; exit_event = __import__('threading').Event()
            _ok_silent_start = False
            def _cancelled(self): return False
            def tr(self, m): return m
        ambiguous = {'ok': False, 'launcher_found': True, 'ambiguous': True, 'match_count': 2,
                     'hwnds': [101, 202], 'reason': 'multiple matching launcher windows are visible'}
        emitted = []
        dm = SimpleNamespace(**APPLIED, get_exe_path=lambda d: 'D:/Game/' + GAME_EXE)
        import ok.core.events as events
        for reply in (ambiguous, {'ok': True, 'launcher_found': False}):
            calls.clear()
            with patch.object(rt, 'find_launcher', return_value='D:/Game/Launcher.exe'), \
                 patch('ok.og', SimpleNamespace(device_manager=dm)), \
                 patch.object(events.communicate.starting_emulator, 'emit', side_effect=lambda *a: emitted.append(a)):
                if reply.get('launcher_found'):
                    self.assertFalse(rt.start_game_via_launcher(Controller(), Client(reply), {'device': 'windows'}))
                    self.assertEqual(calls, ['launcher_info'])
                else:
                    # Initial not-found is the only case that may launch the launcher; if the
                    # launcher then reports ambiguity, waiting stops without any start click.
                    class LaunchThenAmbiguous(Client):
                        def call(self, cmd, **kwargs):
                            calls.append(cmd)
                            if cmd == 'launcher_info': return {'ok': True, 'launcher_found': False} if calls.count('launcher_info') == 1 else ambiguous
                            return {'ok': True}
                    with patch.object(rt.time, 'monotonic', side_effect=[100.0, 100.0, 100.0, 2000.0]), \
                         patch.object(rt.time, 'sleep', return_value=None):
                        self.assertFalse(rt.start_game_via_launcher(Controller(), LaunchThenAmbiguous(reply), {'device': 'windows'}))
                    self.assertNotIn('launcher_start', calls)
                    self.assertEqual(calls[:2], ['launcher_info', 'launch'])
            self.assertNotIn('launcher_start', calls)
        self.assertTrue(any('多个白银之城启动器窗口' in str(item) for item in emitted))

    def test_create_app_does_not_require_host_game_window_in_child_mode(self):
        import importlib
        main = importlib.import_module("main")
        seen = {}
        class App:
            def __init__(self, config):
                self.config = config
                from ok.core.start_controller import StartController
                from ok.task.TaskExecutor import TaskExecutor
                self.task_executor = object.__new__(TaskExecutor)
                self.app = SimpleNamespace(start_controller=object.__new__(StartController))
                self.device_manager = fake_manager(config)
                self.global_config = SimpleNamespace(get_config=lambda options: {"Start/Stop": "None"},
                                                     config_options={"ok-sp": SimpleNamespace(config_type={})})
        def fake_ok(config):
            seen["config"] = config
            from ok.child_session import host
            seen["agent"] = host.agent_script()
            return App(config)
        basic = SimpleNamespace(name="ok-sp")
        with patch("pyappify.is_package_install", return_value=True), \
             patch("ok.OK", side_effect=fake_ok), patch("ok.ConfigOption"), patch("src.look.install"), \
             patch("ok.util.GlobalConfig.basic_options", basic), \
             patch("ok.util.GlobalConfig.CREATE_DESKTOP_SHORTCUT", "d"), \
             patch("ok.util.GlobalConfig.CREATE_START_MENU_SHORTCUT", "m"), \
             patch("ok.ui.qt.common.config.cfg", SimpleNamespace(path="exists")), \
             patch("ok.ui.qt.common.config.Language", SimpleNamespace(CHINESE_SIMPLIFIED=1)), \
             patch.object(Path, "exists", return_value=True):
            app = main.create_app(build_config("x.exe", child_session=child_session_config()))
        self.assertTrue(seen["agent"].endswith("child_session_agent.py"))
        # The saved mode is switched through the guarded setter, never forced for the whole run.
        self.assertEqual(app.device_manager.config["capture"], "ChildSession")
        self.assertIsNone(app.device_manager._temp_capture)
        self.assertEqual(app.device_manager._ok_switch_seq, 1)
        # 尺寸不对时一律自动改，框架自己的开关不再起作用，不显示。
        self.assertEqual(app.global_config.config_options["ok-sp"].config_type,
                         {"Auto Resize Game Window": {"hidden": True}})

    def test_main_child_session_flag_skips_host_window_discovery(self):
        import importlib
        main = importlib.import_module("main")
        argv = ["main.py", "--child-session", "--activities"]
        launched = {}
        class FakeApp:
            def start(self):
                launched["started"] = True
        with patch.object(sys, "argv", argv), \
             patch("pyappify.is_package_install", return_value=False), \
             patch("src.windows.choose", side_effect=AssertionError("must not choose host window")), \
             patch.object(main, "create_app", return_value=FakeApp()) as create:
            with patch("os.chdir"):
                main.main()
        config = create.call_args.args[0]
        self.assertEqual(config["windows"]["capture_method"], ["WGC"])
        self.assertEqual(config["child_session"], {"resolution": (1920, 1080)})
        self.assertIn(["src.tasks.ActivityTask", "CoffeeTask"], config["onetime_tasks"])
        self.assertNotIn("--child-session", sys.argv)
        self.assertTrue(launched.get("started"))

    def test_install_provides_probe_and_monitor_list(self):
        import numpy as np
        from ok.child_session import host
        from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
        from ok.device import DeviceManager as dm_module
        rt.install()
        self.assertTrue(host.agent_script().endswith("child_session_agent.py"))
        self.assertIs(dm_module.ChildSessionInteraction, rt.ChildSessionAdapter)
        client = FakeClient()
        window = ChildSessionWindow(client, __import__("threading").Event())
        capture = ChildSessionCaptureMethod(client, window, __import__("threading").Event())
        rt.ChildSessionAdapter(capture, window, client)
        self.assertEqual(window.visible_monitors, [])
        self.assertNotIn("get_frame_for_probe", vars(ChildSessionCaptureMethod))
        self.assertNotIn("get_frame", vars(ChildSessionCaptureMethod))
        frame = np.zeros((1080, 1920, 3), np.uint8)
        client.frame = lambda: frame
        self.assertIs(capture.get_frame_for_probe(.04), frame)
        self.assertEqual((capture.width, capture.height), (1920, 1080))
        client.frame = lambda: np.zeros((360, 640, 4), np.uint8)
        self.assertEqual(capture.get_frame_for_probe(.04).shape, (360, 640, 3))
        client.frame = lambda: np.zeros((5, 5, 3), np.uint8)
        self.assertIsNone(capture.get_frame_for_probe(.04))
        def broken():
            raise OSError("agent lost")
        client.frame = broken
        self.assertIsNone(capture.get_frame_for_probe(.04))
        from src import child_session_agent as agent_wrapper
        from ok.child_session import agent_input, agent_server
        agent_wrapper._install()
        self.assertEqual(agent_input.Input.click.__name__, "safe_click")
        self.assertEqual(agent_input.Input.mouse_down.__name__, "mouse_down")
        self.assertEqual(agent_server.Agent.__init__.__name__, "agent_init")

    def test_child_hooks_are_private_to_one_app(self):
        from ok.core.start_controller import StartController
        from ok.task.TaskExecutor import TaskExecutor
        native_start = StartController._start_child_session
        native_prepare = TaskExecutor._prepare_task_for_run
        controller = object.__new__(StartController)
        executor = object.__new__(TaskExecutor)
        rt.prepare_child_app(SimpleNamespace(task_executor=executor,
                                             app=SimpleNamespace(start_controller=controller)))
        self.assertIs(controller._start_child_session.__wrapped__, native_start)
        self.assertIs(executor._prepare_task_for_run.__wrapped__, native_prepare)
        self.assertIs(StartController._start_child_session, native_start)
        self.assertIs(TaskExecutor._prepare_task_for_run, native_prepare)

    def test_agent_wrapper_routes_launcher_commands_without_moving_cursor_for_info(self):
        from src import child_session_agent as aw
        from ok.child_session import agent_server
        aw._install()
        calls = []
        def fake_control(invoke=False):
            calls.append(invoke)
            return {"ok": True, "launcher_found": True, "invoked": invoke}
        agent = SimpleNamespace(_ok_stop_latch=False)
        with patch.object(aw, "_launcher_control", side_effect=fake_control):
            reply, payload = agent_server.Agent.handle(agent, "launcher_info", {})
            self.assertEqual(reply, {"ok": True, "launcher_found": True, "invoked": False})
            self.assertIsNone(payload)
            reply, payload = agent_server.Agent.handle(agent, "launcher_start", {})
            self.assertEqual(reply, {"ok": True, "launcher_found": True, "invoked": True})
            self.assertIsNone(payload)
        self.assertEqual(calls, [False, True])

    def test_launcher_control_uses_one_persistent_sta_worker_thread(self):
        from src import child_session_agent as aw
        seen = []
        ready = __import__("threading").Event()
        def fake_control(invoke=False):
            import threading as _threading
            self.assertNotEqual(_threading.get_ident(), main_thread)
            seen.append((invoke, _threading.get_ident()))
            ready.set()
            return {"ok": True, "invoked": invoke}
        import threading as _threading
        main_thread = _threading.get_ident()
        original_thread = aw._LAUNCHER_THREAD
        aw._LAUNCHER_THREAD = None
        try:
            with patch.object(aw, "_launcher_control_on_sta", side_effect=fake_control):
                self.assertEqual(aw._launcher_control(False), {"ok": True, "invoked": False})
                first_thread = aw._LAUNCHER_THREAD
                self.assertTrue(first_thread and first_thread.is_alive())
                self.assertEqual(aw._launcher_control(True), {"ok": True, "invoked": True})
                self.assertIs(aw._LAUNCHER_THREAD, first_thread)
            self.assertEqual([item[0] for item in seen], [False, True])
            self.assertEqual(seen[0][1], seen[1][1])
        finally:
            thread = aw._LAUNCHER_THREAD
            if thread is not None:
                reply_q = __import__("queue").Queue(maxsize=1)
                aw._LAUNCHER_QUEUE.put(("close", reply_q))
                try:
                    reply_q.get(timeout=5)
                except Exception:
                    pass
                thread.join(timeout=2)
            aw._LAUNCHER_THREAD = original_thread


@unittest.skipUnless(importlib.util.find_spec("ok"), "需要 ok-script")
class ChildInputPointerTests(unittest.TestCase):
    """输入驱动只经过替身 agent，不依赖 Windows，在 Linux 上同样运行。"""

    def setUp(self):
        self.sleep = patch.object(rt.time, "sleep", return_value=None).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(rt.INTERRUPTIONS.clear)

    def test_t66_completed_click_clears_old_point_drift_idle_checks_and_second_target(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        calls = []
        original_call = client.call
        drift_once = [True]
        def call(cmd, **kw):
            result = original_call(cmd, **kw)
            if cmd == "move":
                calls.append((cmd, kw))
            elif cmd == "click":
                calls.append((cmd, kw))
                if kw["x"] == 600 and kw["y"] == 460:
                    client.state["cursor_client"] = [730, 530]
            return result
        client.call = call
        # Normal absolute click succeeds and releases ownership of the target point.
        driver.click_client("activity_hand", (600, 460), lambda: None)
        self.assertIsNone(driver.point)
        self.assertEqual([(c[0], (c[1].get("x"), c[1].get("y"))) for c in calls if c[0] in ("move", "click")],
                         [("move", (600, 460)), ("click", (600, 460))])
        # Idle checks during the animation no longer validate the finished old point.
        before = len(client.calls)
        for _ in range(4):
            self.assertTrue(driver.check())
            self.assertTrue(driver.clickable())
        emitted = [cmd for cmd, _ in client.calls[before:] if cmd in ("move", "move_relative", "click", "mouse_down", "mouse_up", "scroll", "swipe", "key_down", "key_up")]
        self.assertEqual(emitted, [])
        # The next absolute target is validated freshly and clicked exactly once.
        driver.click_client("activity_entry", (200, 300), lambda: None)
        self.assertIsNone(driver.point)
        clicks = [kw for cmd, kw in client.calls if cmd == "click"]
        self.assertEqual([(c["x"], c["y"]) for c in clicks], [(600, 460), (200, 300)])
        adapter.on_destroy()

    def test_t66_click_pending_offset_or_occlusion_rejected_and_point_cleared(self):
        for field in ("cursor_at_point", "point_clear", "cursor_on_game"):
            with self.subTest(field=field):
                adapter, client, window = make_adapter()
                driver = adapter.foreground_input()
                original_call = client.call
                def call(cmd, **kw):
                    result = original_call(cmd, **kw)
                    if cmd == "move":
                        client.state[field] = False
                    return result
                client.call = call
                with self.assertRaisesRegex(RuntimeError, "偏移|遮挡|确认|未确认|目标"):
                    driver.click_client("activity_entry", (100, 100), lambda: None)
                self.assertFalse(any(cmd == "click" for cmd, _ in client.calls))
                self.assertIsNone(driver.point)
                adapter.on_destroy()
        # Non-foreground / F10 / manual input remain blocked before any press and do not clear held safety state.
        for override, needle in (("foreground", "安全停止"), ("f10", "F10"), ("manual", "手动")):
            with self.subTest(block=override):
                adapter, client, window = make_adapter()
                driver = adapter.foreground_input()
                if override == "foreground":
                    client.state["foreground"] = False
                elif override == "f10":
                    client.state["down"] = [rt.F10_VK]
                else:
                    client.state["down"] = [69]
                with self.assertRaisesRegex(RuntimeError, needle):
                    driver.click_client("activity_entry", (100, 100), lambda: None)
                self.assertEqual([cmd for cmd, _ in client.calls if cmd in ("click", "mouse_down", "scroll", "swipe")], [])
                self.assertIsNone(driver.point)
                adapter.on_destroy()
                self.assertEqual(client.state["down"], [rt.F10_VK] if override == "f10" else ([69] if override == "manual" else []))

    def test_t66_drag_press_move_validates_anchor_and_destination_and_releases_on_error(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        client.state["cursor_client"] = [500, 400]
        driver.mouse_down(500, 400, key="left")
        self.assertEqual(driver.point, (500, 400))
        self.assertEqual(driver._held_buttons, {"left"})
        # Held drag: moving to the next target validates the anchor and then tracks the new point.
        driver.move(600, 500)
        self.assertEqual(driver.point, (600, 500))
        self.assertIn("mouse_down", client.names())
        # Cursor drift/occlusion at the held target is rejected and the button is released at once.
        client.state["cursor_at_point"] = False
        with self.assertRaisesRegex(RuntimeError, "偏移|遮挡"):
            driver.check()
        self.assertEqual(driver._held_buttons, set())
        self.assertEqual(client.names()[-1], "mouse_up")
        adapter.on_destroy()
        self.assertEqual(driver.point, None)
        self.assertEqual(driver._held_buttons, set())
        self.assertEqual(client.state["down"], [])
        # Successful drag release clears point and held button; no click RPC used.
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        client.state["cursor_client"] = [500, 400]
        driver.mouse_down(500, 400, key="left")
        driver.move(600, 500)
        client.state["cursor_client"] = [600, 500]
        driver.check()
        driver.mouse_up(key="left")
        self.assertIsNone(driver.point)
        self.assertEqual(driver._held_buttons, set())
        self.assertEqual(client.names().count("mouse_down"), 1)
        self.assertEqual(client.names().count("mouse_up"), 1)
        self.assertNotIn("click", client.names())
        adapter.on_destroy()

    @patch.object(rt, "_f10_pressed", return_value=False)
    def test_pr109_pointer_order(self, f10):
        for cmd, args in (("scroll", (-1,)), ("swipe", (300, 400, 500)), ("mouse_down", ())):
            with self.subTest(cmd=cmd):
                adapter, client, _ = make_adapter()
                self.addCleanup(adapter.on_destroy)
                driver = adapter.foreground_input()
                driver.point = (730, 530)  # 已完成的旧目标，光标已不在那里
                getattr(driver, cmd)(100, 200, *args)
                i = client.names().index(cmd)
                self.assertEqual(client.calls[i-2:i], [("move", {"x": 100, "y": 200, "expected_window": client.window()}),
                                                       ("ok_probe", {"x": 100, "y": 200})])

    def test_t66_scroll_swipe_strict_target_and_cleanup(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        client.ignore_move = True
        client.state["cursor_at_point"] = False
        before = len(client.calls)
        with self.assertRaisesRegex(RuntimeError, "滚动目标|遮挡|偏移"):
            driver.scroll(100, 200, -1)
        self.assertFalse(any(cmd == "scroll" for cmd, _ in client.calls[before:]))
        self.assertIsNone(driver.point)
        client.state["cursor_at_point"] = True
        client.ignore_move = False
        client.state["point_clear"] = True
        driver.scroll(100, 200, -1)
        self.assertIn("scroll", client.names())
        self.assertEqual([kw for cmd, kw in client.calls if cmd == "scroll"][-1]["x"], 100)
        self.assertIsNone(driver.point)
        # Swipe/drag gesture validates source target and occlusion; failure sends no swipe RPC.
        client.state["point_clear"] = False
        before = len(client.calls)
        with self.assertRaisesRegex(RuntimeError, "拖拽起点|遮挡|确认|covered"):
            driver.swipe(100, 200, 300, 400, 500)
        self.assertFalse(any(cmd == "swipe" for cmd, _ in client.calls[before:]))
        self.assertIsNone(driver.point)
        client.state["point_clear"] = True
        driver.swipe(100, 200, 300, 400, 500)
        self.assertIn("swipe", client.names())
        self.assertIsNone(driver.point)
        # Training/hotel scroll loop clears point on normal success and abnormal scroll failure.
        client.state["cursor_client"] = [1160, 672]
        client.state["cursor_at_point"] = True
        client.state["point_clear"] = True
        guard = Mock()
        driver.training_scroll((1160, 672), guard)
        self.assertIsNone(driver.point)
        adapter.on_destroy()

    def test_t66_reward_estate_and_quick_input_clear_completed_target(self):
        adapter, client, window = make_adapter()
        driver = adapter.foreground_input()
        captured = []
        def guard():
            captured.append(driver.point)
        driver.send_reward_point("training_tab", (600, 230), guard)
        self.assertIsNone(driver.point)
        self.assertEqual(len([cmd for cmd, _ in client.calls if cmd == "click"]), 1)
        client.state["cursor_at_point"] = False
        self.assertTrue(driver.check())  # reward click finished; idle drift is not a pending target
        client.state["cursor_at_point"] = True
        driver.activity_keys(("f",), .06, guard)
        self.assertIsNone(driver.point)
        self.assertIn("key_down", client.names())
        self.assertIn("key_up", client.names())
        adapter.on_destroy()
        from ok import Box
        # Estate send clears point after success and before a second target; drift idle check passes.
        adapter, client, window = make_adapter()
        driver = adapter.estate_input()
        btn = Box(100, 390, 20, 20, name=BONUS)  # button() 用真实 Box 的 center()
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "pending.txt"
            with patch.object(rt, "LOCK", lock):
                driver.send(BONUS, (btn,))
                self.assertIsNone(driver.point)
                self.assertTrue(lock.exists())
                client.state["cursor_at_point"] = False
                self.assertTrue(driver.check())
                client.state["cursor_at_point"] = True
                driver.confirmed(BONUS)
                self.assertIsNone(driver.point)
        adapter.on_destroy()


if __name__ == "__main__":
    unittest.main()
