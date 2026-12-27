"""星之塔入口的准确楼层、起点、可见出口和跨图落点。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'agent'))
from cat_diary import CatDiaryRunner


class StarTowerExitTests(unittest.TestCase):
    def runner(self):
        runner = CatDiaryRunner(SimpleNamespace(tasker=SimpleNamespace(stopping=False)))
        runner.locate = Mock(side_effect=[('星之塔1楼', (687, 456), [], None),
                                          ('柯林达平原', (803, 232), [], None)])
        runner.wait = Mock(return_value=object())
        runner.reco = Mock(return_value=object())
        runner.click = Mock()
        runner.wait_area_transition = Mock()
        return runner

    def test_corinda_clue_routes_via_star_tower_first_floor(self):
        runner = self.runner()
        entry = next(e for e in runner.catalog if e['id'] == 'cat_11')
        runner.teleport = Mock()
        runner.leave_star_tower = Mock()
        CatDiaryRunner.teleport(runner, entry)
        source = runner.teleport.call_args.args[0]
        self.assertEqual((source['id'], source['map_names']), ('cat_12', ['星之塔1楼']))
        self.assertEqual(entry['map_names'], ['柯林达平原'])
        runner.leave_star_tower.assert_called_once_with(source, entry)

    def test_verified_exit_is_clicked_and_landing_checked(self):
        runner = self.runner()
        runner.leave_star_tower({}, {})
        runner.click.assert_called_once_with(runner.reco.return_value)
        runner.wait_area_transition.assert_called_once()
        self.assertEqual(runner.locate.call_count, 2)

    def test_wrong_floor_or_position_prevents_click(self):
        for name, point in [('星之塔2楼', (687, 456)), ('星之塔1楼', (600, 456))]:
            with self.subTest(name=name, point=point):
                runner = self.runner()
                runner.locate.side_effect = [(name, point, [], None)]
                with self.assertRaisesRegex(RuntimeError, '起点不符'):
                    runner.leave_star_tower({}, {})
                runner.click.assert_not_called()

    def test_missing_button_or_blocked_scene_prevents_click(self):
        for results in [[None], [object(), None]]:
            runner = self.runner()
            runner.reco.side_effect = results
            with self.assertRaisesRegex(RuntimeError, '出口未就绪'):
                runner.leave_star_tower({}, {})
            runner.click.assert_not_called()

    def test_inexact_title_or_wrong_landing_is_rejected(self):
        for name, point in [('蚀时柯林达平原', (803, 232)), ('柯林达平原', (600, 232))]:
            with self.subTest(name=name, point=point):
                runner = self.runner()
                runner.locate.side_effect = [('星之塔1楼', (687, 456), [], None),
                                              (name, point, [], None)]
                with self.assertRaisesRegex(RuntimeError, '未确认.*到达'):
                    runner.leave_star_tower({}, {})
