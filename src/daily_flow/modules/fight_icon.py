"""目标行「击败所有敌人：0/2」：左侧的红底交叉剑证明在战斗，右侧两个数字相同证明已打完。

街头揭发和剧情里的战斗没有倒计时，靠图标确认目标是「击败敌人」。图标是圆的，只比圆内：四角透出后面的街景，天空一亮就对不上。
最后一个敌人倒下后图标还会留约 2 秒，所以另看数字。cleared 不认具体是几，只比较斜杠两边的字形；single 只认「0/1」。
倒计时消失后由 full 读文字。"""
import re
from pathlib import Path
from unicodedata import normalize

import numpy as np

BOX = (20, 235, 90, 308)  # 1080p 坐标
SCORE = .70  # 12-26 实录：战斗中 0.83～1.00，其余画面最高 0.41
DISC = 13.2  # 图标圆的半径
RED = 20  # 图标范围内红色比蓝、绿的平均值至少高这么多；实测真图标 33 以上
SLASH = .65  # 斜杠不在原位（别的文字、被特效盖住）就不判断
CELL = 13    # 一个数字的宽度；左边是两位数时，斜杠也往右移这么多
MORE = .50   # 右边数字之后那一格每行最亮的笔画，与左边数字相比：后面空着 0.35 以下，还有一位数字 0.72 以上
SAME = .75   # 两个字形的相似度：相同 0.76 以上，不同最高 0.74（4 和 1）
STROKE = .40  # 对齐后单个笔画的最大差：相同多在 0.30 以下，不同 0.48 以上；1/4、3/8、0/4 靠它分开
SIMPLE = .60
LINE = (72, 250, 338, 294)  # 图标右边的目标文字和数字，四周留出随画面浮动的几像素
INK = 200
_ASSETS = Path(__file__).resolve().parents[3]/'assets/templates'
_cache = {}


def _image(name, flag):
    if name not in _cache:
        import cv2
        path = _ASSETS/name
        _cache[name] = cv2.imdecode(np.fromfile(path, np.uint8), flag) if path.is_file() else None
    return _cache[name]


def _inside(area, icon):
    """圆内最像的地方有多像，左上角在哪。"""
    import cv2
    edge = np.arange(len(icon))-(len(icon)-1)/2
    disc = (np.hypot(edge, edge[:, None]) <= DISC).astype(np.uint8)
    score = cv2.matchTemplate(area, icon, cv2.TM_CCOEFF_NORMED, mask=disc if icon.ndim == 2 else cv2.merge([disc]*3))
    score[~(score <= 1.001)] = -1       # 整块一个颜色的地方算不出来，得数没有意义
    _, best, _, at = cv2.minMaxLoc(score)
    return best, at


def _locate(frame):
    """图标左上角；没有图标时为 None。整行文字随图标一起左右浮动几像素。"""
    import cv2
    icon = _image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR)
    if icon is None:
        return None
    x, y, r, b = BOX
    area = frame[y:b, x:r, :3]
    score, at = _inside(area, icon)
    if score < SCORE:
        # 火光和红色滤镜把背景染得和红底图标差不多，彩色比对会掉到 0.47；只看三个颜色里最暗的一个仍有 0.70 以上。
        score, at = _inside(area.min(2), icon.min(2))
        blue, green, red = area[at[1]:at[1]+icon.shape[0], at[0]:at[0]+icon.shape[1]].mean((0, 1))
        if red-max(blue, green) < RED:
            return None
    return (x+at[0], y+at[1]) if score >= SCORE else None


def visible(frame):
    return _locate(frame) is not None


def _spread(glyph):
    low, high = np.percentile(glyph, (30, 97))
    return (glyph.astype(np.float32)-low)/max(20, high-low)


def _count(frame):
    """目标行的数字：最暗颜色的图、它的笔画、斜杠左上角 x 和 y、左边数字的宽度；斜杠看不清时为 None。"""
    import cv2
    at, slash = _locate(frame), _image('sp_auto_fight_slash_1920x1080_234_260.png', cv2.IMREAD_GRAYSCALE)
    if at is None or slash is None:
        return None
    # 白字取三个颜色里最暗的一个，火光和红色滤镜就不会显得和字一样亮。
    line = frame[at[1]-5:at[1]+35, at[0]:at[0]+270, :3].min(2)
    strokes, slash = (cv2.morphologyEx(a, cv2.MORPH_TOPHAT, np.ones((9, 9), np.uint8)) for a in (line, slash))
    _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(strokes[3:36, 188:226], slash, cv2.TM_CCOEFF_NORMED))
    if score < SLASH:
        return None
    return line, strokes, x+188, y+3, CELL if x < 13 else 2*CELL


def _longer(strokes, x, y, wide):
    """右边的数字比左边多一位：「1/12」的第一个字形和左边相同，也没打完。
    数字从上到下每一行都有笔画，背景里的亮点没有，所以比较各行的中位数。"""
    left, after = strokes[y:y+20, x-11:x+2], strokes[y:y+20, x+8+wide:x+20+wide]
    return np.median(after.max(1)) > MORE*np.median(left.max(1))


