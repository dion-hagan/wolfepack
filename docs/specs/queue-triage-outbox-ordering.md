# Queue Triage Spec: Unified Ordering & Defer/Dismiss Across Composer, Callback and Durable Outbox Records

> **Bead:** wp-d62 (Queue triage ordering change keeps user defer and dismiss controls working)
> **Depends on:** wp-bl9.6 (`000b678`) durable child-completion outbox — `packages/wolfeden/callback_outbox.py` + `packages/wolfeden/callback_wiring.py`.
> **Scope:** `packages/wolfeden/queue_triage.py` + `packages/wolfeden/queue_triage_routes.py` ONLY. **Zero** edits to `server.py` or `index.html` (Monolith Freeze §22 untouched).
> **Author:** Cypress (Builder Pup). Written **before** any code change, per the Bead's Done-When.

---

## 1. The three record classes the triage view unifies

The Smart Queue Triage surface (`peek_queue`, the `GET /api/sessions/<id>/queue`
route, the composer-queue sidebar) now projects **three** distinct record classes
into one ordered, defer/dismiss-able list. Each class keeps its existing id prefix
and its existing behaviour; the outbox class is new.

| Class | Id prefix | Source of truth | Persisted where | Lifetime |
| --- | --- | --- | --- | --- |
| **composer** | `q_<12 hex>` | user-authored queued messages | `thread-queues.json` (`threads.<tid>[]`) via `queue_triage.enqueue_message` | durable, user-owned |
| **callback** | `cb_<12 hex>` | in-memory parent-wake / bridge callbacks | `srv._PARENT_WAKE_QUEUES` deques (ephemeral server state) | ephemeral |
| **outbox** | `ob_<12 hex>` | durable child-completion records | `callback-outbox.json` (immutable dedup records) + a **user overlay** in `thread-queues.json` | durable routing record + volatile user overlay |

### 1.1 Composer (`q_*`)

Unchanged. `_make_item` / `_sanitize_item` / `_composer_display` in
`queue_triage.py`. Fields: `id`, `thread_id`, `source="composer"`, `sender`,
`text`, `priority`, `status` (`queued`/`deferred`/`claimed`), `defer_reason`,
`defer_until`, `metadata`, `created_at`, `updated_at`.

### 1.2 Callback (`cb_*`)

Unchanged. `_callback_display` in `queue_triage.py`, fed from
`srv._PARENT_WAKE_QUEUES`. Fields: `id`, `thread_id`, `source="callback"`,
`sender`, `text`, `priority`, `status` (`queued`/`deferred`), `defer_reason`,
`defer_until`, `child_id`, `turn_seq`, `created_at`, `metadata`.

### 1.3 Outbox (`ob_*`) — new projection

A **pure projection helper** `project_outbox_records(audit_records, *, thread_id="", now=None)`
maps each undelivered durable record (as surfaced by `callback_wiring.audit_view`'s
`undelivered` list, or a `callback_outbox.CallbackOutbox.pending()`/`snapshot()`
record) into a triage item. It is **read-only**: it never writes
`callback-outbox.json` and never mutates the immutable dedup record.

The projection carries these fields onto the triage item:

- `id` — `ob_<12 hex>`, derived **deterministically** from the record's stable
  `dedup_id` (`"ob_" + sha256(dedup_id).hexdigest()[:12]`). The same `dedup_id`
  always maps to the same `ob_` id, so the user overlay (below) stays addressable
  across restarts and reroutes.
- `record_class` — `"outbox"`.
- `source` — `"outbox"`.
- `dedup_id` — the immutable outbox dedup id (`cb-<32 hex>`), kept verbatim for
  correlation and for the overlay key derivation.
- `decision` — the routed decision (`deliver_original`, `deliver_verified_leaf`,
  `deliver_successor`, `defer`, `hold`, `skip`).
- `reason` — the routing reason (`target_busy`, `corrupt_child_record`,
  `no_parent_reference`, …).
- `original_parent_id` — the raw provenance parent ref (empty when absent).
- `state` — the durable record state (`pending`, `delivering`, `acked`).
- `delivery_audit` — the delivery-audit outcome list (empty when absent).
- `child_id`, `turn_seq`, `target_id`, `attempts`, `finished_at`, `created_at`,
  `message`, `sender` — carried through with safe defaults when the source record
  omits them (the `audit_view.undelivered` projection omits some of these).
