"""打轴：按「打轴」页里选中的那套轴走，画面上方一直显示现在该按什么、后面几步是什么。

「谁来打」选「只提醒，我自己打」时，只看画面和玩家按的键，不发送任何输入。选「程序打」时，有倒计时的战斗由程序照着打，
化解和闪避仍由战斗循环先处理；玩家一动手程序就让开，箭头改为跟着玩家走，松手后从箭头那里接着打。
和自动战斗（常驻）同时只开一项。

游戏的操作模式：「只提醒」不挑。「程序打」看右侧有没有「简化模式」一行：有就按住左键，游戏自己连招；
没有就是经典模式，按住只出重击，普攻改为连点，而且游戏不给化解、闪避提示，要玩家自己按。"""
from threading import RLock
from time import monotonic
from types import SimpleNamespace

from src import axis_local, axis_overlay, task_settings
from src.daily_flow import axis, axis_keys, reconnect
from src.daily_flow.axis_follow import RUNNING, Follow
from src.daily_flow.axis_play import Play, Seen
from src.daily_flow.axis_record import Recording
from src.daily_flow.axis_sender import Sender, Timing
from src.daily_flow.journal import ActionJournal
from src.daily_flow.modules import combat, fight_icon, finisher, team_wheel
from src.daily_flow.player_input import f10_down
from src.daily_flow.window_lease import acquire_window_lease
from src.start_queue import busy, start_watching

WHO = '谁来打'
SELF, PROGRAM = '只提醒，我自己打', '程序打'
NO_AXIS = '还没有可用的轴，请先到左侧「打轴」页选一套或新建一套'
SHOWN = 1.8     # 按错、漏步的说明显示这么久
CHECKS = 3      # 开打后最多核对几次队伍；连续两次对不上才算数
UNCHECKED = 2.  # 一直看不清队伍、没法核对时，程序最多等这么久就开始打
CLASSIC = '经典模式：化解和轴外的闪避要你自己按'
NORMAL = '启动打完了，接着普攻'
UNTIMED = '无倒计时，仅提醒'
UNTIMED_FRAMES = 2  # 连续两帧未看到倒计时再提示，避免开场倒计时晚一帧出现时误闪


def chosen():
    """正在用的轴；没有或写坏了时返回 (None, 原因)。"""
    store = axis.Store()
    axis_local.playing = ''
    try:
        name = axis_local.selected(store)
    except (OSError, ValueError):
        return None, NO_AXIS
    if not name:
        return None, NO_AXIS
    try:
        found = store.load(name)
        axis_local.playing = axis_local.identity(store.folder / (name+'.axis'))
        return found, ''
    except axis.AxisError as error:
        return None, f'「{name}」这套轴有问题：{error.problems[0]}'
    except (OSError, UnicodeError):
        return None, f'读不出「{name}」这套轴'


def _lit(state, name):
    return True if state.get(name+'_ready') else False if state.get(name+'_dim') else None


class AxisPlayer(combat.Player):
    """轴里写了处决，只在轮到那一步时找红圈，避免常驻追击抢先按掉。"""
    def options(self, task):
        return {**super().options(task), combat.FINISH: False}


def _finish(step, frame, state):
    if step and step.kind == 'finish' and not state.get('bridged'):
        return finisher.find(frame) is not None


