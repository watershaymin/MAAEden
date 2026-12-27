"""猫咪日记：线索解析、道路规划、移动图例追踪及游戏端进度复核。"""

import heapq
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from maa.custom_action import CustomAction

from navigation import DIRECTIONS, Navigator, marker_position, walk_road


LOG = logging.getLogger(__name__)
DATA = Path(__file__).parent / "data" / "cat_diary.json"
SLOT_ROIS = ([435, 145, 494, 72], [435, 253, 494, 72], [435, 361, 494, 72])


class DiaryOpened(RuntimeError):
    """猫的事件对话结束后，游戏可能自动返回日记。"""


def compact(text):
    return re.sub(r"[^\w\u4e00-\u9fff]", "", text)


def load_catalog(path=DATA):
    entries = json.loads(path.read_text(encoding="utf-8"))["locations"]
    ids = set()
    for entry in entries:
        if entry["id"] in ids or not entry["clues"]:
            raise ValueError("猫咪日记地点目录存在重复 ID 或空线索")
        ids.add(entry["id"])
    return entries


def match_clue(text, catalog):
    """按有区分度的原文片段匹配；不以低置信度模糊匹配决定传送目的地。"""
    normalized = compact(text)
    matches = [e for e in catalog if any(compact(c) in normalized for c in e["clues"])]
    destinations = {(e["era"], e["region"], e["location"]) for e in matches}
    if len(destinations) != 1:
        raise ValueError(f"日记线索{'不唯一' if matches else '无法匹配'}：{text}")
    return matches[0]


@dataclass(frozen=True)
class DiaryState:
    # 按列表顶部的固定顺序保存全部猫，不能将 OCR 漏识别当成已完成。
    targets: tuple
    stamps: int


def count_stamps(frame):
    count = 0
    # 第七枚盖在礼物图案上；下一次找到猫会从新卡第一枚开始。
    for x in (387, 462, 538, 614, 690, 766, 868):
        patch = frame[514:566, x - 29:x + 30].astype(np.int16)
        b, g, r = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
        if np.count_nonzero((r > 130) & (r - g > 65) & (r - b > 65)) > 220:
            count += 1
    return count


def verify_change(before, after):
    if len(before.targets) != len(after.targets):
        raise RuntimeError("日记条目数量变化，可能进入新一轮日记")
    if after.stamps < before.stamps and (before.stamps, after.stamps) != (7, 1):
        raise RuntimeError("日记印章减少，可能跨过刷新时间；停止本轮")
    if after == before:
        raise RuntimeError("交互后日记任务和印章均未变化，不能确认找到猫")
    if any(old is None and new is not None for old, new in zip(before.targets, after.targets)):
        raise RuntimeError("已结束的猫重新出现任务，可能进入新一轮日记")


def diary_scrollbar(frame):
    """识别已采集布局的滚动条；未知长度不按三只猫处理。"""
    patch = frame[130:458, 962:966].astype(np.int16)
    b, g, r = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
    dark = (30 <= b) & (b <= 75) & (60 <= g) & (g <= 100) & (85 <= r) & (r <= 125)
    rows = np.flatnonzero(np.count_nonzero(dark, axis=1) >= 3)
    if not len(rows) or np.any(np.diff(rows) > 1):
        raise ValueError("不能确认日记列表滚动条")
    top, bottom = int(rows[0]) + 130, int(rows[-1]) + 131
    height = bottom - top
    if 305 <= height <= 325:
        count = 3
    elif 230 <= height <= 247:
        count = 4
    else:
        raise ValueError(f"未验证的日记列表长度：{height}")
    return top, bottom, count


def remaining_seconds(text):
    match = re.fullmatch(r"剩余(?:(\d+)小时)?(?:(\d+)分钟)?(?:(\d+)秒)?", compact(text))
    if not match or not any(match.groups()):
        raise ValueError(f"无法确认日记剩余时间：{text}")
    return sum(int(value or 0) * unit for value, unit in zip(match.groups(), (3600, 60, 1)))


def world_pan_points(pan, labels):
    """保留扫描方向和距离，但避开会吞掉拖动的地点按钮及固定界面。"""
    x1, y1, x2, y2 = pan
    dx, dy = x2 - x1, y2 - y1
    candidates = [(x1, y1)] + [(x, y) for y in range(240, 601, 30)
                              for x in range(80, 1101, 30)]
    valid = [(x, y) for x, y in candidates
             if 80 <= x + dx <= 1100 and 240 <= y + dy <= 600
             and not any(bx - 100 <= x <= bx + bw + 100
                         and by - 25 <= y <= by + bh + 25
                         for bx, by, bw, bh in labels)]
    if not valid:
        raise RuntimeError("世界地图没有可确认的拖动起点")
    x, y = min(valid, key=lambda point: (point[0] - x1) ** 2 + (point[1] - y1) ** 2)
    return [x, y], [x + dx, y + dy]


def erode(mask, radius):
    padded = np.pad(mask, radius)
    result = mask.copy()
    h, w = mask.shape
    for dy in range(radius * 2 + 1):
        for dx in range(radius * 2 + 1):
            result &= padded[dy:dy + h, dx:dx + w]
    return result


class RoadMap:
    """从同一机位主界面/区域图的差分提取实际道路，不跨越没有道路的空白。"""

    scale = 4

    @classmethod
    def from_segments(cls, segments, horizontal_slopes=()):
        road = cls.__new__(cls)
        mask = np.zeros((720, 1280), dtype=bool)
        for x1, y1, x2, y2 in segments:
            if x1 != x2 and y1 != y2:
                raise ValueError("地图中心线只接受轴向路段")
            mask[min(y1, y2) - 6:max(y1, y2) + 7, min(x1, x2) - 6:max(x1, x2) + 7] = True
        slope_mask = np.zeros_like(mask)
        for x1, y1, x2, y2 in horizontal_slopes:
            if x1 == x2 or abs(y2 - y1) > abs(x2 - x1) * 0.5:
                raise ValueError("横向斜坡须由实际横移验证，且坡度不超过 1:2")
            for x in range(min(x1, x2), max(x1, x2) + 1):
                y = round(y1 + (x - x1) * (y2 - y1) / (x2 - x1))
                slope_mask[y - 6:y + 7, x - 6:x + 7] = True
        mask |= slope_mask
        road.slope_mask = slope_mask
        road.raw = mask.reshape(180, 4, 320, 4).mean(axis=(1, 3)) >= 0.5
        road.grid = road.raw
        road.clearance = road.grid.astype(np.int16) + erode(road.grid, 1)
        return road

    def __init__(self, base, overlay, occlusions=(), anchor=None):
        # 实机区域图将场景亮度约减半，半透明道路在其上增加亮度。
        delta = overlay.astype(np.float32) - base.astype(np.float32) * 0.5
        mask = np.min(delta, axis=2) > 20
        mask[:80] = mask[610:] = False
        mask[:, :165] = mask[:, 1120:] = False
        # 仅在已经识别的图例遮挡框内补齐同一直线两端的道路；不跨空白补路。
        hidden = np.zeros(mask.shape, dtype=bool)
        for x, y, w, h in occlusions:
            hidden[max(80, y - 4):min(610, y + h + 6), max(165, x - 4):min(1120, x + w + 4)] = True
        # 图例本身的白色/金色也会在差分中变亮，必须先剔除，不能当作宽路或岔路。
        mask[hidden] = False
        for source, covered in ((mask, hidden), (mask.T, hidden.T)):
            for row in np.where(covered.any(axis=1))[0]:
                starts = np.flatnonzero(source[row, :-1] & ~source[row, 1:]) + 1
                ends = np.flatnonzero(~source[row, :-1] & source[row, 1:]) + 1
                for start in starts:
                    following = ends[ends > start]
                    if not len(following):
                        continue
                    end = following[0]
                    if end - start <= 240 and covered[row, start:end].all():
                        source[row, start:end] = True
        if anchor is not None:
            # 角色站在路端时，环会挡住整段末端，没有第二个可见路端可供补齐。
            # 只把已定位角色连接到其遮挡框内、同轴且有路面宽度支持的可见道路。
            # 不向角色以外延伸，也不跨越未被图例遮挡的空白。
            ax, ay = map(round, anchor)
            original = mask.copy()
            for dx, dy in DIRECTIONS.values():
                for distance in range(1, 49):
                    x, y = ax + dx * distance, ay + dy * distance
                    if not (171 <= x < 1114 and 146 <= y < 604):
                        break
                    support = original[y - 8:y + 9, x] if dx else original[y, x - 8:x + 9]
                    if support.mean() >= 0.8:
                        if dx:
                            mask[ay - 8:ay + 9, min(ax, x):max(ax, x) + 1] = True
                        else:
                            mask[min(ay, y):max(ay, y) + 1, ax - 8:ax + 9] = True
                        break
                    if not hidden[y, x]:
                        break
        # 取 4x4 块的大多数像素，随后去除细小装饰和道路边缘。
        self.raw = mask.reshape(180, 4, 320, 4).mean(axis=(1, 3)) >= 0.8
        self.grid = erode(self.raw, 1)
        self.clearance = self.grid.astype(np.int16)
        for radius in (2, 3):
            self.clearance += erode(self.raw, radius)

    def nearest(self, point, limit=24):
        ys, xs = np.where(self.grid)
        if not len(xs):
            raise RuntimeError("区域图道路提取失败")
        distances = (xs * self.scale + 2 - point[0]) ** 2 + (ys * self.scale + 2 - point[1]) ** 2
        best = int(np.argmin(distances))
        if distances[best] > limit ** 2:
            raise RuntimeError(f"标记附近没有已确认道路：{point}")
        return int(xs[best]), int(ys[best])

    def path(self, start, goal):
        source, target = self.nearest(start), self.nearest(goal, 36)
        queue, costs, previous = [(0, source)], {source: 0}, {}
        while queue:
            cost, point = heapq.heappop(queue)
            if cost != costs[point]:
                continue
            if point == target:
                path = [point]
                while point != source:
                    point = previous[point]
                    path.append(point)
                return [(x * 4 + 2, y * 4 + 2) for x, y in reversed(path)]
            x, y = point
            for dx, dy in DIRECTIONS.values():
                neighbor = x + dx, y + dy
                nx, ny = neighbor
                if not (0 <= nx < 320 and 0 <= ny < 180 and self.grid[ny, nx]):
                    continue
                candidate = cost + 1 + (3 - int(self.clearance[ny, nx])) * 0.35
                if candidate < costs.get(neighbor, float("inf")):
                    costs[neighbor] = candidate
                    previous[neighbor] = point
                    heapq.heappush(queue, (candidate, neighbor))
        raise RuntimeError("猫图例与角色之间没有连续的可确认道路")

    def step(self, position, goal):
        path = self.path(position, goal)
        if len(path) < 2 or math.dist(position, goal) <= 10:
            return None
        # 纳兹里克的已标定斜坡由左右输入通过；像素路径在坡面上的阶梯形
        # 折线不能触发上下换道。仅合并本段已标定斜坡，真实纵向连接路仍单独处理。
        slope_mask = getattr(self, "slope_mask", None)
        if slope_mask is not None:
            slope_end = path[0]
            for point in path:
                if not slope_mask[point[1], point[0]]:
                    break
                slope_end = point
            slope_dx = slope_end[0] - path[0][0]
            slope_dy = slope_end[1] - path[0][1]
            if abs(slope_dx) >= 12 and abs(slope_dx) > abs(slope_dy):
                return "right" if slope_dx > 0 else "left", max(150, min(600, round(abs(slope_end[0] - position[0]) * 18)))
        # 忽略距离起点很近的投影抖动；只走本条轴向道路，转弯后重新截图。
        origin = path[0]
        segment = path[1]
        dx, dy = segment[0] - origin[0], segment[1] - origin[1]
        for point in path[2:]:
            if (point[0] - segment[0], point[1] - segment[1]) != (dx, dy):
                break
            segment = point
        # 区域图路面有宽度，角色环也会偏移。道路内部 4～8px 的纵向投影
        # 不能发成上下滑动：游戏会将其解释为整段换道，而不是几像素微调。
        if dx == 0 and abs(segment[1] - position[1]) <= 8:
            turn = path.index(segment)
            if turn + 1 < len(path) and path[turn + 1][1] == segment[1]:
                origin = segment
                segment = path[turn + 1]
                dx, dy = segment[0] - origin[0], 0
                for point in path[turn + 2:]:
                    if (point[0] - segment[0], point[1] - segment[1]) != (dx, dy):
                        break
                    segment = point
        if dx and abs(segment[0] - position[0]) <= 8:
            # 破晓之岛的最短横移也有约 14px，不能用它校正路口处 4～8px
            # 的误差。只有下一段确实是纵向连接路时才直接换道，排除路宽内
            # 几像素的投影折线；实机从 x=551 向上会自动对齐 x=547 的路口。
            # 前面忽略纵向投影后，也要检查新得到的横向短段，避免在路口左右折返。
            turn = path.index(segment)
            if turn + 1 < len(path) and path[turn + 1][0] == segment[0]:
                following = path[turn + 1]
                next_dy = following[1] - segment[1]
                for point in path[turn + 2:]:
                    if (point[0] - following[0], point[1] - following[1]) != (0, next_dy):
                        break
                    following = point
                if abs(following[1] - segment[1]) > 8:
                    segment, dx, dy = following, 0, next_dy
        direction = ("right" if dx > 0 else "left") if dx else ("down" if dy > 0 else "up")
        distance = abs(segment[0] - position[0]) if dx else abs(segment[1] - position[1])
        return direction, max(150, min(600, round(distance * 18)))


