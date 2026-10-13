"""Independent real Textual Pilot checks. All subprocesses are harmless fixtures."""
import asyncio
import os
from pathlib import Path
import sys
import threading
import pytest
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'skorionos/airootfs/usr/local/lib'))

@pytest.fixture(autouse=True)
def safe_env(monkeypatch,tmp_path):
    for key in tuple(os.environ):
        if key.startswith('INSTALLER_'):monkeypatch.delenv(key,raising=False)
    for key,value in {'INSTALLER_DEV':'1','INSTALLER_SIMULATION':'1','INSTALLER_REQUIRE_STUB':'1','INSTALLER_DRY_RUN':'0','INSTALLER_SIM_DISK':'sda','INSTALLER_SIM_ONLINE':'1','INSTALLER_LOG_FILE':str(tmp_path/'log')}.items():monkeypatch.setenv(key,value)
    monkeypatch.setenv('INSTALLER_FRZR_DEPLOY',str(ROOT/'scripts/installer-stubs/frzr-deploy'))

async def until(pilot,predicate,seconds=3):
    for _ in range(int(seconds/.025)):
        if predicate():return
        await pilot.pause(.025)
    assert predicate()

@pytest.mark.parametrize('quit_key', ['q', 'ctrl+c'])
def test_q_and_duplicate_cancel_keep_real_execution_owned(monkeypatch,tmp_path,quit_key):
    from installer.tui.app import InstallerTui,BootstrapScreen,CompleteScreen
    from installer.engine import InstallPlan
    ready=tmp_path/'ready';release=tmp_path/'release';done=tmp_path/'done';count=tmp_path/'count'
    fixture=tmp_path/'bootstrap-fixture'
    fixture.write_text('#!'+sys.executable+'\n'+f'''import time
from pathlib import Path
with Path({str(count)!r}).open('a') as fh:fh.write('start\\n')
Path({str(ready)!r}).touch()
print('PROTECTED fixture',flush=True)
for _ in range(200):
 if Path({str(release)!r}).exists():break
 time.sleep(.025)
Path({str(done)!r}).touch()
print('DONE',flush=True)
''')
    fixture.chmod(0o700);monkeypatch.setenv('INSTALLER_FRZR_BOOTSTRAP',str(fixture))
    async def run():
        app=InstallerTui(InstallPlan(disk='sda',mode='fresh'))
        async with app.run_test(size=(120,48)) as pilot:
            screen=BootstrapScreen();await app.push_screen(screen)
            try:
                await until(pilot,ready.exists)
                await pilot.press(quit_key)
                await pilot.pause(.1)
                assert app.screen is screen
                assert not screen._ready
                assert screen.session.process is not None
                assert not done.exists()
                await pilot.click('#exit');await pilot.click('#exit')
                assert count.read_text().splitlines()==['start']
                assert not screen._ready
            finally:release.touch()
            await until(pilot,lambda:isinstance(app.screen,CompleteScreen))
            assert app.screen.status=='cancelled'
            assert done.exists()
            assert screen.session.process is None
    asyncio.run(run())

def test_wifi_cancel_then_old_callback_never_pops_next_screen(monkeypatch,tmp_path):
    from installer.tui.app import InstallerTui,WifiPasswordScreen
    from installer.network.core import WifiNetwork
    class FakeWifi:
        def __init__(self):self.calls=0;self.cancel=threading.Event();self.callback=None
        def connect(self,net,password,callback):self.calls+=1;self.callback=callback;return self.cancel
    async def run():
        app=InstallerTui();wifi=FakeWifi()
        async with app.run_test(size=(120,48)) as pilot:
            previous=app.screen
            screen=WifiPasswordScreen(WifiNetwork('Fixture',40,True,False),wifi)
            await app.push_screen(screen);await pilot.pause()
            screen.query_one('#wifi_password').value='fixture-secret'
            await pilot.press('enter');await pilot.press('enter')
            assert wifi.calls==1
            await pilot.press('escape');await pilot.pause()
            assert app.screen is previous
            assert wifi.cancel.is_set()
            errors=[];finished=threading.Event()
            def late():
                try:wifi.callback(True,None,'Fixture')
                except BaseException as e:errors.append(repr(e))
                finally:finished.set()
            threading.Thread(target=late).start()
            await until(pilot,finished.is_set)
            await pilot.pause(.1)
            assert app.screen is previous
            assert errors==[]
    asyncio.run(run())


def test_network_refresh_old_callback_after_page_exit(monkeypatch,tmp_path):
    from installer.tui.app import InstallerTui,NetworkScreen
    from installer.network.core import NetworkSnapshot
    class FakeWifi:
        def __init__(self):self.callback=None;self.cancel=threading.Event();self.snapshot=NetworkSnapshot()
        def is_online(self):return False
        def refresh_async(self,callback,force=False):self.callback=callback;return self.cancel
        def scan(self):return []
        def connected_ssid(self):return None
    async def run():
        app=InstallerTui();wifi=FakeWifi()
        async with app.run_test(size=(120,48)) as pilot:
            previous=app.screen
            screen=NetworkScreen();screen._wifi=wifi
            await app.push_screen(screen);await pilot.pause()
            assert wifi.callback is not None
            await app.pop_screen();await pilot.pause()
            assert wifi.cancel.is_set()
            errors=[];finished=threading.Event()
            def late():
                try:wifi.callback(wifi.snapshot,None)
                except BaseException as e:errors.append(repr(e))
                finally:finished.set()
            threading.Thread(target=late).start()
            await until(pilot,finished.is_set)
            assert app.screen is previous
            assert errors==[]
    asyncio.run(run())
