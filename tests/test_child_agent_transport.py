"""单次发送与 ok-script AgentClient 的约定：真实客户端连接本地套接字，不涉及窗口或键鼠。"""
import importlib.util
import json
import socket
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src import child_session_runtime as rt

AGENT = SimpleNamespace(agent_pid=1, session=2)


class AgentWindowTests(unittest.TestCase):
    def setUp(self):
        from tests.test_child_session_exact_guard import FakeOKFixture, wrapper
        from src import child_session_paths
        fixture = self.enterContext(FakeOKFixture(None))
        self.enterContext(patch.object(child_session_paths, 'configure'))
        self.enterContext(patch.object(wrapper, '_manual_pressed', return_value=set()))
        self.gui = SimpleNamespace(GetClientRect=lambda h: (0, 0, 1920, 1080), IsIconic=lambda h: False,
                                   GetForegroundWindow=lambda: 101)
        process = SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, 88))
        self.enterContext(patch.dict(sys.modules, win32gui=self.gui, win32process=process))
        self.sent = []
        self.target = dict(hwnd=101, game_pid=88, width=1920, height=1080)
        self.dispatch_hwnd = 101

        def dispatch(agent, cmd, req):
            hwnd = self.dispatch_hwnd
            if not hwnd:
                return {'error': 'game window not found in the child session'}, None
            try:
                if cmd == 'send_key':
                    agent.input.send_key(hwnd, 'w')
                else:
                    agent.input._front(hwnd)
            except fixture.modules['ok.child_session.agent_input'].NotInFront as exc:
                return {'error': str(exc)}, None
            self.sent.append((cmd, hwnd))
            return {'ok': True}, None

        fixture.MainAgent.handle = dispatch
        wrapper._install()
        with patch.object(wrapper, '_install_guard_on_agent'):
            self.agent = fixture.MainAgent('unused', lambda *args: None)
        self.agent.window = SimpleNamespace(hwnd=101)
        self.agent.input.key_up = lambda *args: self.sent.append('key_up')

    def test_agent_checks_the_window_used_by_dispatch(self):
        request = {'expected_window': self.target}
        reply, _ = self.agent.handle('click', request)
        self.assertIs(reply.get('window_checked'), True)
        # 框架在派发时重新选择了另一个前台窗口。
        for hwnd in (202, 0):
            with self.subTest(hwnd=hwnd):
                self.agent._ok_stop_latch = False
                self.dispatch_hwnd = hwnd
                self.gui.GetForegroundWindow = lambda: hwnd
                reply, _ = self.agent.handle('send_key', request)
                self.assertTrue(reply['error'].startswith('not sent:'))
                self.assertEqual(self.sent, [('click', 101)])

    def test_agent_refuses_missing_or_changed_window_before_dispatch(self):
        from tests.child_agent_fakes import INPUTS
        for cmd in INPUTS:
            for window in (None, dict(self.target, hwnd=202), dict(self.target, game_pid=89),
                           dict(self.target, width=1280), dict(self.target, height=720)):
                with self.subTest(cmd=cmd, window=window):
                    self.agent._ok_stop_latch = False
                    reply, _ = self.agent.handle(cmd, {'expected_window': window})
                    self.assertTrue(reply.get('error', '').startswith('not sent:'))
                    self.assertTrue(self.agent._ok_stop_latch)
                    self.assertFalse(self.sent)


class Server:
    """按 script 逐条处理命令：'ok' 应答，'drop' 断开，'junk' 应答非 JSON，Event 则等到置位后再应答。"""

    def __init__(self, *script):
        self.script, self.seen, self.threads, self.conns = list(script), [], [], []
        self.lock = threading.Lock()
        self.stopping = False
        self.server = socket.create_server(('127.0.0.1', 0))
        self.port = self.server.getsockname()[1]
        self.accepting = threading.Thread(target=self.accept)
        self.accepting.start()

    def accept(self):
        while True:
            conn, _ = self.server.accept()
            if self.stopping:
                conn.close()
                return
            thread = threading.Thread(target=self.serve, args=(conn,))
            self.conns.append(conn)
            self.threads.append(thread)
            thread.start()

    def serve(self, conn):
        with conn, conn.makefile('rb') as reader:
            try:
                for line in reader:
                    request = json.loads(line)
                    if request['cmd'] == 'hello':
                        conn.sendall(b'{"ok": true}\n')
                        continue
                    with self.lock:
                        self.seen.append(request)
                        step = self.script.pop(0) if self.script else 'ok'
                    if step == 'drop':
                        return
                    if step == 'junk':
                        conn.sendall(b'junk\n')
                        continue
                    if step != 'ok':
                        step.wait(10)
                    conn.sendall(json.dumps({'ok': True, 'for': request['cmd']}).encode() + b'\n')
            except OSError:
                pass

    def close(self):
        self.stopping = True
        with socket.create_connection(('127.0.0.1', self.port)):
            pass
        self.accepting.join(5)
        self.server.close()
        for conn in self.conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for thread in self.threads:
            thread.join(5)


