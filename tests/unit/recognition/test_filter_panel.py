"""筛选面板识别（`core/recognition/tasks/filter_panel.py`）的测试。

用例直接跑在实机截图上（`screenshot/` 目录，本地才有，CI 中跳过）：

| 截图 | 面板 | 已选芯片 | 筛选结果 |
| --- | --- | --- | --- |
| 170003 | 开 | 敏捷、力量、攻击 | 80 |
| 170020 | 开 | 主力 | 15 |
| 170033 | 开 | 主力 | 264 |
| 170049 | 开 | 敏捷、生命 | 24 |
| 171030 | 开 | 物理伤害 | 139 |
| 171117 | 开 | 暴击率 | 171 |
| 134606 / 134954 / 135005 | 开 | 无（未勾选） | 无徽标 |
| 165844 / 165916 / 170102 / 170150 | 关 | — | — |
"""

import dataclasses
from pathlib import Path

import cv2
import numpy as np
import pytest

from endfield_essence_recognizer.core.recognition.tasks.filter_panel import (
    Chip,
    CountReading,
    DigitMatch,
    DigitTemplateSet,
    FilterPanelRecognizer,
    FilterPanelState,
    normalize_glyph,
)

SHOTS = Path(__file__).resolve().parents[3] / "screenshot"

pytestmark = [
    pytest.mark.skip_in_ci,
    pytest.mark.skipif(not SHOTS.is_dir(), reason="缺少 screenshot/ 实机截图目录"),
]

#: 截图 → 期望的筛选结果数字
EXPECTED_COUNTS = {
    "屏幕截图 2026-12-13 170003.png": 80,
    "屏幕截图 2026-12-13 170020.png": 15,
    "屏幕截图 2026-12-13 170033.png": 264,
    "屏幕截图 2026-12-13 170049.png": 24,
    "屏幕截图 2026-12-13 171030.png": 139,
    "屏幕截图 2026-12-13 171117.png": 171,
    "屏幕截图 2026-12-13 183451.png": 308,
    "屏幕截图 2026-12-13 202736.png": 297,
}

#: 截图 → 期望的选中芯片下标（行优先，0-4 为「能力值」分区）
EXPECTED_SELECTED = {
    "屏幕截图 2026-12-13 170003.png": [0, 1, 5],
    "屏幕截图 2026-12-13 170020.png": [4],
    "屏幕截图 2026-12-13 170033.png": [4],
    "屏幕截图 2026-12-13 170049.png": [0, 6],
    "屏幕截图 2026-12-13 171030.png": [7],
    "屏幕截图 2026-12-13 171117.png": [12],
    "屏幕截图 2026-12-13 183451.png": [1],
    "屏幕截图 2026-12-13 202736.png": [0],
}

#: 未勾选任何筛选项的面板截图（没有「筛选结果」徽标）
UNSELECTED_PANELS = [
    "屏幕截图 2026-12-13 134606.png",
    "屏幕截图 2026-12-13 134954.png",
    "屏幕截图 2026-12-13 135005.png",
]

#: 面板未打开的截图
CLOSED_PANELS = [
    "屏幕截图 2026-12-13 165844.png",
    "屏幕截图 2026-12-13 165916.png",
    "屏幕截图 2026-12-13 170102.png",
    "屏幕截图 2026-12-13 170150.png",
]


def imread_unicode(path: Path):
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


@pytest.fixture(scope="module")
def recognizer() -> FilterPanelRecognizer:
    return FilterPanelRecognizer(templates=DigitTemplateSet.load())


def load(name: str):
    path = SHOTS / name
    if not path.exists():
        pytest.skip(f"缺少截图 {name}")
    image = imread_unicode(path)
    if image is None:
        pytest.skip(f"无法读取截图 {name}")
    return image


# ── 数字模板 ──────────────────────────────────────────────────


def test_digit_templates_cover_all_ten_digits(recognizer):
    templates = recognizer._templates
    assert templates is not None
    assert templates.digits == list("0123456789")


