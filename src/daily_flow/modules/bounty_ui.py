"""自动悬赏要读的画面：主菜单第二页、悬赏缉录、万事公契栏、地图详情栏、交互提示、观察人物和结算。只读画面，不发输入。

坐标为 1920×1080，取自 4K 实录（未入库）。海报、头像都按画面上的名字和形状认，不存某个悬赏的图。"""
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from math import ceil, hypot
import re

# 点击位置
MENU_NEXT = (1679, 516)                     # 主菜单右侧的翻页箭头
PANEL_BACK = (1846, 61)                     # 详情栏右上角的返回
BIG = (966, 450)                            # 缉录页正中的悬赏目标
CASE_BUTTON = (163, 946)                    # 告示板左下角的「悬赏缉录」
POSTERS = ((537, 500), (945, 500), (1397, 500))
GROUND = (960, 540)                         # 大世界里按左键宣战时光标放的位置
# 文字区域
MENU_AREA = (275, 455, 1650, 625)
TITLE_AREA = (100, 40, 270, 90)
EMPTY_AREA, NAME_AREA = (850, 540, 1085, 600), (780, 575, 1135, 645)
PANEL_AREA, FIGHT_AREA = (1350, 30, 1770, 90), (1350, 200, 1560, 900)  # 「敌人预览」的高低随说明长短变
BUTTON_AREA = (1440, 955, 1800, 1022)       # 追踪调查、未发现悬赏目标、快速移动、前往、结束观察
PROMPT_AREA, CONFIRM_AREA, CANCEL_AREA = (660, 495, 1260, 565), (1050, 610, 1220, 670), (700, 610, 870, 670)
ACCEPT_AREA = (980, 685, 1215, 745)
SLOT_AREAS = ((370, 625, 705, 725), (775, 625, 1115, 725), (1230, 625, 1565, 725))
TIMER_AREAS = ((370, 765, 705, 825), (775, 765, 1115, 825), (1230, 765, 1565, 825))
RANK_AREAS = ((320, 200, 480, 410), (785, 200, 945, 410), (1235, 200, 1395, 410))   # 海报左上角的等级字母
OFFER_AREA, OFFER_TILT = (440, 640, 760, 745), 14   # 点开海报后左边那张大海报上的名字
KEY_AREA, LABEL_AREA = (985, 535, 1300, 590), (380, 90, 1560, 530)
MOUSE_AREA = (1786, 758, 1872, 808)         # 右下角左键提示：抓取、宣战
OBJECTIVE_AREA = (60, 250, 330, 290)
RESULT_AREA, NEXT_AREA = (820, 215, 1100, 310), (600, 955, 1330, 1020)
CLUE_AREA, BODY_AREA = (1450, 135, 1870, 200), (270, 40, 1650, 1080)   # 观察人物时：「点击收集线索 0/3」，人物所在的范围

CASE, BOARD = '悬赏缉录', '万事公契栏'
TRACK, LOCKED = '追踪调查', '未发现悬赏目标'
TRAVEL, GOTO = '快速移动', '前往'
FOUND, CAUGHT, SOLVED, BEATEN = '悬赏目标已发现', '悬赏目标已达成', '追踪结论已归纳', '战斗失败'
TALK, FINISH = '对话', '结束观察'
SECRET = '？？？'   # 有的悬赏名字就写成三个问号，接了才知道是谁
TILTS = 14, 5, 6    # 三格海报上的名字各往右上斜多少度；读字的框架会丢掉太斜的字，所以先转平
EYE = .7    # 实录 1125 帧：有图标最低 0.75（正在变化的那一帧除外），没有时最高 0.45


@dataclass(frozen=True)
class Panel:
    """缉录页右侧的目标说明。"""
    name: str
    ready: bool     # 能追踪；否则是还没解锁的悬赏目标
    fight: bool     # 列着敌人，要打的；没有的是对话或找线索


