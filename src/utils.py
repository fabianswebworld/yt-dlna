# ==============================================================================
# yt-dlna: src/utils.py
# Lightweight media gateway, proxying streaming playlists to DLNA/UPnP clients
#
# Copyright (c) 2026 Fabian Schneider (@fabianswebworld) and contributors
# Licensed under the MIT License - see LICENSE file for details.
# SPDX-License-Identifier: MIT
# ==============================================================================

import os
import sys
import time
import socket
import json
import urllib.parse
import subprocess
import configparser
import threading
import yt_dlp
import queue
from collections import deque

__version__ = "1.5.0"

# step up one level to application root where config and data folders reside
SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = SCRIPT_DIR
DATA_DIR = os.path.join(CONFIG_DIR, 'data')

CONFIG_FILE = os.path.join(CONFIG_DIR, 'yt-dlna.conf')
JSON_PATH = os.path.join(DATA_DIR, 'playlists.json')
CACHE_PATH = os.path.join(DATA_DIR, 'urlcache.json')

_LIBRARY_CACHE = None
_LIBRARY_MTIME = 0
_CACHE_DATA = None
_CACHE_MTIME = 0
_CONFIG_CACHE = None

_LOG_SRC = __name__
_LOG_BUFFER = deque(maxlen=1000)
_LOG_COUNTER = 0
_LOG_VERBOSITY = None
_USE_COLOR = ("NO_COLOR" not in os.environ) and (sys.stdout.isatty() or "JOURNAL_STREAM" in os.environ)

# for live logging (SSE) in the web dashboard
_LISTENERS = []

# thread-safe file locks
_stats_lock = threading.Lock()
_cache_file_lock = threading.Lock() # url cache file
_file_lock = threading.RLock()      # playlists file
_config_lock = threading.RLock()    # config file

STREAM_STATS = {
    'total_served': 0,
    'redirects': 0,
    'proxied': 0,
    'remuxed': 0
}

_update_id_lock = threading.Lock()
_SYSTEM_UPDATE_ID = int(time.time()) & 0xFFFFFFFF
_update_id_callback = None

def set_system_update_callback(cb):
    global _update_id_callback
    with _update_id_lock:
        _update_id_callback = cb

def get_system_update_id():
    with _update_id_lock:
        return _SYSTEM_UPDATE_ID

def bump_system_update_id():
    global _SYSTEM_UPDATE_ID
    with _update_id_lock:
        _SYSTEM_UPDATE_ID = (_SYSTEM_UPDATE_ID + 1) & 0xFFFFFFFF
        new_id = _SYSTEM_UPDATE_ID
        cb = _update_id_callback
    if cb:
        try:
            cb(new_id)
        except Exception:
            pass
    return new_id

def xml_escape(text):
    """Utility to escape special characters for XML/HTML safe output."""
    if not text:
        return ""
    return (str(text)
            .replace('&', '&amp;')
            .replace('<', '&lt;')
            .replace('>', '&gt;')
            .replace('"', '&quot;')
            .replace("'", '&apos;'))

def short(s, limit=32):
    """Tiny helper to truncate strings (like URLs) for logs."""
    s = str(s)
    return s[:limit] + "..." if len(s) > limit else s

def record_stream_event(event_type):
    """Thread-safely increments playback statistics counters."""
    with _stats_lock:
        STREAM_STATS['total_served'] += 1
        if event_type in STREAM_STATS:
            STREAM_STATS[event_type] += 1

def load_config(force_reload=False):
    global _CONFIG_CACHE
    with _config_lock:
        if _CONFIG_CACHE is None or force_reload:
            config = configparser.ConfigParser()
            config.optionxform = str
            if os.path.exists(CONFIG_FILE):
                log(_LOG_SRC, f"Loading configuration from {CONFIG_FILE}", "load_config", level=5, type='D')
                try:
                    config.read(CONFIG_FILE, encoding='utf-8')
                except (configparser.DuplicateOptionError, configparser.DuplicateSectionError) as e:
                    log(_LOG_SRC, f"Duplicate entry in yt-dlna.conf (line {e}). Using last occurrence; please clean up file.", "load_config", level=2, type='W')
                    config = configparser.ConfigParser(strict=False)
                    config.optionxform = str
                    config.read(CONFIG_FILE, encoding='utf-8')
            else:
                log("utils", "Configuration file not found, using defaults.", level=2, type='W')
            _CONFIG_CACHE = config
        else:
            log(_LOG_SRC, "Using cached configuration", "load_config", level=5, type='D')
    return _CONFIG_CACHE

def set_verbosity(val):
    global _LOG_VERBOSITY
    _LOG_VERBOSITY = val

def get_verbosity():
    global _LOG_VERBOSITY
    if _LOG_VERBOSITY is None:
        try:
            conf = load_config()
            _LOG_VERBOSITY = conf.getint('general', 'verbosity', fallback=3)
        except Exception:
            _LOG_VERBOSITY = 3
    return _LOG_VERBOSITY

