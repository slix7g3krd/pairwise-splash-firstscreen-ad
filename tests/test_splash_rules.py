"""针对用户反馈的六条规则与流水线函数的行为测试。

用 FakeClock 替代真实单调时钟，保证所有时间相关断言都是确定的。
"""

import pytest

from mobile.splash import (
    AdDescriptor,
    EventType,
    SplashConfig,
    SplashState,
    apply_event,
    audit_splash,
    build_splash,
    determinism_splash,
    fallback_splash,
    load_splash,
    metrics_splash,
    render_splash,
    replay_splash,
    spl_frequency_cap,
    spl_landing_fallback,
    spl_offline_timeout,
    spl_resource_ready,
    spl_skip_immediate,
    spl_timing_real,
    validate_splash,
    RealTimer,
)


class FakeClock:
    """以毫秒为单位推进的假单调时钟。"""

    def __init__(self, start_ms: int = 0) -> None:
        self._t = start_ms / 1000.0

    def monotonic(self) -> float:
        return self._t

    def advance(self, ms: int) -> None:
        self._t += ms / 1000.0


# ---------------------------------------------------------------------------
# 规则 1：停留按资源就绪（不再固定停 8 秒）
# ---------------------------------------------------------------------------


def test_rule1_wait_until_resources_ready_instead_of_fixed_8s():
    cfg = SplashConfig(min_display_ms=500, ready_timeout_ms=3000)

    # 资源没就绪且未超时：继续等待，不能进首页
    d = spl_resource_ready(ready=False, elapsed_ms=100, config=cfg)
    assert d.proceed is False and d.reason == "waiting_resources"

    # 资源已就绪但最短展示未满足：再等一会儿，不提前也不死等
    d = spl_resource_ready(ready=True, elapsed_ms=100, config=cfg)
    assert d.proceed is False and d.reason == "waiting_min_display"

    # 资源就绪且满足最短展示：立即进入首页，耗时远小于旧的固定 8 秒
    d = spl_resource_ready(ready=True, elapsed_ms=600, config=cfg)
    assert d.proceed is True and d.reason == "resource_ready"
    assert d.elapsed_ms == 600


def test_rule1_timeout_forces_enter_home():
    cfg = SplashConfig(ready_timeout_ms=3000)
    d = spl_resource_ready(ready=False, elapsed_ms=3000, config=cfg)
    assert d.proceed is True and d.timed_out is True
    assert d.reason == "ready_timeout_enter_home"


def test_rule1_elapsed_measured_from_real_clock():
    clock = FakeClock()
    state = SplashState(online=True, started_at_ms=0)
    d = spl_resource_ready(state, ready=True, config=SplashConfig(), clock=clock)
    assert d.elapsed_ms == 0 and d.proceed is False
    clock.advance(600)
    d = spl_resource_ready(state, ready=True, config=SplashConfig(), clock=clock)
    assert d.elapsed_ms == 600 and d.proceed is True


# ---------------------------------------------------------------------------
# 规则 2：跳过按立即生效
# ---------------------------------------------------------------------------


def test_rule2_skip_dismisses_immediately():
    state = SplashState(shown=True, shown_at_ms=1000)
    d = spl_skip_immediate(state, now_ms_value=1800)
    assert d.effective is True and d.dismissed is True
    assert d.real_display_ms == 800  # 真实展示时长，而非完整广告时长


def test_rule2_ad_show_after_skip_is_ignored():
    state = SplashState(started_at_ms=0)
    apply_event(state, {"type": EventType.SKIP, "ts_ms": 500})
    apply_event(state, {"type": EventType.AD_SHOW, "ts_ms": 600})
    assert state.skipped is True
    assert state.shown is False and state.show_count == 0

    # 跳过后渲染视图直接是首页
    view = render_splash(state)
    assert view.view == "home" and view.visible is False


# ---------------------------------------------------------------------------
# 规则 3：无网按超时降级（不再无限转圈）
# ---------------------------------------------------------------------------


def test_rule3_offline_spinner_bounded_by_timeout():
    cfg = SplashConfig(offline_timeout_ms=3000)

    online = spl_offline_timeout(SplashState(online=True), elapsed_ms=10, config=cfg)
    assert online.degrade is False and online.offline is False

    waiting = spl_offline_timeout(SplashState(online=False), elapsed_ms=500, config=cfg)
    assert waiting.degrade is False and waiting.fallback == "waiting"

    timed_out = spl_offline_timeout(SplashState(online=False), elapsed_ms=3000, config=cfg)
    assert timed_out.degrade is True
    assert timed_out.fallback == "native_home"
    assert timed_out.user_message  # 必须给用户明确提示，不能静默


def test_rule3_load_splash_offline_uses_fallback_directly():
    result = load_splash(
        SplashState(online=False),
        config=SplashConfig(),
        ad_payload={"ad_id": "a1", "url": "https://ads.example/lp"},
    )
    assert result.ad.fallback is True
    assert result.source == "offline_fallback"


# ---------------------------------------------------------------------------
# 规则 4：展示按频次控制（回前台不重复播）
# ---------------------------------------------------------------------------


def test_rule4_foreground_return_blocked_by_frequency_cap():
    cfg = SplashConfig(cap_window_ms=300_000, max_shows_per_window=1)
    state = SplashState(show_count=1, window_started_at_ms=0)

    # 同窗口内从后台回前台：不允许再展示
    d = spl_frequency_cap(state, now_ms_value=60_000, config=cfg)
    assert d.can_show is False and d.reason.startswith("cap_reached")


