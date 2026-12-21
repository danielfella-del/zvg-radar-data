#!/usr/bin/env python3
"""Synthetic transport/policy/cutover regressions; no production connections."""
import base64
import contextlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'collector'))
import private_runtime as runtime
import publication_policy as policy
spec = importlib.util.spec_from_file_location('private_pipeline', ROOT / '.github/scripts/private-pipeline.py')
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)


class Store:
    def __init__(self):
        self.raw = b''
        self.generation = ''
        self.uploads = {}
        self.media = {}
        self.latest = {}
        self.calls = []
        self.active = True
        self.lose_commit = False
        self.corrupt_chunk = False
        self.withdrawn = []

    def info(self):
        return dict(exists=bool(self.raw), generation=self.generation, sha256=runtime.digest(self.raw), bytes=len(self.raw))

    def post(self, request):
        request = dict(request)
        self.calls.append(dict(request))
        action = request.pop('action')
        if action == 'health':
            return dict(ok=True, protocol=runtime.PROTOCOL, storage_ready=True,
                        active=self.active, snapshot=self.info())
        if action == 'publication_policy':
            hashes = sorted(self.withdrawn)
            return dict(withdrawn_id_hashes=hashes, policy_sha256=runtime.digest(json.dumps(hashes, separators=(',', ':')).encode()))
        if action == 'snapshot_info':
            return self.info()
        if action == 'upload_begin':
            if request['kind'] == 'snapshot' and request['expected_generation'] != self.generation:
                raise runtime.RuntimeFailure('Privater Speicher HTTP 409.')
            upload_id = f'{len(self.uploads)+1:032x}'
            self.uploads[upload_id] = dict(request, raw=b'')
            reply = dict(upload_id=upload_id, chunk_bytes=65536)
            if request['kind'] == 'snapshot':
                reply['pending_generation'] = f'{len(self.uploads) + 100:032x}'
                self.uploads[upload_id]['pending_generation'] = reply['pending_generation']
            return reply
        if action == 'upload_chunk':
            item = self.uploads[request['upload_id']]
            raw = base64.b64decode(request['data'])
            assert request['offset'] == len(item['raw'])
            assert runtime.digest(raw) == request['sha256']
            item['raw'] += raw
            return dict(received_bytes=len(item['raw']))
        if action == 'upload_commit':
            item = self.uploads[request['upload_id']]
            assert runtime.digest(item['raw']) == item['sha256'] and len(item['raw']) == item['bytes']
            if item['kind'] == 'snapshot':
                if item['expected_generation'] != self.generation:
                    raise runtime.RuntimeFailure('Privater Speicher HTTP 409.')
                self.raw, self.generation = item['raw'], item['pending_generation']
                reply = self.info()
                del reply['exists']  # Only snapshot_info returns this field.
            else:
                self.media[(item['object_id'], item['filename'], item['sha256'])] = item['raw']
                self.latest[(item['object_id'], item['filename'])] = (item['sha256'], item['raw'])
                reply = dict(sha256=item['sha256'], bytes=item['bytes'])
            if self.lose_commit:
                raise runtime.RuntimeFailure('Private Operation ohne bestätigte Antwort.')
            return reply
        if action == 'snapshot_chunk':
            if request['generation'] != self.generation:
                raise runtime.RuntimeFailure('Privater Speicher HTTP 409.')
            return self.chunk(self.raw, request['offset'], generation=self.generation)
        if action == 'media_list':
            offset, limit = int(request.get('cursor', '0')), request.get('limit', 500)
            items = [dict(object_id=oid, filename=filename, sha256=sha, bytes=len(raw))
                     for (oid, filename), (sha, raw) in sorted(self.latest.items())]
            return dict(items=items[offset:offset+limit],
                        next_cursor=str(offset+limit) if offset+limit < len(items) else None)
        if action in ('media_info', 'media_chunk'):
            raw = self.media.get((request['object_id'], request['filename'], request['sha256']))
            if raw is None:
                raise runtime.RuntimeFailure('Privater Speicher HTTP 404.', status=404)
            if action == 'media_info':
                return dict(sha256=runtime.digest(raw), bytes=len(raw))
            return self.chunk(raw, request['offset'])
        raise AssertionError('Unexpected operation')

    def chunk(self, raw, offset, **extra):
        chunk = raw[offset:offset+65536]
        return dict(offset=offset, bytes=len(chunk), data=base64.b64encode(chunk).decode(), total_bytes=len(raw),
                    sha256=('0'*64 if self.corrupt_chunk else runtime.digest(chunk)), eof=offset+len(chunk)==len(raw), **extra)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous = Path.cwd()
        os.chdir(self.temp.name)
        self.env = patch.dict(os.environ)
        self.env.start()
        os.environ.pop('ZVGPRO_PRIVATE_RUNTIME', None)
        os.environ.pop('ZVGPRO_WITHDRAWAL_HASHES_FILE', None)
        policy._read_private_hashes.cache_clear()
        self.store = Store()
        self.client = runtime.Client(post=self.store.post)

    def tearDown(self):
        os.chdir(self.previous)
        self.env.stop()
        self.temp.cleanup()
        policy._read_private_hashes.cache_clear()

    def source(self, raw, name='input.json'):
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path

    def test_snapshot_roundtrip_exact_bytes_and_chunks(self):
        raw = ('{"field":"' + 'Ä' * 90000 + '"}').encode()
        receipt = self.client.upload(self.source(raw), 'snapshot', expected_generation='')
        actual, info = self.client.snapshot()
        self.assertEqual(raw, actual)
        self.assertEqual(receipt['sha256'], info['sha256'])
        self.assertGreater(sum(c['action']=='upload_chunk' for c in self.store.calls), 2)

    def test_upload_chunks_stay_below_transport_boundary(self):
        raw = b'x' * (runtime.UPLOAD_CHUNK_BYTES * 2 + 17)
        self.client.upload(self.source(raw), 'snapshot', expected_generation='')
        chunks = [base64.b64decode(c['data']) for c in self.store.calls if c['action']=='upload_chunk']
        self.assertEqual([len(chunk) for chunk in chunks],
                         [runtime.UPLOAD_CHUNK_BYTES, runtime.UPLOAD_CHUNK_BYTES, 17])
        self.assertTrue(all(len(chunk) <= runtime.CHUNK_BYTES for chunk in chunks))

    def test_private_idempotent_request_retries_and_keeps_fixed_diagnostics(self):
        failures = [urllib.error.HTTPError('https://invalid.example/redacted', 503,
                                           'unavailable', {}, io.BytesIO())
                    for _ in range(runtime.PRIVATE_RETRY_ATTEMPTS)]

        class Opener:
            def open(opener_self, request, timeout):
                raise failures.pop(0)

        with patch.object(runtime.urllib.request, 'build_opener', return_value=Opener()), \
                patch.object(runtime.time, 'sleep') as sleep:
            client = runtime.Client(token='synthetic')
            with self.assertRaises(runtime.RuntimeFailure) as caught:
                client.post({'action':'media_info'})
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.operation, 'media_info')
        self.assertEqual([call.args[0] for call in sleep.call_args_list],
                         [1, 2, 4, 8, 16, 30, 30])

    def test_private_idempotent_request_recovers_after_five_transport_failures(self):
        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, limit):
                return b'{"ok":true}'

        class Opener:
            def __init__(opener_self):
                opener_self.calls = 0

            def open(opener_self, request, timeout):
                opener_self.calls += 1
                if opener_self.calls <= 5:
                    raise urllib.error.URLError('synthetic unavailable')
                return Reply()

        opener = Opener()
        with patch.object(runtime.urllib.request, 'build_opener', return_value=opener), \
                patch.object(runtime.time, 'sleep') as sleep:
            client = runtime.Client(token='synthetic')
            self.assertTrue(client.post({'action':'health'})['ok'])
        self.assertEqual(opener.calls, 6)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8, 16])

    def test_snapshot_info_retries_transient_storage_lock(self):
        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, limit):
                return b'{"ok":true,"exists":false}'

        class Opener:
            def __init__(opener_self):
                opener_self.calls = 0

            def open(opener_self, request, timeout):
                opener_self.calls += 1
                if opener_self.calls == 1:
                    raise urllib.error.HTTPError('https://invalid.example/redacted', 409,
                                                 'locked', {}, io.BytesIO())
                return Reply()

        opener = Opener()
        with patch.object(runtime.urllib.request, 'build_opener', return_value=opener), \
                patch.object(runtime.time, 'sleep') as sleep:
            client = runtime.Client(token='synthetic')
            self.assertTrue(client.post({'action':'snapshot_info'})['ok'])
        self.assertEqual(opener.calls, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1])

    def test_snapshot_generation_conflict_is_never_retried(self):
        failure = urllib.error.HTTPError('https://invalid.example/redacted', 409,
                                         'changed', {}, io.BytesIO())

        class Opener:
            def __init__(opener_self):
                opener_self.calls = 0

            def open(opener_self, request, timeout):
                opener_self.calls += 1
                raise failure

        opener = Opener()
        with patch.object(runtime.urllib.request, 'build_opener', return_value=opener), \
                patch.object(runtime.time, 'sleep') as sleep:
            client = runtime.Client(token='synthetic')
            with self.assertRaises(runtime.RuntimeFailure) as caught:
                client.post({'action':'snapshot_chunk', 'generation':'0' * 32,
                             'offset':0})
        self.assertEqual(opener.calls, 1)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.operation, 'snapshot_chunk')
        sleep.assert_not_called()

    def test_private_non_idempotent_request_is_never_retried(self):
        failure = urllib.error.HTTPError('https://invalid.example/redacted', 503,
                                         'unavailable', {}, io.BytesIO())

        class Opener:
            def __init__(opener_self):
                opener_self.calls = 0

            def open(opener_self, request, timeout):
                opener_self.calls += 1
                raise failure

        opener = Opener()
        with patch.object(runtime.urllib.request, 'build_opener', return_value=opener), \
                patch.object(runtime.time, 'sleep') as sleep:
            client = runtime.Client(token='synthetic')
            with self.assertRaises(runtime.RuntimeFailure) as caught:
                client.post({'action':'upload_begin'})
        self.assertEqual(opener.calls, 1)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.operation, 'upload_begin')
        sleep.assert_not_called()

    def test_commit_operations_have_extended_response_window(self):
        timeouts = []

        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, limit):
                return b'{"ok":true}'

        class Opener:
            def open(opener_self, request, timeout):
                timeouts.append(timeout)
                return Reply()

        with patch.object(runtime.urllib.request, 'build_opener', return_value=Opener()):
            client = runtime.Client(token='synthetic')
            client.post({'action': 'health'})
            client.post({'action': 'upload_commit'})
            client.post({'action': 'activate'})
        self.assertEqual(timeouts, [runtime.PRIVATE_REQUEST_TIMEOUT,
                                    runtime.PRIVATE_COMMIT_TIMEOUT,
                                    runtime.PRIVATE_COMMIT_TIMEOUT])

    def test_snapshot_compare_and_swap_does_not_overwrite(self):
        self.client.upload(self.source(b'old'), 'snapshot', expected_generation='')
        with self.assertRaises(runtime.RuntimeFailure):
            self.client.upload(self.source(b'new'), 'snapshot', expected_generation='')
        self.assertEqual(self.store.raw, b'old')

    def test_lost_commit_uses_readonly_receipt(self):
        self.store.lose_commit = True
        receipt = self.client.upload(self.source(b'synthetic'), 'snapshot', expected_generation='')
        self.assertEqual(receipt['sha256'], runtime.digest(b'synthetic'))
        self.assertEqual(sum(c['action']=='upload_begin' for c in self.store.calls), 1)
        self.assertEqual(self.store.calls[-1]['action'], 'snapshot_info')

    @patch.object(runtime.time, 'sleep')
    def test_update_waits_for_exact_snapshot_after_gateway_error(self, sleep):
        self.store.raw = json.dumps(self.payload()).encode()
        self.store.generation = 'a' * 32
        previous = self.store.info()
        output = Path('github-output').resolve()
        os.environ['GITHUB_OUTPUT'] = str(output)
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        probes = []

        def post(request):
            result = self.store.post(request)
            if request['action'] == 'upload_commit':
                raise runtime.RuntimeFailure('Gateway', status=502, operation='upload_commit')
            if request['action'] == 'snapshot_info' and self.store.uploads:
                self.assertFalse(output.exists())
                probes.append(request)
                if len(probes) == 1:
                    return previous
            return result

        with patch.object(pipeline, 'Client', return_value=runtime.Client(post=post)), \
                patch.object(pipeline, 'run_update'), contextlib.redirect_stdout(io.StringIO()):
            pipeline.main(['update'])
        self.assertEqual(len(probes), 2)
        sleep.assert_called_once_with(3)
        self.assertEqual([c['action'] for c in self.store.calls].count('upload_commit'), 1)
        self.assertEqual(output.read_text(), 'generation=' + self.store.generation +
                         '\nsha256=' + runtime.digest(self.store.raw) + '\n')

    def test_producers_gate_outputs_on_reserved_generation(self):
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        for action in ('update', 'enrich'):
            for case in ('late', 'absent', 'other', 'wrong_hash', 'conflict', 'exhausted',
                         'legacy', 'legacy_direct', 'direct_mismatch', 'invalid'):
                with self.subTest(action=action, case=case):
                    store = Store()
                    store.raw, store.generation = json.dumps(self.payload()).encode(), 'a' * 32
                    old = store.info()
                    output = Path(action + '-' + case).resolve()
                    os.environ['GITHUB_OUTPUT'] = str(output)
                    commits, probes = [], []

                    def post(request):
                        if request['action'] == 'upload_begin':
                            begin = store.post(request)
                            if case.startswith('legacy'):
                                del begin['pending_generation']
                            if case == 'invalid':
                                begin['pending_generation'] = old['generation']
                            return begin
                        if request['action'] == 'upload_commit':
                            commits.append(request)
                            if case == 'conflict':
                                raise runtime.RuntimeFailure('Conflict', status=409, operation='upload_commit')
                            if case != 'absent':
                                result = store.post(request)
                                if case == 'legacy_direct':
                                    return result
                                if case == 'direct_mismatch':
                                    return dict(result, generation='b' * 32)
                            raise runtime.RuntimeFailure('Gateway', status=502, operation='upload_commit')
                        if request['action'] == 'snapshot_info' and commits:
                            self.assertFalse(output.exists())
                            probes.append(request)
                            if case == 'exhausted' or (case == 'late' and len(probes) < 8):
                                raise runtime.RuntimeFailure('Locked', status=409, operation='snapshot_info')
                            if case == 'other':
                                return dict(store.info(), generation='b' * 32)
                            if case == 'wrong_hash':
                                return dict(store.info(), sha256='0' * 64)
                        return store.post(request)

                    with patch.object(pipeline, 'Client', return_value=runtime.Client(post=post)), \
                            patch.object(pipeline, 'run_' + action), patch.object(runtime.time, 'sleep') as sleep, \
                            contextlib.redirect_stdout(io.StringIO()):
                        if case in ('late', 'legacy_direct'):
                            pipeline.main([action])
                            self.assertEqual(output.read_text(), 'generation=' + store.generation +
                                             '\nsha256=' + runtime.digest(store.raw) + '\n')
                        else:
                            with self.assertRaises(runtime.RuntimeFailure) as caught:
                                pipeline.main([action])
                            self.assertFalse(output.exists())
                            if case == 'exhausted':
                                self.assertEqual(caught.exception.status, 502)
                                self.assertEqual(caught.exception.probe_status, 409)
                    self.assertEqual(len(commits), 0 if case == 'invalid' else 1)
                    self.assertEqual(len(store.uploads), 1)
                    if case in ('late', 'absent', 'exhausted'):
                        self.assertEqual(len(probes), 8)
                        self.assertEqual([c.args[0] for c in sleep.call_args_list], [3, 9, 18, 30, 30, 30, 30])
                    elif case in ('conflict', 'legacy_direct', 'direct_mismatch', 'invalid'):
                        self.assertFalse(probes)
                    else:
                        self.assertEqual(len(probes), 1)
                    if case in ('absent', 'conflict', 'invalid'):
                        self.assertEqual(store.info(), old)

    @patch.object(runtime.time, 'sleep')
    def test_media_commit_waits_for_visibility_without_replay(self, sleep):
        actions = []

        def post(request):
            actions.append(request['action'])
            result = self.store.post(request)
            if request['action'] == 'upload_commit':
                raise runtime.RuntimeFailure('Gateway', status=502, operation='upload_commit')
            if request['action'] == 'media_info' and actions.count('media_info') == 1:
                raise runtime.RuntimeFailure('Missing', status=404)
            return result

        receipt = runtime.Client(post=post).upload(self.source(b'abc'), 'media',
                                                   key='media/test-1/report.pdf')
        self.assertEqual(receipt['sha256'], runtime.digest(b'abc'))
        self.assertEqual(actions, ['upload_begin', 'upload_chunk', 'upload_commit',
                                   'media_info', 'media_info'])
        sleep.assert_called_once_with(1)

    @patch.object(runtime.time, 'sleep')
    def test_snapshot_rejects_conflict_or_invalid_receipt(self, sleep):
        for status, change in [(409, {}), (502, {'exists': False}), (502, {'bytes': True}),
                               (502, {'generation': 'bad'}), (502, {'sha256': '0' * 64})]:
            with self.subTest(status=status, change=change):
                store = Store()

                def post(request):
                    result = store.post(request)
                    if request['action'] == 'upload_commit':
                        raise runtime.RuntimeFailure('Failure', status=status, operation='upload_commit')
                    if request['action'] == 'snapshot_info':
                        result.update(change)
                    return result

                with self.assertRaises(runtime.RuntimeFailure) as caught:
                    runtime.Client(post=post).upload(self.source(b'x'), 'snapshot', expected_generation='')
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.operation, 'upload_commit')
                actions = [c['action'] for c in store.calls]
                self.assertEqual(actions.count('upload_commit'), 1)
                if status == 409:
                    self.assertNotIn('snapshot_info', actions)

    @patch.object(runtime.time, 'sleep')
    def test_enrich_unchanged_generation_is_not_a_publication(self, sleep):
        self.store.raw = json.dumps(self.payload()).encode()
        self.store.generation = 'a' * 32
        previous = self.store.info()
        output = Path('github-output').resolve()
        os.environ['GITHUB_OUTPUT'] = str(output)
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        stdout, stderr = io.StringIO(), io.StringIO()
        commits = []

        def post(request):
            if request['action'] == 'upload_commit':
                commits.append(request)
                raise runtime.RuntimeFailure('sensitive', operation='upload_commit')
            return self.store.post(request)

        with patch.object(pipeline, 'Client', return_value=runtime.Client(post=post)), \
                patch.object(pipeline, 'run_enrich'), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(runtime.RuntimeFailure) as caught:
                pipeline.main(['enrich'])
            pipeline.report_failure(caught.exception)
        self.assertEqual(self.store.info(), previous)
        self.assertFalse(output.exists())
        self.assertEqual(len(commits), 1)
        self.assertEqual(sleep.call_count, runtime.PRIVATE_RETRY_ATTEMPTS - 1)
        report = json.loads(stderr.getvalue().splitlines()[-1])
        self.assertEqual(report['operation'], 'upload_commit')
        self.assertEqual(report['stage'], 'snapshot_publish')
        self.assertEqual(report['readback'], 'unchanged')
        self.assertIsNone(report['http_status'])
        candidate = next(iter(self.store.uploads.values()))
        self.assertEqual([json.loads(line) for line in stdout.getvalue().splitlines()], [
            {'private_snapshot': 'input', 'generation': previous['generation'], 'sha256': previous['sha256']},
            {'private_snapshot': 'unconfirmed', 'candidate_sha256': candidate['sha256']}])
        self.assertNotIn('sensitive', stdout.getvalue() + stderr.getvalue())

    def test_missing_media_receipt_preserves_commit_failure(self):
        def post(request):
            if request['action'] == 'upload_commit':
                raise runtime.RuntimeFailure('Synthetic commit rejection.', status=400,
                                             operation='upload_commit')
            return self.store.post(request)

        client = runtime.Client(post=post)
        raw = b'%PDF-synthetic'
        with self.assertRaises(runtime.RuntimeFailure) as caught:
            client.upload(self.source(raw), 'media', key='media/test-1/report.pdf')
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.operation, 'upload_commit')
        self.assertEqual(self.store.calls[-1]['action'], 'media_info')

    @patch.object(runtime.time, 'sleep')
    def test_unavailable_snapshot_probe_preserves_commit_failure(self, sleep):
        def post(request):
            if request['action'] == 'upload_commit':
                raise runtime.RuntimeFailure('Synthetic commit timeout.',
                                             operation='upload_commit')
            if request['action'] == 'snapshot_info':
                raise runtime.RuntimeFailure('Synthetic storage lock.', status=409,
                                             operation='snapshot_info')
            return self.store.post(request)

        client = runtime.Client(post=post)
        with self.assertRaises(runtime.RuntimeFailure) as caught:
            client.upload(self.source(b'synthetic'), 'snapshot', expected_generation='')
        self.assertIsNone(caught.exception.status)
        self.assertEqual(sleep.call_count, runtime.PRIVATE_RETRY_ATTEMPTS - 1)
        self.assertEqual(caught.exception.operation, 'upload_commit')

    def test_health_reports_verified_snapshot_identity(self):
        self.client.upload(self.source(b'synthetic'), 'snapshot', expected_generation='')
        output = io.StringIO()
        with patch.object(pipeline, 'Client', return_value=self.client), \
                contextlib.redirect_stdout(output):
            pipeline.main(['health'])
        report = json.loads(output.getvalue())
        self.assertTrue(report['active'])
        self.assertTrue(report['snapshot_exists'])
        self.assertEqual(report['generation'], self.store.generation)
        self.assertEqual(report['sha256'], runtime.digest(b'synthetic'))
        self.assertEqual(report['bytes'], len(b'synthetic'))

    def test_media_roundtrip_pinned_hash(self):
        raw = b'%PDF-synthetic\n' + b'x' * 140000
        receipt = self.client.upload(self.source(raw), 'media', key='media/test-1/report.pdf')
        self.client.media('media/test-1/report.pdf', receipt['sha256'], 'download.pdf')
        self.assertEqual(Path('download.pdf').read_bytes(), raw)

    def test_corrupt_chunk_never_leaves_output(self):
        raw = b'%PDF-synthetic'
        self.client.upload(self.source(raw), 'media', key='media/test-1/report.pdf')
        self.store.corrupt_chunk = True
        with self.assertRaises(runtime.RuntimeFailure):
            self.client.media('media/test-1/report.pdf', runtime.digest(raw), 'output.pdf')
        self.assertFalse(Path('output.pdf').exists())
        self.assertFalse(Path('output.pdf.part').exists())

    def test_missing_asset_does_not_fallback(self):
        with self.assertRaises(runtime.RuntimeFailure):
            self.client.media('media/test-1/report.pdf', '1'*64, 'output.pdf')
        self.assertEqual([c['action'] for c in self.store.calls], ['media_info'])

    def test_bootstrap_retry_skips_only_verified_media(self):
        raw = b'%PDF-synthetic'
        path = self.source(raw)
        self.client.ensure_media(path, key='media/test-1/report.pdf')
        self.store.calls.clear()
        receipt = self.client.ensure_media(path, key='media/test-1/report.pdf')
        self.assertEqual(receipt['sha256'], runtime.digest(raw))
        self.assertEqual([c['action'] for c in self.store.calls], ['media_info'])

    def test_media_inventory_is_paginated_and_validated(self):
        for index in range(runtime.MEDIA_LIST_LIMIT + 1):
            raw = ('synthetic-' + str(index)).encode()
            self.store.latest[(f'test-{index}', 'report.pdf')] = (runtime.digest(raw), raw)
        inventory = self.client.media_inventory()
        self.assertEqual(len(inventory), runtime.MEDIA_LIST_LIMIT + 1)
        self.assertEqual([c['cursor'] for c in self.store.calls if c['action'] == 'media_list'],
                         ['0', str(runtime.MEDIA_LIST_LIMIT)])
        self.assertFalse(any(c['action'] == 'media_info' for c in self.store.calls))

    def test_media_inventory_rejects_duplicate_or_stalled_pages(self):
        item = dict(object_id='test-1', filename='report.pdf', sha256='a' * 64, bytes=10)
        replies = iter((dict(items=[item], next_cursor='1'),
                        dict(items=[item], next_cursor=None)))
        with self.assertRaises(runtime.RuntimeFailure):
            runtime.Client(post=lambda request: next(replies)).media_inventory()
        with self.assertRaises(runtime.RuntimeFailure):
            runtime.Client(post=lambda request: dict(items=[], next_cursor=request['cursor'])).media_inventory()

    def test_media_inventory_reduces_page_after_exhausted_transport(self):
        item = dict(object_id='test-1', filename='report.pdf', sha256='a' * 64, bytes=10)
        calls = []

        def post(request):
            calls.append(dict(request))
            if request['limit'] == runtime.MEDIA_LIST_LIMIT:
                raise runtime.RuntimeFailure('Synthetic transport exhaustion.',
                                             operation='media_list')
            return dict(items=[item], next_cursor=None)

        inventory = runtime.Client(post=post).media_inventory()
        self.assertEqual(inventory, {'media/test-1/report.pdf':
                                     {'sha256': 'a' * 64, 'bytes': 10}})
        self.assertEqual([call['limit'] for call in calls],
                         [runtime.MEDIA_LIST_LIMIT, runtime.MEDIA_LIST_MIN_LIMIT])

    def test_media_inventory_does_not_mask_permanent_http_error(self):
        calls = []

        def post(request):
            calls.append(dict(request))
            raise runtime.RuntimeFailure('Synthetic permanent failure.', status=400,
                                         operation='media_list')

        with self.assertRaises(runtime.RuntimeFailure):
            runtime.Client(post=post).media_inventory()
        self.assertEqual(len(calls), 1)

    def test_bootstrap_prefetch_is_bounded_reports_progress_and_cleans_files(self):
        paths = [f'media/test-{i}/report.pdf' for i in range(6)]
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        main_thread = threading.get_ident()
        started = 0
        client = self.client

        class Source:
            def download(source_self, path, target):
                nonlocal started
                with lock:
                    started += 1
                    position = started
                if position <= 2:
                    barrier.wait(timeout=2)
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                Path(target).write_bytes(('%PDF-synthetic-' + path).encode())

        class SerialClient:
            def media_inventory(client_self):
                return {}

            def ensure_media(client_self, path, key, known=None):
                self.assertEqual(threading.get_ident(), main_thread)
                return client.ensure_media(path, key=key, known=known)

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            mapping, trusted, count, byte_count = pipeline.bootstrap_media(
                Source(), SerialClient(), paths, workers=2, progress_every=2)
        self.assertEqual(count, len(paths))
        self.assertGreater(byte_count, 0)
        self.assertEqual(set(mapping), set(paths))
        self.assertEqual(set(trusted), set(paths))
        self.assertTrue(all(not Path(path).exists() for path in paths))
        progress = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([item['media_verified'] for item in progress], [2, 4, 6])
        self.assertTrue(all(item['media_total'] == 6 for item in progress))
        self.assertNotIn('test-', output.getvalue())

    def test_bootstrap_prefetch_cleans_downloads_after_store_failure(self):
        paths = [f'media/test-{i}/report.pdf' for i in range(2)]

        class Source:
            def download(source_self, path, target):
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                Path(target).write_bytes(b'%PDF-synthetic')

        class FailingClient:
            def media_inventory(client_self):
                return {}

            def ensure_media(client_self, path, key, known=None):
                raise runtime.RuntimeFailure('Synthetic store failure.')

        with self.assertRaises(runtime.RuntimeFailure):
            pipeline.bootstrap_media(Source(), FailingClient(), paths, workers=2)
        self.assertTrue(all(not Path(path).exists() for path in paths))

    def test_bootstrap_inventory_skips_per_item_checks_for_exact_media(self):
        paths = [f'media/test-{index}/report.pdf' for index in range(3)]
        raw = {path: ('%PDF-synthetic-' + path).encode() for path in paths}
        for path, body in raw.items():
            oid, filename = runtime.media_key(path)
            self.store.latest[(oid, filename)] = (runtime.digest(body), body)

        class Source:
            def download(source_self, path, target):
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                Path(target).write_bytes(raw[path])

        with contextlib.redirect_stdout(io.StringIO()):
            mapping, trusted, count, byte_count = pipeline.bootstrap_media(
                Source(), self.client, paths, workers=1)
        self.assertEqual(count, len(paths))
        self.assertEqual(byte_count, sum(map(len, raw.values())))
        self.assertEqual(set(mapping), set(paths))
        self.assertEqual([c['action'] for c in self.store.calls], ['media_list'])

    def test_bootstrap_source_retries_transient_get_and_revalidates_blob(self):
        path, target = 'media/test-1/report.pdf', Path('download.pdf')
        raw = b'%PDF-synthetic-retry'
        blob = pipeline.hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        source = pipeline.BootstrapSource.__new__(pipeline.BootstrapSource)
        source.sha = 'a' * 40
        source.entries = {path: {'size': len(raw), 'sha': blob}}
        failure = urllib.error.HTTPError('https://example.invalid/redacted', 503, 'unavailable', {}, io.BytesIO())

        class Opener:
            def __init__(opener_self, result):
                opener_self.result = result

            def open(opener_self, request, timeout):
                if isinstance(opener_self.result, BaseException):
                    raise opener_self.result
                return opener_self.result

        with patch.object(pipeline.urllib.request, 'build_opener', side_effect=(Opener(failure), Opener(io.BytesIO(raw)))), \
                patch.object(pipeline.time, 'sleep') as sleep:
            source.download(path, target)
        self.assertEqual(target.read_bytes(), raw)
        sleep.assert_called_once_with(1)

    def test_bootstrap_source_does_not_retry_permanent_http_error(self):
        path, target = 'media/test-1/report.pdf', Path('download.pdf')
        source = pipeline.BootstrapSource.__new__(pipeline.BootstrapSource)
        source.sha = 'a' * 40
        source.entries = {path: {'size': 1, 'sha': '0' * 40}}
        failure = urllib.error.HTTPError('https://example.invalid/redacted', 404, 'missing', {}, io.BytesIO())

        class Opener:
            def open(opener_self, request, timeout):
                raise failure

        with patch.object(pipeline.urllib.request, 'build_opener', return_value=Opener()) as opener, \
                patch.object(pipeline.time, 'sleep') as sleep, self.assertRaises(urllib.error.HTTPError):
            source.download(path, target)
        self.assertEqual(opener.call_count, 1)
        sleep.assert_not_called()
        self.assertFalse(target.exists())

    def test_media_store_failure_is_not_treated_as_absence(self):
        with patch.object(self.client, 'post', side_effect=runtime.RuntimeFailure('Privater Speicher HTTP 503.', status=503)):
            with self.assertRaises(runtime.RuntimeFailure):
                self.client.ensure_media(self.source(b'%PDF-synthetic'), key='media/test-1/report.pdf')

    def test_inactive_store_blocks_regular_processing(self):
        self.store.active = False
        with self.assertRaises(runtime.RuntimeFailure):
            self.client.health()
        self.assertFalse(self.client.health(require_active=False)['active'])

    def test_path_traversal_and_withdrawal_rejected_before_transport(self):
        with patch.object(policy, 'WITHDRAWN_ID_HASHES', frozenset({runtime.digest(b'zz-900000001')})):
            for path in ('media/../file.pdf', 'media/test-1/../file.pdf', '/media/test-1/a.pdf', 'media/zz-900000001/a.pdf'):
                with self.assertRaises(runtime.RuntimeFailure):
                    runtime.media_key(path)
        self.assertEqual(self.store.calls, [])

    def test_dynamic_withdrawals_apply_to_nested_data(self):
        self.store.withdrawn = [runtime.digest(b'test-99')]
        pipeline.refresh_policy(self.client)
        os.environ['ZVGPRO_PRIVATE_RUNTIME'] = '1'
        payload = {'results':[{'id':'test-99'}, {'id':'test-2'}], 'history':['media/test-99/a.pdf']}
        self.assertEqual(policy.sanitize_payload(payload), {'results':[{'id':'test-2'}], 'history':[]})
        with self.assertRaises(runtime.RuntimeFailure):
            runtime.media_key('media/test-99/a.pdf')

    def test_missing_dynamic_policy_fails_closed(self):
        os.environ['ZVGPRO_PRIVATE_RUNTIME'] = '1'
        with self.assertRaises(ValueError):
            policy.withdrawn_id('test-1')

    def payload(self, attachment=None):
        rows = [{'id':f'test-{i}', 'attachments':[]} for i in range(500)]
        if attachment:
            rows[0]['attachments']=[attachment]
        return {'meta': {'count':500}, 'results':rows}

    def test_new_hash_pinned_asset_is_uploaded_before_snapshot(self):
        path = 'media/test-0/report.pdf'
        raw = b'%PDF-synthetic'
        self.source(raw, path)
        payload = self.payload({'cached_path':path, 'cached_url':runtime.media_url(path, runtime.digest(raw))})
        self.source(json.dumps(payload).encode(), str(pipeline.DATA))
        with contextlib.redirect_stdout(io.StringIO()):
            pipeline.publish(self.client, '', trusted_refs={})
        begins = [c for c in self.store.calls if c['action']=='upload_begin']
        self.assertEqual([c['kind'] for c in begins], ['media','snapshot'])

    def test_missing_legacy_asset_prevents_snapshot(self):
        path = 'media/test-0/report.pdf'
        url = 'https://raw.githubusercontent.com/danielfella-del/zvg-radar-data/main/' + path
        self.source(json.dumps(self.payload({'cached_path':path,'cached_url':url})).encode(), str(pipeline.DATA))
        with self.assertRaises(runtime.RuntimeFailure):
            pipeline.publish(self.client, '')
        self.assertFalse(self.store.raw)

    def test_unchanged_pinned_asset_does_not_need_hydration(self):
        path, sha = 'media/test-0/report.pdf', 'a'*64
        self.source(json.dumps(self.payload({'cached_path':path,'cached_url':runtime.media_url(path,sha)})).encode(), str(pipeline.DATA))
        with contextlib.redirect_stdout(io.StringIO()):
            pipeline.publish(self.client, '', trusted_refs={path:{sha}})
        self.assertEqual([c['kind'] for c in self.store.calls if c['action']=='upload_begin'], ['snapshot'])

    def test_bootstrap_rejects_unpinned_source_without_network(self):
        with patch('urllib.request.build_opener') as opener:
            with self.assertRaises(runtime.RuntimeFailure):
                pipeline.BootstrapSource('main')
            opener.assert_not_called()

    def test_auth_headers_are_not_redirected(self):
        self.assertIsNone(runtime.NoRedirect().redirect_request(None,None,302,'redirect',{},'https://example.invalid/'))

    def test_changed_report_updates_private_hash_before_analysis(self):
        import extract_report_photos as photos
        pipeline.refresh_policy(self.client)
        os.environ['ZVGPRO_PRIVATE_RUNTIME'] = '1'
        path = 'media/test-0/report.pdf'
        old, new = b'%PDF-synthetic-old', b'%PDF-synthetic-new'
        self.source(old, path)
        source = self.source(new, 'source.pdf')
        attachment = {'type':'gutachten', 'file_id':'1', 'url':'https://example.invalid/report.pdf',
                      'size_kb':1, 'cached_path':path, 'cached_url':runtime.media_url(path,runtime.digest(old))}
        photos.mark_report(attachment, 'photos', datetime.now(timezone.utc))
        attachment['size_kb'] = 2
        self.source(json.dumps({'results':[{'id':'test-0','attachments':[attachment]}]}).encode(), str(pipeline.DATA))
        with patch.object(sys,'argv',['extract']), patch.object(photos,'prepare_context',return_value='context'), \
                patch.object(photos,'download_pdf',return_value=(source,len(new))), patch.object(photos,'save_photos',return_value=[]), \
                patch.object(runtime.Client,'_make_post',side_effect=AssertionError('unexpected network')), \
                contextlib.redirect_stdout(io.StringIO()):
            photos.main()
            updated = json.loads(pipeline.DATA.read_text())['results'][0]['attachments'][0]
            self.assertEqual(updated['cached_url'], runtime.media_url(path,runtime.digest(new)))
            self.assertEqual(runtime.hydrate_attachment(updated).read_bytes(),new)


    def test_successful_producer_outputs_confirmed_private_identity(self):
        self.store.raw = json.dumps(self.payload()).encode()
        self.store.generation = 'a'*32
        output = Path('github-output').resolve()
        os.environ['GITHUB_OUTPUT'] = str(output)
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        with patch.object(pipeline, 'Client', return_value=self.client), \
                patch.object(pipeline, 'run_update'), contextlib.redirect_stdout(io.StringIO()):
            pipeline.main(['update'])
        self.assertEqual(output.read_text(), 'generation=' + self.store.generation + '\nsha256=' + runtime.digest(self.store.raw) + '\n')
        self.assertNotEqual(self.store.generation, 'a'*32)

    def test_failed_publish_has_no_success_output(self):
        self.store.raw = json.dumps(self.payload()).encode()
        self.store.generation = 'a'*32
        output = Path('github-output').resolve()
        os.environ['GITHUB_OUTPUT'] = str(output)
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        with patch.object(pipeline, 'Client', return_value=self.client), \
                patch.object(pipeline, 'run_update'), \
                patch.object(pipeline, 'publish', side_effect=runtime.RuntimeFailure('Publication failed.')):
            with self.assertRaises(runtime.RuntimeFailure):
                pipeline.main(['update'])
        self.assertFalse(output.exists())

    def test_delayed_old_producer_syncs_current_export_not_old_snapshot(self):
        old = json.dumps(self.payload()).encode()
        current = json.dumps(dict(self.payload(), meta={'count':500, 'version':'current'})).encode()
        later = json.dumps(dict(self.payload(), meta={'count':500, 'version':'later'})).encode()
        self.store.raw, self.store.generation = current, 'b'*32
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        os.environ['PRIVATE_RUNTIME_PUBLISHED_GENERATION'] = 'a'*32
        os.environ['PRIVATE_RUNTIME_PUBLISHED_SHA256'] = runtime.digest(old)
        output = io.StringIO()
        def simulate_sync(raw):
            # A concurrent external publication cannot change already exported bytes.
            self.store.raw, self.store.generation = later, 'c'*32
            self.assertEqual(raw, current)
            return {'ok':True}
        with patch.object(pipeline, 'Client', return_value=self.client), \
                patch.object(pipeline, 'sync', side_effect=simulate_sync) as sync, contextlib.redirect_stdout(output):
            pipeline.main(['sync'])
        sync.assert_called_once_with(current)
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt['producer_snapshot'], 'superseded')
        self.assertEqual(receipt['generation'], 'b'*32)
        self.assertEqual(receipt['sha256'], runtime.digest(current))

    def test_same_generation_with_wrong_hash_never_syncs(self):
        raw = json.dumps(self.payload()).encode()
        info = {'generation':'a'*32, 'sha256':runtime.digest(raw)}
        with patch.object(pipeline, 'sync') as sync:
            with self.assertRaises(runtime.RuntimeFailure):
                pipeline.sync_snapshot(raw, info, ('a'*32, '0'*64))
            sync.assert_not_called()

    def test_corrupt_export_never_syncs(self):
        with patch.object(pipeline, 'sync') as sync:
            with self.assertRaises(runtime.RuntimeFailure):
                pipeline.sync_snapshot(b'wrong', {'generation':'a'*32,'sha256':runtime.digest(b'expected')})
            sync.assert_not_called()

    def test_partial_or_malformed_caller_identity_rejected_before_network(self):
        for generation, sha in [('a'*32,''), ('','b'*64), ('bad','b'*64), ('a'*32,'bad')]:
            os.environ['PRIVATE_RUNTIME_PUBLISHED_GENERATION'] = generation
            os.environ['PRIVATE_RUNTIME_PUBLISHED_SHA256'] = sha
            with patch.object(pipeline, 'Client') as client:
                with self.assertRaises(runtime.RuntimeFailure):
                    pipeline.main(['sync'])
                client.assert_not_called()

    def test_scheduled_sync_without_producer_uses_one_verified_export(self):
        self.store.raw = json.dumps(self.payload()).encode()
        self.store.generation = 'a'*32
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        os.environ.pop('PRIVATE_RUNTIME_PUBLISHED_GENERATION', None)
        os.environ.pop('PRIVATE_RUNTIME_PUBLISHED_SHA256', None)
        with patch.object(pipeline, 'Client', return_value=self.client), \
                patch.object(pipeline, 'sync') as sync, contextlib.redirect_stdout(io.StringIO()):
            pipeline.main(['sync'])
        sync.assert_called_once_with(self.store.raw)
        self.assertEqual(sum(c['action']=='snapshot_info' for c in self.store.calls),1)

    def test_bootstrap_failure_diagnostics_redact_remote_secrets_and_paths(self):
        secret = 'SYNTHETIC_SECRET_MUST_NOT_BE_LOGGED'
        cases = [
            (urllib.error.HTTPError('https://invalid.example/' + secret, 502, secret, {}, None), 'HTTPError', 502),
            (http.client.IncompleteRead(secret.encode(), 2000), 'IncompleteRead', None),
            (json.JSONDecodeError(secret, secret, 0), 'JSONDecodeError', None),
            (PermissionError(13, secret, '/private/' + secret), 'PermissionError', None),
            (runtime.RuntimeFailure(secret, status=503), 'RuntimeFailure', 503),
        ]
        self.store.active = False
        os.environ['PRIVATE_RUNTIME_ROOT'] = str(Path('runtime').resolve())
        os.environ['PRIVATE_RUNTIME_SOURCE_SHA'] = 'a' * 40
        for error, kind, status in cases:
            with self.subTest(kind=kind):
                output, errors = io.StringIO(), io.StringIO()
                self.store.calls.clear()
                with patch.object(pipeline, 'Client', return_value=self.client), \
                        patch.object(pipeline.BootstrapSource, 'api', side_effect=error), \
                        patch.object(pipeline, 'publish') as publish, patch.object(pipeline, 'sync') as sync, \
                        contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                    try:
                        pipeline.main(['bootstrap'])
                    except BaseException as caught:
                        pipeline.report_failure(caught)
                    else:
                        self.fail('Synthetic source failure must abort bootstrap')
                publish.assert_not_called()
                sync.assert_not_called()
                self.assertEqual([call['action'] for call in self.store.calls], ['health', 'publication_policy'])
                gates = [json.loads(line) for line in output.getvalue().splitlines()]
                self.assertEqual(gates, [{'private_runtime_gate': name, 'status': 'verified'}
                                         for name in ('health', 'publication_policy')])
                report = json.loads(errors.getvalue().splitlines()[1])
                self.assertEqual(report['stage'], 'source_head')
                self.assertEqual(report['exception'], kind)
                self.assertEqual(report['http_status'], status)
                self.assertIsNone(report['operation'])
                self.assertEqual(report['source'], '.github/scripts/private-pipeline.py')
                self.assertIsInstance(report['line'], int)
                combined = output.getvalue() + errors.getvalue()
                for forbidden in (secret, self.temp.name, 'invalid.example', '/private/'):
                    self.assertNotIn(forbidden, combined)

    def test_diagnostics_reject_untrusted_exception_names_stage_and_source(self):
        secret = 'SYNTHETIC_SECRET_MUST_NOT_BE_LOGGED'
        unusual = type(secret, (Exception,), {})
        namespace = {'unusual': unusual}
        exec(compile('def fail():\n raise unusual("' + secret + '")', '/private/' + secret, 'exec'), namespace)
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(pipeline, '_bootstrap_diagnostics', True), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            pipeline.diagnostic_stage(secret, verified=True)
            try:
                namespace['fail']()
            except BaseException as caught:
                pipeline.report_failure(caught)
        report = json.loads(errors.getvalue().splitlines()[1])
        self.assertEqual(report, {'private_runtime_failure': True, 'stage': 'unknown', 'operation': None,
                                 'exception': 'OtherException', 'source': 'unknown', 'line': None, 'http_status': None})
        self.assertNotIn(secret, output.getvalue() + errors.getvalue())
        self.assertNotIn('/private/', output.getvalue() + errors.getvalue())

    def test_diagnostics_allow_only_fixed_private_operation(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            pipeline.report_failure(runtime.RuntimeFailure('redacted', status=400,
                                                            operation='upload_chunk'))
        report = json.loads(errors.getvalue().splitlines()[1])
        self.assertEqual(report['operation'], 'upload_chunk')
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            pipeline.report_failure(runtime.RuntimeFailure('redacted', status=400,
                                                            operation='secret-operation'))
        report = json.loads(errors.getvalue().splitlines()[1])
        self.assertIsNone(report['operation'])


if __name__ == '__main__':
    unittest.main()