def player_ring(frame, previous=None, excluded=(), max_distance=65):
    """金色角色环补充定位，排除羽毛；仅接受紧凑、独立的标记候选。"""
    patch = frame[140:610, 165:1120].astype(np.int16)
    b, g, r = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
    mask = (r > 170) & (g > 115) & (b < 190) & (r - g > 8) & (g - b > 35)
    for x, y, w, h in excluded:
        mask[max(0, y - 140):max(0, y + h - 140), max(0, x - 165):max(0, x + w - 165)] = False
    remaining = set(zip(*np.where(mask)))
    candidates = []
    while remaining:
        seed = remaining.pop()
        stack, component = [seed], [seed]
        while stack:
            y, x = stack.pop()
            for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                neighbor = y + dy, x + dx
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    stack.append(neighbor)
                    component.append(neighbor)
        ys, xs = zip(*component)
        w, h = max(xs) - min(xs) + 1, max(ys) - min(ys) + 1
        if len(component) < 25 or not (10 <= w <= 48 and 10 <= h <= 40):
            continue
        # 环附带方向箭头，整体框中心存在少量偏移；连续帧/位移容差共同约束。
        center = ((min(xs) + max(xs)) / 2 + 165, (min(ys) + max(ys)) / 2 + 140)
        if previous is None or math.dist(previous, center) < max_distance:
            candidates.append(center)
    if not candidates or any(math.dist(candidates[0], other) > 12 for other in candidates):
        return None
    return candidates[0]


