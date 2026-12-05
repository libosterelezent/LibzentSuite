Data flow
=========

Inbound message
---------------

.. code-block:: text

   discord.py-self / SimWorld event
      → adapters.model.convert_message()      (ONE non-blocking conversion)
      → DiscordMessage (frozen rich DTO + raw escape hatch)
      → MessageReceived(flat fields + .message) → EventBus
      → plugin dispatch (per-account, error-isolated)
      → audit 'in' row (content preview + embed/component counts)

Outbound action (message / dm / reaction / button / edit / delete / reply / forward / ack / remove_reaction)
-------------------------------------------------------------------------------------------------------------

.. code-block:: text

   PluginServices.send_message() → scheduler.submit()      [TaskQueued]
      → admission chain: ONE Task Runtime wire execution per account
      → RateLimitManager.acquire(): lane → server cooldowns →
        pacing (per-task (account,action) + group shared clock) → jitter
      → AccountManager.send_hook() (cache validation; DM resolved
        memory → api_cache → ONE client call)
      → adapter → audit + history + TaskCompleted (exactly-once)

Read (search / history / pins / profile / mutual friends)
---------------------------------------------------------

.. code-block:: text

   PluginServices.search_messages() → RateLimitManager.acquire('read')
      → adapter call — no scheduler dispatch (reads return data, not a
      task id, so the caller owns the retry); a read 429 is reported
      to the limiter and the next read waits it out

Management
----------

CLI ``run_command`` / Discord ``@account <cmd>`` (mention prefix) all
resolve to the same :class:`core.api.ControlAPI` methods; persistence and
validation happen once, below the facade.

Deep version: ``knowledgebase/DATA_FLOW.md`` (if you maintain a local
knowledgebase — not shipped in a fresh clone).
