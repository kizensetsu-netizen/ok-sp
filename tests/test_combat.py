"""离线合成图和模板替身，不接触窗口或输入设备。"""
from base64 import b64decode
from types import SimpleNamespace
import unittest

try:
    import numpy as np
    from src.daily_flow.modules import combat
    from src.daily_flow.modules.combat import Player
    from src.resolution import normalize_frame
except ModuleNotFoundError as error:
    if error.name != 'numpy':
        raise
    np = None

# 4K 实录里的「1/12」，只留最暗的颜色和 8 级灰度，48×24。
ONE_OF_TWELVE = (
    'iVBORw0KGgoAAAANSUhEUgAAADAAAAAYCAAAAACZliEAAAABH0lEQVQ4y8VTSRUCMQwNBQWjIWKiAQ1zQAEaeqgUDtEwGqJhNNAmXaED3Oih'
    'L1uz/PwC/OMgfnCeahC3eGRRAUCKJYqiytmC6Erbnh8sd1AZaYU9CXTfZaHros8vlmHFviPW9CtVnQUlqqmG01Q0jKAOXJsldpgaopTVqSFI'
    'X0DjIYRsEJtIDI2LigMsmPzSGaX3ugmoIgeQlhnGeALuxnkdbVbhID9Za27S0XT7MT50FaSrzE2RloYs/q3CwchxK4HnKE07ig2FvAf3ywiR'
    'OSEtBguXGn6xVe63brdP+SNl6VbIl3EekK+/Aj2C18Vz/g9oPuWXD7kCYSZSkUwxLgkqn6SuMxGy2riWfR8P/QO//F/3Gy/aOQ/aAtv25cET'
    'QgRzVciAPD4AAAAASUVORK5CYII=')


