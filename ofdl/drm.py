"""Widevine DRM: manifest fetch, license exchange, CENC decryption and muxing.

DRM-protected OnlyFans videos are delivered as DASH manifests whose track
files are CENC-encrypted MP4s behind CloudFront-signed query parameters. This
module implements the same proven pipeline the established downloaders use:

1. Fetch the DASH manifest with the signature's CloudFront parameters.
2. Extract the Widevine PSSH from the manifest's ContentProtection element.
3. Exchange the PSSH for content keys through the account license endpoint
   (``/api2/v2/users/media/<id>/drm/<post|message>/<post-id>?type=widevine``),
   signed like every other API request, using a Widevine device (CDM).
4. Download the encrypted ``_source`` video and ``_audio`` tracks, decrypt
   each with FFmpeg using the key whose KID matches the track's ``tenc`` box,
   and mux the results into one playable MP4.

``pywidevine`` and ``ffmpeg`` are required only for this path; when either is
missing the engine degrades to counting DRM videos as skipped.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import struct
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import requests

from .api import API_ORIGIN, TIMEOUT, wait_retry
from .common import AppError, Control, EventSink
from .http import BROWSER_HEADERS, Transport

try:  # Optional: only needed for the DRM path; absence degrades to skipping.
    from pywidevine.cdm import Cdm
    from pywidevine.device import Device
    from pywidevine.pssh import PSSH
    HAVE_PYWIDEVINE = True
except Exception:  # pragma: no cover - import guard for missing/odd installs
    Cdm = Device = PSSH = None  # type: ignore[assignment]
    HAVE_PYWIDEVINE = False

BUNDLED_CDM = Path(__file__).resolve().parent / 'data' / 'android_l3.wvd'
WIDEVINE_SCHEME_ID = 'edef8ba9-79d6-4ace-a3c8-27dcd51d21ed'
CLOUDFRONT_PARAMS = (('Policy', 'CloudFront-Policy'),
                     ('Signature', 'CloudFront-Signature'),
                     ('Key-Pair-Id', 'CloudFront-Key-Pair-Id'))


def load_device(drm_cdm: str):
    """Load the Widevine device: an explicit .wvd path, or the bundled device."""
    if not HAVE_PYWIDEVINE:
        raise AppError('DRM videos need the pywidevine package from requirements.txt.')
    text = str(drm_cdm or '').strip()
    path = Path(text).expanduser() if text else BUNDLED_CDM
    if not path.is_file():
        raise AppError('The Widevine CDM device file was not found. Check the CDM path, or leave it empty to use the bundled device.')
    try:
        return Device.load(path)
    except Exception:
        raise AppError('The Widevine CDM device file could not be read. Use a valid .wvd file, or leave the field empty for the bundled device.') from None


def prepare(drm_cdm: str) -> None:
    """Fail fast, once per run, when DRM prerequisites are missing."""
    load_device(drm_cdm)
    if shutil.which('ffmpeg') is None:
        raise AppError('DRM video decryption needs FFmpeg (the ffmpeg program) on the PATH.')


def signed_url(base: str, signature: Any) -> str:
    """Append the CloudFront query parameters of a DRM signature to a URL."""
    if not isinstance(signature, dict):
        raise AppError('The DRM manifest signature is missing; re-scan to obtain fresh URLs.')
    parts = urlsplit(base)
    query = dict(parse_qsl(parts.query))
    for param, key in CLOUDFRONT_PARAMS:
        value = signature.get(key)
        if not isinstance(value, str) or not value:
            raise AppError('The DRM manifest signature is incomplete; re-scan to obtain fresh URLs.')
        query[param] = value
    return parts._replace(query=urlencode(query)).geturl()


def widevine_pssh(mpd_text: str) -> str:
    """Return the base64 Widevine PSSH of a DASH manifest."""
    match = re.search(re.escape(WIDEVINE_SCHEME_ID) + r'"\s*>\s*<[\w.-]*:?pssh[^>]*>([^<]+)</[\w.-]*:?pssh>', mpd_text)
    if match is not None:
        return match.group(1).strip()
    for block in re.findall(r'<[\w.-]*ContentProtection\b[^>]*>.*?</[\w.-]*ContentProtection>', mpd_text, re.S):
        if WIDEVINE_SCHEME_ID in block:
            inner = re.search(r'<[\w.-]*:?pssh[^>]*>([^<]+)</[\w.-]*:?pssh>', block)
            if inner is not None:
                return inner.group(1).strip()
    found = re.findall(r'<[\w.-]*:?pssh[^>]*>([^<]+)</[\w.-]*:?pssh>', mpd_text)
    if not found:
        raise AppError('The DRM manifest contained no Widevine PSSH; the video cannot be decrypted.')
    return found[0].strip()


def track_urls(mpd_text: str, manifest_url: str) -> tuple[str | None, str | None]:
    """Pick the (video, audio) track URLs of a DASH manifest.

    The highest-quality video rendition is preferred (``_source`` beats any
    numbered rendition); the audio rendition is taken when present. Relative
    BaseURL values resolve against the manifest URL.
    """
    names: list[str] = []
    for name in re.findall(r'<BaseURL>\s*([^<]+?)\s*</BaseURL>', mpd_text):
        if name not in names:
            names.append(name)
    if not names:
        raise AppError('The DRM manifest listed no media files.')

    def stem(name: str) -> str:
        return urlsplit(name).path.rsplit('/', 1)[-1].lower()

    def quality(name: str) -> int:
        text = stem(name)
        if 'source' in text:
            return 1 << 30
        match = re.search(r'(\d+)', text)
        return int(match.group(1)) if match else 0

    audio = [name for name in names if 'audio' in stem(name)]
    video = [name for name in names if 'audio' not in stem(name)]
    selected_video = max(video, key=quality) if video else None
    selected_audio = audio[0] if audio else None

    def resolve(name: str) -> str:
        return name if name.startswith(('https://', 'http://')) else urljoin(manifest_url, name)

    return (resolve(selected_video) if selected_video else None,
            resolve(selected_audio) if selected_audio else None)


def _signed_post(path_q: str, body: bytes, auth: Any, rules: Any) -> requests.PreparedRequest:
    """Build the signed license POST exactly like the account API client does."""
    headers = dict(BROWSER_HEADERS)
    headers.update({'User-Agent': auth.user_agent, 'x-bc': auth.x_bc,
                    'user-id': auth.user_id, 'Cookie': auth.cookie_header(),
                    'app-token': rules.app_token, 'Referer': API_ORIGIN + '/'})
    prepared = requests.Request('POST', API_ORIGIN + path_q, headers=headers, data=body).prepare()
    for name in rules.remove_headers:
        if name != 'user-id':
            prepared.headers.pop(name, None)
    stamp = str(int(time.time() * 1000))
    prepared.headers['sign'] = rules.signature(prepared.path_url, stamp, prepared.headers['user-id'])
    prepared.headers['time'] = stamp
    return prepared


def _hex(value: Any) -> str:
    """Hex string of bytes or a UUID, across pywidevine and Python versions.

    ``UUID.hex`` is a property (str) on modern Python but a method on older
    versions; ``bytes.hex`` is a method. Both shapes are accepted.
    """
    text = value.hex
    return text() if callable(text) else str(text)


def _parse_license(cdm: Any, session_id: bytes, body: bytes) -> dict[str, str] | None:
    """Parse a license response into {kid_hex: key_hex}, or None if unreadable.

    The endpoint normally answers with the raw protobuf license; a base64
    wrapper is accepted as a fallback.
    """
    try:
        cdm.parse_license(session_id, body)
    except Exception:
        try:
            cdm.parse_license(session_id, base64.b64decode(body, validate=False))
        except Exception:
            return None
    keys: dict[str, str] = {}
    try:
        for key in cdm.get_keys(session_id):
            if key.type == 'CONTENT':
                keys[_hex(key.kid)] = _hex(key.key)
    except Exception:
        return None
    return keys


def acquire_keys(cdm: Any, pssh_b64: str, media_id: str, responstype: str, post_id: str,
                 auth: Any, rules: Any, transport: Transport, control: Control) -> dict[str, str]:
    """Exchange one PSSH for the license content keys, keyed by KID hex.

    The computed responstype is tried first; if the endpoint rejects it, the
    other kind (post/message) is tried once before giving up.
    """
    if PSSH is None:
        raise AppError('DRM videos need the pywidevine package from requirements.txt.')
    try:
        pssh = PSSH(pssh_b64)
    except Exception:
        raise AppError('The Widevine PSSH of this DRM video could not be parsed.') from None
    session_id = cdm.open()
    try:
        challenge = cdm.get_license_challenge(session_id, pssh)
        order = [responstype] + [other for other in ('post', 'message') if other != responstype]
        problems: list[str] = []
        for kind in order:
            path_q = f'/api2/v2/users/media/{media_id}/drm/{kind}/{post_id}?type=widevine'
            control.checkpoint()
            prepared = _signed_post(path_q, challenge, auth, rules)
            response = transport.send(prepared, timeout=TIMEOUT, verify=True,
                                      allow_redirects=False, stream=False)
            if response.status_code != 200:
                problems.append(f'the license endpoint answered HTTP {response.status_code} for "{kind}"')
                continue
            keys = _parse_license(cdm, session_id, response.content or b'')
            if keys is None:
                problems.append(f'the license response for "{kind}" could not be parsed')
            elif not keys:
                problems.append(f'the license for "{kind}" contained no content keys')
            else:
                return keys
        raise AppError('The Widevine license request failed: ' + '; '.join(problems) + '.')
    finally:
        cdm.close(session_id)


def _key_for(keys: dict[str, str], kid: str | None, media_id: str, label: str) -> str:
    """The license key for one track: match its tenc KID, else the only key."""
    if kid and kid in keys:
        return keys[kid]
    if kid:
        raise AppError(f'The license for DRM video {media_id} has no key for its {label} track '
                       f'(track KID {kid}; license KIDs: {", ".join(sorted(keys))}).')
    if len(keys) == 1:
        return next(iter(keys.values()))
    raise AppError(f'The {label} track of DRM video {media_id} records no key ID and the '
                   f'license holds {len(keys)} keys; it cannot be picked safely.')


def tenc_kid(path: Path) -> str | None:
    """The 16-byte KID of an encrypted MP4's tenc box, as lowercase hex."""
    with open(path, 'rb') as stream:
        while header := stream.read(8):
            if len(header) < 8:
                return None
            size, kind = struct.unpack('>I4s', header)
            skip = size - 8
            if size == 1:
                large = stream.read(8)
                if len(large) < 8:
                    return None
                skip = struct.unpack('>Q', large)[0] - 16
            elif size == 0:
                return None
            if kind != b'moov':
                if skip < 0:
                    return None
                stream.seek(skip, 1)
                continue
            moov = stream.read(skip)
            position = moov.find(b'tenc')
            # tenc: size, type, version/flags, 4 bytes of settings, the
            # 16-byte ID, then an optional constant IV.
            while position >= 4:
                if struct.unpack('>I', moov[position - 4:position])[0] >= 32 and len(moov) >= position + 28:
                    return moov[position + 12:position + 28].hex()
                position = moov.find(b'tenc', position + 1)
            return None
    return None


