"""Auto-sync scheduling decisions for the #3 switches.

The switches are constraints, not timers: WorkManager decides *when* a run is
due and this module decides *whether* it may actually run. Keeping the policy
here means the same rules apply to the periodic worker, the boot receiver and
a manual 「同步一次」 tap, and that the rules are unit-testable without a device.

Nothing here talks to Android directly — network and battery state are passed
in, so a test can drive every combination.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The interval choices offered in the UI.
INTERVAL_CHOICES = (6, 12, 24)


@dataclass(frozen=True)
class SyncDecision:
    """Outcome of evaluating the auto-sync constraints."""

    allowed: bool
    reason: str


def evaluate_auto_sync(
    *,
    auto_sync: bool,
    auto_wifi_only: bool,
    auto_charging_only: bool,
    auto_interval_hours: int,
    on_unmetered: bool,
    charging: bool,
    hours_since_last: float | None,
    manual: bool = False,
) -> SyncDecision:
    """Decide whether an automatic (or manual) sync run is allowed.

    ``manual`` is the 「同步一次」 tap: it ignores the charging constraint
    (the user asked for it now) but still respects Wi-Fi when the user
    explicitly opted into Wi-Fi-only, since that one is about metered data
    cost and a manual tap should not burn mobile data behind their back.
    """

    if not auto_sync and not manual:
        return SyncDecision(False, "自动同步未开启")

    if auto_wifi_only and not on_unmetered:
        return SyncDecision(False, "当前不是 Wi-Fi，已按「仅 Wi-Fi」跳过")

    # 手动同步无视「仅充电」：用户明确要求现在跑
    if auto_charging_only and not charging and not manual:
        return SyncDecision(False, "未在充电，已按「仅充电」跳过")

    if manual:
        return SyncDecision(True, "手动同步")

    if hours_since_last is not None:
        if hours_since_last < float(auto_interval_hours):
            remain = float(auto_interval_hours) - hours_since_last
            return SyncDecision(
                False,
                f"距上次同步不足 {auto_interval_hours} 小时（还差 {remain:.1f} 小时）",
            )

    return SyncDecision(True, "满足自动同步条件")


def normalize_interval_hours(value: object) -> int:
    """Coerce an interval to one of 6 / 12 / 24, defaulting to 24."""

    try:
        iv = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 24
    return iv if iv in INTERVAL_CHOICES else 24
