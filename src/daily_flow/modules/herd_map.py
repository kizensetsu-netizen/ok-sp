"""前往之前看到的大地图。只用左侧图面，位置按 1080p 像素，向右、向下为正。"""
from math import dist, inf

import cv2
import numpy as np

from src.daily_flow.modules import street_ground, street_map
from src.daily_flow.modules.street_ui import CENTRE, METRES
from src.daily_flow.walk_intent import wrap

RIGHT = 1320
SCALE = .72     # 同一段街道在小地图和大地图上的像素比，量自图钉周围的街道
HALF = 67
PAD = HALF+80


def capture(frame):
    """保留已核对面板的这一帧。取帧检查已将三档分辨率统一到 1080p。"""
    if isinstance(frame, np.ndarray):
        return frame[:, :RIGHT, :3].copy()


def beside(frame):
    """按 M 打开的地图以人为中心，没有说明栏。右边的缩放条和筛选按钮算看不清。"""
    image = frame[..., :3].copy()
    mask = cover(image)
    mask[300:760, 1830:] = 1
    mask[930:, 1820:] = 1
    return image, mask


def roomy(image, point):
    """离图边还有五十多米。再近，小地图有一半在图外，走几步就认不出了。"""
    x, y = point
    return 140 <= x <= image.shape[1]-140 and 230 <= y <= image.shape[0]-140


def join(near, near_mask, far, far_mask):
    """两张图比例相同、都朝正北，只差平移。返回拼好的图、遮罩，和两张图左上角在新图里的位置；对不准为 None。"""
    def shrink(image, mask, k):
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        gray, covered = (cv2.resize(a, None, fx=k, fy=k, interpolation=cv2.INTER_AREA) for a in (gray, mask))
        known = (covered == 0).astype('f')
        return _detail(gray, known), known

    k = .25
    (a, seen_a), (b, seen_b) = shrink(near, near_mask, k), shrink(far, far_mask, k)
    h, w = b.shape
    score = street_ground._alike(np.pad(a, ((h, h), (w, w))), np.pad(seen_a, ((h, h), (w, w))), b, seen_b, .06)
    best, u, v = street_ground._top(score)
    cv2.circle(score, (round(u), round(v)), 6, -1, -1)
    if best < .6 or score.max() > best-.13:
        return None
    dx, dy = round((u-w)/k), round((v-h)/k)
    # 缩小以后差几个像素，再用原大的重叠部分对准
    left, top = max(0, dx), max(0, dy)
    right, bottom = min(near.shape[1], dx+far.shape[1]), min(near.shape[0], dy+far.shape[0])
    if min(right-left, bottom-top) < 80:
        return None
    (a, seen_a), (b, seen_b) = shrink(near, near_mask, 1), shrink(far, far_mask, 1)
    pad = 8
    part = np.s_[top-dy:bottom-dy, left-dx:right-dx]
    wide = np.s_[top:bottom+2*pad, left:right+2*pad]
    best, u, v = street_ground._top(street_ground._alike(np.pad(a, pad)[wide], np.pad(seen_a, pad)[wide], b[part], seen_b[part], .3))
    if best < .6:
        return None
    dx, dy = dx+round(u)-pad, dy+round(v)-pad
    x, y = min(0, dx), min(0, dy)
    size = (max(near.shape[0], dy+far.shape[0])-y, max(near.shape[1], dx+far.shape[1])-x)
    image, mask = np.zeros((*size, 3), np.uint8), np.ones(size, np.uint8)
    for picture, covered, i, j in (far, far_mask, dx-x, dy-y), (near, near_mask, -x, -y):
        spot = np.s_[j:j+picture.shape[0], i:i+picture.shape[1]]
        image[spot][covered == 0] = picture[covered == 0]
        mask[spot][covered == 0] = 0
    # 地名和图标跟着地图走，两张图上在同一处。远的那张上沿偏暗，认不全，照近的这张遮。中间是人的箭头，不算
    marks = icons(near)
    u, v = map(int, CENTRE)
    marks[v-35:v+36, u-35:u+36] = 0
    mask[-y:-y+near.shape[0], -x:-x+near.shape[1]] |= marks
    return image, mask, (-x, -y), (dx-x, dy-y)


