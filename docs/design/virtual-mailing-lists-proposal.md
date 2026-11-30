# Virtual Mailing Lists: Design Proposal

**Status:** Phase 1 implemented narrowly: newly routed remote lifecycle messages and accepted remote patch messages are materialized in one configured list-inbox Maildir and copied idempotently to the operator delivery Maildir. There is no subscription store, durable delivery ledger, multi-Maildir MUA support, per-agent delivery, or MUA exposure to agents. This builds on `docs/design/internal-agent-mail-workflow.md` and current review-Maildir behavior.

## Summary and recommendation

Introduce a local virtual-list delivery service with explicit subscriptions and a durable per-recipient delivery ledger. The virtual-list structure consists of a list inbox Maildir and a separate delivery Maildir for each recipient. Lifecycle messages and patch messages materialize in the list inbox; each eligible recipient then receives a distinct stored copy carrying the same `Message-ID`, `In-Reply-To`, `References`, and content. Delivery state is per recipient, not encoded by rewriting the message. The operator’s existing `~/.local/state/tgit-review/incoming` Maildir is designated as the operator recipient’s delivery Maildir, not as the list inbox or as the review-series mailbox for these messages. The list inbox plus recipient delivery Maildirs replace the operator review Maildir as the virtual-list structure for lifecycle messages and patches. Agent recipients have their own delivery Maildirs, which may be removed with the agent.

Recommendation: first implement a small virtual-list expander that materializes lifecycle messages and patches in the configured list inbox and delivers copies to configured recipient Maildirs, using stable message identity plus a transactional outbox/recipient ledger. Keep list delivery local and independent of review-series identity and acknowledgement semantics. Treat `~/.local/state/tgit-review/incoming` as the operator recipient’s delivery Maildir; it is no longer the shared destination for lifecycle messages and patches.

## Current project baseline

`mcp_tgit_review.py` installs a Mutt sendmail wrapper. Its `--capture-mail` path reads stdin, stores raw message bytes in a private Maildir (`new/`), and suppresses repeated byte-identical submissions by a SHA-256 filename, including messages moved to `cur/`. That is local capture, not transport or distribution. The importer for patch series parses and validates mbox content and retains review-series identity and provenance separately from general mail. Phase 1 routes accepted patch messages to the list inbox and operator delivery Maildir. Maildir itself does not deduplicate on `Message-ID`; Phase 1 scans each destination before insertion.

`mcp_agent.py` retains remote submission mbox validation and review-series provenance; newly accepted patch messages and remote lifecycle messages now materialize in `TGIT_REVIEW_LIST_INBOX` (default `$XDG_STATE_HOME/tgit-review/list-inbox`, with existing XDG fallback) and are copied to `TGIT_REVIEW_MAILDIR` (default `.../tgit-review/incoming`). Existing files are not moved. Each insertion is idempotent by Message-ID within its destination. Lifecycle source acknowledgement follows successful insertion in both Maildirs; failures surface as event errors for retry. This is not a transactional outbox: a partial insertion can leave one mailbox ahead, and retry completes the other. Review-series manifest/provenance remains in the existing state tree.

## Concepts and identity

Durable ledger semantics below are design targets, not implementation claims. Phase 1 delivery scans each destination Maildir for matching Message-ID before adding, preserving message/thread headers and avoiding duplicates on retries. It has no cross-mailbox transaction or durable ledger. Current capture separately deduplicates raw byte-identical messages.

- **List:** stable address such as `review@localhost`, `agents@localhost`, or `lifecycle@localhost`, with a policy and subscription set.
- **Principal/mailbox:** operator, assistant/orchestrator, or worker identity. A principal can own multiple folders, but each delivery target has a distinct Maildir and acknowledgement namespace.
- **Message:** canonical immutable serialized message; globally unique stable `Message-ID`. Retries and recipient fanout never mint a new ID. Event identity maps deterministically to an ID; incoming messages without one get a recorded generated ID plus a raw-content/source fingerprint to make capture retries safe.
- **Delivery:** `(list_id, message_id, recipient_id, delivery_generation)` record with pending/delivered/error state and timestamps. A uniqueness constraint prevents repeated expansion from making duplicate deliveries. Recipient identity must be stable, not a display name or filesystem path.
- **Read/ack:** recipient-local mutable state keyed by delivery ID. Maildir flags can reflect Mutt read/unread state, but application acknowledgement is a separate explicit operation. Never infer that a worker processed a message because it was fetched or moved from `new/` to `cur/`.

