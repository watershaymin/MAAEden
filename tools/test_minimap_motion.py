"""横移、移动羽毛、重叠图例及停止保护。离线回放，不连接游戏。"""

import math
from pathlib import Path
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'agent'))

from cat_diary import CatDiaryRunner, RoadMap
from minimap_motion import (MovingTarget, hold_horizontal, horizontal_limit,
                            motion_observation, supports_hold)
from minimap_navigation import (LocalizationLost, MapAtlas, MiniMapNavigator,
                                Observation, pulse_position, MINI_ROI, crop)
from minimap_tracking import button_regions, feather_hints, occluded_ring, ring_candidates
from navigation import walk_road


def flat():
    return RoadMap.from_segments([[300, 300, 900, 300]])


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = np.load(ROOT / 'tools/fixtures/minimap_motion.npz')

    @classmethod
    def tearDownClass(cls):
        cls.data.close()

    def test_overlapping_quest_swords_exit_and_missing_arc(self):
        for key, center in [('konium_swords', (32, 27)), ('exit', (38, 30)),
                            ('city', (39, 30)), ('missing', (39, 30))]:
            with self.subTest(key=key):
                images = self.data[key]
                roi = (0, 0, images.shape[2], images.shape[1])
                self.assertLess(math.dist(pulse_position(images, roi), center), 1)
                with self.assertRaises(LocalizationLost):
                    pulse_position([images[0]] * 8, roi)

    def test_actual_running_frames_registered_in_both_directions(self):
        base = np.zeros((720, 1280, 3), np.uint8)
        full = base.copy()
        base[245:570, 460:910] = self.data['current']
        full[245:570, 460:910] = self.data['initial-map']
        nav = MiniMapNavigator(Mock(), '隐居村落伊杜依斯')
        nav.atlas = MapAtlas(base, [full], nav.map_name, (630, 530))
        frame = np.zeros_like(base)
        for key, start, end, sign in [('right', 629, 670, 1), ('left', 672, 634, -1)]:
            positions = []
            for mini in self.data[key]:
                crop(frame, MINI_ROI)[:] = mini
                position, points = motion_observation(nav, frame, True)
                self.assertEqual(points, [])
                self.assertLess(abs(position[1]-530), 4)
                positions.append(position[0])
            self.assertAlmostEqual(positions[0], start, delta=3)
            self.assertAlmostEqual(positions[-1], end, delta=3)
            self.assertTrue(all(sign*(b-a) >= -2 for a, b in zip(positions, positions[1:])))
        crop(frame, MINI_ROI)[:] = 0
        with self.assertRaises(LocalizationLost):
            motion_observation(nav, frame, True)

    def test_partial_arc_requires_a_fresh_ring_and_cannot_seed_another_frame(self):
        city = self.data['city']
        self.assertEqual(ring_candidates(city[3]), [])
        self.assertIsNone(occluded_ring(city[3], (17, 30)))
        self.assertIsNone(occluded_ring(np.zeros_like(city[3]), (39, 30)))
        nav = MiniMapNavigator(Mock(), '水城')
        nav.atlas = Mock()
        nav.atlas.register.return_value = Observation((500, 300), 16, .5)
        frame = np.zeros((720, 1280, 3), np.uint8)
        mini = crop(frame, MINI_ROI)
        h, w = city.shape[1:3]
        mini[:h, :w] = city[3]
        with self.assertRaises(LocalizationLost):
            motion_observation(nav, frame, False)
        mini[:h, :w] = city[2]
        motion_observation(nav, frame, False)
        mini[:h, :w] = city[3]
        motion_observation(nav, frame, False)
        center = nav.atlas.register.call_args.args[1]
        self.assertLess(math.dist(center, (MINI_ROI[0]+39, MINI_ROI[1]+30)), 1.)
        with self.assertRaises(LocalizationLost):
            motion_observation(nav, frame, False)
        self.assertEqual(nav.atlas.register.call_count, 2)

    def test_two_visible_player_rings_are_not_resolved_by_old_location(self):
        nav = MiniMapNavigator(Mock(), '水城')
        nav.motion_ring = (39, 30)
        nav.atlas = Mock()
        frame = np.zeros((720, 1280, 3), np.uint8)
        mini = crop(frame, MINI_ROI)
        sample = self.data['city'][2]
        h, w = sample.shape[:2]
        mini[:h, :w] = mini[:h, w:2*w] = sample
        with self.assertRaisesRegex(LocalizationLost, '候选 2'):
            motion_observation(nav, frame, False)
        nav.atlas.register.assert_not_called()

    def test_early_settle_only_when_the_two_centers_agree(self):
        for key, count in [('konium_swords', 4), ('city', 8)]:
            samples = self.data[key]
            h, w = samples.shape[1:3]
            frames = [np.zeros((720, 1280, 3), np.uint8) for _ in samples]
            for frame, sample in zip(frames, samples):
                frame[60:60+h, 1080:1080+w] = sample
            nav = MiniMapNavigator(Mock(), '地图')
            nav.motion_anchor = (500, 300)
            nav.burst = Mock(side_effect=[frames[:4], frames[4:]])
            self.assertEqual(len(nav.settled_frames()), count)

    def test_covered_feather_needs_three_consistent_frames_and_a_road(self):
        nav = MiniMapNavigator(Mock(), '测试')
        nav.position = (640, 300)
        nav.observation = Observation(nav.position, 12, 1., transform=((2, 0, 400), (0, 2, 204)))
        nav.road = flat()
        nav.calibrate = Mock()
        with np.load(ROOT / 'tools/fixtures/minimap_targets.npz') as data:
            frame = data['palace_base']
        mini = crop(frame, MINI_ROI)
        # 用同一张实机图里的任务标记遮住羽毛最左侧，遮挡是人为构造的。
        mini[31:48, 74:80] = mini[50:67, 82:88]
        self.assertEqual(len(feather_hints(mini)), 1)
        nav.frames = [frame] * 3
        with patch('minimap_navigation.feather_points', return_value=[]):
            points = nav.cat_targets()
        self.assertEqual(len(points), 1)
        self.assertLess(math.dist(points[0], (566, 300)), 4)
        nav.calibrate.assert_not_called()
        nav.road = RoadMap.from_segments([[500, 450, 600, 450]])
        self.assertEqual(nav.partial_targets(), [])
        nav.road = flat()
        nav.frames[0] = np.zeros_like(frame)
        self.assertEqual(nav.partial_targets(), [])
        with patch('minimap_navigation.feather_hints', return_value=[(83, 48), (95, 48)]):
            self.assertEqual(nav.partial_targets(), [])

    def test_no_guess_at_clipped_icon_or_player(self):
        with np.load(ROOT / 'tools/fixtures/minimap_stadium_edge.npz') as data:
            self.assertEqual(feather_hints(data['mini']), [])
        for key in ('right', 'left', 'city', 'exit', 'konium_swords'):
            for mini in self.data[key]:
                self.assertEqual(feather_hints(mini), [])
        self.assertEqual(ring_candidates(np.zeros((155, 242, 3), np.uint8)), [])

    def test_full_map_covered_marker_obeys_offset_and_requires_all_three_frames(self):
        nav = MiniMapNavigator(Mock(), '测试')
        nav.offset = (4, 12)
        nav.road = RoadMap.from_segments([[450, 348, 720, 348]])
        with np.load(ROOT / 'tools/fixtures/minimap_targets.npz') as data:
            frame = data['palace_map']
        frame[326:360, 541:553] = frame[250:284, 890:902]
        nav.map_frames = [frame] * 3
        with patch('minimap_navigation.feather_points', return_value=[]):
            targets = nav.full_targets()
            self.assertEqual(len(targets), 1)
            self.assertLess(math.dist(targets[0], (554, 348)), 3)
            nav.map_frames[1] = np.zeros_like(frame)
            self.assertEqual(nav.full_targets(), [])

    def test_camera_pan_with_player_ring_pinned_to_map_edge(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        full = frame.copy()
        frame[245:570, 460:910] = self.data['current']
        full[245:570, 460:910] = self.data['initial-map']
        nav = MiniMapNavigator(None, '隐居村落伊杜依斯')
        nav.atlas = MapAtlas(frame, [full], nav.map_name, (629, 530))
        mini = crop(frame, MINI_ROI)
        mini[:] = self.data['right'][0]
        motion_observation(nav, frame, False)  # 先在原始整图锚点验证比例
        local, measured = [], []
        for sample in self.data['pan']:
            mini[:] = sample
            local.append(ring_candidates(mini)[0][0])
            position, _ = motion_observation(nav, frame, False)
            measured.append(position[0])
        self.assertLess(np.ptp(local[2:]), 1)
        self.assertGreater(measured[2] - measured[-1], 16)
        self.assertTrue(all(b <= a + 1 for a, b in zip(measured, measured[1:])))
        self.assertAlmostEqual(measured[-1], 518, delta=3)

    def test_reproject_moving_feather_while_player_moves(self):
        # 录制的伊杜依斯横移序列上叠加宫殿实机羽毛，构造反向运动，不冒充实机追猫。
        frame = np.zeros((720, 1280, 3), np.uint8)
        full = frame.copy()
        frame[245:570, 460:910] = self.data['current']
        full[245:570, 460:910] = self.data['initial-map']
        nav = MiniMapNavigator(None, '隐居村落伊杜依斯')
        nav.atlas = MapAtlas(frame, [full], nav.map_name, (630, 530))
        with np.load(ROOT / 'tools/fixtures/minimap_targets.npz') as data:
            icon = crop(data['palace_base'], MINI_ROI)[30:47, 75:92]
        road = RoadMap.from_segments([[450, 530, 1020, 530]])
        track = MovingTarget((701, 530), 1, 701)
        for i, (mini, stamp) in enumerate(zip(self.data['run'][:19], self.data['time'])):
            image = crop(frame, MINI_ROI)
            image[:] = mini
            x, y, _ = ring_candidates(mini)[0]
            nav.atlas.excluded = []
            ref = nav.atlas.register(frame, (x + MINI_ROI[0], y + MINI_ROI[1]))
            target = (701-i*1.1, 530)
            matrix = np.asarray(ref.transform)
            px, py = np.linalg.solve(matrix[:, :2], target-matrix[:, 2])
            left, top = round(px-8.5), round(py-17)
            image[top:top+17, left:left+17] = icon
            position, points = motion_observation(nav, frame, True)
            self.assertEqual(len(points), 1)
            self.assertLess(math.dist(points[0], target), 5)
            track.update(road, position, points, stamp)
        self.assertLess(abs(track.limit-target[0]), 5)
        self.assertGreater(position[0], 645)

    def test_scene_button_regions_cover_real_next_positions(self):
        with np.load(ROOT / 'tools/fixtures/cat_diary_moving_button.npz') as data:
            for i in range(5):
                frame = np.zeros((720, 1280, 3), np.uint8)
                x, y, w, h = data[f'roi_{i}']
                frame[y:y+h, x:x+w] = data[f'button_{i}']
                boxes = button_regions(frame)[:3]
                if i < 4:
                    a, b, u, v = data[f'expected_{i}']
                    self.assertTrue(any(l <= a and t <= b and l+width >= a+u and t+height >= b+v
                                        for l, t, width, height in boxes))
                else:
                    self.assertEqual(boxes, [])


class PlanningTests(unittest.TestCase):
    def test_turn_slope_and_gap_limit_the_hold(self):
        road = RoadMap.from_segments([[400, 300, 800, 300], [550, 300, 550, 400],
                                      [550, 400, 800, 400]])
        self.assertAlmostEqual(horizontal_limit(road, (400, 300), (790, 400), 1), 550, delta=6)
        self.assertAlmostEqual(horizontal_limit(road, (800, 300), (790, 400), -1), 550, delta=6)
        road = RoadMap.from_segments([[400, 300, 510, 300]], [[510, 300, 610, 340]])
        self.assertLessEqual(horizontal_limit(road, (400, 300), (610, 340), 1), 510)
        broken = RoadMap.from_segments([[400, 300, 500, 300], [580, 300, 650, 300]])
        with self.assertRaises(RuntimeError):
            horizontal_limit(broken, (400, 300), (620, 300), 1)

    def test_two_consistent_points_can_follow_a_reversal(self):
        track = MovingTarget((600, 300), 1, 600)
        road = flat()
        def feed(t, *points):
            track.update(road, (515, 300), points, t)
        feed(.1, (623, 300))
        self.assertEqual(track.limit, 600)
        feed(.2, (626, 300))
        self.assertAlmostEqual(track.limit, 626, delta=3)
        feed(.3, (601, 300))
        feed(.4, (598, 300))
        self.assertAlmostEqual(track.limit, 598, delta=3)
        previous = track.limit
        feed(.5, (620, 300), (610, 300))
        feed(.6, (620, 350))
        feed(.7, (800, 300))
        feed(.8)
        feed(1., (610, 300))
        feed(2., (610, 300))
        self.assertEqual(track.limit, previous)
        self.assertEqual(track.seen, .4)

    def test_missing_map_during_known_search_is_not_reopened_per_step(self):
        nav = MiniMapNavigator(Mock(), '地图')
        nav.observation = Observation((500, 300), 15, .4)
        nav.last_calibration = time.monotonic()-2
        nav.target_time, nav.target_source = time.monotonic()-1, 'map'
        nav.frames, nav.map_frames = [None, None], [None]
        nav.calibrate = Mock()
        with patch('minimap_navigation.feather_points', return_value=[]):
            self.assertEqual(nav.cat_targets(searching=True), [])
            nav.calibrate.assert_not_called()
            self.assertEqual(nav.cat_targets(), [])
            nav.calibrate.assert_called_once()


class MotionTests(unittest.TestCase):
    def setUp(self):
        self.controller = Mock()
        self.controller.info = dict(type='adb', config={'extras': {'mumu': {'enable': True}}},
                                    input_methods=-1, screencap_methods=64)
        self.runner = CatDiaryRunner(SimpleNamespace(tasker=SimpleNamespace(
            controller=self.controller, stopping=False)))
        self.runner.frame = Mock(return_value='image')
        self.runner.reco = Mock(return_value=True)
        self.runner.motion_interrupted = Mock(return_value=False)
        self.runner.action = Mock()
        self.nav = MiniMapNavigator(self.runner, '地图')
        self.runner.navigation_session = self.nav
        self.nav.position = (500, 300)
        self.nav.road = flat()
        self.nav.observation = Observation(self.nav.position, 15, .2, transform=((2, 0, 0), (0, 2, 0)))
        self.nav.last_calibration = time.monotonic()
        self.nav.atlas = Mock()
        self.reader = self.enterContext(patch('minimap_motion.motion_observation'))
        self.reader.return_value = ((500, 300), [])
        self.enterContext(patch('minimap_motion.time.sleep'))

    def walk(self):
        walk_road(self.runner, self.nav.road, (600, 300), 'right', 600, moving=True)

    def assert_released(self):
        self.controller.post_touch_down.assert_called_once_with(200, 450)
        self.controller.post_touch_move.assert_called_once_with(380, 450)
        self.controller.post_touch_up.assert_called_once_with()
        self.runner.action.assert_not_called()

    def test_continuous_motion_observes_a_cat_coming_toward_the_player(self):
        self.reader.side_effect = [((500+3*i, 300), [(600-2*i, 300)]) for i in range(30)]
        self.walk()
        self.assert_released()
        self.assertGreater(self.nav.motion_anchor[0], 540)
        self.assertLess(self.nav.motion_anchor[0], 570)
        self.assertEqual(self.nav.position, (500, 300))  # 不能拿按住过程中的坐标代替松手复测。
        self.nav.settled_frames = Mock(return_value=[object()] * 8)
        self.nav.atlas.observe.return_value = Observation((563, 300), 10, .5)
        with patch('minimap_navigation.feather_points', return_value=[]):
            anchor = self.nav.motion_anchor
            self.assertEqual(self.nav.observe_only('right'), (563, 300))
            self.assertEqual(self.nav.atlas.observe.call_args.args[1], anchor)
            self.assertIsNone(self.nav.motion_anchor)

    def test_user_stop_while_held_releases_then_propagates(self):
        self.runner.frame.side_effect = ['start', RuntimeError('用户停止')]
        with self.assertRaisesRegex(RuntimeError, '用户停止'):
            self.walk()
        self.assert_released()

    def test_touch_failure_never_falls_through_to_another_swipe(self):
        self.controller.post_touch_move.return_value.wait.return_value.succeeded = False
        with self.assertRaisesRegex(RuntimeError, '拖动失败'):
            self.walk()
        self.assert_released()

    def test_up_failure_is_not_reported_as_success(self):
        self.runner.motion_interrupted.side_effect = [False, True]
        self.controller.post_touch_up.return_value.wait.return_value.succeeded = False
        with self.assertRaisesRegex(RuntimeError, '抬起失败'):
            self.walk()
        self.assert_released()

    def test_stop_before_down_and_special_controller_fallback(self):
        self.runner.context.tasker.stopping = True
        with self.assertRaisesRegex(RuntimeError, '停止'):
            self.walk()
        self.runner.context.tasker.stopping = False
        self.controller.info['input_methods'] = 1
        self.assertFalse(supports_hold(self.controller))
        self.walk()
        self.runner.action.assert_called_once()
        self.controller.post_touch_down.assert_not_called()

    def test_interrupt_does_not_click_while_held(self):
        self.runner.motion_interrupted.side_effect = [False, False, True]
        self.runner.interact = Mock()
        self.walk()
        self.assert_released()
        self.runner.interact.assert_not_called()

    def test_lost_ring_or_position_jump_releases(self):
        self.reader.side_effect = [((500, 300), []), LocalizationLost('候选不唯一')]
        self.walk()
        self.assert_released()
        self.assertIsNone(self.nav.motion_anchor)

    def test_impossible_delta_is_not_remembered(self):
        self.reader.side_effect = [((500, 300), []), ((503, 300), []), ((540, 320), [])]
        self.walk()
        self.assert_released()
        self.assertIsNone(self.nav.motion_anchor)

    def test_no_touch_for_short_vertical_or_uncalibrated_segment(self):
        self.assertFalse(hold_horizontal(self.nav, self.nav.road, (516, 300), 'right'))
        self.assertFalse(hold_horizontal(self.nav, self.nav.road, (500, 400), 'down'))
        self.nav.last_calibration -= 43
        self.assertFalse(hold_horizontal(self.nav, self.nav.road, (700, 300), 'right'))
        self.controller.post_touch_down.assert_not_called()

    def test_stop_during_touch_down_does_not_send_move(self):
        def stop(*args):
            self.runner.context.tasker.stopping = True
            return Mock()
        self.controller.post_touch_down.side_effect = stop
        with self.assertRaisesRegex(RuntimeError, '用户停止'):
            self.walk()
        self.controller.post_touch_move.assert_not_called()
        self.controller.post_touch_up.assert_called_once_with()

    def test_frozen_image_and_lost_target_both_end_the_gesture(self):
        clock = self.enterContext(patch('minimap_motion.time.monotonic', return_value=self.nav.last_calibration))
        def advance(*args):
            clock.return_value += .1
            return ((500, 300), [])
        self.reader.side_effect = advance
        self.walk()
        self.assert_released()
        self.assertLessEqual(self.reader.call_count, 8)

    def test_continue_valid_long_segment_past_the_old_time_cap(self):
        clock = self.enterContext(patch('minimap_motion.time.monotonic', return_value=self.nav.last_calibration))
        def advance(*args):
            clock.return_value += .1
            return ((496+self.reader.call_count*4, 300), [])
        self.reader.side_effect = advance
        walk_road(self.runner, self.nav.road, (740, 300), 'right', 600)
        self.assert_released()
        self.assertGreaterEqual(self.nav.motion_anchor[0], 728)
        self.assertLess(clock.return_value-self.nav.last_calibration, 6.5)

    def test_long_segment_still_yields_for_identity_check(self):
        clock = self.enterContext(patch('minimap_motion.time.monotonic', return_value=self.nav.last_calibration+41.5))
        def advance(*args):
            clock.return_value += .1
            return ((496+self.reader.call_count*4, 300), [])
        self.reader.side_effect = advance
        walk_road(self.runner, self.nav.road, (740, 300), 'right', 600)
        self.assert_released()
        self.assertLess(self.nav.motion_anchor[0], 660)
        self.assertAlmostEqual(clock.return_value-self.nav.last_calibration, 45, delta=.11)

    def test_only_preset_route_can_use_its_own_short_step_when_grid_is_broken(self):
        self.nav.road = RoadMap.from_segments([[450, 300, 510, 300], [580, 300, 650, 300]])
        with self.assertRaises(RuntimeError):
            self.walk()
        self.runner.action.assert_not_called()
        walk_road(self.runner, None, (600, 300), 'right', 600, node='MonthlySwipe')
        self.runner.action.assert_called_once_with('MonthlySwipe', {'MonthlySwipe': {
            'begin': [200, 450], 'end': [380, 450], 'duration': 600, 'post_delay': 200}})
        self.controller.post_touch_down.assert_not_called()

    def test_lost_moving_feather_stops_without_dead_reckoning(self):
        clock = self.enterContext(patch('minimap_motion.time.monotonic', return_value=self.nav.last_calibration))
        def advance(*args):
            index = self.reader.call_count
            clock.return_value += .1
            return ((500+index*3, 300), [(600, 300)] if index <= 2 else [])
        self.reader.side_effect = advance
        self.walk()
        self.assert_released()
        self.assertEqual(self.reader.call_count, 6)

    def test_near_miss_reacquires_and_never_claims_success_without_interaction(self):
        self.runner.locate = Mock(return_value=('地图', (500, 300), [(501, 300)], flat()))
        self.runner.interact = Mock(return_value=False)
        with self.assertRaisesRegex(RuntimeError, '未发现交互按钮'):
            self.runner.chase(self.runner.catalog[0])
        self.assertEqual(self.runner.locate.call_count, 3)
        self.runner.action.assert_not_called()
        self.controller.post_touch_down.assert_not_called()

    def test_unknown_screen_never_falls_back_to_swipe(self):
        self.runner.reco.return_value = None
        self.walk()
        self.controller.post_touch_down.assert_not_called()
        self.runner.action.assert_not_called()


if __name__ == '__main__':
    unittest.main()