def pins(image):
    """两圈四角星，下面有尖角。只用蓝色图钉推断落点。"""
    star = np.zeros((45, 33), np.uint8)
    for x, y, u, v in ((14, 18, 4, 6), (7, 9, 2, 3)):
        points = [(0, -y), (u, -v), (x, 0), (u, v), (0, y), (-u, v), (-x, 0), (-u, -v)]
        cv2.polylines(star, [np.int32(points)+(16, 19)], True, 255, 2)
    cv2.polylines(star, [np.int32([(8, 4), (0, 24), (-8, 4)])+(16, 19)], False, 245, 2)
    score = cv2.matchTemplate(image[..., 1], cv2.GaussianBlur(star, (5, 5), .9), cv2.TM_CCOEFF_NORMED)
    top = cv2.dilate(score, np.ones((29, 29), np.uint8))
    found = []
    for j, i in zip(*np.where((score >= .46) & (score == top))):
        x, y = int(i)+16, int(j)+19
        b, _, r = map(int, image[y, x, :3])
        if b-r > 75 and b > 130:
            found.append((x, y))
    return found


def icons(image):
    b, g, r = cv2.split(image[..., :3].astype(np.int16))
    ink = (b > 163) & (g > 168) | (b-r > 32) & (b > 100) | (r > 209) & (g > 183)
    ink = cv2.morphologyEx(ink.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((13, 13), np.uint8))
    return cv2.dilate(ink, np.ones((11, 11), np.uint8))


def plates(image, mask):
    """城区名字垫着一块深色的板，比周围暗得多。连板一起遮，不然那一块和小地图对不上。"""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    for x, y, w, h, _ in cv2.connectedComponentsWithStats(mask)[2][1:]:
        if not (36 <= h <= 56 and w >= 60):
            continue

        def around(dx, dy):
            return np.s_[max(0, y-dy):y+h+dy, max(0, x-dx):x+w+dx]
        inner, outer = np.zeros((2, *gray.shape), np.uint8)
        inner[around(14, 8)] = 1
        inner[around(0, 0)] = 0
        outer[around(55, 40)] = 1
        outer[around(36, 24)] = 0
        if inner.any() and outer.any() and np.median(gray[inner > 0]) < .6*np.median(gray[outer > 0]):
            mask[around(34, 20)] = 1


def cover(image):
    mask = icons(image)
    plates(image, mask)
    mask[500:760, :605] = 1      # 日志小窗，会随日志行数增高
    mask[:90] = 1
    mask[90:108, :510] = 1
    mask[-40:, :330] = 1
    return mask


def _ring():
    # 方位字母随图一起转。把外圈每隔一度转到正上方，取字母和深色圆底。
    a = np.radians(np.arange(360))[:, None]
    y, x = np.mgrid[-7:8, -7:8].reshape(2, -1)
    u, v = np.sin(a), np.cos(a)
    return (84.5+(79-y)*u+x*v).astype('f'), (85-(79-y)*v+x*u).astype('f'), np.hypot(x, y)


U, V, RADIUS = _ring()


def north(area):
    """四个圆底同时对上，按 E 左边的竖线和 N 的斜线分辨北方。最像的排前面，最多三个。

    标记压在字母旁边时，最像的那个会偏几度。偏了街景就对不上，再试后面的。"""
    ring = cv2.remap(area[..., 1], U, V, cv2.INTER_LINEAR).astype('f')
    rise = ring[:, RADIUS < 4].mean(1)-ring[:, (RADIUS > 5) & (RADIUS < 7)].mean(1)
    score = rise.reshape(4, 90).mean(0)
    found = []
    while len(found) < 3 and score.max() >= 26:
        k = int(score.argmax())
        letters = ring[k::90].reshape(4, 15, 15)[:, 3:12, 3:12]
        east = letters[:, 1:7, 1:4].mean((1, 2))-letters[:, 1:7, 5:8].mean((1, 2))
        diagonal = letters[:, 4:7, 5:8].mean((1, 2))-letters[:, 4:7, 2:5].mean((1, 2))
        found.append(k+90*int((diagonal+np.roll(east, -1)).argmax()))
        score[(k+np.arange(-3, 4)) % 90] = -inf
    return found


