# Operator replies captured by `--capture-mail`: behavior and Maildir-MUA design

This documents current local review-mail behavior from source; it does not specify a general agent inbox. A proposed separate MCP server is a MUA only: read Maildir messages and acknowledge them after acting. Agent outbound transport is out of scope.

## Capture and sendmail emulator

`mcp_tgit_review.py --install-mutt-sendmail PATH` writes an executable shell wrapper. With a first argument beginning `-`, it execs the configured Python and script with `--capture-mail`; Mutt flags/recipients are passed but ignored by capture. The handler reads stdin bytes verbatim, rejects empty/whitespace input with stderr and exit 1, and otherwise returns success without delivery. It is not an MTA: no envelope routing, validation, SMTP, system sendmail, or LDA. The wrapper without sendmail flags opens Mutt on the review Maildir (or explicit Maildir argument), disabling SMTP, sent copy, and record.

Default state is `$XDG_STATE_HOME/tgit-review` or `~/.local/state/tgit-review`; `TGIT_REVIEW_STATE_DIR` overrides it and `TGIT_REVIEW_MAILDIR` overrides incoming Maildir. `_state_dirs` makes `cur/new/tmp` mode 0700. Capture stores SHA-256(raw) as filename under `new/`, stages under `tmp/`, then atomically renames. Existing same digest in `new/` or prefixed `cur/` is skipped. This deduplicates exact bytes, not Message-ID. Different encodings/headers or a duplicate ID are stored separately. There is a check/rename race between concurrent submitters; `os.replace` permits replacement at the same digest. File write/fsync failures become status 1; directory fsync, size limit, message validation and locking are absent.

## Patch import and retired review tools

Remote submission imports retain minimal series/revision manifests for provenance and idempotency, and insert imported patch messages into the Maildir while deduplicating by Message-ID. Local patch-series export, review-reply queries/correlation, unmatched-review reporting, review acknowledgement, and the review server's `wait_for_mail` tool are no longer implemented. `capture_mail` and the Mutt wrapper remain. The separate `mcp_mua` server continues to provide Maildir read/acknowledgement behavior.

## Remote fetch, event acknowledgement and failures

`mcp_agent.fetch_pending_agent_mail` fetches serialized remote submission messages and lifecycle events, then imports into the same Maildir. Submission messages are regenerated from versioned metadata, with Message-IDs namespaced by agent/version/index. Review import records mbox/manifest and inserts only Message-IDs absent from Maildir. Declared version makes repeated imports idempotent and non-redelivered. Mail write precedes manifest persistence: a later manifest failure may leave messages present without the revision record.

Lifecycle messages use `<event-id@tgit-agent.local>` and event parent threading where available. Local import `Maildir.add`s the message and then calls remote `acknowledge_event_mail`, which stores Message-ID and `materialized_at`. This is a materialization ack, not read/acted acknowledgement. If add fails, event remains pending; if add succeeds but remote ack fails, the next fetch can add a duplicate because Maildir.add does not deduplicate Message-ID. Results report partial failures. Halted-patch notices are also Maildir-added, without explicit deduplication. Thus Maildir holds message content, but not all truth: review association/ack is in local manifests; remote event pending/materialized state is remote JSON.

Capture retries only deduplicate identical bytes. Parse errors are generally skipped in queries. Mutt gets success on any nonempty stored message regardless of recipient. There is no general retry queue for capture apart from resubmission.

## MTA alternatives and tradeoffs

Currently the system uses a Python sendmail-compatible capture shim, Python `mailbox.Maildir`, and Mutt as human MUA. This is suitable for one-user local capture, not general queueing/routing. Mature Unix MTA choices include Postfix, OpenSMTPD, Exim and Sendmail, commonly with local delivery to Maildir via Dovecot LMTP or procmail/maildrop. These offer envelope handling, queues/retries, aliases, policy/logging and operationally mature delivery, but add daemon/configuration/security/state. If needed, constrain delivery to local aliases and disable external relay. For today's same-user capture there is no demonstrated need to replace the shim.

Public-inbox is a mailing-list/archive system with searchable/replicable archive workflows, not a generic Maildir MTA or drop-in Maildir MUA acknowledgement API. It can suit immutable searchable archives, but introduces another storage/indexing model and is a poor fit if Maildir is the one authoritative mutable read/ack store. Consider it only if archive/distribution needs warrant that tradeoff.

## MUA-only MCP and migration path

Expose bounded list/fetch/read/ack operations over the configured Maildir. Keep bytes in Maildir and use stable keys (unique validated Message-ID, otherwise content digest plus Maildir identity); do not depend on pathname alone because MUAs rename files. Make acknowledgement idempotent and distinct from read/Seen; define concurrency, ownership, retention, deletion, duplicate-ID, malformed/large-message and recovery policies first. An adjacent acknowledgement index may be needed, but introduces state beyond Maildir. This server does not send mail or invoke agent transport.

Migration: (1) preserve capture and existing review API while documenting their different ack semantics; (2) add read-only MCP access that exposes review association and remote event state as distinct; (3) add tested post-action acknowledgement/recovery; (4) harden capture atomicity and duplicate/race behavior; (5) only if routing/queue requirements emerge, replace delivery edge with local-only MTA/LDA into same Maildir and test recipient isolation, permissions, retries and duplicates; (6) retire legacy polling only after parity. Do not convert event materialization ack into acted ack.

## Unsupported assumptions and open questions

- Capture ignores envelope recipients; intended recipient policy is not enforced.
- Semantic duplicate policy, Message-ID collisions/missing IDs, multi-agent ownership and concurrent ack policy are unresolved.
- Maildir rename is not a full crash-durability/transaction guarantee.
- Review acknowledgement only covers known series; unmatched mail has no ack mechanism.
- Remote event ack is materialized, not read/acted; add/ack failures can duplicate.
- MTA choice depends on future multi-user, queue durability or envelope-routing needs; external delivery is not considered.
- Public-inbox suitability depends on archive/search/replication requirements not established in code.

Sources: `mcp_tgit_review.py` (`ReviewPaths`, `_state_dirs`, `import_patch_series`, `capture_mail`, `_install_mutt_sendmail`); `mcp_agent.py` (`_fetch_pending_agent_mail`); `remote_agent_service.py` (`_acknowledge_event_mail`, `_generate_review_patch`, `_fetch_pending_agent_mail`); `remote_agent_adapter.py`.
