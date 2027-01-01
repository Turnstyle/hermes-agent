# Fleet notes

Operating lessons from running this fork across several machines. Each note
says what happened, where the behavior lives, and what to do about it. These
are notes for operators and bots. They change no Hermes behavior.

## 1. A refused Conduit workstream send can stall unattended work

**Seen:** 31 Dec 2026, during a Hermes v1.1.2 switch on one node.

**What happened.** A Conductor's Bot Chat was driving the switch through a
Conduit workstream. Two `work_send` calls in a row came back refused:

```
error: too_many
You've sent W56 8 messages in the last hour from turns the user didn't start,
the most this allows, so this one wasn't sent. Tell the user what's going back
and forth and let them decide.
```

The Bot Chat did not tell the user and did not send again once the hour had
passed. The next switch attempt, due about 20 minutes later, ran about 18 hours
later when a person asked why the node was still on the old version. The node
stayed healthy on the old version the whole time, so nothing was lost except
the time.

**Where the limit lives.** It is in the Conduit plugin (`conduit_push`, seen in
version 0.364.3), not in Hermes itself. There are two separate hourly limits,
and both are constants in the plugin source, not settings:

| Limit | Value | Counts | Error returned |
|---|---|---|---|
| `OWN_SENDS_PER_HOUR` (`work_coord.py`) | 8 | messages to one workstream in a rolling hour, from turns the Bot Chat started itself (background results, notices, timers) | `too_many` |
| `ASK_PAIR_PER_HOUR` (`work_tool.py`) | 10 | asks, notes and handoffs from one bot to one other bot in an hour | `busy` |

A turn the user starts does not count toward the first limit. Long unattended
work is exactly the case that reaches it: every background result that leads to
another message to the workstream counts.

**What to do.**

1. Treat a refused send as a stop, not a delay. The refusal means nothing was
   sent and nothing will be sent later. There is no queue behind it.
2. On `too_many` or `busy`, tell the user in the same turn what was not sent
   and what it was holding up. The refusal text asks for exactly this.
3. If the held work has a time attached, give it another route at once: a
   direct peer message, a Kanban card for the owner, or a one-time timer that
   sends again after the hour. Write down which route was used.
4. Spend the budget deliberately during long unattended work. Put several
   points in one message. Eight separate nudges in an hour uses all of it.
5. Do not count a message as delivered until its result has been read. A tool
   call that returns `ok: false` looks like any other result in a busy turn.
6. After any refusal, check the deadline it was attached to before ending the
   turn. The failure here was not the limit. It was that nobody looked again.

**Open.** Whether the plugin should make these limits a setting, or raise a
phone notification by itself when a send is refused in a turn the user did not
start, is a question for the plugin's author.
