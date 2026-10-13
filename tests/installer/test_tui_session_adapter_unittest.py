"""Actual TUI adapter method contracts, isolated from unavailable Textual.

AST extraction executes repository methods with widget fakes, not a Live UI.
"""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest

APP = Path(__file__).resolve().parents[2] / 'skorionos/airootfs/usr/local/lib/installer/tui/app.py'
TREE = ast.parse(APP.read_text())

def method(cls, name, globals_=None):
    node = next(n for c in TREE.body if isinstance(c, ast.ClassDef) and c.name == cls for n in c.body if isinstance(n, ast.FunctionDef) and n.name == name)
    code = ast.Module(body=[node], type_ignores=[])
    ns = {'installer_log_file': lambda: '/tmp/fake.log', 'Button': SimpleNamespace(Pressed=object), 'Label': object, **(globals_ or {})}
    exec(compile(code, str(APP), 'exec'), ns)
    return ns[name]

class TuiContractTests(unittest.TestCase):
    def test_bootstrap_uses_shared_session(self):
        calls = []
        app = SimpleNamespace(plan=object())
        screen = SimpleNamespace(app=app, session=SimpleNamespace(run_bootstrap=lambda *a, **kw: calls.append((a,kw))))
        method('BootstrapScreen', '_run')(screen)
        self.assertEqual(calls, [((app.plan,), {'holder':app, 'log_file':'/tmp/fake.log'})])
    def test_deploy_uses_shared_session(self):
        calls=[]; plan=object()
        screen=SimpleNamespace(app=SimpleNamespace(plan=plan), session=SimpleNamespace(run_deploy=lambda *a, **kw: calls.append((a,kw))))
        method('InstallScreen','_run')(screen)
        self.assertEqual(calls, [((plan,), {'log_file':'/tmp/fake.log'})])
    def test_cancel_requests_without_navigation(self):
        calls=[]; button=SimpleNamespace(id='exit',disabled=False)
        screen=SimpleNamespace(_ready=False, session=SimpleNamespace(cancel=lambda:calls.append('cancel')), query_one=lambda *a: SimpleNamespace(update=lambda text:calls.append(text)))
        method('ExecutionScreen','on_button_pressed')(screen,SimpleNamespace(button=button))
        self.assertEqual(calls[0], 'cancel'); self.assertTrue(button.disabled)
    def test_no_fabricated_stage_percent(self):
        source=ast.unparse(next(n for c in TREE.body if isinstance(c,ast.ClassDef) and c.name=='ExecutionScreen' for n in c.body if isinstance(n,ast.FunctionDef) and n.name=='_emit'))
        self.assertNotIn('bar.advance(',source); self.assertIn('event.cancelled',source); self.assertIn('total=None',source)
    def test_blocked_partial_has_no_next(self):
        source=ast.unparse(next(c for c in TREE.body if isinstance(c,ast.ClassDef) and c.name=='ProductMessageScreen'))
        self.assertIn("('incomplete', 'unknown', 'ambiguous')",source)
        self.assertNotIn('BTN_CLEANUP',source)

if __name__=='__main__': unittest.main()