@dataclass(frozen=True)
class Slot:
    """告示板的一格。"""
    name: str | None        # 能接的悬赏；已接走、等刷新的为 None（那种也写着问号，但没有等级字母，下面有时间）
    wait: int | None = None  # 还有多少秒补新的


def read(frame, task, area, *, scale=1, tilt=0, threshold=.8):
    """一小块里的文字：[(去空白的文字, 中心点)]。tilt 为字往右上斜多少度，转平后再读，中心点也是转平后的。"""
    import cv2
    x0, y0, x1, y1 = area
    crop = frame[y0:y1, x0:x1, :3]
    if scale != 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if tilt:
        rim = 40  # 多取一圈再转，四角不会缺
        crop = frame[y0-rim:y1+rim, x0-rim:x1+rim, :3]
        size = crop.shape[1::-1]
        crop = cv2.warpAffine(crop, cv2.getRotationMatrix2D((size[0]/2, size[1]/2), -tilt, 1), size)[rim:-rim, rim:-rim]
    boxes = task.ocr(frame=crop, threshold=threshold, log=False, screenshot=False)
    return [(re.sub(r'\s', '', b.name), (round(x0 + (b.x + b.width/2)/scale), round(y0 + (b.y + b.height/2)/scale)))
            for b in boxes or ()]


def find(frame, task, area, name, **options):
    """唯一含有这几个字的位置。图标有时被读成一个字粘在前后，所以不要求整句相同。"""
    points = [point for text, point in read(frame, task, area, **options) if name in text]
    return points[0] if len(points) == 1 else None


def named(words):
    """read 读到的名字。引号前后常被拆成两段，按左右顺序接起来；旁边的外文签名不算。"""
    name = ''
    for _, text in sorted((point[0], text) for text, point in words if re.search('[\u4e00-\u9fff]', text)):
        name += text[1:] if name.endswith(text[0]) else text  # 交界处的字会被两段各读一次
    return name or None


def menu_entry(frame, task):
    """主菜单第二页的「悬赏缉录」。"""
    return find(frame, task, MENU_AREA, CASE)


def title(frame, task):
    """左上角的页名：悬赏缉录、万事公契栏，其他为 None。"""
    texts = ''.join(text for text, _ in read(frame, task, TITLE_AREA))
    return next((name for name in (CASE, BOARD) if name in texts), None)


def vacant(frame, task):
    """缉录页还没有接悬赏时的「前往万事公契栏」。"""
    return find(frame, task, EMPTY_AREA, '前往' + BOARD)


def target(frame, task):
    """缉录页正中的悬赏目标叫什么。"""
    return named(read(frame, task, NAME_AREA))


def leads(frame, task):
    """前置目标：围着悬赏目标一圈的小头像，还没完成的排在前面。[(中心点, 完成了没有)]"""
    import cv2
    x0, y0, x1, y1 = 300, 480, 1620, 980
    gray = cv2.GaussianBlur(cv2.cvtColor(frame[y0:y1, x0:x1, :3], cv2.COLOR_BGR2GRAY), (5, 5), 0)
    circles = cv2.HoughCircles(gray, cv2.HOUGH_GRADIENT, 1.5, 90, param1=140, param2=48, minRadius=70, maxRadius=92)
    points = [(round(float(x)) + x0, round(float(y)) + y0) for x, y, _ in (circles[0] if circles is not None else ())]
    points = sorted(p for p in points if 330 < hypot(p[0]-BIG[0], p[1]-BIG[1]) < 470)
    found = [(p, any(re.search('omplet|已完成', text) for text, _ in
                     read(frame, task, (p[0]-110, p[1]-45, p[0]+110, p[1]+45)))) for p in points]
    return sorted(found, key=lambda lead: lead[1])


