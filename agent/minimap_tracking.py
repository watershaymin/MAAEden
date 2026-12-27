"""小地图上运动中的角色环与羽毛。单帧只为闭环提供候选，不判定到达。"""

from functools import lru_cache
import math
from pathlib import Path

import cv2
import numpy as np


_angles = np.arange(16) * (math.pi / 8)
_SPOKES = np.column_stack((np.cos(_angles), np.sin(_angles)))
_RADII = np.array([-.5, .5, 1.5])[:, None, None]
_NEIGHBORS = np.indices((9, 9)).reshape(2, -1).T - 4
_PROBES = np.rint(np.arange(1, 9)[:, None, None] * _SPOKES).astype(int)


def ring_candidates(mini):
    """暗金内孔和同心亮环，返回小地图局部圆心与内孔半径。

    箭头、出口和任务菱形可能连在外环上。只量内孔，在内孔边缘外取样，
    不对移动机位做帧差。静态图例也有圆孔，不能跳过色差和圆周检查。
    """
    mask = cv2.threshold(mini[:, :, 2], 159, 255, cv2.THRESH_BINARY)[1]
    contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    rings = []
    for contour in contours:
        _, _, w, h = cv2.boundingRect(contour)
        if not (4 <= w <= 16 and 4 <= h <= 16 and .65 < w / h < 1.4):
            continue
        if cv2.contourArea(contour, oriented=True) < 8:
            continue
        m = cv2.moments(contour)
        x, y = m['m10'] / m['m00'], m['m01'] / m['m00']
        ix, iy = round(x), round(y)
        if not (10 <= ix < mini.shape[1]-10 and 10 <= iy < mini.shape[0]-10):
            continue
        b, g, r = map(int, mini[iy, ix])
        if not (80 <= r < 160 and 10 < r-g < 48 and g-b > 12):
            continue
        radius = (w+h) / 4
        points = np.rint((x, y) + _SPOKES * (radius + _RADII)).astype(int)
        b, g, r = mini[points[..., 1], points[..., 0]].astype(np.int16).transpose(2, 0, 1)
        bright = (r >= 178) & (g >= 155) & (g-b >= 14) & (r-g >= -3) & (r-g < 44)
        if bright.any(axis=0).sum() >= 13 and np.median(g.max(axis=0)) >= 181:
            rings.append((x, y, radius))
    return rings


def occluded_ring(mini, previous):
    """追踪中仅补一帧被箭头等切开的内孔。上一帧只限定搜索窗，圆心必须重新量得。"""
    centers = np.rint(previous).astype(int) + _NEIGHBORS
    x, y = centers.T
    h, w = mini.shape[:2]
    centers = centers[(x >= 8) & (x < w-8) & (y >= 8) & (y < h-8)]
    if not len(centers):
        return None
    probes = centers[:, None, None] + _PROBES
    b, g, r = mini[probes[..., 1], probes[..., 0]].astype(np.int16).transpose(3, 0, 1, 2)
    inside = np.median(g[:, :2], axis=1)
    gold = (r >= 175) & (g >= 153) & (g-b >= 14) & (r-g >= -3) & (r-g < 50)
    rim = np.where(gold[:, 2:], g[:, 2:], 0)
    # 半径 4～7px，各方向容许 1px 抗锯齿误差。至少 13 条金色弧，
    # 其中 11 条必须同时有从暗内孔到亮外圈的径向对比。
    shell = np.maximum(np.maximum(rim[:, 2:], rim[:, 1:-1]), rim[:, :-2])
    contrast = shell - inside[:, None, :]
    valid = ((shell > 0).sum(axis=2) >= 13) & ((contrast >= 35).sum(axis=2) >= 11)
    valid &= np.median(inside, axis=1)[:, None] < 155
    if not valid.any():
        return None
    scores = np.where(valid, np.clip(contrast, -15, 115).sum(axis=2), -1).max(axis=1)
    peaks = centers[scores >= scores.max() * .96]
    point = tuple(map(float, peaks.mean(axis=0)))
    if np.ptp(peaks, axis=0).max() > 3 or math.dist(point, previous) > 3.5:
        return None
    return point


