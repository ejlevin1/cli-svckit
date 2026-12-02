# Resources

## Templates

| template | content |
| --- | --- |
| `<tool>://subject/{subject}` | index of a subject (`index.v1`) |
| `<tool>://subject/{subject}/{name}` | one resource of a subject |
| `<tool>://live/{source}` | snapshot of a live source |
| `<tool>://live/{source}/log` | tail of the source as log lines |
| `<tool>://live/{source}/results` | test results (CTRF) of the source |

Templates are RFC 6570 level 1: simple `{var}` expansion only. A subject is percent-encoded when it is put into a
URI; the server decodes it once. Unknown subjects, names or sources are `-32602`. When the set of resources changes the
server sends `resources/list_changed`; a changed resource is announced with `notifications/resources/updated` to
whoever listened with `subscriptions/listen`.

## `ttlMs`

Every read result carries `ttlMs`: how long the consumer may reuse it without asking again. A provider sets it with
`Content(ttl_ms=...)`; the default is 0 (do not cache).

## `_meta` and annotations

A resource entry may carry these `_meta` keys:

| key | value |
| --- | --- |
| `io.github.ejlevin1.svckit/order` | integer, sort position |
| `io.github.ejlevin1.svckit/icon` | icon name or URL |
| `io.github.ejlevin1.svckit/sensitivity` | free label, e.g. `secret`: hide by default |

and the standard `annotations.audience` and `annotations.priority`. In Python these are the fields of
`ResourceSpec`.

## Rendering by MIME type

`cli_svckit.subjects.render_decision(mime)` tells a consumer how to show content (parameters and case of the MIME type
are ignored):

| MIME | kind | rule |
| --- | --- | --- |
| `text/markdown` | `markdown` | escape first, then CommonMark with GFM tables; no images, no raw HTML, `http`/`https` links only |
| `text/plain` | `text` | as is |
| `application/json`, `application/*+json` | `json_tree` | parse, show as a tree |
| `text/csv` | `csv_table` | RFC 4180 table |
| `image/png`, `jpeg`, `gif`, `webp` | `image` | raster only |
| anything else (HTML, scripts, SVG, PDF, unknown) | `download` | never inline |

Download-only content must be served with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff` and
`Content-Security-Policy: sandbox` (`DOWNLOAD_HEADERS`); inline kinds carry `nosniff`.

```python
from cli_svckit.subjects import RenderKind, render_decision

decision = render_decision("text/html; charset=utf-8")
assert decision.kind is RenderKind.DOWNLOAD and decision.headers["Content-Security-Policy"] == "sandbox"
```
