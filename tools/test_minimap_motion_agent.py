"""用本地 Windows 运行包回放触控通道，含宿主停止任务。仅绑定内存控制器，不访问模拟器。"""

import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'install'
OUT = ROOT / 'debug/motion-agent'
FIXTURES = ROOT / 'tools/fixtures'


def replay_action(context, case):
    from cat_diary import CatDiaryRunner, RoadMap
    from minimap_navigation import MiniMapNavigator, MapAtlas, Observation
    import minimap_motion

    assert context.tasker.controller.uuid == 'motion-fixture'
    assert context.tasker.controller.info['type'] == 'custom'
    runner = CatDiaryRunner(context)
    runner.tracking_cat = True
    session = MiniMapNavigator(runner, '隐居村落伊杜依斯')
    session.position = (629, 530)
    session.last_calibration = time.monotonic()
    session.observation = Observation(session.position, 20, 1., transform=((2, 0, 394), (0, 2, 342)))
    session.road = RoadMap.from_segments([[450, 530, 1020, 530]])
    base = np.zeros((720, 1280, 3), np.uint8)
    full = base.copy()
    with np.load(FIXTURES / 'minimap_motion.npz') as data:
        base[245:570, 460:910] = data['current']
        full[245:570, 460:910] = data['initial-map']
    session.atlas = MapAtlas(base, [full], session.map_name, session.position)

    # 仅替换设备能力声明，按下、截图、配准、停止、抬起均经正式 Agent 通道。
    info = dict(type='adb', config={'extras': {'mumu': {'enable': True}}},
                input_methods=8, screencap_methods=64)
    supported = minimap_motion.supports_hold(SimpleNamespace(info=info))
    with patch.object(minimap_motion, 'supports_hold', return_value=supported):
        target = (676, 530) if case == 'turnback' else (672, 530)
        assert minimap_motion.hold_horizontal(session, session.road, target, 'right', moving=True)
    if session.motion_anchor is None:
        return False
    x = session.motion_anchor[0]
    if case == 'turnback':
        return 648 <= x <= 655
    if case == 'button':
        return 635 <= x <= 644
    return x >= 660


def serve(identifier, case):
    from maa.agent.agent_server import AgentServer
    from maa.custom_action import CustomAction

    class Replay(CustomAction):
        def run(self, context, argv):
            try:
                return replay_action(context, case)
            except RuntimeError as exc:
                if '用户停止' in str(exc):
                    print('STOPPED', flush=True)
                    return False
                traceback.print_exc()
                return False
            except Exception:
                traceback.print_exc()
                return False

    AgentServer.custom_action('OfflineMotion')(Replay)
    AgentServer.start_up(identifier)
    AgentServer.join()
    AgentServer.shut_down()


def check(case):
    from maa.agent_client import AgentClient
    from maa.resource import Resource
    from maa.tasker import Tasker
    sys.path.insert(0, str(ROOT / 'tools'))
    from test_minimap_ocr import OfflineController

    class Recorder(OfflineController):
        def __init__(self):
            super().__init__()
            self.actions = []
            self.moving = False
            self.index = 0
            self.frame = np.zeros((720, 1280, 3), np.uint8)
            with np.load(FIXTURES / 'cat_diary_moving_button.npz') as buttons:
                self.frame[625:703, 25:145] = buttons['menu_0']
                self.frame[630:703, 235:320] = buttons['map_0']
                self.button = buttons['button_0']
                self.roi = buttons['roi_0']
            with np.load(FIXTURES / 'minimap_motion.npz') as data:
                self.mini = data['run']
            if case == 'turnback':
                # 用真实裁片合成水平折返。保留角色环绘制层，羽毛底部 3 行被遮挡。
                with np.load(FIXTURES / 'minimap_targets.npz') as data:
                    icon = data['palace_base'][50:64, 1095:1112]
                for i, image in enumerate(self.mini):
                    left = 132 + min(i, 5) - max(i-5, 0)
                    image[76:90, left:left+17] = icon

        def request_uuid(self):
            return 'motion-fixture'

        def screencap(self):
            self.frame[20:175, 1020:1262] = self.mini[min(self.index, len(self.mini)-1)]
            if case == 'button' and self.index >= 12:
                x, y, w, h = self.roi
                self.frame[y:y+h, x:x+w] = self.button
            if self.moving:
                self.index += 1
            return self.frame.copy()

        def touch_down(self, contact, x, y, pressure):
            self.actions.append(('down', contact, x, y))
            return True

        def touch_move(self, contact, x, y, pressure):
            self.actions.append(('move', contact, x, y))
            self.moving = True
            return True

        def touch_up(self, contact):
            self.actions.append(('up', contact))
            self.moving = False
            return True

    controller = Recorder()
    assert controller.post_connection().wait().succeeded
    resource = Resource()
    client = AgentClient()
    assert client.set_timeout(10000) and client.bind(resource)
    assert resource.post_bundle(PACKAGE / 'resource').wait().succeeded
    tasker = Tasker()
    assert tasker.bind(resource, controller)
    path = OUT / (case + '.log')
    with path.open('w', encoding='utf8') as log:
        process = subprocess.Popen(
            [str(PACKAGE / 'python/python.exe'), '-u', '-X', 'utf8', str(Path(__file__).resolve()),
             '--server', client.identifier, case], cwd=PACKAGE, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            assert client.connect()
            job = tasker.post_task('OfflineMotion', {'OfflineMotion': {
                'action': 'Custom', 'custom_action': 'OfflineMotion'}})
            if case == 'stop':
                deadline = time.monotonic() + 10
                while controller.index < 5 and not job.done and time.monotonic() < deadline:
                    time.sleep(.004)
                assert controller.moving, path
                tasker.post_stop().wait()
            job.wait()
            assert client.disconnect() and process.wait(timeout=10) == 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
    # 停止时宿主 job 状态可能已结束，必须看 Agent 停止记录与实际触点序列。
    if case == 'stop':
        assert 'STOPPED' in path.read_text(encoding='utf8') and controller.index < 15, path
    elif case == 'turnback':
        assert job.succeeded and 18 <= controller.index <= 22, path
        assert 'reason=接近目标或路口' in path.read_text(encoding='utf8'), path
    elif case == 'button':
        assert job.succeeded and controller.index == 13, path
        assert 'reason=场景变化或交互' in path.read_text(encoding='utf8'), path
    else:
        assert job.succeeded and controller.index >= 23, path
    assert controller.actions == [('down', 0, 200, 450), ('move', 0, 380, 450), ('up', 0)], path
    print('PASS', path.stem, controller.index, controller.actions, flush=True)


if __name__ == '__main__':
    os.environ['TEMP'] = os.environ['TMP'] = str(PACKAGE / 'temp')
    if sys.argv[1:2] == ['--server']:
        serve(sys.argv[2], sys.argv[3])
    else:
        from maa.library import Library
        from maa.toolkit import Toolkit
        Library.open(PACKAGE / 'runtimes/win-x64/native')
        OUT.mkdir(parents=True, exist_ok=True)
        Toolkit.init_option(OUT)
        for case in ('normal', 'turnback', 'button', 'stop'):
            check(case)
