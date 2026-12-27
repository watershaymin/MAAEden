"""离线验证猫咪日记的地点消歧、刷新循环、真实完成态和停止保护。"""

import json
import re
import sys
import time
import unittest
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from cat_diary import CatDiary, CatDiaryRunner, DiaryState, RoadMap, count_stamps, diary_scrollbar, load_catalog, match_clue, remaining_seconds, verify_change, world_pan_points


class CatDiaryTests(unittest.TestCase):
    def setUp(self):
        self.context = SimpleNamespace(tasker=SimpleNamespace(stopping=False), run_action=Mock())

    def runner(self):
        return CatDiaryRunner(self.context)

    def test_world_pan_avoids_palace_and_ratol_buttons(self):
        # 9 月 12 日古代初始画面：原起点落在宫殿和拉托尔按钮内，十次拖动均未移动。
        labels = [[225, 418, 171, 23], [749, 282, 115, 23]]
        for pan, button in [((420, 430, 1100, 430), (177, 403, 305, 49)),
                            ((900, 270, 900, 600), (669, 269, 276, 48))]:
            begin, end = world_pan_points(pan, labels)
            bx, by, bw, bh = button
            self.assertFalse(bx <= begin[0] <= bx + bw and by <= begin[1] <= by + bh)
            self.assertEqual([end[i] - begin[i] for i in range(2)],
                             [pan[i + 2] - pan[i] for i in range(2)])
            self.assertTrue(80 <= end[0] <= 1100 and 240 <= end[1] <= 600)

    def test_talgana_approach_uses_gadaro_teleport_and_verified_crossing(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e['id'] == 'cat_49')
        self.assertEqual(entry['approach'], 'talgana_via_gadaro')
        with patch.object(runner, 'teleport', wraps=runner.teleport) as teleport, \
             patch.object(runner, 'walk_gadaro_talgana') as walk, \
             patch.object(runner, 'world', side_effect=RuntimeError('source teleport')):
            with self.assertRaisesRegex(RuntimeError, 'source teleport'):
                teleport(entry)
            self.assertEqual(teleport.call_args.args[0]['id'], 'cat_46')
            walk.assert_not_called()

        road = RoadMap.from_segments(runner.maps['山之国加达洛'])
        positions = [(593, 392), (621, 392), (625, 477), (652, 474),
                     (679, 477), (706, 477), (726, 477)]
        runner.locate = Mock(side_effect=[('山之国加达洛', point, [], road) for point in positions]
                             + [('塔尔加纳山道', (545, 178), [], road)])
        runner.crossing_map_name = Mock(side_effect=[None] * 5 + ['塔尔加纳山道'])
        runner.world = Mock(side_effect=[(0, 570), (1, 810), (2, 1010), (3, 1100), (3, 638)])
        nodes = ['Gate', 'Cliff', 'Rock', 'Moss']
        runner.reco = Mock(side_effect=lambda node, frame: SimpleNamespace(
            best_result=SimpleNamespace(box=[frame[1], 0, 1, 1])) if node.endswith(nodes[frame[0]]) else None)
        runner.action = Mock()
        runner.walk_gadaro_talgana({}, entry)
        self.assertEqual(runner.action.call_count, 12)
        self.assertEqual(runner.locate.call_args.args[0], entry)

    def test_talgana_crossing_rejects_unknown_landmark_and_wrong_landing(self):
        for destination in (None, '塔尔加纳山道'):
            with self.subTest(destination=destination):
                runner = self.runner()
                road = RoadMap.from_segments(runner.maps['山之国加达洛'])
                runner.locate = Mock(side_effect=[('山之国加达洛', (596, 392), [], road),
                                                 ('山之国加达洛', (628, 392), [], road),
                                                 ('山之国加达洛', (628, 477), [], road),
                                                 ('山之国加达洛', (729, 477), [], road),
                                                 ('塔尔加纳山道', (725, 603), [], road)])
                runner.crossing_map_name = Mock(return_value=destination)
                runner.world = Mock()
                runner.reco = Mock(return_value=None)
                runner.action = Mock()
                with self.assertRaisesRegex(RuntimeError, '场景标志不符|北侧落点'):
                    runner.walk_gadaro_talgana({}, {})
                self.assertEqual(runner.action.call_count, 4)

    def test_talgana_road_links_north_entry_to_lower_left_feather(self):
        road = RoadMap.from_segments(self.runner().maps['塔尔加纳山道'])
        path = road.path((545, 178), (393, 484.5))
        for x, y in [(598, 178), (598, 239), (525, 239), (525, 299),
                     (471, 299), (471, 360), (398, 360), (398, 421)]:
            self.assertTrue(any(abs(px - x) <= 10 and abs(py - y) <= 10 for px, py in path), (x, y))
        self.assertEqual(road.step((545, 178), (393, 484.5))[0], 'right')

    def snake_head_runner(self, positions, interactions):
        runner = self.runner()
        runner.world = Mock(side_effect=positions)
        runner.reco = Mock(side_effect=lambda node, x: None if x is None else
                           SimpleNamespace(best_result=SimpleNamespace(box=[x, 335, 60, 55])))
        runner.action = Mock()
        runner.wait = Mock()
        runner.interact = Mock(side_effect=interactions)
        return runner

    def test_snake_head_requires_landmark_displacement_and_interaction(self):
        runner = self.snake_head_runner([330, 417], [False, True])
        runner.chase(next(e for e in runner.catalog if e['id'] == 'cat_29'))
        runner.action.assert_called_once()
        self.assertEqual(runner.action.call_args.args[0], 'CatDiarySwipe')
        runner.wait.assert_not_called()

    def test_snake_head_rejects_unknown_scene_origin_and_wrong_movement(self):
        for positions, reason, moves in [([None], '场景标志不符', 0),
                                          ([417], '传送落点', 0),
                                          ([330, 330], '预期场景位移', 1),
                                          ([330, 290], '预期场景位移', 1),
                                          ([330, 510], '预期场景位移', 1)]:
            with self.subTest(positions=positions):
                runner = self.snake_head_runner(positions, [False, False])
                with self.assertRaisesRegex(RuntimeError, reason):
                    runner.chase_snake_head()
                self.assertEqual(runner.action.call_count, moves)

    def test_snake_head_stops_after_verified_segment_without_cat(self):
        runner = self.snake_head_runner([330, 417], [False, False])
        runner.interact = Mock(return_value=False)
        clock = [0]
        with patch('cat_diary.time.monotonic', side_effect=lambda: clock[0]), \
             patch('cat_diary.time.sleep', side_effect=lambda _: clock.__setitem__(0, clock[0] + 10)):
            with self.assertRaisesRegex(RuntimeError, '已验证路段内未找到猫'):
                runner.chase_snake_head()
        self.assertEqual(clock[0], 30)
        runner.action.assert_called_once()
        stopped = self.snake_head_runner([330], [False])
        self.context.tasker.stopping = True
        with self.assertRaisesRegex(RuntimeError, '用户停止'):
            stopped.chase_snake_head()
        stopped.action.assert_not_called()

    def test_snake_head_waits_for_cat_to_return_without_more_movement(self):
        # 初始无按钮；左移后两次交互均未成功（包括按钮移出），22 秒后才回日记。
        runner = self.snake_head_runner([330, 419], [False, False, False, True])
        clock = [0]
        with patch('cat_diary.time.monotonic', side_effect=lambda: clock[0]), \
             patch('cat_diary.time.sleep', side_effect=lambda _: clock.__setitem__(0, clock[0] + 11)):
            runner.chase_snake_head()
        self.assertEqual(clock[0], 22)
        self.assertEqual(runner.interact.call_count, 4)
        runner.action.assert_called_once()
        runner.wait.assert_not_called()

    def test_snake_head_wait_honors_user_stop(self):
        runner = self.snake_head_runner([330, 419], [])
        def no_cat():
            if runner.interact.call_count == 2:
                self.context.tasker.stopping = True
            return False
        runner.interact.side_effect = no_cat
        with patch('cat_diary.time.sleep'), self.assertRaisesRegex(RuntimeError, '用户停止'):
            runner.chase_snake_head()
        runner.action.assert_called_once()
        self.assertEqual(runner.interact.call_count, 2)

    def hot_spring_runner(self, frames):
        runner = self.runner()
        runner.world = Mock(side_effect=frames)
        nodes = ['CatDiaryHotSpringEntrance', 'CatDiaryHotSpringTree', 'CatDiaryHotSpringBath']
        runner.reco = Mock(side_effect=lambda node, frame: (
            SimpleNamespace(best_result=SimpleNamespace(box=[frame[1], 90, 100, 100]))
            if frame is not None and nodes[frame[0]] == node else None))
        runner.action = Mock()
        runner.interact = Mock(return_value=False)
        return runner

    def test_hot_spring_direct_teleport_and_guarded_chase(self):
        runner = self.hot_spring_runner([(0, 868), (1, 147), (1, 486), (1, 860), (2, 147)])
        entry = next(e for e in runner.catalog if e['id'] == 'cat_62')
        self.assertEqual(entry['teleport'], '温泉')
        self.assertEqual(entry['world_names'], ['温泉'])
        runner.interact.side_effect = [False] * 4 + [True]
        runner.chase(entry)
        self.assertEqual(runner.action.call_count, 4)

    def test_hot_spring_unknown_scene_stops_before_moving(self):
        runner = self.hot_spring_runner([None])
        with self.assertRaisesRegex(RuntimeError, '场景标志不符'):
            runner.chase_hot_spring()
        runner.action.assert_not_called()
        runner.interact.assert_not_called()

    def test_hot_spring_stall_and_backtracking_stop(self):
        for frames, reason, steps in [([(1, 147)] * 4, '连续三步', 3),
                                      ([(1, 147), (0, 868)], '顺序异常', 1)]:
            with self.subTest(reason=reason):
                runner = self.hot_spring_runner(frames)
                with self.assertRaisesRegex(RuntimeError, reason):
                    runner.chase_hot_spring()
                self.assertEqual(runner.action.call_count, steps)

    def test_hot_spring_steps_are_bounded(self):
        runner = self.hot_spring_runner([(1, 100 + 20*i) for i in range(9)])
        with self.assertRaisesRegex(RuntimeError, '超过 8 步'):
            runner.chase_hot_spring()
        self.assertEqual(runner.action.call_count, 8)

    def test_hot_spring_user_stop_prevents_movement(self):
        runner = self.hot_spring_runner([(0, 868)])
        runner.context.tasker.stopping = True
        with self.assertRaises(RuntimeError):
            runner.chase_hot_spring()
        runner.action.assert_not_called()

    def test_beast_castle_throne_moves_once_after_verifying_landing(self):
        runner = self.runner()
        entry = next(entry for entry in runner.catalog if entry["id"] == "cat_23")
        runner.world = Mock()
        runner.reco = Mock(return_value=False)
        runner.action = Mock()
        runner.wait = Mock()
        runner.interact = Mock(side_effect=[False, False, True])
        with self.assertRaisesRegex(RuntimeError, "落点不符"):
            runner.chase(entry)
        runner.action.assert_not_called()
        runner.interact.assert_not_called()

        runner.reco.return_value = True
        with patch("cat_diary.time.sleep"):
            runner.chase(entry)
        runner.action.assert_called_once_with("CatDiarySwipe", {"CatDiarySwipe": {
            "begin": [200, 450], "end": [200, 270], "duration": 600, "post_delay": 1200,
        }})
        runner.wait.assert_called_once_with("CatDiaryThroneApproach", seconds=8)
        self.assertEqual(runner.interact.call_count, 3)

    def igoma_runner(self, names, landmarks=(), landing=('蛇首伊格玛', (1044,444))):
        runner = self.runner()
        runner.locate = Mock(side_effect=[('魔兽村落柯尼姆',(604,359),[],None),
                                         ('魔兽村落柯尼姆',(375,359),[],None),
                                         (landing[0],landing[1],[],None)])
        runner.crossing_map_name = Mock(side_effect=names)
        runner.world = Mock(side_effect=landmarks)
        nodes = ('CatDiaryKoniumWestFlag', 'CatDiaryKoniumWestSkull')
        runner.reco = Mock(side_effect=lambda node, frame: SimpleNamespace(
            best_result=SimpleNamespace(box=[frame[1],0,30,30]))
            if frame is not None and nodes[frame[0]] == node else None)
        runner.action = Mock()
        runner.reset_navigation = Mock()
        return runner

    def test_igoma_teleport_uses_konium_then_verified_passage(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e['id'] == 'cat_31')
        runner.teleport = Mock()
        runner.walk_konium_igoma = Mock()
        CatDiaryRunner.teleport(runner, entry)
        source = runner.teleport.call_args.args[0]
        self.assertEqual(source['id'], 'cat_27')
        self.assertEqual(entry['map_names'], ['蛇首伊格玛'])
        runner.walk_konium_igoma.assert_called_once_with(source, entry)

    def test_igoma_passage_checks_landmarks_and_independent_landing(self):
        runner = self.igoma_runner([None,None,None,None,'蛇首伊格玛'],
                                  [(0,220),(0,900),(1,173),(1,615)])
        runner.walk_konium_igoma({}, {})
        self.assertEqual(runner.action.call_count, 5)
        self.assertEqual(runner.reset_navigation.call_count, 2)
        self.assertEqual(runner.locate.call_count, 3)

    def test_igoma_rejects_wrong_source_or_southern_port_road(self):
        for name, position in [('其他地图',(604,359)), ('魔兽村落柯尼姆',(604,445)),
                               ('魔兽村落柯尼姆',(400,359))]:
            runner = self.igoma_runner([])
            runner.locate = Mock(return_value=(name,position,[],None))
            with self.subTest(name=name, position=position), self.assertRaises(RuntimeError):
                runner.walk_konium_igoma({}, {})
            runner.action.assert_not_called()

    def test_igoma_main_street_stall_stops_before_passage(self):
        runner = self.igoma_runner([])
        runner.locate = Mock(return_value=('魔兽村落柯尼姆',(604,359),[],None))
        with self.assertRaisesRegex(RuntimeError, '连续三步'):
            runner.walk_konium_igoma({}, {})
        self.assertEqual(runner.action.call_count, 3)
        runner.crossing_map_name.assert_not_called()

    def test_igoma_off_street_minimap_requires_independent_recovery(self):
        runner = self.igoma_runner(['蛇首伊格玛'])
        runner.locate = Mock(side_effect=[
            ('魔兽村落柯尼姆',(604,359),[],None),
            ('魔兽村落柯尼姆',(579,340),[],None),
            ('魔兽村落柯尼姆',(577,359),[],None),
            ('魔兽村落柯尼姆',(375,359),[],None),
            ('蛇首伊格玛',(1044,444),[],None),
        ])
        runner.walk_konium_igoma({}, {})
        self.assertEqual(runner.reset_navigation.call_count, 3)
        self.assertEqual(runner.action.call_count, 2)
        self.assertEqual(runner.locate.call_args_list[2].args, ({},))

    def test_igoma_recovery_still_rejects_wrong_map_or_off_street(self):
        for name, point in [('魔兽村落柯尼姆',(579,340)), ('其他地图',(577,359))]:
            with self.subTest(name=name):
                runner = self.igoma_runner([])
                runner.locate = Mock(side_effect=[
                    ('魔兽村落柯尼姆',(604,359),[],None),
                    ('魔兽村落柯尼姆',(579,340),[],None), (name,point,[],None),
                ])
                with self.assertRaises(RuntimeError):
                    runner.walk_konium_igoma({}, {})
                self.assertEqual(runner.action.call_count, 1)
                runner.crossing_map_name.assert_not_called()

    def test_igoma_passage_rejects_unknown_reversed_or_stalled_scene(self):
        cases = [(['其他地图'], [], '意外地图', 1),
                 ([None], [None], '场景标志不符', 1),
                 ([None,None], [(1,200),(0,900)], '顺序异常', 2),
                 ([None]*4, [(0,220)]*4, '连续三步', 4)]
        for names, landmarks, reason, actions in cases:
            with self.subTest(reason=reason):
                runner = self.igoma_runner(names, landmarks)
                with self.assertRaisesRegex(RuntimeError, reason):
                    runner.walk_konium_igoma({}, {})
                self.assertEqual(runner.action.call_count, actions)

    def test_igoma_passage_limit_and_landing_guards(self):
        runner = self.igoma_runner([None]*9, [(1,100+20*i) for i in range(9)])
        with self.assertRaisesRegex(RuntimeError, '超过 8 步'):
            runner.walk_konium_igoma({}, {})
        self.assertEqual(runner.action.call_count, 9)
        for landing in [('蛇首伊格玛',(800,360)), ('魔兽村落柯尼姆',(1044,444))]:
            runner = self.igoma_runner(['蛇首伊格玛'], landing=landing)
            with self.subTest(landing=landing), self.assertRaisesRegex(RuntimeError, '未确认蛇首'):
                runner.walk_konium_igoma({}, {})
            self.assertEqual(runner.action.call_count, 1)

    def test_igoma_user_stop_prevents_movement(self):
        runner = self.igoma_runner([])
        runner.context.tasker.stopping = True
        with self.assertRaisesRegex(RuntimeError, '用户停止'):
            runner.walk_konium_igoma({}, {})
        runner.action.assert_not_called()

    def test_igoma_middle_level_uses_east_junction_not_crossing_tunnel(self):
        road = RoadMap.from_segments(self.runner().maps['蛇首伊格玛'])
        self.assertEqual(road.step((1044,444), (600,361))[0], 'left')
        self.assertEqual(road.step((818,444), (600,361))[0], 'up')
        self.assertEqual(road.step((713,444), (600,361))[0], 'right')
        self.assertEqual(road.step((819,359), (600,361))[0], 'left')
        # 中央洞道从 y=444 直达 y=275，与中层的图像交叉点并不连通。
        with self.assertRaises(RuntimeError):
            road.path((716,274), (600,361))

    def test_verified_vertical_swipe_preserves_horizontal_and_other_maps(self):
        for cat_id, direction, duration in [('cat_31','up',150), ('cat_31','down',150),
                                           ('cat_31','left',600), ('cat_27','up',600)]:
            with self.subTest(cat_id=cat_id, direction=direction):
                runner = self.runner()
                entry = next(e for e in runner.catalog if e['id'] == cat_id)
                road = SimpleNamespace(path=Mock(return_value=[(818,444),(818,360)]),
                                       step=Mock(return_value=(direction,600)))
                runner.interact = Mock(side_effect=[False,True])
                runner.locate = Mock(return_value=(entry['location'],(818,444),[(600,360)],road))
                runner.action = Mock()
                runner.chase(entry)
                self.assertEqual(runner.action.call_args.args[1]['CatDiarySwipe']['duration'], duration)

    def test_crossing_title_keeps_antialiased_text(self):
        runner = self.runner()
        runner.world = Mock()
        runner.frame = Mock(return_value=object())
        runner.reco = Mock(return_value=True)
        runner.text = Mock(side_effect=lambda node, *args, **kwargs:
                           '蛇首 伊格玛' if node == 'NavigationMapName' else '')
        runner.action = Mock()
        self.assertEqual(runner.crossing_map_name(), '蛇首伊格玛')
        self.assertEqual(runner.action.call_count, 2)

    def test_crossing_title_waits_for_exact_name_and_preserves_unknown_map(self):
        names = ('魔兽村落柯尼姆', '蛇首伊格玛')
        for recognized, expected in [(['无首伊格玛','无首伊格玛','蛇首伊格玛'], '蛇首伊格玛'),
                                      (['其他地图']*20, None)]:
            runner = self.runner()
            runner.world = Mock()
            runner.frame = Mock(return_value=object())
            runner.reco = Mock(return_value=True)
            runner.action = Mock()
            with patch('minimap_navigation.read_map_name', side_effect=recognized), \
                 patch('cat_diary.time.monotonic', side_effect=range(20)), patch('cat_diary.time.sleep'):
                if expected:
                    self.assertEqual(runner.crossing_map_name(names), expected)
                    self.assertEqual(runner.action.call_count, 2)
                else:
                    with self.assertRaisesRegex(RuntimeError, '标题无法确认'):
                        runner.crossing_map_name(names)
                    runner.action.assert_called_once_with('NavigationToggleLocalMap')

    def kunlun_runner(self, locations):
        runner = self.runner()
        runner.locate = Mock(side_effect=locations)
        runner.action = Mock()
        runner.wait = Mock(return_value=object())
        runner.reco = Mock(return_value=object())
        runner.click = Mock()
        runner.wait_area_transition = Mock()
        return runner

    def test_kunlun_slide_checks_exit_and_landing(self):
        runner = self.kunlun_runner([('妖魔殿', (653,394), [], None),
                                    ('妖魔殿', (678,394), [], None),
                                    ('妖魔殿', (704,394), [], None),
                                    ('昆仑山脉', (598,598), [], None)])
        runner.slide_to_kunlun({}, {})
        self.assertEqual(runner.action.call_count, 2)
        runner.click.assert_called_once()
        runner.wait_area_transition.assert_called_once()

    def test_kunlun_slide_rejects_wrong_start_or_route(self):
        for name, position in [('妖魔殿', (704,394)), ('其他地图', (653,394)), ('妖魔殿', (653,410))]:
            with self.subTest(name=name, position=position):
                runner = self.kunlun_runner([(name,position,[],None)])
                with self.assertRaises(RuntimeError):
                    runner.slide_to_kunlun({}, {})
                runner.action.assert_not_called()
                runner.click.assert_not_called()

    def test_kunlun_slide_stops_when_stalled(self):
        runner = self.kunlun_runner([('妖魔殿',(653,394),[],None)] * 4)
        with self.assertRaisesRegex(RuntimeError, '连续三步'):
            runner.slide_to_kunlun({}, {})
        self.assertEqual(runner.action.call_count, 3)
        runner.click.assert_not_called()

    def test_kunlun_slide_requires_destination_and_correct_landing(self):
        for name, position in [('妖魔殿',(704,394)), ('昆仑山脉',(600,326))]:
            with self.subTest(name=name, position=position):
                runner = self.kunlun_runner([('妖魔殿',(653,394),[],None),
                                            ('妖魔殿',(704,394),[],None),(name,position,[],None)])
                with self.assertRaisesRegex(RuntimeError, '未确认冰坡到达'):
                    runner.slide_to_kunlun({}, {})

    def test_kunlun_small_quest_icon_is_excluded_from_player_ring(self):
        from cat_diary import player_ring
        samples = np.load(Path(__file__).parent / 'fixtures/cat_diary_kunlun.npz')
        frame = np.zeros((720,1280,3), dtype=np.uint8)
        frame[582:610,584:642] = samples['player']
        frame[442:478,522:556] = samples['quest']
        self.assertIsNone(player_ring(frame))
        position = player_ring(frame, excluded=[[525,444,27,32]])
        self.assertIsNotNone(position)
        self.assertLess(np.linalg.norm(np.array(position) - [613,598]), 3)

    def test_world_pan_stops_when_labels_cover_all_starts(self):
        with self.assertRaisesRegex(RuntimeError, "拖动起点"):
            world_pan_points((420, 430, 1100, 430), [[0, 0, 1280, 720]])

    def test_castle_stairs_require_correct_floor_and_landing(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e["id"] == "cat_22")
        runner.locate = Mock(side_effect=[("米格兰斯城1楼", (640, 410), [], None),
                                         ("米格兰斯城2楼", (640, 410), [], None)])
        runner.wait = Mock(return_value=object())
        runner.reco = Mock(return_value=object())
        runner.click = Mock()
        runner.wait_area_transition = Mock()
        runner.climb_miglance_castle(entry)
        runner.click.assert_called_once()
        runner.wait_area_transition.assert_called_once()
        self.assertEqual(runner.locate.call_args_list[0].args[0]["map_names"], ["米格兰斯城1楼"])
        self.assertEqual(runner.locate.call_args_list[1].args[0]["map_names"], ["米格兰斯城2楼"])

    def test_castle_second_floor_routes_around_central_stairs_icon(self):
        runner = self.runner()
        road = RoadMap.from_segments(runner.maps["米格兰斯城2楼"])
        self.assertEqual(road.step((638, 409), (794, 310))[0], "right")
        self.assertEqual(road.step((690, 409), (794, 310))[0], "up")
        self.assertEqual(road.step((692, 311), (794, 310))[0], "right")

    def test_isiya_uses_visible_junction_instead_of_background_roads(self):
        runner = self.runner()
        road = RoadMap.from_segments(runner.maps['空中城郭伊斯亚'])
        # 实机误识别曾在 x=718、694、655、634 向下撞墙；真实连接路在 x=589。
        for x in [748, 718, 694, 655, 634]:
            self.assertEqual(road.step((x, 281), (490, 361))[0], 'left')
        self.assertEqual(road.step((594, 281), (490, 361))[0], 'down')
        self.assertEqual(road.step((589, 360), (490, 361))[0], 'left')

    def test_era_choice_uses_ready_pointer_frame_without_reclicking_current_era(self):
        runner = self.runner()
        ready_frame = object()
        runner.world = Mock()
        runner.action = Mock()
        runner.frame = Mock(side_effect=AssertionError("不能用尚未就绪的帧判断时代"))
        runner.wait = Mock(side_effect=lambda node: ready_frame if node == "CatDiaryEraPointerReady" else object())
        def reco(node, frame, override=None):
            self.assertEqual(node, "CatDiaryEraSelected")
            self.assertIs(frame, ready_frame)
            return object()
        runner.reco = reco
        runner.select_region = Mock(side_effect=RuntimeError("开始选择大陆"))
        with self.assertRaisesRegex(RuntimeError, "开始选择大陆"):
            runner.teleport(next(e for e in runner.catalog if e["id"] == "cat_19"))
        self.assertEqual([call.args[0] for call in runner.action.call_args_list], ["NavigationOpenWorldMap"])

    def test_missing_era_pointer_stops_before_any_era_click(self):
        runner = self.runner()
        runner.world = Mock()
        runner.action = Mock()
        runner.reco = Mock()
        def wait(node):
            if node == "CatDiaryEraPointerReady":
                raise RuntimeError("时代指针未就绪")
            return object()
        runner.wait = wait
        with self.assertRaisesRegex(RuntimeError, "时代指针未就绪"):
            runner.teleport(next(e for e in runner.catalog if e["id"] == "cat_19"))
        runner.reco.assert_not_called()
        self.assertEqual([call.args[0] for call in runner.action.call_args_list], ["NavigationOpenWorldMap"])

    def test_castle_stairs_reject_wrong_start_before_click(self):
        for name, point in [("米格兰斯城2楼", (640, 410)), ("米格兰斯城1楼", (590, 310))]:
            with self.subTest(name=name, point=point):
                runner = self.runner()
                runner.locate = Mock(return_value=(name, point, [], None))
                runner.click = Mock()
                with self.assertRaisesRegex(RuntimeError, "楼梯起点不符"):
                    runner.climb_miglance_castle({})
                runner.click.assert_not_called()

    def test_castle_stairs_do_not_accept_unchanged_floor_or_wrong_landing(self):
        for name, point in [("米格兰斯城1楼", (640, 410)), ("米格兰斯城2楼", (800, 310))]:
            with self.subTest(name=name, point=point):
                runner = self.runner()
                runner.locate = Mock(side_effect=[("米格兰斯城1楼", (640, 410), [], None),
                                                 (name, point, [], None)])
                runner.wait = Mock(return_value=object())
                runner.reco = Mock(return_value=object())
                runner.click = Mock()
                runner.wait_area_transition = Mock()
                with self.assertRaisesRegex(RuntimeError, "未确认到达"):
                    runner.climb_miglance_castle({})

    def test_xeno_crossing_checks_both_doors_and_upper_landing(self):
        runner = self.runner()
        road = SimpleNamespace(step=Mock(return_value=("right", 600)))
        runner.locate = Mock(side_effect=[
            ("异元晶控制所入口", (535, 412), [], road),
            ("异元晶控制所入口", (740, 309), [], road),
            ("异元晶控制所研究中心", (564, 462), [], road),
            ("异元晶控制所研究中心", (760, 258), [], road),
            ("异元晶控制所研究中心", (498, 462), [], road),
        ])
        runner.wait = Mock(return_value=object())
        runner.reco = Mock(return_value=object())
        runner.click = Mock()
        runner.world = Mock()
        runner.action = Mock()
        runner.wait_area_transition = Mock()
        runner.walk_xeno_research(next(e for e in runner.catalog if e["id"] == "cat_42"))
        self.assertEqual(runner.click.call_count, 2)
        self.assertEqual(runner.action.call_count, 2)
        self.assertEqual(runner.locate.call_args_list[2].args[0]["road_map"], "异元晶控制所研究中心下层")

    def test_xeno_crossing_rejects_wrong_start_and_stop(self):
        for stopping, name, position in [(False, "异元晶控制所研究中心", (535, 412)),
                                         (False, "异元晶控制所入口", (740, 309)),
                                         (True, "异元晶控制所入口", (535, 412))]:
            with self.subTest(stopping=stopping, name=name, position=position):
                runner = self.runner()
                self.context.tasker.stopping = stopping
                runner.locate = Mock(return_value=(name, position, [], None))
                runner.action = Mock()
                runner.click = Mock()
                with self.assertRaises(RuntimeError):
                    runner.walk_xeno_research({})
                runner.action.assert_not_called()
                runner.click.assert_not_called()

    def test_xeno_near_exit_requires_button_and_only_micro_adjusts_same_road(self):
        runner = self.runner()
        road = SimpleNamespace(step=lambda p, t: None if abs(p[0]-t[0]) <= 10 else ('right', 600))
        runner.locate = Mock(side_effect=[
            ('异元晶控制所入口', (535, 412), [], road),
            ('异元晶控制所入口', (734, 309), [], road),
            ('异元晶控制所入口', (741, 309), [], road),
            ('异元晶控制所研究中心', (564, 462), [], road),
            ('异元晶控制所研究中心', (760, 258), [], road),
            ('异元晶控制所研究中心', (498, 462), [], road),
        ])
        runner.world = Mock(side_effect=['outside', 'inside', 'inside'])
        runner.reco = Mock(side_effect=lambda node, frame: None if frame == 'outside' else object())
        runner.wait = Mock(return_value='door')
        runner.action, runner.click, runner.wait_area_transition = Mock(), Mock(), Mock()
        runner.walk_xeno_research({})
        self.assertEqual(runner.click.call_count, 2)
        actions = runner.action.call_args_list
        self.assertEqual([c.args[1]['CatDiarySwipe']['duration'] for c in actions], [600, 150, 600])

    def test_xeno_same_title_does_not_prove_floor_transition(self):
        runner = self.runner()
        road = SimpleNamespace(step=Mock(return_value=("right", 600)))
        runner.locate = Mock(side_effect=[
            ("异元晶控制所入口", (535, 412), [], road),
            ("异元晶控制所入口", (740, 309), [], road),
            ("异元晶控制所研究中心", (564, 462), [], road),
            ("异元晶控制所研究中心", (760, 258), [], road),
            ("异元晶控制所研究中心", (760, 258), [], road),
        ])
        runner.wait = Mock(return_value=object())
        runner.reco = Mock(return_value=object())
        runner.click = Mock()
        runner.world = Mock()
        runner.action = Mock()
        runner.wait_area_transition = Mock()
        with self.assertRaisesRegex(RuntimeError, "未确认进入研究中心深处"):
            runner.walk_xeno_research({})

    def test_xeno_crossing_stops_after_three_stalled_moves(self):
        runner = self.runner()
        runner.locate = Mock(return_value=("异元晶控制所入口", (535, 412), [],
                                          SimpleNamespace(step=Mock(return_value=("right", 600)))))
        runner.action = Mock()
        runner.click = Mock()
        with self.assertRaisesRegex(RuntimeError, "连续三步"):
            runner.walk_xeno_research({})
        self.assertEqual(runner.action.call_count, 3)
        runner.click.assert_not_called()

    def test_xeno_transition_waits_until_old_world_disappears(self):
        runner = self.runner()
        runner.frame = Mock(return_value=object())
        runner.reco = Mock(side_effect=[object(), object(), None])
        runner.world = Mock()
        with patch("cat_diary.time.sleep"):
            runner.wait_area_transition()
        self.assertEqual(runner.reco.call_count, 3)
        runner.world.assert_called_once()

    def test_xeno_transition_times_out_without_opening_another_map(self):
        runner = self.runner()
        clock = [0]
        def expired_frame():
            clock[0] = 11
            return object()
        runner.frame = Mock(side_effect=expired_frame)
        runner.reco = Mock(return_value=object())
        runner.world = Mock()
        with patch("cat_diary.time.monotonic", side_effect=lambda: clock[0]), patch("cat_diary.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "未开始切换"):
                runner.wait_area_transition()
        runner.world.assert_not_called()

    def test_catalog_and_three_supplied_clues(self):
        catalog = load_catalog()
        self.assertEqual(len(catalog), 76)
        for text, location in [
            ("宁静又美丽的海岸……真是适合被称作世界边缘的地方喵！", "最终之岛"),
            ("这里对我们猫咪来说\n感觉是个舒服自在的神社呢喵……！", "猫神神社"),
            ("这里有一片美丽的金黄色麦田喵！在这里玩躲猫猫的话一定很好玩喵。", "劳拉巨蛋城"),
        ]:
            self.assertEqual(match_clue(text, catalog)["location"], location)
        # 对照表里每个短语均须能唯一映射到一个目的地。
        for entry in catalog:
            for clue in entry["clues"]:
                with self.subTest(id=entry["id"], clue=clue):
                    self.assertEqual(match_clue(clue, catalog)["location"], entry["location"])

    def test_september_13_ikaruga_food_clue_uses_verified_name(self):
        entry = match_clue("这个村子里面有好多好吃的食物……！看来这里的作物经常丰收呢喵！", load_catalog())
        self.assertEqual(entry["id"], "cat_63")
        self.assertEqual(entry["location"], "斑鸠之乡")
        self.assertEqual(entry["world_names"], ["斑鸠之乡"])

    def test_unknown_and_ambiguous_clues_are_not_teleports(self):
        catalog = load_catalog()
        for text in ("", "喵", "不可思议的领域", "新增的地点", "宁静又美丽的海岸这里有一片美丽的金黄色麦田"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                match_clue(text, catalog)

    def test_september_9_live_clues(self):
        catalog = load_catalog()
        for text, location in [
            ("这个村落也太冷了吧喵！我要快点去雪屋里避难喵！", "隐居村落 伊杜依斯"),
            ("凉爽的山风 配上风车的声音真是个舒服的国度喵～", "山之国 加达洛"),
            ("真是风光明媚的国家喵！猫咪赛跑也很有意思呢喵！", "辰之国 那古萨无"),
        ]:
            with self.subTest(location=location):
                self.assertEqual(match_clue(text, catalog)["location"], location)

    def test_refresh_replaces_old_queue_and_runs_until_all_three_finish(self):
        runner = self.runner()
        a, b, c, refreshed = [entry["id"] for entry in runner.catalog[:4]]
        states = [DiaryState((a, b, c), 0), DiaryState((refreshed, b, c), 1),
                  DiaryState((None, b, c), 2), DiaryState((None, None, c), 3),
                  DiaryState((None, None, None), 4)]
        runner.read_diary = Mock(side_effect=states)
        runner.close_diary = Mock()
        runner.teleport = Mock()
        runner.chase = Mock()
        runner.run()
        self.assertEqual([call.args[0]["id"] for call in runner.chase.call_args_list], [a, refreshed, b, c])

    def test_september_10_live_clues(self):
        catalog = load_catalog()
        for text, location in [
            ("这里是最先进的都市吧喵！不知道这个时代会贩卖着什么样的物品呢喵！", "埃尔吉昂·伽玛区"),
            ("飞扬的沙尘让我好想闭上眼睛喵……但我的目光却离不开那些转个不停的风车喵！", "扎博"),
            ("喵！？那个长得像眼球的东西是什喵啊喵？真是座不可思议的岛喵……", "破晓之岛"),
            ("真是一座充满着混浊气息的城镇喵……那些红红蓝蓝的雾状朦胧是什么啊喵？", "影之镇 纳兹里克"),
        ]:
            with self.subTest(location=location):
                self.assertEqual(match_clue(text, catalog)["location"], location)

    def test_live_candlestick_clue_and_generic_fire_text(self):
        catalog = load_catalog()
        text = "伫立在路旁的……是烛台吗喵?那些火焰的燃烧方式好诡异喵…"
        self.assertEqual(match_clue(text, catalog)["id"], "cat_09")
        with self.assertRaisesRegex(ValueError, "无法匹配"):
            match_clue("火焰的燃烧方式", catalog)

    def test_live_autumn_leaves_clue_keeps_unique_destination_guard(self):
        catalog = load_catalog()
        text = "这里有好多像是在燃烧的红叶喵！捡捡落叶感觉也很有趣呢喵！"
        self.assertEqual(match_clue(text, catalog)["id"], "cat_64")
        for incomplete in ("红叶", "像是在燃烧", "捡捡落叶感觉也很有趣呢喵！"):
            with self.subTest(incomplete=incomplete), self.assertRaisesRegex(ValueError, "无法匹配"):
                match_clue(incomplete, catalog)
        with self.assertRaisesRegex(ValueError, "不唯一"):
            match_clue(text + "这个村落也太冷了", catalog)

    def test_same_location_with_new_stamp_is_processed_again(self):
        runner = self.runner()
        target = runner.catalog[0]["id"]
        runner.read_diary = Mock(side_effect=[DiaryState((target, None, None), 0),
                                             DiaryState((target, None, None), 1),
                                             DiaryState((None, None, None), 2)])
        runner.close_diary = Mock()
        runner.teleport = Mock()
        runner.chase = Mock()
        runner.run()
        self.assertEqual(runner.read_diary.call_count, 3)
        self.assertEqual(runner.chase.call_count, 2)

    def test_already_complete_never_leaves_diary(self):
        runner = self.runner()
        runner.read_diary = Mock(return_value=DiaryState((None, None, None), 6))
        runner.teleport = Mock()
        runner.run()
        runner.teleport.assert_not_called()

    def test_unchanged_state_and_reset_fail(self):
        state = DiaryState(("cat_01", None, None), 3)
        for after in (state, DiaryState(("cat_02", None, None), 0),
                      DiaryState(("cat_01", "cat_02", None), 4)):
            with self.assertRaises(RuntimeError):
                verify_change(state, after)

    def test_daily_timer_does_not_accept_weekly_reward_timer(self):
        self.assertEqual(remaining_seconds("剩余 23小时"), 23 * 3600)
        self.assertEqual(remaining_seconds("剩余1小时5分钟"), 3900)
        self.assertEqual(remaining_seconds("剩余59秒"), 59)
        for content in ("", "剩余", "剩余6天", "剩余xx小时"):
            with self.assertRaises(ValueError):
                remaining_seconds(content)
        pipeline = json.loads((Path(__file__).resolve().parents[1] / "assets/resource/pipeline/cat_diary.json").read_text(encoding="utf-8"))
        self.assertLess(pipeline["CatDiaryRemaining"]["roi"][1], 145)

    def test_round_expiry_stops_before_another_input(self):
        runner = self.runner()
        runner.round_deadline = time.monotonic() - 1
        with self.assertRaisesRegex(RuntimeError, "刷新时间"):
            runner.action("CatDiarySwipe")
        self.context.run_action.assert_not_called()

    def test_unreadable_slot_is_not_a_finished_cat(self):
        runner = self.runner()
        runner.open_diary = Mock()
        runner.frame = Mock(return_value=np.zeros((720, 1280, 3), dtype=np.uint8))
        runner.diary_ready = Mock(return_value=True)
        runner.reco = Mock(side_effect=lambda node, *args: True if node == "CatDiaryCloseButton" else None)
        runner.text = Mock(return_value="")
        runner.check = Mock()
        with patch("cat_diary.time.monotonic", side_effect=[0, 0, 30]), patch("cat_diary.time.sleep"), \
                patch("cat_diary.diary_scrollbar", return_value=(134, 453, 3)):
            with self.assertRaisesRegex(RuntimeError, "没有文字"):
                runner.read_diary_page("top")

    def test_four_row_diary_keeps_hidden_pending_cat(self):
        runner = self.runner()
        runner.open_diary = Mock()
        top = ((None, None, None), 5, 4)
        bottom = ((None, None, 'cat_19'), 5, 4)
        runner.read_diary_page = Mock(side_effect=[(top, 7200), (bottom, 7199), (top, 7198)])
        self.assertEqual(runner.read_diary(), DiaryState((None, None, None, 'cat_19'), 5))
        self.assertEqual([c.args[0] for c in runner.read_diary_page.call_args_list], ['top', 'bottom', 'top'])

    def test_four_row_diary_rejects_overlap_stamp_or_top_change(self):
        top = (('cat_01', 'cat_02', 'cat_03'), 3, 4)
        valid = (('cat_02', 'cat_03', 'cat_04'), 3, 4)
        for bottom, restored in [((('cat_03', 'cat_02', 'cat_04'), 3, 4), top),
                                 ((valid[0], 4, 4), top), ((valid[0], 3, 3), top),
                                 (valid, (('cat_05', 'cat_02', 'cat_03'), 3, 4))]:
            with self.subTest(bottom=bottom, restored=restored):
                runner = self.runner()
                runner.open_diary = Mock()
                runner.read_diary_page = Mock(side_effect=[(top, 7200), (bottom, 7200), (restored, 7200)])
                with self.assertRaisesRegex(RuntimeError, '不一致|变化'):
                    runner.read_diary()

    def test_diary_scrollbar_layout_and_unknown_size(self):
        for top, bottom, expected in [(134, 453, 3), (134, 373, 4), (213, 453, 4), (150, 350, None)]:
            frame = np.zeros((720, 1280, 3), np.uint8)
            frame[top:bottom, 962:966] = [53, 80, 103]
            if expected:
                self.assertEqual(diary_scrollbar(frame), (top, bottom, expected))
            else:
                with self.assertRaisesRegex(ValueError, '未验证'):
                    diary_scrollbar(frame)
        with self.assertRaisesRegex(ValueError, '不能确认'):
            diary_scrollbar(np.zeros((720, 1280, 3), np.uint8))

    def test_diary_count_change_is_not_accepted_as_progress(self):
        with self.assertRaisesRegex(RuntimeError, '条目数量变化'):
            verify_change(DiaryState((None, 'cat_01', 'cat_02'), 3),
                          DiaryState((None, 'cat_03', 'cat_02', 'cat_04'), 4))

    def test_hidden_fourth_cat_is_chased_before_completion(self):
        runner = self.runner()
        runner.read_diary = Mock(side_effect=[DiaryState((None, None, None, 'cat_19'), 5),
                                             DiaryState((None, None, None, None), 6)])
        runner.close_diary = Mock()
        runner.teleport = Mock()
        runner.chase = Mock()
        runner.run()
        self.assertEqual(runner.chase.call_args.args[0]['id'], 'cat_19')

    def test_diary_scroll_stops_after_three_unchanged_inputs(self):
        runner = self.runner()
        runner.frame = Mock(return_value=np.zeros((720, 1280, 3), np.uint8))
        runner.diary_ready = Mock(return_value=True)
        runner.reco = Mock(side_effect=lambda node, *args: node == 'CatDiaryCloseButton')
        runner.action = Mock()
        runner.text = Mock()
        with patch('cat_diary.diary_scrollbar', return_value=(213, 453, 4)):
            with self.assertRaisesRegex(RuntimeError, '三次滚动'):
                runner.read_diary_page('top')
        self.assertEqual(runner.action.call_count, 3)
        runner.text.assert_not_called()

    def test_diary_read_user_stop_prevents_scroll(self):
        runner = self.runner()
        runner.context.tasker.stopping = True
        runner.frame = Mock()
        runner.action = Mock()
        with self.assertRaisesRegex(RuntimeError, '用户停止'):
            runner.read_diary_page('top')
        runner.frame.assert_not_called()
        runner.action.assert_not_called()

    def test_late_reward_is_dismissed_before_closing_diary(self):
        runner = self.runner()
        runner.frame = Mock(side_effect=range(5))
        runner.diary_ready = Mock(side_effect=[True, True, True, True, False])
        runner.reco = Mock(side_effect=lambda node, frame: (node == "CatDiaryRewardToast" and frame == 1)
                           or (node == "CatDiaryCloseButton" and frame == 3))
        runner.action = Mock()
        runner.world = Mock()
        with patch("cat_diary.time.sleep"):
            runner.close_diary()
        self.assertEqual([call.args[0] for call in runner.action.call_args_list],
                         ["CatDiaryDismissToast", "CatDiaryClose"])
        runner.world.assert_called_once()

    def test_split_confirmation_requires_exact_destination(self):
        runner = self.runner()
        runner.frame = Mock(return_value=None)
        runner.text = Mock(return_value="即将移动到古代树之村 帕德列。")
        yes = object()
        runner.reco = Mock(side_effect=lambda node, *args: yes if node == "CatDiaryConfirmYes" else True)
        self.assertIs(runner.wait_confirm("帕德列", "^帕德列$", ["古代树之村 帕德列"]), yes)
        runner.text.return_value = "即将移动到猫神神社。"
        with patch("cat_diary.time.monotonic", side_effect=[0, 0, 11]):
            with self.assertRaisesRegex(RuntimeError, "确认文字不符"):
                runner.wait_confirm("帕德列", "^帕德列$", ["古代树之村 帕德列"])

    def test_late_announcement_reopens_diary_once(self):
        for final_frame in ("diary", "announcement"):
            with self.subTest(final_frame=final_frame):
                runner = self.runner()
                runner.frame = Mock(side_effect=["world", "announcement", final_frame])
                runner.world = Mock()
                runner.action = Mock()
                runner.diary_ready = Mock(side_effect=lambda frame: frame == "diary")
                runner.reco = Mock(side_effect=lambda node, frame:
                                   node == "StartUpCloseAnnouncement" and frame == "announcement")
                if final_frame == "diary":
                    runner.open_diary()
                else:
                    with self.assertRaisesRegex(RuntimeError, "CatDiaryTitle"):
                        runner.open_diary()
                self.assertEqual(runner.world.call_count, 2)
                self.assertEqual([call.args[0] for call in runner.action.call_args_list],
                                 ["CatDiaryOpen", "CatDiaryOpen"])

    def test_izana_confirmation_accepts_observed_country_prefix_ocr(self):
        entry = next(entry for entry in load_catalog() if entry["id"] == "cat_57")
        runner = self.runner()
        runner.frame = Mock(return_value=None)
        runner.text = Mock(return_value="即将移动到已之国 伊刹那。")
        yes = object()
        runner.reco = Mock(side_effect=lambda node, *args: yes if node == "CatDiaryConfirmYes" else True)
        self.assertIs(runner.wait_confirm(entry["teleport"], "^伊刹那$", entry["world_names"]), yes)

        runner.text.return_value = "即将移动到已之国 那古萨无。"
        with patch("cat_diary.time.monotonic", side_effect=[0, 0, 11]):
            with self.assertRaisesRegex(RuntimeError, "确认文字不符"):
                runner.wait_confirm(entry["teleport"], "^伊刹那$", entry["world_names"])

    def test_confirmation_ignores_tiny_punctuation_but_preserves_real_digits(self):
        runner = self.runner()
        label = SimpleNamespace(text="即将移动到曙光都市埃尔吉昂", box=[471, 288, 314, 29], score=0.999)
        punctuation = SimpleNamespace(text="2", box=[782, 303, 9, 9], score=0.856)
        runner.reco = Mock(return_value=SimpleNamespace(all_results=[label, punctuation]))
        self.assertEqual(runner.text("CatDiaryConfirmText", None, single_line=True), label.text)
        punctuation.box = [782, 288, 20, 29]
        full_line = SimpleNamespace(text=label.text + "2", box=[471, 288, 331, 29], score=.99)
        runner.reco = Mock(side_effect=[SimpleNamespace(all_results=[label, punctuation]),
                                       SimpleNamespace(all_results=[full_line])])
        self.assertEqual(runner.text("CatDiaryConfirmText", None, single_line=True), label.text + "2")

    def test_overlapping_confirmation_rereads_complete_line_pixels(self):
        runner = self.runner()
        rows = [SimpleNamespace(text="即将移动到辰之国", box=[472, 290, 195, 25], score=.999),
                SimpleNamespace(text="1", box=[659, 294, 31, 18], score=.905),
                SimpleNamespace(text="那古萨无。", box=[681, 288, 114, 30], score=.999)]
        full_line = SimpleNamespace(text="即将移动到辰之国那古萨无。", score=.999)
        runner.reco = Mock(side_effect=[SimpleNamespace(all_results=rows),
                                       SimpleNamespace(all_results=[full_line])])
        frame = object()
        self.assertEqual(runner.text("CatDiaryConfirmText", frame, single_line=True), full_line.text)
        self.assertEqual(runner.reco.call_args.args,
                         ("CatDiaryConfirmText", frame,
                          {"CatDiaryConfirmText": {"roi": [472, 288, 323, 30], "only_rec": True}}))

    def test_overlapping_confirmation_requires_unique_confident_reread(self):
        rows = [SimpleNamespace(text="即将移动到时之塔", box=[450, 290, 200, 28], score=.99),
                SimpleNamespace(text="1楼", box=[640, 290, 50, 28], score=.99)]
        for candidates in [[], [SimpleNamespace(text="即将移动到时之塔1楼", score=.79)],
                           [SimpleNamespace(text="时之塔1楼", score=.99),
                            SimpleNamespace(text="时之塔2楼", score=.99)]]:
            with self.subTest(candidates=candidates):
                runner = self.runner()
                runner.reco = Mock(side_effect=[SimpleNamespace(all_results=rows),
                                               SimpleNamespace(all_results=candidates) if candidates else None])
                self.assertEqual(runner.text("CatDiaryConfirmText", None, single_line=True), "")

    def test_confirmation_reread_keeps_digits_and_unexpected_destination(self):
        rows = [SimpleNamespace(text="即将移动到辰之国", box=[472, 290, 195, 25], score=.999),
                SimpleNamespace(text="1那古萨无", box=[659, 288, 136, 30], score=.99)]
        for text in ["即将移动到时之塔1楼。", "即将移动到辰之国1那古萨无。", "即将移动到猫神神社。"]:
            with self.subTest(text=text):
                runner = self.runner()
                runner.reco = Mock(side_effect=[SimpleNamespace(all_results=rows),
                                               SimpleNamespace(all_results=[SimpleNamespace(text=text, score=.99)])])
                self.assertEqual(runner.text("CatDiaryConfirmText", None, single_line=True), text)

    def test_oversized_destination_box_is_clicked_at_its_center(self):
        runner = self.runner()
        self.context.run_action.return_value = SimpleNamespace(success=True)
        result = SimpleNamespace(box=SimpleNamespace(x=185, y=582, w=140, h=86))
        runner.click(result)
        self.context.run_action.assert_called_once_with("CatDiaryClick", box=(255, 625, 1, 1))

    def test_map_title_keeps_prefix_first_despite_ocr_height_offset(self):
        runner = self.runner()
        rows = [SimpleNamespace(text="影之镇", box=[20, 17, 128, 42], score=0.997),
                SimpleNamespace(text="纳茲里克", box=[169, 14, 177, 47], score=0.883)]
        runner.reco = Mock(return_value=SimpleNamespace(all_results=rows))
        self.assertEqual(runner.text("CatDiaryMapName", None, single_line=True), "影之镇纳茲里克")

    def test_overlapping_title_boxes_reread_only_unshared_pixels(self):
        runner = self.runner()
        rows = [SimpleNamespace(text="影之镇", box=[20, 18, 131, 41], score=.996),
                SimpleNamespace(text="真纳兹里克", box=[124, 17, 221, 43], score=.980)]
        replacement = SimpleNamespace(text="纳兹里克", box=[151, 17, 194, 43], score=.958)
        runner.reco = Mock(side_effect=[SimpleNamespace(all_results=rows),
                                       SimpleNamespace(all_results=[replacement])])
        frame = object()
        self.assertEqual(runner.text("NavigationMapName", frame, single_line=True), "影之镇纳兹里克")
        self.assertEqual(runner.reco.call_args.args,
                         ("NavigationMapName", frame,
                          {"NavigationMapName": {"roi": [151, 17, 194, 43], "only_rec": True}}))

    def test_overlapping_title_reread_failure_never_drops_text_to_match(self):
        rows = [SimpleNamespace(text="影之镇", box=[20, 18, 131, 41], score=.996),
                SimpleNamespace(text="真纳兹里克", box=[124, 17, 221, 43], score=.980)]
        for replacement, expected in [(None, ""),
                                       (SimpleNamespace(all_results=[SimpleNamespace(text="纳兹里克", score=.79)]), ""),
                                       (SimpleNamespace(all_results=[SimpleNamespace(text="真纳兹里克", score=.99)]),
                                        "影之镇真纳兹里克")]:
            with self.subTest(expected=expected, replacement=replacement):
                runner = self.runner()
                runner.reco = Mock(side_effect=[SimpleNamespace(all_results=rows), replacement])
                self.assertEqual(runner.text("CatDiaryMapName", None, single_line=True), expected)

    def test_contained_title_box_is_rejected_without_guessing(self):
        runner = self.runner()
        rows = [SimpleNamespace(text="影之镇", box=[20, 18, 131, 41], score=.996),
                SimpleNamespace(text="真", box=[124, 17, 20, 43], score=.980)]
        runner.reco = Mock(return_value=SimpleNamespace(all_results=rows))
        self.assertEqual(runner.text("NavigationMapName", None, single_line=True), "")
        runner.reco.assert_called_once()

    def test_teleport_only_clicks_era_when_it_is_not_already_selected(self):
        for entry_id, region, initially_selected in (("cat_70", "东方", True), ("cat_70", "东方", False),
                                                     ("cat_43", "冥峡界", True), ("cat_43", "冥峡界", False)):
            with self.subTest(entry_id=entry_id, initially_selected=initially_selected):
                runner = self.runner()
                entry = next(e for e in runner.catalog if e["id"] == entry_id)
                selected = initially_selected
                label = SimpleNamespace(best_result=SimpleNamespace(text=entry["teleport"]),
                                        box=SimpleNamespace(x=600, y=400, w=90, h=24))
                runner.world = Mock()
                runner.frame = Mock()
                runner.wait = Mock()
                runner.select_region = Mock()
                runner.wait_confirm = Mock(return_value=object())
                runner.click = Mock()

                def action(node, *args):
                    nonlocal selected
                    if node == "CatDiarySelectEra":
                        selected = True

                def recognize(node, *args):
                    if node == "CatDiaryEraSelected":
                        return selected
                    if node == "CatDiaryDestination":
                        return label
                    return node == "CatDiaryWorldMap"

                runner.action = Mock(side_effect=action)
                runner.reco = Mock(side_effect=recognize)
                runner.teleport(entry)
                era_clicks = [call for call in runner.action.call_args_list if call.args[0] == "CatDiarySelectEra"]
                self.assertEqual(len(era_clicks), 0 if initially_selected else 1)
                runner.select_region.assert_called_once_with(region)
                if not initially_selected:
                    self.assertEqual(era_clicks[0].args[1]["CatDiarySelectEra"]["target"],
                                     [447 if region == "冥峡界" else 203, 115])

    def test_island_entry_requires_panel_and_keeps_final_destination_exact(self):
        for entry_id, (panel_visible, destination_visible) in product(
                ("cat_27", "cat_29"), ((True, True), (False, True), (True, False))):
            with self.subTest(entry=entry_id, panel=panel_visible, destination=destination_visible):
                runner = self.runner()
                entry = next(e for e in runner.catalog if e["id"] == entry_id)
                outer = SimpleNamespace(best_result=SimpleNamespace(text="蛇骨岛"),
                                        box=SimpleNamespace(x=600, y=400, w=90, h=24))
                inner = SimpleNamespace(best_result=SimpleNamespace(text=entry["world_names"][0]))
                yes = object()
                runner.world = Mock()
                runner.frame = Mock()
                runner.wait = Mock()
                runner.action = Mock()
                runner.select_region = Mock()
                runner.click = Mock()
                runner.wait_confirm = Mock(return_value=yes)

                def recognize(node, frame, override=None):
                    if node == "CatDiaryDestination":
                        return outer
                    if node == "CatDiaryIslandDestination":
                        return inner if destination_visible else None
                    if node == "CatDiarySnakeIsland":
                        return panel_visible
                    return node in ("CatDiaryEraSelected", "CatDiaryWorldMap")

                runner.reco = Mock(side_effect=recognize)
                if panel_visible and destination_visible:
                    runner.teleport(entry)
                    self.assertEqual([c.args[0] for c in runner.click.call_args_list], [outer, inner, yes])
                    target, pattern, names = runner.wait_confirm.call_args.args
                    self.assertEqual(target, entry["world_names"][0])
                    self.assertEqual(names, entry["world_names"])
                    self.assertNotIn("骨", pattern)
                else:
                    with patch("cat_diary.time.monotonic", side_effect=range(100)), patch("cat_diary.time.sleep"):
                        with self.assertRaises(RuntimeError):
                            runner.teleport(entry)
                    runner.wait_confirm.assert_not_called()
                    runner.click.assert_called_once_with(outer)

    def test_beast_castle_diary_selects_throne_from_submenu(self):
        runner = self.runner()
        entry = next(entry for entry in runner.catalog if entry["id"] == "cat_23")
        outer, front_gate, throne = [
            SimpleNamespace(best_result=SimpleNamespace(text=name),
                            box=SimpleNamespace(x=600, y=400, w=90, h=24))
            for name in ("魔兽城", "魔兽城", "魔兽城宝座")
        ]
        yes = object()
        runner.world = Mock()
        runner.wait = Mock()
        runner.action = Mock()
        runner.select_region = Mock()
        runner.frame = Mock(side_effect=["world", "submenu", "confirmation"])
        runner.text = Mock(side_effect=["", "即将移动到魔兽城宝座。"])
        runner.click = Mock()

        def recognize(node, frame, override=None):
            if node == "CatDiaryDestination":
                pattern = override[node]["expected"][0]
                return outer if re.fullmatch(pattern, "魔兽城") else None
            if node == "CatDiarySubDestination":
                pattern = override[node]["expected"][0]
                return next(
                    (label for label in (front_gate, throne)
                     if re.fullmatch(pattern, label.best_result.text)),
                    None,
                )
            if node == "CatDiaryConfirmYes":
                return yes if frame == "confirmation" else None
            return node in ("CatDiaryEraSelected", "CatDiaryWorldMap", "CatDiarySubmenu", "CatDiaryConfirmQuestion")

        runner.reco = Mock(side_effect=recognize)
        runner.teleport(entry)
        self.assertEqual([call.args[0] for call in runner.click.call_args_list], [outer, throne, yes])
        self.assertEqual(entry["world_names"], ["魔兽城宝座"])

    def test_world_destination_under_domain_button_is_repositioned(self):
        runner = self.runner()
        entry = next(entry for entry in runner.catalog if entry["id"] == "cat_62")
        blocked = SimpleNamespace(best_result=SimpleNamespace(text="温泉"),
                                  box=SimpleNamespace(x=1213, y=694, w=43, h=24),
                                  all_results=[SimpleNamespace(box=[1213, 694, 43, 24])])
        clear = SimpleNamespace(best_result=SimpleNamespace(text="温泉"),
                                box=SimpleNamespace(x=1100, y=368, w=43, h=24))
        frames = iter([np.zeros((720, 1280, 3), dtype=np.uint8) for _ in range(2)])
        candidates = iter([blocked, blocked, clear])
        runner.world = Mock()
        runner.wait = Mock()
        runner.select_region = Mock()
        runner.frame = Mock(side_effect=lambda: next(frames))
        runner.reco = Mock(side_effect=lambda node, frame, override=None:
                           next(candidates) if node == "CatDiaryDestination"
                           else node in ("CatDiaryWorldMap", "CatDiaryEraSelected"))
        runner.click = Mock()
        runner.action = Mock()
        yes = object()
        runner.wait_confirm = Mock(return_value=yes)
        runner.teleport(entry)
        self.assertEqual([call.args[0] for call in runner.click.call_args_list], [clear, yes])
        pan = next(call.args[1]["CatDiaryPan"] for call in runner.action.call_args_list
                   if call.args[0] == "CatDiaryPan")
        self.assertEqual(pan["end"][1] - pan["begin"][1], -330)

    def test_empty_world_map_requires_ready_controls_and_bounded_scan(self):
        # 未来东方的海域画面被 OCR 误读为占满识别区域的 G。
        false_label = SimpleNamespace(box=[0, 182, 1280, 538], text="G")
        era_ready = object()
        empty_sea = np.zeros((720, 1280, 3), dtype=np.uint8)
        for domain, era, labels in product(
            (True, False), (True, False),
            (None, SimpleNamespace(all_results=[false_label])),
        ):
            with self.subTest(domain=domain, era=era, labels=labels):
                runner = self.runner()
                runner.world = Mock()
                runner.wait = Mock(return_value=era_ready)
                runner.frame = Mock(return_value=empty_sea)
                runner.select_region = Mock()
                runner.action = Mock()
                runner.click = Mock()
                runner.reco = Mock(side_effect=lambda node, frame, override=None: (
                    (frame is era_ready or era) if node == 'CatDiaryEraSelected' else
                    domain if node == 'CatDiaryDomain' else
                    labels if node == 'CatDiaryDestination'
                    and override[node]['expected'] == ['.+'] else node == 'CatDiaryWorldMap'))
                entry = next(e for e in runner.catalog if e['id'] == 'cat_71')
                reason = '未找到已解锁' if domain and era else '控件未就绪'
                with self.assertRaisesRegex(RuntimeError, reason):
                    runner.teleport(entry)
                pans = [c for c in runner.action.call_args_list if c.args[0] == 'CatDiaryPan']
                self.assertEqual(len(pans), 34 if domain and era else 0)
                runner.click.assert_not_called()

    def test_island_label_waits_for_opening_animation(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e["id"] == "cat_27")
        runner.frame = Mock(side_effect=["opening", "panel", "ready"])
        label = object()
        runner.reco = Mock(side_effect=lambda node, frame, *args:
                           (frame != "opening" if node == "CatDiarySnakeIsland" else
                            label if frame == "ready" else None))
        with patch("cat_diary.time.sleep"):
            self.assertIs(runner.wait_world_destination(entry, "^魔兽村落柯尼姆$"), label)
        self.assertEqual(runner.frame.call_count, 3)

    def test_island_name_cannot_confirm_village_teleport(self):
        runner = self.runner()
        runner.frame = Mock()
        runner.text = Mock(return_value="即将移动到蛇骨岛。")
        runner.reco = Mock(return_value=True)
        with patch("cat_diary.time.monotonic", side_effect=[0, 0, 11]):
            with self.assertRaisesRegex(RuntimeError, "确认文字不符"):
                runner.wait_confirm("魔兽村落 柯尼姆", "^魔兽村落柯尼姆$", ["魔兽村落 柯尼姆"])

    def test_konium_quest_diamond_is_not_the_player_ring(self):
        runner = self.runner()
        fixture = Path(__file__).parent / "fixtures/cat_diary_konium.npz"
        with np.load(fixture) as sample:
            frame = np.zeros((720, 1280, 3), dtype=np.uint8)
            x, y = sample["origin"]
            h, w = sample["patch"].shape[:2]
            frame[y:y + h, x:x + w] = sample["patch"]
            quests = SimpleNamespace(filtered_results=[SimpleNamespace(box=b.tolist()) for b in sample["quests"]])
            markers = SimpleNamespace(filtered_results=[SimpleNamespace(box=b.tolist()) for b in sample["markers"]])
        runner.world = Mock(return_value=frame)
        runner.frame = Mock(return_value=frame)
        runner.action = Mock()
        runner.text = Mock(return_value="魔兽村落柯尼姆")
        runner.reco = Mock(side_effect=lambda node, *args: {
            "NavigationLocalMap": True, "CatDiaryQuestIcon": quests, "CatDiaryMarker": markers,
        }.get(node))
        entry = next(e for e in runner.catalog if e["id"] == "cat_27")
        _, position, _, _ = runner.locate_legacy(entry)
        self.assertLess(abs(position[0] - 601), 8)
        self.assertLess(abs(position[1] - 360), 8)

    def test_underworld_region_must_be_recognized_before_selection(self):
        for found in (True, False):
            with self.subTest(found=found):
                runner = self.runner()
                button, label = object(), object()
                runner.frame = Mock()
                runner.wait = Mock()
                runner.click = Mock()
                runner.reco = Mock(side_effect=[button, label if found else None])
                if found:
                    runner.select_region("冥峡界")
                    self.assertEqual([call.args[0] for call in runner.click.call_args_list], [button, label])
                else:
                    with self.assertRaisesRegex(RuntimeError, "未识别冥峡界入口"):
                        runner.select_region("冥峡界")
                    runner.click.assert_called_once_with(button)

    def test_frozen_east_crossing_requires_destination_map(self):
        runner = self.runner()
        runner.locate = Mock(return_value=("影之镇纳兹里克", (943, 284), [], None))
        runner.crossing_map_name = Mock(side_effect=["影之镇纳兹里克", None, "冻时领域"])
        runner.world = Mock()
        runner.reco = Mock(return_value=True)
        runner.action = Mock()
        runner.walk_nazrik_east({})
        self.assertEqual(runner.action.call_count, 2)
        runner.reco.assert_called_once_with("CatDiaryNazrikEastPassage", runner.world.return_value)

    def test_frozen_east_crossing_rejects_wrong_start_unknown_gap_and_wrong_map(self):
        for position, name in (((700, 284), None), ((943, 284), None), ((943, 284), "冻时领域西侧")):
            with self.subTest(position=position, name=name):
                runner = self.runner()
                runner.locate = Mock(return_value=("影之镇纳兹里克", position, [], None))
                runner.crossing_map_name = Mock(return_value=name)
                runner.world = Mock()
                runner.reco = Mock(return_value=False)
                runner.action = Mock()
                with self.assertRaises(RuntimeError):
                    runner.walk_nazrik_east({})
                runner.action.assert_not_called()

    def test_frozen_east_crossing_is_bounded_and_stoppable(self):
        runner = self.runner()
        runner.locate = Mock(return_value=("影之镇纳兹里克", (943, 284), [], None))
        runner.crossing_map_name = Mock(return_value="影之镇纳兹里克")
        runner.action = Mock()
        with self.assertRaisesRegex(RuntimeError, "18 步"):
            runner.walk_nazrik_east({})
        self.assertEqual(runner.action.call_count, 18)
        self.context.tasker.stopping = True
        runner.action.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "用户停止"):
            runner.walk_nazrik_east({})
        runner.action.assert_not_called()

    def test_baruoki_road_remains_connected_under_player_and_shop_icons(self):
        road = RoadMap.from_segments(self.runner().maps["巴尔沃基"])
        self.assertEqual(road.step((619.5, 338.5), (545, 334.5))[0], "left")

    def test_elzion_gama_route_and_separate_upper_streets(self):
        road = RoadMap.from_segments(self.runner().maps["埃尔吉昂伽玛区"])
        self.assertEqual(road.step((549.5, 403), (665, 395.5))[0], "right")
        path = road.path((678, 232), (832, 232))
        self.assertGreater(max(y for _, y in path), 300)

    def test_calibrated_slopes_use_horizontal_input_and_keep_vertical_junctions(self):
        runner = self.runner()
        key = "影之镇纳兹里克"
        road = RoadMap.from_segments(runner.maps[key], runner.horizontal_slopes[key])
        for position, direction in [((875, 297), "left"), ((859, 303), "left"),
                                    ((842, 307), "up"), ((815, 220), "left"), ((749, 208), "down")]:
            with self.subTest(position=position):
                self.assertEqual(road.step(position, (731, 289.5))[0], direction)
        disconnected = RoadMap.from_segments(runner.maps[key])
        with self.assertRaises(RuntimeError):
            disconnected.path((946, 284), (731, 289.5))
        with self.assertRaises(ValueError):
            RoadMap.from_segments([], [[800, 200, 800, 300]])

    def test_map_anchor_restores_player_and_cat_coordinates(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e["id"] == "cat_43")
        runner.world = Mock()
        runner.action = Mock()
        runner.frame = Mock(side_effect=[1, 2])
        runner.text = Mock(return_value="影之镇 纳茲里克")

        def result(x, y, w, h):
            return SimpleNamespace(box=SimpleNamespace(x=x, y=y, w=w, h=h), filtered_results=[])

        def recognize(node, frame):
            if node == "NavigationLocalMap":
                return True
            if node == "CatDiaryNazrikAnchor":
                # 先排除横向偏离 30px 的错误候选，再使用纵移 -13px 的真实锚点。
                return result(953 if frame == 1 else 923, 200, 39, 44)
            if node == "CatDiaryPlayer":
                return result(865, 274, 20, 18)
            if node == "CatDiaryMarker":
                return SimpleNamespace(filtered_results=[SimpleNamespace(box=[714, 242, 34, 33])])
            return None

        runner.reco = Mock(side_effect=recognize)
        _, position, targets, road = runner.locate_legacy(entry, (895, 288), "left")
        self.assertEqual(position, (875, 296))
        self.assertEqual(targets, [(731, 289.5)])
        self.assertEqual(road.step(position, targets[0])[0], "left")
        self.assertEqual(runner.frame.call_count, 2)
        self.assertTrue(runner.text.call_args.kwargs["single_line"])

    def test_stamps_require_red_paw_area_not_yellow_background(self):
        frame = np.full((720, 1280, 3), [135, 210, 250], dtype=np.uint8)
        self.assertEqual(count_stamps(frame), 0)
        frame[520:545, 373:398] = [0, 0, 180]
        self.assertEqual(count_stamps(frame), 1)

    def test_live_reward_card_includes_seventh_stamp_and_rollover(self):
        # 2026-09-09 实机日记的印章区域：5 枚、礼物上第 7 枚、换卡后 1 枚。
        with np.load(Path(__file__).parent / "fixtures/cat_diary_stamps.npz") as samples:
            for band, expected in zip(samples["bands"], samples["expected"]):
                frame = np.zeros((720, 1280, 3), dtype=np.uint8)
                frame[514:566, 358:898] = band
                self.assertEqual(count_stamps(frame), expected)
        before = DiaryState((None, "cat_46", "cat_60"), 7)
        verify_change(before, DiaryState((None, "cat_46", None), 1))
        for after in (DiaryState((None, "cat_46", None), 0),
                      DiaryState((None, "cat_46", None), 2),
                      DiaryState(("cat_68", "cat_46", None), 1)):
            with self.assertRaises(RuntimeError):
                verify_change(before, after)

    def test_paths_follow_connectors_and_do_not_cross_gaps(self):
        road = RoadMap.from_segments([[400, 300, 600, 300], [600, 300, 600, 400], [600, 400, 800, 400]])
        path = road.path((400, 300), (800, 400))
        self.assertTrue(all(abs(y - 300) <= 6 or abs(x - 600) <= 6 or abs(y - 400) <= 6 for x, y in path))
        self.assertEqual(road.step((400, 300), (800, 400))[0], "right")
        disconnected = RoadMap.from_segments([[400, 300, 500, 300], [560, 300, 800, 300]])
        with self.assertRaises(RuntimeError):
            disconnected.path((400, 300), (800, 300))

    def test_player_can_occlude_a_road_endpoint_but_not_a_real_gap(self):
        base = np.zeros((720, 1280, 3), dtype=np.uint8)
        overlay = base.copy()
        overlay[288:313, 400:601] = 160
        occlusions = [[550, 268, 80, 64]]
        road = RoadMap(base, overlay, occlusions, (590, 300))
        self.assertEqual(road.step((590, 300), (420, 300))[0], "left")
        overlay[288:313, 500:560] = 0
        disconnected = RoadMap(base, overlay, occlusions, (590, 300))
        with self.assertRaises(RuntimeError):
            disconnected.path((590, 300), (420, 300))

    def test_known_sami_route_does_not_turn_early(self):
        runner = self.runner()
        road = RoadMap.from_segments(runner.maps["海之国佐见"])
        self.assertEqual(road.step((727, 404), (770, 232))[0], "right")
        self.assertEqual(road.step((768, 404), (770, 232))[0], "up")

    def test_ring_offset_does_not_trigger_another_lane(self):
        road = RoadMap.from_segments(self.runner().maps["王都尤尼冈"])
        for position in ((508, 275), (505.5, 275.5)):
            self.assertEqual(road.step(position, (629, 280.5))[0], "right")
        self.assertEqual(road.step((506, 360), (629, 280.5))[0], "up")

    def test_moving_icons_do_not_erase_previously_traversed_road(self):
        runner = self.runner()
        road = RoadMap.from_segments([[400, 300, 650, 300]])
        hidden = RoadMap.from_segments([])
        runner.interact = Mock(side_effect=[False, False, True])
        runner.locate = Mock(side_effect=[("地图", (400, 300), [(600, 300)], road),
                                         ("地图", (430, 300), [(610, 300)], hidden)])
        runner.action = Mock()
        runner.chase(runner.catalog[0])
        self.assertEqual(runner.action.call_count, 2)
        for call in runner.action.call_args_list:
            self.assertEqual(call.args[1]["CatDiarySwipe"]["end"], [380, 450])

    def test_near_junction_turns_without_overshooting_the_alignment(self):
        road = RoadMap.from_segments([[440, 269, 840, 269], [548, 269, 548, 354],
                                      [522, 354, 803, 354]])
        for position in ((541.5, 351.5), (551, 354), (554, 354)):
            with self.subTest(position=position):
                self.assertEqual(road.step(position, (638, 262.5))[0], "up")
        self.assertEqual(road.step((585, 354), (638, 262.5))[0], "left")
        # 路面内短折线不是换道口，不能把水平方向上的目标变成上下移动。
        road.path = Mock(return_value=[(542, 354), (546, 354), (546, 350),
                                       (550, 350), (554, 350), (558, 350)])
        self.assertEqual(road.step((543, 354), (638, 350))[0], "right")

    def test_junction_turn_after_discarding_vertical_projection(self):
        road = RoadMap.from_segments(self.runner().maps["空中城郭伊斯亚"])
        # 2026-09-24 实机：短纵向投影后还有 4px 横向对齐，再接完整的下行路。
        # 旧判断只去掉纵向投影，接着反复左右横移，无法立即走入连接路。
        for position, goal in (
            ((587.7525, 279.0764), (491.4064, 361.4720)),
            ((592.1838, 279.3269), (478.0635, 362.0498)),
            ((586.3530, 279.7183), (472.4209, 362.4101)),
        ):
            with self.subTest(position=position):
                self.assertEqual(road.step(position, goal)[0], "down")
        # 同一道路上的目标和远离路口的位置仍沿横路移动。
        self.assertEqual(road.step((587.7525, 279.0764), (700, 281))[0], "right")
        self.assertEqual(road.step((620, 279), (480, 361))[0], "left")

    def test_stopping_and_timeout_do_not_click(self):
        runner = self.runner()
        self.context.tasker.stopping = True
        with self.assertRaises(RuntimeError):
            runner.action("CatDiarySwipe")
        self.context.tasker.stopping = False
        runner.deadline = time.monotonic() - 1
        with self.assertRaises(RuntimeError):
            runner.click(Mock())
        self.context.run_action.assert_not_called()

    def test_occluded_junction_does_not_reverse_onto_a_longer_route(self):
        # 破晓之岛有左右两个换道口。角色靠近左口时遮住道路，当前图仍能
        # 经右口绕路；不能因此右行，离开遮挡后又左行，形成重复折返。
        runner = self.runner()
        full = RoadMap.from_segments([[440, 269, 840, 269], [548, 269, 548, 354],
                                      [726, 269, 726, 354], [522, 354, 803, 354]])
        hidden = RoadMap.from_segments([[440, 269, 840, 269], [726, 269, 726, 354],
                                        [522, 354, 803, 354]])
        self.assertEqual(hidden.step((559, 354), (632, 262.5))[0], "right")
        runner.interact = Mock(side_effect=[False, False, True])
        runner.locate = Mock(side_effect=[("破晓之岛", (585, 354), [(632, 262.5)], full),
                                         ("破晓之岛", (559, 354), [(638, 262.5)], hidden)])
        runner.action = Mock()
        runner.chase(runner.catalog[0])
        self.assertEqual(runner.action.call_count, 2)
        for call in runner.action.call_args_list:
            self.assertEqual(call.args[1]["CatDiarySwipe"]["end"], [20, 450])

    def test_blocked_movement_uses_a_newly_observed_route(self):
        runner = self.runner()
        full = RoadMap.from_segments([[440, 269, 840, 269], [548, 269, 548, 354],
                                      [726, 269, 726, 354], [522, 354, 803, 354]])
        hidden = RoadMap.from_segments([[440, 269, 840, 269], [726, 269, 726, 354],
                                        [522, 354, 803, 354]])
        runner.interact = Mock(side_effect=[False, False, True])
        runner.locate = Mock(side_effect=[("破晓之岛", (585, 354), [(632, 262.5)], full),
                                         ("破晓之岛", (585, 354), [(638, 262.5)], hidden)])
        runner.action = Mock()
        runner.chase(runner.catalog[0])
        self.assertEqual(runner.action.call_args.args[1]["CatDiarySwipe"]["end"], [380, 450])

    def test_nearby_cat_is_checked_again_after_closing_map(self):
        runner = self.runner()
        road = RoadMap.from_segments([[400, 300, 650, 300]])
        runner.interact = Mock(side_effect=[False, True])
        runner.locate = Mock(return_value=("地图", (500, 300), [(504, 300)], road))
        runner.action = Mock()
        runner.chase(runner.catalog[0])
        self.assertEqual(runner.interact.call_count, 2)
        runner.action.assert_not_called()

    def test_known_road_rejects_background_lantern_as_player(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e["id"] == "cat_68")
        runner.world = Mock()
        runner.action = Mock()
        runner.frame = Mock(side_effect=[1, 2])
        runner.text = Mock(return_value="隐居村落伊杜依斯")

        def recognize(node, frame):
            if node == "NavigationLocalMap":
                return True
            if node == "CatDiaryPlayer":
                # 实机曾将 y=175 的灯笼误认成角色；真实角色位于 y=361。
                return SimpleNamespace(box=SimpleNamespace(x=673, y=165 if frame == 1 else 351, w=20, h=20),
                                       filtered_results=[])
            return None

        runner.reco = Mock(side_effect=recognize)
        with patch("cat_diary.time.sleep"):
            _, position, _, _ = runner.locate_legacy(entry)
        self.assertEqual(position, (683, 361))
        self.assertEqual(runner.frame.call_count, 2)

    def test_itoise_route_uses_observed_lane_connectors(self):
        road = RoadMap.from_segments(self.runner().maps["隐居村落伊杜依斯"])
        self.assertEqual(road.step((688, 360), (620, 531))[0], "right")
        self.assertEqual(road.step((730, 361), (620, 531))[0], "down")
        self.assertEqual(road.step((726, 444), (620, 531))[0], "left")
        self.assertEqual(road.step((653, 447), (620, 531))[0], "down")

    def test_nagsham_route_does_not_turn_at_quest_icon(self):
        road = RoadMap.from_segments(self.runner().maps["辰之国那古萨无"])
        self.assertEqual(road.step((751, 446), (870, 361))[0], "right")
        self.assertEqual(road.step((807.5, 445.5), (870, 361))[0], "up")

    def test_konium_observed_main_road_crosses_the_covered_spawn(self):
        road = RoadMap.from_segments(self.runner().maps["魔兽村落柯尼姆"])
        self.assertEqual(road.step((604.46, 358.35), (793.35, 361.64))[0], "right")
        self.assertEqual(road.step((604.46, 358.35), (375, 359))[0], "left")

    def test_konium_lower_roads_use_their_separate_main_road_junctions(self):
        road = RoadMap.from_segments(self.runner().maps["魔兽村落柯尼姆"])
        self.assertEqual(road.step((560, 445), (650, 445))[0], "left")
        self.assertEqual(road.step((518, 445), (650, 445))[0], "up")
        self.assertEqual(road.step((723, 359), (927, 500))[0], "down")

    def test_hidden_marker_can_still_have_a_scene_interaction(self):
        runner = self.runner()
        runner.interact = Mock(side_effect=[False, True])
        runner.locate = Mock(return_value=("地图", (500, 300), [], RoadMap.from_segments([])))
        runner.action = Mock()
        runner.chase(runner.catalog[0])
        runner.action.assert_not_called()

    def test_dragon_pool_search_enters_observed_lower_ring(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e["id"] == "cat_50")
        self.assertEqual(entry["map_names"], ["龙神池"])
        self.assertEqual(match_clue("鸟一飞走 路就被堵住了喵。真是不可思议的池子喵。", runner.catalog)["id"], "cat_50")
        road = RoadMap.from_segments(runner.maps["龙神池"])
        target = runner.search_points["龙神池"][0]
        for position, direction in [((883, 401), "left"), ((754, 402), "left"),
                                    ((731, 401), "down"), ((731, 487), "left")]:
            self.assertEqual(road.step(position, target)[0], direction, position)
        self.assertIsNone(road.step((704, 487), target))
        with self.assertRaisesRegex(RuntimeError, "没有已确认道路"):
            road.nearest((500, 317))

    def test_dragon_pool_search_without_interaction_preserves_failure(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e["id"] == "cat_50")
        road = RoadMap.from_segments(runner.maps["龙神池"])
        runner.interact = Mock(return_value=False)
        runner.locate = Mock(return_value=("龙神池", (704, 488), [], road))
        runner.action = Mock()
        with self.assertRaisesRegex(RuntimeError, "连续四帧"):
            runner.chase(entry)
        self.assertEqual(runner.locate.call_count, 5)
        runner.action.assert_not_called()

    def test_calibrated_occlusion_search_never_counts_as_success(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e["id"] == "cat_46")
        road = RoadMap.from_segments(runner.maps["山之国加达洛"])
        runner.interact = Mock(return_value=False)
        runner.locate = Mock(return_value=("山之国加达洛", (422, 392), [], road))
        runner.action = Mock()
        with self.assertRaisesRegex(RuntimeError, "连续四帧"):
            runner.chase(entry)
        self.assertEqual(runner.locate.call_count, 5)
        runner.action.assert_not_called()

    def test_occlusion_search_only_moves_on_calibrated_roads(self):
        for clue, name, landing, end in (
            ("cat_46", "山之国加达洛", (595, 393), [20, 450]),
            ("cat_35", "劳拉巨蛋城", (487, 445), [380, 450]),
        ):
            with self.subTest(name=name):
                runner = self.runner()
                entry = next(e for e in runner.catalog if e["id"] == clue)
                road = RoadMap.from_segments(runner.maps[name])
                runner.interact = Mock(side_effect=[False, False, True])
                runner.locate = Mock(return_value=(name, landing, [], road))
                runner.action = Mock()
                runner.chase(entry)
                self.assertEqual(runner.action.call_count, 1)
                self.assertEqual(runner.action.call_args.args[1]["CatDiarySwipe"]["end"], end)

    def test_invalid_parameters_and_callback_exceptions_are_failures(self):
        for params in ([], {"max_minutes": True}, {"max_minutes": 0}, {"max_steps": 0}, {"max_steps": 601}):
            with patch("cat_diary.CatDiaryRunner") as runner:
                self.assertFalse(CatDiary().run(None, SimpleNamespace(custom_action_param=json.dumps(params))))
                runner.assert_not_called()
        with patch("cat_diary.CatDiaryRunner", side_effect=AttributeError("callback")):
            self.assertFalse(CatDiary().run(None, SimpleNamespace(custom_action_param="{}")))


if __name__ == "__main__":
    unittest.main()