def log(source, message, context=None, level=3, type='I'):
    global _LOG_VERBOSITY, _LOG_COUNTER

    # lazy loading
    if _LOG_VERBOSITY is None:
        _LOG_VERBOSITY = 3

        try:
            conf = load_config()
            _LOG_VERBOSITY = conf.getint('general', 'verbosity', fallback=3)
        except Exception:
            pass

    is_visible = False
    if level == 0:
        # 0 is always visible, also in quiet mode
        is_visible = True
    elif level > 0:
        # positive: visible if verbosity is high enough
        is_visible = (_LOG_VERBOSITY >= level)
    else:
        # negative: visible only if verbosity is exactly the absolute value
        is_visible = (_LOG_VERBOSITY == abs(level))

    if not is_visible:
        return

    _LOG_COUNTER += 1

    # --- formatted log entry for tty (colored) / journald (plain)
    label = f"[{source}:{context}]" if context else f"[{source}]"
    
    styles = {
        'E': ('Error: ', '\033[91m'),   # red
        'W': ('Warning: ', '\033[93m'), # yellow
        'I': ('', ''),                  # no color
        'S': ('', '\033[92m'),          # green (success)
        'D': ('Debug: ', '\033[90m'),   # grey
    }
    category, color = styles.get(type, ('', ''))

    colored_line = f"{label} {color}{category}{message}\033[39m"

    if _USE_COLOR:
        print(colored_line, flush=True)
    else:
        print(f"{label} {category}{message}", flush=True)

    # --- structured log entry for web UI / SSE endpoint
    if not _LISTENERS and len(_LOG_BUFFER) == _LOG_BUFFER.maxlen:
        # skip if noone is watching the dashboard
        return 

    entry = {
        "id": _LOG_COUNTER,
        "t":  time.time(),
        "s":  source,
        "c":  context,
        "m":  message,
        "l":  level,
        "y":  type
    }
    
    _LOG_BUFFER.append(entry)

    # push log lines to SSE subscribers for live logging in the web UI
    json_str = json.dumps(entry)
    for q in _LISTENERS[:]:
        try:
            q.put_nowait((_LOG_COUNTER, json_str))
        except queue.Full:
            pass 

def get_buffered_logs():
    return list(_LOG_BUFFER)

def subscribe_logs():
    """Public API to register a new SSE listener for the logs."""
    q = queue.Queue(maxsize=1000)
    _LISTENERS.append(q)
    return q

def unsubscribe_logs(q):
    """Public API to remove an SSE listener of the logs."""
    if q in _LISTENERS:
        _LISTENERS.remove(q)

def get_library(force_reload=False):
    """
    Returns the playlists library from RAM.
    Only reads from disk if cache is empty, force_reload is True, or if
    file was externally modified.
    """
    global _LIBRARY_CACHE, _LIBRARY_MTIME
    with _file_lock:
        current_mtime = os.path.getmtime(JSON_PATH) if os.path.exists(JSON_PATH) else 0

        # reload if cache is empty, if forced, or if file modified on disk by another process
        if _LIBRARY_CACHE is None or force_reload or (current_mtime > _LIBRARY_MTIME):
            if os.path.exists(JSON_PATH):
                try:
                    with open(JSON_PATH, 'r', encoding='utf-8') as f:
                        _LIBRARY_CACHE = json.load(f)
                    _LIBRARY_MTIME = current_mtime
                except Exception as e:
                    log("utils", f"Error reading library: {e}", context="cache", level=1, type='E')
                    _LIBRARY_CACHE = {}
            else:
                _LIBRARY_CACHE = {}
                _LIBRARY_MTIME = 0
                
    return _LIBRARY_CACHE

def _load_cache_locked():
    """Loads urlcache.json into RAM (caller must hold _cache_file_lock)."""
    global _CACHE_DATA, _CACHE_MTIME
    current_mtime = os.path.getmtime(CACHE_PATH) if os.path.exists(CACHE_PATH) else 0
    if _CACHE_DATA is None or current_mtime != _CACHE_MTIME:
        if os.path.exists(CACHE_PATH):
            try:
                with open(CACHE_PATH, 'r', encoding='utf-8') as f:
                    _CACHE_DATA = json.load(f)
                _CACHE_MTIME = current_mtime
            except Exception as e:
                log("utils", f"Error reading URL cache: {e}", context="cache", level=1, type='E')
                _CACHE_DATA = {}
                _CACHE_MTIME = current_mtime
        else:
            _CACHE_DATA = {}
            _CACHE_MTIME = 0
    return _CACHE_DATA

def get_cache_count():
    with _cache_file_lock:
        return len(_load_cache_locked())