def test_rule4_cap_resets_after_window():
    cfg = SplashConfig(cap_window_ms=300_000, max_shows_per_window=1)
    state = SplashState(show_count=1, window_started_at_ms=0)

    d = spl_frequency_cap(state, now_ms_value=300_000, config=cfg)
    assert d.can_show is True and d.show_count == 0


def test_rule4_enter_foreground_does_not_increment_show_count():
    state = SplashState(show_count=0)
    apply_event(state, {"type": EventType.ENTER_FOREGROUND, "ts_ms": 1000})
    assert state.show_count == 0 and state.entered_foreground_at_ms == 1000


# ---------------------------------------------------------------------------
# 规则 5：落地按失败兜底
# ---------------------------------------------------------------------------


def test_rule5_landing_error_has_fallback_and_prompt():
    d = spl_landing_fallback(
        SplashState(landing_url="https://ads.example/lp", landing_error="timeout"),
        config=SplashConfig(fallback_url="app://home/feed"),
    )
    assert d.ok is False and d.fallback_used is True
    assert d.fallback_url == "app://home/feed"
    assert d.retry_visible is True and d.user_message


def test_rule5_landing_without_url_also_falls_back():
    d = spl_landing_fallback(SplashState())
    assert d.fallback_used is True and d.error == "no_landing_url"


def test_rule5_landing_success_passes_through():
    d = spl_landing_fallback(url="https://ads.example/lp", error=None)
    assert d.ok is True and d.fallback_used is False


# ---------------------------------------------------------------------------
# 规则 6：计时按真实耗时（不写死固定值）
# ---------------------------------------------------------------------------


def test_rule6_timing_uses_elapsed_window():
    d = spl_timing_real(start_ms=100, end_ms=350)
    assert d.elapsed_ms == 250 and d.source == "monotonic_window"
    assert d.remaining(300) == 50


def test_rule6_timing_uses_real_timer_with_injected_clock():
    clock = FakeClock()
    timer = RealTimer(clock.monotonic)
    clock.advance(800)
    d = spl_timing_real(timer=timer)
    assert d.elapsed_ms == 800
    # 同样的推进量再测一次，结果随真实时钟变化，而不是固定的 8000
    clock.advance(200)
    assert spl_timing_real(timer=timer).elapsed_ms == 1000


def test_rule6_skip_display_duration_is_real_elapsed():
    # 广告 5 秒，但用户 0.8 秒就跳过：指标按真实 800ms 计
    events = [
        {"type": EventType.AD_SHOW, "ts_ms": 1000},
        {"type": EventType.SKIP, "ts_ms": 1800},
    ]
    metrics = metrics_splash(events=events)
    assert metrics.real_display_ms == 800
    assert metrics.show_count == 1 and metrics.skip_count == 1


# ---------------------------------------------------------------------------
# 流水线函数
# ---------------------------------------------------------------------------


def test_build_render_and_fallback_pipeline():
    cfg = SplashConfig()
    state = build_splash(
        ad=AdDescriptor(ad_id="a1", url="u", image_url="i", duration_ms=2000),
        events=[{"type": EventType.AD_SHOW, "ts_ms": 0}],
        config=cfg,
        clock=FakeClock(0).monotonic,
    )
    assert state.ad_loaded is True and state.show_count == 1
    assert state.shown_at_ms == 0
    view = render_splash(state, now_ms_value=500, config=cfg)
    assert view.view == "ad_splash" and view.countdown_ms == 1500
    fb = fallback_splash("no_ad", config=cfg)
    assert fb.fallback is True and fb.reason == "no_ad"


def test_validate_rejects_invalid_config():
    assert validate_splash(SplashConfig()).valid is True
    bad = validate_splash(SplashConfig(max_shows_per_window=0, ready_timeout_ms=10,
                                       min_display_ms=500))
    assert bad.valid is False and bad.errors


def test_audit_flags_skip_violation_and_frequency_violation():
    clean = audit_splash(events=[
        {"type": EventType.APP_START, "ts_ms": 0},
        {"type": EventType.AD_SHOW, "ts_ms": 100},
        {"type": EventType.SKIP, "ts_ms": 500},
    ])
    assert clean.compliant is True

    violated = audit_splash(events=[
        {"type": EventType.SKIP, "ts_ms": 100},
        {"type": EventType.AD_SHOW, "ts_ms": 200},
    ])
    assert violated.compliant is False
    assert any("skip_not_honored" in v for v in violated.violations)


def test_replay_reproduces_final_state_deterministically():
    raw_events = [
        {"type": EventType.APP_START, "ts_ms": 0},
        {"type": EventType.RESOURCE_READY, "ts_ms": 320},
        {"type": EventType.AD_SHOW, "ts_ms": 350},
        {"type": EventType.SKIP, "ts_ms": 900},
    ]
    r1 = replay_splash(events=raw_events)
    r2 = replay_splash(events=raw_events)
    assert r1.steps == 4 and r1.report.compliant is True
    assert r1.final_state.show_count == 1 and r1.final_state.skipped is True

    det = determinism_splash(payload=SplashConfig())
    assert det.deterministic is True
    # 两次回放的最终状态完全一致
    assert r1.final_state == r2.final_state


def test_metrics_count_landing_and_offline_events():
    metrics = metrics_splash(events=[
        {"type": EventType.OFFLINE, "ts_ms": 0},
        {"type": EventType.LANDING_CLICK, "ts_ms": 100},
        {"type": EventType.LANDING_ERROR, "ts_ms": 800},
    ])
    assert metrics.offline_event_count == 1
    assert metrics.click_count == 1
    assert metrics.landing_error_count == 1
    assert metrics.event_count == 3
