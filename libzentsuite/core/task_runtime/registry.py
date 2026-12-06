"""TaskRegistry — the core-owned index of plugin task definitions.

The ParserManager precedent (register / duplicate-reject / controlled
replacement / catalog / resolve), keyed by ``(plugin_id, task_id)``
like the services pair-keying:

* ownership is STRUCTURAL: a registration names its plugin, and one
  plugin can never overwrite another's entry (section 5.2);
* definitions are immutable once registered — replacing means a
  strictly-higher version under the same key (section 5.4), never a
  mutation underneath an active execution;
* plugin unload DEACTIVATES the plugin's entries: resolution fails
  closed while the entries stay for the reload (section 12.1);
* resolution with an explicit version succeeds when the registered
  version is at least the referenced one (the definition evolved
  forward); a reference NEWER than the registry is a version
  mismatch the caller must surface, never a silent substitution.

Registration reaches plugins through the ``ctx.tasks`` facade
(``plugin_api.RunnerTaskFacade``); this registry is the core-side
owner the facade delegates to.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .definitions import TaskDefinition, TaskReference

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = ["TaskRegistry", "TaskRegistryError", "VersionMismatch"]


class TaskRegistryError(Exception):
    """A registration or resolution violated the registry contract."""


class VersionMismatch(TaskRegistryError):
    """A reference names a version the registry does not have.

    Raised when the referenced version is NEWER than the registered
    definition — the caller (persistence recovery, workspace steps)
    must surface it, not silently run an older contract.
    """


class TaskRegistry:
    """The ``(plugin_id, task_id)`` index of registered definitions."""

    def __init__(self) -> None:
        self._definitions: dict[tuple[str, str], TaskDefinition] = {}
        #: DEFINITION keys whose entries fail closed (plugin unloaded).
        #: Per key, not per plugin (review 2026-12-04): a partial reload
        #: reactivates exactly the definitions that re-registered — an
        #: omitted task keeps resolving closed instead of silently
        #: running its retired callable, and re-registering it is not a
        #: duplicate.
        self._inactive: set[tuple[str, str]] = set()
        #: mutation observers (the runner's bucket reconciler): called
        #: synchronously after every register/replace/unregister/
        #: deactivate mutation, so declaration changes take effect the
        #: moment they happen — not at the next dispatch (review
        #: round 5's finding)
        self._observers: list[Callable[[], None]] = []

    def observe(self, callback: Callable[[], None]) -> None:
        """Register a mutation observer, called synchronously after
        every registry mutation. Observers must not mutate the
        registry back (no reentrancy)."""
        self._observers.append(callback)

    def _notify(self) -> None:
        for callback in self._observers:
            callback()

    def register(self, definition: TaskDefinition) -> None:
        """Register one definition under its key.

        A duplicate id within the plugin is rejected — ids are
        forever, names drift. Replacing a definition is
        :meth:`replace` (a strictly-higher version). Registering a
        definition whose key was deactivated by a plugin unload
        re-activates exactly that key: the reload path brings each
        task back individually, and tasks omitted from the reload
        stay closed until they register again.

        A re-registration over a retained entry may not change its
        concurrency declaration, and no definition may declare a
        bound different from the other active definitions sharing
        its scope bucket (plugin and plugin_account: this plugin's;
        account: every account-scoped definition) — the runner
        builds one bucket per shared scope from the first bound it
        serves, and a live bucket cannot shrink underneath running
        executions (review round 2's reopen).
        """
        if not isinstance(definition, TaskDefinition):
            raise TaskRegistryError(
                f"register expects a TaskDefinition, got {type(definition).__name__}"
            )
        key = (definition.plugin_id, definition.id)
        existing = self._definitions.get(key)
        if existing is not None and key not in self._inactive:
            raise TaskRegistryError(
                f"task {definition.id!r} is already registered for plugin"
                f" {definition.plugin_id!r} (version {existing.version});"
                " replacing requires a strictly-higher version"
            )
        if existing is not None:
            self._check_declaration_unchanged(existing, definition)
        self._check_bucket_declaration(definition)
        self._definitions[key] = definition
        self._inactive.discard(key)
        self._notify()

    def _check_declaration_unchanged(
        self, existing: TaskDefinition, definition: TaskDefinition
    ) -> None:
        """A reload (or any re-registration over a retained entry)
        may not change the concurrency declaration: the runner's
        scope buckets are built from the first bound they served,
        and a live bucket cannot shrink underneath running
        executions (review round 2's reopen)."""
        old_policy = existing.execution_policy
        new_policy = definition.execution_policy
        if (old_policy.concurrency_scope, old_policy.max_concurrency) != (
            new_policy.concurrency_scope,
            new_policy.max_concurrency,
        ):
            raise TaskRegistryError(
                f"cannot re-register {definition.id!r} for plugin"
                f" {definition.plugin_id!r}: concurrency declarations are"
                " immutable per task id — register a new task for"
                " different bounds"
            )

    def _check_bucket_declaration(self, definition: TaskDefinition) -> None:
        """Definitions sharing a scope bucket must declare one bound.

        The plugin and plugin_account buckets are shared by this
        plugin's definitions in those scopes; the account bucket is
        shared by EVERY account-scoped definition, whichever plugin
        owns it (any of them can target the same account). One
        bound per bucket keeps the runner's cached capacity honest
        without runtime reconciliation (review round 2's reopen);
        the definition scope is private and unconstrained.
        """
        policy = definition.execution_policy
        bound = policy.max_concurrency
        if bound is None or policy.concurrency_scope == "definition":
            return  # unconstrained, or a private bucket
        for other in self.list():
            if other.plugin_id == definition.plugin_id and other.id == definition.id:
                continue  # the re-registration itself
            other_policy = other.execution_policy
            if other_policy.concurrency_scope != policy.concurrency_scope:
                continue
            if other_policy.max_concurrency is None:
                continue
            shares_bucket = policy.concurrency_scope == "account" or (
                other.plugin_id == definition.plugin_id
            )
            if shares_bucket and other_policy.max_concurrency != bound:
                raise TaskRegistryError(
                    f"cannot register {definition.id!r} for plugin"
                    f" {definition.plugin_id!r}: the {policy.concurrency_scope!r}"
                    f" scope bucket is shared with {other.id!r}"
                    f" (bound {other_policy.max_concurrency}) — one bound"
                    " per bucket; register a different scope or the same bound"
                )

    def replace(self, definition: TaskDefinition) -> TaskDefinition:
        """Controlled replacement (section 5.4): the new version must
        be strictly higher; returns the retired definition.

        The replacement may not change the definition's concurrency
        declaration (``concurrency_scope`` or ``max_concurrency``):
        the runner's scope buckets are built from the first bound
        they served, and a live bucket cannot shrink underneath
        running executions. A task that needs different bounds is a
        NEW task id with its own fresh bucket (review round 2,
        2026-12-04)."""
        if not isinstance(definition, TaskDefinition):
            raise TaskRegistryError(
                f"replace expects a TaskDefinition, got {type(definition).__name__}"
            )
        key = (definition.plugin_id, definition.id)
        existing = self._definitions.get(key)
        if existing is None:
            raise TaskRegistryError(
                f"cannot replace {definition.id!r} for plugin {definition.plugin_id!r}:"
                " not registered"
            )
        if definition.version <= existing.version:
            raise TaskRegistryError(
                f"replacement version must be strictly higher than"
                f" {existing.version}, got {definition.version}"
            )
        old_policy = existing.execution_policy
        new_policy = definition.execution_policy
        if (old_policy.concurrency_scope, old_policy.max_concurrency) != (
            new_policy.concurrency_scope,
            new_policy.max_concurrency,
        ):
            raise TaskRegistryError(
                f"cannot replace {definition.id!r} for plugin"
                f" {definition.plugin_id!r}: concurrency declarations are"
                " immutable per task id — register a new task for"
                " different bounds"
            )
        self._definitions[key] = definition
        self._notify()
        return existing

    def resolve(
        self, plugin_id: str, task_id: str, *, version: int | None = None
    ) -> TaskDefinition:
        """Resolve the definition for a key; fail closed when unknown
        or deactivated. An explicit ``version`` (a persisted reference)
        resolves to the current definition when it is at least that
        version; a newer reference raises :class:`VersionMismatch`."""
        key = (plugin_id, task_id)
        definition = self._definitions.get(key)
        if definition is None:
            raise TaskRegistryError(f"no task definition for {plugin_id!r}/{task_id!r}")
        if key in self._inactive:
            raise TaskRegistryError(
                f"task {task_id!r} of plugin {plugin_id!r} is unloaded: it resolves closed"
            )
        if version is not None and version > definition.version:
            raise VersionMismatch(
                f"reference {plugin_id!r}/{task_id!r} v{version} is newer than the"
                f" registered definition (v{definition.version})"
            )
        return definition

    def resolve_reference(self, reference: TaskReference) -> TaskDefinition:
        """Resolve a :class:`TaskReference` (the persisted shape)."""
        return self.resolve(reference.plugin_id, reference.task_id, version=reference.version)

    def unregister(self, plugin_id: str, task_id: str) -> TaskDefinition:
        """Remove one definition outright (retiring a task). Fails
        closed when absent; deactivated entries can be unregistered."""
        key = (plugin_id, task_id)
        definition = self._definitions.pop(key, None)
        if definition is None:
            raise TaskRegistryError(f"no task definition for {plugin_id!r}/{task_id!r}")
        self._inactive.discard(key)
        self._notify()
        return definition

    def deactivate_plugin(self, plugin_id: str) -> tuple[TaskDefinition, ...]:
        """Unload path (section 12.1): the plugin's entries stay but
        resolve closed, each by its own key, until it registers again."""
        retired = tuple(d for d in self._definitions.values() if d.plugin_id == plugin_id)
        if retired:
            self._inactive.update((d.plugin_id, d.id) for d in retired)
            self._notify()
        return retired

    def list(self, plugin_id: str | None = None) -> tuple[TaskDefinition, ...]:
        """Active definitions, id-sorted; per plugin when given."""
        entries = [
            d
            for d in self._definitions.values()
            if (d.plugin_id, d.id) not in self._inactive
            and (plugin_id is None or d.plugin_id == plugin_id)
        ]
        return tuple(sorted(entries, key=lambda d: (d.plugin_id, d.id)))

    def __len__(self) -> int:
        """Active definition count."""
        return len(self.list())

    def __iter__(self) -> Iterator[TaskDefinition]:
        """Iterate the active definitions (id-sorted)."""
        return iter(self.list())