def strip_pssh(path: Path) -> int:
    """Rename pssh boxes to same-sized free boxes so players see a clear file.

    FFmpeg 8+ copies the source's pssh (DRM init data) into decrypted output;
    the media is identical either way, but a file still carrying pssh can look
    protected to some players. Renaming keeps every offset valid.
    """
    changed = 0
    with open(path, 'r+b') as stream:
        stream.seek(0, 2)
        end = stream.tell()

        def walk(start: int, stop: int, depth: int) -> None:
            nonlocal changed
            position = start
            while position + 8 <= stop:
                stream.seek(position)
                size, kind = struct.unpack('>I4s', stream.read(8))
                header = 8
                if size == 1:
                    if position + 16 > stop:
                        return
                    size = struct.unpack('>Q', stream.read(8))[0]
                    header = 16
                elif size == 0:
                    size = stop - position
                if size < header or position + size > stop:
                    return
                if kind == b'pssh':
                    stream.seek(position + 4)
                    stream.write(b'free')
                    changed += 1
                elif depth == 0 and kind in (b'moov', b'moof'):
                    walk(position + header, position + size, depth + 1)
                position += size

        walk(0, end, 0)
    return changed


def _ffmpeg() -> str:
    program = shutil.which('ffmpeg')
    if program is None:
        raise AppError('DRM video decryption needs FFmpeg (the ffmpeg program) on the PATH.')
    return program


