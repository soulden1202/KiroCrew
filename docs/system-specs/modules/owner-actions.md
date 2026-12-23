# Owner actions from a chat

An owner action is something only the machine's owner may do: attach a machine, forget a
host record, lend this computer's sign-in to pods, restart the gateway, or one of an app's
own actions its manifest declares. An app's agent tool asks for one by returning an
envelope; core decides who may answer, asks the owner where the chat is, performs the
action as the owner and answers the tool with one outcome. The app never performs a core
action itself and never words the question.

## Module map

| Path | Owns |
|---|---|
| `src/kiro_crew/owner_actions/model.py` | `Actor` (how the yes was given: `via=page`, `card`, `channel:<ns>`, `grant:<id>`, `mode:<mode>`, `tool`; by whom: `caller`, `host_owner`), `Answerer` (who gave it), the session digest an audit row names. |
| `src/kiro_crew/owner_actions/executor.py` | `perform(state, kind, args, actor)` for core's kinds (`CORE_KINDS`): the one function a page route and a chat both reach. |
| `src/kiro_crew/owner_actions/kinds_hosts.py`, `kinds_pods.py`, `kinds_gateway.py` | The core kinds' actions and their audit rows. |
| `src/kiro_crew/owner_actions/request_kinds.py` | Each kind's argument check, facts, line and perform arguments (`REQUEST_KINDS`; `kind_for` / `spec_of` also find an app's own kinds). |
| `src/kiro_crew/owner_actions/app_kinds.py` | An app's own kinds, built from its manifest. |
| `src/kiro_crew/owner_actions/requests.py` | The flow (`handle`), the outcome shape, the deciders and carriers, the request registry. |
| `src/kiro_crew/owner_actions/callers.py` | The asking chat, read only from the attested session. |
| `src/kiro_crew/owner_actions/grants.py` | Standing grants: the MACed store, scopes, `covers`, the grant decider. |
| `src/kiro_crew/owner_actions/modes.py` | Risk classes and the approval-mode decider. |
| `src/kiro_crew/owner_actions/cards.py`, `channel_carrier.py` | The two carriers: an `owner.action` card in a dashboard chat, the channel's own owner prompt. |
| `src/kiro_crew/owner_actions/notes.py` | What the asking chat is told of a late yes, and the line kept across a restart. |
| `src/kiro_crew/change_card_owner_action.py`, `change_card_owner_action_grant.py`, `change_card_owner_kinds.py` | The `owner.action`, `owner.grant` and `owner.revoke` card kinds. |
| `src/kiro_crew/dashboard/handlers/owner_action_answer.py` | `action_response(status, body)`: the one sink of every route that sends an owner action's answer; an answer at or above 400 always carries a `code` (`action_failed` when the action gave none). |
| `src/kiro_crew/dashboard/handlers/owner_actions.py` | `POST /api/owner-actions/agent/request` (internal secret, strict session), `POST /api/owner-actions/perform` (a card step only), the grant list and revoke routes. |
| `src/kiro_crew/mcp_tools/app_tools_owner_actions.py` | `kirocrew-core`'s relay: replaces an envelope in a tool's answer with core's outcome. |
| `src/kiro_crew/apps/owner_actions_sdk.py` | `ctx.owner_actions`: `ask`, `grants()`, `call_of(request)`. |
| `src/kiro_crew/apps/owner_actions_manifest.py` | The manifest's `ownerActions` block and its grant family. |
| `src/kiro_crew/apps/owner_action_calls.py` | Core's call to an app's own route as the owner. |

## The seam

1. The tool returns `ctx.owner_actions.ask(kind, args)`:
   `{"owner_action": {"kind", "args", "wait"}}`, at most 4096 bytes, no argument named
   like a secret.
2. `kirocrew-core` posts it to `POST /api/owner-actions/agent/request` with the session key
   its strict gate verified (none when it verified none), the tool's name and a wait: the
   tool's own timeout less 15 s, never more than the tool approval timeout.