def _detail(gray, mask):
    """去掉地图上方的渐暗和地名的底色。图标不计入周围亮度。"""
    gray = gray.astype('f')
    mean = cv2.blur(gray*mask, (25, 25))/np.maximum(.01, cv2.blur(mask, (25, 25)))
    return (gray-mean)*mask


class Locator:
    """落地只在图钉周围找。以后只查从上次位置能走到的地方，对不上或有两个解就返回 None。"""

    def __init__(self, image, mask, starts):
        self.starts = starts
        self.last = None
        self.seen = 0.
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        gray, covered = (cv2.resize(a, None, fx=SCALE, fy=SCALE, interpolation=cv2.INTER_AREA) for a in (gray, mask))
        self.known = (covered == 0).astype('f')
        self.picture = np.pad(_detail(gray, self.known), PAD)
        self.known = np.pad(self.known, PAD)

    def find(self, frame, now):
        # 图钉可能正好在图边上，只露出一小半
        return self._find(frame, now) or self._find(frame, now, .3)

    def _find(self, frame, now, least=.5):
        area = street_map._map(frame)
        if area is None:
            return None
        mask = (1-icons(area))*(street_map.RADII <= HALF)*(street_map.RADII > 15)
        if mask.sum() < 3500:
            return None
        gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY)
        reach = 24 if self.last is None else min(80, round((street_ground.FASTEST*(now-self.seen)+1)*SCALE/METRES))
        for n, guess in enumerate(north(area)):
            if hit := self._fit(gray, mask, reach, guess, least, sure=not n and least >= .5):
                here, angle = hit
                self.last, self.seen = tuple(float(p)/SCALE for p in here), now
                return *self.last, wrap(-angle)

    def _fit(self, gray, mask, reach, guess, least, sure):
        # 字母有时被别的图标遮住。四个方位都比一遍，街景也要只有一个解。
        hits = []
        for a in range(guess, guess+360, 90):
            turn = cv2.getRotationMatrix2D((85, 85), a, 1.)
            turn[:, 2] -= 85-HALF
            size = (2*HALF+1,)*2
            known = cv2.warpAffine(mask, turn, size, flags=cv2.INTER_NEAREST).astype('f')
            detail = _detail(cv2.warpAffine(gray, turn, size), known)
            if detail.std() < 6:
                continue
            for point in self.starts if self.last is None else [self.last]:
                x, y = (round(p*SCALE) for p in point)
                side = HALF+reach
                part = np.s_[PAD+y-side:PAD+y+side+1, PAD+x-side:PAD+x+side+1]
                # 推算的位置跑到图外时，剩下的一小块比不了，当作没读到。
                if min(PAD+y, PAD+x) < side or min(self.picture[part].shape[:2]) < 2*HALF+1:
                    continue
                score = street_ground._alike(self.picture[part], self.known[part], detail, known, least)
                best, u, v = street_ground._top(score)
                if dist((u, v), (reach, reach)) > reach:
                    continue
                cv2.circle(score, (round(u), round(v)), 7, -1, -1)
                hits.append((best, float(score.max()), (x+u-reach, y+v-reach), a))
        if not hits:
            return None
        best, other, here, angle = max(hits)
        # 方位字母和街景不一致时，街景要更清楚，露出来的少也一样。相邻的第二个峰也不能太像。
        if best < (.53 if sure and angle == guess else .65) or other > best-.13 or sum(s > best-.13 for s, *_ in hits) > 1:
            return None
        return here, angle
