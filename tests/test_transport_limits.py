"""F6 transport policy, not wire oracles.

Upstream commonlib replication/journal/objectstore/MinioStorageAdapter.ts:70-80
selects four attempts; serviceFeatures/targetFilter.ts:132-149 has no deadline.
The peer retains single-attempt unconditional publication for outcome safety.
"""
from dataclasses import replace
from io import BytesIO
import queue

import pytest

from config import ConfigError, load_config
from tests.test_config import COUCHDB_ENV, S3_ENV
from tests.test_object_storage import make_cfg

SECONDS = ('COUCHDB_CONNECT_TIMEOUT_SECONDS', 'COUCHDB_IO_TIMEOUT_SECONDS',
           'S3_CONNECT_TIMEOUT_SECONDS', 'S3_READ_TIMEOUT_SECONDS',
           'LIVESYNC_SELECTION_TIMEOUT_SECONDS')


@pytest.mark.parametrize('name', (*SECONDS, 'S3_MAX_ATTEMPTS'))
@pytest.mark.parametrize('value', ('0', '-1', 'nan', 'inf', '-inf', 'private-marker', '', None, True, [], {}))
def test_invalid_transport_values_are_value_free(name, value):
    env = dict(S3_ENV if name.startswith('S3_') else COUCHDB_ENV)
    env[name] = value
    with pytest.raises(ConfigError) as error:
        load_config(env)
    assert name in str(error.value)
    assert 'private-marker' not in str(error.value)


def test_fractional_attempts_refused():
    with pytest.raises(ConfigError, match='S3_MAX_ATTEMPTS'):
        load_config({**S3_ENV, 'S3_MAX_ATTEMPTS': '1.5'})


def test_transport_config_and_constructed_clients(monkeypatch):
    from object_storage import Boto3ObjectStorage
    from server import get_backend
    couch = load_config({**COUCHDB_ENV, 'COUCHDB_CONNECT_TIMEOUT_SECONDS': '11.5',
                         'COUCHDB_IO_TIMEOUT_SECONDS': '47',
                         'LIVESYNC_SELECTION_TIMEOUT_SECONDS': '17'})
    backend = get_backend(couch)
    timeout = backend._client.timeout
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (11.5, 47, 47, 47)
    backend._selection_init()
    assert backend._selection_worker.timeout == 17
    s3 = load_config({**S3_ENV, 'S3_CONNECT_TIMEOUT_SECONDS': '12',
                      'S3_READ_TIMEOUT_SECONDS': '48.5', 'S3_MAX_ATTEMPTS': '4'})
    configs = []
    class Events:
        @staticmethod
        def register(*args, **kwargs):
            pass
        register_first = register_last = register
    class Meta:
        events = Events()
    class Client:
        meta = Meta()
    def client(*args, **kwargs):
        configs.append(kwargs['config'])
        return Client()
    monkeypatch.setattr('boto3.client', client)
    Boto3ObjectStorage(s3.s3)
    assert (configs[0].connect_timeout, configs[0].read_timeout) == (12, 48.5)
    assert configs[0].retries['total_max_attempts'] == 4


def test_selection_exchange_uses_instance_deadline():
    from selection_engine import SelectionWorker, EngineFailure
    worker = SelectionWorker(timeout=.125)
    worker._requests = queue.Queue()
    class Responses:
        def get(self, *, timeout):
            assert timeout == .125
            raise queue.Empty
    worker._responses = Responses()
    with pytest.raises(EngineFailure) as error:
        worker._exchange('evaluate', {})
    assert error.value.cause == 'timeout'


