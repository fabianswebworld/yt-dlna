# ==============================================================================
# yt-dlna: src/proxy.py
# Lightweight media gateway, proxying streaming playlists to DLNA/UPnP clients
#
# Copyright (c) 2026 Fabian Schneider (@fabianswebworld) and contributors
# Licensed under the MIT License - see LICENSE file for details.
# SPDX-License-Identifier: MIT
# ==============================================================================

import os
import socket
import urllib.parse
import shutil
import subprocess
import threading
import time
import re
import requests
from requests.adapters import HTTPAdapter
from collections import OrderedDict
from flask import Flask, redirect, request, Response, stream_with_context
import flask.cli
import http.cookiejar
import logging
import utils
import ts_muxer
import dvb_sub

_LOG_SRC = __name__

# silence Flask development server warning banner
flask.cli.show_server_banner = lambda *args: None

# disable Flask/Werkzeug access logging (only show errors)
flask_log = logging.getLogger('werkzeug')
flask_log.setLevel(logging.ERROR)

config = utils.load_config()
app = Flask(__name__)

# disable automatic Werkzeug URL slash collapsing and 308 redirects
app.url_map.merge_slashes = False

# cache for debouncing requests to the same URL in 'hit' mode
_hit_cache = {}
_hit_lock = threading.Lock()

# debounce duplicate 'Cache HIT' console lines when players send seek requests
_hit_log_cache = {}
_hit_log_lock = threading.Lock()

# pooled, stateless HTTP session for 'proxy' mode tunneling
_proxy_session = requests.Session()
_proxy_session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
_proxy_adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
_proxy_session.mount('http://', _proxy_adapter)
_proxy_session.mount('https://', _proxy_adapter)

# LRU cache for virtual MPEG-TS muxers (reused across HTTP Range seeks/pauses)
_ts_muxer_cache = OrderedDict()
_ts_muxer_lock = threading.Lock()
_MAX_TS_MUXERS = 4

def log_ffmpeg_stderr(proc):
    """Background helper to log FFmpeg error output and close pipe safely."""
    try:
        while True:
            line = proc.stderr.readline()
            if not line:
                break
            decoded = line.decode('utf-8', errors='ignore').strip()
            if decoded:
                utils.log(_LOG_SRC, f"{decoded}", "ffmpeg", level=4)
    except Exception:
        pass
    finally:
        try:
            proc.stderr.close()
        except Exception:
            pass

def _get_subtitle_config():
    cfg = utils.load_config()
    raw_langs = cfg.get('subtitles', 'languages', fallback='en,de')
    langs = [l.strip().lower() for l in raw_langs.split(',') if l.strip()]
    font_path = cfg.get('subtitles', 'font_path', fallback='assets/fonts/teletext-decoder.ttf').strip()
    if font_path and not os.path.isabs(font_path):
        font_path = os.path.join(utils.SCRIPT_DIR, font_path)
    raw_spacing = cfg.get('subtitles', 'line_spacing', fallback='').strip()
    line_spacing = None
    if raw_spacing != '':
        try:
            line_spacing = int(raw_spacing)
        except Exception:
            line_spacing = None
    return {
        'enable_subtitles': cfg.getboolean('subtitles', 'enable_subtitles', fallback=True),
        'languages': langs,
        'allow_auto': cfg.getboolean('subtitles', 'allow_auto', fallback=True),
        'include_multiple_languages': cfg.getboolean('subtitles', 'include_multiple_languages', fallback=False),
        'font_path': font_path,
        'font_size': cfg.getint('subtitles', 'font_size', fallback=32),
        'line_spacing': line_spacing,
        'style': cfg.get('subtitles', 'style', fallback='box').strip().lower() or 'box',
        'box_opacity': cfg.getfloat('subtitles', 'box_opacity', fallback=0.7),
        'dropshadow_opacity': cfg.getfloat('subtitles', 'dropshadow_opacity', fallback=0.6),
        'outline_opacity': cfg.getfloat('subtitles', 'outline_opacity', fallback=1.0),
        'text_opacity': cfg.getfloat('subtitles', 'text_opacity', fallback=1.0),
        'brightness': cfg.getfloat('subtitles', 'brightness', fallback=1.0),
        'bottom_margin': cfg.getfloat('subtitles', 'bottom_margin', fallback=0.07),
        'max_resolution': cfg.get('subtitles', 'max_resolution', fallback='').strip(),
    }

def _sub_langs_sig(sub_cfg):
    return f"{','.join(sub_cfg.get('languages', []))}:{int(bool(sub_cfg.get('allow_auto')))}"

def _sub_cache_sig(sub_cfg):
    if not sub_cfg or not sub_cfg.get('enable_subtitles'):
        return None
    return (
        tuple(sub_cfg.get('languages', [])),
        bool(sub_cfg.get('allow_auto')),
        bool(sub_cfg.get('include_multiple_languages')),
        sub_cfg.get('font_path', ''),
        int(sub_cfg.get('font_size', 32)),
        sub_cfg.get('line_spacing'),
        sub_cfg.get('style', 'box'),
        float(sub_cfg.get('box_opacity', 0.7)),
        float(sub_cfg.get('dropshadow_opacity', 0.6)),
        float(sub_cfg.get('outline_opacity', 1.0)),
        float(sub_cfg.get('text_opacity', 1.0)),
        float(sub_cfg.get('brightness', 1.0)),
        float(sub_cfg.get('bottom_margin', 0.07)),
        sub_cfg.get('max_resolution', ''),
    )

def _normalize_video_url(video_id, extractor=None):
    """Normalizes a raw video ID or URL into a fully-qualified URL for yt-dlp."""
    if video_id.startswith('http://') or video_id.startswith('https://'):
        return video_id
    if extractor == 'youtube' or extractor is None:
        return f"https://www.youtube.com/watch?v={video_id}"
    return video_id

