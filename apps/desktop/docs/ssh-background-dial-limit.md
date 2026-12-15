# Background dial limit per saved connection

Desktop opens one gateway socket per `(connection, profile)` pair. Over an SSH connection that
attaches to the host gateway, each pair also gets its own SSH login, capability probe
(`hermes gateway tickets --probe`), `gateway attach` and ticket channel on the remote host.

## What went wrong

With Bot Mode on and two or more saved connections, the bot relay keeps a socket for every profile
of every connection. Its roster sync asked all of them in the same tick, and a focus, wake or
network-online nudge redialed all of them together. On a host with many profiles that meant dozens
of simultaneous logins and Python starts. The host slowed down, the dials timed out, and they
retried together, so the host never recovered while Desktop stayed open. Quitting Desktop ended it.

The relay also pinned its sockets only on its first drain, 30 seconds after start. The first roster
sync therefore opened a socket per profile, released it, and the next sync dialed every profile
again.

## What Desktop does now

1. Background dials to one saved connection take turns: at most
   `CONNECTION_BACKGROUND_DIAL_LIMIT` (4) are in flight at once
   (`src/store/gateway-dial-failures.ts`). A background request waits for a dial ahead of it to
   settle and then dials. The reconnect ladder takes a later rung instead of joining the burst.
2. The user's own open (a click, a send, Reconnect) is never held back. It dials at once.
3. The limit is per saved connection. A busy host does not delay another host.
4. The relay pins its sockets before the first roster request, so a connected profile keeps its
   socket between syncs.

Profile isolation is unchanged: every profile keeps its own socket, SSH scope and tickets. Bot
delivery is unchanged: no profile is skipped, a waiting request is delayed and still served.

## What this does not change

1. A host with N profiles still ends up with N SSH masters and N ticket channels once everything is
   connected. The limit shapes how they are opened, not how many exist.
2. The limit lives in the renderer, so it counts per window.
3. A REST read for a profile whose backend is down still starts that profile's dial in the main
   process. Those follow open chats, not the roster, so they are few.
4. A cold start with many profiles now connects over a longer period instead of all at once.

## Checking it

`src/store/gateway-connection-dial-cap.test.ts` drives 75 profiles on one connection and checks
that a roster tick, a refused host and a focus nudge never have more than the limit in flight, that
every profile is still served exactly once, and that a foreground open is not delayed.

To turn the limit off for a comparison, set `CONNECTION_BACKGROUND_DIAL_LIMIT` to `Infinity`.

An operator who needs relief on an unpatched build can launch Desktop with
`--no-ssh-gateway-attach`, which skips the host-gateway probe and attach for SSH connections.