@pytest.mark.parametrize('operation', ('get', 'list', 'exists', 'put_if_absent', 'put'))
def test_dropped_response_retry_policy(operation, monkeypatch):
    """Exercise actual SDK retries after a server accepts and the connection closes.

    Conditional repetition becomes 412; fallback PUT must remain ambiguous.
    A read timeout is the other way to lose a response; it is not repeated
    (test_a_timed_out_call_is_not_repeated) and stays the PUT case here for
    its withheld-cause check.
    Journal fallback consumer: storage_journal.py:_publish_mutation; upstream
    unconditional upload MinioStorageAdapter.ts:132-145 has no such protection.
    """
    from io import BytesIO
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import ConnectionClosedError, ReadTimeoutError
    from object_storage import Boto3ObjectStorage
    from storage_base import OutcomeUnknown
    storage = Boto3ObjectStorage(make_cfg(max_attempts=4, custom_headers=(('X-F6-Test', 'synthetic'),)))
    calls = []
    class Raw(BytesIO):
        def stream(self, amt=None, decode_content=False):
            yield self.read()
    def send(request):
        calls.append(request)
        assert request.headers['X-F6-Test'] == b'synthetic'
        if len(calls) == 1:
            if operation == 'put':
                raise ReadTimeoutError(endpoint_url='http://synthetic.invalid', error='private-marker')
            raise ConnectionClosedError(endpoint_url='http://synthetic.invalid')
        if operation == 'put_if_absent':
            return AWSResponse(request.url, 412, {}, Raw(b'<Error><Code>PreconditionFailed</Code></Error>'))
        body = (b'<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>'
                if operation == 'list' else b'ok' if operation == 'get' else b'')
        return AWSResponse(request.url, 200, {'content-length': str(len(body))}, Raw(body))
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
    for client in (storage._client, storage._write_client):
        monkeypatch.setattr(client._endpoint.http_session, 'send', send)
    if operation == 'put_if_absent':
        with pytest.raises(OutcomeUnknown):
            storage.put_if_absent('journal', b'data')
        assert len(calls) == 3  # PUT retry plus exact read-back
    elif operation == 'put':
        with pytest.raises(OutcomeUnknown) as error:
            storage.put('journal', b'data')
        assert 'private-marker' not in str(error.value)
        assert len(calls) == 1
    else:
        result = getattr(storage, operation)('journal', b'data') if operation == 'put_if_absent' else getattr(storage, operation)('journal')
        assert result == {'get': b'ok', 'exists': True, 'list': [], 'put_if_absent': 'exists'}[operation]
        assert len(calls) == 2


def test_transport_defaults():
    c = load_config(COUCHDB_ENV)
    s = load_config(S3_ENV)
    assert (c.couchdb.connect_timeout_seconds, c.couchdb.io_timeout_seconds) == (5, 30)
    assert (s.s3.connect_timeout_seconds, s.s3.read_timeout_seconds, s.s3.max_attempts) == (5, 30, 4)
    assert c.selection_timeout_seconds == s.selection_timeout_seconds == 5


def test_default_attempts_repeat_a_refused_connection(monkeypatch):
    """The device's count needs no configuration.

    A connection the store refuses is repeated three times on a read; the
    unconditional put stays at one attempt, so its lost response is reported.
    """
    from botocore.exceptions import EndpointConnectionError
    from object_storage import Boto3ObjectStorage
    from storage_base import MutationNotApplied, StorageUnavailable
    storage = Boto3ObjectStorage(load_config(S3_ENV).s3)
    assert storage._client.meta.config.retries['total_max_attempts'] == 4
    assert storage._write_client is not storage._client
    assert storage._write_client.meta.config.retries['total_max_attempts'] == 1
    calls = []
    def send(request):
        calls.append(request)
        raise EndpointConnectionError(endpoint_url='http://synthetic.invalid')
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
    for client in (storage._client, storage._write_client):
        monkeypatch.setattr(client._endpoint.http_session, 'send', send)
    for read in (lambda: storage.get('journal'), storage.list, lambda: storage.exists('journal')):
        calls.clear()
        with pytest.raises(StorageUnavailable):
            read()
        assert len(calls) == 4
    calls.clear()
    with pytest.raises(MutationNotApplied):
        storage.put('journal', b'data')
    assert len(calls) == 1
    single = Boto3ObjectStorage(replace(load_config(S3_ENV).s3, max_attempts=1))
    assert single._client.meta.config.retries['total_max_attempts'] == 1
    assert single._write_client is single._client


def test_selection_timeout_remedy_names_override():
    from selection_engine import EngineFailure
    message = str(EngineFailure('timeout'))
    assert 'LIVESYNC_SELECTION_TIMEOUT_SECONDS' in message
    assert 'restart' in message


