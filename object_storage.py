"""Object-storage access layer for the S3 journal peer (Plan B, Task 4).

This is the only module that talks S3. The journal backend (Tasks 5-7)
depends on the thin :class:`JournalObjectStorage` protocol; tests use
:class:`tests.fake_object_storage.FakeObjectStorage` instead of the
network. Upstream reference: ``MinioStorageAdapter.ts`` (ListObjectsV2
with ``StartAfter``, keys stored under a bucket prefix, GET →
``NoSuchKey`` semantics).

Key semantics (both implementations):

- **Keys are prefix-relative.** Callers use journal names such as
  ``1700000000000-docs.jsonl.gz``; the boto3 adapter prepends the
  configured bucket prefix (``S3Config.prefix``) on the wire and strips
  it from listing results. The fake performs no prefix logic.
- **Ordering is S3's lexicographic (UTF-8 binary) order**, strictly
  after ``start_after``. Numeric ordering of journal file names
  (``"10-..."`` sorts *before* ``"9-..."`` lexicographically) is the
  caller's duty: replay must process files by their integer millisecond
  prefix (Plan B Review Focus 3).
- **No delete exists anywhere** (spec section 7: journal objects are
  append-only and are never deleted or overwritten). The protocol
  deliberately cannot express deletion; a test pins this.
"""

from __future__ import annotations

from diagnostic_hygiene import PublicDiagnostic, cause_name
import logging
import time
from contextlib import closing
from typing import Protocol, runtime_checkable

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError, ClientError, EndpointConnectionError, ConnectTimeoutError,
    NoCredentialsError, PartialCredentialsError, ParamValidationError, ReadTimeoutError,
)

from config import S3Config, validate_transport_headers
from storage_base import StorageError, StorageUnavailable, MutationNotApplied, OutcomeUnknown
from replay_limits import ReplayLimits, ReplayBudgetExceeded

logger = logging.getLogger(__name__)

# S3 ListObjectsV2 never returns more than 1000 keys per page.
_MAX_PAGE_KEYS = 1000

# Operational compressed-object budget including control objects.
# See replay_limits.py for derivation; this is not a device file-size cap.
MAX_OBJECT_BYTES = ReplayLimits.max_object_bytes
_READ_BLOCK_BYTES = 1024**2


class ObjectSizeLimit(ReplayBudgetExceeded):
    """An object exceeded the bounded download size."""


# Error codes reported by S3-compatible stores for a missing object.
# HEAD returns 404 without a body, which botocore surfaces as code "404".
_MISSING_CODES = frozenset({"NoSuchKey", "NotFound", "404"})


@runtime_checkable
class JournalObjectStorage(Protocol):
    """Synchronous object-storage access for journal files.

    ``get`` returns the object bytes, or ``None`` when the key is
    missing. ``put`` returns ``None`` on success and raises
    :class:`~storage_base.StorageUnavailable` when the store rejects the
    write or is unreachable; note that the *journal* success contract
    (spec section 7.6) additionally requires the caller's read-back
    verification, which lives in the backend, not here. ``list`` returns
    prefix-relative keys in lexicographic order strictly after
    ``start_after`` (at most ``limit`` when given, which must be at least
    one or raises ``ValueError``); ``exists`` is a HEAD
    probe. There is intentionally no delete (spec section 7).
    """

    def get(self, key: str, *, max_bytes: int | None = None) -> bytes | None: ...

    def put(self, key: str, data: bytes) -> None: ...

    def put_if_absent(self, key: str, data: bytes) -> str: ...

    def list(self, start_after: str = "", limit: int | None = None) -> list[str]: ...

    def exists(self, key: str) -> bool: ...


def _is_missing(exc: ClientError) -> bool:
    """Whether a ClientError means 'no such object' (GET/HEAD miss)."""
    response = exc.response
    code = str(response.get("Error", {}).get("Code", ""))
    if code in _MISSING_CODES:
        return True
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == 404


# Set on a transport exception by the retry decision: the number of the attempt
# that raised it, the first being 1. Set in the request context before the first
# attempt is sent: when the call began.
_ATTEMPT = "_livesync_attempt"
_STARTED = "_livesync_started"
_clock = time.monotonic


