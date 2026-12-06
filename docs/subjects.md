# Subjects

A **subject** is the thing a consumer cares about: a job, a session, a build. It is an absolute URI per RFC 3986,
at most 512 characters, and it is formed by the consumer. A provider may serve subjects it did not create.

## Patterns

A provider declares `SubjectPattern(glob, attrs)`: a shell-style, case-sensitive glob over the whole URI and optional
static attributes. A consumer reads only providers whose patterns match; a provider that does not match gets zero
reads. A subject nobody knows gets an empty index in well under 100 ms.

```python
from cli_svckit.api import SubjectPattern

patterns = [SubjectPattern("example://jobs/*", {"kind": "job"})]
assert patterns[0].matches("example://jobs/build-1")
```

A provider serves every subject its glob matches. `attrs` describe the provider for routers: `SubjectRouter`
compares them with `Provider.attrs`. `match_subject(uri, patterns)` without attrs is glob-only; with `attrs` given
(even `{}`) a pattern's filters must be present and equal.

In the index and content URIs the subject is percent-encoded (`quote(subject, safe="")`, so `/` and `:` become `%2F`
and `%3A`); the server decodes it exactly once, so a subject that contains a literal `%2F` is kept as is.

`cli_svckit.subjects` has `validate_subject`, `match_subject` and `SubjectStore` (a small persisted map from
subjects to items, with change listeners, for providers that track the subjects they have seen).

## Index

`<tool>://subject/{subject}` returns the index of a subject (schema `index.v1`): its readable resources and its live
sources.

```json schema=index.v1
{
  "subject": "example://jobs/build-1",
  "resources": [
    {"name": "log", "title": "Build log", "mime": "text/plain", "description": "", "order": 1,
     "icon": null, "sensitivity": null, "audience": ["user"], "priority": 0.5}
  ],
  "sources": [{"id": "build-1", "title": "Build progress", "frames": ["status", "progress"], "active": true}]
}
```

A source entry may carry `"status": {"state": "waiting", "text": null, "time": 1795000000.0}`: the newest `status`
frame of the source (`SourceInfo.status`, redacted like frames). The key is optional; 0.3 parsers ignore it.

`<tool>://subject/{subject}/{name}` reads one resource. See [resources.md](resources.md). A subject or name that does
not exist is an invalid-params error (`-32602`).

## Watching a subject

`client.watch_subject(subject)` yields `SubjectUpdate(kind, name, rev)` signals, never payloads: refetch with
`index` or `read`. `index` is yielded once when the watch is established and again after every reconnect (updates
are not replayed); `resource` follows `Service.notify_updated(subject, name)`; `sources` follows a live source being
added, ended or pruned (the library calls `notify_updated` for the source's subjects itself). `rev` counts the
updates of one watch.

## Several providers

`cli_svckit.fanout.SubjectRouter` queries only the matching providers, with a timeout and a short cache, merges the
indexes and reports a failing provider under `errors` without affecting the others.

```python
from cli_svckit.api import ServiceClient, SubjectPattern
from cli_svckit.fanout import Provider, SubjectRouter

def make_router(alice: ServiceClient, bob: ServiceClient) -> SubjectRouter:
    return SubjectRouter({
        "alice": Provider(alice, [SubjectPattern("example://jobs/*")]),
        "bob": Provider(bob, [SubjectPattern("example://sessions/*")], ttl_ms=0),
    })
```

`SubjectRouter.watch(subject, kind=None)` merges `watch_subject` of every matching provider into
`RoutedUpdate(provider, update)` items (only `kind` when given). A provider whose watch fails ends only its own
stream.