def test_conditional_retry_keeps_prior_uncertainty(monkeypatch):
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError
    from object_storage import Boto3ObjectStorage
    from storage_base import OutcomeUnknown
    storage = Boto3ObjectStorage(make_cfg(max_attempts=3))
    calls = []
    def send(request):
        calls.append(request)
        if len(calls) == 1:
            # Server accepted creation, but the connection closed before the
            # response reached the SDK.
            raise ConnectionClosedError(endpoint_url='http://synthetic.invalid')
        raise EndpointConnectionError(endpoint_url='http://synthetic.invalid')
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
    monkeypatch.setattr(storage._client._endpoint.http_session, 'send', send)
    with pytest.raises(OutcomeUnknown):
        storage.put_if_absent('journal', b'data')
    assert len(calls) == 3


def test_retried_unsupported_conditional_keeps_uncertainty(monkeypatch):
    from io import BytesIO
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import ConnectionClosedError
    from object_storage import Boto3ObjectStorage
    from storage_base import OutcomeUnknown
    storage = Boto3ObjectStorage(make_cfg(max_attempts=3))
    calls = []
    class Raw(BytesIO):
        def stream(self, amt=None, decode_content=False):
            yield self.read()
    def send(request):
        calls.append(request)
        if len(calls) == 1:
            raise ConnectionClosedError(endpoint_url='http://synthetic.invalid')
        return AWSResponse(request.url, 501, {}, Raw(b'<Error><Code>NotImplemented</Code></Error>'))
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
    monkeypatch.setattr(storage._client._endpoint.http_session, 'send', send)
    with pytest.raises(OutcomeUnknown):
        storage.put_if_absent('journal', b'data')
    assert len(calls) == 2


def test_write_client_keeps_the_addressing_style(monkeypatch):
    """The one-attempt client for unconditional writes addresses the bucket as configured.

    Config.merge rebuilds from constructor arguments, so the addressing style
    assigned afterwards was dropped: with more than one attempt configured,
    the fallback PUT went path-style to a virtual-hosted endpoint.
    """
    from urllib.parse import urlsplit
    from botocore.awsrequest import AWSResponse
    from object_storage import Boto3ObjectStorage
    storage = Boto3ObjectStorage(replace(make_cfg(endpoint='https://objects.example'),
                                         max_attempts=4, force_path_style=False))
    assert storage._client.meta.config.s3 == storage._write_client.meta.config.s3 == {
        'addressing_style': 'virtual'}
    assert storage._write_client.meta.config.retries['total_max_attempts'] == 1
    seen = []

    class Raw(BytesIO):
        def stream(self, amt=None, decode_content=False):
            yield self.read()

    def send(request):
        seen.append(request)
        body = b'data' if request.method == 'GET' else b''
        return AWSResponse(request.url, 200, {'content-length': str(len(body))}, Raw(body))
    for client in (storage._client, storage._write_client):
        monkeypatch.setattr(client._endpoint.http_session, 'send', send)
    storage.put('k', b'data')
    assert storage.get('k') == b'data'
    assert [urlsplit(request.url).hostname for request in seen] == [
        'test-bucket.objects.example', 'test-bucket.objects.example']


@pytest.mark.parametrize('timeout', ('connect', 'read'))
@pytest.mark.parametrize('operation', ('get', 'list', 'exists', 'put_if_absent', 'put'))
def test_a_timed_out_call_is_not_repeated(operation, timeout, monkeypatch):
    """A timeout spends the call's whole budget while the server serves nothing else.

    The SDK repeats other transport failures; after either timeout it is told
    not to, and the call fails on its first attempt.
    """
    from botocore.exceptions import ConnectTimeoutError, ReadTimeoutError
    from object_storage import Boto3ObjectStorage
    from storage_base import MutationNotApplied, OutcomeUnknown, StorageUnavailable
    storage = Boto3ObjectStorage(make_cfg(max_attempts=4))
    error = (ConnectTimeoutError if timeout == 'connect' else ReadTimeoutError)(
        endpoint_url='http://synthetic.invalid')
    calls = []
    def send(request):
        calls.append(request)
        raise error
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
    for client in (storage._client, storage._write_client):
        monkeypatch.setattr(client._endpoint.http_session, 'send', send)
    call = {'get': lambda: storage.get('k'), 'list': storage.list,
            'exists': lambda: storage.exists('k'),
            'put_if_absent': lambda: storage.put_if_absent('k', b'data'),
            'put': lambda: storage.put('k', b'data')}[operation]
    expected = StorageUnavailable
    if operation in ('put_if_absent', 'put'):
        # Nothing was sent after a connect timeout; a read timeout loses the
        # answer to a request that was sent.
        expected = MutationNotApplied if timeout == 'connect' else OutcomeUnknown
    with pytest.raises(expected):
        call()
    assert len(calls) == 1


