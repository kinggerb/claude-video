"""Public YouTube page fallback: metadata, captions, storyboard preview frames."""
from __future__ import annotations

import http.client
import json
import subprocess
import sys
from pathlib import Path

import pytest

import download
import frames
import watch

VID = 'zrU44KtEfpU'
STORYBOARD_SPEC = (
    'https://i.ytimg.com/sb/zrU44KtEfpU/storyboard3_L$L/$N.jpg?sqp=abc|'
    '48#27#100#10#10#0#default#rs$low|'
    '25#45#47#10#10#1000#M$M#rs$mid|'
    '50#90#47#5#5#1000#M$M#rs$high|'
    '101#180#47#3#3#1000#M$M#rs$best'
)


def _response(video_id=VID, *, ok=True, title='How American Soldiers Tricked The British', author='Zack D. Films',
              duration='46', spec=STORYBOARD_SPEC, captions=None):
    return {
        'playabilityStatus': {'status': 'OK' if ok else 'LOGIN_REQUIRED'},
        'videoDetails': {'videoId': video_id, 'title': title, 'author': author, 'lengthSeconds': duration} if ok else {},
        'storyboards': {'playerStoryboardSpecRenderer': {'spec': spec}} if ok else {},
        'captions': {'playerCaptionsTracklistRenderer': {'captionTracks': captions or []}},
    }


def _page(obj, *, window=False):
    assignment = (f'window["ytInitialPlayerResponse"] = {json.dumps(obj)};' if window
                  else f'var ytInitialPlayerResponse = {json.dumps(obj)};')
    return f'<html><script>{assignment}</script></html>'


@pytest.mark.parametrize('url,expected', [
    ('https://youtube.com/shorts/zrU44KtEfpU?is=abc', VID),
    ('https://www.youtube.com/watch?v=zrU44KtEfpU&t=10', VID),
    ('https://youtu.be/zrU44KtEfpU?si=x', VID),
    ('https://m.youtube.com/live/zrU44KtEfpU', VID),
    ('https://www.youtube.com/embed/zrU44KtEfpU', VID),
    ('https://www.youtube.com/@channel', None),
    ('https://www.youtube.com/watch?v=short', None),
    ('https://example.com/shorts/zrU44KtEfpU', None),
])
def test_youtube_video_id(url, expected):
    assert download.youtube_video_id(url) == expected


def test_parse_player_response_requires_exact_video_and_ok_status():
    other = _page(_response('dQw4w9WgXcQ'))
    target = _page(_response(), window=True)
    assert download.parse_youtube_player_response(other + target, VID)['videoDetails']['videoId'] == VID
    assert download.parse_youtube_player_response(_page(_response(ok=False)), VID) is None
    assert download.parse_youtube_player_response(_page(_response('dQw4w9WgXcQ')), VID) is None


def test_parse_storyboard_spec_picks_highest_timed_level():
    storyboard = download.parse_storyboard_spec(STORYBOARD_SPEC)
    level = storyboard['level']
    assert (level['level'], level['width'], level['height'], level['frame_count'], level['interval_ms']) == (3, 101, 180, 47, 1000)
    assert download.youtube_storyboard_url(storyboard, 0) == (
        'https://i.ytimg.com/sb/zrU44KtEfpU/storyboard3_L3/M0.jpg?sqp=abc&sigh=rs$best')
    assert download.parse_storyboard_spec('https://evil.example/sb/x|1#1#1#1#1#1000#M$M#rs$x') is None
    assert download.parse_storyboard_spec('https://i.ytimg.com/sb/x|48#27#100#10#10#0#default#rs$x') is None


def test_storyboard_sheet_rejects_foreign_host():
    with pytest.raises(SystemExit, match='i.ytimg.com'):
        download.fetch_youtube_storyboard_sheet('https://example.com/sheet.jpg')


def test_js_runtime_args_use_installed_deno_and_node(monkeypatch):
    monkeypatch.setattr(download.shutil, 'which', lambda name: f'/bin/{name}' if name == 'node' else None)
    assert download.js_runtime_args() == ['--js-runtimes', 'node']
    monkeypatch.setattr(download.shutil, 'which', lambda name: f'/bin/{name}' if name in ('deno', 'node') else None)
    assert download.js_runtime_args() == ['--js-runtimes', 'deno', '--js-runtimes', 'node']
    monkeypatch.setattr(download.shutil, 'which', lambda name: None)
    assert download.js_runtime_args() == []


class _FakeResponse:
    def __init__(self, data):
        self.data = data
    def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False


