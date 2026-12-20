core — framework
================

Control facade
--------------
.. autoclass:: libzentsuite.core.api.ControlAPI
   :members:

Composition
-----------
.. automodule:: libzentsuite.core.bootstrap
   :members:

Event bus
---------

.. automodule:: libzentsuite.core.event_bus
   :members:

Accounts
--------
.. automodule:: libzentsuite.core.account_manager.manager
   :members: Account, AccountRuntime, AccountStatus, AccountManager

Rate limiting
-------------
.. automodule:: libzentsuite.core.rate_limit_manager.engine
   :members: RateLimitManager, Grant, DEFAULT_ACTION_INTERVALS
.. automodule:: libzentsuite.core.rate_limit_manager.policies
   :members: RatePolicy, parse_scope, MIN_ACTION_INTERVAL

Task scheduler
--------------
.. automodule:: libzentsuite.core.task_scheduler.scheduler
   :members: TaskScheduler
.. automodule:: libzentsuite.core.task_scheduler.tasks
   :members: Task

Settings & config
-----------------
.. automodule:: libzentsuite.core.settings_manager
   :members: Setting, SettingsManager, ACCOUNT_SETTINGS
.. automodule:: libzentsuite.core.config
   :members: load_config, ProjectConfig

Access management (admin panel store)
--------------------------------------
.. automodule:: libzentsuite.core.access_manager
   :members: AccessManager, PREFIX_MODES, DEFAULT_ACCOUNT_ROW

Credentials views
-----------------
.. automodule:: libzentsuite.core.credentials
   :members: Credentials, PluginCredentialsView

``AccountPluginServices.credentials`` returns ``PluginCredentialsView``:
the owner ids and nothing else. The ``Credentials`` object the account
manager was constructed with never crosses the plugin boundary (its
``.env`` view holds every account's legacy token); the former
``core.framework_credentials.FrameworkCredentials`` wrapper was never
constructed anywhere and has been removed.

direct account→plugin assignment (``account_plugins`` table; see
``ControlAPI.accounts_plugin_assign`` / ``accounts_plugins_set``).
Per-plugin **setting** profiles ARE implemented:
``ControlAPI.plugin_profiles_*`` over the ``plugin_profiles`` table
(migration v7), with the channel-scope convention owned by
``libzentsuite.core.plugin_scopes``.

Plugins
-------
.. automodule:: libzentsuite.core.plugin_manager.manager
   :members: PluginManager
.. automodule:: libzentsuite.core.plugin_base
   :members: PluginBase, PluginContext, PluginServices
.. automodule:: libzentsuite.core.plugin_scopes
   :members: validate, channel_allowed, CHANNELS_KEY

Logging
-------
.. automodule:: libzentsuite.core.logging_service
   :members: LogService, ServiceLogger, StdlibBridge,
             attach_stdlib_bridge, detach_stdlib_bridge, configure_stderr

Audit
-----
.. automodule:: libzentsuite.core.audit
   :members: AuditRecorder, format_audit

Errors
------
.. automodule:: libzentsuite.core.errors
   :members:
