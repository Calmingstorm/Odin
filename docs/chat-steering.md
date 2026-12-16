# Main chat steering

`/steer <message>` queues a human correction for the **currently running main
chat turn in the invoking Discord channel or thread**. It does not start a new
turn, steer a background agent/loop, or wait for the channel's conversation lock.

The immediate, ephemeral receipt is:

> Message queued (sequence N; not yet consumed).

This attests only to in-memory enqueueing. The same ephemeral response is then
updated independently for each accepted message:

> Message consumed (sequence N).

or, if the mailbox closes while that message is still queued:

> Turn ended without consuming this message (sequence N).

**Consumed** means the correction was appended to the turn's transcript, not
that a model followed it, a generation ran, or a checkpoint was saved. Existing
iteration caps and safety exits still win. The command becomes available through
the existing Discord command-tree sync when this code is deployed normally.

## Admission and ownership

- The existing slash-command allowed-user gate applies. Bot users are refused.
- Only the running turn's original requester or a currently configured admin
  may steer it. Being an allowed user is not authority to drive someone else's
  privileged tool execution.
- Steering does not replace the original requester, tool permissions, host
  scope, or API tool allowlist.
- Blank input and recognizable credentials are rejected without echoing the
  submitted message. Slash options use the same secret detector as intake.
- Each message is limited to 4,000 characters, with at most 128 queued messages
  per turn. The latter bounds both pending input and queued/consumed metadata.
- Missing, stopping, or finishing turns reject steering. Nothing is saved for
  the next request in the channel.

`ChannelStateRegistry` owns a `ChatTurnInbox` under `(channel_id, request_id)`,
the same ownership key used by stop waiters. Owner lookup, authorization,
sequence assignment and `put_nowait` are one synchronous operation. The turn
holds the exact same Queue, Event and sequence/event metadata, not copies.
Replacing or clearing an old owner closes only that owner's mailbox.

An optional async notifier callable belongs to each queued item; the registry
does not store a Discord Interaction or import Discord transport. The slash
command's closure owns the individual interaction and waits for its initial
receipt to finish before editing, so fast consumption or closure cannot race
the queued acknowledgement. Rejected input has no queued notifier or observer.

## Consumption boundaries

Only `_ChatTurn.drain_inbox()` mutates the model transcript. It drains FIFO with
`get_nowait`, appends a separate `role=user` message tagged
`provenance=human_steer`, records consumption, and clears the inbox Event.
The visible prefix includes the authenticated sender's numeric user ID; user
text cannot manufacture structural provenance.

Drain checkpoints are:

1. Entry to the iteration runner and the start of each generation.
2. Before accepting a text-only final answer.
3. After a complete tool batch and its existing WI-4 checkpoint.
4. After the asynchronous completion classifier, before using its verdict.

Consumed directives use the existing WI-5 checkpoint before the next generation.
They do not extend the resumability TTL, create tool intents, or count as tool
progress. A correction arriving during text generation/classification suppresses
the stale final answer/verdict and gets another iteration within the existing
cap. A final-iteration correction produces an explicit budget-exhausted error,
not a claim that it was acted on.

Post-tool steering replans before the old plan's wait judgment or skill handoff.
It clears that skipped judgment's pending phase, without resetting fingerprints,
the one-shot warned flag, validation requirements, or continuation budgets.
The completion classifier sees the original task plus consumed corrections.
Soft and emergency compression preserve human directives by the same structural
rules already used for agent-parent instructions.

Normal finalization closes steering admission synchronously before the terminal
trajectory save can yield. `/stop` and active-request cleanup retain their
existing timing. Error, stuck and suspension paths likewise close admission
before their terminal persistence awaits. All exit paths close the request's
mailbox. Closing discards pending items, records `closed` outcomes, and schedules
their best-effort unconsumed receipts exactly once. A closed mailbox cannot later
consume those items; late cleanup cannot notify a newer request's messages.

Consumption records its existing `consumed` event first, then schedules a
**detached observer** for that item's notifier. Closure uses the same observer
mechanism. Tasks have strong ownership and their exceptions are consumed, like
the audit observers; transport is never awaited by consumption or turn cleanup.
The observer yields before invoking the notifier even with an eager task
factory. Each observer has a ten-second deadline, including any wait for the
initial acknowledgement. Expired tokens, deleted responses, HTTP failures and
cancellation are silently dropped, with no retries, log spam or error messages.

