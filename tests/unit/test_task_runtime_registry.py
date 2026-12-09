"""Task Runtime phase-B tests: the definition contract and the registry.

Deterministic and offline — plain fakes for callables, no real
plugins, no database, no event loop beyond what unittest needs. The
§19 registry plan from the design contract: register, resolve,
duplicate rejection, cross-plugin ownership, replacement and version
transitions, unload deactivation, fail-closed resolution.
"""

from __future__ import annotations

import unittest
from typing import Any

from libzentsuite.core.task_runtime.definitions import (
    TaskDefinition,
    TaskExecutionPolicy,
    TaskReference,
)
from libzentsuite.core.task_runtime.registry import (
    TaskRegistry,
    TaskRegistryError,
    VersionMismatch,
)


async def _collect(_ctx: Any, _payload: Any) -> Any:
    """A stand-in plugin callable."""
    return None


def _definition(
    plugin_id: str = "example_plugin",
    task_id: str = "collect_data",
    version: int = 1,
    **overrides: Any,
) -> TaskDefinition:
    """The canonical write-side entry."""
    return TaskDefinition(
        id=task_id,
        name=overrides.pop("name", "Collect Data"),
        callable=overrides.pop("callable", _collect),
        plugin_id=plugin_id,
        version=version,
        **overrides,
    )


class TaskDefinitionTests(unittest.TestCase):
    """The dataclass validates its own contract at construction."""

    def test_the_canonical_shape_round_trips(self) -> None:
        d = _definition()
        self.assertEqual((d.plugin_id, d.id), ("example_plugin", "collect_data"))
        self.assertEqual(d.version, 1)
        self.assertIs(d.callable, _collect)
        self.assertEqual(
            d.reference,
            TaskReference(plugin_id="example_plugin", task_id="collect_data", version=1),
        )

    def test_reference_key_is_the_resolvable_identity(self) -> None:
        self.assertEqual(
            TaskReference(plugin_id="p", task_id="t", version=3).key,
            ("p", "t"),
        )

    def test_ids_reject_whitespace_and_emptiness(self) -> None:
        for bad in ("", "  ", "has space", "tab\tid"):
            with self.subTest(id=bad):
                with self.assertRaises(ValueError):
                    _definition(task_id=bad)
                with self.assertRaises(ValueError):
                    _definition(plugin_id=bad)

    def test_name_must_be_a_non_empty_display_string(self) -> None:
        with self.assertRaises(ValueError):
            _definition(name="   ")

    def test_version_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            _definition(version=0)

    def test_the_callable_must_be_callable(self) -> None:
        with self.assertRaises(ValueError):
            _definition(callable="not callable")  # type: ignore[arg-type]


class TaskPolicyTests(unittest.TestCase):
    """TaskExecutionPolicy validates its declared constraints."""

    def test_defaults_are_the_contract_defaults(self) -> None:
        p = TaskExecutionPolicy()
        self.assertEqual(
            (p.priority, p.max_concurrency, p.concurrency_scope, p.timeout, p.requires_account),
            (0, None, "definition", None, True),
        )

    def test_concurrency_bounds_validate(self) -> None:
        with self.assertRaises(ValueError):
            TaskExecutionPolicy(max_concurrency=0)
        with self.assertRaises(ValueError):
            TaskExecutionPolicy(concurrency_scope="global")
        with self.assertRaises(ValueError):
            TaskExecutionPolicy(timeout=0)

    def test_valid_bounds_construct(self) -> None:
        p = TaskExecutionPolicy(max_concurrency=3, concurrency_scope="account", timeout=30.0)
        self.assertEqual((p.max_concurrency, p.concurrency_scope, p.timeout), (3, "account", 30.0))


class RegistryRegistrationTests(unittest.TestCase):
    def _registry(self, *definitions: TaskDefinition) -> TaskRegistry:
        registry = TaskRegistry()
        for d in definitions:
            registry.register(d)
        return registry

    def test_register_and_resolve_round_trip(self) -> None:
        d = _definition()
        registry = self._registry(d)
        self.assertIs(registry.resolve("example_plugin", "collect_data"), d)
        self.assertEqual(len(registry), 1)

    def test_duplicate_id_within_one_plugin_is_rejected(self) -> None:
        registry = self._registry(_definition())
        with self.assertRaises(TaskRegistryError) as ctx:
            registry.register(_definition(name="A Second Collect"))
        self.assertIn("already registered", str(ctx.exception))

    def test_the_same_task_id_in_different_plugins_coexists(self) -> None:
        a = _definition(plugin_id="plugin_a")
        b = _definition(plugin_id="plugin_b")
        registry = self._registry(a, b)
        self.assertIs(registry.resolve("plugin_a", "collect_data"), a)
        self.assertIs(registry.resolve("plugin_b", "collect_data"), b)

    def test_registering_the_wrong_type_is_rejected(self) -> None:
        registry = TaskRegistry()
        with self.assertRaises(TaskRegistryError):
            registry.register("not a definition")  # type: ignore[arg-type]

    def test_unknown_resolution_fails_closed(self) -> None:
        registry = TaskRegistry()
        with self.assertRaises(TaskRegistryError):
            registry.resolve("example_plugin", "collect_data")

    def test_unregister_removes_and_returns(self) -> None:
        d = _definition()
        registry = self._registry(d)
        retired = registry.unregister("example_plugin", "collect_data")
        self.assertIs(retired, d)
        with self.assertRaises(TaskRegistryError):
            registry.resolve("example_plugin", "collect_data")


