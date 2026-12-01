# Internal Agent Mail Workflow: implementation and proposals

This document distinguishes the mail behavior that exists today from future agent-mail workflow ideas. The implementation is local Maildir capture/import and review handling; the persistent conversational agent, general sendmail intake, event-mail generation for every lifecycle event, and list fan-out described later are not implemented here. No Internet mail transport is provided by the inspected code.

## Implemented behavior (repository baseline)

### Review mail and patch series (`mcp_tgit_review.py`)

The review server's `--capture-mail` mode reads message bytes from stdin and stores them in the configured private Maildir (`TGIT_REVIEW_MAILDIR`, otherwise the `tgit-review` state directory's `incoming`). The server creates its state/Maildir directories with mode 0700. Capture deduplicates byte-identical submissions using a SHA-256-derived filename; it does not deliver mail to recipients or route messages to agents. The Mutt sendmail wrapper is therefore a local capture hook, not a general MTA.

Patch export creates mbox review series and records manifests/revisions and patch Message-IDs. Imported patch messages are placed in that same review Maildir only when their Message-ID is not already present; messages without IDs do not get that Message-ID-based suppression. Review replies are read from the Maildir and associated with known patches through `In-Reply-To`/`References`; review acknowledgement is recorded against the series manifest. This review-series identity and acknowledgement are not a general mailbox processing ledger. The default `Reply-To` for exported patches is `agent <agent@localhost>` (overridable with `TGIT_REVIEW_REPLY_TO`); this does not imply an implemented conversational-mail router.

### Remote imports (`mcp_agent.py`)

In remote mode, `fetch_pending_agent_mail` fetches remote submissions and lifecycle event mail. Submission mboxes are handed to the review importer under remote agent/version series IDs. Lifecycle messages are inserted into the review Maildir, and the remote event is acknowledged after insertion is attempted successfully; an existing matching Message-ID suppresses reinsertion. This is specific remote review/event import behavior, not general mail synchronization or proof of exactly-once delivery. A halted remote patch can also create a concise operator notice in the same Maildir. The inspected path does not establish that every local or remote agent event generates mail.

### Standalone MUA MCP server (`mcp_mua.py`)

**Phase 2 mailbox-directory contract (planned, not implemented):** configure one parent directory whose direct child directories are the mailbox candidates. Enumerate/select only direct children that validate as Maildirs with `new/`, `cur/`, and `tmp/` directories. Never treat the parent as a mailbox, recurse, or read invalid children. Each operation applies to exactly one selected child. Mutt must show those same child Maildirs as separate mailboxes. Required tests: valid/invalid direct-child enumeration; parent exclusion; nested valid Maildir under invalid child ignored (no recursion); isolated per-child reads/acks; and rejection of invalid/unlisted selections without reading their contents. Existing single-Maildir behavior remains the implemented baseline; this contract is a Phase 2 plan, not a claim that multi-Maildir MUA support exists.

`tgit-mail-mua` (also runnable as `python -m mcp_mua`) is a separate MCP server for an already-existing Maildir, selected with optional default `--maildir`, and both tools accept a per-call `maildir` override. It validates each selected path for existing `new/`, `cur/`, and `tmp/` directories; the default is only used when a call omits `maildir`. `read_all_new_mail` lists unacknowledged messages from both `new/` and unseen `cur/`; reading is non-mutating and supports bounded pagination (default limit 100, maximum 1000). It exposes parsed headers/body and reports malformed messages. Message identity is the valid `Message-ID`, or `sha256:<digest>` of the raw bytes when the header is absent/invalid. `acknowledge_mail` accepts one ID or a list, marks matching files Seen (`S`), and is repeatable; an unknown ID yields an error. `wait_for_mail` polls for visible unacknowledged mail (one-second interval), returning matching parsed records or an empty timeout result. Its timeout defaults to 30 seconds, accepts 0–3600 seconds, and cannot wait indefinitely; poll intervals are bounded to 0.05–30 seconds. A per-Maildir flock serializes this server's scans/acks. Maildir producers still need normal atomic Maildir delivery. This MUA reads and marks local mail only: it does not send, import, route, create mailboxes, or itself synchronize with a remote host. Seen state is shared Maildir state, not a separate per-consumer acknowledgement ledger.