def _single_attempt(exc: Exception) -> bool:
    """Whether the failure of a client call means that one request was sent.

    The SDK records on every parsed response how many retries preceded it, the
    retry decision records the attempt on a transport exception, and a
    credential or parameter error is raised before it sends anything. Any
    other exception may be the last of several attempts.
    """
    if isinstance(exc, (NoCredentialsError, PartialCredentialsError, ParamValidationError)):
        return True
    if getattr(exc, _ATTEMPT, None) == 1:
        return True
    if isinstance(exc, ClientError):
        retries = exc.response.get("ResponseMetadata", {}).get("RetryAttempts")
        if type(retries) is int:
            return retries == 0
    return False


def _stamp_start(request, **_kwargs):
    """Record when the call began, before its first attempt is sent.

    The request context is one dictionary for every attempt of a call.
    """
    context = getattr(request, "context", None)
    if isinstance(context, dict):
        context.setdefault(_STARTED, _clock())


def _retry_decision(budget: float):
    """Build the handler that answers the SDK's needs-retry event before its own.

    Only a quick failure is repeated, one that returned within ``budget``
    seconds of the call's beginning: the time allowed to make one connection is
    the measure of a failure a second attempt can settle. A timeout, or a
    failure that returned later, ends the call whatever the attempt count. The
    server serves nothing else while an S3 call waits, and a slow store must
    not have its wait repeated.

    A transport exception also gets the number of its attempt. A failure whose
    age cannot be read is not repeated.
    """
    def decide(response=None, caught_exception=None, attempts=None, request_dict=None, **_kwargs):
        if caught_exception is not None:
            setattr(caught_exception, _ATTEMPT, attempts)
            if isinstance(caught_exception, (ConnectTimeoutError, ReadTimeoutError)):
                return False
        context = request_dict.get("context") if isinstance(request_dict, dict) else None
        started = context.get(_STARTED) if isinstance(context, dict) else None
        if type(started) is not float and type(started) is not int:
            return False
        if _clock() - started > budget:
            return False
        return None
    return decide


