"""Widevine DRM regressions: URL signing, manifest parsing, box handling,
license exchange and the end-to-end DRM orchestration.

No account, network or FFmpeg required; the license transport and the CDM are
stubbed, and the desktop wiring is checked through stub variables.
"""
import struct
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from ofdl.common import AppError, Control

try:
    from ofdl import drm
    from ofdl.auth import Credentials
    from ofdl.downloads import CATEGORIES, MediaTask, Options, media_task, run_downloads
    from ofdl.ui import App
except ImportError:
    drm = CATEGORIES = MediaTask = Options = media_task = App = None
    Credentials = run_downloads = None

try:
    from pywidevine.pssh import PSSH
    HAVE_PSSH = True
except Exception:
    PSSH = None
    HAVE_PSSH = False

KID_VIDEO = 'ab' * 16
KID_AUDIO = 'ef' * 16
KEY_VIDEO = 'cd' * 16
KEY_AUDIO = '01' * 16
SIG = {'CloudFront-Policy': 'pol', 'CloudFront-Signature': 'sig', 'CloudFront-Key-Pair-Id': 'key'}


def make_pssh_b64() -> str:
    """A real, parseable Widevine PSSH carrying one of the test KIDs."""
    return PSSH.new(PSSH.SystemId.Widevine,
                    key_ids=[UUID('e5f67b44-e82f-da9b-53f1-c767677df7be')]).dumps()


def mpd_text() -> str:
    return ('<MPD><Period><AdaptationSet>'
            '<cenc:ContentProtection schemeIdUri="urn:uuid:9a04f07998404286ab92e65be0885f95b">'
            '<cenc:pssh>PLAYREADYPSSH</cenc:pssh></cenc:ContentProtection>'
            '<cenc:ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed">'
            '<cenc:pssh>' + make_pssh_b64() + '</cenc:pssh></cenc:ContentProtection>'
            '<BaseURL>x_720p.mp4</BaseURL><BaseURL>x_source.mp4</BaseURL>'
            '<BaseURL>x_audio.mp4</BaseURL>'
            '</AdaptationSet></Period></MPD>')


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack('>I', 8 + len(payload)) + kind + payload


class FakeVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class FakeText(FakeVar):
    def get(self, *args):
        return self.value


class FakeAuth:
    user_agent = 'TestBrowser/1.0'
    x_bc = 'test-bc'
    user_id = '42'

    def cookie_header(self):
        return 'sess=test'


class FakeRules:
    app_token = 'test-token'
    remove_headers = ()

    def signature(self, path, stamp, user_id):
        return f'{stamp}-{path}-{user_id}'


class FakeKey:
    def __init__(self, kid: bytes, key: bytes, type_: str):
        self.kid = kid
        self.key = key
        self.type = type_


class _KidProp:
    """A kid whose ``hex`` is a property (str), like uuid.UUID on Python 3.14."""

    def __init__(self, value: str):
        self.hex = value


class FakeUuidKey:
    def __init__(self, kid_hex: str, key: bytes, type_: str):
        self.kid = _KidProp(kid_hex)
        self.key = key
        self.type = type_


class FakeCdm:
    """Minimal Cdm stand-in; get_keys answers with the preset key list."""

    def __init__(self, keys):
        self.keys = keys
        self.session = None

    def open(self):
        self.session = b'session'
        return self.session

    def close(self, session_id):
        pass

    def get_license_challenge(self, session_id, pssh):
        return b'CHALLENGE'

    def parse_license(self, session_id, body):
        pass

    def get_keys(self, session_id, type_=None):
        return self.keys


class FakeResponse:
    def __init__(self, status_code=200, text='', payload=b'', headers=None):
        self.status_code = status_code
        self.text = text
        self.content = payload
        self.headers = headers or {}

    def iter_content(self, size):
        for start in range(0, len(self.content), size):
            yield self.content[start:start + size]

    def close(self):
        pass


class FakeTransport:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def send(self, prepared, **kwargs):
        self.sent.append(prepared)
        return self.replies.pop(0)

    def close(self):
        pass