## Phase 4: authenticated virtual-mail posting

The worker's `mcp_mta` tool is a local virtual-mail operation, not SMTP/sendmail transport. It sends only through the authenticated `agent.mail.send` controller IPC handler: the controller binds the caller's agent ID from its per-agent handler closure, never from tool parameters. The tool takes an explicit configured destination name, subject and body; optional `to`/`cc` values are presentation headers only and cannot select a delivery address. Workers may post only to lists whose trusted controller configuration includes their ID. The main agent may post to those lists and to its own explicitly configured destination. Authorization failures are errors; no path or arbitrary destination is accepted.

List posts materialize in the Phase 1 list inbox only and never copy to agent Maildirs, operator incoming Maildir, or individual recipients. There is no fan-out in this phase; a later consumer may implement it. Remote list-inbox acknowledged items are retained for 30 days by default, configurable as `[settings].list_inbox_retention_days` in the main TOML selected by `TGIT_AGENT_LLM_CONFIG`; no retention environment-variable override is supported. They are best-effort cleaned during fetch; unacknowledged `new/` items remain indefinitely. Remote fanout limitations remain. Stable Message-ID plus a serialized Maildir scan/insertion suppresses retries. No outgoing Maildir or external transport is used. The controller owns list-inbox path/configuration and the per-agent identity boundary; callers cannot override either.

## Future workflow proposal (not implemented)

The sections below retain design goals and choices for a future agent mail workflow. Their descriptions are proposals, not claims about current runtime behavior. In particular, the fixed intake address, persistent conversation agent, routing replies from agent/event IDs, universal stable event IDs, remote batch import of all event mail, deduplication policy for arbitrary incoming messages, and the listed acceptance criteria remain to be designed and implemented. The current `agent@localhost` Reply-To is for review correspondence and does not currently perform those routing semantics.

## Goals

- Let a user start and converse with agents by sending mail through Mutt.
- Generate a mail for each agent-system event, including events produced on the remote side.
- Route replies deterministically from the `Message-ID` being replied to.
- Keep a conversation agent's history, while distinguishing it from ordinary task agents.
- Support the existing mode switch: agents run either locally or remotely, with one active ID namespace.
- Reuse the project repository containing `mcp_agent` as the default agent context.

## Basic model

The recipient is a fixed local entry point: `agent@localhost`. It is not a per-agent address. The local sendmail implementation ingests the message and the agent-mail workflow decides whether it starts a conversation or continues one.

- A message **without `In-Reply-To`** starts a fresh, persistent conversation agent. A fresh LLM agent interprets the mail; it can reply directly or start ordinary task agents as needed. The conversation agent retains its history for later replies.
- A message **with `In-Reply-To`** is routed only by looking up the referenced `Message-ID`. It is not routed by subject, recipient guesses, or body text.
- If the referenced `Message-ID` is unknown, return a mechanical “unknown recipient” response. Do not reinterpret it as a new task.
- The default repository context is always the project root containing `mcp_agent`. The agent can choose an appropriate fresh checkout/branch (for example, based on `main`); submodules remain within that project context.

The local/remote mode is global for the active system: agents are either all local or all remote. Consequently, agent IDs and message routing use one namespace rather than separate local and remote address spaces.

## Message IDs and reply routing

Every agent-generated mail has a stable, unique `Message-ID` that identifies both the agent and the event, in this form:

```text
<agent-<agent_id>-<event_id>@localhost>
```

The angle brackets are part of the RFC-style header value; the final form has one closing `>` (for example, `<agent-a17-event42@localhost>`). `agent_id` and `event_id` must use a representation that cannot make the fields ambiguous. Re-fetching or retrying the same event must preserve the original `Message-ID`; it must not generate a new one.

On reply, the `In-Reply-To` header names this message ID. The system extracts the agent ID and looks up the referenced message in the local Maildir. It routes only when that ID is present and valid. The local Maildir is the source used to determine whether an already-fetched message ID has been seen; when fetching remote mail, fetch only messages whose IDs are not already present there. Preserve the original message and its ID when importing it.