class AxisAssist:
    def __init__(self, *args, **kwargs):
        from ok.ui.qt.kit import icon
        super().__init__(*args, **kwargs)
        self.icon = icon('timer')
        self.name = '打轴（实验）'
        self.description = '按你编好的轴打：画面上方显示现在该按什么。可以自己打，也可以让程序打。打开后自动战斗会自动关掉。'
        self.instructions = ('先到左侧「打轴」页选一套轴，进入战斗后提示条自动出现，打完自动收起。'
                             '「只提醒」：游戏的操作模式用经典、简化都行。它不会替你按键；按错时当前那格变红，漏了一步会打叉，'
                             '箭头跟到你正在打的位置。'
                             '「程序打」：操作模式用简化。用经典也会照着打，但化解和轴外的闪避要你自己按。它只在有倒计时的战斗里接手，'
                             '轴里有处决时，只按轴等红圈，不再额外追击。'
                             '临时格挡或闪避后，松手不到半秒就接着打。你按切人、技能键或持续操作时会让开，松手约一秒后接着打。'
                             '用简化模式时关掉「进攻辅助」「自动释放大招」「自动释放切人」，免得游戏抢着放。按 F10 停止。')
        self.trigger_interval = .08
        self._lock = RLock()
        self._follow = self._play = None   # 这一场的进度；两种打法共用
        self._player = self._keys = None
        self._fighting = self._driving = self._over = self._simple = self._timed = False
        self._untimed_frames = 0
        self._untimed_noted = self._watched = False
        self._seen_at = self._began = self._clock_at = -1e9
        self._waiting_at = None
        self._recovered = 0       # 程序打时已经处理过几次断线恢复
        self._red_at = self._finish_after = -1e9
        self._timing = None
        self.last_timing = ''
        self.recording = None
        self._reason, self._checks, self._doubts = '', 0, 0
        self._note = -1e9, ''
        self.arrange_settings()

    def arrange_settings(self):
        from src.tasks.CombatTask import TIMEOUT
        for name in (combat.ATTACK, combat.SINGLE, combat.LOCK_ONCE, '大招 Q', '技能 E'):
            self.default_config.pop(name, None)
        self.default_config.update({WHO: SELF, TIMEOUT: 600})
        self.config_type[WHO] = {'type': 'drop_down', 'options': [SELF, PROGRAM],
                                 'sub_configs': {PROGRAM: [combat.OPTIONAL['parry'], combat.OPTIONAL['dodge']]}}
        task_settings.arrange(self, [WHO], [combat.FINISH, TIMEOUT],
                              descriptions={**combat.DESCRIPTIONS,
                                            WHO: '只提醒：经典、简化模式都行；程序打：用简化模式，只接手有倒计时的战斗。'},
                              tips=combat.TIPS)

    # 录一场 ------------------------------------------------------------
    def start_recording(self, team, controller):
        with self._lock:
            if (self._driving or self.recording or busy(self.executor) or self.executor.exclusive_owner
                    or controller.starting):
                return None, '请等当前任务结束再录。'
            if any(t is not self and t.enabled and getattr(t, 'live_assist', False)
                   for t in self.executor.trigger_tasks):
                return None, '请先关掉其他实时辅助，录制时由你自己打。'
            self.finish()
            self._hits = 0
            self._temporary = not self.enabled
            self.recording = Recording(team)
            self._lease = None
            try:
                if self._temporary:
                    self.enable()
                start_watching(self.executor, controller)
            except Exception:
                self.stop_recording()
                raise
            axis_overlay.show(self)
            return self.recording, ''

    def stop_recording(self, end=None):
        with self._lock:
            record = self.recording
            if not record:
                return
            self.finish()
            if self._lease:
                self._lease.release()
            self.recording = None
            if self._temporary and self.enabled:
                super().disable()
            record.end = monotonic() if end is None else end

    def _record(self, record):
        foreground = self.on_foreground()
        if foreground and f10_down():
            self.stop_recording()
            self.executor.pause()
            self.info_set('状态', '已按 F10 停止实时辅助')
            return
        frame = self.picture() if foreground else None
        now = monotonic()
        with self._lock:
            if self.recording is not record:
                return
            if frame is None:
                # 失焦后仍要等原来按住的键松手。新按键只计总数。
                if record.pictures and now-self._seen_at > self.lost_after:
                    self.stop_recording(self._seen_at)
                return
            if reconnect.is_reconnecting(frame, self):
                if record.pictures:     # 断线时角色不动，这段时间不能录进节奏
                    record.cut = '中途断线，只录到断线前。'
                    self.stop_recording(self._seen_at)
                return
            if self._lease is None:
                self._lease = acquire_window_lease()
                self._player = combat.Player(untimed=True)
            player = self._player
        options = dict.fromkeys((combat.FINISH, *combat.OPTIONAL.values()), True)
        state = player.step(frame, SimpleNamespace(config=options), combat.frame_hit(frame, self.executor.feature_set), now)
        with self._lock:
            if self.recording is not record:
                return
            if record.pictures and now-self._seen_at > self.lost_after:
                self.stop_recording(self._seen_at)
                return
            if state['page'] != 'combat':
                if record.pictures and state['page'] in ('settlement', 'cleared'):
                    self.stop_recording(now)
                elif not record.pictures:
                    self._listen(False)
                # 开打以后，大招和满屏特效会有几张认不出。继续听着，按住的键才不会当成松开
                return
            self._seen_at = now
            self._listen(True)
        # 第一次认头像比较慢，不能挡住监听线程记按键。
        team, seen = record.read(frame, state)
        record.simple = record.simple or fight_icon.simple_mode(frame)
        record.prompted |= any(state.get(key) for key in ('parry', 'dodge'))
        with self._lock:
            if self.recording is record:
                record.team = team
                record.look(now, seen, state.get('dodge'))

    # 看画面 ------------------------------------------------------------
    def run(self):
        record = self.recording
        if record:
            try:
                self._record(record)
            except Exception:
                self.stop_recording()
                raise
            return False
        if not self.on_foreground():
            self._hits = 0
            self._reset_partial_untimed()
            self._listen(False)  # 在别的窗口里打字不算
            return False
        if self.config.get(WHO) == PROGRAM:
            if self._waiting_at is not None:
                self.finish()  # 等待中从只提醒改成程序打，重新确认队伍
            self._watched = False
            result = super().run()
            if not self._watched:
                self._reset_partial_untimed()
            return result
        if f10_down():
            self.finish()
            self.executor.pause()
            self.info_set('状态', '已按 F10 停止实时辅助')
            return False
        frame = self.picture()
        if frame is None:
            self._reset_partial_untimed()
            return False
        now = monotonic()
        if self._waiting_at is not None:
            reconnect.remaining(self, now-self._waiting_at)
        if reconnect.is_reconnecting(frame, self):
            self._reset_partial_untimed()
            if self._fighting and self._waiting_at is None:
                self._waiting_at = now
                self._listen(False)
                self.info_set('网络', reconnect.WAITING)
            return False
        if self._waiting_at is not None:
            with self._lock:
                pause = now-self._waiting_at
                self._seen_at += pause
                if self._follow:
                    began = self._follow.began
                    self._follow.fresh()  # 暂停监听时玩家可能已经松键
                    if began is not None and self._follow.step.kind in RUNNING:
                        self._follow.began = began + pause
                self._waiting_at = None
            self.info_set('网络', reconnect.RESUMED)
        self.watch(frame, now)
        return False

    def seen(self, frame):
        now = monotonic()
        state = self.watch(frame, now)
        if state['page'] == 'combat':
            self._look_mode(frame)
        return (self._play is not None and self._follow.paused is None and not self._reason
                and state['page'] == 'combat' and state['timed']
                and (self._checks > 1 or now-self._began >= UNCHECKED))

    def watch(self, frame, now):
        """看一帧：战斗里跟着玩家走；新的一场从头开始；打完收起。"""
        self._watched = True
        if self._player is None or now-self._seen_at > self.lost_after:
            self._player = combat.Player(untimed=True)
        state = self._player.step(frame, SimpleNamespace(config={}),
                                  combat.frame_hit(frame, self.executor.feature_set), now)
        clock_seen = state['page'] in ('combat', 'unknown') and bool(
            state.get('timed') or getattr(self._player, 'clock', False)
        )
        if clock_seen:
            self._clock_at = now
        if state['page'] == 'combat':
            if not self._fighting or now-self._seen_at > self.lost_after:
                self._start(now)
            self._seen_at, self._over = now, False
            axis_overlay.show(self)
            follow = self._follow
            if follow is not None:
                slot = self._slot(frame, follow.axis)
                self._compare(frame, slot, follow.axis)
                self._listen(True)
                with self._lock:
                    if clock_seen:
                        self._timed, self._untimed_frames = True, 0
                    elif not self._timed:
                        self._untimed_frames += 1
                    follow.look(slot, now, skill=_lit(state, 'skill'), ultimate=_lit(state, 'ultimate'),
                                full=team_wheel.charged(frame), finish=_finish(follow.step, frame, state))
                self._note_untimed(follow.axis.name)
        elif self._fighting:
            self._over = self._over or state['page'] in ('settlement', 'cleared')
            cleared_untimed = None
            with self._lock:
                if self._follow is not None:
                    self._follow.away()
                if clock_seen:
                    self._timed, self._untimed_frames = True, 0
                    cleared_untimed = self._follow.axis.name if self._follow is not None else None
                elif self._untimed_frames < UNTIMED_FRAMES:
                    self._untimed_frames = 0
            if state['page'] == 'settlement' or now-self._seen_at > self.lost_after:
                self.info_set('状态', '战斗结束，继续等下一场')
                self.finish()
            elif cleared_untimed is not None:
                self._note_untimed(cleared_untimed)
        return state

    def _reset_partial_untimed(self):
        with self._lock:
            if self._untimed_frames < UNTIMED_FRAMES:
                self._untimed_frames = 0

    def _start(self, now):
        """新的一场：重新读轴，这样在「打轴」页改完马上生效。"""
        self._report()
        with axis_local.lock:
            found, self._reason = chosen()
        track = axis.Track(found) if found else None
        with self._lock:
            self._follow, self._play = (Follow(found, track), Play(found, track)) if found else (None, None)
            self._timed, self._untimed_frames = now-self._clock_at <= combat.PROMPT_STALE, 0
        self._fighting, self._began, self._checks, self._doubts, self._note = True, now, 0, 0, (-1e9, '')
        self._announced = False
        self._simple = self._untimed_noted = False
        self.info_set('状态', self._reason or f'看到战斗，按「{found.name}」打轴')

    def _untimed_only(self):
        return self.config.get(WHO) == PROGRAM and not self._timed and self._untimed_frames >= UNTIMED_FRAMES

    def _note_untimed(self, name):
        if self._reason or self._announced:
            return
        untimed = self._untimed_only()
        if untimed and not self._untimed_noted:
            self._untimed_noted = True
            self.info_set('状态', f'看到无倒计时战斗，按「{name}」仅提醒（程序打只接手有倒计时的战斗）')
        elif not untimed and self._untimed_noted:
            self._untimed_noted = False
            self.info_set('状态', f'看到战斗，按「{name}」打轴')

    def _look_mode(self, frame):
        """这一场是不是简化模式。看到过一次就算，那一行偶尔会被闪光盖住。"""
        self._simple = self._simple or fight_icon.simple_mode(frame)

    @staticmethod
    def _slot(frame, found):
        members = len(found.team)
        return team_wheel.active(frame, members) if members > 1 else 1

    def _compare(self, frame, slot, found):
        """开打时核对队伍：认得出的人和轴里写的不一样，就停下提醒并说明。"""
        if slot is None or self._checks >= CHECKS:
            return
        self._checks += 1
        reason = team_wheel.mismatch(frame, found.team)
        self._doubts = self._doubts+1 if reason else 0
        if self._doubts == 2:
            self._reason, self._checks = reason, CHECKS
            self.info_set('状态', reason)

    def _report(self):
        if self._timing is not None:
            self.last_timing = self._timing.report()
            self.log_info(self.last_timing)
            self._timing = None

    def finish(self):
        self._listen(False)
        with axis_local.lock:
            axis_local.playing = ''
        with self._lock:
            if self._driving and self._sender is not None:
                self._sender.pause()
            self._report()
            self._follow = self._play = self._player = None
            self._timed, self._untimed_frames = False, 0
        self._waiting_at = None
        self._fighting = self._over = self._untimed_noted = False
        self._clock_at = -1e9
        self._reason = ''
        axis_overlay.hide()

    def disable(self):
        super().disable()
        if self.recording:
            self.stop_recording()
        else:
            self.finish()

    # 玩家的按键 --------------------------------------------------------
    def _listen(self, on, held=None):
        if on and self._keys is None:
            record = self.recording
            if self._follow and self._follow.paused is not None:
                held = set(self._follow.held)  # 切出窗口期间可能已经松开防御键

            def bind(callback):
                def handle(key, now):
                    with self._lock:
                        # 旧监听停下时，等锁的按键可能到下一场才传进来。
                        if self.recording is record:
                            callback(key, now)
                return handle

            self._keys = axis_keys.Watch(bind(self.pressed), bind(self.released), held=held, right=True)
            if record:
                record.ignored['开始时已按住'] += len(self._keys.held)
        elif not on and self._keys is not None:
            self._keys.stop()
            self._keys = None

    def pressed(self, key, now):
        with self._lock:
            if self.recording:
                if not self._keys:
                    return
                if not self.on_foreground():
                    self.recording.ignored['游戏不在前台'] += 1
                elif self.executor.paused:
                    self.recording.ignored['已暂停'] += 1
                else:
                    self.recording.press(key, now)
            elif not self._driving and self._follow is not None and not self._reason:
                self._follow.press(key, now)

    def released(self, key, now):
        with self._lock:
            if self.recording:
                if self._keys:
                    self.recording.release(key, now)
            elif not self._driving and self._follow is not None:
                self._follow.release(key, now)

    # 程序打 ------------------------------------------------------------
    def engage(self, native, lease):
        if self.recording:
            return
        journal = ActionJournal()
        journal.assert_clear()
        self.info_set('状态', f'看到战斗，按「{self._play.axis.name}」打轴')
        timing = self._timing or Timing()
        sender = Sender(self._play, native, journal, timing)
        with axis_keys.Hands(self._play.track, sender.reaction) as hands:
            self._listen(False)  # 接下来的按键是程序自己按的，玩家的手由 hands 盯着
            with self._lock:
                self._play.fresh(self._follow.give(monotonic()))
                self._play.hits = self._follow.hits
                player = AxisPlayer if self._follow.has_finish else None
                self._red_at = -1e9
                self._timing, self._sender, self._hands = timing, sender, hands
                self._driving, self._recovered = True, reconnect.recoveries()
                if not self._simple:
                    self._note = monotonic(), CLASSIC
            try:
                result = combat.run_combat(self, native, lease, journal, lost_after=self.lost_after, untimed=True,
                                           player=player, person=hands, allow_manual_skills=False, choose_attack=self.act,
                                           sender=self._sender)
            finally:
                hands.reaction = None
                self._sender = self._hands = None
                self._hand_over(hands)
        self.finish()
        return '战斗结束，继续等下一场' if result.startswith('战斗画面消失') else result

    def _hand_over(self, hands):
        """程序停手，改为跟着玩家走。他抢手时已经按下的键先补记，再从那里接着听，第一下切人或技能不会漏。"""
        with self._lock:
            now = monotonic()
            self._driving, self._player, self._seen_at = False, None, now
            follow, play = self._follow, self._play
            if follow is None:
                return
            if follow.step is None:
                follow.fresh()
                return
            keys = [(key, down, time) for key, down, time in list(hands.keys) if now-time <= hands.SPAN]
            # 双方同时按 Shift 只过一格。长按只按下去了，不能证明已经按够。
            dodge = follow.step.kind == 'dodge' and any(key == 'shift' and down for key, down, _ in keys)
            follow.take(play, play.sent and not dodge and not follow.step.seconds, now)
            for key, down, time in keys:
                (follow.press if down else follow.release)(key, time)
            if hands.touched:
                self._listen(True, set(follow.held))

    def act(self, frame, state, now):
        """轮到普攻的这一帧，轴里该做什么。"""
        # 提示条由界面线程按实际时间显示，出招仍按扣除重连的战斗时间。
        self._seen_at = monotonic()
        self._look_mode(frame)
        with self._lock:
            play = self._play
            if play is None:  # 开关刚被关掉
                return None
            noted, slot = len(play.notes), self._slot(frame, play.axis)
            if self._recovered != reconnect.recoveries():
                self._recovered = reconnect.recoveries()
                self._red_at = -1e9     # 断线前后的两张红圈不算连续
                self._sender.reconnected()
            # 和红圈追击一样，单帧闪过不按，按过后留出间隔。
            finish = _finish(play.track.step, frame, state)
            previous, self._red_at = self._red_at, now if finish else -1e9
            if finish and (now-previous > combat.PROMPT_STALE or now < self._finish_after):
                finish = None
            seen = Seen(slot, state['skill_ready'], state['skill_dim'], state['ultimate_ready'],
                        state['ultimate_dim'], team_wheel.charged(frame), finish)
            lag = now-state.get('taken', now) + monotonic()-self._seen_at
            events = self._sender.fill(seen, self._simple, self._hands.take_click(), lag)
            if any(e.down and e.key == axis.KINDS['finish'].key for e in events):
                self._finish_after = now+combat.FINISH_GAP
            # 玩家抢着按技能时，要知道当时亮没亮
            self._follow.icons(slot, _lit(state, 'skill'), _lit(state, 'ultimate'), self._seen_at)
            for note in play.notes[noted:]:
                self._note = self._seen_at, note
                self.info_set('打轴', note)
            if play.track.step is None and not self._announced:
                self.info_set('状态', NORMAL)
                self._announced = True
        return events

    # 提示条 ------------------------------------------------------------
    def view(self):
        """给提示条画的当前状态；没有内容时为 None。界面线程调用。"""
        now = monotonic()
        with self._lock:
            if self.recording:
                return axis_overlay.View(None, words=self.recording.words(now))
            if self._waiting_at is not None or not self._fighting or self._over or now-self._seen_at > self.lost_after:
                return None
            follow, play = self._follow, self._play
            if follow is None:
                return axis_overlay.View(None, words=self._reason, off=True)
            if self._driving:
                n = play.track.n
                step = play.axis.at(n)
                if step is None:
                    return axis_overlay.View(None, words=NORMAL)
                share = min(1., play.spent/step.seconds) if step.seconds else 0.
                time, words = self._note
                return axis_overlay.View(play.axis, n, share, words=words if now-time < SHOWN else '')
            share, slip = follow.tick(now), follow.slip
            if follow.step is None:
                return axis_overlay.View(None, words=self._reason or '启动打完了，后面自己打', off=bool(self._reason))
            off = self._reason or follow.unclear(now)
            if off or slip is None or now-slip.time >= SHOWN:
                words = off or (UNTIMED if self._untimed_only() else '')
                return axis_overlay.View(follow.axis, follow.track.n, share, follow.dark(follow.step.kind, now),
                                         words, off=bool(off))
            return axis_overlay.View(follow.axis, follow.track.n, share, follow.dark(follow.step.kind, now), slip.words,
                                     wrong=slip.time if slip.missed is None else None, missed=slip.missed)
