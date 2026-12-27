"""在已配准的横路上持续按住方向，按当前画面的实际位移刹车。"""

import logging
import math
import time

from maa.define import MaaAdbInputMethodEnum, MaaAdbScreencapMethodEnum

from minimap_navigation import LocalizationLost, MINI_ROI, crop, project_point
from minimap_tracking import feather_hints, occluded_ring, ring_candidates


LOG = logging.getLogger(__name__)


def horizontal_limit(road, start, target, sign):
    """取路径上第一段同向平路的尽头。路宽内的小折线不延长到下一条横路。"""
    path = road.path(start, target)
    origin = end = path[0]
    if math.dist(start, origin) > 10:
        return start[0]
    slopes = getattr(road, 'slope_mask', None)
    for x, y in path:
        if abs(y - origin[1]) > 8 or (x - end[0]) * sign < 0:
            break
        if slopes is not None and slopes[y, x]:
            break
        end = (x, y)
    return end[0]


class MovingTarget:
    """在同一条横路上关联羽毛。两次独立投影一致后才能改变松手点。"""

    def __init__(self, target, sign, limit):
        self.target = target
        self.lane_y = target[1]
        self.sign = sign
        self.limit = limit
        self.pending = None
        self.seen = None

    def update(self, road, position, points, now):
        if len(points) != 1:
            self.pending = None
            return
        point = points[0]
        if abs(point[1]-self.lane_y) > 7 or abs(point[0]-self.target[0]) > 36:
            self.pending = None
            return
        previous, self.pending = self.pending, (point, now)
        if previous is None or now-previous[1] > .25 or math.dist(previous[0], point) > 7:
            return
        try:
            # 目标仍在已核实的终点附近时复用本段，避免每帧重复搜索全图。
            limit = self.limit if abs(point[0]-self.limit) <= 3 else horizontal_limit(
                road, position, point, self.sign)
        except RuntimeError:
            return  # 未能在原道路确认，不能往更远处追。
        if (point[0]-position[0])*self.sign <= 0:
            self.limit = position[0]
        elif abs(limit-point[0]) <= 6:
            self.limit = limit
        else:
            return
        self.target, self.seen = point, now


def motion_observation(session, frame, tracking):
    """每帧独立配准。人物、羽毛和地图必须来自同一截图。"""
    mini = crop(frame, MINI_ROI)
    rings = ring_candidates(mini)
    center = rings[0][:2] if len(rings) == 1 else None
    if not rings and session.motion_ring is not None:
        center = occluded_ring(mini, session.motion_ring)
    if center is None:
        raise LocalizationLost(f'移动中内孔候选 {len(rings)}')
    x, y = center
    hints = feather_hints(mini)
    session.atlas.excluded = hints
    result = session.atlas.register(frame, (x + MINI_ROI[0], y + MINI_ROI[1]))
    # 补测不产生下一帧的先验，连续缺失和多解都必须松手。
    session.motion_ring = center if rings else None
    position = tuple(a-b for a, b in zip(result.position, session.offset))
    points = [project_point(result, hint, session.offset) for hint in hints] if tracking else []
    return position, points


def supports_hold(controller):
    # 仅启用已实测的 MuMu 快速截图与分离触点。普通 adb shell 仍用有界 Swipe。
    try:
        info = controller.info
        return bool(info['type'] == 'adb' and info['config']['extras']['mumu']['enable']
                    and info['input_methods'] & MaaAdbInputMethodEnum.EmulatorExtras
                    and info['screencap_methods'] & MaaAdbScreencapMethodEnum.EmulatorExtras)
    except (AttributeError, RuntimeError, KeyError, TypeError):
        return False


