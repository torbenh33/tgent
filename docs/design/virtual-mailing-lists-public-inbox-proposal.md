# Virtual Mailing Lists and public-inbox: Design Proposal

**Status:** proposal only; no runtime behavior is changed here. This builds on `docs/design/internal-agent-mail-workflow.md` and current review-Maildir behavior. The mailing-list expander, ledger, moderation, and public-inbox bridge below do not exist in current runtime code.

## Summary and recommendation

Introduce a local list/delivery service with explicit subscriptions and a durable delivery ledger. A submission is one immutable RFC 5322 message; each eligible mailbox gets its own stored copy carrying the same `Message-ID`, `In-Reply-To`, `References`, and content. Delivery state is per recipient, not encoded by rewriting the message. Keep the operator’s review Maildir usable by Mutt, add separate assistant/orchestrator and worker Maildirs, and expose explicit fetch/ack operations to non-human consumers.

Treat **public-inbox as an optional archive, thread/index/search interface and interoperability endpoint**, not the MTA, subscription database, delivery queue, or read/ack authority. Its known design is an email mailing-list archive with public web/Atom interfaces and a Git-backed archive format; it can ingest messages from list traffic and offers search/thread browsing. It is not a Maildir delivery agent and its archive presence/read status cannot prove delivery or processing by any recipient. Public-inbox deployments commonly use NNTP and HTTP interfaces; exact enabled protocols, ingestion topology, retention, and access control depend on deployment and must be verified before adoption. Do not assume a public archive is private merely because the source application is local.

Recommendation: first implement a small virtual list expander over existing captured mail and event sources, using stable message identity plus a transactional outbox/recipient ledger. Add a public-inbox bridge only for lists whose archive/search value outweighs operational and privacy costs. This keeps the application’s semantics and local operation independent of a separately deployed archive stack.

## Current project baseline

`mcp_tgit_review.py` installs a Mutt sendmail wrapper. Its `--capture-mail` path reads stdin, stores raw message bytes in a private Maildir (`new/`), and suppresses repeated byte-identical submissions by a SHA-256 filename, including messages moved to `cur/`. That is local capture, not transport or distribution. The importer for patch series parses and validates mbox content and imports patch messages into the review Maildir; it has review-series identity, provenance, and acknowledgement separate from general mail. Maildir itself does not deduplicate on `Message-ID`.

`mcp_agent.py` imports remote submission mboxes and lifecycle messages into the same review Maildir. Lifecycle events are acknowledged remotely after local insertion, while the current event insertion uses `Maildir.add`; crash/retry safety therefore depends on stable event IDs/Message-IDs and importer-side duplicate checks, not a universal Maildir guarantee. Existing docs propose stable event IDs, batch fetches, and explicit acknowledgement, and explicitly distinguish future intake from review replies. Preserve these boundaries.

## Concepts and identity

All identity, ledger, and delivery semantics below are design targets, not implementation claims. Current capture deduplicates raw byte-identical messages; patch import uses Message-ID where available; remote lifecycle import has a narrower remote-event acknowledgement path. None provides general list delivery or exactly-once semantics.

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

Operator reads via Mutt and its Maildir flags. Assistant and workers fetch bounded batches from their own mailbox/API, with stable delivery IDs, pagination, metadata and body limits. Fetch is non-destructive and does not acknowledge. `ack(delivery_ids)` validates mailbox ownership and records processing acknowledgement; optional `mark_read` is separate. Unacknowledged messages remain retrievable after restart. Repeated fetch returns the same delivery identity and message ID. Moving/expunging files in Mutt must not change another recipient’s state. Keep retention/expunge separate from ack and define an audit retention policy.

## Moderation, permissions, and safety

A local list can initially be open to configured local principals, but every sender-to-list authorization rule must be explicit: allowed sender roles, subscription requirement, whether posts from nonsubscribers are rejected or held, and who may approve/reject held mail. Moderation is a persisted state (`pending`, `approved`, `rejected`) with moderator identity/time and an audit trail. Only authorized principals can alter subscriptions, moderate, inspect private recipient mailboxes, or ack on behalf of a recipient. Prevent list loops, excessive fanout, oversized messages/attachments, forged local From claims, and path/address injection. Treat all bodies and attachments as untrusted input; mail delivery must never itself launch arbitrary worker tasks. Lifecycle notifications are generated only for configured event types and subscriber lists, with bounded content and no transcripts/secrets by default.

## Lifecycle events and review replies

Keep event creation/materialization distinct from distribution. Producers (local controller or remote service) create stable event records; a mail adapter renders one canonical message with deterministic Message-ID and threading headers. List subscriptions select recipients, including operator, assistant, and selected workers. A remote event is acknowledged as materialized only after the source event and canonical message are durably recorded locally; each local recipient delivery then has its own ledger state. Remote source acknowledgement must not be confused with recipient processing acknowledgement.

Review PR mail and replies remain associated with their existing series/version and `mcp_tgit_review` acknowledgement mechanism. A list copy may be made for a review list, but do not replace review-series records, patch validation, or reply association with archive search. Keep operator review Maildir and its established behavior intact throughout migration.