class FakeDownloader:
    """Stands in for downloads.Downloader with everything the DRM path reads."""

    def __init__(self, root, options):
        self.root = root
        self.options = options
        self.user_agent = 'TestBrowser/1.0'
        self.control = Control()
        self.events = []
        self.emit = lambda kind, value: self.events.append((kind, value))
        self._auth = FakeAuth()
        self._rules = FakeRules()
        self._drm_cdm = FakeCdm([FakeKey(bytes.fromhex(KID_VIDEO), bytes.fromhex(KEY_VIDEO), 'CONTENT'),
                                 FakeKey(bytes.fromhex(KID_AUDIO), bytes.fromhex(KEY_AUDIO), 'CONTENT')])
        self._drm_transport = FakeTransport([FakeResponse(200, payload=b'LICENSE')])
        self.proxy = ''
        self.retries = 0
        self._responses = [
            FakeResponse(200, text=mpd_text()),
            FakeResponse(200, payload=b'VID', headers={'Content-Length': '3'}),
            FakeResponse(200, payload=b'AUD', headers={'Content-Length': '3'}),
        ]

    def _get(self, url, headers):
        return self._responses.pop(0)


class SignedUrlTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(drm, 'DRM module is not implemented')

    def test_signed_url_appends_cloudfront_parameters(self):
        url = drm.signed_url('https://cdn2.onlyfans.com/dash/x/y.mpd?Tag=2', SIG)
        self.assertIn('Tag=2', url)
        self.assertIn('Policy=pol', url)
        self.assertIn('Signature=sig', url)
        self.assertIn('Key-Pair-Id=key', url)

    def test_signed_url_rejects_incomplete_signatures(self):
        with self.assertRaises(AppError):
            drm.signed_url('https://cdn2.onlyfans.com/x.mpd', None)
        with self.assertRaises(AppError):
            drm.signed_url('https://cdn2.onlyfans.com/x.mpd', {'CloudFront-Policy': 'p'})


class ManifestParsingTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(drm, 'DRM module is not implemented')

    def test_widevine_pssh_prefers_the_widevine_protection_block(self):
        self.assertEqual(drm.widevine_pssh(mpd_text()), make_pssh_b64())

    def test_widevine_pssh_falls_back_to_any_available_pssh(self):
        text = ('<ContentProtection schemeIdUri="urn:uuid:9a04f07998404286ab92e65be0885f95b">'
                '<cenc:pssh>ONLYPLAYREADY</cenc:pssh></ContentProtection>')
        self.assertEqual(drm.widevine_pssh(text), 'ONLYPLAYREADY')

    def test_widevine_pssh_reports_a_manifest_without_one(self):
        with self.assertRaises(AppError):
            drm.widevine_pssh('<MPD></MPD>')

    def test_track_urls_prefer_source_and_finds_audio(self):
        text = ('<BaseURL>a_720p.mp4</BaseURL><BaseURL>a_source.mp4</BaseURL>'
                '<BaseURL>a_audio.mp4</BaseURL><BaseURL>a_240p.mp4</BaseURL>')
        video, audio = drm.track_urls(text, 'https://cdn2.onlyfans.com/dash/x/y.mpd?Tag=2')
        self.assertEqual(video, 'https://cdn2.onlyfans.com/dash/x/a_source.mp4')
        self.assertEqual(audio, 'https://cdn2.onlyfans.com/dash/x/a_audio.mp4')

    def test_track_urls_keep_absolute_higher_quality_and_handle_missing_audio(self):
        text = ('<BaseURL>https://cdn2.onlyfans.com/other/b_1080p.mp4</BaseURL>'
                '<BaseURL>b_720p.mp4</BaseURL>')
        video, audio = drm.track_urls(text, 'https://cdn2.onlyfans.com/dash/x/y.mpd')
        self.assertEqual(video, 'https://cdn2.onlyfans.com/other/b_1080p.mp4')
        self.assertIsNone(audio)

    def test_track_urls_reject_a_manifest_without_files(self):
        with self.assertRaises(AppError):
            drm.track_urls('<MPD></MPD>', 'https://h/x/y.mpd')


class BoxStructureTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(drm, 'DRM module is not implemented')
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_tenc_kid_reads_the_track_encryption_box(self):
        tenc = box(b'tenc', b'\x00\x00\x00\x00' + b'\x00\x00\x00\x00' + bytes(range(16)) + b'\x00' * 16)
        data = box(b'ftyp', b'mif1') + box(b'moov', tenc) + box(b'mdat', b'\x00' * 8)
        path = self.root / 'enc.mp4'
        path.write_bytes(data)
        self.assertEqual(drm.tenc_kid(path), bytes(range(16)).hex())

    def test_tenc_kid_is_none_without_a_moov_or_tenc(self):
        data = box(b'ftyp', b'mif1') + box(b'moov', box(b'mvhd', b'\x00' * 8))
        path = self.root / 'plain.mp4'
        path.write_bytes(data)
        self.assertIsNone(drm.tenc_kid(path))

    def test_strip_pssh_renames_top_level_and_moov_boxes(self):
        data = box(b'pssh', b'\x01' * 24) + box(b'moov', box(b'pssh', b'\x02' * 24))
        path = self.root / 'dec.mp4'
        path.write_bytes(data)
        self.assertEqual(drm.strip_pssh(path), 2)
        result = path.read_bytes()
        self.assertNotIn(b'pssh', result)
        self.assertEqual(result.count(b'free'), 2)


class KeySelectionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(drm, 'DRM module is not implemented')

    def test_key_for_matches_the_track_kid(self):
        keys = {KID_VIDEO: KEY_VIDEO, KID_AUDIO: KEY_AUDIO}
        self.assertEqual(drm._key_for(keys, KID_VIDEO, '9', 'video'), KEY_VIDEO)
        self.assertEqual(drm._key_for(keys, KID_AUDIO, '9', 'audio'), KEY_AUDIO)

    def test_key_for_reports_a_missing_track_kid(self):
        with self.assertRaises(AppError):
            drm._key_for({KID_VIDEO: KEY_VIDEO}, 'ff' * 16, '9', 'video')

    def test_key_for_uses_the_only_key_when_no_kid_is_recorded(self):
        self.assertEqual(drm._key_for({KID_VIDEO: KEY_VIDEO}, None, '9', 'video'), KEY_VIDEO)
        with self.assertRaises(AppError):
            drm._key_for({KID_VIDEO: KEY_VIDEO, KID_AUDIO: KEY_AUDIO}, None, '9', 'video')


@unittest.skipUnless(HAVE_PSSH, 'pywidevine is not installed')
class LicenseExchangeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(drm, 'DRM module is not implemented')
        self.pssh_b64 = make_pssh_b64()

    def test_acquire_keys_tries_the_computed_responstype_first(self):
        cdm = FakeCdm([FakeKey(bytes.fromhex(KID_VIDEO), bytes.fromhex(KEY_VIDEO), 'CONTENT')])
        transport = FakeTransport([FakeResponse(200, payload=b'LICENSE')])
        keys = drm.acquire_keys(cdm, self.pssh_b64, '9', 'post', '7', FakeAuth(), FakeRules(),
                                transport, Control())
        self.assertEqual(keys, {KID_VIDEO: KEY_VIDEO})
        self.assertEqual(len(transport.sent), 1)
        self.assertIn('/api2/v2/users/media/9/drm/post/7?type=widevine', transport.sent[0].url)
        self.assertIn('sign', transport.sent[0].headers)
        self.assertIn('time', transport.sent[0].headers)

    def test_acquire_keys_falls_back_to_the_other_responstype(self):
        cdm = FakeCdm([FakeKey(bytes.fromhex(KID_VIDEO), bytes.fromhex(KEY_VIDEO), 'CONTENT')])
        transport = FakeTransport([FakeResponse(400), FakeResponse(200, payload=b'LICENSE')])
        keys = drm.acquire_keys(cdm, self.pssh_b64, '9', 'message', '7', FakeAuth(), FakeRules(),
                                transport, Control())
        self.assertEqual(keys, {KID_VIDEO: KEY_VIDEO})
        self.assertIn('/drm/message/7', transport.sent[0].url)
        self.assertIn('/drm/post/7', transport.sent[1].url)

    def test_acquire_keys_reports_every_failed_attempt(self):
        cdm = FakeCdm([])
        transport = FakeTransport([FakeResponse(400), FakeResponse(403)])
        with self.assertRaises(AppError) as caught:
            drm.acquire_keys(cdm, self.pssh_b64, '9', 'post', '7', FakeAuth(), FakeRules(),
                             transport, Control())
        message = str(caught.exception)
        self.assertIn('HTTP 400', message)
        self.assertIn('HTTP 403', message)

    def test_parse_license_accepts_property_style_kids(self):
        # uuid.UUID.hex is a property (str) on modern Python; the license
        # keys must still be extracted (regression: TypeError was swallowed).
        cdm = FakeCdm([FakeUuidKey(KID_VIDEO, bytes.fromhex(KEY_VIDEO), 'CONTENT')])
        transport = FakeTransport([FakeResponse(200, payload=b'LICENSE')])
        keys = drm.acquire_keys(cdm, self.pssh_b64, '9', 'post', '7', FakeAuth(), FakeRules(),
                                transport, Control())
        self.assertEqual(keys, {KID_VIDEO: KEY_VIDEO})


