# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Journal revision trees

- Replay journal files on the S3 backend the way a device receives them, with
  the published PouchDB code ported in `revision_tree.py`: a file's records are
  filtered, sorted and merged into each document's revision tree, which is cut
  to the device's limit of 100 revisions per path. The peer now holds the
  revision a device's database holds, so a note whose conflict was resolved in
  Obsidian no longer vanishes, and a discarded version is no longer served as
  the current one.
- Refuse a file a device refuses (the chunk-record contract of its decoder,
  invalid revision, unknown reserved key, reserved identifier, a document
  named like a member of `Object.prototype`, a duplicated chunk, malformed
  attachments — a local document's among them, before anything of its batch
  is written) instead of storing records a device drops, and keep what a
  device committed before refusing: the chunk batch, and the other records
  of a batch with one refused member. Three inputs a device accepts are
  refused as well because what it then holds depends on its engine, adapter
  or build: a revision position that converts to a number that is not
  finite (every other number is held as it arrives, a revision hash's
  included), a chain without an element, and a supplied `_rev_tree` or
  attachment that is not well-formed.
- Receive compact chunk records as the chunk documents a device's decoder
  makes of them: a chunk the state holds is kept as it is, two records for
  one chunk in a file refuse the file after the first is written. A chunk is
  held as a document and no file is written for it; a file a release before
  chunk documents wrote is read only for a chunk no document names, so it no
  longer stands in for a chunk document.
- Check and clean attachments as PouchDB does before a batch is written, a
  revision-deleted record's included; keep only the six attachment keys it
  knows, in its order, which the deterministic revision hash is taken over;
  let a metadata stub name an attachment of the chunk batch committed just
  before, and a migrating stub one an earlier row stored. Keep every body a
  legacy state held: one that a later row's replay displaces is kept as it was.
- Convert numbers as a device does when it receives: trim exactly the
  characters `ToNumber` trims, keep the sign of a negative numeric string, turn
  a radix literal beyond every double into `Infinity`, and hold an integer
  literal beyond the interpreter's digit limit or double precision as the
  double `JSON.parse` holds. No record now fails with a Python error where a
  device has a defined value. A number that is not finite is written as
  `null` in the spelling a chunk's revision is hashed over, as `JSON.stringify`
  writes it. A revision whose hash carries a hyphen, or whose position is
  negative, is not named by its tree, as PouchDB's own read decides; a winner
  under whose name no body is stored is missing, as a device's read reports it
  before it looks at the tree.
- Walk each record over a stack of its own when it is converted, hashed and
  copied for a new revision, so a record nested as deep as the decoder admits
  is held as a device holds it instead of failing on the interpreter's call
  stack.
- Hold a document, revision or attachment-digest name that carries a lone
  UTF-16 unit, as a device holds it; the state file stores such a key with its
  units spelled out.
- Give every new revision the base a device's file save names, as a device
  does when a file is saved over an existing entry: the revision the
  plugin's path read gives, which does not read the tree, carried into the
  `put`. Where the path read gives none, the plugin's writer writes as a
  legacy store does: over the object a raw `get` returns, and without a
  revision where that `get` reports the note missing, in which case PouchDB
  attaches the write below a winner the adapter kept deleted. A deletion
  takes the object a raw `get` returns. That is the base of a save that is
  forced, or of one the device keeps a record of the displayed revision for;
  a save that is not forced goes by that record, which the peer keeps none of.
  Where the tree does not name the base's revision (`2-7` for the hash `7`),
  the new revision is a root above the hash it spells, as it is on a device;
  the leaves there stay as conflicts and a read with the chain succeeds
  again. The tree
  that names the revision is the one of the document written: the chain of
  the base is not taken along, its generation is its own, and the chain
  published is the new revision's path there once the adapter's merge has
  attached it, the merge choosing the branch where several hold the base. A deletion is put over
  the object the same
  `get` returned. A revision of a
  format PouchDB refuses, a live winner whose slot holds no body and a
  revision-deleted winner the tree does not name are refused to writers:
  PouchDB answers such writes with an error and writes nothing. A revision tombstone is still an absent note for every reader, and
  updating or deleting it changes nothing; a revision-deleted chunk counts as
  missing. A deletion of an object that is not a live note publishes nothing,
  where a device writes a revision over it.
