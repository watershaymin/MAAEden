"""The west Zero Point route requires both a cathedral exit and a west-side landing."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from cat_diary import CatDiaryRunner


class CathedralSouthExitTests(unittest.TestCase):
    def setUp(self):
        self.runner = CatDiaryRunner(SimpleNamespace(tasker=SimpleNamespace(stopping=False)))
        self.entry = next(entry for entry in self.runner.catalog if entry["id"] == "cat_44")
        self.runner.locate = Mock(side_effect=[
            ("次元大圣堂", (640, 358), [], None),
            ("冻时领域", (718, 126), [], None),
        ])
        self.runner.action = Mock()
        self.runner.wait = Mock(return_value=object())
        self.runner.reco = Mock(return_value=object())
        self.runner.click = Mock()
        self.runner.wait_area_transition = Mock()

    def test_west_clue_transfers_via_cathedral(self):
        self.runner.teleport = Mock()
        self.runner.leave_dimensional_cathedral = Mock()
        CatDiaryRunner.teleport(self.runner, self.entry)

        source = self.runner.teleport.call_args.args[0]
        self.assertEqual(source["teleport"], "次元大圣堂")
        self.assertEqual(source["map_names"], ["次元大圣堂"])
        self.assertEqual(self.entry["map_names"], ["冻时领域"])
        self.runner.leave_dimensional_cathedral.assert_called_once_with(source, self.entry)

    def test_south_exit_moves_then_clicks_and_verifies_the_landing(self):
        self.runner.leave_dimensional_cathedral({}, self.entry)

        self.runner.action.assert_called_once_with("CatDiarySwipe", {"CatDiarySwipe": {
            "begin": [200, 450], "end": [200, 630], "duration": 600, "post_delay": 1600,
        }})
        self.runner.click.assert_called_once_with(self.runner.reco.return_value)
        self.runner.wait_area_transition.assert_called_once()
        self.runner.locate.assert_called_with(self.entry)

    def test_wrong_start_prevents_movement(self):
        self.runner.locate.side_effect = [("次元大圣堂", (640, 440), [], None)]
        with self.assertRaisesRegex(RuntimeError, "起点不符"):
            self.runner.leave_dimensional_cathedral({}, self.entry)
        self.runner.action.assert_not_called()

    def test_unrecognized_door_prevents_click(self):
        self.runner.reco.return_value = None
        with self.assertRaisesRegex(RuntimeError, "南门未就绪"):
            self.runner.leave_dimensional_cathedral({}, self.entry)
        self.runner.click.assert_not_called()

    def test_shared_map_title_is_not_enough_to_verify_landing(self):
        self.runner.locate.side_effect = [
            ("次元大圣堂", (640, 358), [], None),
            ("冻时领域", (400, 126), [], None),
        ]
        with self.assertRaisesRegex(RuntimeError, "未确认进入冻时领域西侧"):
            self.runner.leave_dimensional_cathedral({}, self.entry)