@unittest.skipUnless(HAVE_PSSH, 'pywidevine is not installed')
class DownloadDrmVideoTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(drm, 'DRM module is not implemented')
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_download_drm_video_runs_the_whole_pipeline(self):
        options = Options(output_dir=self.root, profiles=['creator'], albums=False, drm=True)
        target = self.root / 'creator' / 'videos' / '2026-10-01_9.mp4'
        target.parent.mkdir(parents=True)
        task = MediaTask('42', 'creator', '9', 'video', 'posts', '2026-10-01', '', '', False,
                         drm={'manifest': 'https://cdn2.onlyfans.com/dash/x/y.mpd?Tag=2',
                              'signature': SIG, 'post_id': '7', 'responstype': 'post'})
        downloader = FakeDownloader(self.root, options)
        used_keys: dict[str, str] = {}

        def fake_decrypt(ffmpeg, encrypted, key_hex, decrypted):
            used_keys[decrypted.name] = key_hex
            decrypted.write_bytes(b'DEC')

        def fake_mux(ffmpeg, inputs, output):
            output.write_bytes(b'MUXED')

        with patch.object(drm, 'decrypt_track', fake_decrypt), \
             patch.object(drm, 'mux', fake_mux), \
             patch.object(drm, '_ffmpeg', lambda: 'ffmpeg'), \
             patch.object(drm, 'tenc_kid',
                          lambda path: KID_VIDEO if '.video.' in path.name else KID_AUDIO):
            transferred = drm.download_drm_video(task, downloader, target)

        self.assertEqual(target.read_bytes(), b'MUXED')
        self.assertEqual(transferred, 6)
        self.assertEqual(used_keys, {'2026-10-01_9.dec.video.mp4': KEY_VIDEO,
                                     '2026-10-01_9.dec.audio.mp4': KEY_AUDIO})
        leftovers = [path for path in self.root.rglob('*') if path.is_file() and path != target]
        self.assertEqual(leftovers, [])
        # The manifest, both tracks and the license were each fetched once.
        self.assertEqual(downloader._responses, [])
        self.assertEqual(len(downloader._drm_transport.sent), 1)
        self.assertIn('/drm/post/7', downloader._drm_transport.sent[0].url)


class DrmMediaTaskTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(media_task, 'Download engine is not implemented')
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def options(self, **changes):
        values = dict(output_dir=self.root, profiles=['creator'], albums=False, drm=True)
        values.update(changes)
        return Options(**values)

    def post(self):
        return {'id': 7, 'postedAt': '2026-10-01T00:00:00Z',
                'media': [{'id': 9, 'type': 'video', 'canView': True,
                           'files': {'full': {'url': None},
                                     'drm': {'manifest': {'dash': 'https://cdn2.onlyfans.com/dash/x/y.mpd?Tag=2',
                                                          'hls': 'https://cdn2.onlyfans.com/hls/x/y.m3u8?Tag=2'},
                                             'signature': {'dash': dict(SIG), 'hls': dict(SIG)}}}}]}

    def test_drm_video_becomes_a_task_when_drm_is_enabled(self):
        post = self.post()
        task, reason = media_task(post, post['media'][0], '42', 'creator', 'posts', self.options())
        self.assertEqual(reason, '')
        self.assertIsNotNone(task)
        self.assertEqual(task.kind, 'video')
        self.assertEqual(task.url, '')
        self.assertEqual(task.drm['manifest'], 'https://cdn2.onlyfans.com/dash/x/y.mpd?Tag=2')
        self.assertEqual(task.drm['post_id'], '7')
        self.assertEqual(task.drm['responstype'], 'post')
        self.assertEqual(str(task.relative_path(self.options())), 'creator/videos/2026-10-01_9.mp4')

    def test_drm_video_is_counted_as_skipped_when_disabled(self):
        post = self.post()
        task, reason = media_task(post, post['media'][0], '42', 'creator', 'posts',
                                  self.options(drm=False))
        self.assertIsNone(task)
        self.assertEqual(reason, 'drm')

    def test_messages_category_requests_a_message_license(self):
        post = self.post()
        task, _ = media_task(post, post['media'][0], '42', 'creator', 'messages', self.options())
        self.assertIsNotNone(task)
        self.assertEqual(task.drm['responstype'], 'message')

    def test_drm_video_respects_the_date_filter(self):
        post = self.post()
        since = datetime(2026, 10, 2, tzinfo=timezone.utc)
        task, reason = media_task(post, post['media'][0], '42', 'creator', 'posts',
                                  self.options(since=since))
        self.assertIsNone(task)
        self.assertEqual(reason, 'filtered')

    def test_broken_drm_structure_still_counts_as_drm(self):
        post = self.post()
        post['media'][0]['files']['drm'] = {'manifest': 'https://cdn2.onlyfans.com/x.mpd'}
        task, reason = media_task(post, post['media'][0], '42', 'creator', 'posts', self.options())
        self.assertIsNone(task)
        self.assertEqual(reason, 'drm')

    def test_validate_rejects_a_missing_cdm_file(self):
        options = self.options(drm_cdm=str(self.root / 'missing.wvd'))
        with self.assertRaises(AppError):
            options.validate()

    def test_an_empty_cdm_path_means_the_bundled_device(self):
        self.options(drm_cdm='').validate()

    def test_cdm_path_is_ignored_when_drm_is_disabled(self):
        self.options(drm=False, drm_cdm=str(self.root / 'missing.wvd')).validate()


class UiOptionsTests(unittest.TestCase):
    """The desktop controls feed the same Options fields the CLI uses."""

    def setUp(self):
        self.assertIsNotNone(App, 'Desktop UI is not implemented')

    def stub_app(self, **overrides):
        values = {name: FakeVar('') for name in
                  ('output_dir', 'rules_source', 'skip_profiles', 'browser_channel',
                   'creator_mode', 'date_mode', 'days', 'since', 'theme_mode',
                   'autoload_session', 'auto_check', 'auto_check_interval',
                   'scan_active', 'scan_expired', 'scan_messages', 'offer_names',
                   'offer_search', 'deep_offers', 'scan_inbox', 'scan_lists',
                   'scan_promotions', 'offer_filter', 'offer_status_filter',
                   'duplicate_dir', 'drm_enabled', 'drm_cdm')}
        values.update({'creator_mode': FakeVar('only'), 'date_mode': FakeVar('All dates'),
                       'days': FakeVar('30'), 'scan_active': FakeVar(True),
                       'output_dir': FakeVar('/tmp/ofdl-ui-test'), 'drm_enabled': FakeVar(True),
                       'drm_cdm': FakeVar(''), 'profiles_text': FakeText('creator'),
                       'flags': {name: FakeVar(name in ('posts', 'stories', 'messages',
                                                        'archived', 'purchased', 'photos',
                                                        'videos', 'audio', 'subfolders'))
                                 for name in ('photos', 'videos', 'audio', 'albums',
                                              'subfolders', 'previews', *CATEGORIES)}})
        values.update(overrides)
        stub = SimpleNamespace(**values)
        stub.live_tab = SimpleNamespace(preference_values=lambda: {})
        stub._persistable_proxy = lambda: ''
        stub._option_errors = lambda *args: None
        return stub

    def test_get_options_carries_the_drm_settings(self):
        options = App.get_options(self.stub_app(), True)
        self.assertTrue(options.drm)
        self.assertEqual(options.drm_cdm, '')

    def test_get_options_carries_a_custom_cdm_path(self):
        options = App.get_options(self.stub_app(drm_cdm=FakeVar(f' {drm.BUNDLED_CDM} ')), True)
        self.assertEqual(options.drm_cdm, str(drm.BUNDLED_CDM))

    def test_preference_values_include_the_drm_settings(self):
        app = self.stub_app(drm_enabled=FakeVar(False), drm_cdm=FakeVar('/tmp/my.wvd'))
        values = App._preference_values(app)
        self.assertIs(values['drm'], False)
        self.assertEqual(values['drm_cdm'], '/tmp/my.wvd')