def panel(frame, task):
    """右侧目标说明；没打开时为 None。"""
    button = ''.join(text for text, _ in read(frame, task, BUTTON_AREA))
    if TRACK not in button and LOCKED not in button:
        return None
    name = named(read(frame, task, PANEL_AREA))
    return Panel(name, TRACK in button, find(frame, task, FIGHT_AREA, '敌人预览') is not None) if name else None


def button(frame, task, name):
    """右下角大按钮，如「追踪调查」「快速移动」「前往」。"""
    return find(frame, task, BUTTON_AREA, name)


def confirm(frame, task):
    """「是否快速移动到距离最近的思维图钉处并追踪目标？」的「确认」。别的提示框一律不碰。"""
    asked = ''.join(text for text, _ in read(frame, task, PROMPT_AREA))
    return find(frame, task, CONFIRM_AREA, '确认') if TRAVEL in asked and '追踪目标' in asked else None


def nearer(frame, task):
    """人比思维图钉离目标还近时会再问一次「当前位置更接近目标点，是否确认使用快速移动？」：「取消」和「确认」的位置。"""
    asked = ''.join(text for text, _ in read(frame, task, PROMPT_AREA))
    if TRAVEL not in asked or '更接近目标' not in asked:
        return None
    buttons = find(frame, task, CANCEL_AREA, '取消'), find(frame, task, CONFIRM_AREA, '确认')
    return buttons if all(buttons) else None


def ranked(frame, area):
    """海报左上角有红色的等级字母（A、S）。"""
    x0, y0, x1, y1 = area
    blue, green, red = (frame[y0:y1, x0:x1, i].astype(int) for i in range(3))
    return int(((red > 90) & (red*5 > blue*9) & (red*5 > green*9)).sum()) > 1500


def slots(frame, task):
    """告示板的三格；不在告示板上时为空。"""
    if title(frame, task) != BOARD:
        return ()
    found = []
    for area, tilt, timer, rank in zip(SLOT_AREAS, TILTS, TIMER_AREAS, RANK_AREAS):
        clock = re.search(r'(\d\d)[:：](\d\d)[:：](\d\d)', ''.join(text for text, _ in read(frame, task, timer)))
        name = named(read(frame, task, area, tilt=tilt))
        if not name and clock is None and ranked(frame, rank) and questioned(frame, task, area, tilt):
            name = SECRET
        found.append(Slot(name, None if clock is None else int(clock[1])*3600 + int(clock[2])*60 + int(clock[3])))
    return tuple(found)


def accept(frame, task):
    """悬赏令上的接取按钮。从板上点开的写「接取悬赏令」，前往告示板时弹出来的只写「接取」；「已接取」不算。"""
    points = [point for text, point in read(frame, task, ACCEPT_AREA) if '接取悬赏令' in text or text == '接取']
    return points[0] if len(points) == 1 else None


def offer(frame, task):
    """点开的悬赏令：(名字, 「接取悬赏令」的位置)。名字和按钮都读到才算打开。"""
    point = accept(frame, task)
    if point is None:
        return None
    name = named(read(frame, task, OFFER_AREA, tilt=OFFER_TILT)) or (
        SECRET if questioned(frame, task, OFFER_AREA, OFFER_TILT) else None)
    return (name, point) if name else None


def questioned(frame, task, area, tilt):
    """名字的位置只写着问号。"""
    return any(set(text) <= set('？?') for text, _ in read(frame, task, area, tilt=tilt, threshold=.5))


def same(name, other):
    """两处读到的是不是同一个悬赏。引号等标点有时读不到，只比字；多读或漏读一个字不算换了人。"""
    first, second = (re.sub(r'\W', '', text) for text in (name, other))
    if not first or not second:
        return name == other
    match = sum(block.size for block in SequenceMatcher(None, first, second, autojunk=False).get_matching_blocks())
    return match >= max(len(first), len(second))-1 and match >= 2


def prompt(frame, task, name):
    """走到跟前时 F 键旁边的字：告示板是「万事公契栏」，人物是「对话」。"""
    return find(frame, task, KEY_AREA, name)


