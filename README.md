# pairwise-splash-firstscreen-ad

## 领域

应用开发

## 主题

启动闪屏与开屏广告

## 说明

停留按就绪、跳过按立即、无网按超时、展示按频次、落地按兜底、计时按真实。

### 用户反馈与修复规则

| # | 反馈的问题 | 修复规则 | 入口函数 |
|---|-----------|---------|---------|
| 1 | 闪屏固定停留 8 秒才进首页 | 停留按资源就绪（就绪 + 最短展示即进入；就绪超时也强制进入） | `spl_resource_ready` |
| 2 | 点了“跳过”仍然跳转广告 | 跳过按立即生效（跳过即关闭，之后的展示请求全部忽略） | `spl_skip_immediate` |
| 3 | 无网启动一直转圈 | 无网按超时降级（超时后降级进原生首页并提示） | `spl_offline_timeout` |
| 4 | 后台切前台又播开屏广告 | 展示按频次控制（窗口内限次，回前台不绕过限制） | `spl_frequency_cap` |
| 5 | 广告落地页加载失败无提示 | 落地按失败兜底（明确提示 + 兜底页 + 可重试） | `spl_landing_fallback` |
| 6 | 计时使用固定值 | 计时按真实耗时（单调时钟测量，支持注入时钟） | `spl_timing_real` |

### 设计要点

- **事件溯源状态机**：`Event` 经 `apply_event` 归约为 `SplashState`，
  `replay_splash` 可完整回放，`audit_splash` 对事件流做合规审计。
- **真实计时**：所有时间取自单调时钟（`time.monotonic`），并支持通过
  `clock` 注入假时钟（见测试中的 `FakeClock`），规则可确定性验证。
- **配置集中**：超时、最短展示、频次窗口、兜底地址等均在 `SplashConfig` 中，
  由 `validate_splash` 校验非法值。
- **宽松入参**：规则函数接受 `SplashState`、映射或裸整数（中性初始状态），
  关键字参数可覆盖任一字段。

## 目录

- `mobile/__init__.py`
- `mobile/splash.py`：6 个规则入口 + 9 个流水线函数
- `tests/test_splash.py`：15 个参数化合同用例
- `tests/test_splash_rules.py`：6 条规则与流水线的行为测试（36 个断言场景）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```
