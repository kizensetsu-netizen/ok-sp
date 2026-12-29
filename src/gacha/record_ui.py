"""「破幕记录」要读的画面：主菜单里的入口、破幕页的记录图标、记录页的卡池、页码和每一行。只读画面，不发输入。

坐标为 1920×1080，取自 4K 实录（未入库）。记录页是不透明的平面，同一页再打开一次，一个像素都不差。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from unicodedata import normalize

from src.daily_flow.ocr import UID_AREA, find, read, uid
from src.daily_flow.template_match import Feature, unique_hit
from src.gacha.names import STARS, closest
from src.gacha.sheets import Row

POOLS = {'2001': '限时剧目', '3001': '限时独白', '1001': '固定剧目', '1002': '固定独白', '4001': '首演剧目'}   # 游戏里的叫法
# 点击位置。破幕页上只点记录图标，它的位置现找，不写在这里
FIELD, NEXT = (1010, 379), (1061, 799)      # 记录页的「破幕类型」下拉框、右翻页
BACK = (858, 799)                           # 左翻页，只看亮不亮
MENU_FIRST = (241, 517)                     # 主菜单第二页左边的箭头，翻回第一页
# 文字区域
ENTRY_AREA = (1290, 455, 1425, 508)         # 主菜单第一页的「破幕」
STAGE_AREA, PULL_AREA = (102, 40, 240, 92), (1190, 960, 1870, 1020)     # 破幕页的页名，左边避开花饰的尖角；两个破幕按钮，只认不点
BOX_AREA, FIELD_AREA = (860, 255, 1040, 312), (535, 360, 760, 400)      # 记录页的标题；正在看的卡池
OPTION_AREA, ROW = (535, 418, 760, 672), 442     # 下拉框展开后的五个卡池，最后一个只露出上半截；第一个的中线，往下每隔 52 一个
HEAD_AREA, BUSY_AREA = (1250, 460, 1430, 497), (845, 455, 1075, 512)    # 表头「破幕时间」；「网络繁忙」的提示
ICON = Feature('sp_auto_gacha_record', (200/1920, 950/1080, 800/1920, 1025/1080))
# 表格
LINES, TOP, STEP, HALF = 5, 526, 46.6, 15   # 每页最多 5 行，第一行的中线，行距，一行取上下各多少
NAME, POOL, TIME, NUMBER = (624, 896), (965, 1130), (1234, 1445), (880, 781, 1040, 817)
GAP = 6                                     # 字与字之间最多空 4，UP 标记前面空 9 以上
KEPT = timedelta(days=200)                  # 游戏只留最近半年


@dataclass(frozen=True)
class Page:
    number: int     # 「1/8」的 1
    total: int
    pool: str       # 第一行写着的卡池；一行都没有时为空
    rows: tuple[Row, ...]


def entry(frame, task):
    """主菜单第一页的「破幕」。"""
    return find(frame, task, ENTRY_AREA, '破幕')


def stage(frame, task):
    """破幕页上记录图标的位置。页名、两个破幕按钮和图标都认出来才给。"""
    words = [''.join(text for text, _ in read(frame, task, area)) for area in (STAGE_AREA, PULL_AREA)]
    if words[0] != '破幕' or '破幕1次' not in words[1] or '破幕10次' not in words[1]:
        return None
    return unique_hit(frame, task.executor.feature_set, ICON, .84)


def box(frame, task):
    """记录页开着。"""
    return find(frame, task, BOX_AREA, '破幕记录') is not None


def opened(frame, task):
    """记录页开着，表头也显示出来了。标题里带「破幕记录」的公告没有表头。"""
    return box(frame, task) and find(frame, task, HEAD_AREA, '破幕时间') is not None


def chosen(frame, task):
    """下拉框里写着的卡池。"""
    return ''.join(text for text, _ in read(frame, task, FIELD_AREA))


def options(frame, task):
    """下拉框展开后的卡池：{名字: 位置}，没展开是空的。最后的「固定独白」只露出上半截，小窗口里认不出，按前两个的间隔往下数一个。"""
    found = {name: point for name, point in read(frame, task, OPTION_AREA) if name in POOLS.values()}
    if '首演剧目' in found and '固定剧目' in found:
        x, y = found['固定剧目']
        found['固定独白'] = x, round(y+.8*(y-found['首演剧目'][1]))
    return found


def lacks(frame, task, name):
    """下拉框展开着，从第一行到「固定独白」一行不缺，却没有这个卡池。中间空着一行的是字没认出来，不算。"""
    found = options(frame, task)
    rows = sorted(y for _, y in found.values())
    return (name not in found and '固定独白' in found and rows[0] < ROW+20
            and all(below-above < 70 for above, below in zip(rows, rows[1:])))


def busy(frame, task):
    """翻得太快时弹出的「网络繁忙，请稍后再试」。"""
    return find(frame, task, BUSY_AREA, '网络繁忙') is not None


def table(frame):
    """五行的画面，用来看翻过去了没有。"""
    return frame[TOP-HALF:TOP+201, 434:1486, :3]    # 不含上面的表头，提示「网络繁忙」时那里会被盖住


def page(frame, task):
    """正在看的这一页；还在加载、有一处没认清或前后矛盾时为 None。"""
    return _look(frame, task)[0]


def doubt(frame, task):
    """这一页显示出来了却不算数，是哪一处没认清；还没显示出来、或者认得出时是空的。"""
    return _look(frame, task)[1]


def _look(frame, task):
    """(这一页, 哪一处没认清)，至少有一样是空的。"""
    import cv2
    import numpy as np
    shown = _shown(frame)
    if shown is None or not shown and find(frame, task, HEAD_AREA, '破幕时间') is None:
        return None, ''
    names = [_name(_cell(frame, line, NAME)) for line in range(shown)]
    if None in names:
        return None, f'第 {names.index(None)+1} 行的名字'
    # 要读的挤在一张图上，一次读完：每行是名字和时间，最下面是页码和第一行的卡池。时间换个大小再摆一份，两份一样才算
    high = 2*HALF+8
    sheet = np.full((high*(shown+1), 940, 3), 217, np.uint8)

    def place(line, x, cell):
        sheet[high*line:high*line+cell.shape[0], x:x+cell.shape[1]] = cell
    for line, (name, _, _) in enumerate(names):
        when = _cell(frame, line, TIME)
        place(line, 0, name)
        place(line, 300, when)
        place(line, 590, cv2.resize(when, None, fx=1.2, fy=1.2))
    x0, y0, x1, y1 = NUMBER
    place(shown, 0, frame[y0:y1, x0:x1, :3])
    place(shown, 300, _cell(frame, 0, POOL))
    words = {}
    for text, (x, y) in sorted(read(sheet, task, (0, 0, 940, len(sheet)), scale=1.5), key=lambda word: word[1]):
        spot = y//high, (x >= 300)+(x >= 590)
        words[spot] = words.get(spot, '')+text
    number, pool = _number(words.get((shown, 0), '')), words.get((shown, 1), '')
    if not number:      # 和别的字挤在一起没认清，单独放大再看一次
        again = sorted(read(frame, task, NUMBER, scale=2.5), key=lambda word: word[1])
        number = _number(''.join(text for text, _ in again))
    if not number or shown and pool not in POOLS.values():
        return None, '卡池名' if number else '页码'
    number, total = number
    if _lit(frame, NEXT) != (number < total) or _lit(frame, BACK) != (number > 1):    # 页码读错时和箭头对不上
        return None, '翻页箭头'
    if shown < LINES and number < total:
        return None, '行数'
    rows = [_row(task, *names[line], *(words.get((line, column), '') for column in range(3))) for line in range(shown)]
    unclear = next((f'第 {line} 行的{row}' for line, row in enumerate(rows, 1) if isinstance(row, str)), '')
    return None if unclear else Page(number, total, pool if shown else '', tuple(rows)), unclear


def _cell(frame, line, column):
    middle = round(TOP+STEP*line)
    return frame[middle-HALF:middle+HALF, column[0]:column[1], :3]


def _shown(frame):
    """显示着几行。时间都是黑字，一行有 700 到 1000 个深色点，窗口越小字越淡；加载时会整个变淡，有一行说不清就是 None。"""
    import numpy as np
    state = []
    for line in range(LINES):
        black = int((_cell(frame, line, TIME).max(2) < 150).sum())
        blank = _ink(_cell(frame, line, NAME)).max() < 20
        if black < 400 and not blank:
            return None
        state.append(black >= 400)
    return sum(state) if state == sorted(state, reverse=True) else None


def _ink(cell):
    """每个点和底色差多少。"""
    import numpy as np
    return np.abs(cell-np.median(cell, (0, 1))).max(2)


def _name(cell):
    """名字这一格：(去掉标记的画面, 星级, 是不是 UP)。三星黑字、四星紫字、五星金字，UP 右边多一个金色双箭头。"""
    import numpy as np
    ink = _ink(cell) > 40
    columns = np.flatnonzero(ink.any(0))
    breaks = np.flatnonzero(np.diff(columns) > GAP)
    if not len(columns) or len(breaks) > 1:
        return None
    up, cell = len(breaks) == 1, cell.copy()
    if up:
        mark = columns[breaks[0]+1]
        if not 10 <= columns[-1]-mark < 20 or _star(cell[:, mark:][ink[:, mark:]]) != 5:
            return None
        cell[:, mark-2:], ink[:, mark:] = np.median(cell, (0, 1)), False
    star = _star(cell[ink])
    return (cell, star, up) if star else None


def _star(ink):
    """按字的颜色分星级，说不清为 0。实录：黑字的红绿蓝最多差 20，紫字 56 到 79，金字 97 到 120。"""
    import numpy as np
    blue, green, red = np.median(ink, 0)
    if max(blue, green, red)-min(blue, green, red) < 40:
        return 3
    return 4 if blue > red > green else 5 if red > green > blue else 0


def _number(text):
    """「23/29」→ (23, 29)，读不成是 None。页数多了以后，斜线常被认成全角的「／」，2560×1440 和 4K 的窗口里最多。"""
    found = re.fullmatch(r'(\d+)/(\d+)', normalize('NFKC', text))
    return found and tuple(map(int, found.groups()))


def _lit(frame, point):
    """翻页箭头亮着：黑底；到头了是灰底。"""
    import numpy as np
    x, y = point
    return bool(np.median(frame[y-9:y+10, x-9:x+10, :3].max(2)) < 90)


def _row(task, cell, star, up, name, time, again):
    """一条记录；认不清时是「名字」或「时间」。"""
    name, digits = closest(name), re.sub(r'\D', '', time)
    if len(digits) != 14 or digits != re.sub(r'\D', '', again):
        return '时间'
    if STARS.get(name, 0) not in (0, star):
        return '名字'
    if name not in STARS:       # 名单里没有的名字：换个大小再读一次，一样才照着存
        other = ''.join(text for text, _ in read(cell, task, (0, 0, cell.shape[1], cell.shape[0]), scale=2.5))
        if not name or closest(other) != name:
            return '名字'
    try:
        when = datetime.strptime(digits, '%Y%m%d%H%M%S')
    except ValueError:
        return '时间'
    now = datetime.now()
    return Row(name, str(when), star, up) if now-KEPT < when < now+timedelta(days=1) else '时间'
