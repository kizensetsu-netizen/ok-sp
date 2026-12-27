"""子会话 agent 替身：应答字段和拒绝条件与 src/child_session_agent.py 一致，不访问窗口或键鼠。

真实 agent 与客户端代码的端到端用例见 tests/child_agent_e2e.py，两边的应答一致也在那里核对
（test_fake_agent_answers_like_the_real_one）。
"""
import json
import threading

from src import child_session_runtime as rt

GAME_HWND = 101
INPUTS = ('click', 'send_key', 'key_down', 'mouse_down', 'move', 'move_relative', 'scroll', 'swipe', 'input_text')


class _Wire:
    """把一行 JSON 交给 client.call，再按行返回应答；call 抛出的异常在读取应答时出现。"""

    def __init__(self, client):
        self.client, self.replies = client, []

    def sendall(self, data):
        message = json.loads(data)
        try:
            self.replies.append(self.client.call(message.pop('cmd'), **message))
        except Exception as exc:
            self.replies.append(exc)

    def readline(self):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply).encode() + b'\n'

    def close(self):
        pass


class WireClient:
    """AgentClient 中单次发送用到的连接成员。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._sock = self._reader = self._agent = None

    def agent_info(self):
        return {'pid': self.state['agent_pid'], 'port': self.state['agent_pid'], 'session': self.state['session']}

    def _connect(self):
        info = self.agent_info()
        if self._sock is None or self._agent != (info['pid'], info['port']):
            self._sock = self._reader = _Wire(self)
            self._agent = info['pid'], info['port']

    def try_call(self, cmd, **kwargs):
        try:
            reply = self.call(cmd, **kwargs)
        except Exception:
            return None
        return None if reply.get('error') else reply

    def close(self):
        self._sock = self._reader = self._agent = None


def _vks(key):
    # 与 agent 的 _vks_for 一致：左右修饰键会同时报告通用键码。
    key = str(key)
    return rt._key_vks(key) if key in rt._KEY_VK else {rt._vk(key)}


class FakeAgentClient(WireClient):
    """state 是窗口和键鼠的现状。cursor_at_point、point_clear 设为 False 表示偏移、被遮挡。"""

    def __init__(self, size=(1920, 1080)):
        super().__init__()
        self.calls, self.landed = [], []
        self.owned, self.latched, self.ignore_move = set(), False, False
        self.state = {
            'agent_pid': 12, 'session': 2, 'elevated': True, 'exists': True, 'hwnd': GAME_HWND, 'window_binding': True,
            'title': 'SilverPalace ', 'width': size[0], 'height': size[1], 'visible': True, 'iconic': False,
            'foreground': True, 'match_count': 1, 'match_hwnds': [GAME_HWND], 'target_matches_spec': True,
            'game_class': rt.GAME_CLASS, 'game_pid': 88, 'game_exe': rt.GAME_EXE, 'game_age': 1000,
            'cursor_client': [500, 400], 'cursor_inside': True, 'cursor_on_game': True,
            'point_clear': True, 'cursor_at_point': True, 'down': [], 'safety_stop': False,
        }

    def names(self):
        return [cmd for cmd, _ in self.calls]

    def probe(self, x=None, y=None):
        reply = dict(self.state, down=list(self.state['down']), cursor_client=list(self.state['cursor_client']))
        reply['cursor'] = list(reply['cursor_client'])
        (cx, cy), (w, h) = reply['cursor'], (reply['width'], reply['height'])
        reply['cursor_inside'] = bool(reply['cursor_inside'] and 0 <= cx < w and 0 <= cy < h)
        reply['cursor_on_game'] = bool(reply['cursor_inside'] and reply['cursor_on_game'])
        reply['cursor_window'] = reply['hwnd'] if reply['cursor_on_game'] else 999
        reply['foreground_hwnd'] = reply['hwnd'] if reply['foreground'] else 999
        reply['stopped_before'] = self.latched
        # 真实 agent 只有收到坐标才判断这两项。
        given = x is not None and y is not None
        reply['point_clear'] = bool(given and reply['point_clear'])
        reply['cursor_at_point'] = bool(given and reply['cursor_at_point'] and reply['cursor_client'] == [x, y])
        if rt.F10_VK in reply['down'] or not reply['exists'] or not reply['foreground']:
            self.latched = True
        reply['safety_stop'] = bool(self.latched or reply['safety_stop'])
        return reply

    def refusal(self, kwargs):
        if self.latched or self.state['safety_stop']:
            return 'not sent: safety stop latched'
        if set(self.state['down']) - self.owned:
            self.latched = True
            return 'not sent: manual key/button pressed'
        if kwargs.get('expected_window') != self.window():
            self.latched = True
            return 'not sent: 窗口、进程或客户区发生变化，已停止输入'
        if not self.state['foreground']:
            return 'not sent: game window is not in front (foreground: other)'
        if kwargs.get('x', -1) >= 0 and kwargs.get('y', -1) >= 0 and not self.state['point_clear']:
            return 'not sent: target point is covered'
        return None

    def window(self):
        return {k: self.state[k] for k in ('hwnd', 'game_pid', 'width', 'height')}

    def call(self, cmd, **kwargs):
        self.calls.append((cmd, dict(kwargs)))
        down = self.state['down']
        if cmd == 'ok_probe':
            return self.probe(**kwargs)
        if cmd == 'ok_clear_stop':
            self.latched = False
            return {'ok': True}
        if cmd in ('key_up', 'mouse_up'):
            vks = _vks(kwargs['key'])
            down[:] = [vk for vk in down if vk not in vks]
            self.owned -= vks
            return {'ok': True}
        if cmd not in INPUTS:
            return {'error': f'unknown command {cmd}'}
        refused = self.refusal(kwargs)
        if refused:
            return {'error': refused}
        if kwargs.get('x', -1) >= 0 and kwargs.get('y', -1) >= 0 and not self.ignore_move:
            self.state['cursor_client'] = [kwargs['x'], kwargs['y']]
        if cmd == 'move':
            return {'ok': True, 'window_checked': True}
        if cmd in ('key_down', 'mouse_down'):
            vks = _vks(kwargs['key'])
            down.extend(sorted(vks - set(down)))
            self.owned |= vks
        self.landed.append(cmd)
        return {'ok': True, 'window_checked': True}
