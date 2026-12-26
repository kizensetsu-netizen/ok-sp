"""「模式切换」弹窗：游戏自己弹出来，问要不要把简化模式换成经典模式。自动战斗离不开简化模式，所以只点「取消」。

坐标为 1920×1080。弹窗本身照玩家的 1080p 截图量，那张只截到部分窗口；在整幅画面里的位置按同一样式的 4K 弹窗
「客房寻珍」和几种「提示」对齐：左右居中，上下在正中偏上 1 像素。"""
from time import monotonic

from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.modules.bounty_ui import find, read
from src.resolution import BASE, normalize_frame, supported_size

TITLE_AREA, TEXT_AREA = (445, 302, 600, 350), (290, 501, 1630, 551)
CANCEL_AREA, CONFIRM_AREA = (700, 696, 876, 756), (1044, 696, 1220, 756)
TITLE, QUESTION = '模式切换', ('简化模式', '是否切换为经典模式')
# 按钮正中一行，文字两边各两处：「取消」黑底，「确认」金底。绝大多数画面在这里就排除，不用认字
ROW, DARK, GOLD = 726, (668, 720, 856, 908), (1012, 1064, 1200, 1252)
CLICKS, CLOSING = 3, 1.5  # 最多点几次；点过以后等它关掉的秒数


class _Changed(Exception):
    """按下前画面已经变了，这一下不点。"""


def dialog_buttons(frame):
    """两个按钮的底色都对。直接看原始画面，不缩放。

    实测：黑底最亮 26，光标停在上面时变成约 41；金底上有一道光来回走，最暗时 172。"""
    k = frame.shape[0] / BASE[1]

    def spot(x):
        return frame[round((ROW-4)*k):round((ROW+4)*k), round((x-4)*k):round((x+4)*k), :3].max(axis=2)
    return all(spot(x).max() < 90 for x in DARK) and all(spot(x).min() > 130 for x in GOLD)


def cancel_button(frame, task):
    """弹窗开着时「取消」的位置。标题、正文、两个按钮的字有一样没读对就是 None。"""
    if frame is None or not supported_size(frame.shape[:2][::-1]) or not dialog_buttons(frame):
        return None
    frame = normalize_frame(frame)
    if [text for text, _ in read(frame, task, TITLE_AREA)] != [TITLE]:
        return None
    text = ''.join(text for text, _ in sorted(read(frame, task, TEXT_AREA), key=lambda found: found[1]))
    if not all(part in text for part in QUESTION) or find(frame, task, CONFIRM_AREA, '确认') is None:
        return None
    return find(frame, task, CANCEL_AREA, '取消')


def _same(point, other):
    return point is not None and other is not None and max(abs(a-b) for a, b in zip(point, other)) <= 6


def _driver(task):
    """任务正在用的键鼠，都登记在这里。只读画面、只往后台发消息时没有；正在走路、出招或点别的东西（busy）时不能用。"""
    drivers = [driver for driver in task.executor.method.hwnd_window.visible_monitors
               if hasattr(driver, 'click_client') and not getattr(driver, 'is_background', False)]
    return drivers[0] if drivers and not any(driver.busy for driver in drivers) else None


def next_frame(task, capture):
    """取一张新画面。上面是「模式切换」弹窗时，先点「取消」关掉，再把画面交给任务。capture 是框架自己的取帧。

    连续两张都认出来、光标停到「取消」上以后再看一张还是它，才按下。任务正按着键或点到一半时，弹窗的画面原样交给它，
    由它照自己的规则松开或作罢，之后取的下一张再点。"""
    frame = capture()
    point = cancel_button(frame, task)
    driver = point and _driver(task)
    if not driver:
        return frame

    def guard():
        check_key_runtime(task)
        if driver.point is not None and not _same(cancel_button(capture(), task), point):
            raise _Changed
    for _ in range(CLICKS):
        frame = capture()
        if not _same(cancel_button(frame, task), point):
            return frame
        try:
            driver.click_client('mode_prompt', point, guard)
        except _Changed:
            return capture()
        finally:
            driver.point = None     # 不留下点击目标，任务接着核对光标时不拿它比
        until = monotonic() + CLOSING
        while monotonic() < until:
            frame = capture()
            if cancel_button(frame, task) is None:
                task.info_set('模式切换弹窗', '已点「取消」，继续用简化模式')
                return frame
    raise RuntimeError('「模式切换」弹窗点了 3 次「取消」还在，没有切换模式，已停止')