## Addressing and header semantics

List addresses are virtual local destinations resolved by the expander, not worker-specific filesystem paths. The sendmail wrapper passes envelope recipients (including normal sendmail recipient arguments) into a parser; message `To`/`Cc` headers are presentation data and must not silently replace the envelope. Expand aliases only through configured list/subscription policy. Reject or quarantine malformed destinations and report partial errors clearly.

The original author remains in `From`; do not impersonate the list or a recipient. Preserve submitted `To` and `Cc` as the author's original visible audience. Add a `List-ID` and appropriate list headers (`List-Post`, `List-Help`, `List-Archive`, `List-Unsubscribe` only when actually supported) on a list-distributed copy, without inventing unsupported URLs. Set `Reply-To` to the original reply target by default. A list may configure replies to the list, but this is a policy choice and must be explicit; never rewrite author identity. Envelope sender/bounce handling is distinct from `From`, and local capture should surface errors rather than silently claim remote delivery. For local-only lists, a configured `Reply-To: list@localhost` is acceptable if the author can still be reached through preserved headers.

Each recipient copy has the same message bytes/headers wherever possible, including exact `Message-ID` and threading headers. If recipient-specific metadata is needed, store it in the delivery ledger, not by modifying the message; optional private headers must not create divergent Message-IDs. Do not expose hidden subscription addresses in `To`/`Cc`; list visibility policy should decide whether the list address alone appears.

## Subscription, fanout, and idempotency

Subscription records are explicit, versioned, and keyed by list and principal. Changes apply to newly expanded messages unless a documented policy says otherwise. Membership types may include subscribed, muted (future), and suspended; the initial version should implement only subscribed/suspended. Exclude the submitting principal only if a list-specific setting says so; do not implicitly suppress self-mail.

On accepted submission, persist canonical message and an outbox record atomically, then expand against a snapshot of active subscriptions. For each target, write delivery intent before Maildir insertion and mark delivered only after durable insertion. Recovery replays pending intents. A deterministic key based on list/message/recipient (and generation if replay is intentionally allowed) makes retries idempotent. Maildir filenames are storage tokens; deduplication is an application invariant, verified by delivery records and optionally Message-ID scan during migration/recovery. Handle concurrent pumps with a lock or transactional claim. Errors are per-recipient and retryable; do not lose successful recipients because another mailbox is unavailable. Never promise exactly-once external delivery; local at-least-once attempts plus idempotent insertion are the realistic contract.

## Read, fetch, acknowledgement

The operator reads the operator recipient’s delivery Maildir via Mutt; assistant and worker recipients use their own delivery Maildirs/API. Each recipient mailbox has independent Seen/read state. Bounded fetch and explicit processing acknowledgement may be added for non-human consumers; fetch must be non-destructive and acknowledge only through an explicit operation. Moving or expunging files in one recipient Maildir must not change another recipient’s state. Keep retention/expunge separate from acknowledgement and define an audit retention policy.

## Moderation, permissions, and safety

A local list can initially be open to configured local principals, but every sender-to-list authorization rule must be explicit: allowed sender roles, subscription requirement, whether posts from nonsubscribers are rejected or held, and who may approve/reject held mail. Moderation is a persisted state (`pending`, `approved`, `rejected`) with moderator identity/time and an audit trail. Only authorized principals can alter subscriptions, moderate, inspect private recipient mailboxes, or ack on behalf of a recipient. Prevent list loops, excessive fanout, oversized messages/attachments, forged local From claims, and path/address injection. Treat all bodies and attachments as untrusted input; mail delivery must never itself launch arbitrary worker tasks. Lifecycle notifications are generated only for configured event types and subscriber lists, with bounded content and no transcripts/secrets by default.

## Lifecycle events and review replies

Keep event creation/materialization distinct from distribution. Producers (local controller or remote service) create stable event records; a mail adapter renders one canonical message with deterministic Message-ID and threading headers. List subscriptions select recipients, including operator, assistant, and selected workers. A remote event is acknowledged as materialized only after the source event and canonical message are durably recorded locally; each local recipient delivery then has its own ledger state. Remote source acknowledgement must not be confused with recipient processing acknowledgement.