def _update_config_file(updates_dict, add_to_top_keys=None):
    """
    Config file writer: Performs non-destructive line-by-line updates to yt-dlna.conf.
    Preserves all comments, indentation, and formatting.
    updates_dict: { 'section_name': { 'key': 'value', ... }, ... }
    If a value in updates_dict is None, the key is deleted from the file.
    """
    if not os.path.exists(CONFIG_FILE): return
    if add_to_top_keys is None:
        add_to_top_keys = set()

    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    new_lines = []
    current_section = None
    seen_keys = set()
    processed_sections = set()

    for line in lines:
        stripped = line.strip()
        
        if stripped.startswith('[') and stripped.endswith(']'):
            # before leaving previous section, add missing (new) keys
            if current_section in updates_dict:
                trailing_blanks = []
                while new_lines and not new_lines[-1].strip():
                    trailing_blanks.append(new_lines.pop())

                # append new keys
                for k, v in updates_dict[current_section].items():
                    if k not in seen_keys and v is not None:
                        new_lines.append(f"{k} = {v}\n")

                # restore the trailing blank lines (preserving section spacing)
                while trailing_blanks:
                    new_lines.append(trailing_blanks.pop())
            
            current_section = stripped[1:-1].strip()
            processed_sections.add(current_section)
            seen_keys = set()
            new_lines.append(line)

            # add keys selected for adding to top directly below section header
            if current_section in updates_dict:
                for k in add_to_top_keys:
                    if k in updates_dict[current_section] and updates_dict[current_section][k] is not None:
                        new_lines.append(f"{k} = {updates_dict[current_section][k]}\n")
                        seen_keys.add(k)
            continue

        # if we are in a section targeted for updates
        if current_section in updates_dict and '=' in line and not stripped.startswith(('#', ';')):
            key_part, _ = line.split('=', 1)
            key = key_part.strip()
            
            if key in updates_dict[current_section]:
                # skip if already added to the top of the section
                if key in add_to_top_keys:
                    continue

                seen_keys.add(key)
                new_val = updates_dict[current_section][key]
                
                if new_val is None:
                    continue

                indent = line[:len(line) - len(line.lstrip())]
                new_lines.append(f"{indent}{key} = {new_val}\n")
                continue

        new_lines.append(line)

    # handle end of file for the last section
    if current_section in updates_dict:
        trailing_blanks = []
        while new_lines and not new_lines[-1].strip():
            trailing_blanks.append(new_lines.pop())

        for k, v in updates_dict[current_section].items():
            if k not in seen_keys and v is not None:
                new_lines.append(f"{k} = {v}\n")

        while trailing_blanks:
            new_lines.append(trailing_blanks.pop())

    # add new sections
    for sec_name, key_dict in updates_dict.items():
        if sec_name not in processed_sections:
            new_lines.append(f"\n[{sec_name}]\n")
            for k, v in key_dict.items():
                if v is not None:
                    new_lines.append(f"{k} = {v}\n")

    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        f.writelines(new_lines)

    load_config(force_reload=True)

def update_config_from_dict(parsed_data):
    """Updates the config using a nested dictionary structure."""
    updates = {}
    for sec, keys in parsed_data.items():
        if isinstance(keys, dict):
            updates[sec] = {k: (str(v) if v is not None else None) for k, v in keys.items()}
    _update_config_file(updates)

def update_config_single_key(section, key, value, add_to_top=False):
    """Updates or adds a single key in a specific section."""
    val = str(value) if value is not None else None
    top_keys = {key} if add_to_top else set()
    _update_config_file({section: {key: val}}, add_to_top_keys=top_keys)

def rename_config_section(old_section, new_section):
    """Renames section header while preserving all other file content."""
    if not os.path.exists(CONFIG_FILE):
        return

    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    old_h = f"[{old_section}]"
    new_h = f"[{new_section}]"
    found = False

    new_lines = []
    for line in lines:
        if line.strip() == old_h:
            indent = line[:len(line) - len(line.lstrip())]
            new_lines.append(f"{indent}{new_h}\n")
            found = True
        else:
            new_lines.append(line)

    if not found:
        raise Exception(f"Section {old_h} not found in config file.")

    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        f.writelines(new_lines)
    
    load_config(force_reload=True)

def reorder_config_sections(section_prefix, new_order_names):
    """Reorders config sections while keeping comments in place."""
    if not os.path.exists(CONFIG_FILE):
        return

    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    target_prefix = section_prefix if section_prefix.endswith(':') else f"{section_prefix}:"

    # index of the first target section header, lines (comments) above it never move
    anchor_idx = -1
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(f"[{target_prefix}") and stripped.endswith(']'):
            anchor_idx = i
            break

    if anchor_idx == -1:
        return

    # header_lines contains everything including the general documentation
    header_lines = lines[:anchor_idx]
    # moving_lines contains the sections we actually want to shuffle
    moving_lines = lines[anchor_idx:]

    # parse moving_lines into blocks
    blocks = []
    current_section = None
    current_block_lines = []
    comment_buffer = []

    for line in moving_lines:
        stripped = line.strip()
        if stripped.startswith('[') and stripped.endswith(']'):
            if current_section:
                blocks.append((current_section, current_block_lines))
            current_section = stripped[1:-1].strip()
            current_block_lines = comment_buffer + [line]
            comment_buffer = []
        elif stripped.startswith(('#', ';')) or not stripped:
            comment_buffer.append(line)
        else:
            current_block_lines.extend(comment_buffer)
            comment_buffer = []
            current_block_lines.append(line)

    if current_section:
        blocks.append((current_section, current_block_lines + comment_buffer))

    # reorder logic
    target_blocks_map = {}
    other_blocks = []
    for name, lines_list in blocks:
        if name.startswith(target_prefix):
            display_name = name.replace(target_prefix, '')
            target_blocks_map[display_name] = lines_list
        else:
            other_blocks.append((name, lines_list))

    # reassemble
    new_lines = []
    new_lines.extend(header_lines)
    
    for name in new_order_names:
        if name in target_blocks_map:
            new_lines.extend(target_blocks_map[name])
            del target_blocks_map[name]
    
    for name in target_blocks_map:
        new_lines.extend(target_blocks_map[name])
    for _, lines_list in other_blocks:
        new_lines.extend(lines_list)

    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        f.writelines(new_lines)

    load_config(force_reload=True)