- Name each written revision by the base's generation plus one, as a double adds
  it, as core does: a first revision a device stores at 0 is followed by 1,
  where the peer refused the write; from 2^53 on, where a double holds no next
  integer, the revision named is a sibling of the base's (its own generation at
  2^53 and at 2^53 + 1, 2^53 + 4 at 2^53 + 2), and the chain published is the
  one the plugin reads back from the tree pouchdb-merge roots there. Over a
  revision-deleted winner whose generation prints with an exponent a device's
  database throws inside the put and writes nothing; the peer refuses the
  write.
- Hold a revision hash that converts to a number beyond every double, as a
  device holds it, where the peer refused the file: the tree is stored as
  the adapters store it, a JSON document in which the number is null, and
  the winner's name as the adapter spelled it while the batch ran. A raw
  `get` finds the base by that name; leaves and conflicts are named from
  the stored tree, a later record merges into it, and a read with the
  chain is refused as a device fails it. A revision position beyond every
  double is still refused: over such a root pouchdb-merge throws.
- Keep, beside that name, the flag that says whether the winning revision
  is deleted, as the adapter keeps it, and go by it where a device does: the
  listing (`allDocs`) and the admission of a write that names no revision
  (`updateDoc`); a plain `get` reads deletion from the stored tree. Where
  a number beyond every double beside a revision-deleted leaf whose hash is
  the string `null` gives two leaves one name in that tree, a device's
  `get` answers deleted, its listing still names the note and a write that
  names no revision conflicts; the peer lists the note the same way, refuses
  a write that names no revision, and a file saved over it names the revision
  its path read gives, as on a device. State written by builds of this change before the flag was kept
  beside the name is set aside and rebuilt from the journal.
- Read a note as the plugin's path read reads it (`getDBEntryMeta` with
  deleted documents included): a plain `get`, and where that answers
  deleted or missing, the revision the keyed listing names, read by name
  and confirmed. No chain is asked for. The reader had followed a `get`
  with `revs` and refused a winning revision the stored tree does not name
  by string — a numeric hash, one with a hyphen, a negative position, a
  hash beyond every double — which the plugin reads, copies, moves and
  writes to its vault. The oracle executes the plugin's own read for every
  document of every case.
- Name the base of a write as a file save names it: the revision the
  plugin's path read gives, carried into the put. Over a note two leaves
  name alike the save publishes a child of the kept revision, where the
  peer refused the write; over a revision tombstone whose content reads
  the new revision is named by a uuid, as a save's is, where the peer drew
  it as a hash. The content of a deleted entry reads as the plugin reads
  it, which decodes nothing, and a document the plugin's path read returns
  nothing for, a leaf or a type it does not know, is one no revision is
  named over; so is an entry whose eden holds a null member, on a legacy
  or untyped body as on any other: the plugin's read projects every
  member's data before it asks for a chunk. A string eden is indexed by
  its UTF-16 code units, as JavaScript indexes it. The oracle executes
  the plugin's own writer and deleter over every starting state.
- Write a save that names no revision of its own over the object a raw `get`
  returns, as the plugin's writer does: given no base, `putDBEntry` writes
  as a legacy store does (a falsy base is the "latest" target), over the
  revision a raw `get` supplies and without one only where that `get`
  reports the note missing. An entry whose content does not read, a leaf and
  a type the plugin does not know are such saves; the peer refused them
  where a device publishes a child of that revision. The document each write
  hands the `put` is the plugin's own: the oracle evaluates its writer and
  deleter from the pinned source, as it does its path read, runs them over
  the published database and records what they hand it, and the peer's
  record is held to it member for member.
- Compare a document's type as the plugin compares it. The plugin compares
  with `==`, and an array is joined for it: a body typed `["plain"]` is a
  plain entry and one typed `["notes"]` a legacy note on a device, where
  the peer, comparing strings, read neither: such a note was not read,
  listed or described, and a save over it took the wrong kind of put. Both
  backends now read, list and describe such a note as that type and take
  the base the path read gives. An object used as a primitive with a member
  named `toString` is a TypeError on a device, where the plugin's read of
  the entry fails: the peer refuses such a document with a typed error, by
  every read, save and deletion that reaches the type, and its listings leave
  it out. Where the adapter reads a revision back cut at a colon, the path
  read answers absent before it compares the type, and a save goes on without
  a revision. A body the plugin's deleter declines is declined without a put,
  whatever its revision spells: only a live note's revision is refused as
  PouchDB refuses the put.