- `text` — a one-line human summary built from `decision`/`reason`/`child_id`
  (falls back to `message` when present).
- `priority`, `status` — **derived** (see §2).
- `can_defer: True`, `can_dismiss: True` — always (see §3).

---

## 2. Deterministic ordering rules

Ordering is a single pure helper `order_triage_items(items, *, now=None)` that
returns a **new** list (never mutates its input). It is a stable sort on a tuple
key, applied to the combined per-thread item list. Ties are broken fully
deterministically so the same input always yields the same output.

### 2.1 Sort key (in order of precedence)

1. **`status_rank`** — actionable work before parked work:
   - `0` — active / actionable: `queued`, `pending`, `delivering`, `claimed`.
   - `1` — held / blocked: `held`, `blocked` (a durable outbox record that cannot
     be delivered yet and needs attention or an automatic retry).
   - `2` — deferred: `deferred` (user snoozed, or an outbox record the user
     deferred via the overlay).
   Active actionable items therefore precede deferred items; held/blocked sit
   between them.
2. **`priority_rank`** — `high` = `0`, `normal` = `1`, `low` = `2`
   (reuses the existing `PRIORITY_RANK`). Outbox records get a derived priority
   (§2.2).
3. **`record_class_rank`** — within equal priority, the class/actionability band:
   - `0` — needs attention first: an outbox record whose `decision` is `hold`
     (durably held, needs a decision) **or** a **high-priority** composer item.
   - `1` — routine actionable: a normal/low composer item, an active callback, or
     a deliverable / defer-busy outbox record (ready or waiting to deliver).
   - `2` — non-actionable / audit-only: an outbox record whose `decision` is
     `skip`, or whose `state` is `acked` (purely informational).
4. **`created_at` ascending** — earliest first (ISO-8601 UTC strings sort
   lexicographically; an empty/missing stamp sorts last within its band).
5. **`id` ascending** — final deterministic tiebreak (lexicographic on the
   `q_`/`cb_`/`ob_` prefixed id).

### 2.2 Derived outbox `priority` and `status`

The projection derives `priority` and `status` from the record's `decision` and
the user overlay, so the generic ordering rules apply uniformly:

- Overlay deferred and not yet expired → `status="deferred"` (rank 2), regardless
  of decision.
- `decision == "hold"` → `status="held"` (rank 1), `priority="high"`.
- `decision == "defer"` (target busy, will auto-retry) → `status="queued"`
  (rank 0), `priority="normal"`.
- `decision` in the deliver set → `status="queued"` (rank 0), `priority="normal"`.
- `decision == "skip"` or `state == "acked"` → `status="queued"` (rank 0),
  `priority="low"` (audit-only band, `record_class_rank=2`).

### 2.3 Backward compatibility

`order_triage_items` is applied to the combined `items` list produced by
`peek_queue`. The per-class sub-lists (`composer`, `callbacks`) keep their existing
order and content; only the unified `items` list (and the opt-in outbox merge)
uses the new deterministic ordering (adding additive `record_class`, `can_defer`,
and `can_dismiss` keys on every item). With no outbox records present `counts` is
unchanged unless `include_outbox=True` (which adds an `outbox` count key). Existing
`q_*`/`cb_*` claim order (`batch_claim`), defer, revive and cancel behaviour is
untouched.

---

## 3. User `defer` and `dismiss` for every record class

Every triage item exposes `can_defer: True` and `can_dismiss: True` so the UI can
render both controls for all three classes.

### 3.1 `defer` — snooze with `until` / `reason`