Agent reports share this mailbox's owner key and none of its semantics. The same
`ChatTurnInbox` holds a separate queue of interim reports from agents the turn
spawned ([upward reports](agent-transcript-contract.md#upward-reports)). Reports
drain on their own only at the start of each generation. When steering is
consumed at any checkpoint, pending reports are appended just before it, so the
human correction stays the latest instruction; reports never trigger a
checkpoint, suppress an answer or change control flow. They have no notifier,
requester check or message limit, never touch the steering Queue, Event,
sequences or receipts, and close wherever steering closes, even with nothing
steered. With no report queued, everything above is unchanged.

## Important limits

- This is cooperative steering, **not cancellation**. It does not interrupt an
  in-flight generation, ordinary tool, or `wait_for_agents` call. Tool calls
  returned by the current generation may still execute before the post-batch
  checkpoint. Use `/stop` for cancellation; steering does not undo effects.
- Pending Queue/Event state and notifier closures are process-local, classified
  as reconstructed in the checkpoint codec. Stop, error, suspension and owner
  replacement discard queued-but-unconsumed messages with best-effort receipts.
  There is no automatic replay into another request.
- Graceful shutdown closes all mailboxes and gives outstanding receipts one
  shared five-second deadline before Discord disconnects; late mailbox binding
  is refused. This shutdown-only wait is not in the turn execution path. A hard
  process loss cannot edit an interaction: no interaction tokens are persisted
  or recovered. Discord tokens expire after 15 minutes; an expired or failed
  update may therefore leave the original queued receipt unchanged.
- Consumed messages are in the checkpoint transcript when WI-5 succeeds.
  Resume creates a fresh mailbox and seeds sequence numbers from those messages.
  No checkpoint schema-version change or new pending-message delivery guarantee
  is introduced.
- Existing safety/error/stuck-loop termination still wins. A queued receipt is
  deliberately not a promise of a future generation.

## Auto-steer (discord.auto_steer)

With the opt-in `discord.auto_steer` setting on for a channel (global default, server or channel override; DMs follow
the global), a message the running turn's **own requester** sends in that channel is offered to the turn instead of
waiting on the channel lock. Everything above applies, with these differences:

- **Admission** happens in the pipeline after every intake gate (allowlists, enabled channel, the mention requirement,
  dedup, attachments, reply context), between the channel-lock lookup and its acquisition, with no await between
  the owner lookup and the enqueue. The target must be a Discord chat turn a person started. Bots, webhooks, bare
  resume commands, stopping turns and messages over the per-turn limits (64 auto items of the shared 128, 32,000
  characters, 8 media blocks) are not admitted and keep today's path whole. "During" means when the message is
  ready for admission, after its attachments and reply lookup.
- **Who.** The requester. With `discord.auto_steer_everyone` also on for the channel, also anyone else who may
  `/steer` the turn on purpose (`permissions.is_admin`), but only a text message: no attachments and no composed
  media blocks (reply-context images included), and not once the turn's final generation is underway, so another
  person's message never costs the requester the answer. The turn keeps its requester's identity, tier, host access
  and memory section. A turn that consumed another person's message never hands its answer off to a skill reply
  (that path rebuilds from tagged history, which loses who said what).
- **Delivery** shares the inbox, sequence numbers and the four drain checkpoints with `/steer`, but the transcript
  row is a channel message, not a directive: `[Channel message while you were working · <relationship> · user <id> · message
  <id> · <name>]` (`<relationship>` is `requester` or `not the requester`; trusted fields first, the display name
  last and free of frame delimiters), with provenance `human_message`. The requester's media are allowed (same
  owner). The completion judge sees steering and messages as one list in sequence order, with a note that another
  person's message is context, not requester approval or a separate completion requirement.
- **Receipt.** The waiting intake task keeps the exact inbox and sequence. Consumed: it returns without a turn and
  never runs again. Closed unconsumed: it runs once as its own turn, today's path. A replacement inbox (a resume) is
  never consulted. There is no Discord receipt or reaction.
- **History.** Consumption appends the transcript row and, in the same synchronous step, the follow-up's normal
  history row (`[<name>]: <content>`), best effort: a failed write is logged, never retried. A rollback of the turn's
  own request row removes it by message id once a follow-up was absorbed, and keeps the follow-ups.
- **Claims.** Each admitted Discord message id is claimed: by the inbox while queued, by its waiting task after an
  unconsumed close (until that task ran it), and after consumption until every checkpoint write carrying it finished,
  then in a bounded recent set. Completed fallbacks also enter that set, so a slow duplicate that already passed
  intake dedup cannot start a second turn. Attachment workspaces are pinned from enqueue until the item is dropped
  or its consuming turn ends.
- **Durability.** With turn durability on, a consumed follow-up gets a terminal row under its own Discord identity in
  the same fenced transaction as the checkpoint that carries it, so a redelivery is `already_processed`; an existing
  row for a new id halts the turn (fail closed). A message the ledger already knows, or a ledger that can't be read,
  takes the normal checked admission instead. A resumed turn seeds those ids and its per-turn charges from the
  restored transcript.
- **Not crash-proof.** A process that dies between enqueue and consumption loses the pending item like any message
  waiting on the channel lock; consumed means appended, not acted on or saved to disk.

## Steering over the API

`POST /api/chat/steer` queues the same correction for a running chat turn over
the REST API. The JSON body:

- `content` (required): the correction.
- `session_id` (optional): the `/api/chat` conversation to steer, named as
  `/api/chat` names it. Without it, the caller's own default conversation.
- `channel_id` (optional, admin tokens only): the running turn of any channel
  instead, a Discord channel's included. Not together with `session_id`.
- `wait_seconds` (optional, 0 to 60, default 0): how long to wait for the
  message's outcome.

Any token may steer its own turns: like `/api/chat`, the route is self-service.
The route rejects a detected credential without echoing it, then
`ChannelStateRegistry.admit_steer` applies `/steer`'s admission: requester or
admin, 4,000 characters, 128 per turn, nothing while the turn is stopping,
nothing kept for a later request. Its receipt text is `/steer`'s.

A user ID alone is not enough over the API, because several tokens may share
one with different policies. Each web turn records the policy it runs with
(`steer_authority`: tier, tool allowlist, host scope and default host, as
`process_web_chat` applies them), and a non-admin caller must present the same
policy, or the steer is refused as `denied` (403). The steer itself runs with
the turn's authority, so this keeps a narrower token from driving a broader
turn. Admins may steer any turn, as with Discord `/steer`. Discord turns record
no API policy, so only an admin reaches them over the API.
The message reaches the turn at the same checkpoints, prefixed with the
caller's user ID. The wait uses the item-owned notifier and detached observer
described above.

| HTTP | `status` | Meaning |
|---|---|---|
| 202 | `queued` | Queued, not yet consumed. Also when `wait_seconds` ran out. |
| 200 | `consumed` | Appended to the turn's transcript (with `wait_seconds`). |
| 200 | `not_consumed` | The turn ended first (with `wait_seconds`). |
| 400 | `empty`, `too_long`, or none | Bad input, including a detected credential. |
| 403 | `denied`, or none | A different token policy for the turn, or `channel_id` without an admin token. |
| 409 | `no_turn`, `stopping`, `limit` | Nothing running to steer, or the turn takes no more. |
| 409 | `stale`, `not_started` | With `message_id`: that question's turn isn't running, or hasn't started yet. |

`/api/execute` turns are stateless, so they can't be named or steered; the
same goes for the `odin` command-line client, which uses them.

### Naming the question, and receipts

A WebUI page knows its turn by the question it sent (the `message_id` it gave
`/api/chat` or the WebSocket chat). `message_id` (optional) on the steer and
stop routes names that question: the request then acts only on the turn that
question started, once its tool loop runs, and never on a later turn in the
same chat. Without it, both routes act on the chat's running turn, as before.

The owner of a web turn is also sent each outcome as a `chat_control` message
on their open WebUI sockets, whatever `wait_seconds` was:
`{kind: "steer", question_id, sequence, status: "consumed" | "not_consumed"}`
and `{kind: "stop", question_id, status: "stopped" | "finished"}`. A receipt can
arrive before the request's own response. Nothing is replayed after a
reconnect, so a page that misses a receipt shows the outcome as unconfirmed.

### Stopping over the API

`POST /api/chat/stop` stops a running chat turn the way Discord `/stop` does:
cooperatively, after the tool call in progress settles. Stopping doesn't roll
back what already ran. The JSON body takes `session_id`, `channel_id` (admin
tokens only) and `message_id` as the steer route does, plus `wait_seconds` (0
to 60, default 10): how long to wait for the turn to settle. A non-admin may
stop only a web turn it started, presenting the same policy the turn runs with,
as for steering. The wait never cancels the stop itself: a request that stops
waiting or disconnects leaves the turn stopping.

| HTTP | `status` | Meaning |
|---|---|---|
| 202 | `stop_requested` | Requested; the step in progress hasn't settled yet. |
| 200 | `stopped` | The turn stopped. |
| 200 | `finished` | The turn had already finished before the stop took effect. |
| 400 | none | Bad input. |
| 403 | `denied`, or none | A different token policy for the turn, or `channel_id` without an admin token. |
| 409 | `no_turn`, `stale`, `not_started` | Nothing running to stop, or that question's turn isn't running yet or anymore. |

### The WebUI Chat page

While a turn runs, the Chat page keeps its message box usable. Enter sends what
you typed as a correction to the running turn (never as a new question). The
correction shows as its own bubble with its receipt: waiting for the next step,
used, not used, not sent (the server refused it), or delivery unknown (no answer
came back: a lost connection or a server fault; it is never resent). A **Stop**
button sends one stop for the turn. The
status line shows the turn's own tool call in progress, from `chat_status`
messages the server sends the turn's owner: `{question_id, call_id, tool,
phase: "start" | "end"}`, the tool's name only, never its input or result. An
agent's tool calls aren't shown.

## No-steer invariant and campaign gates

Receipt follow-up coverage is in `tests/test_chat_steering_notifications.py`,
with runtime and codec assertions in the existing steering files. It pins
initial-response races, independent sequences and owner replacement, empty
no-op behavior, detached execution including eager task factories, transport
failure/expiry/timeout, close idempotence, graceful-shutdown cancellation, and
process-local-only notifier storage. Runtime tests cover unconsumed stop,
error, escaping exception, suspension and final-budget exits, including a
second pending correction arriving after the last consumed correction.

An empty `drain_inbox()` returns false without mutating messages, events,
timestamps or budgets. New persistence awaits and retries are conditional on
actual consumption. No watcher, timer, task, event waiter, new generation,
guard reset, provider-policy change, or tool-execution change is installed for
an unsteered turn. The existing completion-classifier arguments and ordinary
final response remain unchanged. The mailbox itself is only process-local
bookkeeping.

The original implementation commit did not establish these gates. The
checkpoint test pass now exercises the following with isolated test data and
fake provider/tool effects (no live Discord or operational mutation):

- unsteered trace/return/guard/checkpoint parity, including error and resume;
- FIFO and exact-once drain, counter/event state, empty-drain no-op;
- requester/admin/credential/size/count admission and ephemeral queue-only ack;
- old/new request isolation, late cleanup, late binding and terminal-save races;
- corrections during generation, classifier, tool batch and final iteration;
- complete native call/result pairing, no stale handoff or pending wait judgment;
- consumed-directive compression and checkpoint/resume sequence continuity;
- stop/suspension/failure dropping pending messages without replay.

### Established checkpoint evidence

- `tests/test_chat_steering_admission.py`: FIFO/exact-once and empty no-op;
  requester/admin/allowed-user/bot/credential/size/total-turn count boundaries;
  ephemeral queue-only receipts; old/new ownership, late bind and late cleanup.
- `tests/test_chat_steering_runtime.py`: actual `_run_chat_iterations` with
  event barriers during generation, classification, tools, WI-4/WI-5 and
  terminal persistence. Pins complete native call/result ordering, discarded
  stale classifier judgments/handoffs, cleared pending wait judgment with
  fingerprints and warned budget retained, original requester dispatch,
  operational-validation enforcement, final-iteration explicit error and
  failed WI-5 blocking another generation. Stop/cancellation/suspension/failure
  close admission and never replay pending directives into a resumed mailbox.
- `tests/test_chat_steering_parity.py`: deterministic runtime trace/return,
  classifier arguments, guards and checkpoint goldens captured by executing
  pre-steering `4ecb63b0`; includes error and restored iteration entry. Goldens
  need no historical Git objects in shallow CI clones. The terminal admission
  close is synchronous bookkeeping; ordinary trace and awaits remain unchanged.
- `tests/test_chat_steering_api.py`: the API route against the real registry
  (own turn, `session_id` scoping, another identity's turn out of reach,
  another policy sharing the user ID refused, admin override and `channel_id`,
  every refusal, the three wait outcomes), and real web turns behind the real
  authentication middleware, steered over HTTP while the first generation is
  held: the owner's credential is consumed; a lower tier, fewer tools or fewer
  hosts sharing the user ID are refused and the turn runs unsteered.
- `tests/test_chat_steering_resume.py`: structural soft/emergency compression,
  actual codec snapshot/restore excluding pending queues, `run_resumed`
  sequence continuity and persisted cleared wait-judgment state.

The focused checkpoint invocation passed **186 tests** across the four new
steering files and existing recovery, typing-resilience, context-budget,
checkpoint-codec and slash-command files. Existing recovery/typing fixtures now
construct real `_ChatTurn` and `ChannelStateRegistry` objects instead of stale
partial namespaces; their behavioral assertions are unchanged. Relevant source
and changed-test lint is checked separately. These are focused runtime and
codec gates, not a claim of full-suite coverage, GitHub CI, deployment health,
real-provider delivery, or successful persistence under a production outage.