def resolve_cdn_url(video_id, service_name='auto', min_remaining_ttl=0, force_dash=False, force_no_dash=False, force_audio=False, quiet_hit=False):
    """Helper to fetch URL, DASH formats, or audio-only stream from cache or extract fresh via yt-dlp."""
    video_id = urllib.parse.unquote(video_id)
    config = utils.load_config()
    srv_cfg = utils.get_service_config(service_name)
    sub_cfg = _get_subtitle_config()
    sub_langs_sig = _sub_langs_sig(sub_cfg)

    # overrides for /remux/ or /*no-remux/ routes
    if force_no_dash or force_audio:
        enable_remux = False
    elif force_dash:
        enable_remux = True
    else:
        enable_remux = config.getboolean('proxy', 'enable_remux', fallback=False)

    remux_threshold = 0 if force_dash else config.getint('proxy', 'remux_threshold', fallback=0)

    cached_entry = utils.get_cached_url(video_id, service_name=service_name, min_remaining_ttl=min_remaining_ttl)
    if cached_entry:
        # validate cached entry against the requested mode (audio vs DASH vs single progressive MP4)
        if 'duration' not in cached_entry:
            cache_invalid = True
        elif (
            sub_cfg['enable_subtitles']
            and not force_audio
            and not force_no_dash
            and cached_entry.get('is_dash')
            and ('sub_tracks' not in cached_entry or cached_entry.get('sub_langs') != sub_langs_sig)
        ):
            cache_invalid = True
        elif force_audio:
            cache_invalid = not cached_entry.get('audio_url')
        elif force_dash:
            cache_invalid = not (cached_entry.get('is_dash') and cached_entry.get('video_url') and cached_entry.get('audio_url'))
        elif force_no_dash:
            cache_invalid = not cached_entry.get('url')
        else:
            has_dash = cached_entry.get('is_dash') and cached_entry.get('video_url') and cached_entry.get('audio_url')
            has_single = bool(cached_entry.get('url'))
            cache_invalid = not (has_dash or has_single)
        if not cache_invalid:
            if not quiet_hit:
                now = time.time()
                log_key = utils.normalize_cache_key(video_id)
                should_log = False
                with _hit_log_lock:
                    expired = [k for k, ts in _hit_log_cache.items() if now - ts > 60]
                    for k in expired:
                        del _hit_log_cache[k]
                    if now - _hit_log_cache.get(log_key, 0) > 10:
                        _hit_log_cache[log_key] = now
                        should_log = True
                if should_log:
                    utils.log(_LOG_SRC, f"Cache HIT for {service_name}:{utils.short(video_id)}", level=-3, type='S')
            utils.log(_LOG_SRC, f"Cache HIT for {service_name}:{video_id}", level=4, type='S')
            return cached_entry, True

    utils.log(_LOG_SRC, f"Cache MISS for {service_name}:{utils.short(video_id)}. Resolving via yt-dlp...", level=-3)
    utils.log(_LOG_SRC, f"Cache MISS for {service_name}:{video_id}. Resolving via yt-dlp...", level=4)

    video_url = _normalize_video_url(video_id, srv_cfg['extractor'])

    format_single = srv_cfg['format'].replace(' ', '')
    format_dash = srv_cfg.get('format_dash', '').strip().replace(' ', '')
    format_audio = srv_cfg.get('format_audio', '').strip().replace(' ', '')

    if force_audio:
        include_dash = False
        effective_format = format_audio
    elif enable_remux and format_dash:
        include_dash = True
        if remux_threshold <= 0:
            effective_format = f"{format_dash}/{format_single}"
        else:
            effective_format = f"({format_single})[height>={remux_threshold}]/{format_dash}/{format_single}"
    else:
        include_dash = False
        effective_format = format_single

    skips = ['hls']
    if not include_dash:
        skips.append('dash')

    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': False,
        'format': effective_format,
        'skip_download': True,
        'extractor_args': {
            'youtube': {
                'skip': skips
            }
        }
    }
    if srv_cfg['extractor']:
        ydl_opts['ies'] = [srv_cfg['extractor']]

    info = utils.extract_youtube_info(
        video_url, 
        extra_opts=ydl_opts, 
        use_cookies=srv_cfg['use_cookies_for_playback'],
        cookie_path=srv_cfg['cookie_path']
    )

    if force_audio:
        audio_url = info.get('url')
        if not audio_url and info.get('requested_formats'):
            for fmt in info['requested_formats']:
                if fmt.get('acodec') != 'none':
                    audio_url = fmt.get('url')
                    break
        if not audio_url:
            raise Exception("No direct audio-only stream available for this source.")
        entry = {'audio_url': audio_url, 'title': info.get('title'), 'duration': info.get('duration'), 'is_dash': False}
        utils.set_cached_url(video_id, entry, service_name=service_name)
        return entry, False

    req_formats = info.get('requested_formats')
    if req_formats and len(req_formats) >= 2:
        v_url, a_url, orig_lang = None, None, None
        for fmt in req_formats:
            if fmt.get('vcodec') != 'none' and not v_url:
                v_url = fmt.get('url')
            elif fmt.get('acodec') != 'none' and not a_url:
                a_url = fmt.get('url')
                orig_lang = fmt.get('language')
        if not orig_lang:
            orig_lang = info.get('language')

        if v_url and a_url:
            entry = {
                'is_dash': True,
                'video_url': v_url,
                'audio_url': a_url,
                'title': info.get('title'),
                'duration': info.get('duration')
            }
            if sub_cfg['enable_subtitles']:
                entry['orig_lang'] = orig_lang
                entry['sub_langs'] = sub_langs_sig
                entry['sub_tracks'] = dvb_sub.pick_subtitle_tracks(
                    info,
                    sub_cfg['languages'],
                    allow_auto=sub_cfg['allow_auto'],
                )
            utils.set_cached_url(video_id, entry, service_name=service_name)
            return entry, False

    # fallback: single-file progressive MP4
    cdn_url = info.get('url')
    entry = {'url': cdn_url, 'title': info.get('title'), 'duration': info.get('duration'), 'is_dash': False}
    utils.set_cached_url(video_id, entry, service_name=service_name)
    return entry, False