class RegistryReplacementTests(unittest.TestCase):
    def test_replacement_requires_a_strictly_higher_version(self) -> None:
        registry = TaskRegistry()
        registry.register(_definition())
        with self.assertRaises(TaskRegistryError):
            registry.register(_definition(name="Replaced", version=1))  # same version
        with self.assertRaises(TaskRegistryError) as ctx:
            registry.replace(_definition(name="Replaced", version=1))  # same version
        self.assertIn("strictly higher", str(ctx.exception))

    def test_replacement_returns_the_retired_definition(self) -> None:
        v1 = _definition()
        registry = TaskRegistry()
        registry.register(v1)
        v2 = _definition(version=2, callable=lambda ctx, payload: None)  # type: ignore[arg-type,return-value]
        retired = registry.replace(v2)
        self.assertIs(retired, v1)
        self.assertIs(registry.resolve("example_plugin", "collect_data"), v2)

    def test_replacing_an_unregistered_definition_is_rejected(self) -> None:
        registry = TaskRegistry()
        with self.assertRaises(TaskRegistryError):
            registry.replace(_definition())


class RegistryResolutionTests(unittest.TestCase):
    def test_a_persisted_reference_resolves_to_the_current_definition(self) -> None:
        v2 = _definition(version=2)
        registry = TaskRegistry()
        registry.register(_definition())  # v1
        registry.replace(v2)
        stored = TaskReference(plugin_id="example_plugin", task_id="collect_data", version=1)
        self.assertIs(registry.resolve_reference(stored), v2)

    def test_a_reference_newer_than_the_registry_is_a_mismatch(self) -> None:
        registry = TaskRegistry()
        registry.register(_definition())
        stored = TaskReference(plugin_id="example_plugin", task_id="collect_data", version=2)
        with self.assertRaises(VersionMismatch):
            registry.resolve_reference(stored)


class RegistryLifecycleTests(unittest.TestCase):
    def test_deactivated_plugin_resolves_closed(self) -> None:
        registry = TaskRegistry()
        registry.register(_definition())
        registry.deactivate_plugin("example_plugin")
        with self.assertRaises(TaskRegistryError) as ctx:
            registry.resolve("example_plugin", "collect_data")
        self.assertIn("unloaded", str(ctx.exception))
        self.assertEqual(len(registry), 0)  # not listed while inactive
        self.assertEqual(registry.list("example_plugin"), ())

    def test_reregistering_reactivates_the_plugin(self) -> None:
        registry = TaskRegistry()
        registry.register(_definition())
        registry.deactivate_plugin("example_plugin")
        reloaded = _definition(name="Reloaded")  # the reload path
        registry.register(reloaded)  # overwrites the stale entry, reactivates
        self.assertIs(registry.resolve("example_plugin", "collect_data"), reloaded)

    def test_deactivation_keeps_entries_for_the_return_value(self) -> None:
        d = _definition()
        registry = TaskRegistry()
        registry.register(d)
        retired = registry.deactivate_plugin("example_plugin")
        self.assertEqual(retired, (d,))

    def test_list_is_id_sorted_across_plugins(self) -> None:
        a = _definition(plugin_id="plugin_b", task_id="b_task")
        b = _definition(plugin_id="plugin_a", task_id="a_task")
        registry = TaskRegistry()
        registry.register(a)
        registry.register(b)
        self.assertEqual(registry.list(), (b, a))  # (plugin_a, a_task) sorts first
        self.assertEqual(registry.list("plugin_b"), (a,))


