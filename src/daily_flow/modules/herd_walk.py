"""传送以后，人在大地图上的哪里。"""
import cv2
import numpy as np

from src.daily_flow.modules import herd_map, map_travel, street_ui
from src.daily_flow.modules.street_way import ahead
from src.daily_flow.reconnect import monotonic
from src.daily_flow.walk_intent import wrap


def metres(point, origin):
    """图上一点在 origin 的东边、北边多少米。"""
    return (point[0]-origin[0])*street_ui.METRES, (origin[1]-point[1])*street_ui.METRES


def look_around(run):
    """落点不在图上时，按 M 看一眼以人为中心的地图，停稳以后关掉。"""
    before = shown = None

    def still(frame):
        nonlocal before, shown
        if not street_ui.ready(frame, run.task, None) or map_travel.panel_open(frame):
            before = None
            return False
        small = cv2.resize(frame[90:1000, 100:1800], None, fx=.1, fy=.1, interpolation=cv2.INTER_AREA).astype(np.int16)
        last, before = before, small
        if last is None or np.abs(last-small).mean() >= 1.5:
            return False
        shown = herd_map.beside(frame)
        return True

    run.native.activity_keys(('m',), .06, run.guard)
    if not run.wait(still, 6):
        if run.wait(run.walkable, 1):
            return None
        raise RuntimeError('没有确认能自由走动的大世界画面，已停下')
    run.native.send_reward_esc(run.guard)
    if not run.wait(run.walkable, 8):
        raise RuntimeError('没有确认能自由走动的大世界画面，已停下')
    return shown


def land(run, image):
    """在前往之前看到的大地图上认出人站的地方。太靠图边，就按 M 再看一眼，拼成更大的一张。

    返回定位函数和落点在 image 上的位置，认不出返回 None。"""
    def found(locator):
        return run.wait(lambda frame: run.walkable(frame) and locator.find(frame, monotonic()) is not None, 2)

    mask, pins = herd_map.cover(image), herd_map.pins(image)
    locator = herd_map.Locator(image, mask, pins)
    here = pins and found(locator)
    if here and herd_map.roomy(image, locator.last):
        return locator, locator.last
    if not run.walkable(run.frame()):
        raise RuntimeError('没有确认能自由走动的大世界画面，已停下')
    near = look_around(run)
    joined = near and herd_map.join(*near, image, mask)
    if not joined:
        return (locator, locator.last) if here else None
    wide, mask, (x, y), (dx, dy) = joined
    locator = herd_map.Locator(wide, mask, [(x+street_ui.CENTRE[0], y+street_ui.CENTRE[1])])
    if found(locator):
        return locator, (locator.last[0]-dx, locator.last[1]-dy)


class Where:
    """人离落点多少米，正北朝前。先在大地图上认；走进室内、被挡住认不出时，从上次认出的地方接着推算。"""

    def __init__(self, locator, ground):
        self.locator, self.ground, self.origin = locator, ground, locator.last
        self.tie = None

    def __call__(self, frame, now):
        near = self.ground(frame, now)
        if at := self.locator.find(frame, now):
            here = *metres(at, self.origin), at[2]
            if near:
                self.tie = near, here
            return here
        if near and self.tie:
            (a, b, was), (x, y, yaw) = self.tie
            u, v = ahead(yaw-was)
            dx, dy = near[0]-a, near[1]-b
            x, y = x+dx*v+dy*u, y-dx*u+dy*v
            k = street_ui.METRES
            self.locator.last = self.origin[0]+x/k, self.origin[1]-y/k      # 接着在推算出的地方附近认
            return x, y, wrap(yaw+near[2]-was)