def board_label(frame, task):
    """告示板上方的名字，用来对准方向。"""
    return find(frame, task, LABEL_AREA, BOARD)


def challenge(frame, task):
    """走近目标后，右下角的左键提示从「抓取」变成「宣战」。"""
    return find(frame, task, MOUSE_AREA, '宣战', scale=2) is not None


def remaining(frame, task):
    """左上角「击败所有敌人：0/1」还差几个；没有这行时为 None。"""
    text = ''.join(text for text, _ in read(frame, task, OBJECTIVE_AREA))
    count = re.search(r'击败.*?(\d+)/(\d+)', text)
    return int(count[2]) - int(count[1]) if count else None


def outcome(frame, task):
    """结算页：(「悬赏目标已达成」等结果, 去下一步的按钮)，没打过时是「战斗失败」和「复苏」；不是结算页时为 None。"""
    texts = [text for text, _ in read(frame, task, RESULT_AREA)]
    for name, following in ((FOUND, GOTO), (CAUGHT, '查看其他悬赏'), (SOLVED, GOTO), (BEATEN, '复苏')):
        if name in texts and (name == BEATEN or '挑战成功' in texts) and (point := find(frame, task, NEXT_AREA, following)):
            return name, point
    return None


def clues(frame, task):
    """观察人物时线索找到几条，如「1/3」；集齐后为「结束观察」。不在观察画面、或正在切换时为 None。"""
    if button(frame, task, FINISH):
        return FINISH
    text = ''.join(text for text, _ in read(frame, task, CLUE_AREA))
    count = re.search(r'(\d)/(\d)', text) if '线索' in text else None
    return count[0] if count and count[1] != count[2] else None


@lru_cache(maxsize=1)
def _eye():
    """线索处的白色眼睛图标，按 4K 实录量得的轮廓画成 1080p 大小：(图案, 图案连同紧挨着的一圈)。上下左右对称。"""
    import cv2
    import numpy as np
    lid = (62, 0), (49, 6), (29, 22), (17, 29), (7, 32)
    white = (46, 0), (33, 6), (16, 23), (5, 28)
    pupil = (21.5, 0), (0, 7)
    fine, half = 8, (ceil(62/2)+3, ceil(32/2)+3)
    size = 2*half[1]+1, 2*half[0]+1
    big = np.zeros((size[0]*fine, size[1]*fine), np.float32)
    for quarter, value in ((lid, 1), (white, 0), (pupil, 1)):
        ring = [(x, y) for x, y in quarter]+[(-x, y) for x, y in reversed(quarter)]
        ring = np.array(ring+[(-x, -y) for x, y in ring])/2+half+.5
        cv2.fillPoly(big, [np.round((ring*fine-.5)*16).astype(np.int32)], value, shift=4)
    image = cv2.GaussianBlur(big.reshape(size[0], fine, size[1], fine).mean((1, 3)), (0, 0), .5)
    return image, cv2.dilate((image > .3).astype(np.uint8), np.ones((5, 5), np.uint8)).astype('float32')


def eyes(frame):
    """画面里还没点开的线索图标的位置，从左到右。只比图案和紧挨着的一圈，衣服颜色深浅都不影响。"""
    import cv2
    import numpy as np
    image, mask = _eye()
    high, wide = image.shape
    x0, y0, x1, y1 = BODY_AREA
    score = np.nan_to_num(cv2.matchTemplate(frame[y0:y1, x0:x1, :3].min(axis=2).astype('float32'), image,
                                            cv2.TM_CCOEFF_NORMED, mask=mask), posinf=0, neginf=0)
    found = []
    while True:
        _, best, _, (x, y) = cv2.minMaxLoc(score)
        if best < EYE:
            return sorted(found)
        found.append((x0+x+wide//2, y0+y+high//2))
        score[max(0, y-high//2):y+high//2+1, max(0, x-wide//2):x+wide//2+1] = 0
