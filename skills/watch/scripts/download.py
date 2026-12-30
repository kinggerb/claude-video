#!/usr/bin/env python3
"""Bounded captions and isolated per-run media downloads through yt-dlp.

Also provides an anonymous public YouTube page fallback (metadata, caption
tracks, and storyboard preview images) for networks where yt-dlp is refused.
"""
from __future__ import annotations

import http.client
import http.cookiejar
import json
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from runtime import configure_stdio, diagnostic, run_text

VIDEO_EXTS = {'.mp4', '.mkv', '.webm', '.mov', '.m4v', '.avi', '.flv', '.wmv'}
BROWSER_UA = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0 Safari/537.36')
YOUTUBE_HOSTS = {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'}
YOUTUBE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
PLAYER_RESPONSE_RE = re.compile(r'ytInitialPlayerResponse["\']?\]?\s*=\s*')
MAX_PAGE_BYTES = 8_000_000
MAX_SHEET_BYTES = 10_000_000
MAX_CAPTION_BYTES = 5_000_000


def is_url(source: str) -> bool:
    parsed = urlparse(source)
    return not source.startswith('-') and parsed.scheme in ('http', 'https') and bool(parsed.netloc)


def youtube_video_id(source: str) -> str | None:
    """Extract an 11-character video ID from a standard YouTube URL."""
    try:
        parsed = urlparse(source or '')
    except ValueError:
        return None
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in ('http', 'https') or host not in YOUTUBE_HOSTS:
        return None
    if host == 'youtu.be':
        candidate = parsed.path.strip('/').split('/')[0]
    elif parsed.path.rstrip('/') == '/watch':
        candidate = (urllib.parse.parse_qs(parsed.query).get('v') or [''])[0]
    else:
        match = re.match(r'^/(?:shorts|live|embed|v)/([^/?#]+)', parsed.path)
        candidate = match.group(1) if match else ''
    return candidate if YOUTUBE_ID_RE.fullmatch(candidate) else None


def resolve_local(path: str) -> dict:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise SystemExit(f'File not found: {p}')
    return {'video_path': str(p), 'subtitle_path': None, 'info': {'title': p.name, 'url': str(p)}, 'downloaded': False}


def auth_args(cookies_file=None, cookies_from_browser=None) -> list[str]:
    if cookies_file and cookies_from_browser:
        raise SystemExit('Choose either --cookies or --cookies-from-browser, not both.')
    if cookies_from_browser:
        return ['--no-cookies', '--cookies-from-browser', cookies_from_browser]
    if cookies_file:
        return ['--no-cookies-from-browser', '--cookies', str(Path(cookies_file).expanduser().resolve())]
    return []


def js_runtime_args() -> list[str]:
    """Let yt-dlp use installed JS runtimes. Deno is its default; Node needs opt-in."""
    args: list[str] = []
    for runtime in ('deno', 'node'):
        if shutil.which(runtime):
            args += ['--js-runtimes', runtime]
    return args


def _common(directory: Path, auth: list[str]) -> list[str]:
    # Escape literal percent signs in the directory, while retaining template fields.
    prefix = str(directory.resolve()).replace('%', '%%')
    return ['yt-dlp', '--no-playlist', '--no-simulate', *js_runtime_args(), *auth,
            '-o', f'{prefix}/video.%(ext)s',
            '-o', f'subtitle:{prefix}/video.%(ext)s',
            '-o', f'infojson:{prefix}/video.%(ext)s']


def network_diagnostic(stderr: str) -> str:
    detail = diagnostic(stderr)
    lower = detail.lower()
    # Fatal access errors take priority over advisory warnings such as a missing JS runtime.
    if any(s in lower for s in ('sign in', 'login required', 'authentication required', 'confirm you’re not a bot', "confirm you're not a bot")):
        hint = ('This source requires authentication or blocks this network (YouTube bot check on cloud/remote IPs). '
                'Upload the file, use --engine gemini with GEMINI_API_KEY, or on your own computer try an '
                'explicit cookie option.')
    elif '429' in lower or 'too many requests' in lower:
        hint = 'The service is rate limiting requests; wait before trying again.'
    elif re.search(r'\b403\b', lower) or 'forbidden' in lower:
        # Only the latest yt-dlp is supported; sites routinely break older releases with 403s.
        hint = 'No generic fix for a 403; update yt-dlp to its latest release and retry once.'
    elif any(s in lower for s in ('egress denied', 'not in the allowlist', 'blocked by network policy')):
        hint = 'This environment blocks the destination; check its network settings or use an accessible local file.'
    elif any(s in lower for s in ('certificate_verify_failed', 'certificate verify failed', 'unable to get local issuer certificate')):
        hint = 'Check your trusted CA configuration; keep TLS verification enabled.'
    elif any(s in lower for s in ('javascript runtime', 'js runtime', 'ejs', 'challenge solver')):
        hint = 'Update yt-dlp with its owning package manager and check Deno/EJS using setup.py --json.'
    else:
        hint = 'Check the original error and update the owning yt-dlp package if needed.'
    return f'{detail}\n{hint}'


def _run(cmd: list[str]):
    result = run_text(cmd)
    if result.returncode != 0:
        raise SystemExit(f'yt-dlp failed (exit {result.returncode}): {network_diagnostic(result.stderr)}')
    return result


def _new_run(out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix='run-', dir=out_dir)).resolve()