def test_normalize_glyph_stretches_to_fixed_canvas():
    """归一化是非等比拉伸：不同宽度的字形都被填满同一块画布。

    这一点必须在测试里钉死——早先"保持长宽比 + 居中填充"的实现会让同一个
    数字因为 1~2 像素的宽度抖动而缩放到不同比例，`0`、`8` 的相关系数从
    0.97 掉到 0.75，实测导致「308」读不出来。
    """
    narrow = np.full((17, 6), 255, dtype=np.uint8)
    wide = np.full((17, 13), 255, dtype=np.uint8)

    narrow_norm = normalize_glyph(narrow)
    wide_norm = normalize_glyph(wide)

    assert narrow_norm.shape == wide_norm.shape == (20, 16)
    # 都填满整块画布，没有任何填充边
    assert (narrow_norm > 0).sum() == (wide_norm > 0).sum() == 20 * 16


def _ring(width: int, height: int = 17) -> np.ndarray:
    """造一个"0"式的空心环，用来模拟数字字形。"""
    canvas = np.zeros((height, width), dtype=np.uint8)
    canvas[1:-1, 1:-1] = 255
    canvas[4:-4, 4:-4] = 0
    return canvas


def test_width_jitter_does_not_break_matching():
    """同形状、不同宽度（±1px）的两个字形，归一化后应几乎完全重合。"""
    narrow = normalize_glyph(_ring(12))
    wide = normalize_glyph(_ring(13))

    score = float(cv2.matchTemplate(narrow, wide, cv2.TM_CCOEFF_NORMED)[0][0])

    assert score > 0.95


def test_normalize_glyph_handles_empty_input():
    assert normalize_glyph(np.zeros((0, 0), dtype=np.uint8)).shape == (20, 16)


def test_digit_match_dataclass_is_frozen():
    match = DigitMatch(digit="8", score=0.99)
    assert match.digit == "8"
    with pytest.raises(dataclasses.FrozenInstanceError):
        match.digit = "9"  # type: ignore[misc]


def test_read_count_detailed_reports_missing_save_button(recognizer):
    blank = np.zeros((1200, 1920, 3), dtype=np.uint8)

    reading = recognizer.read_count_detailed(blank, save_center=None)

    assert reading.value is None
    assert "保存按钮" in reading.reason
    assert reading.digits == ""


def test_count_reading_digits_marks_unknown_glyphs():
    reading = CountReading(
        value=None,
        reason="test",
        matches=(DigitMatch(digit="3", score=0.9), DigitMatch(digit=None, score=0.7)),
    )

    assert reading.digits == "3?"


# ── 端到端：面板状态 ──────────────────────────────────────────


@pytest.mark.parametrize("name", list(EXPECTED_COUNTS))
def test_panel_is_open_and_count_matches(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)

    assert state.open is True
    assert state.count == EXPECTED_COUNTS[name]
    assert state.count_reason == ""


@pytest.mark.parametrize("name", list(EXPECTED_SELECTED))
def test_selected_chips_match(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)

    selected = [i for i, chip in enumerate(state.chips) if chip.selected]
    assert selected == EXPECTED_SELECTED[name]


@pytest.mark.parametrize("name", list(EXPECTED_COUNTS))
def test_default_recognizer_loads_digit_templates(name):
    """不显式传模板时也要能读数量（默认构造曾是"永远无模板"）。"""
    recognizer = FilterPanelRecognizer()
    image = load(name)
    state = recognizer.inspect(image)

    assert state.count == EXPECTED_COUNTS[name]
    assert state.count_reason == ""


@pytest.mark.parametrize("name", UNSELECTED_PANELS)
def test_panel_open_without_selection_has_no_count(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)

    assert state.open is True
    assert state.chips
    assert state.selected_chips == ()
    assert state.count is None
    # 没有任何勾选项时游戏根本不显示「筛选结果」徽标，属于"没有数量可读"，
    # 而不是"字形认不出"——两者必须能从 count_reason 区分。
    assert state.count_reason == "徽标带内未切出数字字形"