class _FakeOpener:
    def __init__(self, data=None, exc=None):
        self.data, self.exc = data, exc
    def open(self, request, timeout=None):
        if self.exc:
            raise self.exc
        return _FakeResponse(self.data)


def test_url_read_catches_http_exceptions_and_enforces_size_limit():
    with pytest.raises(SystemExit, match='YouTube preview request failed'):
        download._url_read('https://www.youtube.com/', opener=_FakeOpener(exc=http.client.IncompleteRead(b'par', 3)))
    with pytest.raises(SystemExit, match='size limit'):
        download._url_read('https://www.youtube.com/', opener=_FakeOpener(data=b'123456'), limit=5)
    assert download._url_read('https://www.youtube.com/', opener=_FakeOpener(data=b'12345'), limit=5) == b'12345'


def test_bot_check_hint_beats_javascript_warning(monkeypatch):
    message = ('WARNING: No supported JavaScript runtime could be found\n'
               "ERROR: Sign in to confirm you're not a bot")
    result = download.network_diagnostic(message)
    assert '--engine gemini' in result and 'Deno/EJS' not in result


def test_fetch_youtube_preview_uses_fallback_page_and_captions(monkeypatch, tmp_path):
    caption_url = 'https://www.youtube.com/api/timedtext?v=abc&lang=en'
    ok_page = _page(_response(captions=[{'baseUrl': caption_url, 'languageCode': 'en'}])).encode()
    pages = {
        f'https://www.youtube.com/watch?v={VID}': _page(_response(ok=False)).encode(),
        f'https://www.youtube.com/shorts/{VID}': ok_page,
        caption_url + '&fmt=vtt': b'WEBVTT\n\n00:00.000 --> 00:01.000\nhello\n',
    }
    requested = []

    def fake_read(url, **kwargs):
        requested.append(url)
        return pages[url]

    monkeypatch.setattr(download, '_url_read', fake_read)
    preview = download.fetch_youtube_preview(f'https://www.youtube.com/shorts/{VID}', tmp_path / 'run')
    assert preview['page_url'] == f'https://www.youtube.com/shorts/{VID}'
    assert preview['info']['title'] == 'How American Soldiers Tricked The British'
    assert preview['info']['uploader'] == 'Zack D. Films' and preview['info']['duration'] == 46.0
    assert preview['storyboard']['level']['width'] == 101
    assert preview['caption_track']['language'] == 'en' and preview['caption_track']['kind'] == 'manual'
    assert Path(preview['subtitle_path']).read_text(encoding='utf-8').startswith('WEBVTT')
    assert caption_url + '&fmt=vtt' in requested


def test_fetch_youtube_preview_empty_caption_track_and_oembed_fallback(monkeypatch, tmp_path):
    caption_url = 'https://www.youtube.com/api/timedtext?v=abc&lang=en'
    ok_page = _page(_response(captions=[{'baseUrl': caption_url, 'languageCode': 'en'}])).encode()
    responses = {
        f'https://www.youtube.com/watch?v={VID}': ok_page,
        caption_url + '&fmt=vtt': b'',
    }
    monkeypatch.setattr(download, '_url_read', lambda url, **kwargs: responses[url])
    preview = download.fetch_youtube_preview(f'https://youtu.be/{VID}', tmp_path / 'run')
    assert preview['subtitle_path'] is None and preview['storyboard'] is not None

    oembed = json.dumps({'title': 'Blocked title', 'author_name': 'Blocked author'}).encode()
    def blocked(url, **kwargs):
        if '/oembed' in url:
            return oembed
        return _page(_response(ok=False)).encode()
    monkeypatch.setattr(download, '_url_read', blocked)
    preview = download.fetch_youtube_preview(f'https://youtu.be/{VID}', tmp_path / 'run')
    assert preview['storyboard'] is None and preview['error']
    assert preview['info']['title'] == 'Blocked title' and preview['info']['uploader'] == 'Blocked author'


@pytest.fixture(scope='module')
def storyboard_sheet(tmp_path_factory):
    path = tmp_path_factory.mktemp('storyboard') / 'sheet.jpg'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi',
                    '-i', 'testsrc2=s=60x40:r=1:d=9', '-vf', 'tile=3x3', '-frames:v', '1', str(path)], check=True)
    return path.read_bytes()


def _storyboard(frame_count=9):
    return {'base_url': 'https://i.ytimg.com/sb/abc/storyboard3_L$L/$N.jpg?sqp=x',
            'level': {'level': 3, 'width': 60, 'height': 40, 'frame_count': frame_count,
                      'columns': 3, 'rows': 3, 'interval_ms': 1000, 'name': 'M$M', 'sigh': 'rs$sig'}}


