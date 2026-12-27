"""共享视觉快照和受窗口约束的日常键鼠适配器。"""
from dataclasses import dataclass
from math import isfinite

from src.daily import Word, words_from_boxes
from src.daily_flow.actions import check_task_runtime, input_enabled
from src.daily_flow.template_match import Feature, unique_hit, valid_point
from src.daily_flow.modules.reward_types import (
    HOME, MENU, EVENTS, SIGN, MAIL, OVERLAY, UNKNOWN, ESC, CLOSE, LOCKED, OBSERVE_SIGNIN,
    SINGLE_CLAIM_MANUAL_DISMISS, FULL, PC, ROAM, Snapshot, Target,
)

# No actual template images are supplied. Every required feature must be
# registered locally in the existing OK FeatureSet before a real run.
FEATURES = {
    'home': Feature('sp_auto_home_anchor', (0, 0, 1, 1)),
    'menu': Feature('sp_auto_menu_anchor', (0, 0, 1, 1)),
    'events': Feature('sp_auto_events_anchor', (0, 0, .24, .14)),
    'sign': Feature('sp_auto_sign_anchor', (.88, .15, .96, .20)),
    'mail': Feature('sp_auto_mail_anchor', (.015, .025, .17, .13)),
    'overlay_title': Feature('sp_auto_reward_title', (.44, .17, .56, .25)),
    'overlay_hint': Feature('sp_auto_reward_close_hint', (.40, .87, .60, .93)),
    'events_entry': Feature('sp_auto_events_entry', (.16, .38, .25, .45)),
    'sign_entry': Feature('sp_auto_sign_entry', (.035, .225, .165, .315)),
    'mail_entry': Feature('sp_auto_mail_entry', (.72, .28, .755, .32)),
    'mail_ready': Feature('sp_mail_single_ready', (.79, .86, .95, .96)),
    'mail_done': Feature('sp_mail_single_done', (.79, .86, .95, .96)),
    'asset_ready': Feature('sp_auto_mail_asset_ready', (.334, .748, .374, .82)),
    'asset_done': Feature('sp_auto_mail_asset_done', (.334, .748, .374, .82)),
    # Match only a selection border/marker, not message text. Tighten locally.
    'mail_selected': Feature('sp_mail_selected', (.03, .115, .29, .85)),
}


def required_features(mode):
    common = ['overlay_title', 'overlay_hint']
    if mode == 'signin':
        return ['home', 'menu', 'events', 'sign', *common]
    if mode == 'mail':
        return ['home', 'menu', 'mail', *common]
    raise ValueError('未知奖励模块')


@dataclass(frozen=True)
class Profile:
    """Explicitly injected by an integrator AFTER controlled native validation.

    No config checkbox, video frame, or offline test may promote this by itself.
    close_point is a locally verified blank-area point, not supplied by the report.
    asset_ids are local item-icon features (no text, no mail content).
    """
    verified_steps: frozenset[str] = frozenset()
    close_point: tuple[int, int] | None = None
    asset_ids: tuple[Feature, ...] = ()
    sign_icons: tuple[tuple[int, Feature], ...] = ()
    # HOME/MENU coordinates were not supplied. A locally verified narrow anchor
    # must be provided rather than scanning an unverified full-screen region.
    navigation_anchors: tuple[tuple[str, Feature], ...] = ()
    execution_scope: str = LOCKED

    def feature(self, key):
        return dict(self.navigation_anchors).get(key, FEATURES[key])

    def permits(self, steps):
        return set(steps) <= self.verified_steps and valid_point(self.close_point)


def classify(frame, features, profile, mode):
    hit = lambda k: unique_hit(frame, features, profile.feature(k))
    # Missing overlay feature is NOT proof of absence. Both must exist.
    if not features or any(not features.feature_exists(profile.feature(k).name)
                           for k in required_features(mode)):
        return Snapshot(), hit
    overlay = [hit('overlay_title'), hit('overlay_hint')]
    if any(overlay):
        if all(overlay):
            if valid_point(profile.close_point):
                return Snapshot(OVERLAY, (Target(CLOSE, profile.close_point),)), hit
            if profile.execution_scope == SINGLE_CLAIM_MANUAL_DISMISS:
                return Snapshot(OVERLAY), hit
        return Snapshot(), hit
    pages = [(HOME, 'home'), (MENU, 'menu'), (EVENTS, 'events'),
             (SIGN, 'sign')]
    if mode == 'mail':
        pages.append((MAIL, 'mail'))
    found = [page for page, key in pages if hit(key) is not None]
    # EVENTS header can remain visible on SIGN; require dedicated sign anchor.
    if SIGN in found and EVENTS in found:
        found.remove(EVENTS)
    if len(found) != 1:
        return Snapshot(), hit
    page = found[0]
    targets = [Target(ESC, None)] if page in (HOME, MENU, EVENTS, SIGN, MAIL) else []
    for key in ({MENU: ('events_entry',) if mode == 'signin' else ('mail_entry',),
                 EVENTS: ('sign_entry',)}.get(page, ())):
        p = hit(key)
        if p is not None:
            targets.append(Target(key, p))
    return Snapshot(page, tuple(targets)), hit