@pytest.mark.parametrize("name", CLOSED_PANELS)
def test_panel_closed_detection(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)

    assert state.open is False
    assert state.count is None
    assert state.count_reason == "面板未打开"


# ── 几何 ──────────────────────────────────────────────────────


@pytest.mark.parametrize("name", list(EXPECTED_COUNTS))
def test_chip_grid_geometry_is_consistent(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)
    rows = state.rows

    assert len(state.chips) >= 10
    # 每行最多 3 个芯片，且同一行内芯片高度一致
    for row in rows:
        assert 1 <= len(row) <= 3
        heights = {chip.h for chip in row}
        assert max(heights) - min(heights) <= 2
    # 列位置在行间保持一致（横向对齐）；允许 ±3px 的像素级抖动
    clusters: list[list[int]] = []
    for x in sorted({chip.x for row in rows for chip in row}):
        if clusters and x - clusters[-1][-1] <= 3:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    assert len(clusters) == 3


#: 打开后列表仍停在顶部的截图（170049 已被滚动过，单独校验）
AT_TOP_SHOTS = [
    name for name in EXPECTED_COUNTS if "170049" not in name
]

#: 列表被滚动过的截图：首行只剩 2 项，此时不应把前 5 个当作「能力值」
SCROLLED_SHOTS = ["屏幕截图 2026-12-13 170049.png"]


@pytest.mark.parametrize("name", AT_TOP_SHOTS)
def test_panel_is_at_top_and_primary_chips_are_five(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)

    assert state.at_top is True
    primaries = state.primary_chips
    assert len(primaries) == 5
    # 前 3 个在上一行，后 2 个在下一行
    assert primaries[0].y < primaries[3].y


@pytest.mark.parametrize("name", SCROLLED_SHOTS)
def test_scrolled_panel_refuses_primary_chips(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)

    assert state.at_top is False
    assert state.primary_chips == ()
    # 即便滚动了，仍然能正确读出数量与勾选态
    assert state.count == EXPECTED_COUNTS[name]


@pytest.mark.parametrize("name", list(EXPECTED_COUNTS))
def test_save_and_reset_buttons_are_located(recognizer, name):
    image = load(name)
    state = recognizer.inspect(image)

    assert state.save_center is not None
    assert state.reset_center is not None
    # 重置在保存左侧、同一水平线上
    assert state.reset_center[0] < state.save_center[0]
    assert abs(state.reset_center[1] - state.save_center[1]) <= 10


# ── 纯逻辑：状态对象 ──────────────────────────────────────────


def _chip(x: int, y: int, w: int = 400, h: int = 53, selected: bool = False) -> Chip:
    return Chip(x=x, y=y, w=w, h=h, selected=selected)


def test_rows_groups_by_y():
    state = FilterPanelState(
        open=True,
        chips=(
            _chip(351, 420),
            _chip(760, 420),
            _chip(1169, 421),
            _chip(351, 485),
            _chip(760, 485),
        ),
    )

    rows = state.rows
    assert len(rows) == 2
    assert len(rows[0]) == 3
    assert len(rows[1]) == 2
    assert state.at_top is True
    assert len(state.primary_chips) == 5


def test_scrolled_panel_is_not_at_top():
    state = FilterPanelState(
        open=True,
        chips=(
            _chip(351, 400),
            _chip(760, 400),
            _chip(1169, 400),
            _chip(351, 465),
            _chip(760, 465),
            _chip(1169, 465),
        ),
    )

    assert state.at_top is False
    assert state.primary_chips == ()


def test_selected_chips_property():
    state = FilterPanelState(
        open=True,
        chips=(_chip(0, 0, selected=True), _chip(500, 0), _chip(1000, 0, selected=True)),
    )

    assert [c.x for c in state.selected_chips] == [0, 1000]


def test_empty_state_is_closed():
    state = FilterPanelState(open=False)

    assert state.chips == ()
    assert state.count is None
    assert state.at_top is False