def test_storyboard_extracts_caps_and_fetches_only_needed_sheets(storyboard_sheet, tmp_path):
    urls = []
    def fetch(url):
        urls.append(url)
        return storyboard_sheet
    out, cues, meta = frames.extract_storyboard(_storyboard(), tmp_path / 'f', fetch_sheet=fetch,
                                                max_frames=4, duration_seconds=9)
    assert urls == ['https://i.ytimg.com/sb/abc/storyboard3_L3/M0.jpg?sqp=x&sigh=rs$sig']
    assert cues == [] and meta['engine'] == 'youtube-storyboard' and meta['fallback'] is True
    assert meta['selected_count'] == 4 and meta['candidate_count'] == 9
    assert meta['tile_width'] == 60 and meta['tile_height'] == 40 and meta['interval_seconds'] == 1.0
    assert [f['timestamp_seconds'] for f in out] == [0.0, 3.0, 5.0, 8.0]
    assert all(Path(f['path']).is_file() and f['reason'] == 'storyboard' for f in out)
    assert [f['index'] for f in out] == [0, 1, 2, 3]


def test_storyboard_range_duration_and_cues(storyboard_sheet, tmp_path):
    fetch = lambda url: storyboard_sheet
    out, _, _ = frames.extract_storyboard(_storyboard(), tmp_path / 'r', fetch_sheet=fetch,
                                          start_seconds=2, end_seconds=5, duration_seconds=9)
    assert [f['timestamp_seconds'] for f in out] == [2.0, 3.0, 4.0]
    frames_out, cues, meta = frames.extract_storyboard(
        _storyboard(), tmp_path / 'c', fetch_sheet=fetch, max_frames=None,
        timestamps=[0.2, 6.8, 20], only_timestamps=True, duration_seconds=9)
    assert frames_out == [] and len(cues) == 2 and meta['dropped_out_of_window'] == 1
    assert [c['requested_timestamp_seconds'] for c in cues] == [0.2, 6.8]
    assert [c['timestamp_seconds'] for c in cues] == [0.0, 7.0]
    assert all(c['reason'] == 'transcript-cue' for c in cues)


def test_storyboard_multi_sheet_and_invalid_data(storyboard_sheet, tmp_path):
    urls = []
    def fetch(url):
        urls.append(url)
        return storyboard_sheet
    out, _, _ = frames.extract_storyboard(_storyboard(frame_count=10), tmp_path / 'm', fetch_sheet=fetch,
                                          max_frames=None, dedup=False)
    assert len(out) == 10 and len(urls) == 2
    assert urls[1].endswith('/M1.jpg?sqp=x&sigh=rs$sig')
    bad = _storyboard()
    bad['base_url'] = 'https://example.com/sheet.jpg'
    with pytest.raises(SystemExit, match='invalid'):
        frames.extract_storyboard(bad, tmp_path / 'bad', fetch_sheet=fetch)


def test_watch_uses_storyboard_preview_when_ytdlp_is_blocked(monkeypatch, tmp_path, storyboard_sheet, capsys):
    monkeypatch.setattr(watch, 'fetch_captions', lambda *a, **k: {'errors': ['yt-dlp failed: bot check'], 'info': {}})
    def blocked(*a, **k):
        raise SystemExit('yt-dlp failed: sign in')
    monkeypatch.setattr(watch, 'download', blocked)
    monkeypatch.setattr(watch, 'fetch_youtube_preview', lambda *a, **k: {
        'info': {'title': 'Blocked short', 'uploader': 'Blocked author', 'duration': 9.0},
        'storyboard': _storyboard(), 'caption_track': None, 'subtitle_path': None, 'error': None})
    monkeypatch.setattr(watch, 'fetch_youtube_storyboard_sheet', lambda url: storyboard_sheet)
    out_dir = tmp_path / 'out'
    monkeypatch.setattr(sys, 'argv', ['watch', f'https://www.youtube.com/shorts/{VID}',
                                      '--detail', 'balanced', '--out-dir', str(out_dir)])
    assert watch.main() == 0
    out = capsys.readouterr().out
    assert '**Result:** partial evidence' in out
    assert '**Title:** Blocked short' in out and '**Uploader:** Blocked author' in out
    assert '**Preview fallback:** YouTube storyboard tiles 60x40' in out
    assert 'youtube-storyboard fallback' in out and 'reason=storyboard' in out
    assert '**Transcript:** unavailable: storyboard preview has no audio' in out
    assert 'Preview only:' in out and 'frame_0000.jpg' in out
    assert list(out_dir.glob('watch-*/frames/frame_*.jpg'))