- Store a journal's chunk record over a file of an earlier release that
  does not read, or reads empty. Such a file stood for the chunk document,
  so the record was skipped, the file was processed, and a note naming the
  chunk read the file for good — unreadable, or as empty text. A file that
  reads as text stands as it did, whatever its data: a device keeps its own
  document against a record that reads otherwise.
- Read the state of an earlier release as the journal's decoder reads a
  record when it is rebuilt: an integer literal is a double, where the
  release before kept it exact, so a revision hash beyond every double is
  null in the rebuilt tree as it is in a fresh replay and a later chain
  extends that leaf instead of rooting beside it. The row is kept as that
  release wrote it.
- Delete a legacy note by a revision tombstone, as the plugin's deleter
  does: `_deleted` with the body as stored, where a plain or newnote entry
  is marked `deleted` with the time. The peer had marked a legacy note
  `deleted` on both backends.
- Project a record's own `__proto__` member as the database's argument
  clone does: it never survives as a member. An object or null for it is
  the prototype the record is read through while the receive runs — a
  deletion flag, a revision chain or children named there are the
  record's — and any other value is ignored; the stored body keeps the
  record's own members. An object of the record is converted as
  JavaScript converts it through that prototype: with null the conversion
  fails and the batch is refused, with an array it is a join — unless a
  member named `join` is no function, as any member of a record is — over
  the length and the elements the whole chain gives, refused where the
  engine refuses it; a member named like one of `Object.prototype`'s is
  kept as a member, as the database's tables of special keys are plain
  objects; attachments the record reads there are not stored with the
  body. The conversion keeps its own frames — a join's length that is an
  object is converted first in a frame of its own — and a join's result is
  held to the engine's string bound in UTF-16 code units, before it is
  built. The peer had kept the member in the stored body,
  so an entry's eden held a chunk the device does not hold, or a null
  member the device never sees, and a file save named a base over it
  where the device names none, or the other way round.
- Retire the source of a rename over the object a raw `get` returns, as a
  device deletes a file that is gone. Where that object is no live note
  the source stays, as it stays on a device; the destination is saved
  all the same.
- Stop at the first stored document of an ignore file's names in the S3
  journal backend, as the CouchDB backend does and as a device has one
  file. One that is deleted or cannot be read is an absent ignore file;
  rules stored under the name a release before the prefix used no longer
  come back into force.
- Name the revision of a forced put by a uuid, as pouchdb-utils `rev` does
  over a base a file save names: over a leaf whose id lies below every uuid a
  device's write always wins, where an id drawn from every hex string could
  lose. Where the plugin's put names no revision and PouchDB hashes the
  device's own document, the peer draws the id.
- Publish each new revision with the chain a device reports for it, and read
  both deletion flags with JavaScript truthiness on both backends.
- Store each body in the by-sequence slot the IndexedDB adapter stores it in,
  `<id>::<rev>`, and read the document and the revision back off that name as
  the adapter's `decodeDoc` does. A revision that holds a colon is cut there,
  in UTF-16 code units, so that a character beyond the basic plane before the
  colon loses its low surrogate and keeps its high one in the document's id,
  and two documents whose id and revision spell one slot share it, as on a
  device; readers and writers then see what a device's database hands them.
  A merge that stems a revision away removes its slot with the attachment
  mappings it held, as the adapter's compaction does, so over a shared slot
  the other document's body goes with it. Each attachment of a stored body is
  mapped to its slot, mappings accumulate on a slot, and the attachment data
  a device holds is held: an attachment no slot maps any more is gone, and a
  stub naming it is refused. The records of a batch are stored in the order
  the adapter's transaction stores them: every document's records start
  together and a document's next record waits for the write before it, so a
  shared slot holds the body stored last in that order. A raw `get` returns the body of the winner's slot as
  it was stored, its deletion flag included. A note is not published over a
  chunk whose tree is there and whose body is not: it could not be read
  back. State of earlier releases is
  replayed on first open, and a body a replay stems away is kept beside.
- Rebuild state written by earlier releases on first open, in one transaction
  taken before the schema is inspected: no body the old state held is
  dropped, not one a replay stems away or stores in another form (attachment
  data made a stub of), and a name the state file stores escaped is tracked
  as it is stored. State holding any record a device refuses, or written in a
  layout no release wrote, is moved aside and rebuilt.
- Build the document a save, a copy or a rename publishes from the file
  alone, as a device's file save builds it, on both backends: `children`,
  `_id`, `path`, `ctime`, `mtime`, `size`, `type` and `eden`. The base gives
  its revision and, the peer having no file to read a creation time from,
  its `ctime`, and nothing else; a copy or a rename keeps the content's
  chunks and a legacy body's `data`, as it does not split the content again,
  and takes the other members from the source as they are, absent where the
  source has them not. The peer had carried every member of the base into
  the new document.