def _read_metadata(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict) or raw.get('_type') in ('playlist', 'multi_video') or 'entries' in raw:
            raise ValueError('expected one video, not a playlist')
        return raw
    except (OSError, ValueError) as exc:
        raise SystemExit(f'yt-dlp metadata unavailable or invalid: {type(exc).__name__}') from None


def _summary(raw: dict, url: str) -> dict:
    return {'title': raw.get('title'), 'uploader': raw.get('uploader') or raw.get('channel'),
            'duration': raw.get('duration'), 'url': raw.get('webpage_url') or url}


def select_caption(info: dict, language: str = 'auto') -> dict | None:
    """Select at most one track and keep provenance separate from yt-dlp's clean JSON."""
    manual = {k: v for k, v in (info.get('subtitles') or {}).items() if v and k != 'live_chat'}
    automatic = {k: v for k, v in (info.get('automatic_captions') or {}).items() if v and k != 'live_chat'}
    youtube = str(info.get('extractor_key') or info.get('extractor') or '').lower().startswith('youtube')
    originals = sorted(k for k in automatic if youtube and k.endswith('-orig'))
    original = originals[0][:-5] if len(originals) == 1 else None
    target = language if language != 'auto' else original or info.get('language')
    def matches(key):
        base = key.removesuffix('-orig')
        if language != 'auto':
            return key == target or base == target or ('-' not in language and base.split('-')[0] == target)
        return target and (base == target or base.split('-')[0] == str(target).split('-')[0])
    def english_first(key):  # Unknown source language: prefer English over alphabetical order.
        return key.removesuffix('-orig').split('-')[0] != 'en', key
    for kind, tracks in (('manual', manual), ('automatic', automatic)):
        keys = sorted(tracks, key=english_first)
        if target:
            keys = sorted((k for k in keys if matches(k)), key=lambda k: (k != target, k != f'{target}-orig', k))
        if keys:
            key = keys[0]
            # Auto mode must prefer original ASR to translated/dubbed metadata.
            if kind == 'automatic' and language == 'auto' and originals:
                key = originals[0]
            base = key.removesuffix('-orig')
            provenance = 'original' if original and base.split('-')[0] == original.split('-')[0] else 'unknown'
            if language != 'auto' and original and base.split('-')[0] != original.split('-')[0]:
                provenance = 'requested translation'
            return {'key': key, 'language': base, 'kind': kind, 'provenance': provenance}
    # Unknown language evidence: select one available track, visibly labeled unknown.
    if language == 'auto':
        for kind, tracks in (('manual', manual), ('automatic', automatic)):
            if tracks:
                key = min(tracks, key=english_first)
                return {'key': key, 'language': key.removesuffix('-orig'), 'kind': kind, 'provenance': 'unknown'}
    return None