def test_watch_preview_pins_cue_timestamps_with_detail_frames(monkeypatch, tmp_path, storyboard_sheet, capsys):
    monkeypatch.setattr(watch, 'fetch_captions', lambda *a, **k: {'errors': ['yt-dlp failed: bot check'], 'info': {}})
    def blocked(*a, **k):
        raise SystemExit('yt-dlp failed: sign in')
    monkeypatch.setattr(watch, 'download', blocked)
    monkeypatch.setattr(watch, 'fetch_youtube_preview', lambda *a, **k: {
        'info': {'title': 'Blocked short', 'uploader': 'Blocked author', 'duration': 9.0},
        'storyboard': _storyboard(), 'caption_track': None, 'subtitle_path': None, 'error': None})
    monkeypatch.setattr(watch, 'fetch_youtube_storyboard_sheet', lambda url: storyboard_sheet)
    out_dir = tmp_path / 'out'
    monkeypatch.setattr(sys, 'argv', ['watch', f'https://www.youtube.com/shorts/{VID}', '--detail', 'balanced',
                                      '--timestamps', '0.2,6.8', '--no-dedup', '--out-dir', str(out_dir)])
    assert watch.main() == 0
    out = capsys.readouterr().out
    assert '**Cue frames:** 2' in out
    assert 'reason=transcript-cue' in out and 'reason=storyboard' in out
    assert out.count('reason=transcript-cue') == 2 and out.count('reason=storyboard') == 9
    assert 'approximate storyboard grid time' in out
    frames_dir = next(out_dir.glob('watch-*/frames'))
    assert len(list(frames_dir.glob('frame_*.jpg'))) == 9
    assert len(list(frames_dir.glob('cue_*.jpg'))) == 2


def test_watch_uses_preview_captions_in_transcript(monkeypatch, tmp_path, capsys):
    captions = tmp_path / 'preview.vtt'
    captions.write_text('WEBVTT\n\n00:00.000 --> 00:01.000\nhello from captions\n', encoding='utf-8')
    monkeypatch.setattr(watch, 'fetch_captions', lambda *a, **k: {'errors': ['yt-dlp failed: bot check'], 'info': {}})
    def blocked(*a, **k):
        raise SystemExit('yt-dlp failed: sign in')
    monkeypatch.setattr(watch, 'download', blocked)
    monkeypatch.setattr(watch, 'fetch_youtube_preview', lambda *a, **k: {
        'info': {'title': 'Blocked short', 'uploader': 'Blocked author', 'duration': 9.0},
        'storyboard': None, 'caption_track': {'language': 'en', 'kind': 'manual', 'provenance': 'unknown'},
        'subtitle_path': str(captions), 'error': None})
    monkeypatch.setattr(sys, 'argv', ['watch', f'https://youtu.be/{VID}', '--detail', 'balanced',
                                      '--out-dir', str(tmp_path / 'out')])
    assert watch.main() == 0
    out = capsys.readouterr().out
    assert '**Result:** partial evidence' in out
    assert 'hello from captions' in out and 'via captions (en, manual, unknown)' in out
    assert '**Transcript:** 1 segments' in out and '_No frames extracted._' in out


def test_watch_reports_metadata_only_when_preview_has_no_storyboard(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(watch, 'fetch_captions', lambda *a, **k: {'errors': ['yt-dlp failed: bot check'], 'info': {}})
    def blocked(*a, **k):
        raise SystemExit('yt-dlp failed: sign in')
    monkeypatch.setattr(watch, 'download', blocked)
    monkeypatch.setattr(watch, 'fetch_youtube_preview', lambda *a, **k: {
        'info': {'title': 'Blocked short', 'uploader': 'Blocked author', 'duration': None},
        'storyboard': None, 'caption_track': None, 'subtitle_path': None,
        'error': 'the public page did not include playable data for this video'})
    monkeypatch.setattr(sys, 'argv', ['watch', f'https://youtu.be/{VID}', '--detail', 'balanced'])
    assert watch.main() == 1
    out = capsys.readouterr().out
    assert '**Result:** unavailable evidence' in out and '**Title:** Blocked short' in out
    assert 'YouTube preview unavailable' in out
    assert '## Frames\n\n_No frames extracted._' in out