@unittest.skipUnless(getattr(drm, 'HAVE_PYWIDEVINE', False), 'pywidevine is not installed')
class DrmEnvironmentTests(unittest.TestCase):
    def test_bundled_device_loads_without_a_path(self):
        device = drm.load_device('')
        self.assertIsNotNone(device)

    def test_missing_cdm_file_is_reported(self):
        with self.assertRaises(AppError):
            drm.load_device('/nonexistent/path/device.wvd')

    def test_unreadable_cdm_file_is_reported(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'broken.wvd'
            path.write_text('not a device file')
            with self.assertRaises(AppError):
                drm.load_device(str(path))

    def test_missing_pywidevine_is_reported(self):
        with patch.object(drm, 'HAVE_PYWIDEVINE', False):
            with self.assertRaisesRegex(AppError, 'pywidevine'):
                drm.load_device('')

    def test_prepare_reports_a_missing_ffmpeg(self):
        with patch.object(drm.shutil, 'which', lambda name: None):
            with self.assertRaisesRegex(AppError, 'FFmpeg'):
                drm.prepare('')


class DegradationClient:
    """Minimal client whose single subscription has one DRM video post."""

    def __init__(self):
        self.lookups = []
        self.auth = Credentials('123', 'TestBrowser/1.0', 'test-bc', 'test-session')

    def user(self, name):
        self.lookups.append(name)
        return {'id': 123 if name == 'me' else 42, 'username': name}

    def paginate(self, endpoint, kind, **kwargs):
        if kind == 'subscriptions':
            yield {'username': 'alpha'}
        elif kind == 'posts':
            yield {'id': 1, 'postedAt': '2026-10-01T00:00:00Z',
                   'media': [{'id': 9, 'type': 'video', 'canView': True,
                              'files': {'full': {'url': None},
                                        'drm': {'manifest': {'dash': 'https://cdn2.onlyfans.com/dash/x/y.mpd?Tag=2'},
                                                'signature': {'dash': dict(SIG)}}}}]}


@unittest.skipUnless(getattr(drm, 'HAVE_PYWIDEVINE', False), 'pywidevine is not installed')
class DrmPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / 'not-created'

    def options(self, **changes):
        values = dict(output_dir=self.output, profiles=[], categories=('posts',),
                      photos=False, videos=True, audio=False, albums=False,
                      all_subscriptions=True, dry_run=True, drm=True)
        values.update(changes)
        return Options(**values)

    def events(self):
        collected = []
        return collected, lambda kind, value: collected.append((kind, value))

    def messages(self, collected):
        return ' '.join(value for kind, value in collected if kind == 'log')

    def test_broken_environment_counts_drm_videos_as_skipped(self):
        client = DegradationClient()
        collected, emit = self.events()
        with patch.object(drm.shutil, 'which', lambda name: None):
            summary = run_downloads(client, self.options(), Control(), emit=emit)
        self.assertEqual(summary.planned, 0)
        self.assertEqual(summary.drm, 1)
        self.assertEqual(summary.errors, 0)
        self.assertIn('DRM videos will be skipped', self.messages(collected))
        self.assertIn('FFmpeg', self.messages(collected))

    def test_healthy_environment_plans_the_drm_video(self):
        client = DegradationClient()
        collected, emit = self.events()
        summary = run_downloads(client, self.options(), Control(), emit=emit)
        self.assertEqual(summary.planned, 1)
        self.assertEqual(summary.drm, 0)
        self.assertIn('DRM videos will be decrypted locally', self.messages(collected))
        self.assertIn('bundled device', self.messages(collected))

    def test_disabled_drm_never_checks_the_environment(self):
        client = DegradationClient()
        collected, emit = self.events()
        with patch.object(drm.shutil, 'which', lambda name: None):
            summary = run_downloads(client, self.options(drm=False), Control(), emit=emit)
        self.assertEqual(summary.drm, 1)
        self.assertNotIn('DRM videos will be skipped', self.messages(collected))


if __name__ == '__main__':
    unittest.main()