Maildir is the durable store for mail. This design does not add a separate event ledger or notification outbox for mail delivery: stable message IDs and checking Maildir contents provide retry deduplication. The sendmail/import path must perform the ID check because Maildir itself does not guarantee deduplication by `Message-ID`.

For every meaningful agent-system event, generate a mail with its stable ID. The event mail should identify the event, agent, outcome, and any relevant patch/review reference or next action. Event mails should be generated by both local and remote agents. Remote events and pending patch submissions can be fetched in batches (for example, alongside `fetch_pending_patches`); repeated fetches retain the same IDs and are skipped if already present in Maildir. “Each event” means each event the system chooses to expose as a mail, not necessarily high-frequency internal progress such as every model token.

A conversation agent is distinguishable from ordinary task agents by its agent role/type in the agent system, not by a separate mail address or ID namespace. Its outgoing messages use its own agent ID, so replies continue that conversation. A direct reply from the conversation agent does not require starting a task agent.

## Agent names and voice

Agent roles remain stable system identifiers; friendly names and voice/persona instructions are configurable and do not affect routing or create separate ID namespaces. The defaults use a light *Roci* crew theme:

- **Naomi** — the persistent conversation agent (`conversation` role).
- **Amos** — ordinary task/work agents (`task` role).
- **Tycho** — patch integration (`integrator` role).

Voice instructions are also configurable. As an experiment, Naomi may use a light touch of Belter Creole, while keeping replies clear and avoiding an attempt to imitate it heavily or inconsistently. Other roles can have their own voice instructions or none.

## Message handling flow

```mermaid
sequenceDiagram
    actor User
    participant Mutt
    participant Sendmail as Local sendmail hook
    participant Maildir
    participant Router as Agent mail handling
    participant Agent
    participant Remote as Remote agent system (when selected)

    User->>Mutt: New message to agent@localhost
    Mutt->>Sendmail: Submit mail
    Sendmail->>Maildir: Store inbound message
    Sendmail->>Router: No In-Reply-To: start conversation agent
    Router->>Agent: Fresh LLM agent with mail and project context
    Agent->>Maildir: Reply/event mail with stable Message-ID
    User->>Mutt: Reply to agent mail
    Mutt->>Sendmail: Submit reply
    Sendmail->>Router: Resolve In-Reply-To Message-ID in Maildir
    Router->>Agent: Continue identified agent
    Remote->>Sendmail: Batch of event mails and pending patches
    Sendmail->>Maildir: Import only IDs not already present
```

## Agent lifecycle and event mails

The initial event catalog should include the lifecycle and work events already meaningful to the operator, such as:

- `agent.started`
- `agent.waiting_for_input`
- `agent.continued`
- `agent.stopped`
- `agent.failed`
- `agent.patch_submitted`
- `review.received`
- `patch_integration.started`
- `patch_integration.completed`
- `patch_integration.failed`

Each event mail gets one stable `Message-ID`; retries and remote batch fetches must retain it. `In-Reply-To` and `References` should make the mail appear in the relevant Mutt thread. Event mails should be bounded and useful: identify what happened, the agent/event, outcome, relevant patch or review, and any next action. Do not attach full agent transcripts by default.

The current local-versus-remote switch determines where agents run. In remote mode, event mails (and pending patches where applicable) are fetched and imported in batches. The importer checks Maildir for each message's ID and imports only IDs not already present. The same source message must keep the same ID across retries and fetches.

## Intake and errors

The sendmail workflow distinguishes new mail from replies by the presence of `In-Reply-To`:

1. **No `In-Reply-To`:** pass the message to a fresh LLM conversation agent. Keep that agent and its history so subsequent replies can continue the same conversation. It may answer directly or start normal task agents.
2. **Known `In-Reply-To`:** resolve the exact referenced message and route to the agent ID encoded in its `Message-ID`.
3. **Unknown `In-Reply-To`:** return a deterministic “unknown recipient” mail. Never guess an agent from the subject, body, recipient, or partial ID, and never fall back to starting a new task.

