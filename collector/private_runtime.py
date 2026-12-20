"""Authenticated private runtime transport; never persists data in the code tree."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import partial
from pathlib import Path

PROTOCOL = 'private-runtime-v1'
ENDPOINT = 'https://zvgpro.de/api/runtime-storage.php'
MEDIA_ENDPOINT = 'https://zvgpro.de/api/media.php'
CHUNK_BYTES = 65536
UPLOAD_CHUNK_BYTES = 49152
PRIVATE_RETRY_ATTEMPTS = 8
PRIVATE_RETRY_MAX_DELAY = 30
PRIVATE_REQUEST_TIMEOUT = 90
PRIVATE_COMMIT_TIMEOUT = 300
PRIVATE_LOCK_RETRY_ACTIONS = frozenset((
    'health', 'publication_policy', 'snapshot_info',
    'media_info', 'media_list', 'media_chunk',
))
MEDIA_LIST_LIMIT = 100
MEDIA_LIST_MIN_LIMIT = 25
MEDIA_LIST_MAX_PAGES = 1000
MAX_SNAPSHOT = 256 * 1024 * 1024
MAX_MEDIA = 180 * 1024 * 1024
HASH = re.compile(r'[0-9a-f]{64}')
PART = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,159}')


class RuntimeFailure(RuntimeError):
    """Messages must contain only fixed labels and safe numeric status codes."""

    def __init__(self, message, status=None, operation=None, *, reason=None, attempts=None):
        super().__init__(message)
        self.status = status
        self.operation = operation
        self.readback = None
        self.reason = reason
        self.attempts = attempts


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def file_digest(path):
    sha = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            sha.update(chunk)
    return sha.hexdigest()


def media_key(path):
    parts = str(path).replace('\\', '/').split('/')
    if len(parts) != 3 or parts[0] != 'media' or any(not PART.fullmatch(p) or '..' in p for p in parts[1:]):
        raise RuntimeFailure('Ungültiger privater Medienpfad.')
    from publication_policy import withdrawn_id
    if withdrawn_id(parts[1]):
        raise RuntimeFailure('Zurückgezogenes Medium gesperrt.')
    return parts[1], parts[2]


def media_url(path, sha256=None):
    oid, filename = media_key(path)
    query = {'object_id': oid, 'asset': filename}
    if sha256 is not None:
        if not HASH.fullmatch(sha256):
            raise RuntimeFailure('Ungültiger Medienhash.')
        query['sha256'] = sha256
    return MEDIA_ENDPOINT + '?' + urllib.parse.urlencode(query)


def media_reference(value):
    """Return canonical local path/hash for this repository or private gateway."""
    if not isinstance(value, str):
        return None
    url = urllib.parse.urlsplit(value)
    if url.scheme == 'https' and url.netloc == 'raw.githubusercontent.com':
        parts = url.path.split('/')
        if len(parts) == 7 and parts[1:3] == ['danielfella-del', 'zvg-radar-data'] and parts[4] == 'media':
            path = '/'.join(parts[4:])
            media_key(path)
            return path, None
    if url.scheme == 'https' and url.netloc == 'zvgpro.de' and url.path == '/api/media.php':
        query = urllib.parse.parse_qs(url.query, strict_parsing=True)
        if set(query) != {'object_id', 'asset', 'sha256'} or any(len(v) != 1 for v in query.values()):
            raise RuntimeFailure('Privater Medienverweis ist nicht hashgebunden.')
        path = 'media/' + query['object_id'][0] + '/' + query['asset'][0]
        media_key(path)
        sha = query['sha256'][0]
        if not HASH.fullmatch(sha):
            raise RuntimeFailure('Ungültiger Medienhash.')
        return path, sha
    return None


class Client:
    def __init__(self, post=None, token=None):
        self._http = post is None
        self.post = post or self._make_post(token or os.environ.get('ZVGPRO_DB_SYNC_TOKEN', ''))
        # Receipt polling owns the entire read budget, including transport retries.
        self._probe = post or partial(self.post, attempts=1)

    @staticmethod
    def _make_post(token):
        if not token.strip():
            raise RuntimeFailure('Privater Laufzeitzugang fehlt.')
        opener = urllib.request.build_opener(NoRedirect())

        def post(payload, *, attempts=PRIVATE_RETRY_ATTEMPTS, before_last=None):
            body = json.dumps(dict(protocol=PROTOCOL, **payload), separators=(',', ':'), allow_nan=False).encode()
            if len(body) > 96 * 1024:
                raise RuntimeFailure('Privates Transportlimit überschritten.')
            action = payload['action']
            non_idempotent = action in ('upload_begin', 'upload_commit', 'activate')
            last_status = reason = None
            for attempt in range(attempts):
                req = urllib.request.Request(ENDPOINT, data=body, method='POST', headers={
                    'X-ZVGPro-Sync-Token': token, 'Content-Type': 'application/json',
                    'Accept': 'application/json', 'User-Agent': 'ZVGPro-Private-Runtime/1',
                })
                try:
                    timeout = PRIVATE_COMMIT_TIMEOUT if action in ('upload_commit', 'activate') else PRIVATE_REQUEST_TIMEOUT
                    with opener.open(req, timeout=timeout) as response:
                        raw = response.read(512 * 1024 + 1)
                    if len(raw) > 512 * 1024:
                        raise RuntimeFailure('Private Serverantwort überschreitet das Limit.')
                    reply = json.loads(raw)
                    if not isinstance(reply, dict) or reply.get('ok') is not True:
                        raise RuntimeFailure('Private Operation nicht bestätigt.')
                    return reply
                except urllib.error.HTTPError as error:
                    status = error.code
                    last_status = status
                    reason = 'http'
                    error.close()
                    # The server reports transient storage-lock contention as
                    # HTTP 409. Retry it only for reads whose protocol has no
                    # semantic 409; generation and upload conflicts still fail.
                    retryable_lock = (status == 409
                                      and action in PRIVATE_LOCK_RETRY_ACTIONS)
                    # Never retry ambiguous non-idempotent begin/commit requests.
                    if (status < 500 and not retryable_lock) or non_idempotent:
                        raise RuntimeFailure(f'Privater Speicher HTTP {status}.', status=status,
                                             operation=action) from None
                except (OSError, ValueError, http.client.HTTPException, urllib.error.URLError) as error:
                    last_status = None
                    cause = error.reason if isinstance(error, urllib.error.URLError) else error
                    if isinstance(cause, TimeoutError):
                        reason = 'timeout'
                    elif isinstance(cause, http.client.HTTPException):
                        reason = 'http_protocol'
                    elif isinstance(cause, ValueError):
                        reason = 'invalid_json'
                    else:
                        reason = 'network'
                    if non_idempotent:
                        raise RuntimeFailure('Private Operation ohne bestätigte Antwort.',
                                             operation=action) from None
                if attempt + 1 < attempts:
                    time.sleep(min(2 ** attempt, PRIVATE_RETRY_MAX_DELAY))
                    if before_last and attempt + 2 == attempts and reason != 'invalid_json':
                        before_last()
            raise RuntimeFailure('Privater Speicher nicht erreichbar.', status=last_status,
                                 operation=action, reason=reason, attempts=attempts)
        return post

    def health(self, require_active=True):
        reply = self.post({'action': 'health'})
        if reply.get('protocol') != PROTOCOL or reply.get('storage_ready') is not True:
            raise RuntimeFailure('Privater Speicher ist nicht bereit.')
        if require_active and reply.get('active') is not True:
            raise RuntimeFailure('Private Verarbeitung ist noch nicht aktiviert.')
        return reply

    def snapshot(self):
        info = self.post({'action': 'snapshot_info'})
        if (info.get('exists') is not True or not isinstance(info.get('generation'), str)
                or not re.fullmatch(r'[0-9a-f]{32}', info['generation'])
                or info.get('content_sha256', info.get('sha256')) != info.get('sha256')):
            raise RuntimeFailure('Kein gültiger privater Ausgangsbestand.', operation='snapshot_info', reason='identity')
        raw = self._download(dict(action='snapshot_chunk', generation=info['generation']), info, MAX_SNAPSHOT)
        return raw, info

    def _recheck_snapshot(self, info):
        for attempt in range(2):
            try:
                current = self._probe({'action': 'snapshot_info'})
                break
            except RuntimeFailure as error:
                error.attempts = attempt + 1
                if attempt or error.reason not in ('timeout', 'network', 'http_protocol', 'http'):
                    raise
                time.sleep(PRIVATE_RETRY_MAX_DELAY)
        if (current.get('exists') is not True or current.get('generation') != info['generation']
                or type(current.get('bytes')) is not int or current['bytes'] != info['bytes']
                or current.get('sha256') != info['sha256']
                or current.get('content_sha256', info['sha256']) != info['sha256']):
            raise RuntimeFailure('Privater Ausgangsbestand geändert.', operation='snapshot_info', reason='identity')

    def _download(self, request, info, limit, target=None):
        total = info.get('bytes')
        if (type(total) is not int or not 0 < total <= limit
                or not isinstance(info.get('sha256'), str) or not HASH.fullmatch(info['sha256'])):
            raise RuntimeFailure('Ungültige private Objektmetadaten.')
        result, sha, offset = bytearray(), hashlib.sha256(), 0
        read = self.post
        if request['action'] == 'snapshot_chunk' and self._http:
            # Once per download, revalidate the snapshot to wait out an outage before
            # spending the last of eight attempts on the exact same block.
            def recheck():
                nonlocal read
                read = self.post
                self._recheck_snapshot(info)

            read = partial(self.post, before_last=recheck)
        while offset < total:
            reply = read(dict(request, offset=offset))
            try:
                chunk = base64.b64decode(reply.get('data', ''), validate=True)
            except (ValueError, TypeError):
                raise RuntimeFailure('Ungültige private Übertragungsdaten.', operation=request['action'], reason='integrity') from None
            if (type(reply.get('offset')) is not int or reply['offset'] != offset
                    or type(reply.get('bytes')) is not int or reply['bytes'] != len(chunk)
                    or type(reply.get('total_bytes')) is not int
                    or reply.get('content_sha256', info['sha256']) != info['sha256']
                    or not 0 < len(chunk) <= CHUNK_BYTES or reply.get('total_bytes') != total
                    or reply.get('sha256') != digest(chunk) or offset + len(chunk) > total
                    or reply.get('eof') is not (offset + len(chunk) == total)
                    or ('generation' in request and reply.get('generation') != request['generation'])):
                raise RuntimeFailure('Private Übertragungsprüfung fehlgeschlagen.', operation=request['action'], reason='integrity')
            sha.update(chunk)
            if target:
                target.write(chunk)
            else:
                result.extend(chunk)
            offset += len(chunk)
        if sha.hexdigest() != info['sha256']:
            raise RuntimeFailure('Privater Gesamthash stimmt nicht überein.', operation=request['action'], reason='integrity')
        return bytes(result)

    def media(self, path, sha256, destination):
        oid, filename = media_key(path)
        if not HASH.fullmatch(str(sha256)):
            raise RuntimeFailure('Medienabruf ohne unveränderlichen Hash verweigert.')
        info = self.post(dict(action='media_info', object_id=oid, filename=filename, sha256=sha256))
        if info.get('sha256') != sha256:
            raise RuntimeFailure('Private Medienversion wurde nicht bestätigt.')
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + '.part')
        try:
            with temporary.open('wb') as stream:
                self._download(dict(action='media_chunk', object_id=oid, filename=filename, sha256=sha256), info, MAX_MEDIA, stream)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)

    def media_inventory(self):
        """Return the bounded, validated latest private-media inventory."""
        inventory, cursor, page_limit, pages = {}, '0', MEDIA_LIST_LIMIT, 0
        while pages < MEDIA_LIST_MAX_PAGES:
            try:
                reply = self.post({'action': 'media_list', 'cursor': cursor,
                                   'limit': page_limit})
            except RuntimeFailure as error:
                # Large directory pages can exceed shared-hosting execution
                # limits without producing an HTTP response. Retry the same
                # read-only cursor once with a much smaller server workload.
                if (page_limit == MEDIA_LIST_MIN_LIMIT
                        or (error.status is not None and error.status < 500)):
                    raise
                page_limit = MEDIA_LIST_MIN_LIMIT
                continue
            pages += 1
            items = reply.get('items')
            if not isinstance(items, list) or len(items) > page_limit:
                raise RuntimeFailure('Ungültiger privater Medienindex.')
            for info in items:
                if not isinstance(info, dict):
                    raise RuntimeFailure('Ungültiger privater Medienindex.')
                oid, filename = info.get('object_id'), info.get('filename')
                if not isinstance(oid, str) or not isinstance(filename, str):
                    raise RuntimeFailure('Ungültiger privater Medienindex.')
                key = 'media/' + oid + '/' + filename
                media_key(key)
                sha, size = info.get('sha256'), info.get('bytes')
                if (not isinstance(sha, str) or not HASH.fullmatch(sha)
                        or type(size) is not int or not 0 < size <= MAX_MEDIA
                        or key in inventory):
                    raise RuntimeFailure('Ungültiger privater Medienindex.')
                inventory[key] = {'sha256': sha, 'bytes': size}
            next_cursor = reply.get('next_cursor')
            if next_cursor is None:
                return inventory
            if (not isinstance(next_cursor, str) or not next_cursor.isdigit()
                    or int(next_cursor) <= int(cursor)):
                raise RuntimeFailure('Ungültiger privater Medienindex.')
            cursor = next_cursor
        raise RuntimeFailure('Privater Medienindex überschreitet das Seitenlimit.')

    def upload(self, path, kind, expected_generation=None, key=None):
        path = Path(path)
        sha, size = file_digest(path), path.stat().st_size
        if size < 1 or size > (MAX_SNAPSHOT if kind == 'snapshot' else MAX_MEDIA):
            raise RuntimeFailure('Privates Objekt überschreitet das Limit.')
        payload = dict(action='upload_begin', kind=kind, bytes=size, sha256=sha)
        if kind == 'snapshot':
            payload['expected_generation'] = expected_generation
        else:
            payload['object_id'], payload['filename'] = media_key(key)
        begin = self.post(payload)
        upload_id = begin.get('upload_id')
        server_chunk_bytes = begin.get('chunk_bytes')
        if (not isinstance(upload_id, str) or not re.fullmatch(r'[0-9a-f]{32}', upload_id)
                or type(server_chunk_bytes) is not int or not 1 <= server_chunk_bytes <= CHUNK_BYTES):
            raise RuntimeFailure('Privater Upload wurde nicht gültig begonnen.')
        # Keep JSON request bodies comfortably below the application and hosting
        # transport limits. 49152 bytes encode to exactly 65536 Base64 bytes.
        upload_chunk_bytes = min(server_chunk_bytes, UPLOAD_CHUNK_BYTES)
        offset = 0
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(upload_chunk_bytes), b''):
                reply = self.post(dict(action='upload_chunk', upload_id=upload_id, offset=offset,
                                       data=base64.b64encode(chunk).decode(), sha256=digest(chunk)))
                if reply.get('received_bytes') != offset + len(chunk):
                    raise RuntimeFailure('Private Uploadposition nicht bestätigt.')
                offset += len(chunk)
        failure = RuntimeFailure('Privater Upload nicht vollständig bestätigt.', operation='upload_commit')
        try:
            final = self.post(dict(action='upload_commit', upload_id=upload_id))
        except RuntimeFailure as commit_error:
            if commit_error.status == 409:
                raise
            failure = commit_error
            final = self._commit_receipt(payload, commit_error)
        if (final.get('exists', True) is not True
                or final.get('sha256') != sha or type(final.get('bytes')) is not int
                or final['bytes'] != size):
            raise failure from None
        if kind == 'snapshot':
            generation = final.get('generation')
            if (not isinstance(generation, str) or not re.fullmatch(r'[0-9a-f]{32}', generation)
                    or generation == expected_generation):
                raise failure from None
        return final

    def _commit_receipt(self, payload, error):
        """Poll only the read endpoint. Never replay a possibly accepted write."""
        snapshot = payload['kind'] == 'snapshot'
        request = ({'action': 'snapshot_info'} if snapshot else
                   dict(action='media_info', object_id=payload['object_id'],
                        filename=payload['filename'], sha256=payload['sha256']))
        ambiguous = error.status is None or 500 <= error.status < 600
        for attempt in range(PRIVATE_RETRY_ATTEMPTS):
            if attempt:
                time.sleep(min(2 ** (attempt - 1), PRIVATE_RETRY_MAX_DELAY))
            try:
                info = self._probe(request)
            except RuntimeFailure as probe_error:
                status = probe_error.status
                error.readback = 'missing' if status == 404 else 'unavailable'
                if ambiguous and (status is None or status in (404, 409) or 500 <= status < 600):
                    continue
                break
            if not ambiguous:
                break
            error.readback = 'mismatch'
            if snapshot:
                if info.get('exists') is False:
                    error.readback = 'missing'
                    continue
                if info.get('exists') is not True:
                    break
                if info.get('generation') == payload['expected_generation']:
                    error.readback = 'unchanged'
                    continue
            return info
        raise error from None

    def ensure_media(self, path, key, known=None):
        """Safe retry of a staged migration: skip only a verified exact object."""
        oid, filename = media_key(key)
        sha, size = file_digest(path), Path(path).stat().st_size
        if (isinstance(known, dict) and known.get('sha256') == sha
                and known.get('bytes') == size):
            return {'sha256': sha, 'bytes': size}
        try:
            info = self.post(dict(action='media_info', object_id=oid, filename=filename, sha256=sha))
        except RuntimeFailure as error:
            if error.status != 404:
                raise
        else:
            if (info.get('exists', True) is not True or info.get('sha256') != sha
                    or type(info.get('bytes')) is not int or info['bytes'] != size):
                raise RuntimeFailure('Bestehendes privates Medium nicht vollständig bestätigt.')
            return info
        return self.upload(path, 'media', key=key)


def hydrate_attachment(attachment, field='cached'):
    """Fetch only an asset actually needed by enrichment, using its pinned hash."""
    path = attachment.get(field + '_path')
    if not path:
        return None
    target = Path(path)
    if not os.environ.get('ZVGPRO_PRIVATE_RUNTIME'):
        return target if target.is_file() else None
    media_key(path)
    ref = media_reference(attachment.get(field + '_url'))
    if ref is None or ref[0] != path or not ref[1]:
        raise RuntimeFailure('Aktives Medium ohne privaten Hash-Verweis.')
    if target.is_file() and file_digest(target) == ref[1]:
        return target
    Client().media(path, ref[1], target)
    return target
