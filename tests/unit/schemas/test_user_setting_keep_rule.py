"""`KEEP_RULE` 模式相关设置的默认值与 v11 → v12 迁移测试。"""

import pytest
from pydantic import ValidationError

from endfield_essence_recognizer.schemas.user_setting import (
    ScanMode,
    UserSetting,
)


def test_version_bumped_to_12():
    assert UserSetting._VERSION == 12
    assert UserSetting().version == 12


def test_keep_rule_defaults_are_off():
    setting = UserSetting()

    assert setting.scan_mode is ScanMode.LEGACY
    assert setting.keep_rule_n == 2
    assert setting.keep_rule_split_by_rarity is False
    assert setting.keep_rule_use_filter_scope is True


def test_keep_n_accepts_one_and_two():
    assert UserSetting(keep_rule_n=1).keep_rule_n == 1
    assert UserSetting(keep_rule_n=2).keep_rule_n == 2


@pytest.mark.parametrize("n", [0, -1, 3])
def test_keep_n_rejects_out_of_range(n):
    with pytest.raises(ValidationError):
        UserSetting(keep_rule_n=n)


def test_scan_mode_accepts_both_values():
    assert UserSetting(scan_mode="keep_rule").scan_mode is ScanMode.KEEP_RULE
    assert UserSetting(scan_mode=ScanMode.LEGACY).scan_mode is ScanMode.LEGACY


def test_migration_from_v11_adds_defaults():
    old_data = {"version": 11}

    migrated = UserSetting.migrate_from_old_version(old_data)

    assert migrated.version == 12
    assert migrated.scan_mode is ScanMode.LEGACY
    assert migrated.keep_rule_n == 2
    assert migrated.keep_rule_split_by_rarity is False
    assert migrated.keep_rule_use_filter_scope is True


def test_migration_from_v11_preserves_existing_values():
    old_data = {
        "version": 11,
        "treasure_action": "unlock",
        "redundant_cleanup_enabled": True,
    }

    migrated = UserSetting.migrate_from_old_version(old_data)

    assert migrated.version == 12
    assert migrated.redundant_cleanup_enabled is True


def test_migration_from_v11_keeps_explicit_keep_rule_values():
    old_data = {
        "version": 11,
        "scan_mode": "keep_rule",
        "keep_rule_n": 2,
    }

    migrated = UserSetting.migrate_from_old_version(old_data)

    assert migrated.scan_mode is ScanMode.KEEP_RULE
    assert migrated.keep_rule_n == 2