@unittest.skipUnless(importlib.util.find_spec('ok'), '需要 ok-script')
class SendOnceTests(unittest.TestCase):
    def connect(self, *script):
        from ok.child_session import client as ok_client
        server = Server(*script)
        client = ok_client.AgentClient('unused')
        client.agent_info = lambda: {'port': server.port, 'token': 't', 'pid': 1, 'session': 2}
        self.addCleanup(server.close)
        self.addCleanup(client.close)
        return server, client, ok_client

    def test_installed_ok_script_still_supports_single_dispatch(self):
        # 升级 ok-script 后若这里失败，先适配 _send_once；不能退回会重发的 AgentClient.call。
        server, client, _ = self.connect()
        for name in rt._CLIENT_MEMBERS:
            self.assertTrue(hasattr(client, name), name)
        self.assertEqual(rt._send_once(client, AGENT, 'click', {'x': 1})['for'], 'click')
        self.assertEqual(server.seen, [{'x': 1, 'cmd': 'click'}])
        self.assertEqual(client.call('ok_probe')['for'], 'ok_probe')  # 与 call 共用连接

    def test_missing_member_refuses_to_send(self):
        for name in rt._CLIENT_MEMBERS:
            with self.subTest(name=name):
                present = {member: None for member in rt._CLIENT_MEMBERS if member != name}
                with self.assertRaisesRegex(rt.InputNotSent, '不兼容'):
                    rt._send_once(type('Client', (), present)(), AGENT, 'click', {})

    def test_lost_or_broken_reply_is_unclear_and_sent_once(self):
        for step in ('drop', 'junk'):
            with self.subTest(step=step):
                server, client, _ = self.connect(step)
                with self.assertRaisesRegex(rt.InputUnclear, '未重发'):
                    rt._send_once(client, AGENT, 'click', {})
                self.assertIsNone(client._sock)
                self.assertEqual([r['cmd'] for r in server.seen], ['click'])

    def test_late_reply_is_not_read_as_the_next_answer(self):
        late = threading.Event()
        server, client, ok_client = self.connect(late)
        with patch.object(ok_client, 'CALL_TIMEOUT', 1.5):
            with self.assertRaises(rt.InputUnclear) as caught:
                rt._send_once(client, AGENT, 'click', {})
            self.assertTrue(rt._timed_out(caught.exception))
        late.set()
        self.assertEqual(client.call('ok_probe')['for'], 'ok_probe')
        self.assertEqual([r['cmd'] for r in server.seen], ['click', 'ok_probe'])

    def test_release_is_retried_only_on_the_same_agent(self):
        server, client, _ = self.connect('drop')
        self.assertEqual(rt._send_release(client, AGENT, 'key_up', {'key': 'w'})['for'], 'key_up')
        self.assertEqual([r['cmd'] for r in server.seen], ['key_up', 'key_up'])

    def test_reconnect_to_another_agent_gets_nothing(self):
        for pid, session, session_changed in ((9, 2, False), (1, 3, True), (9, 3, True)):
            with self.subTest(pid=pid, session=session):
                old, client, _ = self.connect('drop')
                new = Server()
                self.addCleanup(new.close)
                infos = [{'port': old.port, 'token': 't', 'pid': 1, 'session': 2}]
                client.agent_info = lambda: infos[-1]
                real = client.close

                def close():  # 第一次发送断线后，agent 已换成另一个
                    real()
                    infos.append({'port': new.port, 'token': 't', 'pid': pid, 'session': session})
                client._connect()
                client.close = close
                with self.assertRaises(rt.AgentChanged) as caught:
                    rt._send_release(client, AGENT, 'key_up', {'key': 'w'})
                self.assertEqual(caught.exception.session_changed, session_changed)
                with self.assertRaises(rt.InputNotSent):
                    rt._send_once(client, AGENT, 'click', {})
                self.assertEqual(([r['cmd'] for r in old.seen], new.seen), (['key_up'], []))

    def test_unidentified_agent_gets_nothing(self):
        server, client, _ = self.connect()
        client.agent_info = lambda: {'port': server.port, 'token': 't', 'pid': 1}
        with self.assertRaisesRegex(RuntimeError, '无法确认'):
            rt._send_release(client, AGENT, 'key_up', {'key': 'w'})
        self.assertEqual(server.seen, [])

    def test_failure_before_sending_is_definite(self):
        from ok.child_session import client as ok_client
        with socket.create_server(('127.0.0.1', 0)) as unused:
            port = unused.getsockname()[1]
        for info in (None, {'port': port, 'token': 't', 'pid': 1, 'session': 2}):
            with self.subTest(info=bool(info)):
                client = ok_client.AgentClient('unused')
                client.agent_info = lambda info=info: info
                with self.assertRaisesRegex(rt.InputNotSent, '未发送'):
                    rt._send_once(client, AGENT, 'click', {})


if __name__ == '__main__':
    unittest.main()
