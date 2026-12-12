# Expects-Defaults Lifecycle Changes

## Problem Statement

Defaults for optional expected keys are materialized during the prepare
phase of `Action.execute`, drawing from three candidate sources for the
same business value: the `default:` configuration, the action's input,
and the exact results of the previous step. Three defects existed:

1. **Temporary defaults were retained after cleanup.** Once a default
   was written into the context, nothing tracked it. When the run was
   cancelled (failure, `skip_remaining!`, rollback), the plain context
   kept the temporary default even though the action's work was
   discarded.
2. **Cancelled rounds produced side effects.** Defaults were
   materialized before the `stop_processing?` check, so actions that
   would never run still wrote temporary values into the context, and
   the caller's own plain hash was mutated as a side effect.
3. **Explicit values could be mistaken for missing ones.**
   `Context#fetch` used `||=`, so an explicitly stored `nil`/`false`
   was treated as absent and could be overwritten by a block default.
   Re-assigning aliases (every scoped round) also overwrote alias keys
   that had been explicitly written.

## Requirements Verified

* Explicit override: a provided value always wins over a default.
* Business-empty: explicitly provided `nil`/`false` counts as provided.
* Legal default: a genuinely missing key receives the declared default.
* Previous step without result: the default fills in for the next step.
* Partial work cancelled: temporary defaults of the cancelled run - and
  only that run - are discarded; later rounds never materialize them.
* Independent next round: every run re-derives its defaults; the
  caller's hash is never polluted by temporary material.
* Every final value has a traceable source (`Context#default_fills`
  plus a `defaults:` line in the organizer audit log).
* Tracking cost grows with the action's own defaults, not with the
  number of unrelated actions or context keys.

## Changes

### `lib/light-service/action.rb`

* `create_action_context` builds the `LightService::Context` first and
  only then materializes usable defaults into it, so the caller's plain
  hash is never mutated. It returns early when the context already
  stopped processing - a cancelled round produces no temporary
  material.
* Each run records exactly the keys it filled
  (`Context#track_default_fill`) at O(own defaults) cost.
* After the run, `discard_default_fills_if_stopped` removes precisely
  this run's fills when the context ended up stopped (failure or
  skip). Values the action replaced with its own writes are kept.

### `lib/light-service/context.rb`

* `default_fills` / `current_default_fill` / `track_default_fill` /
  `discard_default_fill` implement per-run provenance and scoped
  cleanup.
* `fetch` is presence-based: an explicitly stored value (even `nil` or
  `false`) is returned as-is and never overwritten by a default.
* `assign_aliases` no longer overwrites an alias key that is already
  explicitly set when aliases are re-assigned in later rounds.

### `lib/light-service/organizer/with_reducer_log_decorator.rb`

* The audit log lists the keys an action filled from defaults
  (`[LightService] -   defaults: :key`), so every value in the final
  context can be traced to its source.

### `spec/acceptance/expects_defaults_lifecycle_spec.rb`

* Acceptance coverage for all scenarios above.