def resolve_cdn_urls_batch(video_ids, service_name='auto', min_remaining_ttl=0, force_audio=False):
    """Batch resolves missing or expired CDN URLs for a list of video IDs in a single pass."""
    if not video_ids:
        return {}

    config = utils.load_config()
    srv_cfg = utils.get_service_config(service_name)
    sub_cfg = _get_subtitle_config()
    sub_langs_sig = _sub_langs_sig(sub_cfg)
    enable_remux = False if force_audio else config.getboolean('proxy', 'enable_remux', fallback=False)
    remux_threshold = config.getint('proxy', 'remux_threshold', fallback=0)

    missing_ids = []
    missing_urls = []
    results = {}

    # filter video_ids to only those missing or expiring in urlcache.json
    for raw_id in video_ids:
        v_id = urllib.parse.unquote(raw_id)
        cached = utils.get_cached_url(v_id, service_name=service_name, min_remaining_ttl=min_remaining_ttl)
        if cached:
            if 'duration' not in cached:
                cache_ok = False
            elif (
                sub_cfg['enable_subtitles']
                and not force_audio
                and cached.get('is_dash')
                and ('sub_tracks' not in cached or cached.get('sub_langs') != sub_langs_sig)
            ):
                cache_ok = False
            elif force_audio:
                cache_ok = bool(cached.get('audio_url'))
            else:
                cache_ok = bool(cached.get('url') or (cached.get('is_dash') and cached.get('video_url')))
        else:
            cache_ok = False

        if cache_ok:
            results[v_id] = cached
        else:
            missing_ids.append(v_id)
            missing_urls.append(_normalize_video_url(v_id, srv_cfg['extractor']))

    if not missing_ids:
        utils.log(_LOG_SRC, "Batch resolve: Nothing to do for this collection.")
        return results

    utils.log(_LOG_SRC, f"Batch resolving {len(missing_ids)} missing/expired CDN URL(s) for service '{service_name}'...")

    format_single = srv_cfg['format'].replace(' ', '')
    format_dash = srv_cfg.get('format_dash', '').strip().replace(' ', '')
    format_audio = srv_cfg.get('format_audio', '').strip().replace(' ', '')

    if force_audio:
        include_dash = False
        effective_format = format_audio
    elif enable_remux and format_dash:
        include_dash = True
        if remux_threshold <= 0:
            effective_format = f"{format_dash}/{format_single}"
        else:
            effective_format = f"({format_single})[height>={remux_threshold}]/{format_dash}/{format_single}"
    else:
        include_dash = False
        effective_format = format_single

    skips = ['hls']
    if not include_dash:
        skips.append('dash')

    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': False,
        'format': effective_format,
        'skip_download': True,
        'extractor_args': {
            'youtube': {
                'skip': skips
            }
        }
    }
    if srv_cfg['extractor']:
        ydl_opts['ies'] = [srv_cfg['extractor']]

    extracted_infos = utils.extract_youtube_info(
        missing_urls, 
        extra_opts=ydl_opts, 
        use_cookies=srv_cfg['use_cookies_for_playback'],
        cookie_path=srv_cfg['cookie_path']
    )

    if isinstance(extracted_infos, list):
        missing_id_set = set(missing_ids)

        for info in extracted_infos:
            if not isinstance(info, dict):
                continue

            info_id = info.get('id')
            web_url = info.get('webpage_url') or info.get('original_url') or ''

            # direct match on short ID for youtube
            matched_id = None
            if info_id and info_id in missing_id_set:
                matched_id = info_id
            # match on full webpage URL (other extractors)
            elif web_url and web_url in missing_id_set:
                matched_id = web_url
            else:
                # fallback search (e.g. if orig_id contained the video ID)
                for mid in missing_ids:
                    if (info_id and (mid == info_id or info_id in mid)) or (web_url and mid in web_url):
                        matched_id = mid
                        break

            target_id = matched_id or info_id
            if not target_id:
                continue

            if force_audio:
                audio_url = info.get('url')
                if not audio_url and info.get('requested_formats'):
                    for fmt in info['requested_formats']:
                        if fmt.get('acodec') != 'none':
                            audio_url = fmt.get('url')
                            break
                if audio_url:
                    entry = {'audio_url': audio_url, 'title': info.get('title'), 'duration': info.get('duration'), 'is_dash': False}
                    results[target_id] = entry
                    utils.set_cached_url(target_id, entry, service_name=service_name)
                continue

            req_formats = info.get('requested_formats')
            if req_formats and len(req_formats) >= 2:
                v_url, a_url, orig_lang = None, None, None
                for fmt in req_formats:
                    if fmt.get('vcodec') != 'none' and not v_url:
                        v_url = fmt.get('url')
                    elif fmt.get('acodec') != 'none' and not a_url:
                        a_url = fmt.get('url')
                        orig_lang = fmt.get('language')
                if not orig_lang:
                    orig_lang = info.get('language')

                if v_url and a_url:
                    entry = {
                        'is_dash': True,
                        'video_url': v_url,
                        'audio_url': a_url,
                        'title': info.get('title'),
                        'duration': info.get('duration')
                    }
                    if sub_cfg['enable_subtitles']:
                        entry['orig_lang'] = orig_lang
                        entry['sub_langs'] = sub_langs_sig
                        entry['sub_tracks'] = dvb_sub.pick_subtitle_tracks(
                            info,
                            sub_cfg['languages'],
                            allow_auto=sub_cfg['allow_auto'],
                        )
                    results[target_id] = entry
                    utils.set_cached_url(target_id, entry, service_name=service_name)
                    continue

            # single-file fallback
            cdn_url = info.get('url')
            if cdn_url:
                entry = {'url': cdn_url, 'title': info.get('title'), 'duration': info.get('duration'), 'is_dash': False}
                results[target_id] = entry
                utils.set_cached_url(target_id, entry, service_name=service_name)

    return results

