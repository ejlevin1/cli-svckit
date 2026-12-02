# Overload behaviour

A slow reader or a flood of events must never stall control traffic. The rules below are normative for servers.

## Priorities

The writer sends in this order: **control responses**, then **resource notifications**, then **events**. A burst of
events cannot delay a tool result or a `notifications/resources/updated`. Target: control p95 under 200 ms during a
flood of 200 events per second.

## Per subscription

`cli_svckit.live.FrameScheduler` guards each subscription:

- a token bucket, default 20 events per second (burst equal to the rate); `log` frames are batched into one;
- a bounded queue (default 256);
- on overflow, `progress` and `status` coalesce (the newest replaces the queued one), otherwise the oldest frame is
  dropped; the next delivery carries `truncated` and a `gap` frame stating how many were lost;
- the writer never blocks on a full pipe: a write that cannot proceed counts as a timeout and the frames wait or are
  dropped by the rules above.

## Resume

Cursors are opaque. After a reconnect the client passes the last cursor: the server replays what it still has,
or marks a gap. No event is delivered twice or skipped silently across a resume.

## Cost control

Expensive work for a source starts with its first subscriber and stops after its last. `Relay` adds a grace period
before it closes an idle upstream, `max_subscribers` and `max_sources` limits (`RelayFull`), and a per-subscriber queue.
