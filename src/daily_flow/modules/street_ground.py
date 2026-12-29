"""街上自己走到了哪里：把小地图一张张拼起来，新的一张对上去就知道。只读画面，不发输入，不用任何地图文件，也不留到下一次。

小地图随镜头转，正上方就是镜头正前方；拼的时候都转成刚开始那张的朝向。坐标是米：往右、往上，刚开始站的地方是 (0, 0)。
12-25 的三段 4K 实录里每张都对得上，走三分钟差不到 1 米；树影、路人、雨雪不影响它，所以走没走动看得很准。"""
import cv2
import numpy as np

from src.daily_flow.modules.marker_vision import MAP_AT, MAP_METRES

SIDE = 1600                             # 拼起来的地面多少像素见方，够往每个方向走 360 米
ARROW, RIM, HALF = 13, 66, 45           # 中间的箭头、没有方位字母的范围、每次拿多大一块去对
FASTEST = 7.                            # 每秒最多走多少米：只在走得到的地方找
GOOD = .6                               # 相似度。实录里对得上的多半在 .85 以上，最低 .66
ARC = 64                                # 任务白边至少要对上多少个点。12-26 录像最暗时约 80 个
SMALL, LARGE = 18, 115                  # 找白圈的半径范围。录像里约 78 像素


def _circle():
    y, x = np.mgrid[-RIM:RIM+1, -RIM:RIM+1]
    far = np.hypot(x, y)
    return ((far <= RIM) & (far > ARROW)).astype(np.uint8)


def _spokes():
    turn, radius = np.radians(np.arange(360)), np.arange(ARROW+4, RIM-4)
    return np.outer(radius, np.sin(turn)).astype(np.float32), -np.outer(radius, np.cos(turn)).astype(np.float32)


INSIDE, SPOKES, RADII = _circle(), _spokes(), np.arange(ARROW+4, RIM-4)[:, None]


