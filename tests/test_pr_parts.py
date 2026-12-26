"""核对 Windows 检查的分组和汇总。"""
from fnmatch import fnmatch
from pathlib import Path
import re
from string import ascii_letters, digits
import unittest


TESTS = Path(__file__).resolve().parent
WORKFLOW = (TESTS.parent / '.github/workflows/pr-tests.yml').read_text(encoding='utf-8')
ARCHITECTURE = 'python -S -m unittest tests.test_architecture tests.test_import_cycles tests.test_architecture_entries -v'


class PrPartsTests(unittest.TestCase):
    def test_first_group_checks_architecture_before_install(self):
        parts = WORKFLOW.split('\n  offline:\n')[0]
        steps = re.split(r'^      - ', parts, flags=re.M)[1:]
        checks = [i for i, step in enumerate(steps) if f'        run: {ARCHITECTURE}' in step.splitlines()]
        self.assertEqual(len(checks), 1, '需要一个独立的无依赖架构检查步骤')
        check = checks[0]
        self.assertIn('        if: matrix.part == 1', steps[check].splitlines())
        self.assertNotIn('continue-on-error:', steps[check])
        self.assertTrue(any(step.startswith('uses: actions/setup-python@') for step in steps[:check]))
        installs = [i for i, step in enumerate(steps) if 'python -m pip install' in step]
        self.assertTrue(installs)
        self.assertLess(check, installs[0])

    def test_each_file_runs_in_exactly_one_group(self):
        self.assertEqual(re.findall(r'^ +- part: (\d+)$', WORKFLOW, re.M), ['1', '2', '3', '4', '5'])
        patterns = re.findall(r"^ +pattern: '([^']+)'$", WORKFLOW, re.M)
        self.assertEqual(len(patterns), 5)
        self.assertIn("python -m unittest discover -s tests -p '${{ matrix.pattern }}' -v", WORKFLOW)
        names = {path.name for path in TESTS.glob('test*.py')}
        # 包括短文件名、尚未出现的首字母和后缀。
        chars = ascii_letters + digits + '_中'
        names.update(f'test_{a}{b}.py' for a in chars for b in chars)
        names.update(f'test_{a}.py' for a in chars)
        names.update(('test_.py', 'test_monthly_card.py'))
        for name in names:
            self.assertEqual(sum(fnmatch(name, p) for p in patterns), 1, name)

    def test_original_check_needs_every_group(self):
        parts, check = WORKFLOW.split('\n  offline:\n')
        self.assertIn('fail-fast: false\n', parts)
        self.assertIn('    name: Windows x64 / Python 3.12\n    needs: parts\n    if: always() && (', check)
        self.assertIn('test "${{ needs.parts.result }}" = success', check)


if __name__ == '__main__':
    unittest.main()