def delete_config_section(section_name):
    """Removes a section and its keys from the INI, preserving all other sections and comments."""
    if not os.path.exists(CONFIG_FILE):
        return

    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    new_lines = []
    skip = False
    target_header = f"[{section_name}]"

    for line in lines:
        stripped = line.strip()
        # if we hit the target section, start skipping
        if stripped == target_header:
            skip = True
            continue
        # if we are skipping and hit a NEW section, stop skipping
        if skip and stripped.startswith('[') and stripped.endswith(']'):
            skip = False
        
        if not skip:
            new_lines.append(line)

    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        f.writelines(new_lines)
    
    load_config(force_reload=True)

def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def get_stream_base_url():
    config = load_config()
    base = config.get('dlna', 'stream_url_base', fallback='').strip()
    if not base:
        ip = get_local_ip()
        port = config.get('proxy', 'proxy_port', fallback='5000')
        base = f"http://{ip}:{port}"
    return base

def get_stream_pattern():
    config = load_config()
    pattern = config.get('dlna', 'stream_url_pattern', fallback='').strip()
    if not pattern:
        pattern = config.get('proxy', 'proxy_url_pattern', fallback='/play/{service}/{video_id}')
    return pattern

DUMMY_FORMATS = {
    'mp3': ('dummy.mp3', 'audio/mpeg', 'http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000', 'DLNA.ORG_PN=MP3;DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000', 'object.item.audioItem.musicTrack'),
    'm4a': ('dummy.m4a', 'audio/mp4', 'http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000', 'DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000', 'object.item.audioItem.musicTrack'),
    'ts': ('dummy.ts', 'video/mpeg', 'http-get:*:video/mpeg:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000', 'DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000', 'object.item.videoItem.movie'),
}

def get_dummy_info(fmt_override=None):
    """Returns (path, mime, protocol_info, content_features, upnp_class) for dummy_format."""
    fmt = (fmt_override or load_config().get('dlna', 'dummy_format', fallback='mp3')).strip().lower() or 'mp3'
    if fmt not in DUMMY_FORMATS:
        fmt = 'mp3'
    fname, mime, proto, features, upnp_class = DUMMY_FORMATS[fmt]
    path = os.path.join(SCRIPT_DIR, 'assets', fname)
    if fmt != 'mp3' and not os.path.exists(path):
        fname, mime, proto, features, upnp_class = DUMMY_FORMATS['mp3']
        path = os.path.join(SCRIPT_DIR, 'assets', fname)
    return path, mime, proto, features, upnp_class

def get_mode_url_pattern(mode='default'):
    config = load_config()
    mode = (mode or 'default').strip().lower()
    default_pattern = get_stream_pattern()
    mode_pattern_map = {
        'default': default_pattern,
        'redirect': config.get('proxy', 'proxy_url_pattern_redirect', fallback='/redirect/{service}/{video_id}'),
        'proxy': config.get('proxy', 'proxy_url_pattern_proxy', fallback='/proxy/{service}/{video_id}'),
        'remux': config.get('proxy', 'proxy_url_pattern_remux', fallback='/remux/{service}/{video_id}'),
        'remux_mp4': config.get('proxy', 'proxy_url_pattern_remux_mp4', fallback='/remux/mp4/{service}/{video_id}'),
        'remux_ts': config.get('proxy', 'proxy_url_pattern_remux_ts', fallback='/remux/ts/{service}/{video_id}'),
        'no-remux': config.get('proxy', 'proxy_url_pattern_no_remux', fallback='/no-remux/{service}/{video_id}'),
        'redirect-no-remux': config.get('proxy', 'proxy_url_pattern_redirect_no_remux', fallback='/redirect-no-remux/{service}/{video_id}'),
        'proxy-no-remux': config.get('proxy', 'proxy_url_pattern_proxy_no_remux', fallback='/proxy-no-remux/{service}/{video_id}'),
        'audio': config.get('proxy', 'proxy_url_pattern_audio', fallback='/audio/{service}/{video_id}'),
        'redirect-audio': config.get('proxy', 'proxy_url_pattern_redirect_audio', fallback='/redirect-audio/{service}/{video_id}'),
        'proxy-audio': config.get('proxy', 'proxy_url_pattern_proxy_audio', fallback='/proxy-audio/{service}/{video_id}'),
    }
    return mode_pattern_map.get(mode, default_pattern)

def build_proxy_url(video_id, service_name='auto', mode='default', base_url=None):
    if base_url is None:
        base_url = get_stream_base_url()
    pattern = get_mode_url_pattern(mode)
    encoded_v_id = urllib.parse.quote(str(video_id), safe='')
    route = (pattern
             .replace('{service}', str(service_name or 'auto'))
             .replace('{video_id}', encoded_v_id))
    if not route.startswith('/'):
        route = '/' + route
    return f"{base_url}{route}"