class NativeRewardDriver:
    """Delegate to LiveInput's guarded primitives; journal is owned by gateway."""
    pending = None

    def __init__(self, native, task, lease, gateway, allowed_actions=None):
        self.native, self.task, self.lease, self.gateway = native, task, lease, gateway
        self.allowed_actions = None if allowed_actions is None else frozenset(allowed_actions)

    def guard(self, input_required=False):
        self.lease.assert_valid()
        check_task_runtime(self.task)
        if self.gateway.expired():
            raise RuntimeError('日常总超时')
        if input_required and not input_enabled(self.task):
            raise RuntimeError('自动执行未授权')

    def send(self, action, boxes):
        matches = [t for t in boxes if isinstance(t, Target) and t.key == action]
        if len(matches) != 1:
            raise RuntimeError('目标不唯一')
        target = matches[0]
        if self.allowed_actions is not None and action not in self.allowed_actions:
            raise RuntimeError('当前执行范围不允许该动作')
        self.guard(input_required=True)
        input_guard = lambda: self.guard(input_required=True)
        if action == ESC and target.point is None:
            self.native.send_reward_esc(input_guard)
        elif action != ESC and valid_point(target.point):
            self.native.send_reward_point(action, target.point, input_guard)
        else:
            raise RuntimeError('非法目标')


class NativeReader:
    def __init__(self, task, driver, profile, mode, *, page_reader=None):
        from src.daily_flow.frame_gate import FrameGate
        self.task, self.driver, self.profile, self.mode = task, driver, profile, mode
        self.gate = FrameGate()
        self.stamp = self.frame = None
        self.read_page = page_reader(mode) if page_reader else None

    def __call__(self, *, exit_page=None):
        self.driver.guard()
        native = self.driver.native
        native.check()
        # 待核验时直接向框架取帧，避免任务取帧时自动点击「模式切换」弹窗。
        frame = self.task.executor.next_frame() if exit_page else self.task.next_frame()
        # A real path needs a reviewed source timestamp, not an object-only fallback.
        stamp = getattr(self.task.executor, '_last_frame_time', None)
        if (not isinstance(stamp, (int, float)) or not isfinite(stamp) or stamp <= 0
                or (self.stamp is not None and stamp <= self.stamp)):
            raise RuntimeError('无独立新帧证据')
        frame = self.gate.accept(frame, self.task.executor, client_size=native.size)
        self.stamp, self.frame = stamp, frame
        from src.resolution import supported_size
        if (frame.shape[:2] != (1080,1920) or not supported_size(native.size) or
                abs(frame.shape[1]/frame.shape[0] - 16/9) >= .045 or
                self.task.executor.method.hwnd_window is not native.hwnd_window or
                native.hwnd_window.hwnd != native.target):
            raise RuntimeError('窗口绑定或画面尺寸变化')
        features = self.task.executor.feature_set
        if self.profile.execution_scope == PC:
            from src.daily_flow.modules.pc_ui import read_pc
            if exit_page:
                from src.daily_flow.mode_prompt import dialog_buttons
                if dialog_buttons(frame):
                    return Snapshot()
            result = read_pc(frame, self.task, features, self.mode, read_page=self.read_page, exit_page=exit_page)
            self.driver.guard()
            native.check()
            return result
        snapshot, hit = classify(frame, features, self.profile, self.mode)
        if self.mode == 'signin' and snapshot.page == SIGN:
            from src.daily_flow.modules.signin_reader import parse_sign
            boxes = self.task.ocr(frame=frame, threshold=.75, log=False, screenshot=False)
            words = tuple(words_from_boxes(boxes, frame.shape[1], frame.shape[0]))
            icons = {day: unique_hit(frame, features, spec)
                     for day, spec in self.profile.sign_icons
                     if f'signin:day{day:02}' in self.profile.verified_steps}
            snapshot = parse_sign(words, snapshot, icons)
        elif self.mode == 'mail' and snapshot.page == MAIL:
            from src.daily_flow.modules.mail_reader import read_mail_snapshot
            snapshot = read_mail_snapshot(frame, self.task, features, snapshot, hit, self.profile)
        self.driver.guard()
        native.check()
        return snapshot
