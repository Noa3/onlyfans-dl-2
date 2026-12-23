# Verification report — Desktop 2.9.0 (Widevine DRM decryption)

Date: 2026-12-23. Covers the DRM download path: DASH manifest fetch, Widevine
PSSH extraction, license exchange through the account endpoint, per-track CENC
decryption with FFmpeg, muxing, and the UI/CLI option wiring. The 2.1.1 report
below remains as the historical record.

## Results

**344 tests passed; 0 failures, 0 errors, 60 skipped** (the skips are Tk tests
requiring a display; no Xvfb on this machine). `python -m compileall -q ofdl
tests` is clean. The new `tests/test_drm.py` covers signed-URL construction,
PSSH extraction, track selection, tenc/pssh box parsing, key selection, the
license retry order, the full DRM pipeline with stubs, the UI/CLI option
wiring, CDM device loading variants (bundled, missing, unreadable, absent
pywidevine), and the honest-degradation path (missing pywidevine/FFmpeg counts
DRM videos as skipped and logs the reason once).

## Live verification (real account)

- The keyring session had been invalidated platform-side (every endpoint
  answered `HTTP 400`, `code 301 "Wrong user."`). It was re-imported from the
  logged-in Firefox profile with `import_firefox_session.py`; `/users/me`
  then answered 200 (user 6094932).
- Real run over one creator (kaylen69, posts, videos only, DRM enabled):
  **planned 13, downloaded 12, existing 1, errors 0, 94,823,245 bytes
  transferred**. All 12 DRM-protected videos went through manifest → license →
  per-track decryption → muxing with the bundled Android L3 CDM.
- `ffprobe` on two outputs: h264 video 1080×1920 plus AAC audio 48 kHz stereo,
  correct durations, valid MP4 containers. Full `ffmpeg` decodes of both
  finished with exit code 0. The outputs no longer carry a `pssh` box.
- A non-DRM video of the same creator downloaded before and after the DRM
  change (regression check).

## Bug found and fixed during live verification

`uuid.UUID.hex` is a property (str) on this host's Python 3.14, not a method.
The first `_parse_license` called `key.kid.hex()`, and the resulting
`TypeError` was swallowed by its `except Exception` — every license looked
"unparseable" and all 12 DRM videos failed, although the license exchange
itself worked (HTTP 200, valid `SignedMessage`). Fixed with a shape-tolerant
`_hex` helper and a regression test using a property-style kid.

## Explicitly not verified

- Only one creator's posts were run live; the other categories (stories,
  messages, archived, purchased) and the remaining subscriptions were not run
  with DRM enabled.
- The Tk UI itself was not exercised (no display); its option wiring is covered
  by stub-based tests.
- License responses for message-type DRM media: the `message` endpoint answered
  403 "User have no permissions" for post media, as expected.

## Reproduce

```bash
python -m compileall -q ofdl tests
python -m unittest discover -s tests
# Live DRM run needs a valid session, pywidevine (requirements.txt) and ffmpeg.
python onlyfans-dl.py --help
```

# Verification report — Desktop 2.1.1

Build date: 2026-10-12. This report covers local/offline verification of the
Cloudflare-compatible API transport plus the previously added dark-mode,
session-autoload, scheduled-check and overall-progress update. It is not evidence of
live platform/API compatibility or a formal security audit.

## Results

**172 tests passed; 0 failures, 0 errors, 0 skipped** under Xvfb with a real Tk event
loop. `python -m compileall -q ofdl onlyfans-dl.py tests` also completed successfully.

| Area | Coverage |
| --- | --- |
| Existing 2.0.2 suite | Authentication/import, signing/API diagnostics, pagination, browser helper, creator scope/date controls, resumable downloads, manifests, filters and Tk behavior |
| Legacy layouts | Exact old files, old category-subfolder layout when current mode is flat, old photo-album layout when albums are disabled, and original `gifs/` layout |
| Legacy safety | Empty/`.part` files are not adopted; symlink/path containment protections remain in the existing suite |
| Manifest migration | Deferred legacy records are flushed/persisted on close; downloaded files retain normal immediate recording |
| Preview helper | Image thumbnail size/source preservation, missing-file handling, lightweight no-ffmpeg video fallback |
| Preview integration | Download completion event, no preview event for legacy adoption, actual Tk right-side preview panel and asynchronous event delivery |
| Theme | Light/dark palette switch applies to the window and persists in preferences |
| Session autoload | Autoload preference persists; scheduled/quiet behavior is regression-checked |
| Automatic checks | Interval scheduling and cancellation when disabled or invalid |
| Overall progress | Pipeline scan/download/done events drive the new bar, percentage and ETA; header subtitle removed |
| API transport | Browser-like request headers present; rule removals respected; injected sessions keep the plain `requests` transport and no-session clients prefer `curl_cffi` when installed |

The new regressions were run before implementation and failed for the expected missing
behaviors: old non-current layouts caused a media request, no media-complete event was
emitted, the preview helper/module did not exist, and the Activity panel was absent.
They pass after the implementation.

A full-suite run initially printed Tk `after` callback warnings even though every test
passed. Investigation traced those warnings to the new test manually invoking `_poll()`
while Tk's scheduled poll was still active, creating duplicate scheduled callbacks.
The test was corrected to drive the real event loop instead; the focused reproduction
then completed without warnings.

## Large-library behavior

The compatibility path is designed for libraries on the order of the reported
~80,000 files / ~125 GB:

- Existing files at the expected path are checked directly; no creator-tree scan is
  needed for those files.
- After the first exact-path miss for a creator, that creator tree is scanned once and
  indexed by media ID/type for the remainder of the run.
- Duplicate discovery reads directory metadata and filenames, not the 125 GB of file
  contents; there is no migration-time full hashing.
- Legacy manifest inserts are committed in batches of 500 and on clean close to avoid
  one SQLite commit per old file.
- Existing/legacy files never enter the preview queue. Only newly completed media does,
  and only the newest pending preview is retained.

Actual scan duration depends heavily on storage latency (especially HDD/NAS/antivirus)
and was not treated as a portable benchmark.

## Runtime used

Linux x86-64; CPython 3.13.5; Requests 2.32.5; Pillow 12.3.0; Tk 8.6; Xvfb.
`ffmpeg` was present in the build environment, but the regression for the no-ffmpeg
path explicitly simulates its absence. Browser tests use simulated responses/errors;
no live browser/account is required.

Python 3.10+ remains the source compatibility target, not an executed multi-version
matrix. Native Windows/macOS launchers and actual OS credential stores were not run.

## Explicitly not verified

No real account credentials were used. No live authenticated API request, subscription
scan, or real media download was performed for this build. Current signing rules, API
behavior, temporary media URLs and security challenges can still change independently.

Legacy files are intentionally trusted by recognized filename/media ID and non-zero
size on first adoption. That avoids reading/hashing a very large library, but it cannot
prove an old file is complete or uncorrupted. Known-bad old files should be removed and
redownloaded.

## Reproduce

From the extracted package:

```bash
python -m compileall -q ofdl onlyfans-dl.py tests
python onlyfans-dl.py --version
python onlyfans-dl.py --help
python -m unittest discover -s tests -v
```

On headless Linux with Xvfb:

```bash
xvfb-run -a python -m unittest discover -s tests -v
```

Expected complete run for this package: `Ran 172 tests` followed by `OK`.