class PartialReloadTests(unittest.TestCase):
    """Review 2026-12-04: a partial reload reactivates exactly the
    definitions that re-registered. Omitted tasks keep resolving
    closed (never their retired callable), and re-registering an
    omitted task is a reload, not a duplicate."""

    def test_a_partial_reload_reactivates_only_re_registered_definitions(self) -> None:
        registry = TaskRegistry()
        registry.register(_definition(task_id="task_a"))
        registry.register(_definition(task_id="task_b"))
        registry.deactivate_plugin("example_plugin")

        registry.register(_definition(task_id="task_a", version=2))
        self.assertIs(registry.resolve("example_plugin", "task_a").version, 2)
        with self.assertRaises(TaskRegistryError):
            registry.resolve("example_plugin", "task_b")

        registry.register(_definition(task_id="task_b", version=2))  # not a duplicate
        self.assertIs(registry.resolve("example_plugin", "task_b").version, 2)
        self.assertEqual(len(registry), 2)


class ReplacementImmutabilityTests(unittest.TestCase):
    """Review round 2: a replacement may not change the concurrency
    declaration — the runner's scope buckets cannot shrink underneath
    live executions, so different bounds are a NEW task id."""

    def test_a_replacement_may_not_change_its_concurrency_declaration(self) -> None:
        registry = TaskRegistry()
        registry.register(
            _definition(
                execution_policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin")
            )
        )
        stricter = _definition(
            version=2,
            execution_policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="plugin"),
        )
        with self.assertRaises(TaskRegistryError):
            registry.replace(stricter)

    def test_a_replacement_with_the_same_declaration_succeeds(self) -> None:
        policy = TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin")
        registry = TaskRegistry()
        registry.register(_definition(execution_policy=policy))
        retired = registry.replace(_definition(version=2, execution_policy=policy))
        self.assertEqual(retired.version, 1)
        self.assertEqual(registry.resolve("example_plugin", "collect_data").version, 2)


class BucketDeclarationTests(unittest.TestCase):
    """Review round 2's reopen: every path that could give a shared
    scope bucket a second, different bound is refused — a reload with
    changed bounds, a new task id in the same plugin bucket, and a
    cross-plugin account-scoped declaration. One bound per bucket."""

    def test_a_reload_may_not_change_its_concurrency_declaration(self) -> None:
        registry = TaskRegistry()
        registry.register(
            _definition(
                execution_policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin")
            )
        )
        registry.deactivate_plugin("example_plugin")
        with self.assertRaises(TaskRegistryError):
            registry.register(
                _definition(
                    version=2,
                    execution_policy=TaskExecutionPolicy(
                        max_concurrency=1, concurrency_scope="plugin"
                    ),
                )
            )

    def test_a_sibling_task_may_not_declare_a_different_plugin_bound(self) -> None:
        registry = TaskRegistry()
        registry.register(
            _definition(
                execution_policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin")
            )
        )
        with self.assertRaises(TaskRegistryError):
            registry.register(
                _definition(
                    task_id="other_task",
                    execution_policy=TaskExecutionPolicy(
                        max_concurrency=1, concurrency_scope="plugin"
                    ),
                )
            )

    def test_a_cross_plugin_task_may_not_declare_a_different_account_bound(self) -> None:
        registry = TaskRegistry()
        registry.register(
            _definition(
                plugin_id="plugin_a",
                task_id="task_a",
                execution_policy=TaskExecutionPolicy(max_concurrency=3, concurrency_scope="account"),
            )
        )
        with self.assertRaises(TaskRegistryError):
            registry.register(
                _definition(
                    plugin_id="plugin_b",
                    task_id="task_b",
                    execution_policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="account"),
                )
            )

    def test_same_bound_siblings_in_one_bucket_are_accepted(self) -> None:
        policy = TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin")
        registry = TaskRegistry()
        registry.register(_definition(execution_policy=policy))
        registry.register(_definition(task_id="other_task", execution_policy=policy))
        self.assertEqual(len(registry), 2)

    def test_definition_scope_buckets_are_private(self) -> None:
        registry = TaskRegistry()
        registry.register(
            _definition(
                execution_policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="definition")
            )
        )
        registry.register(
            _definition(
                task_id="other_task",
                execution_policy=TaskExecutionPolicy(max_concurrency=1, concurrency_scope="definition"),
            )
        )
        self.assertEqual(len(registry), 2)

    def test_an_unconstrained_sibling_occupies_no_bucket(self) -> None:
        registry = TaskRegistry()
        registry.register(
            _definition(execution_policy=TaskExecutionPolicy(max_concurrency=None))
        )
        registry.register(
            _definition(
                task_id="other_task",
                execution_policy=TaskExecutionPolicy(max_concurrency=2, concurrency_scope="plugin"),
            )
        )
        self.assertEqual(len(registry), 2)


if __name__ == "__main__":
    unittest.main()