3. The flow, in order: the kind exists (`unknown_kind`); the app may ask for it
   (`kind_not_declared`); the asking chat is the owner's (`not_owner_chat`) and attested
   (`caller_unattributable`); the arguments pass (`invalid_argument` for an argument the kind does not take or a value of the wrong shape); the facts resolve
   (the kind's own refusal); a no-question read runs at once (`via=tool`); a standing grant
   or the chat's approval mode may answer; a secret kind on a channel is
   `needs_dashboard`; with no owner present the answer is `owner_absent`, naming the grant
   that would cover it or saying none can; otherwise a carrier asks
   (`no_approval_surface` when none can) and the flow waits.
4. The relay puts the outcome where the envelope was.

Every outcome is `{"state", "kind", "request_id"?, "via"?, "code"?, "error"?, "result"?,
"card_id"?, "message"?}` with `state` one of `done`, `approved`, `asked`, `declined`,
`owner_no_answer`, `owner_absent`, `refused`. `asked` and `owner_no_answer` carry the
request id. A secret kind's `result` is `{"saved": bool}` and nothing else.

The request registry keeps at most 256 requests. When it is full, the oldest answered
request goes first, then the oldest one no tool waits on (its card or prompt still acts on
a press, since it carries what it showed). A request a tool still waits on is never
evicted: with every slot held by one, a new request is refused `too_many_pending`.

The `owner_action.request` audit row's outcome is what was decided: `granted` for `done`
and `approved`, `denied` for `declined` and `refused`, and `no_decision` for `asked`,
`owner_no_answer` and `owner_absent`.

## Who may answer

Owner actions follow the repository's standing rule for confirm-only asks
(`AGENTS.md`, "YOLO and Trust stay unbound"; decisions 2026-12-08, 2026-12-12 and
2026-12-13, as the 2026-12-21 entry "Trust asks once a session, and YOLO asks only for
the class held for a person, in every kind of session" reads them now), with no decision
of their own: a live YOLO and an owner-set "Trust all
tools" answer every approval with no card and no limit, whatever its class.

| Kind | Performed by | Class | Normal, Reads, Approve for me | Trust all tools | YOLO | Standing grant |
|---|---|---|---|---|---|---|
| `host.attach` | core | `high` | asks | answers | answers | `destination` glob, optional `for_app` |
| `host.detach` (no clean) | core | `low` | asks | answers | answers | `destination` glob, `clean`, optional `for_app` |
| `host.detach` (clean) | core | `high` | asks | answers | answers | as above, `clean: true` |
| `host.forget` | core | `high` | asks | answers | answers | never |
| `host.check`, `host.sign_in_code`, `host.attached_for_others` | core | `no_question` | no question | no question | no question | not needed |
| `host.check` with `acknowledged: true` (the pods' key may go to the host) | core | `high` | asks | answers | answers | never |
| `pod_sign_in.set_mode` (a switch) | core | `low` | asks | answers | answers | `modes` |
| `pod_sign_in.set_mode` (the first lend) | core | `high` | asks | answers | answers | `modes` |
| `pod_sign_in.remove_key` | core | `high` | asks | answers | answers | never |
| `pod_sign_in.set_key` | core | `owner_types` | the owner types it | the owner types it | the owner types it | never |
| `gateway.restart` | core | `low` | asks | answers | answers | never |
| `gateway.cutover` | core | `high` | asks | answers | answers | never |
| an app kind | the app | as declared, `low` or `high` | asks | answers | answers | never |

The class is disclosure only: it tells the owner how much is at stake, and no mode reads
it. The install card and the app's page show it in words: "Low risk: approved for you
under “Trust all tools” or YOLO" (`low`), "High risk: approved for you under “Trust all
tools” or YOLO" (`high`), "You type it: no approval mode answers it for you"
(`owner_types`), "No question" (`no_question`, also for the
`ctx.hosts` calls `host.launch` and `host.remove`).

Two things are not approvals, so no mode answers them. `pod_sign_in.set_key` needs a value
only the owner can type into the card. Creating a standing grant stays the owner's click
on its `owner.grant` card: a mode that answers needs no grant.

Who a mode answers for is decided by one function, `grant_answers.owner_action_answered_by`,
which is `override_answered_by` at the stop `approve_for_me` (`OWNER_ACTION_STOP`), read on
the asking chat's running turn (`slot._running_turn`):

- a live YOLO that reaches the chat, and the chat's owner-set "Trust all tools", answer on
  every turn that follows the chat's mode: the owner's own turn, a sub-agent's call (read
  on the chat its spawn tree started from, the chat its cards go to) and the chat's own
  background turns;
- Normal, Reads and "Approve for me" answer nothing, as for a confirm-only ask;
- nothing answers on a card's turn, a held Bot limit or web ask (`_no_auto_approve`), a
  Bot's job turn, a turn a teammate, a cron or an app sent, a chat no person drives
  (app-, cron-, channel- or Slack-bound), a turn reading a channel run's end, or a
  channel conversation, which is asked on its channel.

No held rule applies under Trust: the held categories (a whole-disk or home wipe, `mkfs`,
`dd` onto a device, a refused protected-branch push, a reverse shell) name shell commands,
and no owner action runs one. Every answered action writes its audit row with
`via=mode:<mode>`; the late-yes, facts-changed and restart rules are the same for every
`via`. A standing grant answers wherever the request comes from, sub-agents included, and
is made only by the owner's press on an `owner.grant` card.

`host.sign_in_code` takes `{job_id, renew?}`. With `renew: true` it first starts the
host's sign-in again (`handlers_cloud.restart_signin`, the function behind the page's
"Show a new code"), waits up to 30 s for the new code and answers it with `renewed: true`,
or `signin_starting` when the code is not up yet. Either way the answer carries the URL,
the user code and when it was shown, never a token or the launch record.

## Carriers

- **Dashboard chat**: an `owner.action` card, raised by core only (an agent cannot propose
  the kind). Its title is core's line. It expires after an hour. The card's validation
  and preview read the kind synchronously, so the carrier reads an app kind's declaration
  off the event loop first (`spec_of`) and pins it for them (`request_kinds.pinned`). A secret kind's step
  carries a typed field (`user` fill); the value goes only into that step's body.
- **Channel**: the spawn-approval seam widened to an owner question
  (`messaging.spawn_approval_delivery.deliver_owner_question`). Telegram and Discord
  register it. Slack does not: its spawn approval goes to the Slack DM and dashboard gate
  in `slack/gateway_runtime/subagent_wiring.py`, so a Slack conversation answers
  `no_approval_surface`.

## A late yes

The owner may answer after the tool stopped waiting, until the question expires. Core
resolves the facts again and acts only when they equal what the owner saw (`facts_changed`
otherwise, with a fresh card in the same chat). The asking chat learns the outcome without
a status tool: a card's result reaches its next turn through the card store's results
block; a channel's yes leaves a notice row and queues the line (`notes.leave`,
`[Owner action] ...`). A yes that restarts the gateway (`gateway.restart`,
`gateway.cutover`) ends the asking turn: its line is kept on disk under a MAC before the
action runs and queued again on the next start (`dashboard.restart_resume`) before the
cut chats resume. A cutover that could only stage the new checkout (`staged_only`, no
automatic restart) restarted nothing: the kept line is dropped, no restart line is told,
and the outcome's `result` carries the manual restart command.