class Boto3ObjectStorage:
    """boto3 implementation of :class:`JournalObjectStorage`.

    With a configured endpoint, ``cfg.force_path_style`` selects path or
    virtual-host addressing (path by default). AWS proper with an empty
    endpoint keeps boto3's default addressing and needs ``region`` in the URI.
    Connect/read defaults are 5/30 seconds, configurable via S3Config. Reads
    and conditional creates use the configured attempt count (the device's
    four by default); unconditional writes always use one attempt to expose
    ambiguous outcomes. A call runs on the caller's thread until it returns;
    a call that times out, or whose failure returns later than the connect
    timeout, is not repeated.

    Keys are prefix-relative: the adapter prepends ``cfg.prefix`` on the
    wire and strips it from listing results. Failures other than a
    missing key raise :class:`~storage_base.StorageUnavailable` whose
    public diagnostics contain closed operation/status and cause-class fields.
    Logs omit bucket, key, endpoint, credential values and remote error text.
    """

    def __init__(self, cfg: S3Config, *, max_object_bytes: int = MAX_OBJECT_BYTES):
        validate_transport_headers(cfg.custom_headers, "S3_CUSTOM_HEADERS")
        if max_object_bytes < 1:
            raise ValueError("max_object_bytes must be positive")
        self.max_object_bytes = max_object_bytes
        self._conditional_warning_logged = False
        if not cfg.bucket:
            raise ValueError("S3 bucket must be a non-empty string")
        self._bucket = cfg.bucket
        self._prefix = cfg.prefix or ""

        client_config = Config(
            connect_timeout=cfg.connect_timeout_seconds,
            read_timeout=cfg.read_timeout_seconds,
            retries={"total_max_attempts": cfg.max_attempts},
        )
        client_kwargs: dict = {
            "aws_access_key_id": cfg.access_key,
            "aws_secret_access_key": cfg.secret_key,
            # An empty region falls back to boto3's own resolution
            # (environment/profile); fine for MinIO, required for AWS.
            "region_name": cfg.region or None,
            "config": client_config,
        }
        if cfg.endpoint:
            client_kwargs["endpoint_url"] = cfg.endpoint
            # MinioStorageAdapter.ts:61-67 only sets forcePathStyle with an endpoint.
            client_config.s3 = {"addressing_style": "path" if cfg.force_path_style else "virtual"}

        self._client = boto3.client("s3", **client_kwargs)
        # Upstream MinioStorageAdapter.ts:70-80 requests four attempts. Reads
        # and conditional writes may retry; unconditional publication must not:
        # a lost response is OutcomeUnknown, even if a retry would succeed.
        self._conditional_retries = cfg.max_attempts > 1
        self._write_client = self._client
        if cfg.max_attempts != 1:
            # Built field by field: Config.merge rebuilds from constructor
            # arguments and drops the addressing style assigned above, which
            # sent unconditional writes path-style whatever the config says.
            write_kwargs = {**client_kwargs, "config": Config(
                connect_timeout=cfg.connect_timeout_seconds,
                read_timeout=cfg.read_timeout_seconds,
                retries={"total_max_attempts": 1},
                s3=client_config.s3,
            )}
            self._write_client = boto3.client("s3", **write_kwargs)
        for client in {self._client, self._write_client}:
            client.meta.events.register("before-send.s3", _stamp_start)
            client.meta.events.register_first(
                "needs-retry.s3", _retry_decision(cfg.connect_timeout_seconds))
        self.custom_headers_count = len(cfg.custom_headers)
        if cfg.custom_headers:
            from diagnostic_hygiene import silence_transport_logging
            silence_transport_logging()
            headers = dict(cfg.custom_headers)

            def add_custom_headers(request, **kwargs):
                # botocore endpoint.py:265-281 emits before-send after signing
                # and preparation, on each attempt. Mirror commonlib
                # MinioStorageAdapter.ts:86-100 finalizeRequest priority low.
                for key, value in headers.items():
                    request.headers[key] = value.encode("latin-1")

            self._client.meta.events.register_last("before-send.s3", add_custom_headers)
            if self._write_client is not self._client:
                self._write_client.meta.events.register_last("before-send.s3", add_custom_headers)

    # -- Key translation -----------------------------------------------------

    def _wire_key(self, key: str) -> str:
        """Protocol key → on-the-wire key (bucket prefix prepended)."""
        return self._prefix + key

    def _relative_key(self, wire_key: str) -> str:
        """On-the-wire key → protocol key (prefix stripped when present)."""
        if wire_key.startswith(self._prefix):
            return wire_key[len(self._prefix) :]
        return wire_key

    # -- JournalObjectStorage protocol --------------------------------------

    def get(self, key: str, *, max_bytes: int | None = None) -> bytes | None:
        try:
            response = self._client.get_object(
                Bucket=self._bucket, Key=self._wire_key(key)
            )
            with closing(response["Body"]) as body:
                limit = self.max_object_bytes
                if max_bytes is not None:
                    limit = min(limit, max_bytes)
                if response.get("ContentLength", 0) > limit:
                    raise ObjectSizeLimit("max_object_bytes", response["ContentLength"], limit)
                chunks = bytearray()
                while True:
                    block = body.read(min(_READ_BLOCK_BYTES, limit + 1 - len(chunks)))
                    if not block:
                        return bytes(chunks)
                    chunks.extend(block)
                    if len(chunks) > limit:
                        raise ObjectSizeLimit("max_object_bytes", len(chunks), limit)
        except ClientError as exc:
            if _is_missing(exc):
                return None
            raise self._unavailable("GET", key, exc) from None
        except BotoCoreError as exc:
            raise self._unavailable("GET", key, exc) from None

    def _put_failure(self, key: str, exc: Exception, *, may_have_retried=False) -> StorageError:
        public = self._unavailable("PUT", key, exc).diagnostic
        # A terminal failure says nothing about earlier attempts, unless this
        # was the only one. With retries allowed, retain uncertainty instead of
        # discarding the pending outbound record when an earlier accepted
        # response was lost; a first attempt refused is not applied, as with
        # one attempt configured.
        if may_have_retried and not _single_attempt(exc):
            return OutcomeUnknown(public)
        if isinstance(exc, (EndpointConnectionError, ConnectTimeoutError,
                            NoCredentialsError, PartialCredentialsError,
                            ParamValidationError)):
            return MutationNotApplied(public)
        if isinstance(exc, ClientError):
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if isinstance(status, int) and 400 <= status < 500 and status != 408:
                return MutationNotApplied(public)
        return OutcomeUnknown(public)

    def put(self, key: str, data: bytes) -> None:
        try:
            self._write_client.put_object(
                Bucket=self._bucket, Key=self._wire_key(key), Body=data
            )
        except (ClientError, BotoCoreError) as exc:
            raise self._put_failure(key, exc) from None

    def put_if_absent(self, key: str, data: bytes) -> str:
        """Create atomically when supported by the S3-compatible provider."""
        try:
            self._client.put_object(
                Bucket=self._bucket, Key=self._wire_key(key), Body=data,
                IfNoneMatch="*",
            )
            return "created"
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in {"412", "PreconditionFailed"} or status == 412:
                retries = exc.response.get("ResponseMetadata", {}).get("RetryAttempts", 0)
                if type(retries) is int and retries > 0:
                    # Upstream MinioStorageAdapter.ts:70-80,132-145 retries
                    # uploads. A lost acknowledgement followed by 412 must not
                    # become a second journal publication under another key.
                    diagnostic = self._unavailable("PUT", key, exc).diagnostic
                    try:
                        identical = self.get(key) == data
                    except (StorageError, OSError):
                        raise OutcomeUnknown(diagnostic) from None
                    if not identical:
                        raise OutcomeUnknown(diagnostic) from None
                    return "created"
                return "exists"
            if code in {"NotImplemented", "NotSupported", "UnsupportedOperation",
                        "UnsupportedHeader", "NotImplementedException",
                        "XNotImplemented", "501"} or status == 501:
                # A later unsupported response cannot undo an earlier accepted
                # creation whose response was lost. Never enter the fallback
                # (and discard recovery intent) in that case.
                retries = exc.response.get("ResponseMetadata", {}).get("RetryAttempts", 0)
                if type(retries) is int and retries > 0:
                    raise OutcomeUnknown(self._unavailable("PUT", key, exc).diagnostic) from None
                if not self._conditional_warning_logged:
                    logger.warning('conditional journal publication unsupported; using B-10 fallback; cause: %s', cause_name(type(exc)))
                    self._conditional_warning_logged = True
                return "unsupported"
            raise self._put_failure(key, exc, may_have_retried=self._conditional_retries) from None
        except BotoCoreError as exc:
            raise self._put_failure(key, exc, may_have_retried=self._conditional_retries) from None

    def list(self, start_after: str = "", limit: int | None = None) -> list[str]:
        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1 or None")
        keys: list[str] = []
        kwargs: dict = {"Bucket": self._bucket, "Prefix": self._prefix}
        if start_after:
            kwargs["StartAfter"] = self._wire_key(start_after)
        seen_tokens: set[str] = set()
        while True:
            if limit is not None:
                kwargs["MaxKeys"] = min(limit - len(keys), _MAX_PAGE_KEYS)
            try:
                response = self._client.list_objects_v2(**kwargs)
            except (ClientError, BotoCoreError) as exc:
                raise self._unavailable("LIST", start_after, exc) from None
            for obj in response.get("Contents") or []:
                wire_key = obj.get("Key", "")
                if not wire_key.startswith(self._prefix):
                    continue  # defensive, mirrors the upstream adapter
                keys.append(self._relative_key(wire_key))
            if not response.get("IsTruncated"):
                break
            token = response.get("NextContinuationToken")
            if not token:
                break
            if token in seen_tokens:
                raise StorageError("object storage listing made no pagination progress")
            seen_tokens.add(token)
            # StartAfter only applies to the first page; continuation
            # pages are driven by the token alone.
            kwargs.pop("StartAfter", None)
            kwargs["ContinuationToken"] = token
            if limit is not None and len(keys) >= limit:
                break
        if limit is not None:
            keys = keys[:limit]
        return keys

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(
                Bucket=self._bucket, Key=self._wire_key(key)
            )
            return True
        except ClientError as exc:
            if _is_missing(exc):
                return False
            raise self._unavailable("HEAD", key, exc) from None
        except BotoCoreError as exc:
            raise self._unavailable("HEAD", key, exc) from None

    # -- Error shaping -------------------------------------------------------

    def _unavailable(self, operation: str, key: str, exc: Exception) -> StorageUnavailable:
        """Report safe context without exception text or traceback details."""
        logger.warning('object storage %s failed; cause: %s',
            operation if operation in {'GET', 'PUT', 'HEAD', 'LIST'} else '<value hidden>',
            cause_name(type(exc)))
        status = exc.response.get('ResponseMetadata', {}).get('HTTPStatusCode') if isinstance(exc, ClientError) else None
        return StorageUnavailable(PublicDiagnostic(operation=operation, transport='S3',
            status=status, cause=type(exc)))