def refresh_library_proxy_urls():
    """Rewrites proxy_url and mode in playlists.json to match current yt-dlna.conf settings."""
    if not os.path.exists(JSON_PATH):
        return
    playlists_cfg = {pl['title']: pl for pl in get_playlists_config()}
    base_url = get_stream_base_url()
    changed = False

    with _file_lock:
        library = get_library(force_reload=True)
        for title, pl_data in library.items():
            if not isinstance(pl_data, dict):
                continue
            cfg = playlists_cfg.get(title)
            if not cfg:
                continue
            pl_service = cfg['service']
            pl_mode = cfg.get('mode', 'default')
            if pl_data.get('service') != pl_service:
                pl_data['service'] = pl_service
                changed = True
            for item in pl_data.get('items', []):
                if not isinstance(item, dict) or item.get('is_error'):
                    continue
                v_id = item.get('id')
                if not v_id:
                    continue
                new_url = build_proxy_url(v_id, service_name=pl_service, mode=pl_mode, base_url=base_url)
                if item.get('proxy_url') != new_url:
                    item['proxy_url'] = new_url
                    changed = True

        if changed:
            replace_save_json(JSON_PATH, library, indent=4)
            get_library(force_reload=True)
            bump_system_update_id()
            log(_LOG_SRC, "Updated proxy URLs in playlists.json to match configuration.", "library", level=4)

def format_duration_display(seconds):
    if not seconds or seconds == 'unknown':
        return ""
    try:
        sec = int(seconds)
        m, s = divmod(sec, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m}:{s:02d}"
    except Exception:
        return str(seconds)

def format_duration_dlna(seconds):
    if not seconds or seconds == 'unknown':
        return ""
    try:
        sec = int(seconds)
        m, s = divmod(sec, 60)
        h, m = divmod(m, 60)
        return f"{h:02d}:{m:02d}:{s:02d}.000"
    except Exception:
        return ""

def get_secure_path(relative_path, check_exists=False):
    """
    Resolves a relative path within the data/ directory.
    Returns (absolute_path, error_message).
    """
    # deny absolute paths from web UI
    if os.path.isabs(relative_path):
        return None, "Absolute paths are not permitted."

    # block directory traversals
    jail = os.path.abspath(DATA_DIR)
    target = os.path.abspath(os.path.join(CONFIG_DIR, relative_path))

    try:
        if os.path.commonpath([jail, target]) != jail:
            return None, "Access Denied: Path must be within 'data/'."
    except ValueError:
        return None, "Invalid path location."

    if check_exists and os.path.exists(target):
        return None, f"File '{os.path.basename(target)}' already exists."

    return target, None

# --- service configuration helpers ---

def get_service_config(service_name='auto'):
    config = load_config()
    service_name = (service_name or 'auto').strip().lower()
    service_section = f"services:{service_name}"
    
    # default fallbacks from [services] and [proxy]
    global_use_pl_cookies = config.getboolean('services', 'use_cookies_for_playlists', fallback=True)
    global_use_pb_cookies = config.getboolean('services', 'use_cookies_for_playback', fallback=False)
    global_cookie_path = config.get('services', 'cookie_path', fallback='data/cookies.txt').strip()
    global_fmt = config.get('services', 'format', fallback='b[ext=mp4][protocol^=http]/18/b/best').strip()
    global_fmt_dash = config.get('services', 'format_dash', fallback='').strip()
    global_fmt_audio = config.get('services', 'format_audio', fallback='').strip() or 'ba[ext=m4a]/ba[acodec^=mp4a]/ba[ext=mp3]/ba'
    global_title_fmt = config.get('services', 'title_format', fallback='{index}. {channel}: {title} ({duration})').strip()
    
    global_enable_cache = config.getboolean('proxy', 'enable_cache', fallback=True)
    global_default_ttl = config.getint('proxy', 'default_cache_ttl', fallback=14400)
    
    if service_section in config:
        sec = config[service_section]
        use_pl_cookies = config.getboolean(service_section, 'use_cookies_for_playlists', fallback=global_use_pl_cookies)
        use_pb_cookies = config.getboolean(service_section, 'use_cookies_for_playback', fallback=global_use_pb_cookies)
        cookie_path = sec.get('cookie_path', fallback=global_cookie_path).strip()
        enable_cache = config.getboolean(service_section, 'enable_cache', fallback=global_enable_cache)
        cache_ttl = config.getint(service_section, 'cache_ttl', fallback=global_default_ttl)
        extractor_raw = sec.get('extractor', fallback='').strip().lower()
        extractor = extractor_raw if extractor_raw else (None if service_name == 'auto' else service_name)
        fmt = sec.get('format', fallback=global_fmt).strip()
        fmt_dash = sec.get('format_dash', fallback=global_fmt_dash).strip()
        fmt_audio = sec.get('format_audio', fallback=global_fmt_audio).strip() or global_fmt_audio
        title_fmt = sec.get('title_format', fallback=global_title_fmt).strip()
    else:
        use_pl_cookies = global_use_pl_cookies
        use_pb_cookies = global_use_pb_cookies
        cookie_path = global_cookie_path
        enable_cache = global_enable_cache
        cache_ttl = 18000 if service_name in ('youtube', 'auto') else global_default_ttl
        # set to None means yt-dlp auto-selects extractor
        extractor = None if service_name == 'auto' else ('youtube' if service_name == 'youtube' else service_name)
        fmt = global_fmt
        fmt_dash = global_fmt_dash
        fmt_audio = global_fmt_audio
        title_fmt = global_title_fmt
        
    return {
        'service': service_name,
        'extractor': extractor,
        'format': fmt,
        'format_dash': fmt_dash,
        'format_audio': fmt_audio,
        'use_cookies_for_playlists': use_pl_cookies,
        'use_cookies_for_playback': use_pb_cookies,
        'cookie_path': cookie_path,
        'enable_cache': enable_cache,
        'cache_ttl': cache_ttl,
        'title_format': title_fmt
    }

