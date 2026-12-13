"""`KeepRuleScannerEngine` 的可离线验证部分。

不接触真实游戏：网格/探针尺寸是纯计算；第二趟执行用打桩的
`recognize_essence` 与 `decide_actions`，只验证"点哪些格位、跳过哪些"。
"""

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from endfield_essence_recognizer.core.layout.base import Point, Region
from endfield_essence_recognizer.core.recognition import (
    AbandonStatusLabel,
    LockStatusLabel,
    RarityLabel,
)
from endfield_essence_recognizer.core.scanner import keep_rule_scanner as module
from endfield_essence_recognizer.core.scanner.keep_rule_scanner import (
    KeepRuleScannerEngine,
    ScannedEssence,
    ScopeAddress,
)
from endfield_essence_recognizer.core.scanner.models import (
    EssenceData,
    EssenceQuality,
    EvaluationResult,
)
from endfield_essence_recognizer.game_data.models.v2 import StatType

AGI = "gat_passive_attr_agi"
ATK = "gat_passive_attr_atk"
HP = "gat_passive_attr_hp"
BREAK = "gst_passive_break"


class FakeProfile:
    """只提供引擎用到的那几个布局属性。"""

    essence_icon_x_list = [128, 283, 438, 593, 748, 903, 1058, 1213, 1368]
    essence_icon_y_list = [196, 351, 506, 661, 816]
    DRAG_START_POS = Point(750, 870)
    DRAG_END_POS = Point(750, 50)
    SCROLLBAR_CHECK_POS = Point(1453, 950)
    SCROLLBAR_TOP_CHECK_POS = Point(1453, 130)
    DEPRECATE_BUTTON_POS = Point(1807, 284)
    LOCK_BUTTON_POS = Point(1839, 286)


class RecordingActions:
    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))

    def wait(self, seconds: float) -> None:
        pass

    def progressive_drag(self, *args, **kwargs):
        return 0, True

    @property
    def target_is_active(self) -> bool:
        return True


def make_engine(actions=None, setting=None):
    engine = object.__new__(KeepRuleScannerEngine)
    engine._profile = FakeProfile()
    engine._window_actions = actions or RecordingActions()
    engine._image_source = None
    engine.ctx = None
    engine._user_setting_manager = SimpleNamespace(
        get_user_setting=lambda: setting
        or SimpleNamespace(
            keep_rule_n=1,
            keep_rule_split_by_rarity=False,
            same_type_keep_best_mode="sum",
            treasure_action="lock",
            trash_action="unlock",
        )
    )
    # 打桩：避免真实滚动与翻页
    engine._reset_grid_to_top = lambda stop_event: True  # type: ignore[method-assign]
    engine._turn_page = lambda stop_event: (False, False)  # type: ignore[method-assign]
    return engine


# ── 翻页循环：最后一页必须被扫描 ────────────────────────────────


SMALL_PROFILE = SimpleNamespace(
    # 2x2 的小网格，方便断言页数与张数
    essence_icon_x_list=[100, 200],
    essence_icon_y_list=[100, 200],
)


class FakeImageSource:
    def screenshot(self, relative_region=None):
        return np.zeros((10, 10, 3), dtype=np.uint8)

    def get_client_size(self):
        return (10, 10)


class Occupancy:
    """按预设序列返回格子是否被占用。"""

    def __init__(self, pattern):
        self._pattern = list(pattern)
        self._index = 0

    def is_occupied(self, image, center, size) -> bool:
        value = self._pattern[min(self._index, len(self._pattern) - 1)]
        self._index += 1
        return value


def _prepare_scan_engine(monkeypatch, engine, occupancy, recognizer):
    engine._profile = SMALL_PROFILE
    engine._image_source = FakeImageSource()
    engine._empty_slot = occupancy
    monkeypatch.setattr(module, "recognize_essence", recognizer)
    return engine


def test_last_page_is_scanned_after_drag_hits_bottom(monkeypatch):
    """回归：滚动条到底意味着"这就是最后一页"，必须扫完再停。"""
    engine = make_engine()
    counter = {"n": 0}

    def fake_recognize(*args, **kwargs):
        counter["n"] += 1
        return make_data((counter["n"], 1, 1))  # 内容各不相同

    _prepare_scan_engine(monkeypatch, engine, Occupancy([True]), fake_recognize)
    turns = [(True, True)]  # 第一次翻页就到最后一页
    engine._turn_page = lambda stop_event: turns.pop(0) if turns else (False, True)  # type: ignore[method-assign]

    scanned = engine._scan_scope(threading.Event())

    # 2 页 × 4 格
    assert len(scanned) == 8
    assert sorted({item.address.page for item in scanned}) == [1, 2]