- **Composer (`q_*`)** and **callback (`cb_*`)**: unchanged. `defer_item(tid, id,
  reason=…, defer_seconds=…, defer_until=…, undefer=…)` sets `status="deferred"`
  (or the callback's `deferred` flag), stores `defer_reason` / `defer_until`, and
  auto-revives on `peek_queue` once `defer_until` passes. Indefinite when neither
  `defer_seconds` nor `defer_until` is given.
- **Outbox (`ob_*`)**: `defer_item` recognises an `ob_<12 hex>` id and writes a
  **user overlay** entry (see §3.3) instead of touching the immutable record.
  `defer_until` / `defer_seconds` / `reason` are honoured exactly as for composer;
  `undefer=True` clears the overlay deferral. An expired overlay deferral is
  auto-revived on the next `peek_queue` (same revival semantics as composer).

### 3.2 `dismiss` — hide / ack from the triage view

- **Composer (`q_*`)** and **callback (`cb_*`)**: unchanged. `cancel_item(tid, id)`
  removes the item from the queue (composer list or wake deque) and discards the
  callback dedup key. `LookupError` when absent.
- **Outbox (`ob_*`)**: `cancel_item` recognises an `ob_<12 hex>` id and writes a
  **dismissed** flag into the user overlay. The durable `callback-outbox.json`
  record is **never** mutated or deleted — dismissal is a view-layer concern only.
  A dismissed record is filtered out of `peek_queue`'s output until the user
  un-dismisses (a subsequent `defer_item(…, undefer=True)` on the same id clears
  both the deferral and the dismissal, restoring it).

### 3.3 The durable outbox overlay (never corrupts the dedup record)

User defer/dismiss state for `ob_*` records lives in a **separate overlay**, not in
the immutable outbox:

- **Storage:** a new top-level `outbox_overlay` key in `thread-queues.json`
  (the same file that already persists composer items), shaped
  `{"<ob_id>": {"deferred": bool, "dismissed": bool, "defer_until": str|null,
  "defer_reason": str, "updated_at": str}}`. Loaded by `_ensure_loaded_locked`,
  written atomically by `_persist_locked`, cleared by `_reset_queue_triage_state`.
  A pre-wp-d62 file without the key loads as an empty overlay (backward
  compatible).
- **Addressing:** the overlay is keyed by the derived `ob_<12 hex>` id, which is a
  pure function of the record's `dedup_id`, so it survives restarts and parent
  reroutes.
- **Immutability guarantee:** reading, deferring, dismissing or reviving an
  `ob_*` record **never** writes `callback-outbox.json`. The outbox file stays the
  single source of truth for routing/dedup; the overlay is the single source of
  truth for user view state. The two never cross-write.
- **Expiry revival:** an overlay deferral whose `defer_until` has passed is
  cleared (record returns to its derived active/held status) on the next
  `peek_queue`, persisted like composer revival.

### 3.4 HTTP surface

- `GET  /api/sessions/<tid>/queue?include_outbox=1` — merges projected `ob_*`
  records (fetched via `callback_wiring.audit_view`) into the ordered list; adds
  an `outbox` count. Without `include_outbox=1` the response keeps the existing
  top-level keys, per-class sub-lists, and `counts` (with additive `record_class`,
  `can_defer`, and `can_dismiss` fields on each item and deterministic ordering on
  the unified `items` list).
- `POST /api/sessions/<tid>/queue/<item_id>/defer` — unchanged route; works for
  `q_*`, `cb_*` and `ob_*` ids (the store helper decides the class).
- `DELETE /api/sessions/<tid>/queue/<item_id>` — unchanged route; cancels
  `q_*`/`cb_*` and overlay-dismisses `ob_*`.
- Store errors map as before: `LookupError` → 404 `not_found`, `ValueError` →
  400 `invalid_request`. Demo mode and auth fencing are unchanged.

---

## 4. Acceptance

1. This spec exists at `docs/specs/queue-triage-outbox-ordering.md` and names all
   three record classes, the exact ordering key, and the defer/dismiss guarantee
   (including the "overlay never mutates `callback-outbox.json`" rule).
2. `order_triage_items` and `project_outbox_records` are pure, deterministic, and
   covered by `tests/test_wp_d62_queue_triage_ordering.py`.
3. Defer (with expiry revival) and dismiss work for `q_*`, `cb_*` and `ob_*` at
   both the Python-helper and HTTP-route level; dismissing/deferring an `ob_*`
   record leaves `callback-outbox.json` byte-identical.
4. `tests.test_queue_triage` and `tests.test_composer_queue_ui` stay fully green;
   `scripts/check-monolith-freeze.py --strict` passes (no `server.py` /
   `index.html` edits).