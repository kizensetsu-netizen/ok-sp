"""记录哪些 src 模块不依赖 Windows、OK 运行库和 Qt 即可导入（#50）。

纯逻辑模块（识别、编排、分辨率等）在 WSL/Linux 上能导入，离线单测才有意义。
本测试在子进程里屏蔽这些依赖后逐个导入，Windows 与 Linux 结果一致。
新模块若确需在顶层导入下列依赖，加入 NEEDS_PLATFORM 并写明原因。
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 顶层导入即需要的依赖：pywin32/psutil 等 Windows 库，OK 运行库，Qt。
BLOCKED = ('win32api', 'win32con', 'win32gui', 'win32process', 'win32security', 'win32ui',
           'win32clipboard', 'win32com', 'pywintypes', 'pythoncom', 'psutil', 'comtypes',
           'pycaw', 'pydirectinput', 'd3dshot', 'pynput', 'ok', 'PySide6', 'shiboken6')

# 允许在顶层依赖上述库的模块。其余 src 模块和 main 都须能在屏蔽后导入。
NEEDS_PLATFORM = {
    'src.windows': 'pywin32、psutil、OK 窗口接口',
    'src.estate_input': 'win32gui、OK 截图与输入',
    'src.estate_live': 'pywin32、psutil、OK WGC 截图与 pynput 输入',
    'src.estate_local': 'win32gui、OK PostMessage 输入',
    'src.estate_reader': 'OK 模板',
    'src.read_daily': 'OK 模板',
    'src.gacha.board': 'Qt',
    'src.gacha.page': 'Qt',
    'src.gacha.paint': 'Qt',
    'src.gacha.poster': 'Qt',
    'src.look.controls': 'Qt',
    'src.look.desk': 'Qt',
    'src.look.melt': 'Qt',
    'src.look.pages': 'Qt',
    'src.look.popups': 'Qt',
    'src.look.settings': 'Qt',
    'src.look.shell': 'Qt',
    'src.look.tasklist': 'Qt',
    'src.look.workshop': 'Qt 工坊卡片和详情',
    'src.offline': 'OK 与 Qt 本地工具界面',
    'src.overview': 'OK 界面组件与 Qt',
    'src.preview': 'OK 调试界面与 Qt',
    'src.tasks.ActivityTask': 'OK BaseTask',
    'src.tasks.AutoEstateTask': 'OK BaseTask、psutil、pywintypes',
    'src.tasks.BaseSPTask': 'OK BaseTask',
    'src.tasks.BountyTask': 'OK BaseTask',
    'src.tasks.GachaTask': 'OK BaseTask',
    'src.tasks.GatherTask': 'OK BaseTask',
    'src.tasks.HerdTask': 'OK BaseTask',
    'src.tasks.StreetHuntTask': 'OK BaseTask',
    'src.tasks.CombatTask': 'OK BaseTask',
    'src.tasks.ConnectionCheckTask': 'OK BaseTask',
    'src.tasks.DailyInspectionTask': 'OK BaseTask',
    'src.tasks.DailyReadTask': 'OK BaseTask',
    'src.tasks.DailyRoundTask': 'OK BaseTask',
    'src.tasks.DailyUnifiedTask': 'OK BaseTask',
    'src.tasks.EstateTask': 'OK BaseTask',
    'src.tasks.AssistTask': 'OK TriggerTask',
    'src.tasks.FramePumpTask': 'OK TriggerTask',
    'src.tasks.HotelTask': 'OK BaseTask',
    'src.tasks.LauncherTask': 'OK BaseTask、Windows 窗口连接',
    'src.tasks.MailReadTask': 'OK BaseTask',
    'src.tasks.StoryTask': 'OK BaseTask',
    'src.tasks.PreviewTask': 'OK BaseTask',
    'src.tasks.ScreenReadTask': 'OK BaseTask',
    'src.tasks.SignInTask': 'OK BaseTask',
    'src.tasks.TrainingReadTask': 'OK BaseTask',
    'src.tasks.TrainingTask': 'OK BaseTask',
    'src.tasks.WeeklyReviewTask': 'OK BaseTask、Qt 图标',
}

PROBE = r'''
import importlib, json, pkgutil, sys
root, blocked = sys.argv[1], tuple(json.loads(sys.argv[2]))
sys.path.insert(0, root)

class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] in blocked:
            raise ModuleNotFoundError(f'blocked {name}', name=name)
        return None

sys.meta_path.insert(0, Block())
import src
names = ['main'] + sorted(m.name for m in pkgutil.walk_packages(src.__path__, 'src.', onerror=lambda _: None))
result = {}
for name in names:
    try:
        importlib.import_module(name)
        result[name] = ''
    except Exception as error:
        result[name] = f'{type(error).__name__}: {error}'
print(json.dumps(result))
'''


class PlatformImportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import numpy  # noqa: F401
            import cv2  # noqa: F401
        except ImportError as error:
            raise unittest.SkipTest(f'需要 NumPy 和 OpenCV：{error.name}')
        env = dict(os.environ, QT_QPA_PLATFORM='offscreen', PYTHONDONTWRITEBYTECODE='1')
        proc = subprocess.run([sys.executable, '-c', PROBE, str(ROOT), json.dumps(BLOCKED)],
                              cwd=ROOT, env=env, capture_output=True, text=True,
                              encoding='utf-8', timeout=300)
        if proc.returncode:
            raise AssertionError(proc.stderr[-2000:])
        cls.result = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_portable_modules_import_without_windows_ok_or_qt(self):
        failed = {name: error for name, error in self.result.items()
                  if error and name not in NEEDS_PLATFORM}
        self.assertEqual(failed, {}, '这些模块顶层导入了 Windows/OK/Qt 依赖；'
                                     '改为函数内导入，或加入 NEEDS_PLATFORM 并写明原因')

    def test_platform_list_names_existing_modules(self):
        self.assertEqual(sorted(set(NEEDS_PLATFORM) - set(self.result)), [])

    def test_core_logic_modules_are_portable(self):
        # 核心识别和编排逻辑应保持可在 WSL 离线测试。
        for name in ('main', 'src.config', 'src.resolution', 'src.daily_flow.orchestrator',
                     'src.daily_flow.template_match', 'src.daily_flow.ocr',
                     'src.daily_flow.frame_gate', 'src.daily_flow.actions'):
            with self.subTest(name=name):
                self.assertEqual(self.result.get(name), '')


if __name__ == '__main__':
    unittest.main()
