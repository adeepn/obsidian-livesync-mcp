# S3 journal operation

Set `LIVESYNC_BACKEND=s3` and choose exactly one connection form.
Use the URI or individual-variable block in the quick start matrix.
Prefix is prepended literally to object keys; include a trailing slash for a
folder prefix. Shared state settings work with either connection form.

Before each tool operation, the backend refreshes its local state. On first
use, this replays the full journal history. This one-time replay can take a
long time for a large vault. Startup validates settings and opens local state; it does not replay
journals. Subsequent refreshes use the processed-file ledger. A confirmed remote
wipe clears only deduplication tracking and starts replay from the beginning;
local notes and chunks stay readable. Use a dedicated writable
state directory per vault/peer and persist it across restarts. It contains
`journal.sqlite3` (revision trees, every document a device holds — chunk documents
included — and processed journals) and `chunks/` (files written by releases before
chunk documents; read only for a chunk no document names).

`obsidian_refresh` lists remote journals and replays unseen files.
`S3_REFRESH_MIN_INTERVAL_SEC` is the minimum spacing between refresh attempts, including failures
and partial budget stops (positive seconds, default 5); calls within that interval are skipped.
Ordinary tool calls refresh automatically using the same throttle. There is
no background polling. `obsidian_refresh` also uses this throttle; allow the
interval to elapse to receive subsequent device changes. Internal callers can use
`refresh(force=True)` to bypass the throttle. Refresh failures
return a tool error instead of serving stale data. Calls throttled after an
unresolved failure also return an error; a successful refresh clears that failure.

Replay protection budgets are an explicit difference from the device, documented
under [Size behavior](size-policy.md). A trip returns an actionable error;
completed files stay processed. Key-limited sweeps continue from their last
listed key, then restart from the beginning so late objects below the cursor
are eventually discovered. Files are numerically ordered within each window.
Byte/time stops retry the unfinished window and skip its processed files.
The time budget is checked between synchronous operations; an in-flight request,
parse or SQLite transaction can finish after the deadline. Configure budgets
large enough for one journal plus control reads. Restarting the server restarts
the listing sweep; the durable ledger preserves progress.

Local state directories and chunk shards are private (`0700`); the SQLite file
uses `0600`. Opening an existing state directory tightens permissive directory
modes and logs each correction once.

Remote storage is append-only: updates publish new journal objects.
Publication first attempts atomic create-only `PutObject(IfNoneMatch="*")`
(Ruling B-13). Occupied keys are regenerated, with at most ten attempts;
read-back verification still precedes local application. Providers reporting
conditional writes as unsupported use the B-10 exists-precheck + put fallback,
with a warning logged once per adapter. That compatibility fallback retains
the race between the precheck and upload.
The backend never deletes S3 objects, prunes history, or runs remote garbage
collection. Deleting a note publishes a tombstone; it does not remove journal
objects. Automatic dedupe resets retain all local documents and chunks.