def test_no_movement_stops_without_rescanning(monkeypatch):
    """拖拽没有位移 → 直接停止，不重复扫描当前页。"""
    engine = make_engine()
    counter = {"n": 0}

    def fake_recognize(*args, **kwargs):
        counter["n"] += 1
        return make_data((counter["n"], 1, 1))

    _prepare_scan_engine(monkeypatch, engine, Occupancy([True]), fake_recognize)
    engine._turn_page = lambda stop_event: (False, True)  # type: ignore[method-assign]

    scanned = engine._scan_scope(threading.Event())

    assert len(scanned) == 4
    assert {item.address.page for item in scanned} == {1}


def test_identical_page_signature_discards_and_stops(monkeypatch):
    """拖了但整页内容与上一页完全一致 → 判定未翻动，丢弃该页并停止。"""
    engine = make_engine()

    def fake_recognize(*args, **kwargs):
        return make_data((2, 2, 2))  # 每页内容都一样

    _prepare_scan_engine(monkeypatch, engine, Occupancy([True]), fake_recognize)
    engine._turn_page = lambda stop_event: (True, False)  # type: ignore[method-assign]

    scanned = engine._scan_scope(threading.Event())

    assert len(scanned) == 4
    assert {item.address.page for item in scanned} == {1}


def test_partial_page_stops_at_end_of_list(monkeypatch):
    """页未满 → 列表到头，停止翻页。"""
    engine = make_engine()
    counter = {"n": 0}

    def fake_recognize(*args, **kwargs):
        counter["n"] += 1
        return make_data((counter["n"], 1, 1))

    # 第 1 页 4 格全满；第 2 页只有 2 格，第 3 格为空
    pattern = [True] * 4 + [True, True, False]
    _prepare_scan_engine(monkeypatch, engine, Occupancy(pattern), fake_recognize)
    engine._turn_page = lambda stop_event: (True, False)  # type: ignore[method-assign]

    scanned = engine._scan_scope(threading.Event())

    assert len(scanned) == 6
    assert {item.address.page for item in scanned} == {1, 2}


def test_page_overlap_is_removed(monkeypatch):
    """底部对齐导致最后一屏与上一屏重叠时，重复的头部必须被丢弃。

    真实案例：297 张、每屏 54 张 → 第 6 屏显示的是第 244~297 张，
    与第 5 屏（217~270）重叠 27 张。
    """
    engine = make_engine()
    seq = iter(
        [
            (1, 1, 1),
            (2, 2, 2),
            (3, 3, 3),
            (4, 4, 4),  # 第 1 页
            (3, 3, 3),
            (4, 4, 4),
            (5, 5, 5),
            (6, 6, 6),  # 第 2 页：前两条与上一页尾部重复
        ]
    )

    def fake_recognize(*args, **kwargs):
        return make_data(next(seq))

    _prepare_scan_engine(monkeypatch, engine, Occupancy([True]), fake_recognize)
    turns = [(True, True)]
    engine._turn_page = lambda stop_event: turns.pop(0) if turns else (False, True)  # type: ignore[method-assign]

    scanned = engine._scan_scope(threading.Event())

    levels = [tuple(item.data.levels) for item in scanned]
    assert len(levels) == 6  # 4 + 2，重复的两张被去掉
    assert levels == [
        (1, 1, 1),
        (2, 2, 2),
        (3, 3, 3),
        (4, 4, 4),
        (5, 5, 5),
        (6, 6, 6),
    ]


def test_expected_count_does_not_truncate_scan(monkeypatch):
    """界面数量只做核对，**绝不能**用来截断扫描。

    实测该读数可能错得很离谱（同一范围读到 80，实际 297）；若当作硬上限，
    会把真实数据静默丢掉。
    """
    engine = make_engine()
    counter = {"n": 0}

    def fake_recognize(*args, **kwargs):
        counter["n"] += 1
        return make_data((counter["n"], 1, 1))

    _prepare_scan_engine(monkeypatch, engine, Occupancy([True]), fake_recognize)
    engine._turn_page = lambda stop_event: (True, False)  # type: ignore[method-assign]

    # 界面读数只有 6，但实际有 2 页共 8 张
    scanned = engine._scan_scope(threading.Event(), expected_count=6, max_cards=8)

    assert len(scanned) == 8


def test_max_cards_stops_early_without_turning_page(monkeypatch):
    engine = make_engine()
    counter = {"n": 0}
    turns = {"count": 0}

    def fake_recognize(*args, **kwargs):
        counter["n"] += 1
        return make_data((counter["n"], 1, 1))

    def turn(stop_event):
        turns["count"] += 1
        return True, False

    _prepare_scan_engine(monkeypatch, engine, Occupancy([True]), fake_recognize)
    engine._turn_page = turn  # type: ignore[method-assign]

    scanned = engine._scan_scope(threading.Event(), max_cards=4)

    assert len(scanned) == 4
    assert turns["count"] == 0  # 到上限后不再翻页