- Write a number beyond every double as a device writes it: a stored body
  keeps it as its record arrived, and the record published over it carries
  `null`, as `JSON.stringify` makes of it. The peer had refused to publish
  over such a note. The answer to a write is built from the published
  record. Write an integer a device's numbers cannot hold exactly as the
  double it holds: the journal's decoder reads a number as a device does,
  so a record published with it exact — a time given so — did not read
  back as written, and the publication was uploaded and then reported as
  of unknown outcome.
- Drop the text verdict the peer caches for the document a replaced slot
  decodes to, with the verdict of the document written: the two read one
  slot, and a note that had become text was still answered as non-text.
- Take a chunk file of an earlier release as available to the content read
  a file save names its base over: a soft-deleted note whose chunks are
  held as such files alone is recreated, copied over and renamed over as
  any note, where the peer had refused it. Give a refusal for the lack of
  an admissible base — the entry's body is there and its content does not
  read, or the path read answers nothing for it, and the device answers the
  save with a conflict — a diagnostic of its own, where it wore
  `is corrupt: the winning revision has no stored body`.

### Settings parity

- Clarify that agreeing newest devices win despite older disagreement; distinguish
  nonfatal ignore-name shapes from typed policy ambiguity and its overrides.

- Compare reconnect files with device-ingested text, type and Blob size; report
  typed transformations and isolate file failures while retaining raw digests.

- Resolve recommendation-only size and ignore-file policies from advertising
  devices before stale PREFERRED; arbitrate disagreements by positive numeric
  tweakModified, then PREFERRED or a typed ambiguity with operator recovery.
  Refresh journal policy, text budget and typed provenance atomically.

- Keep valid surrogate pairs together in V1 non-plain and plain zero-cap text
  writes by extending the cut one UTF-16 unit and resetting the next nominal
  size. Recompute moved-piece IDs; preserve safe partitions, binary splits,
  reads and caller lone-unit ingestion/wire handling.

- Classify CouchDB response failures by endpoint purpose: read-only POST remains
  a typed refusal; write acknowledgements retain uncertainty and recovery.
  Refuse undeclared operations before sending with upgrade guidance.

- Classify unreadable CouchDB PUT/POST/DELETE acknowledgements as outcome unknown
  with typed budget/encoding recovery and non-idempotent retry guidance. Preserve
  read refusals, uncertain orphan-leaf handling and move source-removal context.

- Match source-audited ordinary-file identities and writes at plugin 1.0.52 /
  commonlib 484c164: legacy/NFC and case-sensitive/insensitive paths, all V1/V2/
  V2-segmenter/V3 splitters, legacy migration, five chunk hash modes and Eden.
  Preserve JavaScript scalar coercion, UTF-16 lengths, Unicode boundaries,
  duplicate child order and empty tails. Refuse proven native loops, ambiguous
  chunk collisions and lossy binary parameter combinations with recovery guidance.
- Follow device disk-ingestion suffixes for text and binary content. Add binary
  attachment upload/download and editing of strictly valid UTF-8 textual newnotes.
  Admit files under vault syncMaxSizeInMB (default 50 MiB, equality admitted,
  <=0 unlimited), with structured skipped writes and readable oversized revisions.
  Invalid plain-path UTF-8 requires explicit lossy conversion.
- Derive useIgnoreFiles/ignoreFiles, size and text policy from vault settings,
  retaining independent local overrides. Keep syncOnlyRegEx/syncIgnoreRegEx as
  operator environment settings; they are not published in the milestone.
  Active selection uses verified
  pinned ECMAScript/minimatch code and requires Node 22+; inactive selection needs
  no Node. Refresh journal policies atomically and refuse incompatible active rules.
- Support CouchDB Basic/JWT authentication (HS256/HS512/ES256/ES512), per-backend
  token caching, startup session-identity checks and PKCS8 EC keys. Add CouchDB/S3
  custom headers for auth proxies and configurable S3 path/virtual-host addressing.
  For transport safety, refuse Content-Length, Transfer-Encoding, Host, hop-by-hop
  and Proxy-* overrides, including injected configurations.
