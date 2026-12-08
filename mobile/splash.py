"""启动闪屏与开屏广告。

用户反馈的六个问题与修复规则、入口函数的对应关系：

1. 闪屏固定停留 8 秒才进首页  -> 停留按资源就绪 -> :func:`spl_resource_ready`
2. 点了“跳过”仍然跳转广告     -> 跳过按立即生效 -> :func:`spl_skip_immediate`
3. 无网时启动一直转圈          -> 无网按超时降级 -> :func:`spl_offline_timeout`
4. 后台切前台又播一次开屏广告  -> 展示按频次控制 -> :func:`spl_frequency_cap`
5. 广告落地页加载失败无提示    -> 落地按失败兜底 -> :func:`spl_landing_fallback`
6. 计时按固定值而非真实耗时    -> 计时按真实耗时 -> :func:`spl_timing_real`

模块只依赖标准库。所有读取当前时间的地方都支持注入时钟（``clock`` 参数），
默认使用 :func:`time.monotonic`，因此规则可以在测试中被确定性地验证。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field, fields, replace
from enum import Enum
from typing import Any, Callable, Mapping, Sequence


# ---------------------------------------------------------------------------
# 基础类型
# ---------------------------------------------------------------------------


class EventType(str, Enum):
    """闪屏生命周期里可能发生的事件。"""

    APP_START = "app_start"
    RESOURCE_READY = "resource_ready"
    ONLINE = "online"
    OFFLINE = "offline"
    AD_LOAD_START = "ad_load_start"
    AD_LOADED = "ad_loaded"
    AD_LOAD_FAILED = "ad_load_failed"
    AD_SHOW = "ad_show"
    SKIP = "skip"
    ENTER_FOREGROUND = "enter_foreground"
    LANDING_CLICK = "landing_click"
    LANDING_ERROR = "landing_error"
    LANDING_LOADED = "landing_loaded"


@dataclass(frozen=True)
class SplashConfig:
    """闪屏/开屏广告的可调参数，单位均为毫秒。"""

    # 资源再快也要保证的最短品牌展示时长，避免闪屏一闪而过
    min_display_ms: int = 500
    # 等资源就绪的最长时间，超过后不再死等，直接进首页
    ready_timeout_ms: int = 3000
    # 无网时转圈的最长时间，超过后超时降级
    offline_timeout_ms: int = 3000
    # 频次控制窗口
    cap_window_ms: int = 5 * 60 * 1000
    # 一个窗口内最多展示几次开屏广告（回前台不再重复播）
    max_shows_per_window: int = 1
    # 落地页加载超时时间
    landing_timeout_ms: int = 5000
    # 落地页失败后的兜底地址（原生首页）
    fallback_url: str = "app://home/feed"


@dataclass(frozen=True)
class Event:
    """一个不可变的生命周期事件，``ts_ms`` 为单调时钟毫秒时间戳。"""

    type: str
    ts_ms: int = 0
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class SplashState:
    """闪屏运行状态，由事件经 :func:`apply_event` 归约得到。"""

    online: bool = True
    started_at_ms: int | None = None
    resource_ready: bool = False
    ready_at_ms: int | None = None
    ad_loaded: bool = False
    ad: Mapping[str, Any] | None = None
    shown: bool = False
    shown_at_ms: int | None = None
    skipped: bool = False
    skip_at_ms: int | None = None
    show_count: int = 0
    window_started_at_ms: int | None = None
    entered_foreground_at_ms: int | None = None
    landing_url: str | None = None
    landing_error: str | None = None
    events: list[Mapping[str, Any]] = field(default_factory=list)


_STATE_FIELDS = {f.name for f in fields(SplashState)}


def _event_type(value: Any) -> str:
    """把事件类型归一化为字符串值。

    注意 Python 3.11+ 下 ``str(StrEnum 成员)`` 会返回 ``"EventType.X"``
    而不是 ``"x"``，因此不能直接 ``str()``。
    """
    if isinstance(value, EventType):
        return value.value
    if isinstance(value, Enum):
        return str(value.value)
    return str(value)


@dataclass(frozen=True)
class AdDescriptor:
    """一条开屏广告（或兜底闪屏）的描述。"""

    ad_id: str | None
    url: str | None
    image_url: str | None
    duration_ms: int
    fallback: bool = False
    reason: str | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "AdDescriptor":
        return cls(
            ad_id=payload.get("ad_id"),
            url=payload.get("url"),
            image_url=payload.get("image_url"),
            duration_ms=int(payload.get("duration_ms", 0) or 0),
            fallback=bool(payload.get("fallback", False)),
            reason=payload.get("reason"),
        )

    @classmethod
    def fallback_page(cls, reason: str, config: SplashConfig) -> "AdDescriptor":
        return cls(
            ad_id=None,
            url=None,
            image_url=None,
            duration_ms=config.min_display_ms,
            fallback=True,
            reason=reason,
        )


# ---------------------------------------------------------------------------
# 时钟工具：规则 6 的基石——一切耗时都从真实时钟测量，不写死
# ---------------------------------------------------------------------------


class RealTimer:
    """真实耗时计时器，读取单调时钟；测试时可注入假时钟。"""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._start = self._clock()

    def elapsed_ms(self) -> int:
        return max(0, round((self._clock() - self._start) * 1000.0))


def _clock_fn(clock: Callable[[], float] | None) -> Callable[[], float]:
    if clock is None:
        return time.monotonic
    # 兼容带 monotonic() 方法的假时钟对象
    return clock.monotonic if hasattr(clock, "monotonic") else clock


def now_ms(clock: Callable[[], float] | None = None) -> int:
    return int(_clock_fn(clock)() * 1000.0)


def _elapsed_since(start_ms: int | None, clock: Callable[[], float] | None) -> int:
    if start_ms is None:
        return 0
    return max(0, now_ms(clock) - start_ms)


# ---------------------------------------------------------------------------
# 状态机归约
# ---------------------------------------------------------------------------


def apply_event(state: SplashState, event: Event | Mapping[str, Any],
                config: SplashConfig | None = None) -> SplashState:
    """把一个事件归约到状态上，返回同一个状态对象（便于链式回放）。"""
    cfg = _config(config)
    if isinstance(event, Event):
        ev = event
    elif isinstance(event, Mapping):
        ev = Event(
            type=_event_type(event["type"]),
            ts_ms=int(event.get("ts_ms", 0) or 0),
            payload=dict(event.get("payload") or {}),
        )
    else:
        raise TypeError(f"unsupported event: {event!r}")

    ev_type = _event_type(ev.type)
    state.events.append({"type": ev_type, "ts_ms": ev.ts_ms, "payload": dict(ev.payload)})
    t = ev.ts_ms

    if ev_type == EventType.APP_START:
        state.started_at_ms = t
    elif ev_type == EventType.RESOURCE_READY:
        state.resource_ready = True
        state.ready_at_ms = t
    elif ev_type == EventType.ONLINE:
        state.online = True
    elif ev_type == EventType.OFFLINE:
        state.online = False
    elif ev_type == EventType.AD_LOADED:
        state.ad_loaded = True
        if ev.payload:
            state.ad = dict(ev.payload)
    elif ev_type == EventType.AD_LOAD_FAILED:
        state.ad_loaded = False
    elif ev_type == EventType.SKIP:
        # 规则 2：跳过立即生效，记录首个跳过时刻
        state.skipped = True
        if state.skip_at_ms is None:
            state.skip_at_ms = t
    elif ev_type == EventType.AD_SHOW:
        # 规则 2：已经跳过后，任何迟到的展示请求都必须被忽略
        if state.skipped:
            return state
        # 规则 4：频次窗口滚动重置
        if (state.window_started_at_ms is None
                or t - state.window_started_at_ms >= cfg.cap_window_ms):
            state.window_started_at_ms = t
            state.show_count = 0
        state.show_count += 1
        state.shown = True
        state.shown_at_ms = t
    elif ev_type == EventType.ENTER_FOREGROUND:
        # 只记录回前台时刻；能不能展示交给频次控制判断，不自动加展示次数
        state.entered_foreground_at_ms = t
    elif ev_type == EventType.LANDING_CLICK:
        state.landing_url = ev.payload.get("url")
    elif ev_type == EventType.LANDING_ERROR:
        state.landing_error = str(ev.payload.get("error", "unknown"))
    elif ev_type == EventType.LANDING_LOADED:
        state.landing_error = None
    return state


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _config(config: SplashConfig | Mapping[str, Any] | None) -> SplashConfig:
    if config is None:
        return SplashConfig()
    if isinstance(config, SplashConfig):
        return config
    if isinstance(config, Mapping):
        known = {k: v for k, v in config.items() if k in _STATE_FIELDS or k in {
            f.name for f in fields(SplashConfig)
        }}
        return SplashConfig(**known)
    raise TypeError(f"unsupported config: {config!r}")


def _coerce_state(arg: Any = None, **overrides: Any) -> SplashState:
    """把位置参数归一成 :class:`SplashState`。

    支持：SplashState、映射（只取已知字段）、裸 int（合同测试 ``fn(1)``，
    视为中性初始状态，由各规则函数自行解释）、None。
    """
    if isinstance(arg, SplashState):
        state = replace(arg, events=list(arg.events))
    elif isinstance(arg, Mapping):
        state = SplashState(**{k: v for k, v in arg.items() if k in _STATE_FIELDS})
    else:
        state = SplashState()
    for key, value in overrides.items():
        if key in _STATE_FIELDS and value is not None:
            setattr(state, key, value)
    return state


def _stable_repr(value: Any) -> str:
    """供确定性比对使用的稳定序列化结果。"""
    if hasattr(value, "__dataclass_fields__"):
        value = asdict(value)
    if isinstance(value, Mapping):
        return "{" + ", ".join(
            f"{k!r}: {_stable_repr(value[k])}" for k in sorted(value)
        ) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_stable_repr(v) for v in value) + "]"
    return repr(value)


# ---------------------------------------------------------------------------
# 规则 1：停留按资源就绪
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReadyDecision:
    ready: bool
    elapsed_ms: int
    min_display_ms: int
    timeout_ms: int
    min_display_satisfied: bool
    timed_out: bool
    proceed: bool
    reason: str

    def __bool__(self) -> bool:
        return self.proceed


def spl_resource_ready(*args: Any, ready: bool | None = None,
                       elapsed_ms: int | None = None,
                       config: SplashConfig | Mapping[str, Any] | None = None,
                       clock: Callable[[], float] | None = None,
                       **ctx: Any) -> ReadyDecision:
    """决定闪屏是否可以结束进入首页。

    不再固定停 8 秒：资源就绪且满足最短展示时长即可进入；资源迟迟不就绪，
    到达 ``ready_timeout_ms`` 后也强制进入（超时不挡路）。
    """
    cfg = _config(config)
    state = _coerce_state(args[0] if args else None, **ctx)
    if ready is not None:
        state.resource_ready = bool(ready)
    if elapsed_ms is None:
        elapsed_ms = _elapsed_since(state.started_at_ms, clock)
    elapsed_ms = max(0, int(elapsed_ms))

    min_ok = elapsed_ms >= cfg.min_display_ms
    timed_out = elapsed_ms >= cfg.ready_timeout_ms
    proceed = (state.resource_ready and min_ok) or timed_out

    if timed_out and not state.resource_ready:
        reason = "ready_timeout_enter_home"
    elif state.resource_ready and min_ok:
        reason = "resource_ready"
    elif state.resource_ready:
        reason = "waiting_min_display"
    else:
        reason = "waiting_resources"

    return ReadyDecision(
        ready=state.resource_ready,
        elapsed_ms=elapsed_ms,
        min_display_ms=cfg.min_display_ms,
        timeout_ms=cfg.ready_timeout_ms,
        min_display_satisfied=min_ok,
        timed_out=timed_out,
        proceed=proceed,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# 规则 2：跳过按立即生效
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SkipDecision:
    skipped: bool
    skip_at_ms: int
    dismissed: bool
    effective: bool
    real_display_ms: int

    def __bool__(self) -> bool:
        return self.effective


def spl_skip_immediate(*args: Any, now_ms_value: int | None = None,
                       config: SplashConfig | Mapping[str, Any] | None = None,
                       clock: Callable[[], float] | None = None,
                       **ctx: Any) -> SkipDecision:
    """用户点击跳过：立刻关闭闪屏，跳过之后的展示请求一律失效。"""
    state = _coerce_state(args[0] if args else None, **ctx)
    current = now_ms_value if now_ms_value is not None else now_ms(clock)

    state.skipped = True
    if state.skip_at_ms is None:
        state.skip_at_ms = current

    if state.shown and state.shown_at_ms is not None:
        real_display = max(0, state.skip_at_ms - state.shown_at_ms)
    else:
        real_display = 0

    return SkipDecision(
        skipped=True,
        skip_at_ms=state.skip_at_ms,
        dismissed=True,
        effective=True,
        real_display_ms=real_display,
    )


# ---------------------------------------------------------------------------
# 规则 3：无网按超时降级
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OfflineDecision:
    offline: bool
    elapsed_ms: int
    timeout_ms: int
    timed_out: bool
    degrade: bool
    fallback: str
    user_message: str

    def __bool__(self) -> bool:
        return self.degrade


def spl_offline_timeout(*args: Any, elapsed_ms: int | None = None,
                        config: SplashConfig | Mapping[str, Any] | None = None,
                        clock: Callable[[], float] | None = None,
                        **ctx: Any) -> OfflineDecision:
    """无网时不会无限转圈：超过 ``offline_timeout_ms`` 就降级进原生首页。"""
    cfg = _config(config)
    state = _coerce_state(args[0] if args else None, **ctx)
    if elapsed_ms is None:
        elapsed_ms = _elapsed_since(state.started_at_ms, clock)
    elapsed_ms = max(0, int(elapsed_ms))

    offline = not state.online
    timed_out = offline and elapsed_ms >= cfg.offline_timeout_ms

    if not offline:
        fallback, message = "none", "网络正常"
    elif not timed_out:
        fallback, message = "waiting", "网络连接中…"
    else:
        fallback, message = "native_home", "网络不可用，已为你进入首页"

    return OfflineDecision(
        offline=offline,
        elapsed_ms=elapsed_ms,
        timeout_ms=cfg.offline_timeout_ms,
        timed_out=timed_out,
        degrade=timed_out,
        fallback=fallback,
        user_message=message,
    )


# ---------------------------------------------------------------------------
# 规则 4：展示按频次控制
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FrequencyDecision:
    can_show: bool
    show_count: int
    max_shows: int
    window_ms: int
    now_ms: int
    resets_at_ms: int | None
    reason: str

    def __bool__(self) -> bool:
        return self.can_show


def spl_frequency_cap(*args: Any, now_ms_value: int | None = None,
                      config: SplashConfig | Mapping[str, Any] | None = None,
                      clock: Callable[[], float] | None = None,
                      **ctx: Any) -> FrequencyDecision:
    """频次控制：同一窗口内最多展示 ``max_shows_per_window`` 次。

    后台切前台不会绕过该限制；窗口过期后计数滚动清零，才允许再次展示。
    """
    cfg = _config(config)
    state = _coerce_state(args[0] if args else None, **ctx)
    current = now_ms_value if now_ms_value is not None else now_ms(clock)

    window_start = state.window_started_at_ms
    if window_start is not None and current - window_start >= cfg.cap_window_ms:
        # 窗口已过期，本窗口计数归零
        show_count = 0
        resets_at = window_start + cfg.cap_window_ms
    else:
        show_count = state.show_count
        resets_at = (
            window_start + cfg.cap_window_ms if window_start is not None else None
        )

    can_show = show_count < cfg.max_shows_per_window
    reason = "within_cap" if can_show else "cap_reached_wait_window"

    return FrequencyDecision(
        can_show=can_show,
        show_count=show_count,
        max_shows=cfg.max_shows_per_window,
        window_ms=cfg.cap_window_ms,
        now_ms=current,
        resets_at_ms=resets_at,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# 规则 5：落地按失败兜底
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LandingDecision:
    url: str | None
    error: str | None
    ok: bool
    fallback_used: bool
    fallback_url: str | None
    retry_visible: bool
    user_message: str

    def __bool__(self) -> bool:
        return self.ok


def spl_landing_fallback(*args: Any, url: str | None = None,
                         error: str | None = None,
                         config: SplashConfig | Mapping[str, Any] | None = None,
                         **ctx: Any) -> LandingDecision:
    """广告落地页加载失败时必须兜底：明确提示 + 打开兜底页 + 提供重试。"""
    cfg = _config(config)
    state = _coerce_state(args[0] if args else None, **ctx)

    url = url if url is not None else state.landing_url
    error = error if error is not None else state.landing_error
    ok = bool(url) and error is None

    if ok:
        return LandingDecision(
            url=url, error=None, ok=True, fallback_used=False,
            fallback_url=None, retry_visible=False, user_message="",
        )

    return LandingDecision(
        url=url,
        error=error or "no_landing_url",
        ok=False,
        fallback_used=True,
        fallback_url=cfg.fallback_url,
        retry_visible=True,
        user_message="页面加载失败，已为你打开兜底页，可点击重试",
    )


# ---------------------------------------------------------------------------
# 规则 6：计时按真实耗时
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimingResult:
    elapsed_ms: int
    source: str

    def remaining(self, target_ms: int) -> int:
        """距离目标时长还剩多少毫秒（不为负）。"""
        return max(0, int(target_ms) - self.elapsed_ms)


def spl_timing_real(*args: Any, start_ms: int | None = None,
                    end_ms: int | None = None, elapsed_ms: int | None = None,
                    timer: RealTimer | None = None,
                    clock: Callable[[], float] | None = None,
                    **ctx: Any) -> TimingResult:
    """按真实耗时计时，绝不返回写死的固定值。

    取值优先级：显式 ``elapsed_ms`` → 起止时间窗 → 注入的 ``timer`` →
    现场用单调时钟起一个 :class:`RealTimer` 测量。
    """
    # 合同测试以单个整数调用：解释为调用方给定的毫秒耗时
    if len(args) == 1 and isinstance(args[0], (int, float)) and elapsed_ms is None:
        elapsed_ms = args[0]
        source = "caller"
    elif elapsed_ms is not None:
        source = "caller"
    elif start_ms is not None and end_ms is not None:
        elapsed_ms = max(0, int(end_ms) - int(start_ms))
        source = "monotonic_window"
    elif timer is not None:
        elapsed_ms = timer.elapsed_ms()
        source = "injected_timer"
    else:
        elapsed_ms = RealTimer(_clock_fn(clock)).elapsed_ms()
        source = "monotonic"

    return TimingResult(elapsed_ms=max(0, int(elapsed_ms)), source=source)


# ---------------------------------------------------------------------------
# 流水线函数
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LoadResult:
    ad: AdDescriptor
    online: bool
    source: str
    elapsed_ms: int


def load_splash(*args: Any, config: SplashConfig | Mapping[str, Any] | None = None,
                online: bool | None = None,
                ad_payload: Mapping[str, Any] | None = None,
                clock: Callable[[], float] | None = None,
                **ctx: Any) -> LoadResult:
    """加载开屏广告：离线直接走兜底，不发起注定失败的网络请求。"""
    cfg = _config(config)
    state = _coerce_state(args[0] if args else None, **ctx)
    if online is not None:
        state.online = bool(online)

    timer = RealTimer(_clock_fn(clock))
    if not state.online:
        return LoadResult(
            ad=AdDescriptor.fallback_page("offline_timeout", cfg),
            online=False,
            source="offline_fallback",
            elapsed_ms=timer.elapsed_ms(),
        )
    if isinstance(ad_payload, Mapping) and ad_payload:
        return LoadResult(
            ad=AdDescriptor.from_payload(ad_payload),
            online=True,
            source="network",
            elapsed_ms=timer.elapsed_ms(),
        )
    return LoadResult(
        ad=AdDescriptor.fallback_page("no_ad", cfg),
        online=True,
        source="empty_fallback",
        elapsed_ms=timer.elapsed_ms(),
    )


def build_splash(*args: Any, ad: AdDescriptor | Mapping[str, Any] | None = None,
                 config: SplashConfig | Mapping[str, Any] | None = None,
                 events: Sequence[Event | Mapping[str, Any]] | None = None,
                 clock: Callable[[], float] | None = None,
                 **ctx: Any) -> SplashState:
    """构建初始闪屏状态，可附带广告描述并回放一批事件。"""
    cfg = _config(config)
    state = _coerce_state(args[0] if args else None, **ctx)

    if isinstance(ad, Mapping):
        ad = AdDescriptor.from_payload(ad)
    if isinstance(ad, AdDescriptor) and not ad.fallback:
        state.ad_loaded = True
        state.ad = asdict(ad)

    # 先回放事件（事件自带时间戳），再补缺失的启动时刻，避免覆盖事件时间
    for event in events or []:
        apply_event(state, event, cfg)

    if state.started_at_ms is None:
        state.started_at_ms = now_ms(clock)
    return state


@dataclass(frozen=True)
class RenderResult:
    view: str
    visible: bool
    countdown_ms: int
    skip_button_visible: bool
    reason: str


def render_splash(*args: Any, config: SplashConfig | Mapping[str, Any] | None = None,
                  now_ms_value: int | None = None,
                  clock: Callable[[], float] | None = None,
                  **ctx: Any) -> RenderResult:
    """根据状态渲染当前视图：广告闪屏 / 品牌闪屏 / 首页。"""
    cfg = _config(config)
    state = _coerce_state(args[0] if args else None, **ctx)
    current = now_ms_value if now_ms_value is not None else now_ms(clock)

    if state.skipped:
        return RenderResult("home", False, 0, False, "skip_immediate")
    if state.ad_loaded and state.shown:
        duration = int((state.ad or {}).get("duration_ms", cfg.min_display_ms))
        shown_at = state.shown_at_ms if state.shown_at_ms is not None else current
        elapsed = current - shown_at
        return RenderResult(
            "ad_splash", True, max(0, duration - max(0, elapsed)), True, "ad_showing",
        )
    if state.resource_ready:
        return RenderResult("home", False, 0, False, "resource_ready")
    return RenderResult(
        "brand_splash", True, cfg.min_display_ms, False, "waiting_resources",
    )


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    errors: list[str]
    warnings: list[str]
    config: SplashConfig

    def __bool__(self) -> bool:
        return self.valid


def validate_splash(*args: Any, **ctx: Any) -> ValidationResult:
    """校验闪屏配置/广告载荷，非法值给出明确错误而不是静默吞掉。"""
    payload: Any
    if args:
        payload = args[0]
    elif "payload" in ctx:
        payload = ctx["payload"]
    else:
        payload = SplashConfig()

    if isinstance(payload, SplashConfig):
        cfg = payload
    elif isinstance(payload, Mapping):
        known = {f.name for f in fields(SplashConfig)}
        cfg = SplashConfig(**{k: v for k, v in payload.items() if k in known})
    else:
        cfg = SplashConfig()

    errors: list[str] = []
    warnings: list[str] = []

    if cfg.min_display_ms < 0:
        errors.append("min_display_ms 不能为负")
    if cfg.ready_timeout_ms < cfg.min_display_ms:
        errors.append("ready_timeout_ms 不能小于 min_display_ms，否则最短展示无意义")
    if cfg.offline_timeout_ms <= 0:
        errors.append("offline_timeout_ms 必须为正")
    if cfg.cap_window_ms <= 0:
        errors.append("cap_window_ms 必须为正")
    if cfg.max_shows_per_window < 1:
        errors.append("max_shows_per_window 至少为 1")
    if cfg.landing_timeout_ms <= 0:
        errors.append("landing_timeout_ms 必须为正")
    if not isinstance(cfg.fallback_url, str) or not cfg.fallback_url:
        errors.append("fallback_url 不能为空")
    if cfg.ready_timeout_ms > 10_000:
        warnings.append("ready_timeout_ms 偏大，用户可能感觉闪屏过久")

    return ValidationResult(valid=not errors, errors=errors,
                            warnings=warnings, config=cfg)


@dataclass(frozen=True)
class Metrics:
    event_count: int
    show_count: int
    skip_count: int
    click_count: int
    landing_error_count: int
    offline_event_count: int
    cold_start_ms: int | None
    real_display_ms: int | None


def _event_list(args: tuple, ctx: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if args and isinstance(args[0], (list, tuple)):
        raw = args[0]
    elif "events" in ctx and ctx["events"] is not None:
        raw = ctx["events"]
    elif args and isinstance(args[0], SplashState):
        raw = args[0].events
    elif "state" in ctx and isinstance(ctx["state"], SplashState):
        raw = ctx["state"].events
    else:
        raw = []
    return [e if isinstance(e, Mapping) else {"type": _event_type(getattr(e, "type", e))}
            for e in raw]


def metrics_splash(*args: Any, **ctx: Any) -> Metrics:
    """从事件流统计闪屏指标，展示时长取真实时间差。"""
    events = _event_list(args, ctx)
    counts = {t: 0 for t in EventType}
    last_show_ts: int | None = None
    skip_ts: int | None = None
    app_start_ts: int | None = None
    ready_ts: int | None = None

    for event in events:
        etype = _event_type(event.get("type"))
        if etype in counts:
            counts[EventType(etype)] += 1
        ts = int(event.get("ts_ms", 0) or 0)
        if etype == EventType.AD_SHOW:
            last_show_ts = ts
        elif etype == EventType.SKIP:
            skip_ts = ts
        elif etype == EventType.APP_START:
            app_start_ts = ts
        elif etype == EventType.RESOURCE_READY:
            ready_ts = ts

    real_display = (
        max(0, skip_ts - last_show_ts)
        if last_show_ts is not None and skip_ts is not None
        else None
    )
    cold_start = (
        max(0, ready_ts - app_start_ts)
        if app_start_ts is not None and ready_ts is not None
        else None
    )

    return Metrics(
        event_count=len(events),
        show_count=counts[EventType.AD_SHOW],
        skip_count=counts[EventType.SKIP],
        click_count=counts[EventType.LANDING_CLICK],
        landing_error_count=counts[EventType.LANDING_ERROR],
        offline_event_count=counts[EventType.OFFLINE],
        cold_start_ms=cold_start,
        real_display_ms=real_display,
    )


@dataclass(frozen=True)
class AuditEntry:
    ts_ms: int
    event_type: str
    ok: bool
    note: str


@dataclass(frozen=True)
class AuditReport:
    compliant: bool
    entries: list[AuditEntry]
    violations: list[str]

    def __bool__(self) -> bool:
        return self.compliant


def audit_splash(*args: Any,
                 config: SplashConfig | Mapping[str, Any] | None = None,
                 **ctx: Any) -> AuditReport:
    """审计事件流：跳过是否被遵守、频次是否被突破、失败是否有兜底。"""
    cfg = _config(config)
    events = _event_list(args, ctx)
    entries: list[AuditEntry] = []
    violations: list[str] = []

    skipped = False
    window_start: int | None = None
    show_count = 0

    for event in events:
        etype = event.get("type")
        ts = int(event.get("ts_ms", 0) or 0)
        ok, note = True, ""

        if etype == EventType.SKIP:
            skipped = True
            note = "跳过已生效"
        elif etype == EventType.AD_SHOW:
            if skipped:
                ok = False
                note = "跳过后仍触发展示，跳过未立即生效"
                violations.append(f"skip_not_honored@{ts}")
            else:
                if window_start is None or ts - window_start >= cfg.cap_window_ms:
                    window_start = ts
                    show_count = 0
                show_count += 1
                if show_count > cfg.max_shows_per_window:
                    ok = False
                    note = "超出频次窗口内的最大展示次数"
                    violations.append(f"frequency_violation@{ts}")
                else:
                    note = "频次内展示"
        elif etype == EventType.LANDING_ERROR:
            note = "落地页失败，必须走失败兜底"
            violations.append(f"landing_needs_fallback@{ts}")
        elif etype == EventType.OFFLINE:
            note = "离线事件，需在超时后降级"

        entries.append(AuditEntry(ts_ms=ts, event_type=str(etype), ok=ok, note=note))

    return AuditReport(
        compliant=not violations,
        entries=entries,
        violations=violations,
    )


def fallback_splash(*args: Any, reason: str | None = None,
                    config: SplashConfig | Mapping[str, Any] | None = None,
                    **ctx: Any) -> AdDescriptor:
    """构造一个兜底闪屏（静态品牌页），任何失败路径都有内容可展示。"""
    cfg = _config(config)
    if reason is None:
        if args and isinstance(args[0], str):
            reason = args[0]
        else:
            reason = str(ctx.get("error") or "generic")
    return AdDescriptor.fallback_page(reason, cfg)


@dataclass(frozen=True)
class DeterminismResult:
    deterministic: bool
    runs: int
    signatures: list[str]

    def __bool__(self) -> bool:
        return self.deterministic


def determinism_splash(*args: Any, fn: Callable[..., Any] | None = None,
                       payload: Any = None, runs: int = 2,
                       **ctx: Any) -> DeterminismResult:
    """同一输入重复执行，结果必须一致（规则不能依赖随机性/当前墙钟）。"""
    target = fn or validate_splash
    if payload is None:
        payload = args[0] if args else SplashConfig()
    count = max(2, int(runs))
    outputs = [target(payload) for _ in range(count)]
    signatures = [_stable_repr(output) for output in outputs]
    return DeterminismResult(
        deterministic=len(set(signatures)) == 1,
        runs=count,
        signatures=signatures,
    )


@dataclass(frozen=True)
class ReplayResult:
    final_state: SplashState
    steps: int
    trace: list[Mapping[str, Any]]
    report: AuditReport

    def __bool__(self) -> bool:
        return self.report.compliant


def replay_splash(*args: Any,
                  config: SplashConfig | Mapping[str, Any] | None = None,
                  events: Sequence[Event | Mapping[str, Any]] | None = None,
                  **ctx: Any) -> ReplayResult:
    """按顺序回放事件流，得到最终状态并顺带给出合规审计。"""
    cfg = _config(config)
    if events is not None:
        raw_events = events
    elif args and isinstance(args[0], (list, tuple)):
        raw_events = args[0]
    elif args and not isinstance(args[0], int):
        raw_events = list(args)
    else:
        raw_events = []

    state = SplashState()
    trace: list[Mapping[str, Any]] = []
    for event in raw_events:
        apply_event(state, event, cfg)
        trace.append(asdict(state))

    report = audit_splash(events=raw_events, config=cfg)
    return ReplayResult(
        final_state=state,
        steps=len(raw_events),
        trace=trace,
        report=report,
    )