The command entry address is fixed to `agent@localhost` (or the existing equivalent used by `tgit_review`) rather than encoding agent IDs in recipient addresses. A malformed message ID or one that does not identify a known message is an unknown recipient, not a routing hint.

The mail body is natural-language input for the fresh LLM agent; there is no separate requirement to translate every message into a structured command first. Arbitrary attachments are not automatically privileged executable instructions. The conversation agent may ask questions, respond to the user, or start task agents through the existing agent system.

## Patch and integration workflow

Agent patch submission continues to use `tgit_review`. A patch event mail should identify the submitting agent and review/patch reference and be threaded into the relevant conversation. Reply routing remains based on the `Message-ID` being replied to, which identifies the mail's originating agent.

A patch integrator may collect submissions, verify their bases and dispositions, apply selected patches in an isolated integration branch/worktree, and run tests. It should report per-patch results and preserve original artifacts. Applying patches is distinct from merging or pushing to the project's main branch; final merge/push requires the configured explicit operator approval. Conflicts, stale bases, duplicate commits, and failed tests should be reported without silently dropping submissions.

## Suggested message metadata

The message headers and existing agent-system records should provide the information needed for routing and conversation continuity:

```text
Message-ID: <agent-<agent_id>-<event_id>@localhost>
In-Reply-To: <the Message-ID being answered, when applicable>
References: <relevant prior Message-IDs, when applicable>
To: agent@localhost
```

The agent record needs to distinguish at least:

```text
agent_id
agent_role                 # conversation or task, for example
lifecycle_state
project_root
conversation/history reference
```

This is illustrative, not a finalized schema. The key routing information is the stable message ID and the agent ID it contains; Maildir retains the message used to resolve a reply.

## Acceptance criteria

Tests should establish that:

1. A new message without `In-Reply-To` starts a conversation agent, and retrying an already ingested message does not start another one.
2. A conversation agent is distinguishable from ordinary task agents and retains history across replies.
3. A reply with a known `In-Reply-To` routes to exactly the agent identified by the referenced message's `Message-ID`.
4. An unknown or malformed `In-Reply-To` produces a mechanical “unknown recipient” response and never starts a new task or guesses a route.
5. Agent-generated event mails have stable IDs containing the agent and event identifiers; retries preserve the same ID.
6. Local and remote event mails are handled with the same namespace and routing rules.
7. Remote batch fetching imports only message IDs not already present in Maildir, while preserving the original message ID.
8. Replies and event mails have suitable threading headers for Mutt.
9. The project root containing `mcp_agent` is the default context; submodules are part of that project context.
10. Patch integration reports each selected patch's result, preserves source artifacts, and does not merge/push without explicit authorization.
11. `mcp_mua` can enumerate the direct child directories of one configured mailbox parent, expose only children that are valid Maildirs, and operate on one selected child at a time; Mutt can present those same mailboxes without exposing unrelated directories.
12. Agent creation persists explicitly configured list subscriptions; ordinary task agents receive none unless configured, while maintainer/reviewer subscriptions can be selected and drive list delivery without changing mailbox Seen state.

## Host/remote delivery, mailbox placement, and lists (options, not implemented)

There is no general host↔remote mail transport in the inspected implementation. `mcp_agent.py` has a remote fetch/import path for submissions and lifecycle mail into the local review Maildir; it is not bidirectional Maildir synchronization, and `mcp_mua.py` is local-only. With the stated single-user setup and remote access over SSH, plausible options include running MUA instances against Maildirs on each host, or using an explicit SSH-driven message transfer/import process. Directly sharing a live Maildir over a network filesystem or synchronizing its mutable `new/`/`cur/` flags risks races and conflicting Seen state; any sync design needs a clear owner for each mailbox and idempotent transfer semantics. The concrete transport, direction, retry policy, and conflict handling are not established by current code.