# --- Flask route implementations ---

def route_play(video_id, service='auto'):
    return _stream_internal(service, video_id)

def route_redirect(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='redirect')

def route_proxy(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='proxy')

def route_remux(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='remux')

def route_remux_mp4(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='remux', target_format_override='mp4')

def route_remux_ts(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='remux', target_format_override='ts')

def route_play_no_remux(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='no-remux')

def route_redirect_no_remux(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='redirect-no-remux')

def route_proxy_no_remux(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='proxy-no-remux')

def route_play_audio(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='audio')

def route_redirect_audio(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='redirect-audio')

def route_proxy_audio(video_id, service='auto'):
    return _stream_internal(service, video_id, mode_override='proxy-audio')

def route_bounce(target_url):
    return _static_internal(target_url, 'bounce')

def route_reflect(target_url):
    return _static_internal(target_url, 'reflect')

def route_hit(target_url):
    return _static_internal(target_url, 'hit')

# --- dynamic route registration helpers ---

def get_pattern(key, default):
    return config.get('proxy', key, fallback=default).strip()

def add_resolving_route(pattern_key, default_pattern, view_func):
    pattern = get_pattern(pattern_key, default_pattern)
    
    # 2-argument route: /route/<service>/<path:video_id>
    full_path = pattern.replace('{service}', '<service>').replace('{video_id}', '<path:video_id>')
    app.add_url_rule(full_path, view_func=view_func)

    # 1-argument alias route: /route/<path:video_id> (defaults to 'auto' service)
    short_pattern = pattern.replace('/{service}/', '/').replace('{service}/', '')
    short_path = short_pattern.replace('{video_id}', '<path:video_id>')
    app.add_url_rule(short_path, view_func=view_func)

def add_static_route(pattern_key, default_pattern, view_func):
    path = get_pattern(pattern_key, default_pattern).replace('{video_id}', '<path:target_url>')
    app.add_url_rule(path, view_func=view_func)

# bind dynamic resolving routes
add_resolving_route('proxy_url_pattern', '/play/{service}/{video_id}', route_play)
add_resolving_route('proxy_url_pattern_redirect', '/redirect/{service}/{video_id}', route_redirect)
add_resolving_route('proxy_url_pattern_proxy', '/proxy/{service}/{video_id}', route_proxy)
add_resolving_route('proxy_url_pattern_remux', '/remux/{service}/{video_id}', route_remux)
add_resolving_route('proxy_url_pattern_remux_mp4', '/remux/mp4/{service}/{video_id}', route_remux_mp4)
add_resolving_route('proxy_url_pattern_remux_ts', '/remux/ts/{service}/{video_id}', route_remux_ts)

# bind dynamic resolving routes (force no-remux)
add_resolving_route('proxy_url_pattern_no_remux', '/no-remux/{service}/{video_id}', route_play_no_remux)
add_resolving_route('proxy_url_pattern_redirect_no_remux', '/redirect-no-remux/{service}/{video_id}', route_redirect_no_remux)
add_resolving_route('proxy_url_pattern_proxy_no_remux', '/proxy-no-remux/{service}/{video_id}', route_proxy_no_remux)

# bind dynamic resolving routes (force audio-only)
add_resolving_route('proxy_url_pattern_audio', '/audio/{service}/{video_id}', route_play_audio)
add_resolving_route('proxy_url_pattern_redirect_audio', '/redirect-audio/{service}/{video_id}', route_redirect_audio)
add_resolving_route('proxy_url_pattern_proxy_audio', '/proxy-audio/{service}/{video_id}', route_proxy_audio)

# bind static custom playlist routes
add_static_route('proxy_url_pattern_bounce', '/bounce/{video_id}', route_bounce)
add_static_route('proxy_url_pattern_reflect', '/reflect/{video_id}', route_reflect)
add_static_route('proxy_url_pattern_hit', '/hit/{video_id}', route_hit)

# --- internal stream handlers ---

def _stream_internal(service, video_id, mode_override=None, target_format_override=None):
    """Master handler for all resolving routes."""
    config = utils.load_config()
    global_mode = config.get('proxy', 'mode', fallback='redirect').strip().lower()
    # re-attach query string if client unescaped %3F back to '?'
    if request.query_string:
        video_id = f"{video_id}?{request.query_string.decode('utf-8', errors='ignore')}"
    
    # evaluate explicit remux / no-remux / audio-only flags
    force_remux = (mode_override == 'remux')
    force_no_remux = mode_override in ('no-remux', 'redirect-no-remux', 'proxy-no-remux')
    force_audio = mode_override in ('audio', 'redirect-audio', 'proxy-audio')

    # determine the effective operating mode (redirect or proxy)
    if mode_override in ('redirect', 'redirect-no-remux', 'redirect-audio'):
        mode = 'redirect'
    elif mode_override in ('proxy', 'proxy-no-remux', 'proxy-audio'):
        mode = 'proxy'
    else:
        mode = global_mode

    try:
        range_hdr = request.headers.get('Range', '').strip()
        is_seek_req = (request.method == 'HEAD') or bool(request.headers.get('TimeSeekRange.dlna.org')) or (
            bool(range_hdr) and not range_hdr.lower().startswith('bytes=0-')
        )
        cached_entry, is_cached = resolve_cdn_url(video_id, service_name=service, force_dash=force_remux, force_no_dash=force_no_remux, force_audio=force_audio, quiet_hit=is_seek_req)

        # --- REMUX: if entry is DASH, stream via internal TS muxer or FFmpeg ---
        if not force_no_remux and not force_audio and isinstance(cached_entry, dict) and cached_entry.get('is_dash'):
            return _serve_remux_implementation(cached_entry, f"{service}:{video_id}", target_format_override=target_format_override, service=service, video_id=video_id)

        # extract direct CDN URL
        if force_audio and isinstance(cached_entry, dict):
            cdn_url = cached_entry.get('audio_url')
        else:
            cdn_url = cached_entry.get('url') if isinstance(cached_entry, dict) else cached_entry

        # --- REDIRECT MODE: 302 Redirect (ultra lightweight for old hardware) ---
        if mode == 'redirect':
            utils.log(_LOG_SRC, f"302 Redirecting {service}:{utils.short(video_id)} to CDN...", level=-3)
            utils.log(_LOG_SRC, f"302 Redirecting {service}:{video_id} to CDN...", level=4)
            utils.record_stream_event('redirects')
            return redirect(cdn_url, code=302)

        # --- PROXY MODE: active proxying of bytes (fallback for TVs that don't follow 302) ---
        return _serve_proxy_implementation(cdn_url, f"{service}:{video_id}", is_cached, service, force_audio=force_audio)

    except Exception as e:
        utils.log(_LOG_SRC, f"{e} (mode: {mode})", level=1, type='E')
        return f"Proxy Error ({mode} mode): {str(e)}", 500

