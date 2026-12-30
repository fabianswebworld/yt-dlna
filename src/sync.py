# ==============================================================================
# yt-dlna: src/sync.py
# Lightweight media gateway, proxying streaming playlists to DLNA/UPnP clients
#
# Copyright (c) 2026 Fabian Schneider (@fabianswebworld) and contributors
# Licensed under the MIT License - see LICENSE file for details.
# SPDX-License-Identifier: MIT
# ==============================================================================

import os
import json
import urllib.parse
import threading
import time
import utils
import proxy

_LOG_SRC = __name__

# thread-safe lock for playlist processing (database file writing uses
# shared lock from utils._file_lock since v1.4.0)
_sync_lock = threading.Lock()
_currently_syncing = set()

def is_busy():
    """Returns True if any playlist is currently being synced."""
    with _sync_lock:
        return len(_currently_syncing) > 0

def is_syncing(playlist_name=None):
    """Returns True if the given playlist (or any playlist if None) is currently syncing."""
    if not playlist_name:
        return is_busy()
    key = playlist_name.lower()
    with _sync_lock:
        return (key in _currently_syncing) or (f"custom:{key}" in _currently_syncing)

def run_sync(targets=None):
    config = utils.load_config()
    base_url = utils.get_stream_base_url()
    url_pattern = utils.get_stream_pattern()
    precache_enabled = config.getboolean('sync', 'precache_cdn_urls', fallback=True)
    global_interval = config.getint('sync', 'sync_interval', fallback=3600)
    is_sync_all = (targets is None or len(targets) == 0)
    now = time.time()
    
    # parse targets into a normalized lowercase list if provided
    target_list = []
    if targets:
        if isinstance(targets, str):
            targets = [targets]
        for t in targets:
            for item in t.split(','):
                cleaned = item.strip().lower()
                if cleaned:
                    target_list.append(cleaned)

    playlists = utils.get_playlists_config()

    for pl in playlists:
        if not pl.get('enabled', True):
            # skip syncing if playlist not enabled
            continue 

        folder_name = pl['title']
        service_name = pl['service']
        pl_mode = pl.get('mode', 'default')
        current_pl_interval = int(pl.get('sync_interval', global_interval))
        active_pattern = utils.get_mode_url_pattern(pl_mode)

        # smart target matching: skip playlist if targets specified and matches neither title nor service
        if target_list:
            match_title = folder_name.lower() in target_list
            match_service = service_name.lower() in target_list
            if not (match_title or match_service):
                continue

        # thread-safe check to prevent duplicate concurrent syncs for the same playlist
        folder_key = folder_name.lower()
        with _sync_lock:
            if folder_key in _currently_syncing:
                utils.log(_LOG_SRC, f"Playlist '{folder_name}' is currently being synced. Skipping.", level=2)
                continue
            _currently_syncing.add(folder_key)

        raw_url = pl['url']
        limit_items = pl['limit_items']
        sort_by = pl['sort_by']
        srv_cfg = utils.get_service_config(service_name)
        synced_entry = {}

        try:
            # special handling of services that use the youtube extractor
            if (srv_cfg['extractor'] == 'youtube' or (srv_cfg['extractor'] is None and not (raw_url.startswith('http://') or raw_url.startswith('https://')))):
                if not (raw_url.startswith('http://') or raw_url.startswith('https://')):
                    playlist_url = f"https://www.youtube.com/playlist?list={raw_url}"
                else:
                    playlist_url = raw_url
            else:
                playlist_url = raw_url

            utils.log(_LOG_SRC, f"Indexing '{folder_name}' ({service_name})...")
            
            ydl_opts = {
                'extract_flat': True
            }
            if srv_cfg['extractor']:
                ydl_opts['ies'] = [srv_cfg['extractor']]

            # enable yt-dlp native reverse extraction using negative index slicing for tail items
            if sort_by in ('reverse', 'date', 'date_desc', 'newest'):
                ydl_opts['playlistreverse'] = True
                if limit_items > 0:
                    ydl_opts['playlist_items'] = f"-{limit_items}:"

            # pass approximate_date ONLY if date sorting is requested for youtube
            if sort_by in ('date', 'date_desc', 'date_asc', 'newest', 'oldest') and (srv_cfg['extractor'] in ('youtube', None)):
                ydl_opts['extractor_args'] = {'youtubetab': ['approximate_date']}

            # cap playlistend for standard forward extraction
            if limit_items > 0 and sort_by in ('none', 'default'):
                ydl_opts['playlistend'] = limit_items

            playlist = utils.extract_youtube_info(
                playlist_url, 
                extra_opts=ydl_opts, 
                use_cookies=srv_cfg['use_cookies_for_playlists'],
                cookie_path=srv_cfg['cookie_path']
            )
            video_list = []
            
            if 'entries' in playlist and playlist['entries']:
                # slice entries immediately if no custom sorting is requested
                if limit_items > 0 and sort_by in ('none', 'default'):
                    entries = playlist['entries'][:limit_items]
                else:
                    entries = playlist['entries']
                
                for entry in entries:
                    if entry:
                        # use extractor check to determine short ID vs full URL
                        if srv_cfg['extractor'] == 'youtube':
                            v_id = entry.get('id') or entry.get('url') or 'unknown'
                            web_url = f"https://www.youtube.com/watch?v={v_id}"
                        else:
                            web_url = entry.get('webpage_url') or entry.get('url')
                            if web_url and (web_url.startswith('http://') or web_url.startswith('https://')):
                                v_id = web_url
                            else:
                                v_id = entry.get('id') or 'unknown'

                        raw_title = entry.get('title', 'Unknown Video')
                        clean_title = raw_title.replace('\\"', '"').replace('\\', '')
                        
                        channel_name = entry.get('uploader') or entry.get('channel') or entry.get('uploader_id') or ''
                        duration_sec = entry.get('duration')
                        upload_date = entry.get('upload_date') or entry.get('release_date') or entry.get('timestamp') or ''
                        pl_idx = entry.get('playlist_index') or entry.get('index')
                        
                        item_dict = {
                            "id": v_id,
                            "title": clean_title,
                            "channel": channel_name,
                            "duration": duration_sec,
                            "upload_date": upload_date,
                            "proxy_url": utils.build_proxy_url(v_id, service_name=service_name, mode=pl_mode, base_url=base_url),
                            "web_url": web_url
                        }
                        if pl_idx is not None:
                            item_dict["pl_index"] = pl_idx

                        video_list.append(item_dict)

                # --- apply custom Python sorting if requested
                if sort_by in ('date', 'date_desc', 'newest'):
                    video_list.sort(key=lambda x: str(x.get('upload_date') or ''), reverse=True)
                elif sort_by in ('date_asc', 'oldest'):
                    video_list.sort(key=lambda x: str(x.get('upload_date') or '99999999'))
                elif sort_by in ('title', 'title_asc'):
                    video_list.sort(key=lambda x: str(x.get('title', '')).lower())
                elif sort_by == 'title_desc':
                    video_list.sort(key=lambda x: str(x.get('title', '')).lower(), reverse=True)
                elif sort_by in ('duration', 'duration_desc'):
                    video_list.sort(key=lambda x: int(x.get('duration') or 0), reverse=True)
                elif sort_by == 'duration_asc':
                    video_list.sort(key=lambda x: int(x.get('duration') or 0))

                # --- cap items AFTER sorting to guarantee top N items
                if limit_items > 0:
                    video_list = video_list[:limit_items]

                # --- proactively pre-cache CDN URLs if enabled and missing/expired,
                # --- or expiring within next sync interval
                if precache_enabled and video_list:
                    try:
                        v_ids = [item['id'] for item in video_list]
                        is_audio_pl = pl_mode in ('audio', 'redirect-audio', 'proxy-audio') or any(p in active_pattern for p in ('/play-audio/', '/redirect-audio/', '/proxy-audio/', '/audio/'))
                        utils.log(_LOG_SRC, f"Pre-caching '{folder_name}'...", "cache")
                        proxy.resolve_cdn_urls_batch(
                            v_ids, 
                            service_name=service_name, 
                            min_remaining_ttl=current_pl_interval,
                            force_audio=is_audio_pl
                        )
                        utils.log(_LOG_SRC, f"CDN URL cache updated for playlist '{folder_name}'.", "cache", type='S')
                    except Exception as e:
                        utils.log(_LOG_SRC, f"Error while pre-caching '{folder_name}': {e}", "cache", level=1, type='E')

            synced_entry = {
                folder_name: {
                    "service": service_name,
                    "last_sync": now,
                    "items": video_list
                }
            }

        except Exception as e:
            utils.log(_LOG_SRC, f"Failed to sync '{folder_name}': {e}", level=1, type='E')
            
            # inject explicit failure notification item into library on extraction error
            refresh_url = f"{base_url}/virtual_refresh_stream?playlist={urllib.parse.quote(folder_name)}"
            synced_entry = {
                folder_name: {
                    "service": service_name,
                    "last_sync": now,
                    "items": [{"id": "sync_failed_notice", "title": "[Sync Failed: Check Cookie File / Login Settings]", "proxy_url": refresh_url, "is_error": True}]
                }
            }

        finally:
            # always release folder from active syncing set when finished or on error
            with _sync_lock:
                _currently_syncing.discard(folder_key)

        # --- incremental atomic read-merge-write after each playlist completes
        if synced_entry:
            with utils._file_lock:
                disk_library = utils.get_library(force_reload=True)
                disk_library.update(synced_entry)

                # re-order dictionary keys to match section order in yt-dlna.conf
                ordered_library = {}
                for p in playlists:
                    f_name = p['title']
                    if f_name in disk_library:
                        ordered_library[f_name] = disk_library[f_name]

                utils.replace_save_json(utils.JSON_PATH, ordered_library, indent=4)
                utils.bump_system_update_id()

            utils.log(_LOG_SRC, f"Playlist '{folder_name}' synchronized.", type='S')
            utils.get_library(force_reload=True)

    # --- proactively pre-cache resolving items in enabled custom playlists
    if precache_enabled:
        custom_reg = utils.get_custom_playlists_registry()
        for reg in custom_reg:
            if not reg.get('enabled', True):
                continue

            cpl_name = reg['name']
            is_targeted = target_list and (cpl_name.lower() in target_list)

            if not (is_targeted or (is_sync_all and reg.get('precache', False))):
                continue

            file_path = os.path.join(utils.CONFIG_DIR, reg['file'])
            if not os.path.exists(file_path):
                continue

            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    content = f.read().strip()
                    cpl_data = json.loads(content) if content else []

                nodes_to_check = cpl_data if isinstance(cpl_data, list) else cpl_data.get('children', [])
                root_mode = (cpl_data.get('mode') if isinstance(cpl_data, dict) else None) or 'default'
                resolving_modes = {
                    'default', 'redirect', 'proxy', 'remux', 'remux_mp4', 'remux_ts',
                    'no-remux', 'redirect-no-remux', 'proxy-no-remux',
                    'audio', 'redirect-audio', 'proxy-audio'
                }
                audio_modes = {'audio', 'redirect-audio', 'proxy-audio'}

                items_by_service = {}

                def collect_resolving(nodes, current_mode):
                    for n in nodes:
                        if n.get('type') == 'folder':
                            collect_resolving(n.get('children', []), n.get('mode') or current_mode)
                        else:
                            item_mode = n.get('mode') or current_mode
                            if item_mode in resolving_modes and n.get('url'):
                                srv = n.get('service') or 'auto'
                                is_audio = item_mode in audio_modes
                                items_by_service.setdefault((srv, is_audio), []).append(n['url'])

                collect_resolving(nodes_to_check, root_mode)

                if items_by_service:
                    custom_key = f"custom:{cpl_name.lower()}"
                    with _sync_lock:
                        if custom_key in _currently_syncing:
                            utils.log(_LOG_SRC, f"Custom Playlist '{cpl_name}' is currently being refreshed. Skipping.", "cache", level=2)
                            continue
                        _currently_syncing.add(custom_key)
                    try:
                        utils.log(_LOG_SRC, f"Pre-caching Custom Playlist '{cpl_name}'...", "cache")
                        for (srv, is_audio), urls in items_by_service.items():
                            proxy.resolve_cdn_urls_batch(urls, service_name=srv, min_remaining_ttl=global_interval, force_audio=is_audio)
                        utils.bump_system_update_id()
                        utils.log(_LOG_SRC, f"CDN URL cache updated for Custom Playlist '{cpl_name}'.", "cache", type='S')
                    finally:
                        with _sync_lock:
                            _currently_syncing.discard(custom_key)

            except Exception as e:
                utils.log(_LOG_SRC, f"Error pre-caching Custom Playlist '{cpl_name}': {e}", "cache", level=1, type='E')

    if is_sync_all:
        utils.log(_LOG_SRC, "All playlists synchronized.", type='S')
        if precache_enabled:
            utils.log(_LOG_SRC, "CDN URL cache updated.", "cache", type='S')

def rename_playlist_data(old_name, new_name):
    """Renames a playlist key in playlists.json using the shared library file lock."""
    with utils._file_lock:
        library = utils.get_library(force_reload=True)
        if old_name in library:
            library[new_name] = library.pop(old_name)
            utils.replace_save_json(utils.JSON_PATH, library, indent=4)
            utils.bump_system_update_id()
            utils.log(_LOG_SRC, f"Library entry renamed: '{old_name}' -> '{new_name}'")

if __name__ == "__main__":
    run_sync()