One possible topology is to keep remote agents' Maildirs on their remote hosts and synchronize only the operator and main-agent mailboxes to the host where they are consumed. This limits unnecessary replication, but requires deciding whether messages are copied, moved, or fetched/acked, and how stable identity and acknowledgement state survive retries. SSH is a possible transport boundary, not a feature currently implemented. Access control is out of scope per the operator's constraints; this proposal does not add an access-control design.

Mailing lists are desired, but neither list expansion nor subscriptions/fan-out are implemented by `mcp_mua.py` or the review capture workflow. `mcp_mua.py` currently opens a selected Maildir; it does not enumerate a directory of mailboxes. List semantics, transport, and storage should be designed separately from the MUA.

The desired deployment shape is a configured set of virtual-list Maildirs managed under the `tgit-deploy` directory. Each configured list has its own Maildir, which is the mailbox displayed/read in Mutt; the main Mutt configuration should expose these mailboxes alongside the operator's other mail. `mcp_mua` should be able to enumerate the configured list mailboxes and provide its existing read/ack operations against a selected one. Enumeration should use the configured list set rather than treating every arbitrary directory below `tgit-deploy` as a mailbox. The exact registry format and whether `tgit-deploy` is the authoritative location or supplies deployment configuration remain to be specified. This is a proposal, not current `mcp_mua` behavior.

Agent creation should accept an explicit list-subscription configuration and persist it with the agent's authoritative record. Subscription is opt-in and atypical for ordinary task agents; maintainer and reviewer roles are expected use cases that may be configured to subscribe to relevant lists. Do not infer membership merely from an agent role, mail address, or message headers. The list ledger/expander should use these subscriptions to determine list delivery, while each list Maildir remains the mailbox Mutt and `mcp_mua` consume. Membership changes, delivery identity, and per-mailbox acknowledgement semantics need to be defined with the list ledger; agent subscription state must not be conflated with a user's Seen state.

The intended eventual direction is for `mcp_mua.py` to replace mail functionality currently embedded in `mcp_tgit_review.py`; that is a migration goal, not the current architecture. Until a migration is implemented and tested, the review server's capture, review-series association, and acknowledgement behavior remain in place. A replacement must preserve or deliberately migrate review workflows rather than assuming the MUA already does so.

## Maintainer/handholding orchestration and mailing-list roadmap (proposal)

This section is a proposed capability, not current behavior. Current code has no persistent conversation/mail router, general list expansion, task-agent delegation API, or maintainer role. `agent_worker.py` does contain a bounded *in-process* context child (`_run_child`): it shares the controller client, gets a copy of parent history, cannot itself create children, and uses a fixed maximum of three model calls (`MAX_CHILD_MODEL_CALLS`). It is not a separately persisted agent: there is no child agent record, parent/child lineage, independent runtime or budget accounting, and its model calls are billed to the parent's controller runtime. Separately, the controller's `continue_agent` creates a persisted child when recovering an inactive halted/stopped agent; that records `parent_agent_id`, retains the original snapshot/history, and currently gives the child a fresh default call/runtime budget rather than inheriting or reserving the parent's remaining budget. `agent_controller.py` enforces per-agent model-call and runtime caps and records calls before provider invocation; failed calls consume a call. These are not aggregate subagent budgets. Do not describe either behavior as a maintainer agent or a general-purpose hierarchy.

### Desired responsibility and limits

A future **maintainer/handholding agent** should coordinate work, not silently exercise operator authority. It may clarify incoming requests, propose a plan, dispatch bounded specialist tasks, collect results, monitor status, and prepare a review/integration recommendation. It must not publish/merge/push project branches, alter list membership or moderation policy, or send external/list-wide replies without the configured human approval. Local draft/internal notifications can be distinguished from outbound replies; an approval record should bind exact content, recipients, thread, and action so edits require renewed approval. Git patch submission remains the existing review workflow; applying/integrating a patch and merging/pushing are distinct operations, with explicit operator authorization for final integration.

A parent must create persisted children through a controller-owned API, not by trusting model output. Store immutable `parent_agent_id`, role, request/task reference, creation time, depth, and terminal disposition; query lineage from authoritative state, not mail headers. Require cycle prevention and bounded depth/fan-out. Workers inherit only allowlisted tools and project context; they do not inherit parent credentials, approval grants, or unrestricted mail recipients. Child results are untrusted input and require parent validation.