def _run(program: str, arguments: list[str], what: str) -> None:
    result = subprocess.run([program, *arguments], capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or '').strip()[-160:]
        raise AppError(f'{what} failed (FFmpeg exit code {result.returncode}).' + (f' {detail}' if detail else ''))


def decrypt_track(ffmpeg: str, encrypted: Path, key_hex: str, decrypted: Path) -> None:
    _run(ffmpeg, ['-decryption_key', key_hex, '-i', str(encrypted),
                  '-codec', 'copy', str(decrypted), '-y'], 'DRM track decryption')


def mux(ffmpeg: str, inputs: list[Path], output: Path) -> None:
    arguments: list[str] = []
    for path in inputs:
        arguments += ['-i', str(path)]
    arguments += ['-c', 'copy', str(output), '-y']
    _run(ffmpeg, arguments, 'DRM video/audio muxing')


def _fetch_track(downloader: Any, url: str, destination: Path, headers: dict[str, str],
                 label: str) -> int:
    """Download one encrypted track with bounded retries; returns its size."""
    attempt = 0
    while True:
        downloader.control.checkpoint()
        response = None
        try:
            response = downloader._get(url, headers)
            status = response.status_code
            if status in {401, 403, 404}:
                raise AppError(f'The DRM track request returned HTTP {status}; access or the '
                               f'temporary media URL may have expired. Re-scan to obtain fresh URLs.')
            if status == 429 or 500 <= status <= 599:
                if attempt >= downloader.retries:
                    raise AppError('The DRM track download reached its retry limit.')
                wait_retry(downloader.control, attempt, response.headers.get('Retry-After'), downloader.emit)
                attempt += 1
                continue
            if status not in {200, 206}:
                raise AppError(f'The DRM track request returned unexpected HTTP {status}.')
            length_text = response.headers.get('Content-Length')
            total = int(length_text) if length_text is not None and length_text.isdigit() else 0
            done = 0
            started = time.monotonic()
            last_progress = 0.0
            with destination.open('wb') as stream:
                for chunk in response.iter_content(256 * 1024):
                    downloader.control.checkpoint()
                    if not chunk:
                        continue
                    stream.write(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    if now - last_progress >= .15:
                        downloader.emit('progress', {'file': label, 'done': done, 'total': total,
                                                     'speed': done / max(.001, now - started)})
                        last_progress = now
            if done <= 0:
                raise AppError('The DRM track download returned an empty file.')
            return done
        except requests.exceptions.RequestException:
            if attempt >= downloader.retries:
                raise AppError('The DRM track connection failed or timed out. Rerun to retry.') from None
            wait_retry(downloader.control, attempt, None, downloader.emit)
            attempt += 1
        finally:
            if response is not None:
                response.close()


def download_drm_video(task: Any, downloader: Any, target: Path) -> int:
    """Decrypt one DRM-protected video into ``target``; returns bytes transferred.

    ``downloader`` is the Downloader instance; it provides the output root, the
    media session and headers, control, emit, the API credentials and the
    lazily created CDM and license transport. Temporary files live beside the
    target and are removed afterwards; DRM downloads do not resume.
    """
    info = task.drm if isinstance(task.drm, dict) else {}
    manifest_url = info.get('manifest')
    if not isinstance(manifest_url, str) or not manifest_url.startswith('https://'):
        raise AppError('The DRM manifest URL is missing; re-scan to obtain fresh URLs.')
    auth, rules = downloader._auth, downloader._rules
    if auth is None or rules is None:
        raise AppError('DRM downloads need the signed API session; start a new run.')
    control: Control = downloader.control
    try:
        label = target.relative_to(downloader.root).as_posix()
    except ValueError:
        label = target.name

    # 1. Manifest, 2. PSSH and track selection.
    control.checkpoint()
    mpd_url = signed_url(manifest_url, info.get('signature'))
    headers = {'User-Agent': downloader.user_agent, 'Referer': 'https://onlyfans.com/',
               'Accept': '*/*', 'Accept-Encoding': 'identity'}
    response = downloader._get(mpd_url, headers)
    try:
        if response.status_code != 200:
            raise AppError(f'The DRM manifest request returned HTTP {response.status_code}; access '
                           f'or the temporary URL may have expired. Re-scan to obtain fresh URLs.')
        mpd_text = response.text
    finally:
        response.close()
    pssh_b64 = widevine_pssh(mpd_text)
    video_url, audio_url = track_urls(mpd_text, mpd_url)
    if video_url is None:
        raise AppError('The DRM manifest contained no video track.')
    video_url = signed_url(video_url, info.get('signature'))
    audio_url = signed_url(audio_url, info.get('signature')) if audio_url else None

    # 3. License keys through the account endpoint.
    if downloader._drm_cdm is None:
        downloader._drm_cdm = Cdm.from_device(load_device(downloader.options.drm_cdm))
    if downloader._drm_transport is None:
        downloader._drm_transport = Transport(proxy=downloader.proxy)
    responstype = info.get('responstype')
    if responstype not in ('post', 'message'):
        responstype = 'post'
    keys = acquire_keys(downloader._drm_cdm, pssh_b64, task.media_id, responstype,
                        str(info.get('post_id') or ''), auth, rules,
                        downloader._drm_transport, control)

    # 4. Encrypted tracks, per-track decryption by tenc KID, then muxing.
    stem = target.with_suffix('')
    temps: list[Path] = []
    transferred = 0
    try:
        video_enc = stem.with_name(stem.name + '.enc.video.mp4')
        temps.append(video_enc)
        transferred += _fetch_track(downloader, video_url, video_enc, headers, label)
        audio_enc = None
        if audio_url is not None:
            audio_enc = stem.with_name(stem.name + '.enc.audio.mp4')
            temps.append(audio_enc)
            transferred += _fetch_track(downloader, audio_url, audio_enc, headers, label)

        ffmpeg = _ffmpeg()
        control.checkpoint()
        video_dec = stem.with_name(stem.name + '.dec.video.mp4')
        temps.append(video_dec)
        decrypt_track(ffmpeg, video_enc, _key_for(keys, tenc_kid(video_enc), task.media_id, 'video'), video_dec)
        strip_pssh(video_dec)
        inputs = [video_dec]
        if audio_enc is not None:
            audio_dec = stem.with_name(stem.name + '.dec.audio.mp4')
            temps.append(audio_dec)
            decrypt_track(ffmpeg, audio_enc, _key_for(keys, tenc_kid(audio_enc), task.media_id, 'audio'), audio_dec)
            strip_pssh(audio_dec)
            inputs.append(audio_dec)

        control.checkpoint()
        muxed = stem.with_name(stem.name + '.mux.mp4')
        temps.append(muxed)
        mux(ffmpeg, inputs, muxed)
        strip_pssh(muxed)
        os.replace(muxed, target)
    finally:
        for path in temps:
            path.unlink(missing_ok=True)
    return transferred