def _static_internal(target_url, mode):
    """Master handler for all non-resolving (custom playlist) routes."""
    url = urllib.parse.unquote(target_url)
    # re-attach query string if client unescaped %3F back to '?'
    if request.query_string:
        url = f"{url}?{request.query_string.decode('utf-8', errors='ignore')}"
    
    if mode == 'bounce':
        utils.log(_LOG_SRC, f"Bouncing client to static URL: {utils.short(url)}", level=-3)
        utils.log(_LOG_SRC, f"Bouncing client to static URL: {url}", level=4)
        utils.record_stream_event('redirects')
        return redirect(url, code=302)
        
    elif mode == 'reflect':
        utils.log(_LOG_SRC, f"Reflecting static URL to client: {utils.short(url)}", level=-3)
        utils.log(_LOG_SRC, f"Reflecting static URL to client: {url}", level=4)
        return _serve_proxy_implementation(url, f"static:{url}")
        
    elif mode == 'hit':
        now = time.time()
        should_hit = True
        
        with _hit_lock:
            # cleanup old debounce entries
            expired = [k for k, v in _hit_cache.items() if now - v > 2]
            for k in expired:
                del _hit_cache[k]
            if url in _hit_cache:
                should_hit = False
            else:
                _hit_cache[url] = now

        if should_hit:
            utils.log(_LOG_SRC, f"Hitting static URL: {utils.short(url)}", level=-3)
            utils.log(_LOG_SRC, f"Hitting static URL: {url}", level=4)
            try:
                requests.get(url, timeout=5)
            except Exception as e:
                utils.log(_LOG_SRC, f"Hit failed: {e}", level=1, type='E')
        else:
            utils.log(_LOG_SRC, f"Debounced duplicate hit for URL: {utils.short(url)}", level=-3)
            utils.log(_LOG_SRC, f"Debounced duplicate hit for URL: {url}", level=4)
        return _serve_dummy_file()

# --- Implementation of proxy modes ---