def test_the_attempt_on_a_transport_failure_decides_the_outcome(monkeypatch):
    """Through the real retry path: the last of several failures stays unknown, the only one is exact."""
    from botocore.exceptions import EndpointConnectionError, ReadTimeoutError
    from object_storage import Boto3ObjectStorage
    from storage_base import OutcomeUnknown
    storage = Boto3ObjectStorage(make_cfg())
    cases = [(EndpointConnectionError, 4), (ReadTimeoutError, 1)]
    for failure, sends in cases:
        calls = []
        def send(request, failure=failure):
            calls.append(request)
            raise failure(endpoint_url='http://synthetic.invalid')
        monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
        monkeypatch.setattr(storage._client._endpoint.http_session, 'send', send)
        with pytest.raises(OutcomeUnknown):
            storage.put_if_absent('k', b'data')
        assert len(calls) == sends


@pytest.mark.parametrize('attempt_seconds, sends', [(0.01, 4), (6, 1), (5, 2)])
def test_only_a_quick_failure_is_repeated(attempt_seconds, sends, monkeypatch):
    """A failure is repeated while the call has run for less than the connect timeout.

    A store that answers slowly and then drops the connection is not asked
    again: the server serves nothing else while the call waits, and its wait
    must not be repeated. The clock is replaced; each attempt costs its seconds.
    """
    import object_storage
    from botocore.exceptions import ConnectionClosedError
    from object_storage import Boto3ObjectStorage
    from storage_base import StorageUnavailable
    storage = Boto3ObjectStorage(load_config(S3_ENV).s3)
    assert storage._client.meta.config.connect_timeout == 5
    clock = [0.0]
    monkeypatch.setattr(object_storage, '_clock', lambda: clock[0])
    calls = []
    def send(request):
        calls.append(request)
        clock[0] += attempt_seconds
        raise ConnectionClosedError(endpoint_url='http://synthetic.invalid')
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
    monkeypatch.setattr(storage._client._endpoint.http_session, 'send', send)
    with pytest.raises(StorageUnavailable):
        storage.get('k')
    assert len(calls) == sends


def test_the_budget_is_the_configured_connect_timeout_and_starts_with_each_call(monkeypatch):
    """The gate reads S3_CONNECT_TIMEOUT_SECONDS, and measures each call from its own start.

    A timestamp kept per client instead of per call would make every later
    call look old and leave it without a repeat.
    """
    import object_storage
    from botocore.exceptions import ConnectionClosedError
    from object_storage import Boto3ObjectStorage
    from storage_base import StorageUnavailable
    storage = Boto3ObjectStorage(replace(make_cfg(), connect_timeout_seconds=0.05))
    clock = [0.0]
    monkeypatch.setattr(object_storage, '_clock', lambda: clock[0])
    attempt = [0.01]
    calls = []
    def send(request):
        calls.append(request)
        clock[0] += attempt[0]
        raise ConnectionClosedError(endpoint_url='http://synthetic.invalid')
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda seconds: None)
    monkeypatch.setattr(storage._client._endpoint.http_session, 'send', send)
    def sends_of_one_call():
        calls.clear()
        with pytest.raises(StorageUnavailable):
            storage.get('k')
        return len(calls)
    assert sends_of_one_call() == 4
    clock[0] += 60.0  # a later call, a minute after the first
    assert sends_of_one_call() == 4
    attempt[0] = 0.1  # slower than the configured budget
    assert sends_of_one_call() == 1