@unittest.skipIf(np is None, '需要 NumPy')
class CombatReadTests(unittest.TestCase):
    def setUp(self):
        self.player = Player()
        self.image = np.zeros((1080, 1920, 3), dtype=np.uint8)
        self.markers = {'clock', 'objective', 'e_key', 'shift', 'q_key', 'q_lit', 'e_lit'}
        self.asked = []
        self.dx = 0

    def detect(self, config=None):
        def hit(name, x, y, r, b, threshold):
            self.assertTrue(0 <= x < r <= 1920 and 0 <= y < b <= 1080)
            self.assertLessEqual((r-x)*(b-y), 256000)
            key = name.removeprefix('combat_')
            self.asked.append(key)
            if key in self.markers:
                return (1768+self.dx, 897) if key == 'e_key' else ((x+r)//2, (y+b)//2)
        return self.player.step(self.image, SimpleNamespace(ocr=None, config=config or {}), hit)

    def test_single_objective_is_opt_in_and_stops_with_lingering_skill_hud(self):
        from src.daily_flow.modules.combat import SINGLE
        self.draw_lights()
        self.markers.remove('clock')
        self.markers.add('single_active')
        self.assertEqual(self.detect()['page'], 'unknown')
        options = {SINGLE: True}
        self.assertEqual(self.detect(options)['page'], 'combat')
        self.markers.remove('objective')
        self.assertEqual(self.detect(options)['page'], 'unknown')
        self.markers.update(('objective', 'single_done'))
        result = self.detect(options)
        self.assertEqual(result['page'], 'settlement')
        self.assertFalse(result['ultimate_ready'] or result['skill_ready'])

    def test_untimed_fight_needs_red_swords_and_the_whole_combat_hud(self):
        import cv2
        from src.daily_flow.modules import fight_icon
        self.markers.remove('clock')
        icon = fight_icon._image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR)
        self.image[:] = 60
        self.image[258:258+icon.shape[0], 38:38+icon.shape[1]] = icon
        self.assertEqual(self.detect()['page'], 'unknown')  # 单独战斗任务不受影响
        self.player = Player(untimed=True)
        result = self.detect()
        self.assertEqual((result['page'], result['timed']), ('combat', False))
        for absent in ('e_key', 'shift'):
            self.markers.remove(absent)
            self.assertEqual(self.detect()['page'], 'unknown')
            self.markers.add(absent)
        self.image[258:258+icon.shape[0], 38:38+icon.shape[1]] = icon[..., ::-1]  # 同形状但不是红色
        self.assertEqual(self.detect()['page'], 'unknown')

    def test_swords_are_found_when_flames_paint_the_screen_red(self):
        import cv2
        from src.daily_flow.modules import fight_icon
        icon = fight_icon._image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR).astype(float)
        for blue, green, red in ((60, 90, 235), (40, 120, 250), (90, 110, 215)):
            with self.subTest(red=red):
                self.image[:] = blue, green, red
                self.assertFalse(fight_icon.visible(self.image))
                # 实录里大招和敌人的红色滤镜：红色通道几乎全白，图标只在最暗的颜色里还看得清。
                tinted = icon*.55+np.array((blue, green, red))*.45
                tinted[..., 2] = np.maximum(tinted[..., 2], red)
                self.image[258:258+icon.shape[0], 38:38+icon.shape[1]] = np.clip(tinted, 0, 255)
                self.assertTrue(fight_icon.visible(self.image))

    def test_swords_are_found_whatever_shows_around_the_round_icon(self):
        # 12-26 实录：图标后面是傍晚的亮天空，连四角一起比只有 0.51，常驻自动战斗十几秒没有接手。
        import cv2
        from src.daily_flow.modules import fight_icon
        icon = fight_icon._image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR)
        size = len(icon)
        edge = np.arange(size)-(size-1)/2
        inside = np.hypot(edge, edge[:, None]) <= 14
        fade = np.linspace(-25, 25, 1920)[:, None]
        for sky in ((205, 195, 240), (250, 250, 250), (90, 200, 250), (20, 20, 20)):
            with self.subTest(sky=sky):
                self.image[:] = np.clip(np.array(sky)+fade, 0, 255)
                self.assertFalse(fight_icon.visible(self.image))
                for weight in (1, .8):      # 图标不透明，和透出一点天空
                    spot = self.image[258:258+size, 38:38+size]
                    spot[inside] = np.clip(icon*weight+np.array(sky)*(1-weight), 0, 255)[inside]
                    self.assertTrue(fight_icon.visible(self.image), weight)

    def test_red_swords_stand_in_for_unreadable_objective_text(self):
        import cv2
        from src.daily_flow.modules import fight_icon
        from src.daily_flow.modules.combat import training_visible
        self.markers.remove('objective')
        icon = fight_icon._image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR)
        self.image[:] = 60
        self.image[258:258+icon.shape[0], 38:38+icon.shape[1]] = icon
        hit = lambda name, *a, **kw: (1, 1) if name.removeprefix('combat_') in self.markers else None
        self.assertTrue(training_visible(self.image, hit))
        self.assertEqual(self.detect()['page'], 'combat')
        self.markers.remove('clock')
        self.assertFalse(training_visible(self.image, hit))
        self.assertEqual(self.detect()['page'], 'unknown')

    def test_equal_kill_count_stops_the_fight_before_the_swords_fade(self):
        import cv2
        from src.daily_flow.modules import fight_icon
        icon = fight_icon._image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR)
        slash = fight_icon._image('sp_auto_fight_slash_1920x1080_234_260.png', cv2.IMREAD_GRAYSCALE)
        self.markers.remove('clock')
        self.player = Player(untimed=True)
        def draw(left, right):
            self.image[:] = 60
            self.image[258:258+icon.shape[0], 38:38+icon.shape[1]] = icon
            at = 221+13*len(left)  # 左边两位数时斜杠往右移一个数字
            self.image[260:285, at:at+11] = slash[..., None]
            for text, x in ((left, 224), (right, at+10)):
                for i, digit in enumerate(text):
                    cv2.putText(self.image, digit, (x+13*i, 279), cv2.FONT_HERSHEY_SIMPLEX, .55, (235, 235, 235), 2)
        for left, right, page in (('0', '2', 'combat'), ('1', '2', 'combat'), ('3', '5', 'combat'),
                                  ('1', '4', 'combat'), ('3', '8', 'combat'), ('2', '2', 'cleared'),
                                  ('5', '5', 'cleared'), ('0', '3', 'combat')):
            draw(left, right)
            with self.subTest(left+'/'+right):
                self.assertEqual(self.detect()['page'], page)
        # 「1/12」的第一个字形两边相同，也还没打完。四种分辨率的画面都先换算成 1080p 再认。
        for left, right, page in (('1', '10', 'combat'), ('1', '11', 'combat'), ('1', '12', 'combat'),
                                  ('2', '20', 'combat'), ('10', '12', 'combat'), ('11', '12', 'combat'),
                                  ('10', '10', 'cleared'), ('12', '12', 'cleared')):
            draw(left, right)
            drawn = self.image
            for high in (2160, 1440, 1080, 720):
                self.image = normalize_frame(cv2.resize(drawn, (high*16//9, high), interpolation=cv2.INTER_CUBIC))
                with self.subTest(left+'/'+right, high=high):
                    self.assertEqual(self.detect()['page'], page)
            self.image = drawn.copy()
        draw('2', '2')
        self.image[260:285, 234:245] = 60  # 斜杠看不清就不判断
        self.assertEqual(self.detect()['page'], 'combat')

    def test_real_counts_are_read_digit_by_digit(self):
        import cv2
        from src.daily_flow.modules import fight_icon
        from src.daily_flow.modules.combat import SINGLE
        icon = fight_icon._image('sp_auto_fight_icon_1920x1080_38_258.png', cv2.IMREAD_COLOR)
        def cut(key):
            return fight_icon._image(f'sp_auto_combat_{key}_1920x1080_218_259.png', cv2.IMREAD_COLOR)
        twelve = cv2.imdecode(np.frombuffer(b64decode(ONE_OF_TWELVE), np.uint8), cv2.IMREAD_COLOR)
        self.markers -= {'clock', 'objective'}  # 整行文字和计数模板都没对上
        for name, part, x, single, cleared in (('0/1', cut('single_active_alt'), 218, True, False),
                                               ('1/1', cut('single_done'), 218, False, True),
                                               ('1/1', cut('single_done_alt'), 218, False, True),
                                               ('1/12', twelve, 222, False, False)):
            drawn = np.zeros((1080, 1920, 3), np.uint8)
            drawn[258:258+icon.shape[0], 38:38+icon.shape[1]] = icon
            drawn[259:259+part.shape[0], x:x+part.shape[1]] = part
            for high in (2160, 1440, 1080, 720):
                self.image = normalize_frame(cv2.resize(drawn, (high*16//9, high), interpolation=cv2.INTER_CUBIC))
                with self.subTest(name, high=high):
                    self.assertEqual(fight_icon.single(self.image), single)
                    self.assertEqual(fight_icon.cleared(self.image), cleared)
                    self.player = Player()
                    self.assertEqual(self.detect({SINGLE: True})['page'], 'combat' if single else 'unknown')
                    self.assertEqual(self.detect()['page'], 'unknown')  # 没开这个选项就不受影响

    def test_simple_mode_mark_is_read_by_strokes_on_any_background(self):
        import cv2
        from src.daily_flow.modules import fight_icon
        mark = fight_icon._image('sp_auto_fight_simple_1920x1080_1814_497.png', cv2.IMREAD_GRAYSCALE)
        for ground in (20, 90, 140):
            self.image[:] = ground
            self.assertFalse(fight_icon.simple_mode(self.image))
            self.image[497:522, 1814:1914] = np.clip(ground+mark.astype(int), 0, 255)[..., None]
            self.assertTrue(fight_icon.simple_mode(self.image))

    def test_any_character_skill_buttons(self):
        import cv2
        def draw(color, glow, icon, e):
            image = np.full((1080, 1920, 3), 60, np.uint8)
            if glow:
                cv2.circle(image, (1694, 975), 50, color, -1)
            cv2.circle(image, (1694, 975), 40, tuple(int(c*.5) for c in color) if glow else (50, 50, 50), -1)
            cv2.circle(image, (1694, 975), 12, (icon,)*3, -1)
            cv2.circle(image, (1805, 882), 36, (40, 40, 40), -1)
            cv2.circle(image, (1805, 882), 12, (e,)*3, -1)
            return image
        for color in ((240, 60, 200), (30, 110, 250), (230, 200, 40), (250, 170, 180)):  # 紫、橙、青、淡紫
            image = draw(color, True, 250, 250)
            self.assertEqual(combat.any_ultimate(image, 0, 0), (True, False))
            self.assertEqual(combat.any_skill(image, 0, 0), (True, False))
        image = draw((0, 0, 0), False, 250, 150)  # 冷却数字和灰图标
        self.assertEqual(combat.any_ultimate(image, 0, 0), (False, True))
        self.assertEqual(combat.any_skill(image, 0, 0), (False, True))

    def test_ready_ultimate_with_thin_lines_or_a_pale_ring(self):
        import cv2
        def draw(ground, ring, disc, line, spot, arc=360):
            image = np.full((1080, 1920, 3), ground, np.uint8)
            cv2.ellipse(image, (1694, 975), (47, 47), 0, 0, arc, ring, 8)
            cv2.circle(image, (1694, 975), 41, disc, -1)
            for x in (-14, 0, 14):
                cv2.rectangle(image, (1694+x-3, 975-9), (1694+x+3, 975+9), (line,)*3, -1)
            cv2.rectangle(image, (1694-6, 975-6), (1694+6, 975+5), (spot,)*3, -1)
            return image
        thin = dict(ground=(110, 110, 120), ring=(240, 220, 90), disc=(180, 160, 82), line=160, spot=250)
        pale = dict(ground=(60, 110, 100), ring=(222, 205, 205), disc=(160, 130, 125), line=250, spot=250)
        for look in (thin, pale):
            with self.subTest(look=look):
                self.assertEqual(combat.any_ultimate(draw(**look), 0, 0), (True, False))
                # 圈没转满，或者圆盘里还没有图案，都不能按
                self.assertFalse(combat.any_ultimate(draw(**look, arc=230), 0, 0)[0])
                plain = dict(look, line=look['disc'][2], spot=look['disc'][2])
                self.assertFalse(combat.any_ultimate(draw(**plain), 0, 0)[0])
                # 整片画面一起变亮时没有光环
                self.assertFalse(combat.any_ultimate(draw(**dict(look, ground=look['ring'])), 0, 0)[0])

    def test_skill_button_is_compared_with_its_key_when_the_screen_is_tinted(self):
        import cv2
        def draw(icon, letter, ground=40, ring=40, dx=0, beam=()):
            image = np.full((1080, 1920, 3), (ground, ground+40, ground+80), np.uint8)
            cv2.circle(image, (1805+dx, 882), 36, (ring,)*3, -1)
            cv2.circle(image, (1805+dx, 882), 28, (ground,)*3, -1)
            cv2.circle(image, (1805+dx, 882), 12, (icon, min(icon+30, 255), min(icon+60, 255)), -1)
            if beam:
                cv2.line(image, *beam, (175, 200, 240), 5)
            cv2.putText(image, 'E', (1761+dx, 905), cv2.FONT_HERSHEY_SIMPLEX, .65, (letter, letter+20, letter+40), 3)
            return image
        for name, image, expected in (
                ('灰姑娘大招期间整个画面偏红：图标 170，键帽字只有 118', draw(170, 118), (True, False)),
                ('1280×720 时键帽字更暗', draw(155, 76), (True, False)),
                ('同样的画面，冷却的灰图标', draw(120, 118), (False, True)),
                ('正常画面里冷却的灰图标', draw(170, 215), (False, True)),
                ('灰图标后面是亮的背景', draw(170, 118, ground=110, ring=125), (False, True)),
                ('一道光斜着穿过灰图标', draw(60, 118, beam=((1765, 842), (1845, 922))), (False, True)),
                ('一道光横着穿过灰图标', draw(60, 118, beam=((1765, 882), (1845, 882))), (False, True)),
                ('一道光从灰图标旁边擦过', draw(60, 118, beam=((1765, 870), (1845, 878))), (False, True)),
                ('火光盖住灰图标和圆盘边缘', draw(200, 118, ground=190, ring=190), (False, False)),
                ('没有键帽字，不是战斗界面', draw(170, 0), (False, True))):
            with self.subTest(name):
                self.assertEqual(combat.any_skill(image, 0, 0), expected)
        self.assertEqual(combat.any_skill(draw(170, 118, dx=-60), -60, 0), (True, False))

    def test_lit_skill_is_repeated_only_when_allowed_and_spaced(self):
        for recast, expected in ((True, 3), (False, 1)):
            decision, count = combat.Decision(), 0
            state = dict(page='combat', timed=False, layout=0, lock_hint=False, parry=False, dodge=False,
                         ultimate_ready=False, skill_ready=True, ultimate_dim=True, skill_dim=False, recast=recast)
            for tick in range(80):
                count += decision.next_action(dict(state), {'技能 E': True}, tick*.1) == 'skill_ready'
            self.assertEqual(count, expected)

    def draw_lights(self):
        x, y = 1694+self.dx, 975
        yy, xx = np.ogrid[-45:46, -45:46]
        radius = xx**2+yy**2
        region = self.image[y-45:y+46,x-45:x+46]
        region[(36**2 < radius) & (radius < 43**2)] = (18, 119, 250)
        region[radius < 14**2] = 240
        self.image[856:892, 1790+self.dx:1824+self.dx] = 240

    def test_partial_and_noncombat_frames_cannot_request_actions(self):
        self.draw_lights()
        for absent in ('clock', 'objective', 'e_key', 'shift'):
            self.markers.remove(absent)
            result = self.detect()
            self.assertEqual(result['page'], 'unknown')
            self.assertFalse(any(result[k] for k in ('parry', 'dodge', 'ultimate_ready', 'skill_ready')))
            self.markers.add(absent)
        self.dx = 30
        self.assertEqual(self.detect()['page'], 'unknown')
        self.image = self.image[:900]
        self.assertEqual(self.detect()['page'], 'unknown')

    def test_confirmed_objective_end_outweighs_remaining_combat_hud(self):
        self.draw_lights()
        self.assertTrue(self.detect()['ultimate_ready'])
        self.markers.remove('clock')  # 打完时倒计时先消失，其余战斗画面还在
        self.markers.add('objective_done')
        result = self.detect()
        self.assertEqual(result['page'], 'settlement')
        self.assertFalse(any(result[k] for k in ('ultimate_ready', 'skill_ready', 'parry', 'dodge')))
        self.markers.remove('objective_done')
        self.markers.add('objective_done_2')
        self.assertEqual(self.detect()['page'], 'settlement')

    def test_done_marks_are_compared_only_after_the_countdown_is_gone(self):
        self.draw_lights()
        self.assertEqual(self.detect()['page'], 'combat')
        self.assertFalse(set(self.asked) & set(combat.DONE_MARKS))
        self.markers.remove('clock')
        self.detect()
        self.assertTrue(set(combat.DONE_MARKS) <= set(self.asked))

    def test_objective_count_is_read_as_text(self):
        from src.daily_flow.modules import fight_icon
        seen = []
        def read(text):
            def ocr(frame, **_):
                seen.append(frame.shape[:2])
                return [SimpleNamespace(name=part, x=x) for x, part in text]
            return fight_icon.full(self.image, SimpleNamespace(ocr=ocr))
        self.assertIsNone(read([(8, '击败所有敌人：10/10')]))
        self.assertEqual(seen, [])  # 整行没有笔画就不读
        self.image[258:282, 78:280:6] = 220
        for text, count in (('击败所有敌人：10/10', '10'), ('击败所有敌人: 3 / 3', '3'), ('击败所有敌人：９/９', '9'),
                            ('击败所有敌人：9/10', None), ('击败所有敌人：1/10', None), ('击败所有敌人：10/1', None),
                            ('击败所有敌人：0/1', None), ('击败所有敌人：0/0', None), ('击败所有敌人：', None),
                            ('收集线索：3/3', None), ('10/10', None), ('', None)):
            with self.subTest(text):
                self.assertEqual(read([(8, text)]), count)
        self.assertEqual(read([(400, '10/10'), (8, '击败所有敌人：')]), '10')  # 分成两段时按左右顺序拼接
        self.assertIsNone(fight_icon.full(self.image, SimpleNamespace(ocr=None)))

    def test_both_layouts_and_alt_icon(self):
        for self.dx in (0, 60):
            self.image.fill(0)
            self.draw_lights()
            read = self.detect()
            self.assertTrue(read['ultimate_ready'] and read['skill_ready'])
            self.assertFalse(read['parry'] or read['dodge'])
            self.markers.add('q_alt')
            self.assertFalse(self.detect()['ultimate_ready'])
            self.markers.remove('q_alt')

    def test_brightness_alone_cannot_trigger(self):
        self.draw_lights()
        self.markers.remove('q_lit')
        self.assertFalse(self.detect()['ultimate_ready'])
        self.markers.add('q_lit')
        self.image[930:1021, 1649:1739] = 0
        self.image[959:991, 1678:1710] = 240
        self.image[972:973,1734] = (2,120,240)
        self.assertFalse(self.detect()['ultimate_ready'])
        self.image.fill(0)
        self.assertFalse(self.detect()['skill_ready'])

    def test_prompts_are_opt_in_and_unambiguous(self):
        self.markers.update(('parry_prompt','dodge_prompt'))
        self.assertFalse(self.detect()['parry'] or self.detect()['dodge'])
        self.player = Player({'parry': (840,310,950,430), 'dodge': (940,310,1050,430)})
        self.assertEqual(self.detect()['page'], 'unknown')
        self.markers.remove('parry_prompt')
        self.assertTrue(self.detect()['dodge'])
        self.markers.remove('dodge_prompt')
        self.markers.add('parry_prompt')
        self.assertTrue(self.detect()['parry'])
        with self.assertRaises(ValueError):
            Player({'parry': (0,0,1920,1080)})

    def test_center_parry_parts_require_aligned_icon_and_text(self):
        from src.daily_flow.modules.combat import OPTIONAL, center_parry
        options = {OPTIONAL['parry']: True}
        self.markers.add('parry_icon')
        self.assertFalse(self.detect(options)['parry'])
        self.markers.add('parry_text')
        self.assertTrue(self.detect(options)['parry'])
        self.assertFalse(self.detect()['parry'])
        shifted = {'combat_parry_icon': (960, 705), 'combat_parry_text': (970, 735)}
        self.assertFalse(center_parry(lambda name, *a, **kw: shifted.get(name)))

    def test_bright_sky_objective_and_parry_over_flash(self):
        from src.daily_flow.modules.combat import OPTIONAL,training_visible
        self.markers.difference_update(('objective','shift'))
        self.markers.update(('objective_light','shift_key'))
        def hit(name,*a,**kw):
            return (1,1) if name.removeprefix('combat_') in self.markers else None
        self.assertTrue(training_visible(self.image,hit))
        self.assertEqual(self.detect()['page'],'combat')
        self.markers.remove('shift_key')
        self.markers.update(('parry_icon','parry_text'))
        self.assertTrue(self.detect({OPTIONAL['parry']:True})['parry'])
        self.markers.remove('clock')
        self.assertFalse(training_visible(self.image,hit))
        self.assertFalse(self.detect({OPTIONAL['parry']:True})['parry'])

    def test_center_parry_requires_enabled_option_combat_and_combined_marker(self):
        from src.daily_flow.modules.combat import OPTIONAL, PARRY_MARKS
        self.markers.update(('guard_hint','lock_hint'))
        options = {OPTIONAL['parry']: True}
        self.assertFalse(self.detect(options)['parry'])
        for marker in PARRY_MARKS:
            local = marker.removeprefix('combat_')
            self.markers.add(local)
            self.assertFalse(self.detect()['parry'])
            self.assertTrue(self.detect(options)['parry'])
            self.markers.remove('clock')
            self.assertFalse(self.detect(options)['parry'])
            self.markers.add('clock')
            self.markers.remove(local)


@unittest.skipIf(np is None, "需要 NumPy")
class DecisionTests(unittest.TestCase):
    def setUp(self):
        from src.daily_flow.modules import combat
        self.c = combat
        self.player = combat.Decision()
        self.config = {'大招 Q': True, '技能 E': True}
        self.frame = dict(page='combat', parry=False, dodge=False, ultimate_ready=True, skill_ready=True)

    def test_priority_rearm_and_attack_confirmation(self):
        step = self.player.next_action
        self.assertIsNone(step(self.frame, self.config, 1))
        self.assertEqual(step(self.frame, self.config, 1.04), 'ultimate_ready')
        self.assertIsNone(step(self.frame, self.config, 1.1))
        self.assertEqual(step(self.frame, self.config, 2), 'skill_ready')
        self.assertIsNone(step(self.frame, self.config, 3))
        self.config[self.c.ATTACK] = 'true'
        self.assertIsNone(step(self.frame, self.config, 4))
        self.config[self.c.ATTACK] = True
        self.assertEqual(step(self.frame, self.config, 5), 'attack')
        self.assertIsNone(step({'page': 'unknown'}, self.config, 6))
        self.assertIsNone(step(self.frame, self.config, 7))
        self.assertEqual(step(self.frame, self.config, 8), 'attack')
        for i in range(3):
            step(dict(self.frame, ultimate_ready=False, ultimate_dim=True), self.config, 9+i)
        self.assertIsNone(step(self.frame, self.config, 12))
        self.assertEqual(step(self.frame, self.config, 13), 'ultimate_ready')

    def test_prompt_priority_and_no_retrigger(self):
        for key in self.c.OPTIONAL:
            d = self.c.Decision()
            frame = dict(self.frame, **{key: True})
            self.config[self.c.OPTIONAL[key]] = True
            self.assertIsNone(d.next_action(frame, self.config, 1))
            self.assertEqual(d.next_action(frame, self.config, 1.1), key)
            self.assertIsNone(d.next_action(frame, self.config, 2))

    def test_unknown_is_not_release_or_rearm(self):
        d, evidence = self.player, self.c.SkillEvidence()
        ready = dict(self.frame, layout=0)
        dark = dict(ready, ultimate_ready=False, ultimate_dim=True)
        config = {'大招 Q': True}
        self.assertIsNone(d.next_action(ready, config, 0))
        self.assertEqual(d.next_action(ready, config, .1), 'ultimate_ready')
        evidence.attempted('ultimate_ready', .1)
        d.next_action(dark, config, .2)
        d.next_action(dark, config, .3)
        ambiguous = {'page': 'unknown'}
        self.assertIsNone(d.next_action(ambiguous, config, .4))
        evidence.observe(ambiguous, .4)
        self.assertEqual(evidence.unknown['ultimate_ready'], 1)
        self.assertIsNone(d.next_action(dict(dark, layout=60), config, .5))
        self.assertIsNone(d.next_action(dict(ready, layout=60), config, .6))
        self.assertIsNone(d.next_action(dict(ready, layout=60), config, 1.1))

    def test_lit_around_effect_is_not_success(self):
        evidence = self.c.SkillEvidence()
        self.assertEqual(evidence.attempts['ultimate_ready'], 0)
        evidence.observe(self.frame, 1)
        evidence.attempted('ultimate_ready', 2)
        evidence.observe(dict(self.frame, ultimate_ready=False), 2.2)
        self.assertEqual(evidence.unknown['ultimate_ready'], 0)
        evidence.observe({'page': 'cinematic'}, 2.3)
        self.assertEqual(evidence.unknown['ultimate_ready'], 1)
        self.assertIn('回执不明1', evidence.report())

    def test_pending_window_and_template_misses_do_not_rearm(self):
        for flag, option in self.c.SkillEvidence.FLAGS.items():
            step = self.c.Decision().next_action
            config = {option: True}
            missing = dict(self.frame, **{flag: False})
            dim = dict(missing, **{flag.replace('_ready', '_dim'): True})
            self.assertIsNone(step(self.frame, config, 0))
            self.assertEqual(step(self.frame, config, .02), flag)
            for time in (.06, .09, .12):
                self.assertIsNone(step(dim, config, time))
            for time in (.18, .21, .54, .89):
                self.assertIsNone(step(self.frame, config, time))
            for time in (1., 1.1, 1.2):
                self.assertIsNone(step(missing, config, time))
            for time in (1.3, 1.4):
                self.assertIsNone(step(self.frame, config, time))
            for time in (2., 2.1, 2.2):
                self.assertIsNone(step(dim, config, time))
            self.assertIsNone(step(self.frame, config, 2.3))
            self.assertEqual(step(self.frame, config, 2.4), flag)
            evidence = self.c.SkillEvidence()
            evidence.attempted(flag, .02)
            with self.assertRaises(RuntimeError):
                evidence.attempted(flag, .21)
            self.assertEqual(evidence.attempts[flag], 1)

    def test_stop_after_press_releases_even_without_focus(self):
        from unittest.mock import Mock, patch
        for key in ('attack', 'parry', 'dodge', 'ultimate_ready', 'skill_ready', 'lock'):
            device = Mock()
            native = SimpleNamespace(target=7, size=(1920,1080), clickable=lambda: True,
                                     _key_controller=lambda k:(device,k), get_mouse_button=lambda k:k)
            def guard():
                if device.press.called:
                    raise RuntimeError('焦点已丢失')
            fake = {'win32api': SimpleNamespace(GetAsyncKeyState=lambda _:0),
                    'win32gui': SimpleNamespace(GetCursorPos=lambda:(50,50), ScreenToClient=lambda h,p:p,
                                                WindowFromPoint=lambda p:7),
                    'pynput': SimpleNamespace(mouse=SimpleNamespace(Controller=lambda:device))}
            with patch.dict('sys.modules', fake), self.assertRaisesRegex(RuntimeError, '焦点已丢失'):
                self.c.send_action(native, key, guard)
            button, duration = self.c.KEYS[key]
            device.press.assert_called_once_with(button)
            device.release.assert_called_once_with(button)
            self.assertLessEqual(duration, .10)

    def test_press_failure_still_releases_and_failed_preflight_is_not_attempt(self):
        from unittest.mock import Mock, patch
        device, attempt = Mock(), Mock()
        native = SimpleNamespace(_key_controller=lambda k: (device, k), target=7, size=(1920, 1080),
                                 clickable=lambda: None)
        fake = {'win32api': SimpleNamespace(GetAsyncKeyState=lambda _: 0),
                'win32gui': SimpleNamespace(GetCursorPos=lambda: (50, 50), ScreenToClient=lambda h, p: p,
                                            WindowFromPoint=lambda p: 7)}
        with patch.dict('sys.modules', fake):
            stop = Mock(side_effect=RuntimeError('paused'))
            with self.assertRaisesRegex(RuntimeError, 'paused'):
                self.c.send_action(native, 'ultimate_ready', stop, on_attempt=attempt)
            attempt.assert_not_called()
            device.press.assert_not_called()
            device.press.side_effect = OSError('input failure after dispatch began')
            with self.assertRaises(OSError):
                self.c.send_action(native, 'ultimate_ready', lambda: None, on_attempt=attempt)
        attempt.assert_called_once_with()
        device.release.assert_called_once_with('q')

    def test_lease_run_stops_on_cinematic_and_exit(self):
        from unittest.mock import Mock, patch
        from src.daily_flow.actions import acquire_window_lease
        window = SimpleNamespace(hwnd=8)
        driver = SimpleNamespace(hwnd_window=window, target=8, size=(1920, 1080), check=Mock())
        executor = SimpleNamespace(feature_set=Mock(), method=SimpleNamespace(hwnd_window=window),
                                   check_enabled=Mock(), _last_frame_time=1.0)
        task = SimpleNamespace(executor=executor, info_set=Mock(), config={**self.config, '总超时（秒）': 90})
        now = [0.]
        def next_frame():
            executor._last_frame_time += 1
            return SimpleNamespace(shape=(1080, 1920, 3))
        task.next_frame = next_frame
        task.sleep = lambda _: now.__setitem__(0, now[0]+.5)
        unknown = {'page': 'unknown'}
        sequence = [self.frame, self.frame, unknown, unknown, self.frame, self.frame] + [unknown]*15
        calls = []
        def fake_send(native, flag, guard, *, on_attempt):
            guard()
            on_attempt()
            calls.append((flag, now[0]))
        with acquire_window_lease() as lease, patch('time.monotonic', side_effect=lambda: now[0]), \
                patch.object(self.c.Player, 'step', side_effect=sequence), \
                patch.object(self.c, 'send_action', side_effect=fake_send):
            message = self.c.run_combat(task, driver, lease, SimpleNamespace(assert_clear=Mock()))
        self.assertIn('已停止', message)
        self.assertEqual(calls, [('ultimate_ready', .5), ('skill_ready', 2.5)])

    def test_attack_hold_retries_only_release_after_backend_exception(self):
        from unittest.mock import Mock, patch

        device, timer = Mock(), Mock()
        device.release.side_effect = [OSError('injected release failure'), None]
        hold = self.c.AttackHold(Mock(return_value=timer))
        with patch.object(self.c, '_controller', return_value=lambda key: (device, 'left')):
            self.assertTrue(hold.start(object(), lambda: None))
            with self.assertRaisesRegex(RuntimeError, '普攻释放失败'):
                hold.stop()
            with self.assertRaisesRegex(RuntimeError, '普攻释放失败'):
                hold.start(object(), lambda: None)
        self.assertIsNone(hold.release_call)
        device.press.assert_called_once_with('left')
        self.assertEqual([('left',), ('left',)], [c.args for c in device.release.call_args_list])

    def test_failed_or_expired_timer_never_presses(self):
        from unittest.mock import Mock, patch
        for fail in (True, False):
            device = Mock()
            class Fuse:
                def __init__(self, duration, fn, args):
                    self.fire = lambda: fn(*args)
                def start(self):
                    if fail:
                        raise OSError('timer failed')
                    self.fire()
                def cancel(self):
                    pass
            hold = self.c.AttackHold(Fuse)
            with patch.object(self.c, '_controller', return_value=lambda key: (device, 'left')):
                if fail:
                    with self.assertRaises(OSError):
                        hold.start(object(), lambda: None)
                else:
                    self.assertFalse(hold.start(object(), lambda: None))
                hold.stop()
            device.press.assert_not_called()
            device.release.assert_not_called()

    def test_watchdog_can_release_while_backend_is_in_press(self):
        from unittest.mock import Mock, patch
        from threading import Thread
        events = []
        def press(code):
            events.append('press')
            thread = Thread(target=fuse.fire, daemon=True)
            thread.start()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            events.append('returned')
        device = SimpleNamespace(press=press, release=lambda code: events.append('release'))
        fuse = Mock()
        def factory(seconds, callback, args):
            fuse.fire = lambda: callback(*args)
            return fuse
        hold = self.c.AttackHold(factory)
        with patch.object(self.c, '_controller', return_value=lambda key: (device, 'left')):
            self.assertTrue(hold.start(object(), lambda: None))
            hold.stop()
        self.assertEqual(events, ['press', 'release', 'returned', 'release'])

    def test_nonblocking_attack_is_released_on_next_state_or_interruption(self):
        from unittest.mock import Mock, patch
        from src.daily_flow.actions import acquire_window_lease

        class Fuse:
            def __init__(self, duration, fn, args):
                self.fire = lambda: fn(*args)
            def cancel(self):
                pass
            def start(self):
                fuses.append(self)

        idle = dict(self.frame, ultimate_ready=False, skill_ready=False)
        defense = dict(idle, parry=True)
        for ending in ('defense', 'pause', 'focus', 'stop', 'error', 'cinematic', 'stall'):
            with self.subTest(ending=ending):
                fuses, events, captures = [], [], [0]
                hold = self.c.AttackHold(Fuse)
                window = SimpleNamespace(hwnd=7)
                driver = SimpleNamespace(hwnd_window=window, target=7, size=(1920, 1080), check=Mock())
                executor = SimpleNamespace(feature_set=Mock(), method=SimpleNamespace(hwnd_window=window),
                                           check_enabled=Mock(), _last_frame_time=1.0)
                config = {self.c.ATTACK: True, self.c.OPTIONAL['parry']: True, '总超时（秒）': 30}
                task = SimpleNamespace(executor=executor, config=config, info_set=Mock(), sleep=Mock())
                device = SimpleNamespace(press=lambda _: events.append('down'),
                                         release=lambda _: events.append('up'))

                def take():
                    captures[0] += 1
                    if captures[0] == 3:
                        self.assertEqual(events, ['down'])
                        if ending == 'pause':
                            task.paused = True
                        elif ending == 'focus':
                            driver.check.side_effect = RuntimeError('lost focus')
                        elif ending in ('stop', 'error'):
                            raise RuntimeError(ending)
                        elif ending == 'stall':
                            fuses[-1].fire()  # simulate expiry while capture has not returned
                            self.assertEqual(events, ['down', 'up'])
                    executor._last_frame_time += 1
                    return SimpleNamespace(shape=(1080, 1920, 3))

                task.next_frame = take
                ending_page = {'page': 'error', 'label': 'error'}
                states = iter((idle, idle, defense if ending == 'defense'
                               else {'page': 'cinematic'} if ending == 'cinematic'
                               else ending_page, ending_page))
                with acquire_window_lease() as lease, patch.object(self.c, 'AttackHold', return_value=hold), \
                        patch.object(self.c, '_controller', return_value=lambda _: (device, 'mouse')), \
                        patch.object(self.c, 'prompt_regions', return_value={}), \
                        patch.object(self.c.Player, 'step', side_effect=lambda *_: next(states)):
                    if ending in ('pause', 'focus', 'stop', 'error'):
                        with self.assertRaises(RuntimeError):
                            self.c.run_combat(task, driver, lease, SimpleNamespace(assert_clear=Mock()))
                    else:
                        self.c.run_combat(task, driver, lease, SimpleNamespace(assert_clear=Mock()))
                self.assertEqual(events, ['down', 'up'])
                fuses[-1].fire()
                self.assertEqual(events, ['down', 'up'])

    def test_attack_has_gap_and_expired_timer_cannot_end_next_pulse(self):
        from unittest.mock import Mock, patch
        calls, device = [], Mock()
        def timer(seconds, callback, args):
            calls.append(lambda: callback(*args))
            return Mock()
        hold = self.c.AttackHold(timer)
        with patch.object(self.c, '_controller', return_value=lambda key: (device, 'left')), \
                patch('time.monotonic') as clock:
            clock.return_value = 1.
            self.assertTrue(hold.start(None, lambda: None))
            calls[0]()
            self.assertFalse(hold.start(None, lambda: None))
            clock.return_value = 1.05
            self.assertTrue(hold.start(None, lambda: None))
            calls[0]()
            self.assertEqual(device.release.call_count, 1)
            hold.stop()
        self.assertEqual(device.release.call_count, 2)

    def test_optional_prompt_without_template_stops(self):
        from unittest.mock import Mock
        features = Mock()
        features.feature_exists.return_value = False
        self.assertEqual(self.c.prompt_regions(features, {}), {})
        with self.assertRaises(RuntimeError):
            self.c.prompt_regions(features, {self.c.OPTIONAL['parry']: True})

    def test_packed_parry_templates_satisfy_the_preflight(self):
        present = {'sp_auto_combat_parry_bright', 'sp_auto_combat_parry_dark'}
        features = SimpleNamespace(feature_exists=present.__contains__)
        config = {self.c.OPTIONAL['parry']: True}
        self.assertEqual(self.c.prompt_regions(features, config), {})
        present.remove('sp_auto_combat_parry_bright')
        with self.assertRaises(RuntimeError):
            self.c.prompt_regions(features, config)

    def test_control_mapping_and_no_relock_after_an_interruption(self):
        self.assertEqual([self.c.KEYS[k][0] for k in ('lock','attack','parry','dodge')],
                         ['middle','left','right','shift'])
        d = self.c.Decision()
        options = {self.c.LOCK_ONCE: True, self.c.ATTACK: True}
        ready = dict(self.frame, lock_hint=True, ultimate_ready=False, skill_ready=False)
        sequence = [ready, ready, ready, {'page':'unknown'}, ready, ready]
        actions = [d.next_action(s, options, i*.2) for i, s in enumerate(sequence)]
        self.assertEqual(actions, [None, 'lock', 'attack', None, None, 'attack'])
        guard = self.c.Decision()
        options[self.c.OPTIONAL['parry']] = True
        defense = dict(ready, parry=True)
        self.assertIsNone(guard.next_action(defense, options, 0))
        self.assertEqual(guard.next_action(defense, options, .05), 'parry')

    def test_attack_continues_while_frames_confirm_then_releases_on_stall(self):
        from unittest.mock import Mock, patch
        callbacks, device = [], Mock()
        def timer(seconds, callback, args):
            callbacks.append(callback)
            return Mock()
        hold = self.c.AttackHold(timer)
        with patch.object(self.c, '_controller', return_value=lambda k: (device, k)), patch('time.monotonic') as clk:
            clk.return_value = 1.
            self.assertTrue(hold.start(None, lambda: None))
            clk.return_value = 1.06
            self.assertFalse(hold.start(None, lambda: None))
            clk.return_value = 1.10
            callbacks[0]()
            device.release.assert_not_called()
            device.press.assert_called_once_with('left')
            clk.return_value = 1.17
            callbacks[1]()
            hold.stop()
            device.release.assert_called_once_with('left')

    def test_controller_stops_on_occluded_in_client_cursor_and_recenters_only_outside(self):
        from unittest.mock import Mock, patch
        device = Mock()
        guard = Mock()
        # 客户区内光标被遮挡（即使中心未被遮挡）必须立即停止，不得回中绕过遮挡校验。
        native = SimpleNamespace(target=7, size=(1920, 1080), point=(1, 1), clickable=lambda: True,
                                 _key_controller=lambda k: (device, k), get_mouse_button=lambda k: k,
                                 move=Mock())
        fake = {'win32api': SimpleNamespace(GetAsyncKeyState=lambda _: 0),
                'win32gui': SimpleNamespace(GetCursorPos=lambda: (50, 50),
                                            ScreenToClient=lambda h, p: p,
                                            ClientToScreen=lambda h, p: p,
                                            WindowFromPoint=lambda p: 7 if p == (960, 540) else 99),
                'pynput': SimpleNamespace(mouse=SimpleNamespace(Controller=lambda: device))}
        with patch.dict('sys.modules', fake), self.assertRaisesRegex(RuntimeError, '遮挡'):
            self.c._controller(native, guard)('left')
        native.move.assert_not_called()

        # 光标真正在客户区外且中心未遮挡时，允许清旧目标后回中并继续校验。
        guard.reset_mock()
        cursor = [(-20, 50)]
        def move_to(cx, cy):
            self.assertIsNone(native.point)
            cursor[0] = (cx, cy)
        native.move = Mock(side_effect=move_to)
        fake['win32gui'] = SimpleNamespace(GetCursorPos=lambda: cursor[0],
                                           ScreenToClient=lambda h, p: p,
                                           ClientToScreen=lambda h, p: p,
                                           WindowFromPoint=lambda p: 7 if p[0] >= 0 else 99)
        with patch.dict('sys.modules', fake), patch('time.sleep'):
            pair = self.c._controller(native, guard)('left')
        self.assertEqual(pair, (device, 'left'))
        native.move.assert_called_once_with(960, 540)
        self.assertEqual(guard.call_count, 3)