# --- playlist configuration helpers ---

def get_playlists_config():
    config = load_config()
    default_service = config.get('playlists', 'default_service', fallback='auto').strip().lower()
    global_limit = config.getint('playlists', 'limit_items', fallback=0)
    global_sort = config.get('playlists', 'sort_by', fallback='none').strip().lower()
    playlists = []
    
    for section in config.sections():
        if section.startswith('playlists:'):
            title = section.split('playlists:', 1)[1].strip()
            sec = config[section]
            service = sec.get('service', fallback=default_service).strip().lower()
            mode = sec.get('mode', fallback='default').strip().lower() or 'default'
            url = sec.get('url', fallback='').strip()
            limit_items = sec.getint('limit_items', fallback=global_limit)
            sort_by = sec.get('sort_by', fallback=global_sort).strip().lower()
            is_enabled = config.getboolean(section, 'enabled', fallback=True)
            if url:
                playlists.append({
                    'title': title,
                    'service': service,
                    'mode': mode,
                    'url': url,
                    'limit_items': limit_items,
                    'sort_by': sort_by,
                    'enabled': is_enabled
                })
    return playlists

def get_custom_playlists_registry():
    """Returns a list of custom playlist definitions from yt-dlna.conf."""
    config = load_config()
    registry = []
    for section in config.sections():
        if section.startswith('custom_playlists:'):
            name = section.replace('custom_playlists:', '').strip()
            registry.append({
                'name': name,
                'enabled': config.getboolean(section, 'enabled', fallback=True),
                'file': config.get(section, 'playlist_file', fallback='').strip(),
                'precache': config.getboolean(section, 'precache', fallback=False)
            })
    return registry

# --- playlist item formatting helper ---

def format_item_title(entry, enum_idx=1):
    """Formats display title for a video entry using the service's configured title_format template."""
    if not isinstance(entry, dict):
        return 'Video'

    raw_title = entry.get('title', 'Video')
    raw_channel = entry.get('channel', '')
    duration_sec = entry.get('duration')
    service_name = entry.get('service', 'auto')

    srv_cfg = get_service_config(service_name)
    fmt_template = srv_cfg['title_format']

    # determine playlist index (use pl_index from json if available, else loop counter)
    idx_num = entry.get('pl_index')
    if idx_num is None:
        idx_num = enum_idx
    idx_str = f"{idx_num:02d}"

    disp_duration = format_duration_display(duration_sec)

    try:
        formatted_title = fmt_template.format(
            index=idx_str,
            channel=raw_channel,
            title=raw_title,
            duration=disp_duration
        ).replace('()', '').replace('[]', '').strip()
    except Exception:
        formatted_title = f"{idx_str}. {raw_title}"

    return formatted_title

# --- CDN URL cache helpers ---

def normalize_cache_key(video_id):
    """Normalizes standard YouTube video URLs to their 11-char ID for consistent urlcache keys."""
    if not video_id:
        return video_id
    key = urllib.parse.unquote(str(video_id)).strip()
    if not (key.startswith('http://') or key.startswith('https://')):
        return key
    try:
        parsed = urllib.parse.urlparse(key)
        host = (parsed.hostname or '').lower()
        if host.startswith('www.'):
            host = host[4:]
        if host == 'youtu.be':
            cand = parsed.path.lstrip('/').split('/', 1)[0]
            if len(cand) == 11 and all(c.isalnum() or c in '_-' for c in cand):
                return cand
        elif host in ('youtube.com', 'm.youtube.com', 'music.youtube.com'):
            if parsed.path == '/watch':
                v = urllib.parse.parse_qs(parsed.query).get('v', [None])[0]
                if v and len(v) == 11 and all(c.isalnum() or c in '_-' for c in v):
                    return v
            else:
                parts = [p for p in parsed.path.split('/') if p]
                if len(parts) >= 2 and parts[0] in ('shorts', 'embed', 'live'):
                    cand = parts[1]
                    if len(cand) == 11 and all(c.isalnum() or c in '_-' for c in cand):
                        return cand
    except Exception:
        pass
    return key

