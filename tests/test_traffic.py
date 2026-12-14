import pytest

from ragsim.config import SpikeCfg, TrafficCfg
from ragsim.traffic import DAY_S, RateFunction


def test_weekday_volume_matches_calibration():
    cfg = TrafficCfg(days=1, sessions_per_user_per_day=2.0)
    rate = RateFunction(cfg, users=1000)
    assert rate.expected_count(0, DAY_S) == pytest.approx(2000, rel=0.01)


def test_weekend_factor_applied():
    cfg = TrafficCfg(days=7, start_weekday=0, weekend_factor=0.5)
    rate = RateFunction(cfg, users=100)
    monday = rate.expected_count(0, DAY_S)
    saturday = rate.expected_count(5 * DAY_S, 6 * DAY_S)
    assert saturday == pytest.approx(monday * 0.5, rel=0.01)


def test_spike_multiplies_rate_only_inside_window():
    cfg = TrafficCfg(spikes=[SpikeCfg(at_hour=10, duration_min=30, multiplier=4)])
    rate = RateFunction(cfg, users=100)
    no_spike = RateFunction(TrafficCfg(), users=100)
    inside = 10 * 3600 + 600
    assert rate(inside) == pytest.approx(no_spike(inside) * 4)
    assert rate(11 * 3600) == pytest.approx(no_spike(11 * 3600))


def test_hourly_profile_shapes_rate():
    rate = RateFunction(TrafficCfg(), users=1000)
    assert rate(10 * 3600) > 10 * rate(3 * 3600)


def test_hourly_interpolation_is_continuous():
    rate = RateFunction(TrafficCfg(), users=1000)
    for h in range(24):
        left, right = rate(h * 3600 - 1e-6) if h else rate(DAY_S - 1e-6), rate(h * 3600)
        assert abs(left - right) / max(right, 1e-9) < 1e-3