def fetch_captions(url: str, out_dir: Path, *, sub_lang='auto', cookies_file=None, cookies_from_browser=None) -> dict:
    auth = auth_args(cookies_file, cookies_from_browser)
    run = _new_run(out_dir)
    info_path = run / 'video.info.json'
    result = {'video_path': None, 'subtitle_path': None, 'info': {'url': url}, 'downloaded': False,
              'run_dir': str(run), 'info_path': None, 'caption_track': None, 'errors': []}
    try:
        _run([*_common(run, auth), '--skip-download', '--write-info-json', '--no-write-subs', '--no-write-auto-subs', '--', url])
        info = _read_metadata(info_path)
        result.update(info=_summary(info, url), info_path=str(info_path))
        track = select_caption(info, sub_lang)
        if not track:
            return result
        result['caption_track'] = track
        # --sub-langs accumulates across configs: explicitly clear inherited all.
        _run([*_common(run, auth), '--load-info-json', str(info_path), '--skip-download',
              '--no-write-info-json',
              '--write-subs' if track['kind'] == 'manual' else '--no-write-subs',
              '--write-auto-subs' if track['kind'] == 'automatic' else '--no-write-auto-subs',
              '--sub-langs', '-all,^' + re.escape(track['key']) + '$',
              '--sub-format', 'vtt/best', '--convert-subs', 'vtt'])
        subtitle = (run / f"video.{track['key']}.vtt").resolve()
        if not subtitle.is_relative_to(run) or not subtitle.is_file() or not subtitle.stat().st_size:
            raise SystemExit('yt-dlp did not produce the selected caption track.')
        result['subtitle_path'] = str(subtitle)
    except SystemExit as exc:
        result['errors'].append(str(exc))
        print(f'[watch] captions unavailable: {exc}', file=sys.stderr)
    return result


def download_url(url: str, out_dir: Path, audio_only: bool = False, *, context=None,
                 cookies_file=None, cookies_from_browser=None) -> dict:
    auth = auth_args(cookies_file, cookies_from_browser)
    context = context or {}
    run = Path(context['run_dir']) if context.get('run_dir') else _new_run(out_dir)
    record = run / 'final-path.jsonl'
    record.unlink(missing_ok=True)
    fmt = 'ba/bestaudio' if audio_only else 'bv*[height<=720]+ba/b[height<=720]/bv+ba/b'
    cmd = [*_common(run, auth), '-N', '8', '-f', fmt, '--merge-output-format', 'mp4',
           '--no-ignore-errors', '--no-write-subs', '--no-write-auto-subs', '--write-info-json',
           '--print-to-file', 'after_move:%(filepath)j', str(record).replace('%', '%%')]
    if context.get('info_path'):
        cmd += ['--load-info-json', context['info_path']]
    else:
        cmd += ['--', url]
    _run(cmd)
    try:
        lines = record.read_text(encoding='utf-8').splitlines()
        if len(lines) != 1:
            raise ValueError()
        value = json.loads(lines[0])
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError()
        video = Path(value).resolve()
        if (not video.is_relative_to(run.resolve()) or not video.is_file() or video.stat().st_size == 0
                or video.suffix in ('.part', '.ytdl', '.json', '.vtt') or re.search(r'\.f\d+\.', video.name)):
            raise ValueError()
    except (OSError, ValueError, TypeError):
        raise SystemExit('yt-dlp did not report one completed, nonempty media file inside this run directory.') from None
    info = context.get('info') or _summary(_read_metadata(run / 'video.info.json'), url)
    return {**context, 'video_path': str(video), 'subtitle_path': context.get('subtitle_path'),
            'info': info, 'downloaded': True, 'run_dir': str(run)}


def download(source: str, out_dir: Path, audio_only: bool = False, **kwargs) -> dict:
    return download_url(source, out_dir, audio_only, **kwargs) if is_url(source) else resolve_local(source)


# --- Public YouTube page fallback -------------------------------------------------

