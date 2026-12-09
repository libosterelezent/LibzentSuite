"""Property tests for the rate engine's composition contract.

Pinned (the engine's own documented contract, engine.py::effective):
the effective interval is the MAX across applicable policies AND the
safety floor — the strictest policy wins and the floor holds; jitter
is (max of mins, max of maxes); set_policy refuses anything below the
floor; RatePolicy construction is valid-or-RatePolicyError, never a
third outcome.

The composition properties pace an UNSTUDIED action, so the
no-policy fallback branch is exact (the unstudied default, never the
bare floor, zero jitter); the studied-action displacement (learned
defaults + the humanizing window) is pinned separately.

Deterministic on CI via the derandomized "ci" profile (conftest.py).
"""

from __future__ import annotations

import math

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from libzentsuite.core.errors import RatePolicyError, UnsafePolicyError
from libzentsuite.core.rate_limit_manager.engine import (
    DEFAULT_ACTION_INTERVALS,
    DEFAULT_JITTER,
    UNSTUDIED_ACTION_INTERVAL,
    RateLimitManager,
)
from libzentsuite.core.rate_limit_manager.policies import (
    MAX_INTERVAL,
    MAX_JITTER,
    MIN_ACTION_INTERVAL,
    RatePolicy,
)

#: the action the composition properties pace (nothing in
#: DEFAULT_ACTION_INTERVALS: the fallback branch is exact)
_ACTION = "prop_action"

#: the scope tuple: (level, owner) as set_policy takes them
_SCOPES: tuple[tuple[str, str | None], ...] = (
    ("global", None),
    ("account", "alpha"),
    ("account", "beta"),
    ("plugin", "grinder"),
    ("account_plugin", "alpha/grinder"),
    ("account_plugin", "beta/grinder"),
)


def _applies(level: str, owner: str | None, account: str | None, plugin: str | None) -> bool:
    """The documented applicability rule (the test's independent mirror)."""
    if level == "global":
        return True
    if level == "account":
        return account is not None and owner == account
    if level == "plugin":
        return plugin is not None and owner == plugin
    return account is not None and plugin is not None and owner == f"{account}/{plugin}"


_interval = st.floats(min_value=MIN_ACTION_INTERVAL, max_value=120.0)
_jitter = st.floats(min_value=0.0, max_value=MAX_JITTER)
_scope = st.sampled_from(_SCOPES)
_account = st.sampled_from(["alpha", "beta", None])
_plugin = st.sampled_from(["grinder", "probe", None])


class TestEffectiveComposition:
    """The strictest policy wins; the floor holds; jitter maxes."""

    @given(
        interval=_interval,
        scope=_scope,
        floor=st.floats(min_value=MIN_ACTION_INTERVAL, max_value=30.0),
        account=_account,
        plugin=_plugin,
    )
    @settings(max_examples=50)
    def test_single_policy_composes_with_the_floor(
        self,
        interval: float,
        scope: tuple[str, str | None],
        floor: float,
        account: str | None,
        plugin: str | None,
    ) -> None:
        # an interval below the RAISED floor is refused at set time
        # (that refusal has its own test below)
        assume(interval >= floor)
        engine = RateLimitManager(None, None, floor=floor)
        engine.set_policy(RatePolicy(_ACTION, interval), scope[0], scope[1])
        effective = engine.effective(_ACTION, account, plugin)
        if _applies(scope[0], scope[1], account, plugin):
            expected = max(interval, floor)
        else:  # displacement: the unstudied default, never below the floor
            expected = max(floor, UNSTUDIED_ACTION_INTERVAL)
        assert effective["interval"] >= floor
        assert effective["interval"] == expected

    @given(
        policies=st.lists(
            st.tuples(_interval, _scope), min_size=1, max_size=6, unique_by=lambda p: p[1]
        ),
        floor=st.floats(min_value=MIN_ACTION_INTERVAL, max_value=30.0),
        account=_account,
        plugin=_plugin,
    )
    @settings(max_examples=50)
    def test_the_strictest_policy_wins(
        self,
        policies: list[tuple[float, tuple[str, str | None]]],
        floor: float,
        account: str | None,
        plugin: str | None,
    ) -> None:
        assume(all(interval >= floor for interval, _ in policies))
        engine = RateLimitManager(None, None, floor=floor)
        applicable: list[float] = []
        for interval, scope in policies:
            engine.set_policy(RatePolicy(_ACTION, interval), scope[0], scope[1])
            if _applies(scope[0], scope[1], account, plugin):
                applicable.append(interval)
        effective = engine.effective(_ACTION, account, plugin)
        if applicable:
            assert effective["interval"] == max([floor, *applicable])
            # the sources carry every applicable policy's interval
            source_intervals = {s["interval"] for s in effective["sources"]}
            assert set(applicable) <= source_intervals
        else:
            assert effective["interval"] == max(floor, UNSTUDIED_ACTION_INTERVAL)

    @given(
        policies=st.lists(
            st.tuples(_interval, _jitter, _scope),
            min_size=1,
            max_size=4,
            unique_by=lambda p: p[2],
        ),
        account=st.sampled_from(["alpha", "beta"]),
        plugin=st.sampled_from(["grinder", "probe"]),
    )
    @settings(max_examples=50)
    def test_jitter_is_max_of_mins_and_maxes(
        self,
        policies: list[tuple[float, float, tuple[str, str | None]]],
        account: str,
        plugin: str,
    ) -> None:
        engine = RateLimitManager(None, None)
        expected_min = 0.0
        expected_max = 0.0
        for interval, jitter, scope in policies:
            engine.set_policy(RatePolicy(_ACTION, interval, jitter, jitter), scope[0], scope[1])
            if _applies(scope[0], scope[1], account, plugin):
                expected_min = max(expected_min, jitter)
                expected_max = max(expected_max, jitter)
        effective = engine.effective(_ACTION, account, plugin)
        assert effective["jitter"] == [expected_min, expected_max]