Concurrent edits can leave sibling revisions. The peer replays every journal
file the way a device receives it and holds the revision a device's database
holds: a revision that conflict resolution did not delete (`_deleted`) beats a
deleted one, then the higher position wins, then the greatest revision hash.
Each document's tree is cut to the device's limit of 100 revisions per path,
so a late ancestor can become a branch of its own again, as on a device. A
file a device refuses is refused here too and stays unprocessed; what a
device committed before refusing stays as well (its chunk batch, and the
the other records of a batch with one refused member). A compact chunk record is
received as the chunk document a device's decoder makes of it: a chunk the
state holds is kept as it is, and two records for one chunk in a file refuse
the file. A chunk is held as a document; no file is written for it. Every new revision
the peer publishes takes the base a device's file save takes, the revision
the plugin's path read gives or, where that read gives none, the object a raw
`get` supplies as the plugin's writer takes it, and descends from it: over a
revision-deleted winner too, and where the tree does not name that revision,
as a new root above its hash. That is the base of a save that is forced, or of
one the device keeps a record of the displayed revision for; the peer keeps no
such record ([peer limits](peer-limitations.md#how-the-peer-differs-from-a-device)). The document a save publishes is the one a device's file
save writes, built from the file alone (`children`, `_id`, `path`, `ctime`,
`mtime`, `size`, `type`, `eden`); the base gives its revision and, the peer
having no file to read a creation time from, its `ctime`, and nothing else.
A copy or a rename publishes the same members, with the content's chunks as
the peer holds them (it does not split the content again, so a legacy body's
`data` goes with them), and takes `ctime`, `size`, `type` and `eden` from the
source as they are: a source without one of them, a legacy or an untyped
body, gives a destination without it, where a device would read it from the
file. A number beyond every double in a stored body is
written `null`, as `JSON.stringify` writes it, and an integer a device's
numbers cannot hold exactly — a time given so, or one an earlier release
stored — as the double it holds. A deletion takes the object a raw `get` returns ([peer limits](peer-limitations.md), the slot a
body is stored in). A successful write confirms publication, not that it will
remain the winner.
Sibling revisions remain available to LiveSync's conflict UI in Obsidian for
resolution.

Supported S3 vault settings are legacy path identity (normalization version 0)
and NFC identity (version 1), each with case-insensitive or case-sensitive
filenames. Both backends follow the vault setting. NFC aliases composed and
decomposed names even in sensitive mode. Existing local state with another
identity archives the old store in quarantine and starts fresh; incompatible
metadata IDs are refused. E2EE
and path obfuscation remain unsupported.

## Surrogate wire encoding

At commonlib `484c164450d61deb2e301582b60cb9b5f9fa977f`,
`src/replication/journal/journalRecords.ts:69-77` encodes compact leaf records
with `TextEncoder`, replacing each unpaired UTF-16 surrogate unit with U+FFFD.
Metadata records use `JSON.stringify(doc) + "\n"`: non-ASCII remains UTF-8,
and unpaired surrogates become lowercase six-character `\udXXX` escapes.
The reader remains a fatal UTF-8 decoder (`journalRecords.ts:79-108`).
Compression wraps these exact frame bytes in raw DEFLATE.

The plugin's legacy V1 non-plain and plain zero-cap cuts can separate an
emoji's surrogate pair (`chunks.ts:234-252`), causing two U+FFFD characters on
other devices. The peer's own writes extend such cuts one UTF-16 unit and reset
the next nominal size, preserving valid astral characters and recomputing IDs.
V2/V2-segmenter/V3 already protect their text cuts. Reads do not repair old
plugin corruption. Caller-provided lone units still undergo Blob ingress
replacement (`input_surrogates_replaced`). Wire-level lone-unit handling remains
unchanged: successful write metadata includes the integer
`transport_replacements` only when its publication replaced units; tool text adds:
“The LiveSync journal transport replaces unpaired surrogate units with U+FFFD;
the note is stored exactly as devices would store it.” Counts refer to emitted
compact records, counting each unique chunk once. Metadata escapes are lossless
and do not count as replacements. An ordinary write has no extra field or text.

There is no encoding setting. Re-read the published note to inspect the same
text other devices receive. See the dated upstream [GOTCHA] in the settings
parity spec and `tests/fixtures/surrogate_wire_upstream.json` for executable
upstream frame bytes and decoded records.


## Custom connection headers and addressing

`S3_CUSTOM_HEADERS` accepts plugin **Custom Headers** lines or a JSON object.
These custom headers are applied on every final signed S3 request, including
GET, LIST pages, HEAD, PUT, conditional PUT and exists+put fallback. The
botocore `before-send.s3` hook runs after signing/preparation and can override
any SDK header, matching `MinioStorageAdapter.ts:86-100`. Invalid overrides can
break authentication; remove them or use the proxy's required header names.
`S3_FORCE_PATH_STYLE` defaults to `true`, matching upstream defaults:210 and
the existing peer. Set false for virtual-host addressing. Like upstream
`MinioStorageAdapter.ts:61-67`, this option applies to configured endpoints;
without one, SDK endpoint rules apply. DNS-compatible bucket/host names and
appropriate TLS certificates are required; IPs and incompatible bucket names
may fall back to path style under SDK rules. The Python and JavaScript SDKs
may differ in endpoint resolution edge cases.
See [proxy examples and credential handling](connecting-storage.md#reverse-proxies-and-auth-proxies).
Only typed `custom_headers_configured` and `custom_headers_count` diagnostics
are exposed, never header names or values.

## Transport policy

S3_CONNECT_TIMEOUT_SECONDS=5 and S3_READ_TIMEOUT_SECONDS=30 accept positive
finite seconds; raise and restart for slow healthy storage. S3_MAX_ATTEMPTS=4
accepts a positive integer and includes the initial attempt; it is the count
upstream `MinioStorageAdapter.ts:70-80` configures. S3_MAX_ATTEMPTS=1 restores
a single attempt on list/get/exists and conditional put_if_absent. The count
applies to quick failures: a connection the store refuses, closes or resets,
a response it asks to repeat, each returned within S3_CONNECT_TIMEOUT_SECONDS
of the call's beginning. A timeout, or a failure that returns later, is not
repeated with any count; upstream repeats both, which is a difference.

| Call | SDK attempt policy | Lost-response consequence |
| --- | --- | --- |
| list / get / exists | Configured count, none after a timeout | Safe read repetition; final failure remains unavailable |
| put_if_absent | Configured count, none after a timeout | A retried 412 triggers exact byte read-back at the original key: identical bytes confirm that publication; absent, different or unreadable bytes retain the recovery record and report Outcome unknown. Only a non-retried collision allocates another candidate. A transport failure that ends several attempts, or a response that follows a retry, retains outcome unknown because an earlier attempt may have succeeded |
| unconditional put (exists+put fallback) | Always one | Outcome unknown; publication stops without retry; re-read before deciding to retry |

With any count, a failure that proves nothing was applied is reported as not
applied: a 4xx response other than 408 with no retry before it, a connection
that could not be made on the only attempt, a request the SDK did not send.

Reads and conditional creates default to the device's four attempts, so a
connection the store closes or refuses is repeated instead of failing the tool
call. One attempt was the default while an accepted upload with a lost
response was ambiguous; that holds for the unconditional put only, which
always stays at one attempt. Conditional retries cannot overwrite an existing
key, but can leave an extra immutable journal candidate after a lost response.
This does not remove the fallback's exists+put race on providers without
conditional-write support. Custom headers and timeouts apply to both SDK
clients.

An S3 call runs on the server's event loop: while it waits, no other request
is served. The timeouts bound one attempt, not the whole call: 5 s to
connect and 30 s of silence between two reads of a response, with the
lookup of the endpoint and each of its addresses outside that count. Only a
quick failure is repeated, one that returned within S3_CONNECT_TIMEOUT_SECONDS
of the call's beginning, the time allowed to make one connection. A timeout
exception, or a failure that returned later, ends the call whatever the
count. A repeat is decided only while the call is still within that budget;
its backoff and the attempt that follows are not bounded by it, so a slow
store never has its wait repeated. Each repeat waits the SDK's backoff: under
half a second for transport failures, up to 7 s for throttling responses and
up to 5 s more per retry when the store sends x-amz-retry-after.

An unsupported-conditional response after a lost-response retry is also outcome
unknown; it cannot safely select the exists+put fallback. A first-attempt
unsupported response still selects that compatibility fallback.