## App-owned kinds

The manifest block:

```json
"ownerActions": {
  "kinds": ["host.attach", "worktree.discard"],
  "own": [{"name": "worktree.discard", "verb": "discard", "object": "a worktree and its uncommitted work",
           "risk": "high", "route": "/owner-actions/discard", "args": ["worktree"], "facts": ["worktree", "files"]}]
}
```

- `kinds` lists every kind the app's tools may ask for; `own` declares the app's own. An
  app cannot declare a core kind or a name under `host.`, `pod_sign_in.`, `gateway.` or
  `owner.`.
- `verb` is one of `choose`, `allow`, `discard`, `build`, `start`, `stop`, `change`,
  `register`; the card's sentence is core's: `<App> asks to <verb words> <object>.` and
  the facts.
- Each kind is one entry `<kind>@<sha256 of its declaration>` of the `ownerActions` grant
  family (explicit only). Installing approves the entries the install card listed; an
  update that adds a kind or changes one holds its entry back until the owner approves it
  on the app's page. Only approved kinds pass the flow's `kind_not_declared` check.
- Core calls the route with `POST {"owner_action": {"phase": "check", "kind", "args"}}`
  for the facts, and `{"phase": "perform", "kind", "args", "facts", "request_id", "via"}`
  on a yes. A list fact is kept as at most 20 names, a count and a digest of the whole
  list, so a late yes on a list that changed refuses. The facts also carry
  `_fingerprint`, a digest of the complete values the route answered and of the kind's
  grant entry: the card cuts each value to 120 characters, so a value that changed past
  the cut, or a declaration the app changed while the question stood, refuses
  `facts_changed`. A yes on a card or a channel prompt also re-checks that the kind is
  still approved (`kind_not_declared` otherwise). The `perform` call's `facts` omit the
  fingerprint.