def get_cached_url(video_id, service_name='auto', min_remaining_ttl=0):
    video_id = normalize_cache_key(video_id)
    srv_cfg = get_service_config(service_name)
    if not srv_cfg['enable_cache']:
        return None
    
    ttl = srv_cfg['cache_ttl']
    
    if not os.path.exists(CACHE_PATH):
        return None
        
    with _cache_file_lock:
        try:
            cache = _load_cache_locked()
            entry = cache.get(video_id)
            if entry:
                cached_time = entry.get('timestamp', 0)
                # ttl == 0 indicates infinite cache
                if ttl == 0:
                    return dict(entry)

                now = time.time()
                field_ts = entry.get('timestamps')
                if isinstance(field_ts, dict):
                    filtered = dict(entry)
                    has_media = False
                    for field in ('url', 'audio_url', 'video_url'):
                        if filtered.get(field):
                            ts = field_ts.get(field, cached_time)
                            if (ttl - (now - ts)) > min_remaining_ttl:
                                has_media = True
                            else:
                                filtered.pop(field, None)
                                if field == 'video_url':
                                    filtered['is_dash'] = False
                    if has_media:
                        return filtered
                    return None

                remaining_ttl = ttl - (now - cached_time)
                if remaining_ttl > min_remaining_ttl:
                    return dict(entry)
        except Exception:
            pass
    return None

def set_cached_url(video_id, entry_data, service_name='auto'):
    global _CACHE_DATA, _CACHE_MTIME
    video_id = normalize_cache_key(video_id)
    srv_cfg = get_service_config(service_name)
    if not srv_cfg['enable_cache']:
        return

    with _cache_file_lock:
        cache = dict(_load_cache_locked())

        now = time.time()
        if isinstance(entry_data, dict):
            cache_entry = dict(entry_data)
            cache_entry['timestamp'] = now
            cache_entry['service'] = service_name
        else:
            cache_entry = {
                'url': entry_data,
                'timestamp': now,
                'service': service_name
            }

        # track per-field timestamps so carried-over URLs never extend past their original TTL
        timestamps = {f: now for f in ('url', 'audio_url', 'video_url') if cache_entry.get(f)}

        # preserve complementary video/audio fields if an existing entry is still fresh
        existing = cache.get(video_id)
        ttl = srv_cfg['cache_ttl']
        if isinstance(existing, dict) and isinstance(cache_entry, dict) and existing.get('service', service_name) == service_name:
            existing_ts_map = existing.get('timestamps') if isinstance(existing.get('timestamps'), dict) else {}
            fallback_ts = existing.get('timestamp', 0)
            for field in ('url', 'audio_url', 'video_url'):
                if field not in cache_entry and existing.get(field):
                    f_ts = existing_ts_map.get(field, fallback_ts)
                    if (ttl == 0) or ((now - f_ts) < ttl):
                        cache_entry[field] = existing[field]
                        timestamps[field] = f_ts
                        if field == 'video_url' and existing.get('is_dash'):
                            cache_entry['is_dash'] = True

        if isinstance(existing, dict) and not cache_entry.get('duration') and existing.get('duration'):
            cache_entry['duration'] = existing['duration']

        if timestamps:
            cache_entry['timestamps'] = timestamps

        cache[video_id] = cache_entry

        if replace_save_json(CACHE_PATH, cache, indent=2):
            _CACHE_DATA = cache
            _CACHE_MTIME = os.path.getmtime(CACHE_PATH) if os.path.exists(CACHE_PATH) else 0

def invalidate_cached_url(video_id):
    global _CACHE_DATA, _CACHE_MTIME
    video_id = normalize_cache_key(video_id)
    with _cache_file_lock:
        try:
            cache = _load_cache_locked()
            if video_id in cache:
                cache = dict(cache)
                del cache[video_id]
                if replace_save_json(CACHE_PATH, cache, indent=2):
                    _CACHE_DATA = cache
                    _CACHE_MTIME = os.path.getmtime(CACHE_PATH) if os.path.exists(CACHE_PATH) else 0
        except Exception:
            pass

def purge_cdn_cache():
    """Purges CDN URL cache and wipes urlcache.json."""
    global _CACHE_DATA, _CACHE_MTIME
    with _cache_file_lock:
        success = replace_save_json(CACHE_PATH, {}, indent=2)
        if not success:
            return False
        _CACHE_DATA = {}
        _CACHE_MTIME = os.path.getmtime(CACHE_PATH) if os.path.exists(CACHE_PATH) else 0
    log(_LOG_SRC, "CDN URL cache purged successfully.", "cache", type='S')
    return True

def purge_playlist_library():
    """Purges playlist library and wipes playlists.json."""
    global _LIBRARY_CACHE, _LIBRARY_MTIME
    with _file_lock:
        success = replace_save_json(JSON_PATH, {}, indent=4)
        if not success:
            return False
        _LIBRARY_CACHE = {}
        _LIBRARY_MTIME = os.path.getmtime(JSON_PATH) if os.path.exists(JSON_PATH) else 0
        bump_system_update_id()

    log(_LOG_SRC, "Playlist library purged successfully.", "library", type='S')
    return True

