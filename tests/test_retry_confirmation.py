"""Journal uncertainty contract; not a plugin wire-format oracle.

Pinned commonlib MinioStorageAdapter.ts:70-80,132-145 retries uploads.
The peer must prove an ambiguous attempt at its original immutable key.
"""
from io import BytesIO
from urllib.parse import urlsplit, unquote

import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ConnectionClosedError, ReadTimeoutError

from object_storage import Boto3ObjectStorage
from storage_base import OutcomeUnknown, StorageError, StorageUnavailable
from tests.test_object_storage import make_cfg
from tests.test_journal_security import backend


@pytest.mark.parametrize('mode', ['identical', 'absent', 'different', 'equivalent', 'unreadable'])
async def test_lost_conditional_response_one_publication(tmp_path, monkeypatch, mode):
    peer, storage = await backend(tmp_path)
    sdk = Boto3ObjectStorage(make_cfg(max_attempts=4, prefix=''))
    calls, accepted = [], []

    class Raw(BytesIO):
        def stream(self, amt=None, decode_content=False):
            yield self.read()

    def send(request):
        key = unquote(urlsplit(request.url).path.rsplit('/', 1)[-1])
        calls.append(key)
        if len(calls) > 1:
            return AWSResponse(request.url, 412, {},
                Raw(b'<Error><Code>PreconditionFailed</Code></Error>'))
        body = request.body.read() if hasattr(request.body, 'read') else request.body
        storage._objects[key] = body
        accepted.append(key)
        if mode == 'absent':
            del storage._objects[key]
        if mode == 'different':
            storage._objects[key] = b'different'
        if mode == 'equivalent':
            import zlib
            # Same decoded records are insufficient: require exact object bytes.
            compressor = zlib.compressobj(0, zlib.DEFLATED, -15)
            storage._objects[key] = compressor.compress(zlib.decompress(body, -15)) + compressor.flush()
            assert storage._objects[key] != body
        raise ConnectionClosedError(endpoint_url='http://synthetic.invalid')

    monkeypatch.setattr(sdk._client._endpoint.http_session, 'send', send)
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda _: None)
    original_get = storage.get

    def readback(key):
        if mode == 'unreadable':
            raise StorageUnavailable()
        return original_get(key)

    sdk.get = readback
    storage.put_if_absent = sdk.put_if_absent
    try:
        if mode != 'identical':
            with pytest.raises(OutcomeUnknown):
                await peer.write_note('lost.md', 'synthetic payload', create=True)
            assert len(peer._store.outbound_journals()) == 1
            assert peer._store.outbound_journals()[0][2] == 0
            assert peer._store.last_sent_key == ''
        else:
            await peer.write_note('lost.md', 'synthetic payload', create=True)
            assert (await peer.read_note('lost.md'))['text'] == 'synthetic payload'
            assert peer._store.outbound_journals()[0][2] == 1
            assert peer._store.last_sent_key == accepted[0]
        assert len(accepted) == 1
        assert calls == [accepted[0], accepted[0]]
        assert len([key for key in storage._objects if key in accepted]) == (0 if mode == 'absent' else 1)
    finally:
        await peer.close()
        sdk._client.close()
        sdk._write_client.close()


async def test_a_refused_first_attempt_leaves_no_pending_record(tmp_path, monkeypatch):
    """A 403 on the only attempt is not applied: no recovery record waits for a key
    that was never created. The response goes through the SDK's own parser."""
    peer, storage = await backend(tmp_path)
    sdk = Boto3ObjectStorage(make_cfg(max_attempts=4, prefix=''))

    class Raw(BytesIO):
        def stream(self, amt=None, decode_content=False):
            yield self.read()

    def send(request):
        body = b'<Error><Code>AccessDenied</Code><Message>denied</Message></Error>'
        return AWSResponse(request.url, 403, {'content-length': str(len(body))}, Raw(body))

    monkeypatch.setattr(sdk._client._endpoint.http_session, 'send', send)
    storage.put_if_absent = sdk.put_if_absent
    try:
        with pytest.raises(StorageError) as caught:
            await peer.write_note('refused.md', 'payload', create=True)
        assert type(caught.value).__name__ == 'MutationNotApplied'
        assert peer._store.outbound_journals() == []
    finally:
        await peer.close()
        sdk._client.close()
        sdk._write_client.close()


async def test_an_answer_lost_to_a_timeout_is_confirmed_by_the_next_refresh(tmp_path, monkeypatch):
    """A timed-out call is not repeated.

    A conditional PUT the store accepted and did not answer is outcome
    unknown at once; the next refresh confirms the publication from the
    store, and nothing is uploaded twice.
    """
    peer, storage = await backend(tmp_path)
    sdk = Boto3ObjectStorage(make_cfg(prefix=''))
    calls = []

    def send(request):
        assert request.method == 'PUT', request.method
        key = unquote(urlsplit(request.url).path.rsplit('/', 1)[-1])
        calls.append(key)
        body = request.body.read() if hasattr(request.body, 'read') else request.body
        storage._objects[key] = body
        raise ReadTimeoutError(endpoint_url='http://synthetic.invalid')

    monkeypatch.setattr(sdk._client._endpoint.http_session, 'send', send)
    monkeypatch.setattr('botocore.endpoint.time.sleep', lambda _: None)
    storage.put_if_absent = sdk.put_if_absent
    try:
        with pytest.raises(OutcomeUnknown):
            await peer.write_note('slow.md', 'synthetic payload', create=True)
        assert len(calls) == 1
        assert [record[2] for record in peer._store.outbound_journals()] == [0]
        await peer.refresh(force=True)
        assert [record[2] for record in peer._store.outbound_journals()] == [1]
        assert (await peer.read_note('slow.md'))['text'] == 'synthetic payload'
        assert len(calls) == 1
    finally:
        await peer.close()
        sdk._client.close()
        sdk._write_client.close()
