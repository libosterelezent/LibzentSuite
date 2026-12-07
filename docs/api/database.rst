database — persistence
======================

.. automodule:: libzentsuite.database.db
   :members: Database
.. automodule:: libzentsuite.database.models
   :members: AccountRecord, PluginMetadata, RatePolicyRecord
.. automodule:: libzentsuite.database.repositories.accounts
   :members: AccountsRepository
.. automodule:: libzentsuite.database.repositories.account_plugins
   :members: AccountPluginsRepository
.. automodule:: libzentsuite.database.repositories.plugin_profiles
   :members: PluginProfilesRepository
.. automodule:: libzentsuite.database.repositories.cache
   :members: CacheRepository
.. automodule:: libzentsuite.database.repositories.logs
   :members: AuditRepository, LogRepository
.. automodule:: libzentsuite.database.repositories.tasks
   :members: TaskHistoryRepository

Schema/migrations: ``knowledgebase/DATABASE.md`` (tables, indexes,
pruning, cascades, secrets policy) — committed with the repository.