class CatDiaryRunner(Navigator):
    def __init__(self, context, max_minutes=45, max_steps=240):
        super().__init__(context)
        self.deadline = time.monotonic() + max_minutes * 60
        self.max_steps = max_steps
        self.catalog = load_catalog()
        map_data = json.loads(DATA.with_name("cat_diary_maps.json").read_text(encoding="utf-8"))
        self.maps = map_data["maps"]
        self.search_points = map_data.get("search_points", {})
        self.horizontal_slopes = map_data.get("horizontal_slopes", {})
        self.map_anchors = map_data.get("anchors", {})
        self.round_deadline = None
        self.tracking_cat = False
        self.diary_unscrollable = False

    def check(self):
        if self.context.tasker.stopping:
            raise RuntimeError("用户停止猫咪日记")
        if time.monotonic() >= self.deadline:
            raise RuntimeError("猫咪日记超过运行时间上限")
        if self.round_deadline is not None and time.monotonic() >= self.round_deadline:
            raise RuntimeError("本轮猫咪日记已到刷新时间，停止追踪旧线索")

    def click(self, result):
        self.check()
        box = result.box
        # MaaFramework 会在矩形内随机取点。OCR 框可能包含按钮外的留白，
        # 如破晓之岛标签高 86px 而实际按钮不足 50px，需限定到识别框中心。
        point = (round(box.x + box.w / 2), round(box.y + box.h / 2), 1, 1)
        action = self.context.run_action("CatDiaryClick", box=point)
        if not action or not action.success:
            raise RuntimeError("猫咪日记点击失败")

    def text(self, node, frame, roi=None, single_line=False):
        return super().text(node, frame, roi=roi, single_line=single_line)

    def world(self):
        until = min(self.deadline, time.monotonic() + 90)
        dialogues = attacks = announcements = 0
        diary_since = None
        while time.monotonic() < until:
            frame = self.frame()
            if self.diary_ready(frame):
                if diary_since is None:
                    diary_since = time.monotonic()
                elif time.monotonic() - diary_since >= 1:
                    raise DiaryOpened("游戏已自动返回猫咪日记")
                time.sleep(0.1)
                continue
            diary_since = None
            announcement = self.reco("StartUpCloseAnnouncement", frame)
            if announcement:
                if announcements >= 3:
                    raise RuntimeError("公告连续出现超过三次")
                self.click(announcement)
                announcements += 1
            elif self.reco("CatDiaryDialogue", frame):
                if dialogues >= 20:
                    raise RuntimeError("普通对话超过 20 页，保留现场")
                self.action("CatDiaryDialogue")
                dialogues += 1
            elif self.reco("NavigationRewards", frame):
                self.navigation_epoch += 1
                self.action("NavigationRewards")
            else:
                battle = self.reco("NavigationBattle", frame)
                if battle:
                    self.navigation_epoch += 1
                    if attacks >= 30:
                        raise RuntimeError("寻猫途中战斗超过 30 轮")
                    self.click(battle)
                    attacks += 1
                elif self.reco("StartUpWorldReady", frame):
                    return frame
            time.sleep(0.1)
        raise RuntimeError("猫咪日记未恢复可操作主界面")

    def diary_ready(self, frame):
        return self.reco("CatDiaryPanel", frame) and self.reco("CatDiaryTitle", frame)

    def cat_button(self, frame, *, quick=False):
        # 导航采样时全屏跑 13 个尺寸会让目标在两次截图之间跑远。
        # 颜色只提名局部区域，最终必须通过原模板及阈值；停步时保留全屏兜底。
        if isinstance(frame, np.ndarray):
            from minimap_tracking import button_regions
            for roi in button_regions(frame)[:3]:
                button = self.reco("CatDiaryInteract", frame, {"CatDiaryInteract": {"roi": roi}})
                if button:
                    return button
            if quick:
                return None
        return self.reco("CatDiaryInteract", frame)

    def motion_interrupted(self, frame):
        return (super().navigation_interrupted(frame)
                or (self.tracking_cat and bool(self.cat_button(frame, quick=True))))

    def navigation_interrupted(self, frame):
        if super().navigation_interrupted(frame):
            return True
        # 羽毛按钮可能在滑动结束后的定位采样期间才出现。追猫时优先
        # 完成已识别交互，不让后续开图或图例重叠阻断；仍须实际回到日记。
        if (self.tracking_cat and self.reco("StartUpWorldReady", frame)
                and self.cat_button(frame, quick=True) and self.interact()):
            raise DiaryOpened("导航采样期间完成猫交互并返回日记")
        return False

    def open_diary(self):
        frame = self.frame()
        if self.diary_ready(frame):
            return
        if self.reco("NavigationLocalMap", frame):
            self.action("NavigationToggleLocalMap")
        for attempt in range(2):
            try:
                self.world()
            except DiaryOpened:
                return
            self.action("CatDiaryOpen")
            until = min(self.deadline, time.monotonic() + 10)
            while time.monotonic() < until:
                frame = self.frame()
                if self.diary_ready(frame):
                    return
                if self.reco("StartUpCloseAnnouncement", frame):
                    if attempt == 0:
                        LOG.warning("CatDiary 打开日记时出现公告，恢复主界面后重试一次")
                    break
                time.sleep(0.1)
            else:
                break
        raise RuntimeError("等待画面超时：CatDiaryTitle")

    def read_diary_page(self, position):
        last = None
        until = min(self.deadline, time.monotonic() + 12)
        reason = "日记尚未稳定"
        scrolls = 0
        while time.monotonic() < until:
            self.check()
            frame = self.frame()
            if not self.diary_ready(frame):
                last = None
                time.sleep(0.1)
                continue
            toast = self.reco("CatDiaryRewardToast", frame)
            if toast:
                self.action("CatDiaryDismissToast")
                last = None
                continue
            if not self.reco("CatDiaryCloseButton", frame):
                last = None
                time.sleep(0.1)
                continue
            try:
                unscrollable = False
                try:
                    top, bottom, count = diary_scrollbar(frame)
                except ValueError:
                    if not self.reco("CatDiaryStaticList", frame):
                        raise
                    # 无滑块的实机三条布局；以完整视口作为对齐边界，稍后仍双向复核。
                    top, bottom, count = 134, 453, 3
                    unscrollable = True
                aligned = top <= 139 if position == "top" else bottom >= 449
                if not aligned:
                    if scrolls >= 3:
                        raise RuntimeError("日记列表三次滚动仍未对齐")
                    begin, end = ((780, 175), (780, 430)) if position == "top" else ((780, 430), (780, 175))
                    self.action("CatDiaryScrollList", {"CatDiaryScrollList": {"begin": begin, "end": end}})
                    scrolls += 1
                    last = None
                    continue
                targets = []
                for slot, roi in enumerate(SLOT_ROIS):
                    done_roi = [390, 180 + slot * 108, 54, 48]
                    if self.reco("CatDiarySlotDone", frame, {"CatDiarySlotDone": {"roi": done_roi}}):
                        targets.append(None)
                    else:
                        content = self.text("CatDiaryReadClue", frame, roi)
                        if not content:
                            raise ValueError("某个猫槽位没有文字，不能当成完成")
                        targets.append(match_clue(content, self.catalog)["id"])
                page = (tuple(targets), count_stamps(frame), count)
                if page == last:
                    ttl = remaining_seconds(self.text("CatDiaryRemaining", frame))
                    self.diary_unscrollable = unscrollable
                    return page, ttl
                last = page
            except ValueError as exc:
                reason = str(exc)
                last = None
            time.sleep(0.2)
        raise RuntimeError(reason)

    def read_diary(self):
        self.open_diary()
        top, ttl = self.read_diary_page("top")
        targets, stamps, count = top
        if count == 4:
            bottom, bottom_ttl = self.read_diary_page("bottom")
            if bottom[2] != count or bottom[1] != stamps or targets[1:] != bottom[0][:2]:
                raise RuntimeError("日记上下页条目或印章不一致，停止拼接")
            restored, restored_ttl = self.read_diary_page("top")
            if restored != top:
                raise RuntimeError("日记滚动期间顶部条目变化，停止读取")
            targets += bottom[0][2:]
            ttl = min(ttl, bottom_ttl, restored_ttl)
        elif count == 3 and self.diary_unscrollable:
            # 缺少滚动条不能单独证明没有隐藏条目。已识别的静态布局还需
            # 双向滑动后内容、印章和布局均不变，才接受为完整三条。
            for begin, end in (((780, 430), (780, 175)), ((780, 175), (780, 430))):
                self.check()
                self.action("CatDiaryScrollList", {"CatDiaryScrollList": {"begin": begin, "end": end}})
                observed, observed_ttl = self.read_diary_page("top")
                if observed != top or not self.diary_unscrollable:
                    raise RuntimeError("无滚动条日记滑动后内容或布局变化，不能确认完整三条")
                ttl = min(ttl, observed_ttl)
            LOG.warning("CatDiary 已双向复核无滚动条三条列表")
        state = DiaryState(targets, stamps)
        if any(target is not None for target in targets):
            # 采用显示值的保守下界；后续读取不能延长本轮截止时间。
            expires = time.monotonic() + ttl
            self.round_deadline = min(self.round_deadline or expires, expires)
            self.check()
        LOG.warning("CatDiary 日记 %s，印章 %s/7", state.targets, state.stamps)
        return state

    def close_diary(self):
        if not self.diary_ready(self.frame()):
            raise RuntimeError("关闭前未确认猫咪日记页面")
        until = min(self.deadline, time.monotonic() + 20)
        clicks = 0
        while time.monotonic() < until:
            frame = self.frame()
            if not self.diary_ready(frame):
                self.world()
                return
            # 红爪印可能先出现，奖励动画随后才开始；期间右上关闭键会隐藏。
            if self.reco("CatDiaryRewardToast", frame):
                self.action("CatDiaryDismissToast")
            elif self.reco("CatDiaryCloseButton", frame):
                if clicks >= 3:
                    raise RuntimeError("日记关闭按钮连续三次未生效")
                self.action("CatDiaryClose")
                clicks += 1
            time.sleep(0.3)
        raise RuntimeError("日记奖励动画或关闭状态超时")

    def teleport(self, entry):
        self.reset_navigation()
        self.tracking_cat = False
        if entry.get("approach") == "star_tower_exit":
            source = dict(next(e for e in self.catalog if e["id"] == "cat_12"),
                          map_names=["星之塔1楼"])
            self.teleport(source)
            self.leave_star_tower(source, entry)
            return
        if entry.get("approach") == "industrial_ruins_exit":
            source = dict(next(e for e in self.catalog if e["id"] == "cat_38"),
                          map_names=["工业都市废墟区域A"])
            self.teleport(source)
            self.leave_industrial_ruins(source, entry)
            return
        if entry.get("approach") == "ship_graveyard_exit":
            source = dict(next(e for e in self.catalog if e["id"] == "cat_53"),
                          map_names=["船墓第一只中型船船底"])
            self.teleport(source)
            self.leave_ship_graveyard(source, entry)
            return
        if entry.get("approach") == "cathedral_south_exit":
            source = {
                "era": entry["era"],
                "region": entry["region"],
                "location": "次元大圣堂",
                "teleport": "次元大圣堂",
                "map_names": ["次元大圣堂"],
            }
            self.teleport(source)
            self.leave_dimensional_cathedral(source, entry)
            return
        if entry.get("approach") == "angal_wasteland":
            source = next(e for e in self.catalog if e["id"] == "cat_71")
            self.teleport(source)
            self.walk_angal_wasteland(source, entry)
            return
        if entry.get("approach") == "nagsham_vermilion":
            source = next(e for e in self.catalog if e["id"] == "cat_65")
            self.teleport(source)
            self.walk_nagsham_vermilion(source, entry)
            return
        if entry.get("approach") == "talgana_via_gadaro":
            source = dict(next(e for e in self.catalog if e["id"] == "cat_46"),
                          map_names=["山之国加达洛"])
            self.teleport(source)
            self.walk_gadaro_talgana(source, entry)
            return
        if entry.get("approach") == "kunlun_slide":
            # 昆仑山从殿外冰坡进入；妖魔殿寻猫现在需要进入一楼，不能沿用该进场。
            source = dict((key, value) for key, value in
                          next(e for e in self.catalog if e["id"] == "cat_67").items()
                          if key != "approach")
            source.update(map_names=["妖魔殿"], road_map="妖魔殿")
            self.teleport(source)
            self.slide_to_kunlun(source, entry)
            return
        if entry.get("approach") == "youma_entrance":
            source = {key: value for key, value in entry.items() if key != "approach"}
            source.update(map_names=["妖魔殿"], road_map="妖魔殿")
            self.teleport(source)
            self.enter_youma_palace(source, entry)
            return
        if entry.get("approach") == "miglance_second_floor":
            self.teleport({key: value for key, value in entry.items() if key != "approach"})
            self.climb_miglance_castle(entry)
            return
        if entry.get("approach") == "xeno_research":
            self.teleport({key: value for key, value in entry.items() if key != "approach"})
            self.walk_xeno_research(entry)
            return
        if entry.get("approach") == "nazrik_east":
            source = next(e for e in self.catalog if e["id"] == "cat_43")
            self.teleport(source)
            self.walk_nazrik_east(source)
            return
        if entry.get("approach") == "konium_igoma":
            source = next(e for e in self.catalog if e["id"] == "cat_27")
            self.teleport(source)
            self.walk_konium_igoma(source, entry)
            return
        if entry.get("approach") == "time_tower_exit":
            source = dict(next(e for e in self.catalog if e["id"] == "cat_10"),
                          map_names=["时之塔1楼"])
            self.teleport(source)
            self.leave_time_tower(source, entry)
            return
        self.world()
        self.action("NavigationOpenWorldMap")
        self.wait("CatDiaryWorldMap")
        self.wait("CatDiaryDomain")
        # 大陆切换顺序根据实际世界地图：时代 -> 广域 -> 大陆 -> 地点。
        era = entry["era"]
        # 冥峡界属于“???”时代下的广域分区。
        era_x = {"古代": 82, "现代": 203, "未来": 325, "冥峡界": 447}[era]
        # 地图标题和广域按钮可能先于时代指针出现。先确认任一时代指针可见，
        # 才判断是否需要切换；否则点击当前时代可能穿透到背后的地点按钮。
        era_frame = self.wait("CatDiaryEraPointerReady")
        selected_roi = {"CatDiaryEraSelected": {"roi": [era_x - 22, 40, 44, 35]}}
        for attempt in range(3):
            # 当前时代图标有透明区域，重复点击可能穿过图标选中后方的城镇标签。
            frame = era_frame if attempt == 0 else self.wait("CatDiaryEraPointerReady")
            if self.reco("CatDiaryEraSelected", frame, selected_roi):
                break
            self.action("CatDiarySelectEra", {"CatDiarySelectEra": {"target": [era_x, 115]}})
            selected_until = min(self.deadline, time.monotonic() + 3)
            while time.monotonic() < selected_until:
                if self.reco("CatDiaryEraSelected", self.frame(), selected_roi):
                    break
            else:
                continue
            break
        else:
            raise RuntimeError(f"世界地图未切换到{era}")
        self.select_region("冥峡界" if era == "冥峡界" else entry["region"])
        target = entry["teleport"]
        names = entry.get("world_names", [target])
        expected = "^(?:" + "|".join(r"\s*".join(re.escape(c) for c in compact(name)) for name in names) + ")$"
        outer_expected = ("^" + r"\s*".join(re.escape(c) for c in compact(entry["world_entry"])) + "$"
                          if "world_entry" in entry else expected)
        # 往东、西、上下扫描已观察的世界地图可拖动区域；每次都重新 OCR。
        # 先到西北边界，再逐行扫描；只横扫一次会漏掉南北方向的城镇。
        left = (1100, 430, 420, 430)
        right = (420, 430, 1100, 430)
        north = (900, 270, 900, 600)
        south = (900, 600, 900, 270)
        pans = [right] * 5 + [north] * 5
        for row in range(5):
            pans.extend([left if row % 2 == 0 else right] * 4)
            if row < 4:
                pans.append(south)
        for attempt in range(len(pans) + 1):
            frame = self.frame()
            if not self.reco("CatDiaryWorldMap", frame):
                raise RuntimeError("选择目的地时世界地图不可见")
            label = self.reco("CatDiaryDestination", frame, {"CatDiaryDestination": {"expected": [outer_expected]}})
            # 广域按钮覆盖右下角，地名仍可能透过按钮被 OCR 读到。
            # 先把被遮挡的地点向上拖出按钮，再重新确认。
            blocked = False
            if label:
                box = label.box
                blocked = box.x + box.w / 2 >= 1130 and box.y + box.h / 2 >= 585
            if label and not blocked:
                self.click(label)
                if "world_panel" in entry:
                    # 蛇骨岛先展开独立地图；城镇子菜单则由 wait_confirm 处理。
                    # 两种入口名称都不能作为最终传送目的地的别名。
                    label = self.wait_world_destination(entry, expected)
                    self.click(label)
                selected = label.best_result.text
                confirm = self.wait_confirm(selected, expected, names)
                self.click(confirm)
                self.world()
                return
            if attempt == len(pans):
                break
            labels = self.reco("CatDiaryDestination", frame,
                               {"CatDiaryDestination": {"expected": [".+"]}})
            # 空白海域的 OCR 可能把整幅搜索区作为一个文本框返回。
            label_boxes = [result.box for result in labels.all_results
                           if result.box[2] < frame.shape[1]] if labels else []
            # 未来东方地图边缘可只有海域、没有地点文字。完整地图控件同帧就绪时
            # 继续原有有限扫描；弹窗遮罩或时代过渡期间仍不能盲拖。
            if not label_boxes and not (self.reco("CatDiaryDomain", frame)
                                        and self.reco("CatDiaryEraSelected", frame, selected_roi)):
                raise RuntimeError("世界地图标签不可读且控件未就绪，无法选择拖动起点")
            begin, end = world_pan_points(south if blocked else pans[attempt], label_boxes)
            self.action("CatDiaryPan", {"CatDiaryPan": {"begin": begin, "end": end}})
        raise RuntimeError(f"世界地图未找到已解锁的传送点：{target}（{era}/{entry['region']}）")

    def wait_world_destination(self, entry, expected):
        until = min(self.deadline, time.monotonic() + 10)
        while time.monotonic() < until:
            frame = self.frame()
            # 弹图展开时地形和标签陆续出现；同帧确认分区与最终标签后才点击。
            if self.reco(entry["world_panel"], frame):
                label = self.reco("CatDiaryIslandDestination", frame,
                                  {"CatDiaryIslandDestination": {"expected": [expected]}})
                if label:
                    return label
            time.sleep(0.1)
        raise RuntimeError(f"{entry['world_entry']} 分区或传送点未就绪：{entry['teleport']}")

    def crossing_map_name(self, expected_names=()):
        """跨图连接路可能没有小地图；已有地图但标题读不到时不能继续移动。"""
        self.world()
        if self.navigation_session is not None:
            from minimap_navigation import LocalizationLost, NavigationInterrupted
            try:
                self.navigation_session.observe_only(self.navigation_movement)
                self.navigation_movement = None
                return self.navigation_session.map_name
            except (LocalizationLost, NavigationInterrupted):
                self.reset_navigation()
                self.world()
        self.action("NavigationToggleLocalMap")
        until = min(self.deadline, time.monotonic() + (4 if expected_names else 2))
        visible = False
        while time.monotonic() < until:
            frame = self.frame()
            if self.reco("NavigationLocalMap", frame):
                visible = True
                # 跨图淡入时首字可能尚不完整。已声明源/目标全名时沿用共享定位的
                # 原图与灰度重读，有界等待正确标题；不能把错字添加成目的地别名。
                if expected_names:
                    from minimap_navigation import read_map_name
                    name = ""
                    for expected in expected_names:
                        candidate = read_map_name(self, frame, expected)
                        if candidate in expected_names:
                            name = candidate
                            break
                else:
                    name = compact(self.text("NavigationMapName", frame, single_line=True))
                if name:
                    self.action("NavigationToggleLocalMap")
                    self.world()
                    return name
            time.sleep(0.1)
        if visible:
            raise RuntimeError("跨区域地图标题无法确认，保留现场")
        return None

    def walk_nazrik_east(self, source):
        self.check()
        _, position, _, _ = self.locate(source)
        if math.dist(position, (943, 284)) > 35:
            raise RuntimeError(f"纳兹里克东侧路线起点不符：{position}")
        # 实机验证此处沿右侧道路、斜坡和无小地图连接路到达冻时领域东侧。
        # 路线限定起点；每步核验地图或连接路灯具，不将固定步数当成到达。
        for step in range(19):
            self.check()
            name = self.crossing_map_name()
            if name == "冻时领域":
                LOG.warning("CatDiary 已从纳兹里克东侧进入冻时领域，移动 %s 步", step)
                return
            if name is not None and name not in ("影之镇纳兹里克", "影之镇纳茲里克"):
                raise RuntimeError(f"纳兹里克东侧路线出现意外地图：{name}")
            if name is None and not self.reco("CatDiaryNazrikEastPassage", self.world()):
                raise RuntimeError("未确认纳兹里克东侧连接路，停止移动")
            if step == 18:
                break
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [380, 450], "duration": 600, "post_delay": 200,
            }})
            self.navigation_movement = 'right'
        raise RuntimeError("纳兹里克东侧路线超过 18 步，未确认进入冻时领域")

    def walk_angal_wasteland(self, source, entry):
        previous = None
        stalled = 0
        for step in range(13):
            self.check()
            name, position, _, _ = self.locate(source, previous, "left" if previous else None)
            if name != "再生村落安格尔" or (previous is None and math.dist(position, (565, 399)) > 20):
                raise RuntimeError(f"安格尔西行起点不符：{name} {position}")
            if abs(position[1] - 399) > 12 or not 340 <= position[0] <= 590:
                raise RuntimeError(f"安格尔西行偏离已验证道路：{position}")
            if previous is not None:
                stalled = stalled + 1 if previous[0] - position[0] < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("安格尔西行连续三步没有预期位移")
            if position[0] <= 380:
                break
            if step == 12:
                raise RuntimeError("安格尔西行超过 12 步未到连接路")
            LOG.warning("CatDiary 跨区 安格尔西侧 第%s步：%s，left 600ms", step + 1, position)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [20, 450], "duration": 600, "post_delay": 700,
            }})
            previous = position

        self.reset_navigation()
        landmark = None
        stalled = 0
        nodes = tuple("CatDiaryAngalWest" + name for name in ("Wall", "WallEnd", "Ruin", "Log", "Tree"))
        for step in range(13):
            self.check()
            name = self.crossing_map_name(("再生村落安格尔", "沉淀之地"))
            if name == "沉淀之地":
                self.reset_navigation()
                name, position, _, _ = self.locate(entry)
                if name != "沉淀之地" or math.dist(position, (1030, 316)) > 45:
                    raise RuntimeError(f"未确认沉淀之地东侧落点：{name} {position}")
                LOG.warning("CatDiary 已从安格尔进入沉淀之地，连接路移动 %s 步", step)
                return
            if name == "再生村落安格尔" and landmark is None:
                _, position, _, _ = self.locate(source)
                if abs(position[1] - 399) > 12 or not 330 <= position[0] <= 395:
                    raise RuntimeError(f"安格尔西侧连接路起点偏离：{position}")
            elif name is None:
                frame = self.world()
                matches = [(stage, result.best_result.box[0]) for stage, node in enumerate(nodes)
                           if (result := self.reco(node, frame))]
                if not matches:
                    raise RuntimeError("安格尔西侧连接路场景标志不符")
                stage, x = max(matches)
                if landmark is None and stage != 0:
                    raise RuntimeError("安格尔西侧未确认连接路起点墙体")
                if landmark is not None:
                    if stage < landmark[0] or stage > landmark[0] + 1:
                        raise RuntimeError("安格尔西侧连接路场景顺序异常")
                    stalled = stalled + 1 if stage == landmark[0] and x - landmark[1] < 3 else 0
                    if stalled >= 3:
                        raise RuntimeError("安格尔西侧连接路连续三步没有预期场景位移")
                landmark = (stage, x)
            else:
                raise RuntimeError(f"安格尔西侧出现意外地图：{name}")
            if step == 12:
                break
            LOG.warning("CatDiary 跨区 安格尔西侧连接路 第%s步，left 600ms", step + 1)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [20, 450], "duration": 600, "post_delay": 1000,
            }})
        raise RuntimeError("安格尔西侧连接路超过 12 步，未确认进入沉淀之地")

    def walk_nagsham_vermilion(self, source, entry):
        # 红叶街道没有传送按钮；先走已标定的那古萨无下层道路到南门。
        previous = movement = None
        stalled = 0
        for step in range(19):
            self.check()
            name, position, _, road = self.locate(source, previous, movement)
            if name != "辰之国那古萨无" or (previous is None and math.dist(position, (649, 445)) > 20):
                raise RuntimeError(f"那古萨无南门起点不符：{name} {position}")
            on_route = ((abs(position[1]-445) <= 12 and 588 <= position[0] <= 675)
                        or (abs(position[0]-601) <= 12 and 433 <= position[1] <= 543)
                        or (abs(position[1]-531) <= 12 and 588 <= position[0] <= 690))
            if not on_route:
                raise RuntimeError(f"那古萨无偏离已验证南门道路：{position}")
            if math.dist(position, (678, 531)) <= 10:
                break
            if previous is not None:
                dx, dy = DIRECTIONS[movement]
                progress = (position[0]-previous[0])*dx + (position[1]-previous[1])*dy
                stalled = stalled + 1 if progress < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("那古萨无南门连续三步没有预期位移")
            next_step = road.step(position, (678, 531))
            if step == 18 or next_step is None:
                raise RuntimeError("那古萨无南门未能确认出口坐标")
            movement, duration = next_step
            LOG.warning("CatDiary 跨区 那古萨无南门 第%s步：%s，%s %sms", step+1, position, movement, duration)
            walk_road(self, road, (678, 531), movement, duration)
            previous = position
        self.action("CatDiarySwipe", {"CatDiarySwipe": {
            "begin": [200, 450], "end": [200, 630], "duration": 600, "post_delay": 1500,
        }})
        self.reset_navigation()
        previous_landmark = None
        stalled = 0
        nodes = tuple("CatDiaryNagsham"+name for name in ("Pillar", "Vine", "Tree"))
        for step in range(13):
            self.check()
            name = self.crossing_map_name(("辰之国那古萨无", "红叶街道"))
            if name == "红叶街道":
                self.reset_navigation()
                name, position, _, _ = self.locate(entry)
                if name != "红叶街道" or math.dist(position, (640, 117)) > 20:
                    raise RuntimeError(f"未确认红叶街道西侧落点：{name} {position}")
                LOG.warning("CatDiary 已从那古萨无南门进入红叶街道，连接路移动 %s 步", step)
                return
            if name is not None:
                raise RuntimeError(f"那古萨无南门连接路出现意外地图：{name}")
            frame = self.world()
            matches = [(stage, result.best_result.box[0]) for stage, node in enumerate(nodes)
                       if (result := self.reco(node, frame))]
            if not matches:
                raise RuntimeError("那古萨无南门连接路场景标志不符")
            stage, x = max(matches)
            if previous_landmark is None and stage != 0:
                raise RuntimeError("那古萨无南门未确认城门柱起点")
            if previous_landmark is not None:
                if stage < previous_landmark[0]:
                    raise RuntimeError("那古萨无南门连接路场景顺序异常")
                stalled = stalled + 1 if stage == previous_landmark[0] and previous_landmark[1]-x < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("那古萨无南门连接路连续三步没有预期场景位移")
            previous_landmark = (stage, x)
            if step == 12:
                break
            LOG.warning("CatDiary 跨区 那古萨无南门连接路 第%s步，right 600ms", step+1)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [380, 450], "duration": 600, "post_delay": 200,
            }})
        raise RuntimeError("那古萨无南门连接路超过 12 步，未确认进入红叶街道")

    def walk_gadaro_talgana(self, source, entry):
        # 塔尔加纳山道的世界地图仅显示地名，从加达洛下层右侧的南门进入。
        previous = movement = None
        stalled = 0
        for step in range(13):
            self.check()
            name, position, _, road = self.locate(source, previous, movement)
            if name != "山之国加达洛" or (previous is None and math.dist(position, (596, 392)) > 25):
                raise RuntimeError(f"加达洛南门起点不符：{name} {position}")
            on_route = ((abs(position[1] - 392) <= 12 and 570 <= position[0] <= 645)
                        or (abs(position[0] - 628) <= 12 and 380 <= position[1] <= 489)
                        or (abs(position[1] - 477) <= 12 and 614 <= position[0] <= 744))
            if not on_route:
                raise RuntimeError(f"加达洛偏离已验证南门道路：{position}")
            if math.dist(position, (729, 477)) <= 10:
                break
            if previous is not None:
                dx, dy = DIRECTIONS[movement]
                progress = (position[0] - previous[0]) * dx + (position[1] - previous[1]) * dy
                stalled = stalled + 1 if progress < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("加达洛南门连续三步没有预期位移")
            next_step = road.step(position, (729, 477))
            if step == 12 or next_step is None:
                raise RuntimeError("加达洛南门未能确认出口坐标")
            movement, duration = next_step
            LOG.warning("CatDiary 跨区 加达洛南门 第%s步：%s，%s %sms", step + 1, position, movement, duration)
            walk_road(self, road, (729, 477), movement, duration)
            previous = position
        LOG.warning("CatDiary 跨区 加达洛南门 第%s步：%s，down 600ms", step + 1, position)
        self.action("CatDiarySwipe", {"CatDiarySwipe": {
            "begin": [200, 450], "end": [200, 630], "duration": 600, "post_delay": 1500,
        }})
        self.reset_navigation()

        previous_landmark = None
        stalled = 0
        nodes = tuple("CatDiaryGadaroPassage" + name for name in ("Gate", "Cliff", "Rock", "Moss"))
        for step in range(9):
            self.check()
            name = self.crossing_map_name(("山之国加达洛", "塔尔加纳山道"))
            if name == "塔尔加纳山道":
                self.reset_navigation()
                name, position, _, _ = self.locate(entry)
                if name != "塔尔加纳山道" or math.dist(position, (545, 178)) > 30:
                    raise RuntimeError(f"未确认塔尔加纳山道北侧落点：{name} {position}")
                LOG.warning("CatDiary 已从加达洛南门进入塔尔加纳山道，连接路移动 %s 步", step)
                return
            if name is not None:
                raise RuntimeError(f"加达洛南门连接路出现意外地图：{name}")
            frame = self.world()
            matches = [(stage, result.best_result.box[0]) for stage, node in enumerate(nodes)
                       if (result := self.reco(node, frame))]
            if not matches:
                raise RuntimeError("加达洛南门连接路场景标志不符")
            stage, x = max(matches)
            if previous_landmark is None and stage != 0:
                raise RuntimeError("加达洛南门未确认连接路起点")
            if previous_landmark is not None:
                if stage < previous_landmark[0]:
                    raise RuntimeError("加达洛南门连接路场景顺序异常")
                stalled = stalled + 1 if stage == previous_landmark[0] and previous_landmark[1] - x < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("加达洛南门连接路连续三步没有预期场景位移")
            previous_landmark = (stage, x)
            if step == 8:
                break
            LOG.warning("CatDiary 跨区 加达洛南门连接路 第%s步，right 600ms", step + 1)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [380, 450], "duration": 600, "post_delay": 1100,
            }})
        raise RuntimeError("加达洛南门连接路超过 8 步，未确认进入塔尔加纳山道")

    def walk_konium_igoma(self, source, entry):
        # 蛇首在世界地图上只有地名，没有传送按钮。先沿柯尼姆已实走的主街西行，
        # 再通过无小地图连接路；码头所在的下方道路不属于这条路线。
        previous = None
        stalled = 0
        for step in range(19):
            self.check()
            name, position, _, _ = self.locate(source, previous, "left" if previous else None)
            if name != "魔兽村落柯尼姆" or (previous is None and math.dist(position, (604, 359)) > 20):
                raise RuntimeError(f"柯尼姆西行起点不符：{name} {position}")
            if previous is not None and (abs(position[1] - 359) > 12 or not 340 <= position[0] <= 630):
                LOG.warning("CatDiary 柯尼姆小图偏离主街，先独立展开整图复核：%s", position)
                self.reset_navigation()
                name, position, _, _ = self.locate(source)
                if name != "魔兽村落柯尼姆":
                    raise RuntimeError(f"柯尼姆西行复核地图不符：{name}")
            if abs(position[1] - 359) > 12 or not 340 <= position[0] <= 630:
                raise RuntimeError(f"柯尼姆西行偏离已验证主街：{position}")
            if position[0] <= 385:
                break
            if previous is not None:
                stalled = stalled + 1 if previous[0] - position[0] < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("柯尼姆西行连续三步没有预期位移")
            if step == 18:
                raise RuntimeError("柯尼姆西行超过 18 步未到连接路")
            LOG.warning("CatDiary 跨区 魔兽村落柯尼姆 第%s步：%s，left 600ms", step + 1, position)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [20, 450], "duration": 600, "post_delay": 200,
            }})
            previous = position

        self.reset_navigation()
        previous_landmark = None
        stalled = 0
        nodes = ("CatDiaryKoniumWestFlag", "CatDiaryKoniumWestSkull")
        for step in range(9):
            self.check()
            name = self.crossing_map_name(("魔兽村落柯尼姆", "蛇首伊格玛"))
            if name == "蛇首伊格玛":
                self.reset_navigation()
                name, position, _, _ = self.locate(entry)
                if name != "蛇首伊格玛" or math.dist(position, (1044, 444)) > 20:
                    raise RuntimeError(f"未确认蛇首伊格玛东侧落点：{name} {position}")
                LOG.warning("CatDiary 已从柯尼姆进入蛇首伊格玛，连接路移动 %s 步", step)
                return
            if name == "魔兽村落柯尼姆" and previous_landmark is None:
                _, position, _, _ = self.locate(source)
                if abs(position[1] - 359) > 12 or not 330 <= position[0] <= 395:
                    raise RuntimeError(f"柯尼姆连接路起点偏离：{position}")
            elif name is None:
                frame = self.world()
                matches = [(stage, result.best_result.box[0]) for stage, node in enumerate(nodes)
                           if (result := self.reco(node, frame))]
                if not matches:
                    raise RuntimeError("柯尼姆西侧连接路场景标志不符")
                stage, x = max(matches)
                if previous_landmark is not None:
                    if stage < previous_landmark[0]:
                        raise RuntimeError("柯尼姆西侧连接路场景顺序异常")
                    stalled = stalled + 1 if stage == previous_landmark[0] and x - previous_landmark[1] < 3 else 0
                    if stalled >= 3:
                        raise RuntimeError("柯尼姆西侧连接路连续三步没有预期场景位移")
                previous_landmark = (stage, x)
            else:
                raise RuntimeError(f"柯尼姆西侧出现意外地图：{name}")
            if step == 8:
                break
            LOG.warning("CatDiary 跨区 柯尼姆西侧连接路 第%s步，left 600ms", step + 1)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [20, 450], "duration": 600, "post_delay": 200,
            }})
        raise RuntimeError("柯尼姆西侧连接路超过 8 步，未确认进入蛇首伊格玛")

    def slide_to_kunlun(self, source, entry):
        previous = None
        stalled = 0
        for step in range(7):
            self.check()
            name, position, _, _ = self.locate(source, previous, "right" if previous else None)
            if name != "妖魔殿" or (previous is None and math.dist(position, (653, 394)) > 20):
                raise RuntimeError(f"妖魔殿冰坡起点不符：{name} {position}")
            if abs(position[1] - 394) > 12 or not 630 <= position[0] <= 720:
                raise RuntimeError(f"妖魔殿冰坡路线偏离：{position}")
            if position[0] >= 695:
                break
            if previous is not None:
                stalled = stalled + 1 if position[0] - previous[0] < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("妖魔殿冰坡连续三步没有预期位移")
            if step == 6:
                raise RuntimeError("妖魔殿冰坡超过 6 步未到出口")
            LOG.warning("CatDiary 妖魔殿冰坡 第%s步：%s，right 600ms", step + 1, position)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [380, 450], "duration": 600, "post_delay": 200,
            }})
            previous = position
        frame = self.wait("CatDiaryKunlunSlide")
        self.click(self.reco("CatDiaryKunlunSlide", frame))
        self.wait_area_transition()
        name, position, _, _ = self.locate(entry)
        if name != "昆仑山脉" or math.dist(position, (598, 598)) > 20:
            raise RuntimeError(f"未确认冰坡到达昆仑山脉：{name} {position}")
        LOG.warning("CatDiary 已从妖魔殿冰坡进入昆仑山脉")

    def walk_xeno_research(self, entry):
        stages = [
            ("异元晶控制所入口", "异元晶控制所入口", (535, 412), (740, 309)),
            ("异元晶控制所研究中心", "异元晶控制所研究中心下层", (564, 462), (760, 258)),
        ]
        for title, road_key, start, target in stages:
            stage = dict(entry, map_names=[title], road_map=road_key)
            previous = movement = None
            stalled = 0
            for step in range(40):
                self.check()
                name, position, _, road = self.locate(stage, previous, movement)
                if name != title or (previous is None and math.dist(position, start) > 20):
                    raise RuntimeError(f"异元晶控制所跨层起点不符：{name} {position}")
                near_exit = math.dist(position, target) <= 10
                if near_exit and self.reco('CatDiaryXenoDoor', self.world()):
                    break
                if previous is not None:
                    dx, dy = DIRECTIONS[movement]
                    progress = (position[0] - previous[0]) * dx + (position[1] - previous[1]) * dy
                    stalled = stalled + 1 if progress < 3 else 0
                    if stalled >= 3:
                        raise RuntimeError("异元晶控制所跨层连续三步没有预期位移")
                next_step = road.step(position, target)
                if next_step is None:
                    # 地图到达容差比场景门按钮的出现范围宽。只在已验证的
                    # 同一横路末端朝出口微调，不能因几像素误差再触发上下换道。
                    if near_exit and abs(position[1]-target[1]) <= 8 and abs(position[0]-target[0]) > 2:
                        next_step = ('right' if target[0] > position[0] else 'left', 150)
                    else:
                        raise RuntimeError("异元晶控制所尚未确认出口按钮")
                movement, duration = next_step
                LOG.warning("CatDiary 跨层 %s 第%s步：%s，%s %sms", road_key, step + 1, position, movement, duration)
                walk_road(self, road, target, movement, duration)
                previous = position
            else:
                raise RuntimeError(f"异元晶控制所跨层超过 40 步：{road_key}")
            frame = self.wait("CatDiaryXenoDoor")
            door = self.reco("CatDiaryXenoDoor", frame)
            self.click(door)
            self.wait_area_transition()
        # 两层同名，必须核验扶梯后的独立落点；旧层出口不能视为跨层完成。
        name, position, _, _ = self.locate(entry)
        if name != "异元晶控制所研究中心" or math.dist(position, (498, 462)) > 20:
            raise RuntimeError(f"未确认进入研究中心深处：{name} {position}")
        LOG.warning("CatDiary 已确认进入异元晶控制所研究中心深处")

    def leave_star_tower(self, source, entry):
        name, position, _, _ = self.locate(source)
        if name != "星之塔1楼" or math.dist(position, (687, 456)) > 20:
            raise RuntimeError(f"星之塔出口起点不符：{name} {position}")
        frame = self.wait("CatDiaryStarTowerExit")
        button = self.reco("CatDiaryStarTowerExit", frame)
        if not button or not self.reco("StartUpWorldReady", frame):
            raise RuntimeError("星之塔出口未就绪")
        self.click(button)
        self.wait_area_transition()
        name, position, _, _ = self.locate(entry)
        if name != "柯林达平原" or math.dist(position, (803, 232)) > 20:
            raise RuntimeError(f"未确认星之塔出口到达柯林达平原：{name} {position}")
        LOG.warning("CatDiary 已从星之塔1楼进入柯林达平原，进场移动 0 步")

    def leave_industrial_ruins(self, source, entry):
        name, position, _, _ = self.locate(source)
        if name != "工业都市废墟区域A" or math.dist(position, (871, 438)) > 20:
            raise RuntimeError(f"工业都市废墟出口起点不符：{name} {position}")
        frame = self.wait("CatDiaryIndustrialRuinsExit")
        button = self.reco("CatDiaryIndustrialRuinsExit", frame)
        if not button or not self.reco("StartUpWorldReady", frame):
            raise RuntimeError("工业都市废墟出口未就绪")
        self.click(button)
        self.wait_area_transition()
        name, position, _, _ = self.locate(entry)
        if name != "废道公路99" or math.dist(position, (165, 219)) > 20:
            raise RuntimeError(f"未确认工业都市废墟出口到达废道公路99：{name} {position}")
        LOG.warning("CatDiary 已从工业都市废墟区域A进入废道公路99，进场移动 0 步")

    def leave_dimensional_cathedral(self, source, entry):
        name, position, _, _ = self.locate(source)
        if name != "次元大圣堂" or math.dist(position, (640, 358)) > 20:
            raise RuntimeError(f"次元大圣堂南门起点不符：{name} {position}")
        LOG.warning("CatDiary 跨区 次元大圣堂南门 第1步：%s，down 600ms", position)
        self.action("CatDiarySwipe", {"CatDiarySwipe": {
            "begin": [200, 450], "end": [200, 630], "duration": 600, "post_delay": 1600,
        }})
        frame = self.wait("CatDiaryCathedralSouthExit")
        door = self.reco("CatDiaryCathedralSouthExit", frame)
        if not door or not self.reco("StartUpWorldReady", frame):
            raise RuntimeError("次元大圣堂南门未就绪")
        self.click(door)
        self.wait_area_transition()
        name, landing, _, _ = self.locate(entry)
        # 东西两侧共享标题，独立核验西侧教堂门外的落点。
        if name != "冻时领域" or math.dist(landing, (718, 126)) > 20:
            raise RuntimeError(f"未确认进入冻时领域西侧：{name} {landing}")
        LOG.warning("CatDiary 已从次元大圣堂南门进入冻时领域西侧")

    def leave_ship_graveyard(self, source, entry):
        # 海湾没有世界地图传送按钮；船墓传送落点前的门直接通往海湾。
        name, position, _, _ = self.locate(source)
        if name != "船墓第一只中型船船底" or math.dist(position, (815, 479)) > 20:
            raise RuntimeError(f"船墓出口起点不符：{name} {position}")
        frame = self.wait("CatDiaryShipGraveyardExit")
        button = self.reco("CatDiaryShipGraveyardExit", frame)
        if not button:
            raise RuntimeError("船墓出口按钮未就绪")
        self.click(button)
        self.wait_area_transition()
        name, position, _, _ = self.locate(entry)
        if name != "库尔奇海湾" or math.dist(position, (250, 574)) > 20:
            raise RuntimeError(f"未确认船墓出口到达库尔奇海湾：{name} {position}")
        LOG.warning("CatDiary 已从船墓进入库尔奇海湾，进场移动 0 步")

    def leave_time_tower(self, source, entry):
        # 克鲁利大道只有世界地图地名；实走确认时之塔一楼落点前的门通往该区域。
        name, position, _, _ = self.locate(source)
        if name != "时之塔1楼" or math.dist(position, (655, 457)) > 20:
            raise RuntimeError(f"时之塔出口起点不符：{name} {position}")
        frame = self.wait("CatDiaryTimeTowerExit")
        self.click(self.reco("CatDiaryTimeTowerExit", frame))
        self.wait_area_transition()
        name, position, _, _ = self.locate(entry)
        if name != "克鲁利大道" or math.dist(position, (226, 232)) > 20:
            raise RuntimeError(f"未确认时之塔出口到达克鲁利大道：{name} {position}")
        LOG.warning("CatDiary 已从时之塔1楼进入克鲁利大道，进场移动 0 步")

    def climb_miglance_castle(self, entry):
        first_floor = dict(entry, map_names=["米格兰斯城1楼"])
        name, position, _, _ = self.locate(first_floor)
        if name != "米格兰斯城1楼" or math.dist(position, (640, 410)) > 20:
            raise RuntimeError(f"米格兰斯城楼梯起点不符：{name} {position}")
        frame = self.wait("CatDiaryMiglanceStairs")
        self.click(self.reco("CatDiaryMiglanceStairs", frame))
        self.wait_area_transition()
        name, position, _, _ = self.locate(entry)
        if name != "米格兰斯城2楼" or math.dist(position, (640, 410)) > 20:
            raise RuntimeError(f"未确认到达米格兰斯城2楼：{name} {position}")
        LOG.warning("CatDiary 已从米格兰斯城1楼进入2楼")

    def enter_youma_palace(self, source, entry):
        # 实机殿外北侧道路与门口按钮；这里只走已核对的传送落点至北门。
        previous = None
        stalled = 0
        for step in range(4):
            self.check()
            name, position, _, road = self.locate(source, previous, "up" if previous else None)
            if name != "妖魔殿" or (previous is None and math.dist(position, (650, 394)) > 20):
                raise RuntimeError(f"妖魔殿北门起点不符：{name} {position}")
            if abs(position[0]-653) > 12 or not 300 <= position[1] <= 408:
                raise RuntimeError(f"妖魔殿偏离已验证北门道路：{position}")
            if previous is not None:
                stalled = stalled + 1 if previous[1]-position[1] < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("妖魔殿北门连续三步没有预期位移")
            if position[1] <= 335:
                frame = self.wait("CatDiaryYoumaDoor")
                door = self.reco("CatDiaryYoumaDoor", frame)
                if not door:
                    raise RuntimeError("妖魔殿北门按钮未就绪")
                self.click(door)
                self.wait_area_transition()
                name, landing, _, _ = self.locate(entry)
                if name != "妖魔殿一楼入口" or math.dist(landing, (640, 440)) > 20:
                    raise RuntimeError(f"未确认进入妖魔殿一楼入口：{name} {landing}")
                LOG.warning("CatDiary 已从妖魔殿北门进入一楼入口，进场移动 %s 步", step)
                return
            if step == 3:
                break
            next_step = road.step(position, (653, 340))
            if next_step is None or next_step[0] != "up":
                raise RuntimeError("妖魔殿北门未能规划已验证的向上道路")
            LOG.warning("CatDiary 跨区 妖魔殿北门 第%s步：%s，up %sms", step+1, position, next_step[1])
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [200, 450], "end": [200, 270],
                "duration": next_step[1], "post_delay": 1500,
            }})
            previous = position
        raise RuntimeError("妖魔殿北门超过 3 步仍未确认入口")

    def wait_area_transition(self):
        self.reset_navigation()
        until = min(self.deadline, time.monotonic() + 10)
        while time.monotonic() < until:
            self.check()
            frame = self.frame()
            if not self.reco("StartUpWorldReady", frame):
                self.world()
                return
            time.sleep(0.1)
        raise RuntimeError("区域出口点击后未开始切换场景")

    def select_region(self, region):
        # 每次先展开广域再选大陆，避免沿用上次停留的东方或本土地图。
        # 时代指针先于右下广域按钮恢复；等待按钮就绪并复用同帧识别结果。
        frame = self.wait("CatDiaryDomain")
        button = self.reco("CatDiaryDomain", frame)
        if not button:
            raise RuntimeError("未识别广域入口")
        self.click(button)
        if region == "冥峡界":
            self.wait("CatDiaryUnderworldRegion")
            label = self.reco("CatDiaryUnderworldRegion", self.frame())
            if not label:
                raise RuntimeError("广域地图中未识别冥峡界入口")
            self.click(label)
        else:
            self.wait("CatDiaryRegionMap")
            labels = self.reco("CatDiaryRegionLabels", self.frame())
            prefix = "嘉路" if region == "东方" else "米古"
            matches = [r for r in labels.filtered_results if compact(r.text).startswith(prefix)] if labels else []
            if len(matches) != 1:
                raise RuntimeError(f"广域地图中无法唯一识别{region}大陆")
            self.action("CatDiarySelectRegion", {"CatDiarySelectRegion": {"target": matches[0].box}})
        self.wait("CatDiaryDomain")

    def wait_confirm(self, target, expected, names=None):
        until = min(self.deadline, time.monotonic() + 10)
        submenu_clicked = False
        while time.monotonic() < until:
            frame = self.frame()
            # 城镇前缀与名称可能被 OCR 分成多个框；只读取确认框第一行，按横坐标合并。
            destination = compact(self.text("CatDiaryConfirmText", frame, single_line=True))
            accepted = {compact(f"即将移动到{name}") for name in (names or [target])}
            question = self.reco("CatDiaryConfirmQuestion", frame)
            confirm = self.reco("CatDiaryConfirmYes", frame)
            if confirm and destination in accepted and question:
                return confirm
            if not confirm and not submenu_clicked and self.reco("CatDiarySubmenu", frame):
                label = self.reco("CatDiarySubDestination", frame, {"CatDiarySubDestination": {"expected": [expected]}})
                if label:
                    target = label.best_result.text
                    self.click(label)
                    # 图书区标签与确认框的“是”重叠；动画中的旧菜单帧不能触发第二次点击。
                    submenu_clicked = True
        raise RuntimeError(f"传送确认文字不符：{target}")

    def locate(self, expected, previous=None, movement=None, searching=False):
        from minimap_navigation import NavigationInterrupted
        aliases = expected.get('map_names', [expected['teleport'], expected['location']])
        for _ in range(5):
            session = self.localize(tuple(aliases), expected.get('road_map'), movement,
                                    exact='map_names' in expected)
            try:
                targets = []
                if self.tracking_cat:
                    targets = session.cat_targets(searching=True) if searching else session.cat_targets()
                return session.map_name, session.position, targets, session.road
            except NavigationInterrupted:
                self.reset_navigation()
                self.world()
        raise RuntimeError('羽毛目标采集连续被战斗打断 5 次')

    def locate_legacy(self, expected, previous=None, movement=None):
        """旧截图诊断入口；正式寻猫和跨层巡路统一走 locate 的导航会话。"""
        base = self.world()
        self.action("NavigationToggleLocalMap")
        until = min(self.deadline, time.monotonic() + 8)
        road = None
        reason = "区域地图尚未展开"
        while time.monotonic() < until:
            frame = self.frame()
            if not self.reco("NavigationLocalMap", frame):
                continue
            name = compact(self.text("CatDiaryMapName", frame, single_line=True))
            # 日记地点中可带城镇前缀，落地名称须包含传送标签。
            aliases = expected.get("map_names", [expected["teleport"], expected["location"]])
            if not name or not any(compact(alias) in name for alias in aliases):
                reason = f"地图名不符：预期 {expected['location']}，识别 {name or '空白'}"
                time.sleep(0.1)
                continue
            map_key = name if name in self.maps else compact(expected.get("road_map", expected["location"]))
            known_road = (RoadMap.from_segments(self.maps[map_key], self.horizontal_slopes.get(map_key, []))
                          if map_key in self.maps else None)
            offset = (0, 0)
            anchor_config = self.map_anchors.get(map_key)
            if anchor_config:
                # 纳兹里克的区域图随坡面高度整体纵移，固定图例用于恢复标定坐标。
                anchor = self.reco(anchor_config["node"], frame)
                if not anchor:
                    reason = f"{name} 未识别地图定位锚点"
                    continue
                anchor_position = marker_position(anchor)
                offset = tuple(a - b for a, b in zip(anchor_position, anchor_config["point"]))
                if abs(offset[0]) > 8 or abs(offset[1]) > 45:
                    reason = f"{name} 地图锚点偏移超出已验证范围：{offset}"
                    continue
            marker = self.reco("CatDiaryMarker", frame)
            player = self.reco("CatDiaryPlayer", frame)
            position = None
            if player:
                try:
                    position = marker_position(player)
                except RuntimeError:
                    pass
            if position is None:
                excluded = [r.box for r in marker.filtered_results] if marker else []
                quests = self.reco("CatDiaryQuestIcon", frame)
                if quests:
                    # 黄色任务菱形也符合金色范围，且会与角色环连成一块；先剔除任务图标。
                    excluded.extend(r.box for r in quests.filtered_results)
                screen_previous = tuple(a + b for a, b in zip(previous, offset)) if previous else None
                position = player_ring(frame, screen_previous, excluded, 135 if movement in ("up", "down") else 65)
            if position is None:
                reason = f"{name} 未能确认角色标记"
                time.sleep(0.1)
                continue
            screen_position = position
            position = tuple(a - b for a, b in zip(position, offset))
            if known_road is not None:
                try:
                    known_road.nearest(position)
                except RuntimeError:
                    # 伊杜依斯的背景灯笼可短暂命中角色环；已标定地图要求角色在道路附近。
                    reason = f"{name} 角色候选不在已确认道路附近：{position}"
                    time.sleep(0.1)
                    continue
            if previous is not None and math.dist(previous, position) > 70:
                # 上下连接道路会自动换道，600ms 滑动可跨过整段约 85px 的连接路。
                if movement not in ("up", "down") or abs(position[0] - previous[0]) > 12 or abs(position[1] - previous[1]) > 135:
                    raise RuntimeError("角色标记出现不合理跳变")
            obstructions = self.reco("CatDiaryMapIcons", frame)
            boxes = [r.box for r in obstructions.filtered_results] if obstructions else []
            boxes += [r.box for r in marker.filtered_results] if marker else []
            boxes.append([round(screen_position[0] - 40), round(screen_position[1] - 32), 80, 64])
            road = known_road if known_road is not None else RoadMap(base, frame, boxes, position)
            targets = []
            if marker:
                for match in marker.filtered_results:
                    x, y, w, h = match.box
                    point = (x + w / 2 - offset[0], y + h / 2 + 18 - offset[1])
                    if not any(math.dist(point, other) < 12 for other in targets):
                        targets.append(point)
            self.action("NavigationToggleLocalMap")
            self.world()
            return name, position, targets, road
        raise RuntimeError(f"{reason}，保留现场")

    def refresh_cat_button(self, button):
        # 佐见的猫会带着按钮水平移动；全画面多尺寸匹配耗时会使第一次坐标过期。
        # 用新截图在附近重识别，失去按钮或退出主界面时不沿用旧坐标。
        x, y, w, h = button.best_result.box
        left, top = max(0, x - 120), max(100, y - 60)
        roi = [left, top, min(1280, x + w + 120) - left, min(580, y + h + 60) - top]
        frame = self.frame()
        if not self.reco("StartUpWorldReady", frame):
            return None
        return self.reco("CatDiaryInteract", frame, {"CatDiaryInteract": {"roi": roi}})

    def interact(self):
        until = min(self.deadline, time.monotonic() + 40)
        clicks = 0
        dialogues = 0
        while time.monotonic() < until:
            frame = self.frame()
            if self.diary_ready(frame):
                return True
            if self.reco("CatDiaryDialogue", frame):
                if dialogues >= 20:
                    raise RuntimeError("猫附近普通对话超过 20 页")
                self.action("CatDiaryDialogue")
                dialogues += 1
                continue
            button = self.cat_button(frame) if self.reco("StartUpWorldReady", frame) else None
            if button:
                button = self.refresh_cat_button(button)
            if button:
                if clicks >= 10:
                    raise RuntimeError("猫交互按钮连续点击落空")
                self.click(button)
                clicks += 1
            elif not clicks:
                return False
            time.sleep(0.1)
        raise RuntimeError("猫交互后未进入日记，不能确认成功")

    def chase_hot_spring(self):
        # 温泉没有区域图；只沿实机确认的入口、池边树木、浴场招牌向左寻找。
        nodes = ["CatDiaryHotSpringEntrance", "CatDiaryHotSpringTree", "CatDiaryHotSpringBath"]
        previous = None
        stalled = 0
        for step in range(9):
            self.check()
            frame = self.world()
            landmarks = [(index, self.reco(node, frame)) for index, node in enumerate(nodes)]
            landmarks = [(index, match) for index, match in landmarks if match]
            if not landmarks:
                raise RuntimeError("温泉场景标志不符，停止无小地图寻猫")
            stage, match = landmarks[-1]
            x = match.best_result.box[0]
            if previous is not None:
                if stage < previous[0]:
                    raise RuntimeError("温泉场景顺序异常")
                stalled = stalled + 1 if stage == previous[0] and x - previous[1] < 3 else 0
                if stalled >= 3:
                    raise RuntimeError("温泉连续三步没有预期场景位移")
            if self.interact():
                return
            if step == 8:
                break
            LOG.warning("CatDiary 温泉无小地图追踪 第%s步：%s，left 600ms", step + 1, nodes[stage])
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [600, 450], "end": [420, 450], "duration": 600,
            }})
            previous = (stage, x)
        raise RuntimeError("温泉超过 8 步仍未找到猫")

    def chase_snake_head(self):
        # 此处没有小地图。只走通了传送落点向左一次，远景树右移约 87px。
        # 不把已发滑动当成位移，也不在未采集的场景继续扩大搜索。
        previous_x = None
        for step in range(2):
            self.check()
            landmark = self.reco("CatDiarySnakeHeadTree", self.world())
            if not landmark:
                raise RuntimeError("蛇头梅兹基塔场景标志不符，停止无小地图寻猫")
            x = landmark.best_result.box[0]
            if previous_x is not None and not 30 <= x - previous_x <= 160:
                raise RuntimeError("蛇头梅兹基塔横移未产生预期场景位移")
            if step == 1:
                # 猫会走出交互范围，按钮也可能在重识别前消失。实测约 15 秒后返回；
                # 只在已确认的落点原地等待，不能把看见过按钮当成交互成功。
                until = min(self.deadline, time.monotonic() + 30)
                while time.monotonic() < until:
                    self.check()
                    if self.interact():
                        return
                    time.sleep(0.1)
                break
            if self.interact():
                return
            if not 310 <= x <= 350:
                raise RuntimeError("蛇头梅兹基塔不在已验证的传送落点")
            LOG.warning("CatDiary 蛇头梅兹基塔无小地图追踪：left 600ms，场景标志 x=%s", x)
            self.action("CatDiarySwipe", {"CatDiarySwipe": {
                "begin": [600, 450], "end": [420, 450], "duration": 600,
            }})
            previous_x = x
        raise RuntimeError("蛇头梅兹基塔已验证路段内未找到猫，保留现场")

    def chase_beast_castle_throne(self):
        # 宝座厅没有区域图。核对传送落点，沿中央通道向前一步，再等巡游的猫靠近。
        if not self.reco("CatDiaryThroneLanding", self.world()):
            raise RuntimeError("魔兽城宝座传送落点不符")
        if self.interact():
            return
        LOG.warning("CatDiary 魔兽城宝座无小地图追踪：up 600ms")
        self.action("CatDiarySwipe", {"CatDiarySwipe": {
            "begin": [200, 450], "end": [200, 270], "duration": 600, "post_delay": 1200,
        }})
        self.wait("CatDiaryThroneApproach", seconds=8)
        until = min(self.deadline, time.monotonic() + 30)
        while time.monotonic() < until:
            if self.interact():
                return
            time.sleep(0.1)
        raise RuntimeError("魔兽城宝座在已验证位置等待后仍未找到猫")

    def chase(self, entry):
        self.tracking_cat = True
        if entry.get("chase_mode") == "snake_head":
            self.chase_snake_head()
            return
        if entry.get("chase_mode") == "hot_spring":
            self.chase_hot_spring()
            return
        if entry.get("chase_mode") == "beast_castle_throne":
            self.chase_beast_castle_throne()
            return
        previous = None
        last_step = None
        last_road = None
        missing = stalled = 0
        close_misses = 0
        map_key = compact(entry.get("road_map", entry["location"]))
        search_points = list(self.search_points.get(map_key, [])) if map_key in self.maps else []
        for step_index in range(self.max_steps):
            self.check()
            if self.interact():
                return
            try:
                name, position, targets, road = self.locate(
                    entry, previous, last_step[0] if last_step else None, bool(search_points))
            except DiaryOpened:
                return
            if previous is not None and last_step:
                dx, dy = DIRECTIONS[last_step[0]]
                displacement = (position[0] - previous[0]) * dx + (position[1] - previous[1]) * dy
                stalled = stalled + 1 if displacement < 3 else 0
                if stalled >= 3:
                    raise RuntimeError(f"连续三步没有预期位移，可能撞墙或路口未对齐：{name} {position}")
            searching = not targets and bool(search_points)
            if not targets:
                # 角色环与羽毛重叠时地图模板会漏识别，但场景内仍可交互。
                if self.interact():
                    return
                if searching:
                    # 仅沿实际标定道路检查遮挡点或已实走的未显示支路；不是找到猫的证据。
                    targets = [search_points[0]]
                    LOG.warning("CatDiary %s 暂未识别羽毛，沿已确认道路检查 %s", name, targets[0])
                else:
                    missing += 1
                    if missing >= 4:
                        raise RuntimeError(f"{name} 连续四帧没有日记图例；可能位于其他楼层/区域")
                    previous, last_step = position, None
                    continue
            missing = 0
            paths = []
            # 同一张区域图的道路不会随猫和角色移动。优先复用已经走出预期
            # 位移的道路，防止角色环遮住路口时改走另一条绕路、离开后又折返。
            # 旧道路无法规划或实际移动受阻时再使用本帧；猫的位置仍取本帧。
            candidates = []
            if last_road is not None and stalled == 0:
                candidates.append(last_road)
            candidates.append(road)
            for candidate in candidates:
                for target in targets:
                    try:
                        paths.append((len(candidate.path(position, target)), target))
                    except RuntimeError:
                        continue
                if paths:
                    road = candidate
                    break
            if not paths:
                raise RuntimeError(f"当前区域图上无法规划到猫的连续道路：{name}，角色 {position}，图例 {targets}")
            target = min(paths)[1]
            next_step = road.step(position, target)
            if next_step is None:
                # 展开/关闭地图期间猫还会移动，关闭后必须重新确认刚出现的交互按钮。
                if self.interact():
                    return
                if searching:
                    search_points.pop(0)
                    previous, last_step = position, None
                    continue
                # 停步期间猫可能刚好折返。再读新位置，不能沿旧目标盲补一步，
                # 也不能把到达羽毛坐标当成交互成功。
                close_misses += 1
                if close_misses >= 3:
                    raise RuntimeError("已接近日记图例但未发现交互按钮")
                previous, last_step = position, None
                continue
            close_misses = 0
            direction, duration = next_step
            dx, dy = DIRECTIONS[direction]
            # 蛇首的纵向换道要求短促划动；实机 600ms 不进入，150ms 才到达
            # 中层。只覆盖已实测地点的纵向输入，位置仍由下一次观测确认。
            if dy:
                duration = entry.get("vertical_swipe_ms", duration)
            LOG.warning("CatDiary 追踪 %s 第%s步：%s -> %s，%s %sms", name, step_index + 1, position, target, direction, duration)
            walk_road(self, road, target, direction, duration, moving=not searching)
            previous, last_step, last_road = position, next_step, road
        raise RuntimeError("单个地点超过寻猫步数上限")

    def run(self):
        state = self.read_diary()
        for _ in range(24):
            self.check()
            active = [target for target in state.targets if target is not None]
            if not active:
                return
            # 每次重新读取全部条目，不能用旧队列或“已访问地点”集合跳过刷新。
            entry = next(e for e in self.catalog if e["id"] == active[0])
            self.close_diary()
            self.teleport(entry)
            self.chase(entry)
            current = self.read_diary()
            verify_change(state, current)
            state = current
        raise RuntimeError("本轮日记超过 24 次交互上限，检查是否跨过刷新周期")


class CatDiary(CustomAction):
    def run(self, context, argv):
        try:
            params = json.loads(argv.custom_action_param)
            if not isinstance(params, dict):
                raise ValueError("猫咪日记参数必须为对象")
            minutes = params.get("max_minutes", 45)
            steps = params.get("max_steps", 240)
            if type(minutes) is not int or not 5 <= minutes <= 120:
                raise ValueError("运行上限必须为 5～120 分钟的整数")
            if type(steps) is not int or not 10 <= steps <= 600:
                raise ValueError("寻猫步数上限必须为 10～600 的整数")
            CatDiaryRunner(context, minutes, steps).run()
            return True
        except (ValueError, TypeError, KeyError, RuntimeError) as exc:
            LOG.error("CatDiary 失败：%s", exc)
            return False
        except Exception:
            LOG.exception("CatDiary 未预期异常")
            return False


def register(resource):
    return resource.register_custom_action("CatDiary", CatDiary())