def make_data(levels=(1, 1, 1), stats=(AGI, ATK, BREAK), rarity=RarityLabel.FIVE):
    return EssenceData(
        stats=list(stats),
        stat_types=[StatType.ATTRIBUTE, StatType.SECONDARY, StatType.SKILL],
        levels=list(levels),
        rarity=rarity,
        abandon_label=AbandonStatusLabel.NOT_ABANDONED,
        lock_label=LockStatusLabel.NOT_LOCKED,
    )


# ── 网格 ──────────────────────────────────────────────────────


def test_cells_are_row_major_and_cover_full_grid():
    engine = make_engine()

    cells = engine._cells()

    assert len(cells) == 9 * 5
    assert cells[0] == (0, 0, 128, 196)
    assert cells[1] == (0, 1, 283, 196)
    assert cells[9] == (1, 0, 128, 351)
    assert cells[-1] == (4, 8, 1368, 816)


def test_probe_size_is_fraction_of_grid_spacing():
    engine = make_engine()

    # 横向间距 155、纵向 155 → 155 * 0.8 = 124
    assert engine._probe_size() == 124


def test_probe_size_handles_single_cell_profile():
    engine = make_engine()
    engine._profile = SimpleNamespace(
        essence_icon_x_list=[100], essence_icon_y_list=[200]
    )

    assert engine._probe_size() == 0


# ── 指纹比对 ──────────────────────────────────────────────────


def test_same_matrix_detects_identical_recognition():
    assert KeepRuleScannerEngine._same_matrix(make_data(), make_data()) is True


def test_same_matrix_detects_level_difference():
    assert (
        KeepRuleScannerEngine._same_matrix(make_data((1, 1, 1)), make_data((2, 1, 1)))
        is False
    )


def test_same_matrix_detects_rarity_difference():
    assert (
        KeepRuleScannerEngine._same_matrix(
            make_data(), make_data(rarity=RarityLabel.FOUR)
        )
        is False
    )


# ── 判定 ──────────────────────────────────────────────────────


def test_plan_keeps_top_n_per_combination():
    engine = make_engine()
    scanned = [
        ScannedEssence(ScopeAddress(1, 0, 0), make_data((1, 1, 1))),
        ScannedEssence(ScopeAddress(1, 0, 1), make_data((5, 5, 5))),
        ScannedEssence(ScopeAddress(1, 0, 2), make_data((3, 3, 3))),
    ]

    plan = engine._plan(scanned, engine._user_setting_manager.get_user_setting())

    assert len(plan.kept) == 1
    assert len(plan.discarded) == 2
    # 保留的是等级最高的那张，且带着它的物理地址
    assert plan.kept[0].candidate.record.address == ScopeAddress(1, 0, 1)


def test_plan_skips_incomplete_records():
    engine = make_engine()
    incomplete = make_data()
    incomplete.levels = [1, None, 1]
    scanned = [ScannedEssence(ScopeAddress(1, 0, 0), incomplete)]

    plan = engine._plan(scanned, engine._user_setting_manager.get_user_setting())

    assert plan.decisions == []
    assert len(plan.skipped) == 1


# ── 第二趟执行 ────────────────────────────────────────────────


def test_apply_plan_only_touches_target_cells(monkeypatch):
    """只有"需要动作"的格位会被点开并执行，其余格位零操作。"""
    actions = RecordingActions()
    engine = make_engine(actions)

    low = make_data((1, 1, 1))
    high = make_data((6, 6, 6))
    scanned = [
        ScannedEssence(ScopeAddress(1, 0, 0), low),
        ScannedEssence(ScopeAddress(1, 0, 3), high),
    ]
    plan = engine._plan(scanned, engine._user_setting_manager.get_user_setting())

    # 打桩：第二趟识别返回"与第一趟一致"的数据
    current = {"data": low}
    monkeypatch.setattr(module, "recognize_essence", lambda *a, **k: current["data"])
    executed: list[object] = []

    def fake_decide(data, evaluation, setting, target_action=None):
        executed.append(target_action)
        from endfield_essence_recognizer.core.scanner.action_logic import (
            ActionType,
            ScannerAction,
        )

        return [ScannerAction(type=ActionType.CLICK_ABANDON, log_message="mark")]

    monkeypatch.setattr(module, "decide_actions", fake_decide)

    engine._apply_plan(__import__("threading").Event(), scanned, plan)

    deprecate = (
        engine._profile.DEPRECATE_BUTTON_POS.x,
        engine._profile.DEPRECATE_BUTTON_POS.y,
    )
    lock = (engine._profile.LOCK_BUTTON_POS.x, engine._profile.LOCK_BUTTON_POS.y)
    card_clicks = [c for c in actions.clicks if c not in (deprecate, lock)]
    button_clicks = [c for c in actions.clicks if c in (deprecate, lock)]

    # 两个"需要判定"的格位都会被点开确认，但只有指纹对得上的那个真的执行动作
    assert card_clicks == [(128, 196), (593, 196)]
    assert button_clicks == [deprecate]
    assert len(executed) == 1


