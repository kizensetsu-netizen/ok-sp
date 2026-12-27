"""大世界走路前确认小地图跟着视角转。正朝北时两种设置看起来一样，要进设置核对。"""
import cv2
import numpy as np

from src.daily_flow import battle_mode, ocr

ALLOW = '允许自动修改小地图锁定'
DESCRIPTION = '开启后会切到「锁定玩家视角」，游戏会保留这个设置。'
TIP = ('助手靠小地图认方向。默认只检查，不修改。请在「设置 → 其他 → 小地图锁定」选择「锁定玩家视角」。'
       '开启后，本任务会在需要时自动切换，任务结束后游戏会保留这个设置。')
MANUAL = '小地图已锁定方向，请在「设置 → 其他 → 小地图锁定」手动改成「锁定玩家视角」'
STOP = '未确认小地图锁定状态，请在「设置 → 其他 → 小地图锁定」核对是否选了「锁定玩家视角」'
FIXED, VIEW = '锁定方向', '锁定玩家视角'


def rotating(frame):
    """四个字母的黑底金边圆牌每隔 90 度一个。只有确定北不在上方时才能跳过设置。"""
    y, x = np.mgrid[-10:11, -10:11]
    radius = np.hypot(x, y)
    disc = np.where(radius < 4, 85, np.where(radius < 8, 20, 125)).astype('uint8')
    score = cv2.matchTemplate(frame[40:245, 87:294, 1], disc, cv2.TM_CCOEFF_NORMED)
    # 圆心 (190, 142)，半径 80。匹配结果按圆牌左上角计，容许缩放带来两像素偏差。
    angles = np.radians(np.arange(360))
    x = np.rint(93 + 80*np.sin(angles)).astype(int)
    y = np.rint(92 - 80*np.cos(angles)).astype(int)
    scores = cv2.dilate(score, np.ones((5, 5), np.uint8))[y, x].reshape(4, 90)
    angle = scores.mean(axis=0).argmax()
    if scores[:, angle].min() < .45:
        return False
    if 4 <= angle <= 86:
        return True

    # 正朝东、南、西时圆牌也在正上下左右。把字转正，看最宽的 W 是否明确在左边以外。
    west = np.zeros((13, 13), np.uint8)
    strokes = np.array([(1, 3), (4, 10), (6, 3), (8, 10), (11, 3)])
    cv2.polylines(west, [strokes], False, 255, 1, cv2.LINE_AA)
    west = cv2.GaussianBlur(west, (5, 5), .9)
    matches = []
    for turns, (x, y) in enumerate(((190, 63), (270, 142), (190, 222), (110, 142))):
        letter = np.rot90(frame[y-11:y+12, x-11:x+12, 1], turns)
        if cv2.matchTemplate(letter, west, cv2.TM_CCOEFF_NORMED).max() >= .74:
            matches.append(turns)
    return len(matches) == 1 and matches[0] != 3


def arrow(frame, point):
    """从当前值向右找唯一的下拉箭头。展开后尖角朝上，不能再点。"""
    x, y = point
    left, top = x+158, y-25
    patch = frame[top:y+25, left:x+244, 1]
    contours, _ = cv2.findContours((patch > 82).astype('uint8'), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    found = []
    for l, t, w, h in map(cv2.boundingRect, contours):
        if 22 <= w <= 32 and 11 <= h <= 18:
            shape = patch[t:t+h, l:l+w] > 82
            if shape[:4].sum() > 2*shape[-4:].sum():
                found.append((left+l+w//2, top+t+h//2))
    return found[0] if len(found) == 1 else None


def other(frame, task, hit, hover=False):
    if not (hit('settings_title', 88, 19, 180, 70, .82) and hit('settings_close', 1793, 15, 1896, 111, .83)):
        return None
    labels = ocr.read(frame, task, (45, 60, 265, 251))
    if [text for text, _ in labels] != ['其他', '其他', '小地图锁定']:
        return None
    values = sorted(ocr.read(frame, task, (1500, 173, 1765, 423)), key=lambda item: item[1][1])
    if not values:
        return None
    value, point = values[0]
    if value not in (FIXED, VIEW) or abs(point[1]-labels[-1][1][1]) > 6:
        return None
    options = [(text, at) for text, at in values[1:] if text in (FIXED, VIEW)]
    if options:
        if (value == FIXED and [text for text, _ in values[1:]] == [VIEW, FIXED]
                and hit('settings_checked', 1800, 345, 1858, 408, .85)
                and (hover or hit('settings_empty', 1800, 277, 1858, 337, .85))):
            return 'pick_view', options[0][1]
        return None
    button = arrow(frame, point)
    if button:
        return ('fixed', button) if value == FIXED else ('view', point)


def finish(task, native, read, current):
    """从已确认简化模式的战斗页按一次 E 到其他页。每步只发一次，等待新画面。"""
    def page(hover=False):
        return read(recognize=lambda frame, hit: other(frame, task, hit, hover))

    def check(reader, expected):
        if reader() != expected:
            raise RuntimeError(STOP)

    def click(view):
        def recheck():
            key, at = page(hover=True) or (None, None)
            if key != view[0] or max(abs(a-b) for a, b in zip(at, view[1])) > battle_mode.MOVED:
                raise RuntimeError(STOP)

        check(page, view)
        native.send_reward_point('settings_'+view[0], view[1], recheck)

    check(read, current)
    native.clickable()
    native.send_key('e', down_time=.06)
    view = battle_mode.wait_page(page, task.sleep, 'fixed', 'view')
    if view[0] == 'fixed' and task.config.get(ALLOW) is True:
        click(view)
        click(battle_mode.wait_page(page, task.sleep, 'pick_view'))
        view = battle_mode.wait_page(page, task.sleep, 'view')
        task.info_set('小地图', '已改成「锁定玩家视角」，助手靠它认方向')
    native.send_reward_esc(lambda: check(page, view))
    back = battle_mode.wait_page(read, task.sleep, 'menu', 'world')
    if back[0] == 'menu':
        native.send_reward_esc(lambda: check(read, back))
        battle_mode.wait_page(read, task.sleep, 'world')
    return view[0] == 'view'


def prepare(run):
    """两次看到小地图随视角转就只检查简化模式。主菜单看不到小地图，顺路查设置。"""
    run.leave()

    def follows_view():
        run.journal.assert_clear()
        frame = run.frame()
        return rotating(frame) and run.world(frame)

    def before_close(read, current):
        try:
            confirmed = finish(run.task, run.native, read, current)
        except RuntimeError as error:
            # F10 的结果栏优先显示手动停止，小窗仍要告诉玩家去哪里改。
            run.task.info_set('小地图', STOP)
            raise RuntimeError(STOP) from error
        if not confirmed:
            run.task.info_set('小地图', MANUAL)
            raise RuntimeError(MANUAL)

    ready = follows_view() and follows_view()
    if battle_mode.available():
        battle_mode.ensure_simple(run.task, run.native, run.lease, run.journal,
                                  before_close=None if ready else before_close)
    elif not ready:
        raise RuntimeError(STOP)