def quest_area(area):
    """任务白圈内离边缘多少像素，圈外为负。只看小地图里侧，避开箭头和最外圈。"""
    b, _, r = cv2.split(area)
    light = cv2.min(b, r)
    smooth = cv2.GaussianBlur(light, (5, 5), 1)
    dx, dy = (cv2.Sobel(smooth, cv2.CV_32F, i, 1-i) for i in (1, 0))
    strength = cv2.magnitude(dx, dy)
    mid = len(area)//2
    y, x = np.ogrid[-mid:mid+1, -mid:mid+1]
    band = (x*x+y*y < RIM**2) & (x*x+y*y > 14**2)
    edge = (cv2.Canny(light, 100, 170) > 0) & (cv2.dilate(light, None) > 129) & (strength > 155)
    j, i = np.nonzero(edge & band)
    if len(i) < ARC:
        return None

    # 每段白边往亮的一侧找圆心。每四像素一格，圆心可以在图外。
    u, v = dx[j, i]/strength[j, i], dy[j, i]/strength[j, i]
    i, j = i-mid, j-mid
    radii = np.arange(SMALL, LARGE, 3, dtype=np.float32)[:, None]
    side = 2*((RIM+LARGE)//4+3)
    a, b = (np.rint((p+d*radii)/4).astype(np.int32)+side//2 for p, d in ((i, u), (j, v)))
    votes = np.bincount((b*side+a).ravel(), minlength=side**2).reshape(side, side)
    votes = cv2.GaussianBlur(votes.astype(np.float32), (5, 5), 1)
    row, col = np.nonzero((votes == cv2.dilate(votes, None)) & (votes > 3))
    if not len(row):
        return None
    top = np.argsort(votes[row, col])[-12:]
    a, b = (4*(p[top, None]-side//2) for p in (col, row))

    # 有多少边缘朝向同一处、半径也相同？先粗找，再用弧上的点拟合圆，排除直墙和图标。
    dist = np.hypot(i-a, j-b)
    inward = (a-i)*u+(b-j)*v > .93*dist
    hist = np.zeros((len(a), LARGE+5), np.float32)
    rows, cols = np.nonzero(inward & (dist < LARGE+4))
    np.add.at(hist, (rows, np.rint(dist[rows, cols]).astype(int)), 1)
    count = cv2.boxFilter(hist, -1, (7, 1), normalize=False)
    _, peak, _, (radius, k) = cv2.minMaxLoc(count[:, SMALL:LARGE])
    if peak < ARC:
        return None
    radius += SMALL
    distance = dist[k]
    for width in (4, 2):
        arc = (abs(distance-radius) < width) & inward[k]
        xx, yy = i[arc], j[arc]
        cx, cy, c = np.linalg.lstsq(np.column_stack((2*xx, 2*yy, np.ones(len(xx)))), xx*xx+yy*yy, rcond=None)[0]
        radius = np.sqrt(c+cx*cx+cy*cy)
        distance = np.hypot(i-cx, j-cy)
    support = ((abs(distance-radius) < 1.3) & inward[k]).sum()
    if SMALL <= radius <= LARGE and support >= ARC:
        depth = radius-np.hypot(x-cx, y-cy)
        # 用两像素宽的带子估算可见弧长，至少一半能对上，不能只凭几条屋檐拼成圆。
        if 4*support >= ((abs(depth) < 1) & band).sum():
            return depth


def _read(frame):
    """小地图的灰度图，以及哪些地方是地面：箭头和图标盖住的不算。"""
    (x, y, _), size = MAP_AT, 2*RIM+1
    area = frame[y-RIM:y+RIM+1, x-RIM:x+RIM+1, :3]
    if area.shape[:2] != (size, size):
        return None
    dark, light = area.min(axis=2).astype(np.int16), area.max(axis=2)
    blue, red = area[..., 0].astype(np.int16), area[..., 2].astype(np.int16)
    icon = (dark > 165) | (blue-red > 45) & (light > 110) | (red-blue > 40) & (light > 200)
    depth = quest_area(area)
    if depth is not None:
        icon |= depth >= -2   # 连同缩放时混入白边的像素一起去掉，既不拿来定位，也不拼进地面
    return cv2.cvtColor(area, cv2.COLOR_BGR2GRAY), INSIDE & (cv2.dilate(icon.astype(np.uint8), np.ones((5, 5), np.uint8)) == 0)


def _rays(picture, mask, x, y):
    """以 (x, y) 为中心展开成一圈圈，算好傅里叶变换：盖住的地方不算，越靠外的圈越长、分量越重。"""
    at = SPOKES[0]+np.float32(x), SPOKES[1]+np.float32(y)
    seen, a = cv2.remap(mask, *at, cv2.INTER_NEAREST).astype(np.float32), cv2.remap(picture, *at, cv2.INTER_LINEAR).astype(np.float32)
    return [np.fft.rfft(seen*part, axis=1) for part in (1, a, a*a)]


def _like(ground, picture):
    """picture 转 0～359 度时各有多像 ground。"""
    def total(i, j):
        return np.fft.irfft((ground[i]*np.conj(picture[j])*RADII).sum(axis=0), 360)
    n, a, b = np.maximum(total(0, 0), 1), total(1, 0), total(0, 1)
    return (total(1, 1)-a*b/n)/np.sqrt(np.maximum(total(2, 0)-a*a/n, 1)*np.maximum(total(0, 2)-b*b/n, 1))


def _alike(ground, known, picture, mask, least=.5):
    """picture 放在 ground 上每个位置有多像；两边看不清的地方都不算。能比的不到 least 就不比。"""
    def total(a, b):
        return cv2.matchTemplate(a, b, cv2.TM_CCORR)
    n = np.maximum(total(known, mask), 1)
    a, b = ground*known, picture*mask
    sa, sb = total(a, mask), total(known, b)
    spread = np.maximum(total(a*ground, mask)-sa*sa/n, 1)*np.maximum(total(known, b*picture)-sb*sb/n, 1)
    score = (total(a, b)-sa*sb/n)/np.sqrt(spread)
    score[n < least*mask.sum()] = -1
    return score


def _top(score):
    """最高处，精确到不足一个像素。"""
    _, best, _, (x, y) = cv2.minMaxLoc(score)

    def shift(line, k):
        if not 0 < k < len(line)-1 or (bend := line[k-1]-2*line[k]+line[k+1]) >= 0:
            return 0.
        return max(-.5, min(.5, .5*(line[k-1]-line[k+1])/float(bend)))
    return best, x+shift(score[y], x), y+shift(score[:, x], y)


class Ground:
    """ground(frame, t) → (往右多少米, 往上多少米, 镜头朝向多少度)；看不到小地图、对不上时为 None。"""

    def __init__(self):
        self.last = None

    def __call__(self, frame, t):
        seen = _read(frame)
        if seen is None:
            return None
        picture, mask = seen
        if self.last is None:
            self.ground, self.known = (np.zeros((SIDE, SIDE), np.uint8) for _ in range(2))
            self.last, self.t = (SIDE/2, SIDE/2, 0.), t
        else:
            found = self._fit(picture, mask, min(16, int(FASTEST*(t-self.t)/MAP_METRES)+3))
            if found is None:
                return None
            self.last, self.t = found, t
        self._add(picture, mask, *self.last)
        x, y, yaw = self.last
        return (x-SIDE/2)*MAP_METRES, (SIDE/2-y)*MAP_METRES, (yaw+180) % 360-180

    def _fit(self, picture, mask, reach):
        """在走得到的范围里由粗到细地对。"""
        x, y, _ = self.last
        if not 2*RIM+16 < min(x, y) <= max(x, y) < SIDE-2*RIM-16:
            return None
        best, n = (-1., x, y, 0.), 2*HALF+1

        def look(angles, reach):
            nonlocal best
            left, top = round(best[1])-HALF-reach, round(best[2])-HALF-reach
            part = slice(top, top+n+2*reach), slice(left, left+n+2*reach)
            ground, known = self.ground[part].astype(np.float32), self.known[part].astype(np.float32)
            for angle in angles:
                turn = cv2.getRotationMatrix2D((RIM, RIM), -angle, 1.)
                turn[:, 2] -= RIM-HALF
                score, right, down = _top(_alike(ground, known, cv2.warpAffine(picture, turn, (n, n)).astype(np.float32),
                                                 cv2.warpAffine(mask, turn, (n, n), flags=cv2.INTER_NEAREST).astype(np.float32)))
                best = max(best, (score, left+right+HALF, top+down+HALF, angle))
        for guess in self._headings(picture, mask):
            here, best = best, (-1., x, y, 0.)
            look((guess-4, guess, guess+4), reach)
            best = max(best, here)
            if best[0] > .75:
                break
        look((best[3]-2, best[3]+2), 2)
        look([best[3]+k for k in (-1, -.5, .5, 1)], 1)
        return best[1:] if best[0] >= GOOD else None

    def _headings(self, picture, mask):
        """镜头大致朝哪：多半没转；转了就看一圈圈的明暗转了多少。走开几米以后不一定准，所以给出最像的几个。"""
        x, y, yaw = self.last
        yield yaw
        like = _like(_rays(self.ground, self.known, x, y), _rays(picture, mask, RIM, RIM))
        for _ in range(3):
            yield (yaw := float(like.argmax()))
            like[np.arange(int(yaw)-12, int(yaw)+13) % 360] = -np.inf

    def _add(self, picture, mask, x, y, yaw):
        """把还没见过的地面补上去。"""
        n, left, top = 2*RIM+1, round(x)-RIM, round(y)-RIM
        turn = cv2.getRotationMatrix2D((RIM, RIM), -yaw, 1.)
        turn[:, 2] += x-round(x), y-round(y)
        part = slice(top, top+n), slice(left, left+n)
        fresh = (cv2.warpAffine(mask, turn, (n, n), flags=cv2.INTER_NEAREST) > 0) & (self.known[part] == 0)
        self.ground[part][fresh] = cv2.warpAffine(picture, turn, (n, n))[fresh]
        self.known[part][fresh] = 1