- Read compressed CouchDB documents regardless of the write setting. Enable
  shorter-only compression under enableCompression while preserving CR/LF and BOM
  bytes. Bound inflation before read projection or reserved-prefix publication;
  LIVESYNC_COUCHDB_MAX_INFLATED_BYTES overrides a splitter-derived 32 MiB floor.
  Force HTTP identity encoding and bound streamed wire/decoded response bytes
  before JSON parsing; refuse unsupported encodings with recovery guidance.
- Use device JSON/TextEncoder wire encodings and retain original chunk IDs.
  Report BOM removal, invalid UTF-8/surrogate replacement, reserved compression
  prefix interpretation and journal transport_replacements through typed notices
  without rewriting the original tool result. Refuse CouchDB lone-surrogate
  publications before sending leaves because the real server rejects them.
- Complete aggregate scans and resumable CouchDB indexing by default, with unlimited
  note/byte scan defaults, configurable time budgets, cursors, page limits and fetch
  line windows. Share a whole-note text budget (max of positive vault policy and
  256 MiB; 0 unlimited override) across text tools and scans; complete byte downloads
  remain available. Isolate regex execution with configurable deadlines/output bounds.
- Resolve YAML aliases in properties/tags, preserve untouched key bytes during edits,
  and bound expanded nodes (20000), UTF-8 key/string bytes (4 MiB) and depth (200)
  through named environment overrides; raw-note access remains available.
- Make HTTP request-body admission explicit: LIVESYNC_MAX_REQUEST_BYTES defaults
  to 1 GiB, 0 unlimited. Bodies are held in memory; HTTP 413 requires raising the
  policy or any proxy limit. The OAuth authorization form retains its separate cap.
  Make storage and selection deadlines and safe S3 retry counts configurable.
- Retain revision history, historical/shared chunks and local-only survivors across
  wipe/epoch recovery. Quarantine state on identity changes and report state size.
  Confirm ambiguous conditional publication at the original key; retain outcome
  uncertainty when read-back cannot prove success. Protect rename sources when
  destinations are excluded or oversized; report partial moves and safe retry steps.
- Expose only typed diagnostic fields in configuration, tools and hosting logs;
  withhold remote values, headers, exception text and tracebacks. Verify installed
  selection module/worker hashes before execution. Freeze the tested environment in
  requirements.lock and pin the upstream watcher runner to Ubuntu 24.04.
- Deliberate differences remain: E2EE/path obfuscation are unsupported (#3/#4);
  filesystem reflection and internal/plugin sync are outside ordinary-tool scope;
  conflict automation and metadata deletion remain conservative. The peer never
  registers as a device or publishes tweak alignment. Operational replay, inflate,
  scan and property budgets are distinct from device file admission and name overrides.
- Persist each peer's S3_STATE_DIR and back it up before upgrades. Restart after
  configuration changes and align incompatible device tweaks. Use the focused
  configuration, differences, recovery and oracle-regeneration references. After a
  confirmed disposable-server wipe, ordinary sync creates service records; rebuilding
  from device files is the explicit recovery step before checking files.

### Earlier unreleased infrastructure

- Add storage-agnostic CouchDB/S3 backends, strict startup configuration,
  LIVESYNC_BACKEND, bearer auth and backend diagnostics. Default CouchDB URL to
  http://localhost:5984 and provide frozen dependency installation.
- Enforce create/overwrite, optimistic locking, soft-delete visibility and safe
  chunk publication; reject missing databases, malformed canvas and unsafe writes.
- Use round-trip YAML frontmatter and Obsidian-compatible links/graph resolution.
  Enforce OAuth password authorization with PKCE and preconfigured Claude callbacks;
  keep dynamic client registration disabled and document Codex bearer/HTTP setup.

## [1.0.1] - 2026-04-10

### Fixed

- `read_note_content` now raises `ValueError` on missing or malformed CouchDB chunks instead of silently skipping them — this was causing sections to disappear after search-replace on large documents
- `write_note` now creates the new chunk before deleting old ones so a mid-write failure cannot permanently corrupt the document
- `obsidian_update_note` catches `ValueError` from the read stage and returns an explicit error message instead of overwriting the note with incomplete content

## [1.0.0] - 2026-03-21

### Added

- Initial release: remote MCP server for Obsidian vault via CouchDB/LiveSync
- 20 tools: notes CRUD, properties, tags, canvas, link graph, templates
- OAuth 2.1 authentication for Claude.ai and Claude Code

### Docs

- Clarified that the built-in OAuth client is pre-configured for Claude only; added instructions for registering additional clients