def _url_read(url: str, *, opener=None, timeout: float = 25.0, limit: int = MAX_PAGE_BYTES,
              headers: dict | None = None) -> bytes:
    """Read a public YouTube response with browser-like headers and a hard size cap."""
    request = urllib.request.Request(url, headers={
        'User-Agent': BROWSER_UA, 'Accept-Language': 'en-US,en;q=0.9', **(headers or {}),
    })
    try:
        with (opener.open if opener is not None else urllib.request.urlopen)(request, timeout=timeout) as response:
            data = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f'YouTube preview request failed: HTTP {exc.code}') from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        detail = getattr(exc, 'reason', None) or type(exc).__name__
        raise SystemExit(f'YouTube preview request failed: {diagnostic(str(detail), 160)}') from None
    if len(data) > limit:
        raise SystemExit('YouTube preview response exceeded the size limit.')
    return data


def _youtube_opener():
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def parse_youtube_player_response(html: str, video_id: str) -> dict | None:
    """Find a playable ytInitialPlayerResponse for this exact video ID."""
    matches = []
    for match in PLAYER_RESPONSE_RE.finditer(html):
        start = match.end()
        if start >= len(html) or html[start] != '{':
            continue
        try:
            value, _ = json.JSONDecoder().raw_decode(html, start)
        except ValueError:
            continue
        details = value.get('videoDetails') if isinstance(value, dict) else None
        if isinstance(details, dict) and details.get('videoId') == video_id:
            matches.append(value)
    return next((value for value in matches
                 if (value.get('playabilityStatus') or {}).get('status') == 'OK'), None)


def parse_storyboard_spec(spec: str) -> dict | None:
    """Pick the highest-resolution timed storyboard level from YouTube's spec string."""
    if not isinstance(spec, str) or '|' not in spec:
        return None
    parts = spec.split('|')
    base = urllib.parse.urljoin('https://i.ytimg.com/', parts[0] or '')
    parsed = urlparse(base)
    if parsed.scheme != 'https' or (parsed.hostname or '').lower() != 'i.ytimg.com':
        return None
    levels = []
    for index, raw in enumerate(parts[1:]):
        fields = raw.split('#')
        if len(fields) != 8:
            continue
        try:
            width, height, count, cols, rows, interval_ms = (int(v) for v in fields[:6])
        except ValueError:
            continue
        # The interval=0 level is a short hover preview, not a timed frame grid.
        if min(width, height, count, cols, rows) <= 0 or interval_ms <= 0:
            continue
        levels.append({'level': index, 'width': width, 'height': height, 'frame_count': count,
                       'columns': cols, 'rows': rows, 'interval_ms': interval_ms,
                       'name': fields[6], 'sigh': fields[7]})
    if not levels:
        return None
    best = max(levels, key=lambda lv: (lv['width'] * lv['height'], lv['width'], lv['frame_count']))
    return {'base_url': base, 'level': best}


def youtube_storyboard_url(storyboard: dict, sheet_index: int) -> str:
    level = storyboard['level']
    url = (storyboard['base_url']
           .replace('$L', str(level['level']))
           .replace('$N', str(level['name']))
           .replace('$M', str(sheet_index)))
    if '$' in url:
        raise SystemExit('Unsupported YouTube storyboard URL template.')
    return f"{url}&sigh={level['sigh']}"


def fetch_youtube_storyboard_sheet(url: str) -> bytes:
    parsed = urlparse(url)
    if parsed.scheme != 'https' or (parsed.hostname or '').lower() != 'i.ytimg.com':
        raise SystemExit('Refusing to fetch a storyboard from outside i.ytimg.com.')
    data = _url_read(url, timeout=30.0, limit=MAX_SHEET_BYTES)
    if not data:
        raise SystemExit('YouTube returned an empty storyboard image.')
    return data


