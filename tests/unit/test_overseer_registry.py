"""Overseer phase-1 tests: the health state model and the component
registry (the design contract's domain-A foundation).

Covers: registration semantics (id-first, duplicates, forward
references), the transition rules (UNKNOWN is a birth state, same-state
is a no-op, recovery is first-class), the listener seam with error
isolation, dependency-aware worst-wins assessment (including cycles and
unresolved references), and the status views.
"""

from __future__ import annotations

import unittest

from libzentsuite.core.overseer import (
    HEALTH_SEVERITY,
    ComponentRegistry,
    HealthState,
    HealthTransition,
    transition_allowed,
)


class RegistrationTests(unittest.TestCase):
    def test_register_defaults_name_to_the_id(self) -> None:
        registry = ComponentRegistry()
        record = registry.register("account_manager")
        self.assertEqual(record.component_id, "account_manager")
        self.assertEqual(record.name, "account_manager")  # display defaults
        status = registry.status("account_manager")
        self.assertEqual(
            (status.health, status.reason),
            (HealthState.UNKNOWN, "registered, never assessed"),
        )

    def test_register_with_display_name_and_kind(self) -> None:
        registry = ComponentRegistry()
        record = registry.register(
            "task_scheduler", name="Task Scheduler", kind="service"
        )
        self.assertEqual(
            (record.name, record.kind), ("Task Scheduler", "service")
        )
        self.assertEqual(registry.status("task_scheduler").name, "Task Scheduler")

    def test_duplicate_registration_is_rejected(self) -> None:
        registry = ComponentRegistry()
        registry.register("bus")
        with self.assertRaises(ValueError) as ctx:
            registry.register("bus")
        self.assertIn("already registered", str(ctx.exception))

    def test_invalid_component_ids_are_rejected(self) -> None:
        registry = ComponentRegistry()
        for bad in ("", "Bus", "1bus", "bus-id", "bus id", "b" * 65, 42, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    registry.register(bad)  # type: ignore[arg-type]

    def test_invalid_dependency_ids_are_rejected(self) -> None:
        registry = ComponentRegistry()
        with self.assertRaises(ValueError):
            registry.register("accounts", dependencies=["not an id!"])

    def test_forward_dependency_references_are_allowed(self) -> None:
        """Boot order is not dependency order: a component may declare a
        dependency on something registered later."""
        registry = ComponentRegistry()
        registry.register("plugin_manager", dependencies=["account_manager"])
        status = registry.status("plugin_manager")
        self.assertEqual(status.unresolved_dependencies, ("account_manager",))
        registry.register("account_manager")  # arrives later
        self.assertEqual(
            registry.status("plugin_manager").unresolved_dependencies, ()
        )

    def test_deregister_is_idempotent(self) -> None:
        registry = ComponentRegistry()
        registry.register("database")
        self.assertTrue(registry.deregister("database"))
        self.assertFalse(registry.deregister("database"))
        with self.assertRaises(ValueError):
            registry.status("database")

    def test_deregistered_dependencies_become_unresolved(self) -> None:
        """Dependents keep their declarations — nothing is guessed."""
        registry = ComponentRegistry()
        registry.register("database")
        registry.register("limiter", dependencies=["database"])
        registry.deregister("database")
        status = registry.status("limiter")
        self.assertEqual(status.dependencies, ("database",))
        self.assertEqual(status.unresolved_dependencies, ("database",))

    def test_reregistration_resets_to_unknown(self) -> None:
        """A fresh lifecycle is a new birth state, not a transition."""
        registry = ComponentRegistry()
        registry.register("scheduler")
        registry.set_health("scheduler", HealthState.FAILED, reason="died")
        registry.deregister("scheduler")
        registry.register("scheduler")
        self.assertEqual(registry.health("scheduler"), HealthState.UNKNOWN)


class TransitionTests(unittest.TestCase):
    def test_first_observation_moves_off_unknown(self) -> None:
        registry = ComponentRegistry()
        registry.register("bus")
        transition = registry.set_health("bus", HealthState.HEALTHY)
        assert transition is not None
        self.assertEqual(
            (transition.from_state, transition.to_state),
            (HealthState.UNKNOWN, HealthState.HEALTHY),
        )
        self.assertEqual(registry.health("bus"), HealthState.HEALTHY)

    def test_recovery_is_first_class(self) -> None:
        registry = ComponentRegistry()
        registry.register("accounts")
        registry.set_health("accounts", HealthState.FAILED, reason="crash")
        transition = registry.set_health("accounts", HealthState.HEALTHY, reason="back")
        assert transition is not None
        self.assertEqual(
            (transition.from_state, transition.to_state),
            (HealthState.FAILED, HealthState.HEALTHY),
        )
        self.assertEqual(registry.health("accounts"), HealthState.HEALTHY)

    def test_same_state_observation_is_a_noop(self) -> None:
        registry = ComponentRegistry()
        registry.register("bus")
        registry.set_health("bus", HealthState.HEALTHY)
        seen: list[HealthTransition] = []
        registry.set_transition_listener(seen.append)
        self.assertIsNone(registry.set_health("bus", HealthState.HEALTHY))
        self.assertEqual(seen, [])  # no transition, no event
        self.assertEqual(registry.health("bus"), HealthState.HEALTHY)

    def test_unknown_is_never_a_transition_target(self) -> None:
        registry = ComponentRegistry()
        registry.register("bus")
        with self.assertRaises(ValueError) as ctx:
            registry.set_health("bus", HealthState.UNKNOWN)
        self.assertIn("illegal transition", str(ctx.exception))

    def test_reason_is_carried_into_the_view(self) -> None:
        registry = ComponentRegistry()
        registry.register("limiter")
        registry.set_health("limiter", HealthState.DEGRADED, reason="429 storm")
        status = registry.status("limiter")
        self.assertEqual((status.health, status.reason), (HealthState.DEGRADED, "429 storm"))

    def test_same_state_observation_refreshes_the_reason_without_an_event(self) -> None:
        """A held state keeps its verdict CURRENT (the real-time audit caught
        the first pass's reason frozen for the whole run) — but a reason
        refresh is not a transition: no event, None returned."""
        registry = ComponentRegistry()
        registry.register("account_manager")
        registry.set_health("account_manager", HealthState.HEALTHY, reason="0 accounts up")
        seen: list[HealthTransition] = []
        registry.set_transition_listener(seen.append)
        later = registry.set_health(
            "account_manager", HealthState.HEALTHY, reason="2 of 2 accounts running"
        )
        self.assertIsNone(later)  # no transition
        self.assertEqual(seen, [])  # no event
        self.assertEqual(
            registry.status("account_manager").reason, "2 of 2 accounts running"
        )
        # an empty reason never clobbers a known one
        registry.set_health("account_manager", HealthState.HEALTHY, reason="")
        self.assertEqual(
            registry.status("account_manager").reason, "2 of 2 accounts running"
        )

    def test_unknown_component_and_bad_state_are_rejected(self) -> None:
        registry = ComponentRegistry()
        with self.assertRaises(ValueError):
            registry.set_health("ghost", HealthState.HEALTHY)
        registry.register("bus")
        with self.assertRaises(ValueError):
            registry.set_health("bus", "healthy")  # type: ignore[arg-type]



class StateRuleTests(unittest.TestCase):
    """The states module's transition predicate (the documented rule)."""

    def test_the_full_transition_table(self) -> None:
        for current in HealthState:
            for target in HealthState:
                allowed = transition_allowed(current, target)
                if target is HealthState.UNKNOWN or target is current:
                    self.assertFalse(allowed, (current, target))
                else:
                    self.assertTrue(allowed, (current, target))

class ListenerTests(unittest.TestCase):
    def test_listener_receives_the_transition(self) -> None:
        registry = ComponentRegistry()
        registry.register("bus")
        seen: list[HealthTransition] = []
        registry.set_transition_listener(seen.append)
        registry.set_health("bus", HealthState.DEGRADED, reason="latency")
        self.assertEqual(len(seen), 1)
        transition = seen[0]
        assert transition is not None
        self.assertEqual(transition.component_id, "bus")
        self.assertEqual(transition.to_state, HealthState.DEGRADED)
        self.assertEqual(transition.reason, "latency")

    def test_a_broken_listener_never_breaks_the_registry(self) -> None:
        registry = ComponentRegistry()
        registry.register("bus")

        def boom(_: HealthTransition) -> None:
            raise RuntimeError("publisher wedged")

        registry.set_transition_listener(boom)
        transition = registry.set_health("bus", HealthState.HEALTHY)
        assert transition is not None  # the transition still recorded
        self.assertEqual(registry.health("bus"), HealthState.HEALTHY)

    def test_listener_slot_is_replaceable_and_clearable(self) -> None:
        registry = ComponentRegistry()
        registry.register("bus")
        first: list[HealthTransition] = []
        registry.set_transition_listener(first.append)
        registry.set_health("bus", HealthState.HEALTHY)
        registry.set_transition_listener(None)  # cleared
        registry.set_health("bus", HealthState.DEGRADED)
        self.assertEqual(len(first), 1)


class AssessmentTests(unittest.TestCase):
    """Worst-wins dependency-aware assessment (the contract's domain A)."""

    def _wired(self) -> ComponentRegistry:
        registry = ComponentRegistry()
        registry.register("database")
        registry.register("limiter", dependencies=["database"])
        registry.register("scheduler", dependencies=["limiter"])
        registry.register("plugin_manager", dependencies=["scheduler", "account_manager"])
        registry.register("account_manager", dependencies=["scheduler"])
        return registry

    def test_severity_order_is_the_ladder(self) -> None:
        self.assertLess(
            HEALTH_SEVERITY[HealthState.HEALTHY], HEALTH_SEVERITY[HealthState.DEGRADED]
        )
        self.assertLess(
            HEALTH_SEVERITY[HealthState.DEGRADED],
            HEALTH_SEVERITY[HealthState.UNAVAILABLE],
        )
        self.assertLess(
            HEALTH_SEVERITY[HealthState.UNAVAILABLE], HEALTH_SEVERITY[HealthState.FAILED]
        )

    def test_own_state_when_dependencies_are_healthy(self) -> None:
        registry = self._wired()
        for cid in registry.component_ids():
            registry.set_health(cid, HealthState.HEALTHY)
        self.assertEqual(registry.assess("plugin_manager"), HealthState.HEALTHY)

    def test_worst_dependency_wins(self) -> None:
        registry = self._wired()
        for cid in registry.component_ids():
            registry.set_health(cid, HealthState.HEALTHY)
        registry.set_health("database", HealthState.FAILED, reason="disk")
        for cid in ("limiter", "scheduler", "plugin_manager", "account_manager"):
            with self.subTest(cid=cid):
                self.assertEqual(registry.assess(cid), HealthState.FAILED)

    def test_effective_differs_from_own_state(self) -> None:
        registry = self._wired()
        registry.set_health("database", HealthState.DEGRADED, reason="slow")
        for cid in ("limiter", "scheduler", "account_manager", "plugin_manager"):
            registry.set_health(cid, HealthState.HEALTHY)
        status = registry.status("plugin_manager")
        self.assertEqual(status.health, HealthState.HEALTHY)  # own
        self.assertEqual(status.effective, HealthState.DEGRADED)  # worst-wins

    def test_unknown_dependencies_are_skipped(self) -> None:
        """An unassessed dependency never degrades its dependent."""
        registry = ComponentRegistry()
        registry.register("dependent", dependencies=["never_assessed"])
        registry.set_health("dependent", HealthState.HEALTHY)
        self.assertEqual(registry.assess("dependent"), HealthState.HEALTHY)

    def test_unregistered_dependencies_are_skipped(self) -> None:
        registry = ComponentRegistry()
        registry.register("dependent", dependencies=["not_there"])
        registry.set_health("dependent", HealthState.HEALTHY)
        self.assertEqual(registry.assess("dependent"), HealthState.HEALTHY)

    def test_cycles_resolve_defensively(self) -> None:
        """A dependency cycle contributes own states — never a hang."""
        registry = ComponentRegistry()
        registry.register("a", dependencies=["b"])
        registry.register("b", dependencies=["a"])
        registry.set_health("a", HealthState.HEALTHY)
        registry.set_health("b", HealthState.DEGRADED)
        self.assertEqual(registry.assess("a"), HealthState.DEGRADED)
        self.assertEqual(registry.assess("b"), HealthState.DEGRADED)


class ViewTests(unittest.TestCase):
    def test_statuses_are_id_sorted(self) -> None:
        registry = ComponentRegistry()
        for cid in ("scheduler", "bus", "database", "accounts"):
            registry.register(cid)
        self.assertEqual(
            registry.component_ids(), ("accounts", "bus", "database", "scheduler")
        )
        self.assertEqual(
            [s.component_id for s in registry.statuses()],
            ["accounts", "bus", "database", "scheduler"],
        )

    def test_status_shape_is_id_first(self) -> None:
        registry = ComponentRegistry()
        registry.register("runner", name="Task Runner", kind="runtime")
        registry.set_health("runner", HealthState.HEALTHY)
        status = registry.status("runner")
        self.assertEqual(
            (
                status.component_id,
                status.name,
                status.kind,
                status.health,
                status.effective,
            ),
            ("runner", "Task Runner", "runtime", HealthState.HEALTHY, HealthState.HEALTHY),
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
