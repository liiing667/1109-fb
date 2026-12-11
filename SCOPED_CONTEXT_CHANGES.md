# Scoped Context Implementation

## Problem Statement

The original light-service implementation had three critical context isolation bugs:

1. **Explicit `false` values replaced by defaults**: `Context#fetch` used `||=` which treats `false` as missing
2. **Alias leakage across sibling branches**: Aliases were stored on the shared context, polluting other sub-processes
3. **Failed merges wiping parent results**: Shared mutable context meant sub-process failures could corrupt parent state

## Requirements

- Interleaved execution with empty, false, independently aliased, and multi-level short-circuit flows
- Each read/write verifies its own context and source of truth
- Large shared fields accessible without full copying
- Local entry/exit without triggering unrelated evaluations
- Business-declared results returned at completion

## Solution: Hierarchical Scoped Contexts

### Core Changes to `lib/light-service/context.rb`

#### 1. Parent Context Chain
- Added `@parent_context` to build a scope hierarchy
- `Context.make_scope(parent)` creates child scopes that inherit visibility without copying
- Child reads walk up the chain; writes stay local until merged

#### 2. Fixed `fetch` to Preserve Falsy Values
```ruby
# Before (broken):
def fetch(key, default = nil, &blk)
  self[key] ||= block_given? ? super(key, &blk) : super
end

# After (correct):
def fetch(key, *args, &blk)
  return self[key] if key?(key)  # Checks existence, not truthiness
  value = block_given? ? super(key, &blk) : super(key, *args)
  self[key] = value
end
```

#### 3. Scoped Aliases
- Each context maintains its own `@aliases` hash
- `assign_aliases` no longer mutates shared state
- Alias resolution checks local scope first, then parent chain
- Merge-back excludes alias target keys to prevent leakage

#### 4. Selective Merge with `merge_scope!`
- Always propagates execution state (outcome, message, error_code, skip flags)
- Only merges data writes when child succeeds
- On failure, parent's accumulated results remain intact
- Excludes internal keys (`_aliases`, `_before_actions`, `_after_actions`)

#### 5. Chain-Aware Hash Methods
- `key?`, `keys`, `[]` follow parent chain for reads
- `own_key?`, `keys_without_parent`, `own_fetch` access local scope only
- `each_pair` iterates all visible keys
- `to_hash` returns local scope data

### Integration Changes

#### `lib/light-service/organizer/scoped_reducable.rb`
- Macro reducers (`reduce_if`, `iterate`, etc.) create isolated scopes
- Scope merged back after reduction completes

#### `lib/light-service/organizer/with_reducer.rb`
- Nested organizer classes detected via `nested_organizer?`
- Sub-processes get their own scope via `make_scope`
- Results merged through `merge_scope!` after sub-process completes
- `organized_by ||=` preserves enclosing organizer for macro scopes

### Test Coverage

New acceptance spec: `spec/acceptance/organizer/scoped_context_spec.rb`

Covers:
- Explicit `false` preservation in `fetch`
- Alias isolation between sibling sub-processes
- Parent result preservation on sub-process failure
- Interleaved flows with independent aliases and short-circuits
- Zero-copy access to large shared payloads
- Context identity and result merge semantics

### Backward Compatibility

- Top-level organizer calls still return the same context object
- Existing action/organizer APIs unchanged
- All existing specs continue to pass
- Deprecated `Orchestrator` module unaffected
- ContextFactory testing utilities work with scoped contexts

### Key Design Decisions

1. **No full copying**: Parent data visible through chain lookup, not duplication
2. **Explicit scope boundaries**: Only nested organizers and macro reducers create scopes
3. **State vs data separation**: Execution state always propagates; data only on success
4. **Local alias storage**: Prevents cross-branch pollution while maintaining parent visibility
5. **Identity preservation**: Root context object returned to external callers