def stationary_rings(images, factor):
    """静止机位下独立复核脉动内孔，单个静止黄孔或一闪而过的羽毛无效。"""
    groups = []
    for image in images:
        if factor == 2:
            image = cv2.resize(image, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
        for ring in ring_candidates(image):
            for group in groups:
                if math.dist(group[0][:2], ring[:2]) < 2:
                    group.append(ring)
                    break
            else:
                groups.append([ring])
    for group in groups:
        if len(group) >= max(3, math.ceil(len(images) * .6)) and np.ptp([r[2] for r in group]) >= 1:
            yield tuple(np.median(group, axis=0)[:2] * factor + (factor-1) / 2)


@lru_cache(maxsize=1)
def feather_template():
    # 开发目录和运行包共用 Pipeline 的实机图例。第三方布局缺图时仍可走原识别。
    root = Path(__file__).resolve().parents[1]
    for folder in (root / 'resource', root / 'assets/resource'):
        path = folder / 'image/CatDiary/Marker.png'
        if path.is_file():
            template = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            if template is not None:
                return cv2.resize(template, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
    return None


def feather_signal(image):
    b, g, _ = cv2.split(image)
    return cv2.min(cv2.subtract(g, b), cv2.subtract(g, 120))


def feather_hints(mini):
    """从羽毛本身的金色笔画提取路面投影，不依赖图标背后的圆形底板。

    候选仅供相邻帧确认与配准遮罩使用。图标被裁切、笔画太少或
    只有金色圆环时不给出方向。
    """
    b, g, r = cv2.split(mini)
    ink = (cv2.inRange(mini, (108, 190, 200), (157, 235, 251))
           & cv2.inRange(cv2.subtract(g, b), 58, 104)
           & cv2.inRange(cv2.subtract(r, g), 6, 24))
    if cv2.countNonZero(ink) < 40:
        return []
    template = feather_template()
    if template is None:
        return []
    h, w = template.shape[:2]
    if mini.shape[0] < h or mini.shape[1] < w:
        return []
    scores = cv2.matchTemplate(feather_signal(mini), feather_signal(template), cv2.TM_CCOEFF_NORMED)
    peaks = (scores >= .69) & (scores == cv2.dilate(scores, np.ones((11, 11), np.uint8)))
    return [(int(x) + w/2, int(y) + h/2 + 9) for y, x in zip(*np.where(peaks))
            if cv2.countNonZero(ink[y:y+h, x:x+w]) >= 40]


def button_regions(frame):
    """白羽毛的倾斜方向、尺寸和棕色底板只用于缩小 CatDiaryInteract 搜索范围。"""
    scene = frame[100:580]
    white = cv2.inRange(scene, (228, 228, 228), (255, 255, 255))
    contours, _ = cv2.findContours(white, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    regions = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (9 <= w <= 44 and 9 <= h <= 48 and .65 < w / h < 1.2):
            continue
        m = cv2.moments(contour)
        spread = math.sqrt(max(0., m['mu20'] * m['mu02']))
        if not (.25*w*h <= m['m00'] <= .8*w*h and -.64*spread < m['mu11'] < -.35*spread):
            continue
        b, g, r = cv2.split(scene[y:y+h, x:x+w])
        brown = cv2.inRange(cv2.subtract(r, b), 40, 180) & cv2.inRange(cv2.subtract(r, g), 10, 120)
        if cv2.countNonZero(brown) < w*h*.2:
            continue
        left, top = max(0, x-20), max(0, y-20)
        height = min(480, y+h+20)-top
        if height >= 43:
            regions.append([left, top+100, min(1280, x+w+20)-left, height])
    return sorted(regions, key=lambda box: box[2] * box[3], reverse=True)