def _same(area, glyph):
    """area 里有没有和 glyph 一样的数字。"""
    import cv2
    _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(area, glyph, cv2.TM_CCOEFF_NORMED))
    if score < SAME:
        return False
    high, wide = glyph.shape
    gap = cv2.blur(_spread(area[y:y+high, x:x+wide])-_spread(glyph), (3, 3))
    return float(np.abs(gap[1:-1, 1:-1]).max()) <= STROKE


def cleared(frame):
    """「2/2」「12/12」这类两边相同的数字。看不清时为 False，由图标消失来停手。"""
    count = _count(frame)
    if count is None or _longer(*count[1:]):
        return False
    line, _, x, y, wide = count
    return _same(line[y-2:y+22, x+7:x+11+wide], line[y:y+20, x+2-wide:x+2])


def single(frame):
    """「0/1」。去掉背景只比笔画，左右两个数字分开认：连着斜杠一起比，「0/4」也有 0.90。"""
    import cv2
    count, mark = _count(frame), _image('sp_auto_fight_single_1920x1080_222_259.png', cv2.IMREAD_GRAYSCALE)
    if count is None or mark is None or count[4] != CELL or _longer(*count[1:]):
        return False
    _, strokes, x, y, _ = count
    return (_same(strokes[y-2:y+22, x-13:x+3], mark[2:22, 1:13])
            and _same(strokes[y-2:y+22, x+7:x+24], mark[2:22, 21:34]))


def progress(frame, task):
    """目标行「击败……：3/10」的两个数字，读不出时为 None。读一次约 40 毫秒。"""
    import cv2
    if not callable(getattr(task, 'ocr', None)):
        return None
    x, y, r, b = LINE
    line = frame[y:b, x:r, :3]
    strokes = cv2.morphologyEx(line.min(2), cv2.MORPH_TOPHAT, np.ones((9, 9), np.uint8))
    if np.count_nonzero(strokes > 45) < INK:
        return None  # 演出时整行都没有，不必读
    words = task.ocr(frame=cv2.resize(line, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC),
                     threshold=.85, log=False, screenshot=False) or ()
    text = normalize('NFKC', ''.join(w.name for w in sorted(words, key=lambda w: w.x)))
    count = re.search(r'击败.*?(\d+)/(\d+)$', ''.join(text.split()))
    return count.groups() if count else None


def full(frame, task):
    """目标行读作「击败……：10/10」这类两边相同的数字时返回该数字，「9/10」和读不出时为 None。

    最后一击的闪光会盖住交叉剑约 1 秒，字仍读得清，所以不看图标。只在倒计时消失后使用。"""
    done, total = progress(frame, task) or (None, None)
    return done if done and done == total != '0' else None


def _e_cap(key):
    """四边都比内侧亮。另查 E 的中横和底横，尤其要排除 F。"""
    return (min(key[1:3, 4:16].mean()-key[3:5, 4:16].mean(),
                key[19:, 4:16].mean()-key[17:19, 4:16].mean(),
                key[5:16, :2].mean()-key[5:16, 3:5].mean(),
                key[5:16, 18:].mean()-key[5:16, 15:17].mean()) >= 10
            and key[10:12, 10:13].mean()-key[7:9, 10:13].mean() >= 20
            and key[15:17, 10:14].mean()-key[13:15, 10:13].mean() >= 20)


def e_key(frame):
    """亮地和技能光会透过键帽外沿。只用内部字形定位，再核对同一位置的键框。"""
    import cv2
    mark = _image('sp_auto_combat_e_key_1920x1080_1758_887.png', cv2.IMREAD_GRAYSCALE)
    if mark is None:
        return None
    # 缩放后细笔画发虚，模板也稍作柔化。四档缩放实测字形最低 0.830，无键背景最高 0.754。
    letter = cv2.GaussianBlur(mark[3:-3, 3:-3], (3, 3), .6)
    found = None
    # 键帽 20×21，中心在 (1768, 897) 或 (1828, 897)，左右浮动 8、上下浮动 5。
    for left in (1750, 1810):
        area = cv2.cvtColor(frame[882:913, left:left+36, :3], cv2.COLOR_BGR2GRAY)
        scores = cv2.matchTemplate(area[3:-3, 3:-3], letter, cv2.TM_CCOEFF_NORMED)
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if score >= .78 and _e_cap(area[y:y+21, x:x+20]):
            if found is not None:
                return None
            found = left+x+10, round(882+y+10.5)  # 与整键匹配一样对中心取整
    return found


def simple_mode(frame):
    """右侧的「简化模式」和圆形图标。去掉背景只比笔画：街头战斗 0.76 以上，没有这行字的对决强敌最高 0.34。
    按键栏有两种布局，左右差 60 像素，两处都要找。"""
    import cv2
    mark = _image('sp_auto_fight_simple_1920x1080_1814_497.png', cv2.IMREAD_GRAYSCALE)
    if mark is None:
        return False
    strokes = cv2.morphologyEx(frame[483:541, 1730:1920, :3].min(2), cv2.MORPH_TOPHAT, np.ones((9, 9), np.uint8))
    return float(cv2.matchTemplate(strokes, mark, cv2.TM_CCOEFF_NORMED).max()) >= SIMPLE