- Core reads the route's answer to the end, up to 64 KiB (`app_answer_too_large` past
  it), so an answer that arrives in several pieces is read whole.
- The marker only core can set: an in-gateway route receives `OwnerActionCall`, which
  `ctx.owner_actions.call_of(request)` recognizes; a backend process receives the call
  signed as every proxied request plus `X-KiroCrew-Principal` of kind `owner-action`,
  which the proxy never signs for a request from outside. A disabled app is never called.

## The pods' key on an attached host

While pods sign in with the Kiro API key saved for them, the attach card's sentence is
`attach_engine.ATTACH_KEY_NOTICE` ("A pod there runs as {user}, can read and change that
user's files, and receives the pods' Kiro API key."), the fact `key` says so, and
`_attach_args` passes the sentence's id as `notice_id` (`attach_key_notice`; the plain
sentence is `attach_notice`, and the card's facts carry the id, so the `owner.action` card
shows the sentence in the dashboard's language): the attach records `key_acknowledged`
only when it is still the sentence that applies and the machine owner answered its question
(`Actor.answered_for_this`: their page, card or channel answer, or `mode:trust` /
`mode:yolo` on their own turn; a standing grant never). `host.check` with `acknowledged: true`
(`RequestKind.asks`; class `high`, `modes.risk_of`) asks with the line "{app} asks to let
{host} receive the Kiro API key saved for pods." and that sentence, and a mode answers it
as it answers every approval; it is refused `pod_key_not_used` while pods do not use the
key, and `owner_must_read` for a standing grant or a question-free read. An answer that is
not the machine owner's (see "Shared Crew teammates") runs the check, records nothing and
says `owner_must_read`. A plain check never sets it. An acknowledged check refuses
`pod_key_recipient_changed` if the SSH destination no longer resolves to the original account;
a plain one sends nothing then either, and its preflight reads that code. A check once the
host's detach has started is refused `host_being_detached` (409).
A `pod_sign_in.set_mode` or `remove_key` that leaves no key to send takes the key off the
attached hosts once saved and names them in `attached_hosts` (`cloud.md`, **Sign-in**).

## Another app's host

`host.attach`, `host.detach` and `host.check` take an optional `for_app`. The one approval
that lets an app ask for another app's host is its own approved exact entry
`=/api/hosts/attached`, the attach lane's cross-app entry; its `ownerActions` need not list
the kind. The target must be installed and hold the hosts grant (`target_not_granted`);
its own attach limit applies; a host of any other app is `not_this_app`. The line names
both apps ("Fleet asks to attach b@box for Builder ..."), and the audit row names the
target (`for=`) and the caller (`app=`). A grant with `for_app` covers only that caller,
that target and its glob; one without it covers only the caller's own hosts.

`host.attached_for_others` (no arguments, no question) answers the calling app the hosts
its tools attached for another app, attached or since detached:
`{"hosts": [{"job_id", "for_app", "destination", "label", "state", "detached_at"}]}`,
`state` `attached` or `detached`. It reads `attach["asked_by"]`, which the attach writes
from the asking tool's app as core resolved it; a page's own `page_app` claim never lists a
host, and neither does another app's attach. The same `=/api/hosts/attached` entry allows
it, or the kind in the app's `ownerActions`.

## Shared Crew teammates

A teammate reaches the owner's dashboard, so a teammate can press an owner action card.
Every action's audit rows and notices name who gave the yes (`Actor.caller`), never a flat
`owner`, and `via=` stays how it came: the person who pressed the card or clicked the page
(their dashboard user, as the Security Event Log names a card answer; the card's summary
says `The owner (<user>) said yes` or `Teammate <user> said yes`); the machine owner on a
channel prompt; for a grant, a mode or a question-free read, whoever sent the asking turn
(`callers.turn_sender`: the machine owner by their token subject on their own turn, a
teammate by the principal id on their row, `system` for a turn no person sent).
`Actor.host_owner` says whether that person is the machine owner; an action only the
machine owner may take reads it, never the caller's name.

- **Pressing an `owner.action` card**: in a session a teammate's press is an answer, named
  as theirs. In a Bot's chat (`background_tasks.is_bot_slot`; a chat it cannot find reads
  as a Bot's) the card hook refuses it `403 owner_only` before the step runs, as it refuses
  a `memory.send` card, and the card stays for the machine owner
  (`cards.teammate_refusal`).
- **Making a standing grant**: the machine owner only, in every chat. The card hook refuses
  a teammate's press of an `owner.grant` card `403 owner_only` ("Only the machine owner can
  make a standing grant.") before the grant route runs, and the card stays for the owner.
- **Reading and revoking grants**: a teammate may, as the owner gate admits them
  (`GET /api/owner-actions/grants`, `POST /api/owner-actions/grants/revoke`, an
  `owner.revoke` card): both only narrow what answers for the owner, and the revoke row
  names the teammate.
- **Typing the pods' key** (`pod_sign_in.set_key`): the machine owner only. A teammate's
  press on its card is refused `key_needs_owner` and saves nothing.
- **Acknowledging the pods' key** (`key_acknowledged`): only the machine owner's own answer
  (page, card, channel) or a mode's answer on their own turn. A teammate's card press, and a
  mode's answer on a teammate's turn, still attach or run the check, but record no
  acknowledgment: the answer carries `key_acknowledged: false`, `owner_must_read` (one
  sentence) and the `notice` to show the owner, and the row ends `key_acknowledged=no
  owner_must_read`.

The `owner_action.request` row of every request names the transport as its caller (`kirocrew-core`) and ends `sent_by=<who sent the asking turn> owner=yes|no`, by the same rule. A tool asking from a teammate's own turn is refused `not_owner_chat` before any decider
runs, and which turns a mode answers is `grant_answers.owner_action_answered_by`'s alone:
when that shared decider answers a teammate's turn, the attribution and acknowledgment rules
above already apply to it. `slot_is_owners` is unchanged.

## Invariants

- The asking chat is read only from the attested session; a non-strict call carries no
  key, so a sub-agent's call never lands on its parent's chat.
- A secret never reaches the request, the card's parameters, a channel, an answer, the
  audit log or a log line.
- The grants and kept-notes files are MACed under vault subkeys; a record the gateway did
  not write is dropped. Grant creation, revocation and use-count changes take effect only
  after the write succeeds. Only a missing grants file starts empty. A failed read leaves
  the store untouched, and the app detail page reports the error instead of hiding the card.
- No mode answers a secret or a grant's creation; Trust all tools and YOLO answer an
  attach and a forget, as the table above says.
- A new grant never drops a live one: expired and used-up grants are dropped first, and
  with 200 live grants a new one is refused `too_many_grants` with the store unchanged.
- The `owner.revoke` card has its own header ("Stop allowing without asking"), its decline
  is "Keep allowing", and each row it stops is labelled "Stops".

## Tests

`test/test_owner_actions_*.py`: the executor, the request route and relay, the card, the
channel carrier, standing grants, modes and gateway kinds, the secret kind, app kinds and
the cross-app attach.