### Budget contract to implement

For every agent and every orchestration tree, enforce a hard **per-agent** and **aggregate tree** budget before dispatch/provider calls. Dimensions should include model calls (including failed attempts), wall-clock runtime, maximum direct fan-out, maximum depth, and maximum concurrent children; token usage and monetary spend should also be capped where provider usage/pricing is available. Unsupported/unreported spend must be marked unknown, never represented as zero or as a guaranteed cap. The existing call/runtime limits are per runtime only; child context calls consume the parent's runtime counter. No aggregate concurrency or spend accounting currently exists.

Child creation must atomically reserve from the parent's remaining aggregate allowance before a child can run. A child's effective allowance is the minimum of requested allowance, policy maximum, and reserved parent allowance. Track requested, reserved, consumed, and remaining values at both agent and tree level with a durable idempotency key for each child request. Charge each attempted model call before invocation (consistent with current behavior); reconcile provider-reported tokens/cost afterward. On pre-dispatch cancellation or a proven unused reservation, refund only the unused amount transactionally. Never refund an ambiguous in-flight call or count an unreported provider failure as free. Concurrent child creation must serialize/transactionally claim capacity to avoid overspend. Recovery/restart must not mint a fresh tree budget: persist remaining and reservations, and require explicit operator action/policy for any additional allocation.

### Persistence, stop, failure and safety

The current controller persists lifecycle metadata/history, but runtime objects, active worker processes, model-call runtime counters, and the restart-in-progress guard are in memory. `stop_agent` requests worker shutdown and persists state transitions; this is not durable orchestration shutdown or a persisted child tree. A future controller must persist child intent/reservation before spawn and reconcile `creating/running/stopping/finished/failed` after restart. Shutdown should stop accepting dispatch, durably mark cancellation intent, cancel or terminate descendants within a bounded grace period, preserve mail/history/submissions and budget ledger, and resume reconciliation on restart. Stop propagation must be idempotent and distinguish operator cancellation from timeout/failure.

Mail ingestion, list expansion, agent execution, and delivery must be separate idempotent stages. Persist inbound identity/fingerprint and processing state before starting work; retain canonical message and outbox/delivery intent across crashes. Deduplicate by stable message/delivery identity, not subject or body similarity. Use bounded retries with backoff, per-recipient failure state, dead-letter/manual-retry handling, and no automatic retry for non-idempotent external actions without an idempotency key. Remote source acknowledgement follows durable local materialization; recipient processing acknowledgement is separate. Preserve review-series identities and Mutt threading headers (`Message-ID`, `In-Reply-To`, `References`) through list copies; never use `Message-ID` alone as authorization.

Treat mail, attachments, model output, child summaries, and fetched repository content as untrusted. Enforce size/type limits, path-safe parsing, tool allowlists, sandboxing, secret redaction, recipient/list allowlists, loop prevention, and least privilege. Keep private per-recipient state separate; do not leak hidden list membership or transcripts. Audit decisions, approvals, routing IDs, parent/child transitions, budget reservation/charge/refund, retries, and delivery outcomes with correlation IDs and bounded content (avoid logging secrets/full bodies by default). Expose metrics for queue age, pending/failed deliveries, retries, active descendants, budget reserved/consumed, provider usage, and shutdown recovery.

### Staged implementation and dependency order