## Where public-inbox fits

Public-inbox is well suited to an archive role: immutable message-ID-based message collection, threading, search, web presentation, and export/replication through Git-oriented archive data; the project also provides NNTP and HTTP-facing capabilities in supported configurations. It can make list history discoverable without forcing every consumer to share one Maildir. A bridge can submit each canonical list message once to public-inbox after acceptance, using the original `Message-ID`, and let public-inbox index/thread it. Replays must retain IDs; bridge state should track successful ingestion or tolerate and test duplicate ingestion behavior.

It should **not** be authoritative for current subscriptions, per-recipient delivery, read/unread flags, worker acknowledgement, moderation decisions, or whether an event has been processed. Public-inbox’s archive and search model is not equivalent to per-user mailbox state. Treat archive ingestion as an independent projection from the canonical message/outbox. If archive ingestion fails, recipient deliveries need not fail; retry the archive projection separately. If public-inbox is adopted, verify version-specific ingress mechanisms, duplicate handling, private-list access controls, data deletion/retention expectations, Git replication visibility, and whether NNTP/HTTP endpoints are enabled; these are deployment checks, not assumptions of this proposal.

Interop choices:
1. **Outbound bridge:** deliver locally, then feed accepted canonical messages to a private/public-inbox instance using its documented ingestion mechanism. Simplest initial integration; archive is downstream.
2. **SMTP/LMTP bridge:** if a real MTA is later introduced, deliver to list expansion and archive ingestion as separate recipients/transport targets. Do not make public-inbox the SMTP list exploder without validating supported configuration and operational semantics.
3. **Import existing archive:** an administrative importer can read public-inbox-exported Git/archive data and deduplicate by Message-ID; it must not synthesize recipient acks.
4. **No bridge:** retain local Maildirs and project search until archive hosting, access control, and maintenance are justified.

The Git-backed archive can provide durable portability and replication, but it is an archive representation, not this project's canonical event ledger or the operator's working Git repository. Keep archive repositories separate from project code and any worker submission refs.

## Options and tradeoffs

**Custom virtual expander (recommended initially):** small footprint, precise local recipient/read/ack semantics, compatibility with existing sendmail capture and Maildir importer, straightforward offline operation. Costs: this project owns subscription, moderation, concurrency, retry, and archive bridge logic; careful tests and state migrations are required.

**Public-inbox-centered list:** mature archive/thread/search and standard-facing interfaces, useful for human-scale public or shared review discussions. It does not by itself supply the desired independent recipient Maildirs and processing acknowledgements. Running and securing it adds services, storage, and integration; using it as system of record conflates archive visibility with delivery state.

**Full MTA/list manager:** standard transport and mature list features may be preferable for external email, bounces, authentication, and larger populations. It introduces SMTP/security/operations and may be disproportionate for local agent mail. Re-evaluate when external transport or broad membership is required; keep a local adapter and ledger API so transport can change.

## Staged migration

1. **Inventory and contract tests:** document exact existing spool paths, raw capture behavior, Message-ID handling, importer retry behavior, event ack timing, and review-series reply mapping. Preserve current interfaces.
2. **Canonical ledger in shadow mode:** record captured messages and explicit recipient subscriptions; calculate fanout without delivery. Compare intended operator deliveries with current review imports; detect missing/duplicate IDs.
3. **Deliver a second mailbox:** enable one non-operator target (assistant) for a test list. Insert per-recipient copies, verify idempotent retries and distinct flags/ack. Operator remains on the old path.
4. **Lifecycle routing:** route selected stable-ID lifecycle events to subscribed mailboxes. Persist source materialization separately from per-recipient delivery and processing ack. Keep patch-series path unchanged.
5. **Worker mailboxes and policy:** add worker subscriptions, bounded fetch/ack API, moderation and authorization tests. Never let mail trigger execution automatically.
6. **Operator cutover by list:** route newly accepted messages to operator Mutt Maildir through the same expander; retain compatibility address and legacy imports. Avoid relocating existing files or changing IDs.
7. **Optional archive bridge:** pilot a private public-inbox instance with non-sensitive test traffic; validate privacy, ingestion, retries, threading, retention, and restore before enabling selected lists. Archive failures must not block local delivery.
8. **Retirement:** only after reconciliation and rollback window, retire redundant capture/import paths per list. Keep review importer and review acknowledgment semantics unless separately redesigned.

## Open decisions and deployment verification

Choose list address syntax and aliases; subscription administration owner; whether `Reply-To` defaults to author or list; archive privacy/retention; whether read state is Mutt-only or also exposed via API; and the exact policy for moderation. Before public-inbox deployment, verify supported version, local ingestion command/protocol, web/NNTP exposure, authentication, TLS/network boundaries, backup/restore, duplicate behavior, and whether archive data is replicated or publicly accessible. This proposal relies only on the general known archive/thread/search/Git and available NNTP/HTTP capabilities; it does not assert a particular local deployment or configuration.