Review PR mail and replies remain associated with their existing series/version and `mcp_tgit_review` mechanisms. Phase 1 materializes accepted patch messages in the configured list inbox and operator recipient Maildir while retaining review-series records, patch validation, and provenance. Other review-specific workflows remain unchanged.

## Options and tradeoffs

**Custom virtual expander (recommended initially):** small footprint, precise local recipient/read/ack semantics, compatibility with existing sendmail capture and Maildir importer, straightforward offline operation. Costs: this project owns subscription, moderation, concurrency, and retry logic; careful tests and state migrations are required.

**Full MTA/list manager:** standard transport and mature list features may be preferable for external email, bounces, authentication, and larger populations. It introduces SMTP/security/operations and may be disproportionate for local agent mail. Re-evaluate when external transport or broad membership is required; keep a local adapter and ledger API so transport can change.

## Phase 1 implementation and Phase 2 contract

Phase 1 configures exactly one list inbox (`TGIT_REVIEW_LIST_INBOX`) and one operator recipient (`TGIT_REVIEW_MAILDIR`). Newly routed remote lifecycle messages and accepted remote patch messages use the same stable Message-ID in both Maildirs. Retries scan each destination and avoid duplicates. Existing Maildir contents are untouched; routing changes apply to future import attempts only. The patch importer continues to validate mboxes and preserve series/revision provenance. Captured outgoing mail and review-specific workflows are not relocated or removed. Delivery is sequential rather than transactional, so errors are reported and source acknowledgement is withheld until both local insertions succeed.

Phase 2 mailbox structure is now specified: configure one parent directory; its direct child directories are the candidate mailboxes. `mcp_mua` may enumerate and select only direct children that validate as Maildirs (`new/`, `cur/`, and `tmp/` directories). It must never treat the parent itself as a mailbox, recurse into descendants, or read an invalid child. Every operation targets exactly one selected child at a time; mailbox IDs/selection resolve only among the validated direct children. Mutt presents these same direct-child Maildirs as separate mailboxes. This is a design contract only; Phase 1 does not modify `mcp_mua`, expose it to agents, or implement multiple-mailbox support.

Phase 2 plan/tests: verify enumeration includes valid direct children and excludes invalid direct children; verify the parent is never returned/opened as a mailbox; create a valid Maildir nested below an invalid direct child and prove enumeration and reads do not recurse to it; verify selecting a direct-child mailbox reads only that child and never another sibling; reject invalid/unlisted mailbox selection without opening it; and confirm Mutt configuration exposes the same children separately. Also retain existing bounded pagination, stable message identity, and acknowledgement behavior within the single selected mailbox. These are required future tests, not Phase 1 implementation claims.

## Staged migration

1. **Inventory and contract tests:** document exact existing spool paths, raw capture behavior, Message-ID handling, importer retry behavior, event ack timing, and review-series reply mapping. Preserve current interfaces.
2. **Canonical ledger in shadow mode:** record captured messages and explicit recipient subscriptions; calculate fanout without delivery. Compare intended operator deliveries with current review imports; detect missing/duplicate IDs.
3. **Deliver a second mailbox:** enable one non-operator target (assistant) for a test list. Insert per-recipient copies, verify idempotent retries and distinct flags/ack. Operator remains on the old path.
4. **Lifecycle routing:** route selected stable-ID lifecycle events to subscribed mailboxes. Persist source materialization separately from per-recipient delivery and processing ack. Keep patch-series path unchanged.
5. **Worker mailboxes and policy:** add worker subscriptions, bounded fetch/ack API, moderation and authorization tests. Never let mail trigger execution automatically.
6. **Operator cutover by list:** route newly accepted lifecycle messages and patches through the list inbox and deliver the operator copy to `~/.local/state/tgit-review/incoming`, designated as the operator recipient’s delivery Maildir. The operator review Maildir is no longer the shared materialization destination for these messages; the list inbox and per-recipient delivery Maildirs are the virtual-list structure. Preserve existing message IDs and review-series identities where applicable, and plan any file relocation explicitly.
7. **Retirement:** only after reconciliation and rollback window, retire redundant capture/import paths per list. Preserve remote patch import and the minimum series/revision provenance it requires until those responsibilities are deliberately migrated; the retired review-query and review-acknowledgement APIs are not part of the virtual-list delivery ledger.

## Open decisions and deployment verification

Choose list address syntax and aliases; subscription administration owner; whether `Reply-To` defaults to author or list; whether read state is Mutt-only or also exposed via API; and the exact policy for moderation.