class TestDisplacement:
    """No stored policy: the studied defaults (a plain pin, not a property)."""

    def test_a_studied_action_paces_at_its_learned_default(self) -> None:
        engine = RateLimitManager(None, None)
        for action, default in DEFAULT_ACTION_INTERVALS.items():
            effective = engine.effective(action)
            assert effective["interval"] == max(default, MIN_ACTION_INTERVAL)
            assert effective["jitter"] == list(DEFAULT_JITTER)

    def test_an_unstudied_action_paces_at_the_conservative_default(self) -> None:
        engine = RateLimitManager(None, None)
        effective = engine.effective(_ACTION)
        assert effective["interval"] == max(UNSTUDIED_ACTION_INTERVAL, MIN_ACTION_INTERVAL)
        assert effective["jitter"] == [0.0, 0.0]

    def test_any_stored_policy_displaces_the_learned_default(self) -> None:
        engine = RateLimitManager(None, None)
        engine.set_policy(RatePolicy("message", 5.0))
        effective = engine.effective("message")
        assert effective["interval"] == 5.0  # 2.6 displaced, floor respected
        assert effective["jitter"] == [0.0, 0.0]  # no inherited window


class TestFloorEnforcement:
    """set_policy refuses sub-floor intervals; the floor never drops."""

    @given(interval=st.floats(min_value=0.01, max_value=MIN_ACTION_INTERVAL - 0.01))
    @settings(max_examples=50)
    def test_set_policy_refuses_sub_floor_intervals(self, interval: float) -> None:
        engine = RateLimitManager(None, None)
        try:
            engine.set_policy(RatePolicy("message", interval))
        except UnsafePolicyError:
            return  # refused: the floor held
        raise AssertionError(f"sub-floor interval {interval} was accepted")

    @given(floor=st.floats(min_value=MIN_ACTION_INTERVAL, max_value=60.0))
    @settings(max_examples=50)
    def test_the_effective_interval_never_beats_the_floor(self, floor: float) -> None:
        engine = RateLimitManager(None, None, floor=floor)
        # even an unstudied action with no policy: never below the floor
        assert engine.effective("never_configured_xyz")["interval"] >= floor
        assert engine.effective("never_configured_xyz")["interval"] >= MIN_ACTION_INTERVAL


class TestRatePolicyValidation:
    """Construction is valid-or-RatePolicyError, never a third outcome."""

    @given(
        action=st.text(max_size=16),
        interval=st.floats(allow_nan=True, allow_infinity=True),
        jitter_min=st.floats(allow_nan=True, allow_infinity=True),
        jitter_max=st.floats(allow_nan=True, allow_infinity=True),
    )
    @settings(max_examples=100)
    def test_valid_or_rejected_never_a_third_outcome(
        self, action: str, interval: float, jitter_min: float, jitter_max: float
    ) -> None:
        try:
            policy = RatePolicy(action, interval, jitter_min, jitter_max)
        except RatePolicyError:
            return  # rejected: the only sanctioned failure
        # constructed: every structural invariant holds
        assert policy.action and policy.action.strip() == policy.action
        assert math.isfinite(policy.interval)
        assert 0 < policy.interval <= MAX_INTERVAL
        assert 0 <= policy.jitter_min <= policy.jitter_max <= MAX_JITTER

    @given(interval=st.floats(min_value=MIN_ACTION_INTERVAL, max_value=MAX_INTERVAL))
    @settings(max_examples=50)
    def test_a_valid_interval_always_constructs(self, interval: float) -> None:
        policy = RatePolicy("message", interval)
        assert policy.interval == interval
        assert policy.jitter_min == policy.jitter_max == 0.0