def _serve_proxy_implementation(cdn_url, identifier, is_cached=False, service=None, force_audio=False):
    range_hdr = request.headers.get('Range', '').strip()
    is_probe = (request.method == 'HEAD') or (bool(range_hdr) and not range_hdr.lower().startswith('bytes=0-'))
    if not is_probe:
        now = time.time()
        should_log = False
        with _hit_log_lock:
            log_key = f"proxy:{identifier}"
            if now - _hit_log_cache.get(log_key, 0) > 10:
                _hit_log_cache[log_key] = now
                should_log = True
        if should_log:
            utils.log(_LOG_SRC, f"Tunneling stream bytes for {utils.short(identifier)}...", level=-3)
            utils.record_stream_event('proxied')
    utils.log(_LOG_SRC, f"Tunneling stream bytes for {identifier} (Range={range_hdr or 'none'})...", level=4)
    
    req_headers = {}
    if 'Range' in request.headers:
        req_headers['Range'] = request.headers['Range']

    upstream_res = _proxy_session.get(cdn_url, headers=req_headers, stream=True, timeout=(5, 30))

    if is_cached and upstream_res.status_code in (403, 404, 410) and service:
        upstream_res.close()
        utils.log(_LOG_SRC, f"Cached URL expired for {utils.short(identifier)} ({upstream_res.status_code}). Refreshing...", level=-3)
        utils.log(_LOG_SRC, f"Cached URL expired for {identifier} ({upstream_res.status_code}). Refreshing...", level=4)
        raw_vid = identifier.split(':', 1)[-1]
        utils.invalidate_cached_url(raw_vid)
        cached_entry, _ = resolve_cdn_url(raw_vid, service_name=service, force_audio=force_audio)
        if force_audio and isinstance(cached_entry, dict):
            cdn_url = cached_entry.get('audio_url')
        else:
            cdn_url = cached_entry.get('url') if isinstance(cached_entry, dict) else cached_entry
        upstream_res = _proxy_session.get(cdn_url, headers=req_headers, stream=True, timeout=(5, 30))

    final_mime = upstream_res.headers.get('Content-Type', 'audio/mp4' if force_audio else 'video/mp4')
    response_headers = {
        'Content-Type': final_mime,
        'Accept-Ranges': 'bytes',
        'transferMode.dlna.org': 'Streaming',
        'contentFeatures.dlna.org': 'DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000'
    }

    if 'Content-Range' in upstream_res.headers:
        response_headers['Content-Range'] = upstream_res.headers['Content-Range']
    if 'Content-Length' in upstream_res.headers:
        response_headers['Content-Length'] = upstream_res.headers['Content-Length']

    def generate_proxy():
        try:
            for chunk in upstream_res.iter_content(chunk_size=16 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream_res.close()

    resp = Response(
        stream_with_context(generate_proxy()),
        status=upstream_res.status_code,
        headers=response_headers
    )
    resp.call_on_close(upstream_res.close)
    return resp

def _parse_npt_time(val):
    """Parses an NPT timestamp string ('01:23:45.678', '23:45', or '123.45') to seconds."""
    val = val.strip()
    if not val:
        return 0.0
    parts = val.split(':')
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        elif len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(val)
    except ValueError:
        return 0.0

def _format_npt(sec):
    """Formats seconds into NPT timestamp string (HH:MM:SS.mmm)."""
    m, s = divmod(max(0.0, float(sec)), 60)
    h, m = divmod(int(m), 60)
    return f"{h:02d}:{m:02d}:{s:06.3f}"

def _parse_byte_range(range_header, total_size):
    """Parses an HTTP Range header against total_size. Returns (start, end, is_partial) or (None, None, False) if unsatisfiable."""
    if not range_header or not range_header.strip().lower().startswith('bytes='):
        return 0, total_size - 1, False
    m = re.match(r'^\s*bytes=(\d*)-(\d*)\s*$', range_header, re.IGNORECASE)
    if not m:
        return 0, total_size - 1, False
    start_s, end_s = m.group(1), m.group(2)
    if start_s == '' and end_s == '':
        return 0, total_size - 1, False
    if start_s == '':
        suffix_len = int(end_s)
        if suffix_len <= 0:
            return None, None, False
        start = max(0, total_size - suffix_len)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s != '' else total_size - 1
        if end >= total_size:
            end = total_size - 1
    if start >= total_size or start > end:
        return None, None, False
    return start, end, True

def _evict_and_invalidate_dash(cache_key, video_id):
    """Removes a stale muxer session and invalidates its cached URL pair."""
    with _ts_muxer_lock:
        _ts_muxer_cache.pop(cache_key, None)
    if video_id:
        utils.invalidate_cached_url(urllib.parse.unquote(video_id))

def _resolve_active_sub_tracks(cached_entry, sub_cfg):
    if not sub_cfg['enable_subtitles']:
        return None
    raw_tracks = cached_entry.get('sub_tracks') or []
    filtered = dvb_sub.filter_tracks_for_mux(
        raw_tracks,
        sub_cfg['languages'],
        include_multiple=sub_cfg['include_multiple_languages'],
        allow_auto=sub_cfg['allow_auto'],
        orig_lang=cached_entry.get('orig_lang'),
    )
    if not filtered:
        return None
    if not dvb_sub.PILLOW_AVAILABLE:
        utils.log(_LOG_SRC, "Subtitles enabled, but Pillow is not installed (run 'sudo apt install python3-pil'). Continuing without subtitles.", level=2, type='W')
        return None
    if not os.path.exists(sub_cfg['font_path']):
        utils.log(_LOG_SRC, f"Subtitle font file not found at '{sub_cfg['font_path']}'. Continuing without subtitles.", level=2, type='W')
        return None
    return filtered

def _serve_internal_ts_implementation(cached_entry, identifier, service=None, video_id=None, _retried=False):
    """Serves a seekable, pausable virtual MPEG-TS stream using ts_muxer.py."""
    v_url = cached_entry.get('video_url')
    a_url = cached_entry.get('audio_url')
    sub_cfg = _get_subtitle_config()
    sub_sig = _sub_cache_sig(sub_cfg)
    sub_tracks = _resolve_active_sub_tracks(cached_entry, sub_cfg)

    cache_key = (v_url, a_url, sub_sig)
    if video_id is None and ':' in identifier:
        service, video_id = identifier.split(':', 1)

    with _ts_muxer_lock:
        mux = _ts_muxer_cache.get(cache_key)
        if mux is not None:
            _ts_muxer_cache.move_to_end(cache_key)

    try:
        if mux is None:
            mux = ts_muxer.VirtualTSMuxer(v_url, a_url, sub_tracks=sub_tracks, sub_cfg=sub_cfg)
            with _ts_muxer_lock:
                _ts_muxer_cache[cache_key] = mux
                _ts_muxer_cache.move_to_end(cache_key)
                while len(_ts_muxer_cache) > _MAX_TS_MUXERS:
                    _ts_muxer_cache.popitem(last=False)
            sub_note = f", {len(mux._sub_streams)} sub track(s)" if mux._sub_streams else ""
            utils.log(_LOG_SRC, f"Remuxing DASH to TS for {utils.short(identifier)} on the fly via ts_muxer ({len(mux.slots)} segs, {mux.total_size:,} bytes{sub_note})...", level=-3)
            utils.log(_LOG_SRC, f"Remuxing DASH to TS for {identifier} on the fly via ts_muxer ({len(mux.slots)} segs, {mux.total_size:,} bytes{sub_note})...", level=4)
            utils.record_stream_event('remuxed')

        time_seek_hdr = request.headers.get('TimeSeekRange.dlna.org')
        is_time_seek = False
        time_start_s = 0.0
        total_dur_s = mux.duration_s

        if time_seek_hdr and time_seek_hdr.strip().lower().startswith('npt='):
            utils.log(_LOG_SRC, f"TS request {request.method} {identifier} TimeSeekRange={time_seek_hdr}", level=4)
            raw_npt = time_seek_hdr.strip()[4:]
            npt_parts = raw_npt.split('-')
            time_start_s = _parse_npt_time(npt_parts[0])
            slot_idx = mux.find_slot_by_time(time_start_s)
            start = mux.slots[slot_idx]['v_start']
            end = mux.total_size - 1
            is_partial = True
            is_time_seek = True
        else:
            range_hdr = request.headers.get('Range')
            if range_hdr or request.method == 'HEAD':
                utils.log(_LOG_SRC, f"TS request {request.method} {identifier} Range={range_hdr or 'none'}", level=4)
            start, end, is_partial = _parse_byte_range(range_hdr, mux.total_size)
            if start is None:
                return Response(status=416, headers={'Content-Range': f'bytes */{mux.total_size}'})

        # probe/prepare the target segment before committing HTTP headers so 403s refresh cleanly
        if request.method != 'HEAD':
            mux.prepare_for_byte(start)

    except ts_muxer.TSUpstreamAuthError as e:
        _evict_and_invalidate_dash(cache_key, video_id)
        if not _retried and service and video_id:
            utils.log(_LOG_SRC, f"DASH URL expired/rejected for {utils.short(identifier)} ({e}). Re-resolving both streams...", level=2, type='W')
            new_entry, _ = resolve_cdn_url(video_id, service_name=service, force_dash=True)
            if isinstance(new_entry, dict) and new_entry.get('is_dash'):
                return _serve_internal_ts_implementation(new_entry, identifier, service=service, video_id=video_id, _retried=True)
            return Response(f"Proxy Error (remux mode, ts_muxer): Failed to re-resolve DASH streams", status=502)
        utils.log(_LOG_SRC, f"DASH URL still rejected after refresh for {identifier}: {e}", level=1, type='E')
        return Response(f"Proxy Error (remux mode, ts_muxer): {e}", status=502)

    status = 206 if is_partial else 200
    response_headers = {
        'Content-Type': 'video/mpeg',
        'Accept-Ranges': 'bytes',
        'Content-Length': str(end - start + 1),
        'transferMode.dlna.org': 'Streaming',
        'contentFeatures.dlna.org': 'DLNA.ORG_PN=AVC_TS_HD_EU;DLNA.ORG_OP=11;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000'
    }
    if is_time_seek:
        response_headers['TimeSeekRange.dlna.org'] = f'npt={_format_npt(time_start_s)}-{_format_npt(total_dur_s)}/{_format_npt(total_dur_s)}'
    if is_partial:
        response_headers['Content-Range'] = f'bytes {start}-{end}/{mux.total_size}'

    if request.method == 'HEAD':
        return Response(b'', status=status, headers=response_headers)

    replaced_by_new_mux = False

    def refresh_midstream(failed_v_url, failed_a_url):
        nonlocal replaced_by_new_mux
        if not (service and video_id):
            return False
        with mux._refresh_lock:
            # check if a concurrent request already refreshed this muxer
            if mux.v_url != failed_v_url or mux.a_url != failed_a_url:
                return True
            utils.log(_LOG_SRC, f"DASH URL expired mid-stream for {utils.short(identifier)}. Re-resolving both streams...", level=2, type='W')
            _evict_and_invalidate_dash((failed_v_url, failed_a_url, sub_sig), video_id)
            try:
                new_entry, _ = resolve_cdn_url(video_id, service_name=service, force_dash=True)
                if not (isinstance(new_entry, dict) and new_entry.get('is_dash')):
                    return False
                new_v, new_a = new_entry.get('video_url'), new_entry.get('audio_url')
                new_sub_tracks = _resolve_active_sub_tracks(new_entry, sub_cfg) if sub_tracks else None
                new_mux = ts_muxer.VirtualTSMuxer(new_v, new_a, sub_tracks=new_sub_tracks, sub_cfg=sub_cfg)
                new_key = (new_v, new_a, sub_sig)
                if mux.try_update_streams(new_mux):
                    with _ts_muxer_lock:
                        _ts_muxer_cache[new_key] = mux
                        _ts_muxer_cache.move_to_end(new_key)
                        while len(_ts_muxer_cache) > _MAX_TS_MUXERS:
                            _ts_muxer_cache.popitem(last=False)
                    utils.log(_LOG_SRC, f"Swapped refreshed DASH URLs seamlessly mid-stream for {utils.short(identifier)}.", type='S')
                    return True
                # rare layout change: keep the fresh muxer & urlcache entry for reconnect
                with _ts_muxer_lock:
                    _ts_muxer_cache[new_key] = new_mux
                    _ts_muxer_cache.move_to_end(new_key)
                    while len(_ts_muxer_cache) > _MAX_TS_MUXERS:
                        _ts_muxer_cache.popitem(last=False)
                replaced_by_new_mux = True
                utils.log(_LOG_SRC, f"Re-resolved DASH stream layout changed mid-stream for {utils.short(identifier)}; closing stream for reconnect.", level=2, type='W')
                return False
            except Exception as ex:
                utils.log(_LOG_SRC, f"Mid-stream DASH re-resolve failed for {identifier}: {ex}", level=1, type='E')
                return False

    def generate_internal_ts():
        try:
            for chunk in mux.iter_range(start, end, on_auth_refresh=refresh_midstream):
                yield chunk
        except (ConnectionResetError, BrokenPipeError):
            utils.log(_LOG_SRC, f"Client disconnected for {identifier}", level=4)
        except ts_muxer.TSUpstreamAuthError as e:
            if not replaced_by_new_mux:
                _evict_and_invalidate_dash((mux.v_url, mux.a_url, sub_sig), video_id)
                utils.log(_LOG_SRC, f"Upstream rejected segment mid-stream for {identifier} ({e}). Invalidated cached DASH URLs.", "ts_muxer", level=2, type='W')
        except ts_muxer.TSMuxError as e:
            utils.log(_LOG_SRC, f"Internal TS muxer error for {identifier}: {e}", "ts_muxer", level=1, type='E')
        except Exception as e:
            utils.log(_LOG_SRC, f"Internal TS stream error for {identifier}: {e}", "ts_muxer", level=1, type='E')

    return Response(stream_with_context(generate_internal_ts()), status=status, headers=response_headers)

def _serve_remux_implementation(cached_entry, identifier, target_format_override=None, service=None, video_id=None):
    config = utils.load_config()
    v_url = cached_entry.get('video_url')
    a_url = cached_entry.get('audio_url')

    target_fmt = (target_format_override or config.get('proxy', 'remux_target_format', fallback='ts')).strip().lower()
    if target_fmt == 'ts' and config.getboolean('proxy', 'remux_use_internal_ts_muxer', fallback=True):
        try:
            return _serve_internal_ts_implementation(cached_entry, identifier, service=service, video_id=video_id)
        except ts_muxer.TSMuxError as e:
            utils.log(_LOG_SRC, f"Internal TS muxer unavailable for {utils.short(identifier)} ({e}); falling back to FFmpeg...", "ts_muxer", level=2, type='W')

    ffmpeg_path = config.get('ffmpeg', 'executable_path', fallback='/usr/bin/ffmpeg').strip()
    if not shutil.which(ffmpeg_path):
        utils.log(_LOG_SRC, f"FFmpeg executable not found at '{ffmpeg_path}'. Cannot remux {identifier}.", "ffmpeg", level=1, type='E')
        return f"Proxy Error (remux mode): FFmpeg executable not found at '{ffmpeg_path}'", 500

    utils.log(_LOG_SRC, f"Remuxing DASH to {target_fmt.upper()} for {utils.short(identifier)} on the fly via FFmpeg...", level=-3)
    utils.log(_LOG_SRC, f"Remuxing DASH to {target_fmt.upper()} for {identifier} on the fly via FFmpeg...", level=4)
    utils.record_stream_event('remuxed')

    add_opts_str = config.get('ffmpeg', 'add_opts', fallback='').strip()
    ffmpeg_loglevel = 'debug' if utils.get_verbosity() >= 5 else 'warning'

    # determine command based on format
    if target_fmt == 'ts':
        # MPEG transport stream
        cmd = [
            ffmpeg_path,
            '-loglevel', ffmpeg_loglevel,
            '-probesize', '524288',
            '-analyzeduration', '1000000',
            '-reconnect', '1',
            '-reconnect_streamed', '1',
            '-reconnect_delay_max', '10',
            '-thread_queue_size', '8192',
            '-i', v_url,
            '-probesize', '524288',
            '-analyzeduration', '1000000',
            '-reconnect', '1',
            '-reconnect_streamed', '1',
            '-reconnect_delay_max', '10',
            '-thread_queue_size', '8192',
            '-i', a_url,
            '-map', '0:v:0',
            '-map', '1:a:0',
            '-c', 'copy',
            '-f', 'mpegts',
            '-fflags', '+genpts+igndts',
            '-max_interleave_delta', '100M',
            '-avoid_negative_ts', 'make_zero',
            '-pcr_period', '20',
        ]
        mime = 'video/mpeg'
        dlna_pn = 'AVC_TS_HD_EU'
        chunk_size = 188 * 348
    else:
        # fragmented MP4
        cmd = [
            ffmpeg_path,
            '-loglevel', ffmpeg_loglevel,
            '-probesize', '524288',
            '-analyzeduration', '1000000',
            '-reconnect', '1',
            '-reconnect_streamed', '1',
            '-reconnect_delay_max', '10',
            '-i', v_url,
            '-probesize', '524288',
            '-analyzeduration', '1000000',
            '-reconnect', '1',
            '-reconnect_streamed', '1',
            '-reconnect_delay_max', '10',
            '-i', a_url,
            '-map', '0:v:0',
            '-map', '1:a:0',
            '-c', 'copy',
            '-f', 'mp4',
            '-movflags', 'frag_keyframe+empty_moov+default_base_moof+omit_tfhd_offset',
            '-frag_duration', '2000000',
        ]
        mime = 'video/mp4'
        dlna_pn = None
        chunk_size = 64 * 1024
    
    if add_opts_str:
        cmd.extend(add_opts_str.split())
    cmd.append('pipe:1')

    # --- debug output ---
    utils.log(_LOG_SRC, f"Calling command: {' '.join(cmd)}", "ffmpeg", level=5, type='D')

    def generate_remux():
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=log_ffmpeg_stderr, args=(proc,), daemon=True).start()
        try:
            while True:
                chunk = proc.stdout.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        except (ConnectionResetError, BrokenPipeError):
            utils.log(_LOG_SRC, f"Client disconnected for {identifier}", level=4)
        except Exception as e:
            utils.log(_LOG_SRC, f"Remux error: {e}", level=1, type='E')
        finally:
            # process cleanup logic
            if proc.poll() is None:
                utils.log(_LOG_SRC, f"Cleaning up FFmpeg process for {identifier}...", "ffmpeg")
                try:
                    proc.stdout.close()
                except Exception:
                    pass
                try:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        utils.log(_LOG_SRC, f"FFmpeg process not gone after timeout, sending SIGKILL...", "ffmpeg", level=2, type='W')
                        proc.kill()
                        proc.wait()
                except Exception as e:
                    utils.log(_LOG_SRC, f"Error during cleanup: {e}", "ffmpeg", level=1, type='E')

    pn_string = f"DLNA.ORG_PN={dlna_pn};" if dlna_pn else ""
    response_headers = {
        'Content-Type': mime,
        'Accept-Ranges': 'bytes',
        'transferMode.dlna.org': 'Streaming',
        'contentFeatures.dlna.org': f'{pn_string}DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000'
    }
    return Response(stream_with_context(generate_remux()), status=200, headers=response_headers)

def _serve_dummy_file():
    """Helper to serve the configured dummy silence file for 'hit' triggers."""
    dummy_path, dummy_mime, _, dummy_features, _ = utils.get_dummy_info()
    if os.path.exists(dummy_path):
        with open(dummy_path, 'rb') as f:
            data = f.read()
        return Response(
            data,
            mimetype=dummy_mime,
            headers={
                'Accept-Ranges': 'bytes',
                'transferMode.dlna.org': 'Streaming',
                'contentFeatures.dlna.org': dummy_features,
            }
        )
    else:
        return Response(status=204)

def start_proxy():
    bind_ip = config.get('proxy', 'proxy_ip', fallback='0.0.0.0')
    port = config.getint('proxy', 'proxy_port', fallback=5000)
    app.run(host=bind_ip, port=port, threaded=True)

if __name__ == '__main__':
    start_proxy()
