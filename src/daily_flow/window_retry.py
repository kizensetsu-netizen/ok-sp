"""对可恢复的窗口遮挡做有限复核，不切换焦点或重发未知操作。"""

# 同一步骤被打断后，窗口恢复时最多重进两次。步骤内的窗口复核另由 WindowRetry 计数。
MAX_RESUMES = 2


class WindowTemporarilyBlocked(RuntimeError):
    """同一个已绑定窗口暂时被遮挡或不在前台。"""


class RetryExhausted(RuntimeError):
    pass


class WindowRetry:
    def __init__(self, task):
        self.task = task
        self.count = 0

        self._block = None

    def recovered(self):
        # 只撤销本次复核对应的遮挡，不能清掉后来发生的失焦或接管。
        if self._block is not None and self._block is INTERRUPTIONS.block_token:
            INTERRUPTIONS.clear_block()
        self._block = None

    def clear(self):
        self.recovered()
        self.count = 0

    def pause(self, error):
        if self.count >= 3:
            INTERRUPTIONS.consume_reclaim(getattr(error, 'reclaim', None))
            raise RetryExhausted(f'窗口遮挡或失焦仍未恢复，已复核 3 次：{error}') from error
        self._block = getattr(error, 'block_token', None)
        self.count += 1
        reclaim = INTERRUPTIONS.consume_reclaim(getattr(error, 'reclaim', None))
        if callable(reclaim):
            reclaim()
        self.task.info_set('窗口遮挡复核', f'{self.count}/3，2 秒后重新识别：{error}')
        self.task.sleep(2.)

    def read(self, capture):
        while True:
            try:
                value = capture()
                self.recovered()  # 同一步骤内仍累计复核次数
                return value
            except WindowTemporarilyBlocked as blocked:
                self.pause(blocked)

def check_readable(native):
    """No waiting here: callers may still own held keys and must release first."""
    probe = getattr(type(native), 'check_readable', None)
    if probe is None:
        native.check()
    else:
        probe(native)

def read_guarded(retry, check, read):
    """Read only, including post-submit receipts. No input in the retry body."""
    def capture():
        check()
        value = read()
        check()
        return value

    retry.clear()
    return retry.read(capture)


class InterruptionLog:
    """记录本步骤里窗口是否被暂时遮挡或失焦，以及是否有人为停手。只记录，不发送输入。"""

    def __init__(self):
        self.clear()

    def clear(self):
        self.hard_stop = None
        self.clear_block()

    def clear_block(self):
        self.block_token = None
        self.blocked = None
        self.blocked_point = None  # 被遮挡的客户区坐标，等待恢复时复查
        self.reclaim = None

    def consume_reclaim(self, target=None):
        """取出一次待执行的失焦拉回回调（仅在无 hard_stop 时）；取出后清空，避免重复触发。"""
        if self.hard_stop is not None:
            self.reclaim = None
            return None
        fn = target if callable(target) else self.reclaim
        if fn is None:
            return None
        if self.reclaim is fn or target is None:
            self.reclaim = None
        return fn

    def resumable(self):
        return self.blocked is not None and self.hard_stop is None


INTERRUPTIONS = InterruptionLog()
# 子会话输入已发出但没有收到结果时的停止原因，与用户接管共用 hard_stop，说明里按原文区分。
UNCLEAR_INPUT = '子会话操作已发出，但没有收到结果，无法确认是否生效'


def blocked(message, point=None, *, reclaim=None):
    """弹窗遮挡或失焦：可在窗口恢复后从当前步骤继续。point 为被遮挡的客户区坐标。"""
    INTERRUPTIONS.blocked = message
    if point is not None:
        INTERRUPTIONS.blocked_point = tuple(point)
    INTERRUPTIONS.reclaim = reclaim if callable(reclaim) else None
    error = WindowTemporarilyBlocked(message)
    error.block_token = INTERRUPTIONS.block_token = object()
    if callable(reclaim):
        error.reclaim = reclaim
    return error


def hard_stop(message):
    """F10、用户按键或移动鼠标，或子会话输入结果不明：本轮不再自动继续。"""
    INTERRUPTIONS.hard_stop = message
    INTERRUPTIONS.reclaim = None
    return RuntimeError(message)


def wait_until_ready(probe, *, check, sleep, clock, timeout, stable=2.0, interval=.5):
    """只读等待窗口恢复。probe 返回未就绪原因或 None，连续就绪 stable 秒才算恢复。"""
    deadline = clock() + timeout
    since = None
    reclaim = INTERRUPTIONS.consume_reclaim()
    if callable(reclaim):
        check()
        reclaim()
    while True:
        check()
        reason = probe()
        now = clock()
        if reason is not None:
            since = None
        elif since is None:
            since = now
        elif now - since >= stable:
            return True
        if now >= deadline:
            return False
        sleep(min(interval, max(deadline - now, 0)))
