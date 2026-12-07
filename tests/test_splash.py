import pytest
import mobile.splash as mod

CASES = [
    ("spl_resource_ready", (1,)),
    ("spl_skip_immediate", (1,)),
    ("spl_offline_timeout", (1,)),
    ("spl_frequency_cap", (1,)),
    ("spl_landing_fallback", (1,)),
    ("spl_timing_real", (1,)),
    ("load_splash", (1,)),
    ("build_splash", (1,)),
    ("render_splash", (1,)),
    ("validate_splash", (1,)),
    ("metrics_splash", (1,)),
    ("audit_splash", (1,)),
    ("fallback_splash", (1,)),
    ("determinism_splash", (1,)),
    ("replay_splash", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