1. **Baseline/contracts:** preserve current review capture/import and standalone MUA; add focused tests for current byte-hash capture, patch Message-ID import, reply association, remote event ack timing, and MUA non-mutating read/repeatable ack. Correct stale doc links and label every proposal explicitly. No routing changes.
2. **Multiple Maildirs in `mcp_mua`:** configure one parent directory whose direct child directories are the available mailboxes. Each child is selectable only if it is itself a valid Maildir (`new/`, `cur/`, and `tmp/`). `mcp_mua` operates on exactly one selected child Maildir per call; it does not treat the parent as a mailbox, recursively discover descendants, or read from invalid children. Configure Mutt to display the same child Maildirs as separate mailboxes. Test direct-child enumeration, selection, invalid/missing Maildir rejection, and isolation of read/ack state between children. Do not yet create a Maildir for every agent or expose MUA tools to agents; that is the following phase.
3. **Mailbox routing and approvals:** implement fixed intake, known-reply lookup, deterministic unknown-thread response, persistent conversation records, and draft/approval/send boundary. Test missing/forged/unknown IDs, duplicate intake, restart, reply threading, and that unapproved mail is never transmitted. Keep operator review importer unchanged.
4. **Durable parent/child orchestration:** controller-owned creation, lineage schema, restart reconciliation, cancellation propagation, and persisted idempotency. Specify safe tool/context inheritance and test depth/fan-out/concurrency, duplicate dispatch, crashes at each creation boundary, stop/shutdown, and no orphan workers. The existing synchronous context child remains distinct until migrated.
5. **Budget reservations/accounting:** add per-agent and aggregate tree limits and atomic reservations before enabling child creation. Test concurrent reservation races, call failures charged, cancellation/refund rules, restart/recovery without reset, missing usage/spend, and provider reconciliation. Do not enable delegation before hard caps are enforced.
6. **Maintainer pilot:** enable internal planning/status and narrow specialist delegation on a test project/list; require operator approval for list replies and all Git integration beyond patch submission. Test malicious mail/tool output, recipient escalation, prompt injection, approval-content changes, and audit completeness.
7. **Remote/list rollout:** only after stable identity, ledger, and recovery tests, add remote batch source materialization and selected list fan-out; keep source ack distinct from recipient ack. Retire legacy paths only after reconciliation and rollback window.

### Phase 3: per-agent mailbox foundation (implemented)

Each local agent receives an empty valid Maildir at `<TGIT_AGENT_STATE_DIR>/mailboxes/<agent_id>` (default state root follows the controller's XDG state convention). This host-managed directory is outside the agent snapshot/workdir and sandbox. The recipient identity is the controller-generated stable agent ID; mailbox selection is not a caller-provided path or ID. Maildir directories are private (0700). Creation is rolled back if agent startup fails, and reaping removes the mailbox only after validating its managed path and Maildir structure; unexpected/symlink paths are refused.

The worker receives only `read_agent_mail` and `acknowledge_agent_mail`, relayed through its authenticated per-agent controller socket. The controller binds each RPC to the socket's registered agent ID. Read returns only that mailbox's unacknowledged mail; acknowledgement marks selected messages Seen. There is no inbox listing, cross-agent selection, send operation, subscription management, or fan-out. Future subscriptions are controlled by agent personality configuration, not agent self-service; outbound delivery belongs to a separate future `mcp_mta`.

## Remaining questions

1. What exact syntax/escaping should be used for `agent_id` and `event_id` in the `Message-ID`, and should a parser validate against a locally known message as well as parse the ID?
2. What is the existing `tgit_review` reply-to address and precise Maildir layout, and should the accepted recipient be exactly `agent@localhost` or preserve a compatible alias?
3. Which lifecycle/work events should produce mail initially, and which high-frequency internal events are excluded?
4. What stable identity is used for inbound mail that has no `Message-ID`, so a sendmail retry cannot start duplicate conversation agents?
5. Which remote batch API returns event mails, and how are fetched items retained remotely after local import?
6. How should replies to an agent that is stopped, failed, or otherwise unavailable be presented while preserving the mail and conversation history?

## Proposed next steps

1. Confirm the fixed recipient and inspect the existing `tgit_review` sendmail/Maildir behavior.
2. Define and test the `Message-ID` format, extraction, and lookup against actual stored messages.
3. Implement the minimal local vertical slice: unthreaded mail starts a persistent conversation agent; a known reply continues it; an unknown reply receives the mechanical error.
4. Add event mails using stable IDs, then support remote batch import with Maildir ID checks alongside pending patch fetching.
5. Add contract tests for retries, threading, local/remote mode, and patch notifications before enabling the workflow broadly.
6. Keep patch integration separate, using isolated worktrees and explicit approval boundaries.
