"""自动同步子开关（#3）的约束判断测试。"""

from __future__ import annotations

from igsync.scheduler import (
    evaluate_auto_sync,
    normalize_interval_hours,
)


def base(**overrides):
    params = dict(
        auto_sync=True,
        auto_wifi_only=False,
        auto_charging_only=False,
        auto_interval_hours=24,
        on_unmetered=True,
        charging=True,
        hours_since_last=None,
        manual=False,
    )
    params.update(overrides)
    return params


def test_auto_sync_off_blocks_everything_but_manual():
    d = evaluate_auto_sync(**base(auto_sync=False, hours_since_last=None))
    assert d.allowed is False
    assert "未开启" in d.reason

    d = evaluate_auto_sync(**base(auto_sync=False, manual=True))
    assert d.allowed is True


def test_wifi_only_blocks_cellular():
    d = evaluate_auto_sync(**base(auto_wifi_only=True, on_unmetered=False))
    assert d.allowed is False
    assert "Wi-Fi" in d.reason

    d = evaluate_auto_sync(**base(auto_wifi_only=True, on_unmetered=True))
    assert d.allowed is True


def test_wifi_only_still_applies_to_manual():
    """手动同步也别在流量下偷跑 —— Wi-Fi 约束是花用户的钱。"""

    d = evaluate_auto_sync(
        **base(auto_wifi_only=True, on_unmetered=False, manual=True)
    )
    assert d.allowed is False


def test_charging_only_blocks_but_manual_overrides():
    d = evaluate_auto_sync(**base(auto_charging_only=True, charging=False))
    assert d.allowed is False
    assert "充电" in d.reason

    # 手动同步无视仅充电
    d = evaluate_auto_sync(
        **base(auto_charging_only=True, charging=False, manual=True)
    )
    assert d.allowed is True


def test_interval_enforced():
    d = evaluate_auto_sync(**base(auto_interval_hours=6, hours_since_last=2.0))
    assert d.allowed is False
    assert "6 小时" in d.reason

    d = evaluate_auto_sync(**base(auto_interval_hours=6, hours_since_last=6.5))
    assert d.allowed is True

    # 从未同步过 → 允许
    d = evaluate_auto_sync(**base(auto_interval_hours=24, hours_since_last=None))
    assert d.allowed is True


def test_interval_choices():
    assert normalize_interval_hours(6) == 6
    assert normalize_interval_hours("12") == 12
    assert normalize_interval_hours(24) == 24
    assert normalize_interval_hours(7) == 24
    assert normalize_interval_hours("junk") == 24
    assert normalize_interval_hours(None) == 24