def hold_horizontal(session, road, target, direction, *, moving=False):
    """返回是否已接管这一步。按下后不补发 Swipe，抬起后由原任务复测位置、处理战斗或交互。"""
    if (direction not in ('left', 'right') or session.observation is None or session.full_map_mode
            or session.observation.transform is None
            or time.monotonic() - session.last_calibration >= 42):
        return False
    runner = session.runner
    runner.check()
    if not supports_hold(getattr(runner.context.tasker, 'controller', None)):
        return False
    sign = 1 if direction == 'right' else -1
    start = session.position
    if road is None:
        # 巴尔沃基和月度巡路使用实走路点。差分网格被遮断时保留这些路线原有的短滑。
        road = session.road
        try:
            limit = horizontal_limit(road, start, target, sign)
        except RuntimeError:
            return False
    else:
        limit = horizontal_limit(road, start, target, sign)
    if (limit-start[0])*sign < 26:
        return False
    # 伊杜依斯双向实测松手后还会前移约 7～9px。按当前地图比例换算，
    # 只决定何时松手，不把这段距离加进角色坐标。
    matrix = session.observation.transform
    brake = 5 * math.hypot(matrix[0][0], matrix[1][0])
    chase = moving and abs(limit-target[0]) <= 6 and abs(target[1]-start[1]) <= 18
    track = MovingTarget(target, sign, limit) if chase else None
    # 长时间的 OCR 或全图校准后，先核实当前机位。移动期间菜单会隐藏。
    before = runner.frame()
    if not runner.reco('StartUpWorldReady', before) or runner.motion_interrupted(before):
        return True  # 先让原任务恢复画面或交互，不得在未知页面回退滑动。
    session.motion_ring = None
    try:
        initial, points = motion_observation(session, before, chase)
    except LocalizationLost:
        return False
    if math.dist(initial, start) > 7:
        raise LocalizationLost('横移前小地图与已确认位置不一致')
    now = time.monotonic()
    if track:
        track.update(road, initial, points, now)
    last, last_time = initial, now
    progress_time, progress = now, 0.
    updates = target_updates = 0
    reason = '时限'
    runner.check()
    try:
        # 5.12.3 独立 Agent 中再次访问 tasker/controller 会使旧代理失效。
        # 各次触控须就地取当前控制器，不能跨截图、识别或 check 缓存引用。
        if not runner.context.tasker.controller.post_touch_down(200, 450).wait().succeeded:
            raise RuntimeError('持续横移按下失败')
        time.sleep(.035)  # 游戏先建立触点，再移动到方向区。
        runner.check()
        if not runner.context.tasker.controller.post_touch_move(200 + sign*180, 450).wait().succeeded:
            raise RuntimeError('持续横移拖动失败')
        started = time.monotonic()
        # 约 240px 的实测长路需 5 秒多。仅在每帧均有位置证据时连续走，
        # 仍须在 45 秒身份复查前释放。未见近处猫时缩短按住时间。
        until = min(started + 6.5, session.last_calibration + 45)
        while time.monotonic() < until:
            frame = runner.frame()
            if runner.motion_interrupted(frame):
                reason = '场景变化或交互'
                break
            try:
                position, points = motion_observation(session, frame, chase)
            except LocalizationLost as exc:
                reason = str(exc)
                break
            now = time.monotonic()
            delta = (position[0]-last[0])*sign
            distance = (position[0]-start[0])*sign
            if (now-last_time > .25 or delta < -4 or delta > 5+85*(now-last_time)
                    or abs(position[1]-start[1]) > 8 or distance < -4):
                reason = '画面延迟或位移异常'
                break
            last, last_time = position, now
            updates += 1
            if updates >= 2:
                # 仅约束松手后的下一次独立测量，不能拿移动中的帧确认到达。
                session.motion_anchor = position
            if distance >= progress + 3:
                progress_time, progress = now, distance
            if now-progress_time > .55:
                reason = '没有持续位移'
                break
            if track:
                track.update(road, position, points, now)
                limit = track.limit
                if track.seen == now:
                    target_updates += 1
                if track.seen is not None and now-track.seen > .35:
                    reason = '羽毛暂失'
                    break
                if track.seen is None and now-started >= 2.8:
                    reason = '重新查找羽毛'
                    break
            if (limit-position[0])*sign <= brake:
                reason = '接近目标或路口'
                break
    finally:
        session.motion_ring = None
        # 停止/超时/识别异常也必须释放原触点。此处不能走会提前 check 的 action。
        if not runner.context.tasker.controller.post_touch_up().wait().succeeded:
            raise RuntimeError('持续横移抬起失败，停止导航')
    runner.check()
    LOG.warning('MiniMap hold %s %s updates=%s target_updates=%s elapsed=%.3f start=%s last=%s limit=%.1f reason=%s',
                session.map_name, direction, updates, target_updates, time.monotonic()-started,
                start, last, limit, reason)
    return True