def replace_save_json(file_path, data, indent=4):
    tmp_path = f"{file_path}.tmp"
    try:
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=indent, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(15):
            try:
                os.replace(tmp_path, file_path)
                return True
            except (PermissionError, OSError):
                if attempt < 14:
                    time.sleep(0.1)
                else:
                    raise
        return True
    except Exception as e:
        log("utils", f"Save failed for {file_path}: {e}", level=1, type='E')
        if os.path.exists(tmp_path):
            try: os.remove(tmp_path)
            except: pass
        return False

# --- yt-dlp extraction helper ---

def extract_youtube_info(url, extra_opts=None, use_cookies=True, cookie_path=None):
    """Extracts metadata or stream info for a single URL or a list of URLs in batch."""
    config = load_config()
    mode = config.get('yt-dlp', 'mode', fallback='import').strip().lower()
    
    if not cookie_path:
        cookie_path = config.get('services', 'cookie_path', fallback='data/cookies.txt').strip()
        
    if cookie_path and not os.path.isabs(cookie_path):
        cookie_path = os.path.join(CONFIG_DIR, cookie_path)
        
    has_cookies = use_cookies and bool(cookie_path) and os.path.exists(cookie_path)
    active_cookie_file = cookie_path if has_cookies else None

    if mode == 'import':
        ydl_opts = {
            'quiet': True,
            'cookiefile': active_cookie_file
        }
        if extra_opts:
            ydl_opts.update(extra_opts)
            if 'ies' in ydl_opts:
                ies_list = ydl_opts.pop('ies')
                if ies_list and ies_list[0]:
                    ydl_opts['allowed_extractors'] = [f"(?i){ie}.*" for ie in ies_list]

        # --- debug output ---
        log(_LOG_SRC, f"yt-dlp module call for: {url}", "yt-dlp", level=5, type='D')
        log(_LOG_SRC, f"Effective options: {ydl_opts}", "yt-dlp", level=5, type='D')
            
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            if isinstance(url, list):
                results = []
                for u in url:
                    try:
                        results.append(ydl.extract_info(u, download=False))
                    except Exception as e:
                        log(_LOG_SRC, f"Batch item extraction failed for {u}: {e}", "yt-dlp", level=1, type='E')
                        results.append(None)
                return results
            else:
                return ydl.extract_info(url, download=False)
    else:
        exec_path = config.get('yt-dlp', 'executable_path', fallback='yt-dlp')
        cmd = [exec_path, '--dump-json']
        stdin_input = None
        
        if isinstance(url, list):
            cmd.extend(['--batch-file', '-'])
            stdin_input = '\n'.join(url)
        else:
            cmd.append(url)
            
        if active_cookie_file:
            cmd.extend(['--cookies', active_cookie_file])
            
        if extra_opts:
            if extra_opts.get('extract_flat'):
                cmd.append('--flat-playlist')
            if extra_opts.get('playlistreverse'):
                cmd.append('--playlist-reverse')
            if extra_opts.get('playlist_items'):
                cmd.extend(['--playlist-items', str(extra_opts['playlist_items'])])
            if extra_opts.get('playlistend') and extra_opts['playlistend'] > 0:
                cmd.extend(['--playlist-end', str(extra_opts['playlistend'])])
            if 'format' in extra_opts:
                cmd.extend(['-f', extra_opts['format']])
            # only add --use-extractors if an explicit extractor is defined
            if 'ies' in extra_opts and extra_opts['ies'] and extra_opts['ies'][0]:
                ie_regexes = [f"(?i){ie}.*" for ie in extra_opts['ies']]
                cmd.extend(['--use-extractors', ','.join(ie_regexes)])

            if 'extractor_args' in extra_opts:
                for extractor, args in extra_opts['extractor_args'].items():
                    arg_strings = []
                    for arg_key, arg_val in args.items():
                        val_str = ','.join(arg_val) if isinstance(arg_val, list) else str(arg_val)
                        arg_strings.append(f"{arg_key}={val_str}")
                    if arg_strings:
                        cmd.extend(['--extractor-args', f"{extractor}:{';'.join(arg_strings)}"])

        # --- debug output ---
        log(_LOG_SRC, f"Calling command: {' '.join(cmd)}", "yt-dlp", level=5, type='D')
        if stdin_input:
            log(_LOG_SRC, f"CLI stdin (batch): {stdin_input[:200]}...", "yt-dlp", level=5, type='D')
            
        result = subprocess.run(
            cmd, 
            input=stdin_input, 
            stdout=subprocess.PIPE, 
            stderr=subprocess.PIPE, 
            text=True
        )
        if result.returncode != 0:
            raise Exception(f"CLI Error: {result.stderr}")
            
        # parse multi-line NDJSON stdout from CLI exec mode
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            return [] if isinstance(url, list) else {}
            
        if isinstance(url, list):
            parsed_items = []
            for line in lines:
                try:
                    parsed_items.append(json.loads(line))
                except Exception:
                    pass
            return parsed_items
        else:
            if len(lines) == 1:
                return json.loads(lines[0])
            try:
                first_obj = json.loads(lines[0])
                if isinstance(first_obj, dict) and 'entries' in first_obj:
                    return first_obj
            except Exception:
                pass
            parsed_entries = []
            for line in lines:
                try:
                    parsed_entries.append(json.loads(line))
                except Exception:
                    pass
            return {'entries': parsed_entries}