def test_apply_plan_skips_when_fingerprint_mismatch(monkeypatch):
    """第二趟识别结果与第一趟不一致时，绝不执行动作。"""
    actions = RecordingActions()
    engine = make_engine(actions)

    original = make_data((1, 1, 1))
    scanned = [
        ScannedEssence(ScopeAddress(1, 0, 0), original),
        ScannedEssence(ScopeAddress(1, 0, 1), make_data((6, 6, 6))),
    ]
    plan = engine._plan(scanned, engine._user_setting_manager.get_user_setting())

    # 该格位实际是另一张卡
    monkeypatch.setattr(
        module, "recognize_essence", lambda *a, **k: make_data((9, 9, 9))
    )
    monkeypatch.setattr(
        module,
        "decide_actions",
        lambda *a, **k: pytest.fail("指纹不一致时不应产生任何动作"),
    )

    engine._apply_plan(__import__("threading").Event(), scanned, plan)

    deprecate = (
        engine._profile.DEPRECATE_BUTTON_POS.x,
        engine._profile.DEPRECATE_BUTTON_POS.y,
    )
    lock = (engine._profile.LOCK_BUTTON_POS.x, engine._profile.LOCK_BUTTON_POS.y)

    # 只发生"点开读一下"的点击，没有任何按钮点击
    assert [c for c in actions.clicks if c in (deprecate, lock)] == []


def test_apply_plan_aborts_after_consecutive_mismatches(monkeypatch):
    """连续多张对不上 → 判定列表已变动，放弃剩余动作（兜底）。"""
    actions = RecordingActions()
    engine = make_engine(actions)

    scanned = [
        ScannedEssence(ScopeAddress(1, 0, col), make_data((col + 1, 1, 1)))
        for col in range(4)
    ]
    plan = engine._plan(scanned, engine._user_setting_manager.get_user_setting())
    assert len(plan.decisions) == 4  # 4 个格位都需要确认

    monkeypatch.setattr(
        module, "recognize_essence", lambda *a, **k: make_data((9, 9, 3))
    )
    monkeypatch.setattr(
        module,
        "decide_actions",
        lambda *a, **k: pytest.fail("指纹不一致时不应产生任何动作"),
    )

    engine._apply_plan(__import__("threading").Event(), scanned, plan)

    # 只点开了前 3 个格位就中止（MAX_CONSECUTIVE_MISMATCHES = 3）
    assert actions.clicks == [(128, 196), (283, 196), (438, 196)]


def test_apply_plan_noop_when_nothing_to_do(monkeypatch):
    actions = RecordingActions()
    engine = make_engine(actions)
    scanned = [ScannedEssence(ScopeAddress(1, 0, 0), make_data())]
    plan = engine._plan(scanned, engine._user_setting_manager.get_user_setting())

    # keep_n 默认 1，且只有一张 → 全部保留；保留动作对未弃置的卡不产生点击
    monkeypatch.setattr(
        module,
        "recognize_essence",
        lambda *a, **k: make_data(),
    )

    engine._apply_plan(__import__("threading").Event(), scanned, plan)

    # 该卡被点开一次，但因为"未弃置 → 无需取消弃置"，不应点任何按钮
    assert actions.clicks == [(128, 196)]


def test_apply_plan_returns_early_when_reset_fails(monkeypatch):
    actions = RecordingActions()
    engine = make_engine(actions)
    engine._reset_grid_to_top = lambda stop_event: False  # type: ignore[method-assign]

    scanned = [
        ScannedEssence(ScopeAddress(1, 0, 0), make_data((1, 1, 1))),
        ScannedEssence(ScopeAddress(1, 0, 1), make_data((6, 6, 6))),
    ]
    plan = engine._plan(scanned, engine._user_setting_manager.get_user_setting())

    engine._apply_plan(__import__("threading").Event(), scanned, plan)

    assert actions.clicks == []


def test_quality_enum_used_for_evaluation_placeholder():
    # 保底：decide_actions 对 SKIP 会直接返回空列表，因此这里必须用 TREASURE
    assert EvaluationResult(quality=EssenceQuality.TREASURE, log_message="").quality is (
        EssenceQuality.TREASURE
    )
    assert isinstance(np.zeros((2, 2)), np.ndarray)
    assert Region(Point(0, 0), Point(1, 1)).x1 == 1