def _youtube_oembed(video_id: str, opener, url: str) -> dict | None:
    oembed_url = ('https://www.youtube.com/oembed?format=json&url='
                  + urllib.parse.quote(f'https://www.youtube.com/watch?v={video_id}', safe=''))
    try:
        data = json.loads(_url_read(oembed_url, opener=opener, timeout=15.0, limit=200_000).decode('utf-8'))
    except (SystemExit, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    return {'title': data.get('title'), 'uploader': data.get('author_name'), 'duration': None, 'url': url}


def _caption_tracks(response: dict) -> tuple[dict, dict]:
    renderer = (response.get('captions') or {}).get('playerCaptionsTracklistRenderer') or {}
    manual: dict[str, list] = {}
    automatic: dict[str, list] = {}
    for track in renderer.get('captionTracks') or []:
        if not isinstance(track, dict):
            continue
        base, language = track.get('baseUrl'), track.get('languageCode')
        if not isinstance(base, str) or not isinstance(language, str):
            continue
        parsed = urlparse(base)
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or host not in ('youtube.com', 'www.youtube.com') or parsed.path != '/api/timedtext':
            continue
        target = automatic if track.get('kind') else manual
        target.setdefault(language, []).append({'url': base, 'ext': 'vtt', 'name': language})
    return manual, automatic


def _positive_seconds(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _preview_caption(response: dict, out_dir: Path, opener, sub_lang: str):
    manual, automatic = _caption_tracks(response)
    track = select_caption({'extractor_key': 'Youtube', 'subtitles': manual, 'automatic_captions': automatic}, sub_lang)
    if not track:
        return None, None
    tracks = manual if track['kind'] == 'manual' else automatic
    base_url = tracks[track['key']][0]['url']
    try:
        data = _url_read(f'{base_url}&fmt=vtt', opener=opener, timeout=20.0, limit=MAX_CAPTION_BYTES)
    except SystemExit:
        return None, None
    # YouTube can answer an unavailable/blocked caption track with HTTP 200 and an empty body.
    if b'-->' not in data:
        return None, None
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / 'youtube_preview.vtt'
    path.write_bytes(data if data.lstrip().startswith(b'WEBVTT') else b'WEBVTT\n\n' + data)
    return track, str(path)


def fetch_youtube_preview(url: str, out_dir: Path, *, sub_lang: str = 'auto') -> dict:
    """Read YouTube's public watch/shorts page when yt-dlp cannot download it.

    This fallback is anonymous: it never sends watch cookie options or API keys.
    It returns whatever public evidence exists: metadata, caption tracks, and
    the storyboard preview spec. It does not download the audio/video stream.
    """
    video_id = youtube_video_id(url)
    if not video_id:
        raise SystemExit('Not a supported YouTube video URL.')
    opener = _youtube_opener()
    watch_url = f'https://www.youtube.com/watch?v={video_id}'
    shorts_url = f'https://www.youtube.com/shorts/{video_id}'
    pages = (shorts_url, watch_url) if urlparse(url).path.startswith('/shorts/') else (watch_url, shorts_url)
    preview = {'video_id': video_id, 'page_url': None, 'info': {'url': url}, 'storyboard': None,
               'caption_track': None, 'subtitle_path': None, 'error': None}
    last_error = None
    for page_url in pages:
        try:
            html = _url_read(page_url, opener=opener, timeout=25.0, limit=MAX_PAGE_BYTES).decode('utf-8', 'replace')
        except SystemExit as exc:
            last_error = str(exc)
            continue
        response = parse_youtube_player_response(html, video_id)
        if response is None:
            last_error = 'the public page did not include playable data for this video'
            continue
        details = response.get('videoDetails') if isinstance(response.get('videoDetails'), dict) else {}
        spec = (((response.get('storyboards') or {}).get('playerStoryboardSpecRenderer') or {}).get('spec') or '')
        preview.update(page_url=page_url, storyboard=parse_storyboard_spec(spec),
                       info={'title': details.get('title'),
                             'uploader': details.get('author') or details.get('ownerChannelName'),
                             'duration': _positive_seconds(details.get('lengthSeconds')), 'url': url})
        track, subtitle = _preview_caption(response, out_dir, opener, sub_lang)
        preview.update(caption_track=track, subtitle_path=subtitle)
        break
    else:
        preview['error'] = last_error or 'no usable YouTube page response was found'
    if not preview['info'].get('title'):
        oembed = _youtube_oembed(video_id, opener, url)
        if oembed:
            preview['info'] = {**oembed, **{k: v for k, v in preview['info'].items() if v not in (None, '')}}
    return preview


if __name__ == '__main__':
    configure_stdio()
    if len(sys.argv) != 3:
        raise SystemExit('usage: download.py <url-or-path> <out-dir>')
    print(json.dumps(download(sys.argv[1], Path(sys.argv[2])), indent=2))
