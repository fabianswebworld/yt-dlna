# ==============================================================================
# yt-dlna: src/dlna_server.py
# Lightweight media gateway, proxying streaming playlists to DLNA/UPnP clients
#
# Copyright (c) 2026 Fabian Schneider (@fabianswebworld) and contributors
# Licensed under the MIT License - see LICENSE file for details.
# SPDX-License-Identifier: MIT
# ==============================================================================

import html
import socket
import threading
import time
import json
import os
import sys
import urllib.parse
import urllib.request
import re
import uuid
import requests
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import utils
import sync

# ==============================================================================
# --- configuration & constants ---
# ==============================================================================
_LOG_SRC = __name__

config = utils.load_config()
DLNA_IP = config.get('dlna', 'dlna_ip', fallback='0.0.0.0')
DLNA_PORT = config.getint('dlna', 'dlna_port', fallback=8200)
FRIENDLY_NAME = config.get('dlna', 'friendly_name', fallback='yt-dlna Media Server')
DIAL_FRIENDLY_NAME = config.get('dlna', 'dial_friendly_name', fallback='yt-dlna Cast/UPnP Bridge')
ICON_PATH = config.get('dlna', 'icon', fallback='').strip()
SERVER_STRING = f"Python/3.x UPnP/1.0 DLNADOC/1.50 yt-dlna/{utils.__version__}"
DIAL_ST = "urn:dial-multiscreen-org:service:dial:1"
RENDERERS_FILE = os.path.join(utils.DATA_DIR, 'dlna_renderers.json')
_renderers_lock = threading.Lock()
_dial_app_state = "stopped"
_lounge_session_lock = threading.Lock()
_active_lounge_session = None
_setting_set_cache = {}
_setting_set_lock = threading.Lock()
_gena_subs = {}
_gena_lock = threading.Lock()

# Multicast SSDP details for UPnP device discovery on the local network
SSDP_PORT = 1900
SSDP_ADDR = "239.255.255.250"

# maximum concurrent HTTP connections handled by the DLNA server
MAX_DLNA_CONNECTIONS = 32

STYLE_LABELS = {
    'box': 'box',
    'dropshadow': 'drop shadow',
    'outline': 'outline',
    'none': 'no decoration',
}

# Unique Device Name (UDN) UUID; auto-generated if missing in config
UUID = config.get('dlna', 'uuid', fallback='').strip()
if not UUID:
    UUID = f"uuid:{uuid.uuid4()}"
    try:
        utils.update_config_single_key('dlna', 'uuid', UUID)
        utils.log(_LOG_SRC, f"Generated and saved new DLNA server UDN: {UUID}", level=4)
    except Exception as e:
        utils.log(_LOG_SRC, f"Failed to persist DLNA server UDN to config: {e}", level=2, type='W')

# Unique Device Name (UDN) UUID for DIAL receiver; auto-generated if missing
DIAL_UUID = config.get('dlna', 'dial_uuid', fallback='').strip()
if not DIAL_UUID:
    DIAL_UUID = f"uuid:{uuid.uuid4()}"
    try:
        utils.update_config_single_key('dlna', 'dial_uuid', DIAL_UUID)
        utils.log(_LOG_SRC, f"Generated and saved new DIAL receiver UDN: {DIAL_UUID}", level=4)
    except Exception as e:
        utils.log(_LOG_SRC, f"Failed to persist DIAL receiver UDN to config: {e}", level=2, type='W')

# Screen ID and secret for DIAL / Cast pairing; minted via YouTube Lounge API if missing
DIAL_SCREEN_ID = config.get('dlna', 'dial_screen_id', fallback='').strip()
DIAL_SCREEN_ID_SECRET = config.get('dlna', 'dial_screen_id_secret', fallback='').strip()

def ensure_dial_screen(force_refresh=False):
    """Ensures a valid YouTube-issued (screenId, screenIdSecret) pair is loaded and persisted."""
    global DIAL_SCREEN_ID, DIAL_SCREEN_ID_SECRET
    if not utils.load_config().getboolean('dlna', 'enable_dial_server', fallback=True):
        return False
    with _lounge_session_lock:
        if not force_refresh and DIAL_SCREEN_ID and DIAL_SCREEN_ID_SECRET:
            return True
        try:
            resp = requests.get(
                "https://www.youtube.com/api/lounge/pairing/generate_screen_id",
                params={'enable_screen_id_secret_generation': 'true'},
                timeout=8
            )
            if resp.status_code != 200:
                utils.log(_LOG_SRC, f"Failed to mint DIAL screen ID/secret (HTTP {resp.status_code})", "dial", level=2, type='W')
                return False
            data = resp.json()
            new_id = str(data.get('screenId', '')).strip()
            new_secret = str(data.get('screenIdSecret', '')).strip()
            if not new_id or not new_secret:
                utils.log(_LOG_SRC, f"Invalid DIAL screen response from YouTube: {resp.text[:200]}", "dial", level=2, type='W')
                return False
            DIAL_SCREEN_ID = new_id
            DIAL_SCREEN_ID_SECRET = new_secret
            utils.update_config_single_key('dlna', 'dial_screen_id', DIAL_SCREEN_ID)
            utils.update_config_single_key('dlna', 'dial_screen_id_secret', DIAL_SCREEN_ID_SECRET)
            utils.log(_LOG_SRC, f"Minted and saved new DIAL Screen ID: {DIAL_SCREEN_ID}", "dial", level=4)
            return True
        except Exception as e:
            utils.log(_LOG_SRC, f"Failed to mint DIAL screen ID/secret: {e}", "dial", level=2, type='W')
            return False

ensure_dial_screen()

# ==============================================================================
# --- UPnP XML definitions (device description & SCPD schemas) ---
# ==============================================================================

# DLNA-standard icon variants derived from the configured base icon path
# (e.g. icon = assets/yt-dlna.png -> assets/yt-dlna-48.png, etc.).
ICON_VARIANTS = (
    ("-48.png",  "/icon-48.png",  "image/png",  48,  48,  24, "DLNA.ORG_PN=PNG_SM_ICO"),
    ("-120.png", "/icon-120.png", "image/png",  120, 120, 24, "DLNA.ORG_PN=PNG_LRG_ICO"),
    ("-48.jpg",  "/icon-48.jpg",  "image/jpeg", 48,  48,  24, "DLNA.ORG_PN=JPEG_SM_ICO"),
    ("-120.jpg", "/icon-120.jpg", "image/jpeg", 120, 120, 24, "DLNA.ORG_PN=JPEG_LRG_ICO"),
)

def _resolve_icon_path(raw_path):
    """Resolves relative icon paths against utils.CONFIG_DIR (matching cookie_path handling)."""
    if not raw_path:
        return ""
    return raw_path if os.path.isabs(raw_path) else os.path.join(utils.CONFIG_DIR, raw_path)

def _read_png_size(fpath, fallback=(64, 64)):
    """Reads (width, height) from a PNG IHDR header without external dependencies."""
    try:
        with open(fpath, 'rb') as f:
            hdr = f.read(24)
        if len(hdr) == 24 and hdr[:8] == b'\x89PNG\r\n\x1a\n' and hdr[12:16] == b'IHDR':
            return int.from_bytes(hdr[16:20], 'big'), int.from_bytes(hdr[20:24], 'big')
    except Exception:
        pass
    return fallback

def _get_icon_entries():
    """Returns existing icon entries: (url_path, file_path, mime, w, h, depth, dlna_pn)."""
    base_file = _resolve_icon_path(ICON_PATH)
    if not base_file:
        return []

    base, ext = os.path.splitext(base_file)
    entries = []
    for suffix, url_path, mime, w, h, depth, dlna_pn in ICON_VARIANTS:
        cand = f"{base}{suffix}"
        if os.path.isfile(cand):
            entries.append((url_path, cand, mime, w, h, depth, dlna_pn))

    # keep the configured base icon at /icon.png for compatibility/Web UI, advertised last with depth=32
    if os.path.isfile(base_file):
        base_mime = "image/jpeg" if ext.lower() in (".jpg", ".jpeg") else "image/png"
        w, h = _read_png_size(base_file) if base_mime == "image/png" else (64, 64)
        entries.append(("/icon.png", base_file, base_mime, w, h, 32, None))

    return entries

def _build_icon_list_xml():
    """Builds the UPnP <iconList> XML fragment from all existing configured icons."""
    entries = _get_icon_entries()
    if not entries:
        return ""
    xml_items = "".join(
        f"      <icon>\n"
        f"        <mimetype>{mime}</mimetype>\n"
        f"        <width>{w}</width>\n"
        f"        <height>{h}</height>\n"
        f"        <depth>{depth}</depth>\n"
        f"        <url>{url_path}</url>\n"
        f"      </icon>\n"
        for url_path, _, mime, w, h, depth, _ in entries
    )
    return f"\n    <iconList>\n{xml_items}    </iconList>"

# primary device description (desc.xml), generated dynamically
def get_device_desc(is_dial=False):
    """Generates UPnP device description XML (supports DLNA MediaServer and DIAL formats)."""
    dash_enabled = config.getboolean('dashboard', 'enable_dashboard', fallback=True)
    dash_ip = config.get('dashboard', 'dashboard_ip', fallback='0.0.0.0')
    dash_port = config.getint('dashboard', 'dashboard_port', fallback=5001)
    dash_ip = dash_ip if dash_ip != '0.0.0.0' else utils.get_local_ip()
    presentation_url = f"http://{dash_ip}:{dash_port}/" if dash_enabled else ""

    if is_dial:
        # DIAL specific device description (dd.xml)
        return f"""<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <device>
    <deviceType>urn:schemas-upnp-org:device:tvdevice:1</deviceType>
    <friendlyName>{utils.xml_escape(DIAL_FRIENDLY_NAME)}</friendlyName>
    <manufacturer>fabianswebworld</manufacturer>
    <manufacturerURL>https://github.com/fabianswebworld</manufacturerURL>
    <modelDescription>yt-dlna DIAL Receiver</modelDescription>
    <modelName>yt-dlna</modelName>
    <modelNumber>{utils.__version__}</modelNumber>
    <modelURL>https://github.com/fabianswebworld/yt-dlna</modelURL>
    <UDN>{DIAL_UUID}</UDN>
    <serviceList>
      <service>
        <serviceType>urn:dial-multiscreen-org:service:dial:1</serviceType>
        <serviceId>urn:dial-multiscreen-org:serviceId:dial</serviceId>
        <SCPDURL>/dial.xml</SCPDURL>
        <controlURL>/dial_ctl</controlURL>
        <eventSubURL>/dial_evt</eventSubURL>
      </service>
    </serviceList>
  </device>
</root>"""

    # DLNA MediaServer device description (desc.xml)
    return f"""<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
    <friendlyName>{utils.xml_escape(FRIENDLY_NAME)}</friendlyName>
    <manufacturer>fabianswebworld</manufacturer>
    <manufacturerURL>https://github.com/fabianswebworld</manufacturerURL>
    <modelDescription>yt-dlna Media Server</modelDescription>
    <modelName>yt-dlna</modelName>
    <modelNumber>{utils.__version__}</modelNumber>
    <modelURL>https://github.com/fabianswebworld/yt-dlna</modelURL>
    <UDN>{UUID}</UDN>
    <dlna:X_DLNADOC>DMS-1.50</dlna:X_DLNADOC>
    <presentationURL>{presentation_url}</presentationURL>{_build_icon_list_xml()}
    <serviceList>
      <service>
        <serviceType>urn:schemas-upnp-org:service:ContentDirectory:1</serviceType>
        <serviceId>urn:upnp-org:serviceId:ContentDirectory</serviceId>
        <SCPDURL>/cds.xml</SCPDURL>
        <controlURL>/ctl</controlURL>
        <eventSubURL>/evt</eventSubURL>
      </service>
      <service>
        <serviceType>urn:schemas-upnp-org:service:ConnectionManager:1</serviceType>
        <serviceId>urn:upnp-org:serviceId:ConnectionManager</serviceId>
        <SCPDURL>/cm.xml</SCPDURL>
        <controlURL>/cm_ctl</controlURL>
        <eventSubURL>/cm_evt</eventSubURL>
      </service>
    </serviceList>
  </device>
</root>"""

# Service Control Protocol Document (SCPD) for ContentDirectory
CDS_XML = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <actionList>
    <action>
      <name>GetSearchCapabilities</name>
      <argumentList>
        <argument><name>SearchCaps</name><direction>out</direction><relatedStateVariable>SearchCapabilities</relatedStateVariable></argument>
      </argumentList>
    </action>
    <action>
      <name>GetSortCapabilities</name>
      <argumentList>
        <argument><name>SortCaps</name><direction>out</direction><relatedStateVariable>SortCapabilities</relatedStateVariable></argument>
      </argumentList>
    </action>
    <action>
      <name>GetSystemUpdateID</name>
      <argumentList>
        <argument><name>Id</name><direction>out</direction><relatedStateVariable>SystemUpdateID</relatedStateVariable></argument>
      </argumentList>
    </action>
    <action>
      <name>Browse</name>
      <argumentList>
        <argument><name>ObjectID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_ObjectID</relatedStateVariable></argument>
        <argument><name>BrowseFlag</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_BrowseFlag</relatedStateVariable></argument>
        <argument><name>Filter</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Filter</relatedStateVariable></argument>
        <argument><name>StartingIndex</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Index</relatedStateVariable></argument>
        <argument><name>RequestedCount</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
        <argument><name>SortCriteria</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_SortCriteria</relatedStateVariable></argument>
        <argument><name>Result</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Result</relatedStateVariable></argument>
        <argument><name>NumberReturned</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
        <argument><name>TotalMatches</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
        <argument><name>UpdateID</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_UpdateID</relatedStateVariable></argument>
      </argumentList>
    </action>
  </actionList>
  <serviceStateTable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_ObjectID</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_BrowseFlag</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Filter</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Index</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Count</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_SortCriteria</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Result</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_UpdateID</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>SearchCapabilities</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>SortCapabilities</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="yes"><name>SystemUpdateID</name><dataType>ui4</dataType></stateVariable>
  </serviceStateTable>
</scpd>"""

# Service Control Protocol Document (SCPD) for ConnectionManager
CM_XML = """<?xml version="1.0"?><scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion><actionList><action><name>GetProtocolInfo</name><argumentList><argument><name>Source</name><direction>out</direction><relatedStateVariable>SourceProtocolInfo</relatedStateVariable></argument><argument><name>Sink</name><direction>out</direction><relatedStateVariable>SinkProtocolInfo</relatedStateVariable></argument></argumentList></action></actionList><serviceStateTable><stateVariable sendEvents="yes"><name>SourceProtocolInfo</name><dataType>string</dataType></stateVariable><stateVariable sendEvents="yes"><name>SinkProtocolInfo</name><dataType>string</dataType></stateVariable></serviceStateTable></scpd>"""

def _list_asset_fonts():
    fonts_dir = os.path.join(utils.SCRIPT_DIR, 'assets', 'fonts')
    fonts = []
    if os.path.isdir(fonts_dir):
        for fname in sorted(os.listdir(fonts_dir), key=str.lower):
            if fname.lower().endswith('.ttf') and os.path.isfile(os.path.join(fonts_dir, fname)):
                fonts.append(fname)
    return fonts

def _font_stem(path_or_name):
    return os.path.splitext(os.path.basename(path_or_name or ''))[0]

def _settings_item_xml(item_id, parent_id, title, audio_proto, host_ip, key, val=None, fmt_override=None):
    if fmt_override:
        _, _, proto, _, upnp_class = utils.get_dummy_info(fmt_override)
    else:
        proto = audio_proto
        _, _, _, _, upnp_class = utils.get_dummy_info()
    path = f"/virtual_setting_set/{urllib.parse.quote(key, safe='')}"
    if val is not None:
        path += f"/{urllib.parse.quote(val, safe='')}"
    return f"""
    <item id="{utils.xml_escape(item_id)}" parentID="{utils.xml_escape(parent_id)}" restricted="1">
        <dc:title>{utils.xml_escape(title)}</dc:title>
        <upnp:class>{upnp_class}</upnp:class>
        <res protocolInfo="{proto}">http://{host_ip}{path}</res>
    </item>"""

def _settings_container_xml(cid, parent_id, title, child_count=None):
    cc_attr = f' childCount="{child_count}"' if child_count is not None else ""
    return f"""
    <container id="{utils.xml_escape(cid)}" parentID="{utils.xml_escape(parent_id)}" restricted="1" searchable="0"{cc_attr}>
        <dc:title>{utils.xml_escape(title)}</dc:title>
        <upnp:class>object.container.storageFolder</upnp:class>
    </container>"""

def _build_settings_nodes(obj_id, cur_cfg, audio_proto, host_ip):
    """Builds XML items/containers for the hierarchical DLNA [Settings] menu."""
    proxy_mode = (cur_cfg.get('proxy', 'mode', fallback='redirect').strip().lower() or 'redirect')
    remux_fmt_raw = (cur_cfg.get('proxy', 'remux_target_format', fallback='ts').strip().lower() or 'ts')
    remux_fmt_lbl = 'MPEG-TS' if remux_fmt_raw == 'ts' else 'MP4'
    sync_lbl = 'on' if cur_cfg.getboolean('sync', 'enable_sync', fallback=True) else 'off'
    dial_mode = 'audio' if (cur_cfg.get('dlna', 'dial_mode', fallback='').strip().lower() == 'audio') else 'default'
    sub_en_lbl = 'on' if cur_cfg.getboolean('subtitles', 'enable_subtitles', fallback=True) else 'off'
    sub_multi_lbl = 'on' if cur_cfg.getboolean('subtitles', 'include_multiple_languages', fallback=False) else 'off'
    sub_style_raw = (cur_cfg.get('subtitles', 'style', fallback='box').strip().lower() or 'box')
    sub_style_lbl = STYLE_LABELS.get(sub_style_raw, sub_style_raw)
    sub_font_stem = _font_stem(cur_cfg.get('subtitles', 'font_path', fallback='assets/fonts/teletext-decoder.ttf').strip())
    fonts = _list_asset_fonts()

    cur_dummy = (cur_cfg.get('dlna', 'dummy_format', fallback='mp3').strip().lower() or 'mp3')
    if cur_dummy not in utils.DUMMY_FORMATS:
        cur_dummy = 'mp3'

    if obj_id == 'virtual_settings_menu':
        return [
            _settings_item_xml('virtual_setting_info_root', 'virtual_settings_menu', '(Open subfolders to see choices)', audio_proto, host_ip, 'noop'),
            _settings_container_xml('virtual_settings_sync', 'virtual_settings_menu', f'[Scheduled Sync: {sync_lbl}]', 3),
            _settings_container_xml('virtual_settings_proxy_mode', 'virtual_settings_menu', f'[Proxy mode: {proxy_mode}]', 3),
            _settings_container_xml('virtual_settings_dial_mode', 'virtual_settings_menu', f'[Cast mode: {dial_mode}]', 3),
            _settings_container_xml('virtual_settings_remux_fmt', 'virtual_settings_menu', f'[Remux target format: {remux_fmt_lbl}]', 3),
            _settings_container_xml('virtual_settings_subtitles', 'virtual_settings_menu', f'[DVB Subtitles: {sub_en_lbl}, {sub_style_lbl}, ...]', 4),
            _settings_container_xml('virtual_settings_dummy_fmt', 'virtual_settings_menu', f'[Dummy items format: {cur_dummy}]', 10),
            _settings_container_xml('virtual_settings_version', 'virtual_settings_menu', f'Version: yt-dlna {utils.__version__}', 0),
        ]

    if obj_id == 'virtual_settings_dummy_fmt':
        return [
            _settings_item_xml('virtual_setting_df_cur', obj_id, f'(Current: {cur_dummy})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_df_mp3', obj_id, 'mp3 (audio/mpeg)', audio_proto, host_ip, 'dummy_format', 'mp3'),
            _settings_item_xml('virtual_setting_df_m4a', obj_id, 'm4a (audio/mp4)', audio_proto, host_ip, 'dummy_format', 'm4a'),
            _settings_item_xml('virtual_setting_df_ts', obj_id, 'ts (video/mpeg)', audio_proto, host_ip, 'dummy_format', 'ts'),
            _settings_container_xml('virtual_settings_df_sep1', obj_id, "--- Select one of the following", 0),
            _settings_container_xml('virtual_settings_df_sep2', obj_id, "--- to use a format displayed in", 0),
            _settings_container_xml('virtual_settings_df_sep3', obj_id, "--- client's current media mode", 0),
            _settings_item_xml('virtual_setting_dfn_mp3', obj_id, 'mp3 (audio/mpeg)', audio_proto, host_ip, 'dummy_format_native', 'mp3', fmt_override='mp3'),
            _settings_item_xml('virtual_setting_dfn_m4a', obj_id, 'm4a (audio/mp4)', audio_proto, host_ip, 'dummy_format_native', 'm4a', fmt_override='m4a'),
            _settings_item_xml('virtual_setting_dfn_ts', obj_id, 'ts (video/mpeg)', audio_proto, host_ip, 'dummy_format_native', 'ts', fmt_override='ts'),
        ]

    if obj_id == 'virtual_settings_proxy_mode':
        return [
            _settings_item_xml('virtual_setting_pm_cur', obj_id, f'(Current: {proxy_mode})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_pm_redir', obj_id, 'redirect (HTTP 302)', audio_proto, host_ip, 'proxy_mode', 'redirect'),
            _settings_item_xml('virtual_setting_pm_proxy', obj_id, 'proxy (Tunnel bytes)', audio_proto, host_ip, 'proxy_mode', 'proxy'),
        ]

    if obj_id == 'virtual_settings_remux_fmt':
        return [
            _settings_item_xml('virtual_setting_rf_cur', obj_id, f'(Current: {remux_fmt_lbl})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_rf_ts', obj_id, 'MPEG-TS', audio_proto, host_ip, 'remux_fmt', 'ts'),
            _settings_item_xml('virtual_setting_rf_mp4', obj_id, 'MP4', audio_proto, host_ip, 'remux_fmt', 'mp4'),
        ]

    if obj_id == 'virtual_settings_sync':
        return [
            _settings_item_xml('virtual_setting_sync_cur', obj_id, f'(Current: {sync_lbl})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_sync_on', obj_id, 'on', audio_proto, host_ip, 'sync', 'yes'),
            _settings_item_xml('virtual_setting_sync_off', obj_id, 'off', audio_proto, host_ip, 'sync', 'no'),
        ]

    if obj_id == 'virtual_settings_dial_mode':
        return [
            _settings_item_xml('virtual_setting_dm_cur', obj_id, f'(Current: {dial_mode})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_dm_def', obj_id, 'default (default proxy mode)', audio_proto, host_ip, 'dial_mode', 'default'),
            _settings_item_xml('virtual_setting_dm_aud', obj_id, 'audio (e.g. for music)', audio_proto, host_ip, 'dial_mode', 'audio'),
        ]

    if obj_id == 'virtual_settings_subtitles':
        return [
            _settings_container_xml('virtual_settings_sub_enable', obj_id, f'[Enable DVB Subtitles: {sub_en_lbl}]', 3),
            _settings_container_xml('virtual_settings_sub_multi', obj_id, f'[Include all pref. languages: {sub_multi_lbl}]', 3),
            _settings_container_xml('virtual_settings_sub_style', obj_id, f'[Style: {sub_style_lbl}]', 5),
            _settings_container_xml('virtual_settings_sub_font', obj_id, f'[Font: {sub_font_stem}]', 1 + len(fonts)),
        ]

    if obj_id == 'virtual_settings_sub_enable':
        return [
            _settings_item_xml('virtual_setting_se_cur', obj_id, f'(Current: {sub_en_lbl})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_se_on', obj_id, 'on', audio_proto, host_ip, 'sub_enable', 'yes'),
            _settings_item_xml('virtual_setting_se_off', obj_id, 'off', audio_proto, host_ip, 'sub_enable', 'no'),
        ]

    if obj_id == 'virtual_settings_sub_multi':
        return [
            _settings_item_xml('virtual_setting_sm_cur', obj_id, f'(Current: {sub_multi_lbl})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_sm_on', obj_id, 'on', audio_proto, host_ip, 'sub_multi', 'yes'),
            _settings_item_xml('virtual_setting_sm_off', obj_id, 'off', audio_proto, host_ip, 'sub_multi', 'no'),
        ]

    if obj_id == 'virtual_settings_sub_style':
        return [
            _settings_item_xml('virtual_setting_ss_cur', obj_id, f'(Current: {sub_style_lbl})', audio_proto, host_ip, 'noop'),
            _settings_item_xml('virtual_setting_ss_box', obj_id, 'box', audio_proto, host_ip, 'sub_style', 'box'),
            _settings_item_xml('virtual_setting_ss_ds', obj_id, 'drop shadow', audio_proto, host_ip, 'sub_style', 'dropshadow'),
            _settings_item_xml('virtual_setting_ss_out', obj_id, 'outline', audio_proto, host_ip, 'sub_style', 'outline'),
            _settings_item_xml('virtual_setting_ss_none', obj_id, 'no decoration', audio_proto, host_ip, 'sub_style', 'none'),
        ]

    if obj_id == 'virtual_settings_sub_font':
        out = [_settings_item_xml('virtual_setting_sf_cur', obj_id, f'(Current: {sub_font_stem})', audio_proto, host_ip, 'noop')]
        for i, fname in enumerate(fonts):
            out.append(_settings_item_xml(f'virtual_setting_sf_{i}', obj_id, _font_stem(fname), audio_proto, host_ip, 'sub_font', fname))
        return out

    return []

def _find_setting_item_xml(item_id, cur_cfg, audio_proto, host_ip):
    """Looks up a single virtual setting item XML by ID for BrowseMetadata."""
    containers = (
        'virtual_settings_menu', 'virtual_settings_proxy_mode', 'virtual_settings_remux_fmt',
        'virtual_settings_sync', 'virtual_settings_dial_mode', 'virtual_settings_dummy_fmt',
        'virtual_settings_subtitles', 'virtual_settings_sub_enable',
        'virtual_settings_sub_multi', 'virtual_settings_sub_style', 'virtual_settings_sub_font',
    )
    needle = f'id="{utils.xml_escape(item_id)}"'
    for cid in containers:
        for xml_node in _build_settings_nodes(cid, cur_cfg, audio_proto, host_ip):
            if needle in xml_node:
                return xml_node
    return None

def _apply_dlna_setting(key, val):
    """Applies a setting change triggered via the UPnP [Settings] menu."""
    if key == 'noop':
        return True
    if key == 'proxy_mode' and val in ('redirect', 'proxy'):
        utils.update_config_single_key('proxy', 'mode', val)
        utils.log(_LOG_SRC, f"DLNA Settings: Proxy mode -> {val}")
        return True
    if key == 'remux_fmt' and val in ('ts', 'mp4'):
        utils.update_config_single_key('proxy', 'remux_target_format', val)
        utils.log(_LOG_SRC, f"DLNA Settings: Remux target format -> {val}")
        return True
    if key == 'sync' and val in ('yes', 'no'):
        utils.update_config_single_key('sync', 'enable_sync', val)
        utils.log(_LOG_SRC, f"DLNA Settings: Scheduled Sync -> {'on' if val == 'yes' else 'off'}")
        return True
    if key == 'dial_mode' and val in ('default', 'audio'):
        utils.update_config_single_key('dlna', 'dial_mode', val)
        utils.log(_LOG_SRC, f"DLNA Settings: Cast Mode -> {val}")
        return True
    if key in ('dummy_format', 'dummy_format_native') and val in ('mp3', 'm4a', 'ts'):
        utils.update_config_single_key('dlna', 'dummy_format', val)
        utils.log(_LOG_SRC, f"DLNA Settings: Dummy items format -> {val}")
        return True
    if key == 'sub_enable' and val in ('yes', 'no'):
        utils.update_config_single_key('subtitles', 'enable_subtitles', val)
        utils.log(_LOG_SRC, f"DLNA Settings: DVB Subtitles -> {'on' if val == 'yes' else 'off'}")
        return True
    if key == 'sub_multi' and val in ('yes', 'no'):
        utils.update_config_single_key('subtitles', 'include_multiple_languages', val)
        utils.log(_LOG_SRC, f"DLNA Settings: Include all preferred languages -> {'on' if val == 'yes' else 'off'}")
        return True
    if key == 'sub_style' and val in ('box', 'dropshadow', 'outline', 'none'):
        utils.update_config_single_key('subtitles', 'style', val)
        utils.log(_LOG_SRC, f"DLNA Settings: Subtitle style -> {STYLE_LABELS.get(val, val)}")
        return True
    if key == 'sub_font':
        if val == os.path.basename(val) and '/' not in val and '\\' not in val and val.lower().endswith('.ttf'):
            if os.path.isfile(os.path.join(utils.SCRIPT_DIR, 'assets', 'fonts', val)):
                utils.update_config_single_key('subtitles', 'font_path', f'assets/fonts/{val}')
                utils.log(_LOG_SRC, f"DLNA Settings: Subtitle font -> assets/fonts/{val}")
                return True
    return False

def _send_gena_event(sid, callback_url, seq, update_id):
    """Sends a single UPnP GENA NOTIFY event for SystemUpdateID."""
    body = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">\n'
        '  <e:property>\n'
        f'    <SystemUpdateID>{update_id}</SystemUpdateID>\n'
        '  </e:property>\n'
        '</e:propertyset>'
    ).encode('utf-8')
    try:
        resp = requests.request(
            "NOTIFY",
            callback_url,
            headers={
                "CONTENT-TYPE": 'text/xml; charset="utf-8"',
                "NT": "upnp:event",
                "NTS": "upnp:propchange",
                "SID": sid,
                "SEQ": str(seq),
            },
            data=body,
            timeout=2,
        )
        utils.log(_LOG_SRC, f"GENA NOTIFY -> {callback_url} (SEQ={seq}, SystemUpdateID={update_id}, HTTP {resp.status_code})", level=4)
    except Exception as e:
        utils.log(_LOG_SRC, f"GENA NOTIFY failed for {callback_url} ({e}); dropping subscription", level=4)
        with _gena_lock:
            _gena_subs.pop(sid, None)

def _notify_gena_subscribers(update_id):
    """Dispatches SystemUpdateID GENA NOTIFY callbacks to active /evt subscribers in the background."""
    now = time.time()
    deliveries = []
    with _gena_lock:
        expired = [s for s, info in _gena_subs.items() if info['expires'] < now]
        for s in expired:
            del _gena_subs[s]
        for sid, info in _gena_subs.items():
            info['seq'] = (info['seq'] + 1) & 0xFFFFFFFF
            if info['seq'] == 0:
                info['seq'] = 1
            deliveries.append((sid, info['callback'], info['seq']))
    if not deliveries:
        return

    def _run():
        for sid, cb_url, seq in deliveries:
            _send_gena_event(sid, cb_url, seq, update_id)

    threading.Thread(target=_run, daemon=True).start()

def trigger_sync(playlist_name=None):
    """Helper function to safely run the sync script in the background when requested via DLNA."""
    try:
        threading.Thread(target=sync.run_sync, args=(playlist_name,), daemon=True).start()
    except Exception as e:
        utils.log(_LOG_SRC, f"Error triggering sync: {e}", level=1, type='E')

def get_custom_node_and_mode(file_path, internal_path):
    """
    Navigates the JSON tree using a path like '0/2/1' (indices).
    Returns (list_of_nodes, inherited_mode). Used for custom playlists.
    """
    if not os.path.exists(file_path):
        return None, 'bounce'
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        # if data is a list, wrap it.
        if isinstance(data, list):
            current_level = data
            active_mode = 'bounce'
        else:
            current_level = data.get('children', [])
            active_mode = data.get('mode') or 'bounce'

        if not internal_path:
            return current_level, active_mode

        indices = [int(x) for x in internal_path.split('/')]
        for idx in indices:
            node = current_level[idx]
            active_mode = node.get('mode') or active_mode
            current_level = node.get('children', [])

        return current_level, active_mode
    except Exception:
        return None, 'bounce'

def build_custom_item_xml(node, item_id, parent_id, proxy_base, parent_mode):
    """Constructs the XML for a single custom item or folder."""
    name = utils.xml_escape(node.get('name', 'Untitled'))

    if node.get('type') == 'folder':
        cc = len(node.get('children', []))
        return f"""
        <container id="{utils.xml_escape(item_id)}" parentID="{utils.xml_escape(parent_id)}" restricted="1" searchable="0" childCount="{cc}">
            <dc:title>{name}</dc:title>
            <upnp:class>object.container.storageFolder</upnp:class>
        </container>"""

    else:
        mode = node.get('mode') or parent_mode or 'default'
        target_url = node.get('url', '')
        service = node.get('service') or 'auto'
        safe_target = urllib.parse.quote(target_url, safe='')
        dur_attr = ""

        resolving_modes = {
            'default', 'redirect', 'proxy', 'remux', 'remux_mp4', 'remux_ts',
            'no-remux', 'redirect-no-remux', 'proxy-no-remux',
            'audio', 'redirect-audio', 'proxy-audio'
        }

        if mode in resolving_modes:
            config = utils.load_config()
            remux_to_ts = config.get('proxy', 'remux_target_format', fallback='ts').strip().lower() == 'ts'
            cached = utils.get_cached_url(target_url, service_name=service)
            dur = utils.format_duration_dlna(cached.get('duration')) if isinstance(cached, dict) else ""
            dur_attr = f' duration="{dur}"' if dur else ""

            if mode == 'default':
                proxy_url = f"{proxy_base}/play/{service}/{safe_target}"
            elif mode == 'remux_mp4':
                proxy_url = f"{proxy_base}/remux/mp4/{service}/{safe_target}"
            elif mode == 'remux_ts':
                proxy_url = f"{proxy_base}/remux/ts/{service}/{safe_target}"
            else:
                proxy_url = f"{proxy_base}/{mode}/{service}/{safe_target}"

            is_audio_mode = mode in ('audio', 'redirect-audio', 'proxy-audio')
            is_ts = (mode == 'remux_ts') or (mode in ('remux', 'default') and remux_to_ts)

            if is_audio_mode:
                mime = "audio/mp4"
                proto = "http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                upnp_class = "object.item.audioItem.musicTrack"
            elif is_ts:
                op_flag = "11" if config.getboolean('proxy', 'remux_use_internal_ts_muxer', fallback=True) else "00"
                mime = "video/mpeg"
                proto = f"http-get:*:video/mpeg:DLNA.ORG_PN=AVC_TS_HD_EU;DLNA.ORG_OP={op_flag};DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                upnp_class = "object.item.videoItem.movie"
            else:
                mime = "video/mp4"
                proto = "http-get:*:video/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                upnp_class = "object.item.videoItem.movie"

        elif mode == 'direct':
            proxy_url = target_url
            upnp_class = "object.item.videoItem.movie"
            proto = "http-get:*:video/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"

        elif mode == 'hit':
            proxy_url = f"{proxy_base}/hit/{safe_target}"
            _, _, proto, _, upnp_class = utils.get_dummy_info()

        else:
            # bounce / reflect
            proxy_url = f"{proxy_base}/{mode}/{safe_target}"
            mime = node.get('mime_type')
            if not mime:
                url_low = target_url.lower()
                mime = "audio/mpeg" if any(x in url_low for x in ['mp3', 'm4a', 'aac', '.wav', 'radio', 'stream', 'listen']) else "video/mp4"

            is_live = any(x in target_url.lower() for x in ['radio', 'stream', 'listen', 'live', 'icecast'])
            op_flag = "00" if is_live else "01"

            if mime == "audio/mpeg":
                upnp_class = "object.item.audioItem.musicTrack"
                proto = f"http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP={op_flag};DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
            elif mime == "video/mpeg":
                upnp_class = "object.item.videoItem.movie"
                proto = "http-get:*:video/mpeg:DLNA.ORG_PN=AVC_TS_HD_EU;DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
            else:
                # default handling for video/mp4, audio/mp4, etc.
                upnp_class = "object.item.audioItem.musicTrack" if "audio" in mime else "object.item.videoItem.movie"
                proto = f"http-get:*:{mime}:DLNA.ORG_OP={op_flag};DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"

        return f"""
        <item id="{utils.xml_escape(item_id)}" parentID="{utils.xml_escape(parent_id)}" restricted="1">
            <dc:title>{name}</dc:title>
            <upnp:class>{upnp_class}</upnp:class>
            <res protocolInfo="{proto}"{dur_attr}>{utils.xml_escape(proxy_url)}</res>
        </item>"""

# ==============================================================================
# --- renderer discovery & AVTransport controller (for play-to) ---
# ==============================================================================

def load_renderers():
    """Thread-safely reads cached renderers from data/dlna_renderers.json."""
    if not os.path.exists(RENDERERS_FILE):
        return {}
    with _renderers_lock:
        try:
            with open(RENDERERS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}

def save_renderers(data):
    """Thread-safely saves discovered renderers to data/dlna_renderers.json."""
    with _renderers_lock:
        utils.replace_save_json(RENDERERS_FILE, data, indent=2)

def purge_renderers():
    """Removes all cached renderers except the configured default and most recently used."""
    renderers = load_renderers()
    if not renderers:
        return 0
    config_default = utils.load_config().get('dlna', 'default_renderer', fallback='').strip().lower()
    last_used_udn = None
    best_ts = 0
    for udn_key, r_info in renderers.items():
        ts = r_info.get('last_used', 0) or 0
        if ts > best_ts:
            best_ts = ts
            last_used_udn = udn_key

    kept = {}
    for udn_key, r_info in renderers.items():
        is_default = bool(config_default) and (
            udn_key.lower() == config_default or r_info.get('name', '').lower() == config_default
        )
        if is_default or udn_key == last_used_udn:
            kept[udn_key] = r_info

    removed = len(renderers) - len(kept)
    save_renderers(kept)
    utils.log(_LOG_SRC, f"Purged {removed} cached UPnP renderer(s); kept {len(kept)}.", type='S')
    return removed

def resolve_target_renderer(renderer_key=None):
    """
    Resolves target renderer with fallback priority (specified key ->
    config file setting -> last used -> first found)
    """
    renderers = load_renderers()
    if not renderers:
        return None

    config = utils.load_config()
    config_default = config.get('dlna', 'default_renderer', fallback='').strip()

    # explicit key given
    if renderer_key and renderer_key not in ('default-renderer', 'default', 'last-renderer', 'last'):
        if renderer_key in renderers:
            return renderers[renderer_key]
        for r in renderers.values():
            if r.get('name', '').lower() == renderer_key.lower():
                return r

    # 'default-renderer' requested or key omitted; check yt-dlna.conf
    if renderer_key in ('default-renderer', 'default', None, '') and config_default:
        if config_default in renderers:
            return renderers[config_default]
        for r in renderers.values():
            if r.get('name', '').lower() == config_default.lower():
                return r

    # 'last-renderer' requested or default unavailable; check highest last_used
    sorted_by_used = sorted(renderers.values(), key=lambda x: x.get('last_used', 0), reverse=True)
    if sorted_by_used and sorted_by_used[0].get('last_used', 0) > 0:
        return sorted_by_used[0]

    # fallback to first available renderer
    return list(renderers.values())[0]

def send_soap_action(control_url, service_type, action_name, args_dict):
    """Sends a UPnP SOAP control action to a device endpoint."""
    args_xml = "".join([f"<{k}>{utils.xml_escape(v)}</{k}>" for k, v in args_dict.items()])
    soap_body = (
        f'<?xml version="1.0" encoding="utf-8"?>\n'
        f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
        f'  <s:Body>\n'
        f'    <u:{action_name} xmlns:u="{service_type}">\n'
        f'      {args_xml}\n'
        f'    </u:{action_name}>\n'
        f'  </s:Body>\n'
        f'</s:Envelope>'
    ).strip().encode('utf-8')

    headers = {
        'Content-Type': 'text/xml; charset="utf-8"',
        'SOAPAction': f'"{service_type}#{action_name}"',
        'Content-Length': str(len(soap_body))
    }

    req = urllib.request.Request(control_url, data=soap_body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.read().decode('utf-8', errors='ignore')
    except urllib.error.HTTPError as e:
        fault = e.read().decode('utf-8', errors='ignore') if hasattr(e, 'read') else str(e)
        raise Exception(f"Renderer rejected SOAP action (HTTP {e.code}): {fault[:1000]}")

def play_to_renderer(renderer_key, video_url_or_id, service='auto', mode='default'):
    """Sends SetAVTransportURI and Play commands to play a video or audio stream on a renderer."""
    is_audio_mode = mode in ('audio', 'redirect-audio', 'proxy-audio')
    renderer = resolve_target_renderer(renderer_key)
    if not renderer:
        raise Exception("No active DLNA/UPnP MediaRenderer found on local network.")

    control_url = renderer.get('control_url')
    if not control_url:
        raise Exception(f"Renderer '{renderer.get('name')}' lacks AVTransport control URL.")

    # construct the proxy stream URI
    config = utils.load_config()
    proxy_base = utils.get_stream_base_url()
    safe_target = urllib.parse.quote(video_url_or_id, safe='')
    service_name = service or 'auto'
    upnp_class = "object.item.videoItem.movie"
    op_flag = "01"

    resolving_modes = {
        'default', 'redirect', 'proxy', 'remux', 'remux_mp4', 'remux_ts',
        'no-remux', 'redirect-no-remux', 'proxy-no-remux',
        'audio', 'redirect-audio', 'proxy-audio'
    }

    # pre-resolve metadata (title, duration, is_dash) so SetAVTransportURI gets accurate DIDL-Lite
    cached = utils.get_cached_url(video_url_or_id, service_name=service_name)
    if mode in resolving_modes and (not isinstance(cached, dict) or 'duration' not in cached):
        try:
            import proxy
            cached, _ = proxy.resolve_cdn_url(
                video_url_or_id,
                service_name=service_name,
                force_dash=(mode in ('remux', 'remux_ts', 'remux_mp4')),
                force_no_dash=(mode in ('no-remux', 'redirect-no-remux', 'proxy-no-remux')),
                force_audio=is_audio_mode,
            )
        except Exception as e:
            utils.log(_LOG_SRC, f"Pre-resolve before Play-To failed for '{utils.short(video_url_or_id)}': {e}", level=2, type='W')

    enable_remux = config.getboolean('proxy', 'enable_remux', fallback=False)
    remux_to_ts = config.get('proxy', 'remux_target_format', fallback='ts').strip().lower() == 'ts'
    internal_ts = config.getboolean('proxy', 'remux_use_internal_ts_muxer', fallback=True)
    is_dash_cached = isinstance(cached, dict) and cached.get('is_dash', False)

    if mode in ('remux', 'remux_ts'):
        route = f"/remux/ts/{service_name}/{safe_target}"
        mime = "video/mpeg"
        pn = "DLNA.ORG_PN=AVC_TS_HD_EU;"
        op_flag = "11" if internal_ts else "00"
    elif mode == 'remux_mp4':
        route = f"/remux/mp4/{service_name}/{safe_target}"
        mime = "video/mp4"
        pn = ""
    elif mode in ('no-remux', 'redirect-no-remux', 'proxy-no-remux'):
        route = f"/proxy-no-remux/{service_name}/{safe_target}"
        mime = "video/mp4"
        pn = ""
    elif mode in ('audio', 'redirect-audio', 'proxy-audio'):
        route = f"/proxy-audio/{service_name}/{safe_target}"
        mime = "audio/mp4"
        pn = ""
        upnp_class = "object.item.audioItem.musicTrack"
    elif mode in ('default', 'redirect'):
        route = f"/proxy/{service_name}/{safe_target}"
        if enable_remux and remux_to_ts and is_dash_cached:
            mime = "video/mpeg"
            pn = "DLNA.ORG_PN=AVC_TS_HD_EU;"
            op_flag = "11" if internal_ts else "00"
        else:
            mime = "video/mp4"
            pn = ""
    else:
        route = f"/{mode}/{service_name}/{safe_target}"
        mime = "video/mp4"
        pn = ""

    stream_uri = f"{proxy_base}{route}"

    if isinstance(cached, dict) and cached.get('title'):
        display_title = cached['title']
    elif video_url_or_id.startswith('http'):
        domain = urllib.parse.urlparse(video_url_or_id).netloc.replace('www.', '')
        display_title = f"{domain} Audio" if is_audio_mode else f"{domain} Video"
    else:
        display_title = f"Audio {video_url_or_id}" if is_audio_mode else f"Video {video_url_or_id}"

    dur = utils.format_duration_dlna(cached.get('duration')) if isinstance(cached, dict) else ""
    dur_attr = f' duration="{dur}"' if dur else ""

    didl_metadata = (
        f'<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        f'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        f'<item id="1" parentID="0" restricted="1">'
        f'<dc:title>{utils.xml_escape(display_title)}</dc:title>'
        f'<upnp:class>{upnp_class}</upnp:class>'
        f'<res protocolInfo="http-get:*:{mime}:{pn}DLNA.ORG_OP={op_flag};DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"{dur_attr}>{stream_uri}</res>'
        f'</item></DIDL-Lite>'
    )

    avt_service = "urn:schemas-upnp-org:service:AVTransport:1"

    # always unlock AVTransport first by stopping
    try:
        send_soap_action(control_url, avt_service, "Stop", {
            "InstanceID": "0"
        })
        time.sleep(0.2)
    except Exception:
        pass

    utils.log(_LOG_SRC, f"Sending SetAVTransportURI to '{renderer.get('name')}'...")
    send_soap_action(control_url, avt_service, "SetAVTransportURI", {
        "InstanceID": "0",
        "CurrentURI": stream_uri,
        "CurrentURIMetaData": didl_metadata
    })

    utils.log(_LOG_SRC, f"Sending Play command to '{renderer.get('name')}'...", type='S')
    send_soap_action(control_url, avt_service, "Play", {
        "InstanceID": "0",
        "Speed": "1"
    })

    # update last_used in registry
    renderers = load_renderers()
    for r_udn, r_data in renderers.items():
        if r_data.get('control_url') == control_url:
            r_data['last_used'] = time.time()
            save_renderers(renderers)
            break

    return {
        "status": "success",
        "renderer": renderer.get('name'),
        "stream_uri": stream_uri
    }

# ==============================================================================
# --- DIAL/Cast Lounge pairing and message bus listener ---
# ==============================================================================

def start_lounge_listener(pairing_code, _retried=False):
    """Registers pairing code with YouTube Cast Lounge and listens for video playback events."""
    global _active_lounge_session
    session_id = str(uuid.uuid4())
    with _lounge_session_lock:
        _active_lounge_session = session_id

    try:
        if not ensure_dial_screen():
            return

        utils.log(_LOG_SRC, f"Initiating DIAL/Cast Lounge pairing with code: {pairing_code[:8]}...", "dial")

        # obtain Lounge token for our DIAL_SCREEN_ID
        token_url = "https://www.youtube.com/api/lounge/pairing/get_lounge_token_batch"
        token_resp = requests.post(token_url, data={'screen_ids': DIAL_SCREEN_ID}, timeout=8)
        if token_resp.status_code != 200:
            utils.log(_LOG_SRC, f"Lounge token request failed (HTTP {token_resp.status_code}): {token_resp.text}", "dial", level=1, type='E')
            if not _retried and token_resp.status_code in (401, 403) and ensure_dial_screen(force_refresh=True):
                utils.log(_LOG_SRC, "Minted fresh DIAL screen ID/secret; retrying pairing...", "dial")
                return start_lounge_listener(pairing_code, _retried=True)
            return

        token_data = token_resp.json()
        screens = token_data.get('screens', [])
        if not screens:
            utils.log(_LOG_SRC, "No screens returned by Lounge token service", "dial", level=2, type='W')
            if not _retried and ensure_dial_screen(force_refresh=True):
                utils.log(_LOG_SRC, "Minted fresh DIAL screen ID/secret; retrying pairing...", "dial")
                return start_lounge_listener(pairing_code, _retried=True)
            return

        lounge_token = screens[0].get('loungeToken')
        if not lounge_token:
            utils.log(_LOG_SRC, "Missing loungeToken in YouTube response", "dial", level=1, type='E')
            return

        # register pairing code with YouTube Lounge API
        register_url = "https://www.youtube.com/api/lounge/pairing/register_pairing_code"
        reg_payload = {
            'pairing_code': pairing_code,
            'screen_id': DIAL_SCREEN_ID,
            'screen_name': DIAL_FRIENDLY_NAME,
            'lounge_token': lounge_token,
            'access_type': 'permanent',
            'app': 'yt-dlna',
            'screenIdSecret': DIAL_SCREEN_ID_SECRET,
            'enforce_screen_id_secret_validation': 'true'
        }
        reg_resp = requests.post(register_url, data=reg_payload, timeout=8)
        if reg_resp.status_code == 200:
            utils.log(_LOG_SRC, f"Registered pairing code with YouTube Lounge (HTTP {reg_resp.status_code})", "dial", type='S')
        else:
            utils.log(_LOG_SRC, f"YouTube Lounge rejected pairing registration (HTTP {reg_resp.status_code})", "dial", level=1, type='E')
            if not _retried and reg_resp.status_code in (401, 403) and ensure_dial_screen(force_refresh=True):
                utils.log(_LOG_SRC, "Minted fresh DIAL screen ID/secret; retrying pairing...", "dial")
                return start_lounge_listener(pairing_code, _retried=True)

        # bind to Lounge message bus and listen for video events
        bind_url = "https://www.youtube.com/api/lounge/bc/bind"
        headers = {
            'X-YouTube-LoungeId-Token': lounge_token,
            'Content-Type': 'application/x-www-form-urlencoded'
        }

        # initial bind handshake (RID 0)
        init_params = {
            'device': 'LOUNGE_SCREEN',
            'app': 'yt-dlna',
            'name': DIAL_FRIENDLY_NAME,
            'id': DIAL_SCREEN_ID,
            'loungeIdToken': lounge_token,
            'screenIdSecret': DIAL_SCREEN_ID_SECRET,
            'enforce_screen_id_secret_validation': 'true',
            'VER': '8',
            'v': '2',
            'RID': '0',
            'CVER': '1',
            'TYPE': 'xmlhttp'
        }
        init_resp = requests.post(bind_url, params=init_params, data={'count': 0}, headers=headers, timeout=10)

        # extract SID and gsessionid from response
        m_sid = re.search(r'\[\s*\d+\s*,\s*\[\s*"c"\s*,\s*"([^"]+)"', init_resp.text)
        m_gsession = re.search(r'\[\s*\d+\s*,\s*\[\s*"S"\s*,\s*"([^"]+)"', init_resp.text)
        if not m_sid:
            utils.log(_LOG_SRC, f"Could not extract Lounge SID: {init_resp.text[:200]}", "dial", level=2, type='W')
            if not _retried and (init_resp.status_code in (401, 403) or "screen id secret" in init_resp.text.lower()) and ensure_dial_screen(force_refresh=True):
                utils.log(_LOG_SRC, "Minted fresh DIAL screen ID/secret; retrying pairing...", "dial")
                return start_lounge_listener(pairing_code, _retried=True)
            return

        sid = m_sid.group(1)
        gsessionid = m_gsession.group(1) if m_gsession else None
        utils.log(_LOG_SRC, f"Lounge session established (SID: {sid[:8]}..., gsessionid: {gsessionid[:8] if gsessionid else 'none'})", "dial", type='S')

        # send initial screen readiness notification (RID 1)
        ready_params = dict(init_params)
        ready_params['RID'] = '1'
        ready_params['SID'] = sid
        if gsessionid:
            ready_params['gsessionid'] = gsessionid

        ready_data = {
            'count': 1,
            'ofs': 0,
            'req0__sc': 'nowPlaying',
            'req0_state': -1
        }
        try:
            requests.post(bind_url, params=ready_params, data=ready_data, headers=headers, timeout=5)
        except Exception:
            pass

        # long-polling listener stream
        poll_params = {
            'device': 'LOUNGE_SCREEN',
            'app': 'yt-dlna',
            'id': DIAL_SCREEN_ID,
            'loungeIdToken': lounge_token,
            'screenIdSecret': DIAL_SCREEN_ID_SECRET,
            'enforce_screen_id_secret_validation': 'true',
            'SID': sid,
            'RID': 'rpc',
            'AID': '0',
            'VER': '8',
            'v': '2',
            'CI': '0',
            'TYPE': 'xmlhttp'
        }
        if gsessionid:
            poll_params['gsessionid'] = gsessionid

        last_played_id = None
        disconnected_at = None

        with requests.get(bind_url, params=poll_params, headers=headers, stream=True, timeout=120) as stream_resp:
            for line in stream_resp.iter_lines():
                if _active_lounge_session != session_id:
                    break

                now = time.time()
                # if remote app has been disconnected for more than 5 minutes, close session
                if disconnected_at and (now - disconnected_at > 300):
                    utils.log(_LOG_SRC, "Lounge session closed due to inactivity timeout.", "dial", level=3)
                    break

                if not line:
                    continue
                text = line.decode('utf-8', errors='ignore')
                utils.log(_LOG_SRC, f"Lounge bus data: {text[:1000]}", "dial", level=5, type='D')

                if '"getDiscoveryDeviceId"' in text:
                    def reply_discovery_id():
                        try:
                            r_params = dict(init_params)
                            r_params['RID'] = '2'
                            r_params['SID'] = sid
                            if gsessionid: r_params['gsessionid'] = gsessionid
                            requests.post(bind_url, params=r_params, data={
                                'count': 1, 'ofs': 1,
                                'req0__sc': 'discoveryDeviceIdResponse',
                                'req0_discoveryDeviceId': DIAL_UUID
                            }, headers=headers, timeout=5)
                            utils.log(_LOG_SRC, "Verified receiver identity with YouTube Lounge.", "dial", level=4)
                        except Exception: pass
                    threading.Thread(target=reply_discovery_id, daemon=True).start()

                if '"getNowPlaying"' in text:
                    def reply_now_playing():
                        try:
                            r_params = dict(init_params)
                            r_params['RID'] = '3'
                            r_params['SID'] = sid
                            if gsessionid: r_params['gsessionid'] = gsessionid
                            requests.post(bind_url, params=r_params, data={
                                'count': 1, 'ofs': 1,
                                'req0__sc': 'nowPlaying',
                                'req0_state': -1
                            }, headers=headers, timeout=5)
                            utils.log(_LOG_SRC, "Reported player readiness to YouTube Lounge.", "dial", level=4)
                        except Exception: pass
                    threading.Thread(target=reply_now_playing, daemon=True).start()

                # close session 5 minutes after mobile app disconnects
                if '"remoteDisconnected"' in text:
                    disconnected_at = time.time()
                    utils.log(_LOG_SRC, "Cast remote app disconnected. Keeping Lounge session alive for 5 minutes.", "dial")
                elif '"remoteConnected"' in text:
                    disconnected_at = None
                    utils.log(_LOG_SRC, "Cast remote app reconnected.", "dial", level=4)

                # match videoId in nowPlaying or setPlaylist commands
                m_vid = re.search(r'"videoId"\s*:\s*"([a-zA-Z0-9_-]{11})"', text) or re.search(r'"videoIds"\s*:\s*\[\s*"([a-zA-Z0-9_-]{11})"', text)
                if m_vid:
                    vid = m_vid.group(1)
                    if vid != last_played_id:
                        last_played_id = vid
                        dial_mode = utils.load_config().get('dlna', 'dial_mode', fallback='').strip().lower() or 'default'
                        utils.log(_LOG_SRC, f"DIAL Lounge event received: videoId '{vid}'. Playing to DLNA renderer (mode: {dial_mode})...", "dial", type='S')
                        def run_background_play_to():
                            try:
                                play_to_renderer('default-renderer', vid, 'youtube', dial_mode)
                            except Exception as e:
                                utils.log(_LOG_SRC, f"Play-To failed: {e}", level=1, type='E')
                        threading.Thread(target=run_background_play_to, daemon=True).start()

    except Exception as e:
        utils.log(_LOG_SRC, f"Lounge session ended or error: {e}", "dial", level=1)
    finally:
        global _dial_app_state
        _dial_app_state = "stopped"

# ==============================================================================
# --- HTTP request handler (UPnP / DLNA endpoints) ---
# ==============================================================================
class DLNAHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, format, *args):
        pass

    def _send_dummy_audio(self, send_body=True, fmt_override=None):
        dummy_path, dummy_mime, _, dummy_features, _ = utils.get_dummy_info(fmt_override)
        rng = self.headers.get("Range")
        utils.log(_LOG_SRC, f"Dummy {self.command} {self.path} from {self.client_address[0]} (file={os.path.basename(dummy_path)}, mime={dummy_mime}, Range={rng or 'none'})", level=4)
        if not os.path.exists(dummy_path):
            self.send_response(204)
            self.send_header("Connection", "close")
            self.end_headers()
            return

        total = os.path.getsize(dummy_path)
        start, end, is_partial = 0, total - 1, False
        if rng and rng.strip().lower().startswith("bytes="):
            m = re.match(r"^\s*bytes=(\d*)-(\d*)\s*$", rng, re.IGNORECASE)
            if m:
                s_str, e_str = m.group(1), m.group(2)
                if s_str == "" and e_str != "":
                    suf = int(e_str)
                    if suf <= 0:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        return
                    start, end, is_partial = max(0, total - suf), total - 1, True
                elif s_str != "":
                    start = int(s_str)
                    end = min(total - 1, int(e_str)) if e_str != "" else total - 1
                    if start >= total or start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        return
                    is_partial = True

        length = end - start + 1
        self.send_response(206 if is_partial else 200)
        self.send_header("Content-Type", dummy_mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if is_partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org", dummy_features)
        self.send_header("Connection", "close")
        self.end_headers()
        if send_body:
            with open(dummy_path, 'rb') as f:
                f.seek(start)
                self.wfile.write(f.read(length))

    def _send_soap_xml(self, response_body, status=200):
        response_bytes = response_body.encode('utf-8')
        self.send_response(status)
        self.send_header("CONTENT-TYPE", "text/xml; charset=\"utf-8\"")
        self.send_header("CONTENT-LENGTH", str(len(response_bytes)))
        self.send_header("SERVER", SERVER_STRING)
        self.send_header("EXT", "")
        self.send_header("DATE", self.date_time_string())
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(response_bytes)

    def _send_icon(self, req_path, send_body=True):
        """Serves any existing configured icon variant or the legacy /icon.png for GET and HEAD."""
        match = next((e for e in _get_icon_entries() if e[0] == req_path), None)
        if not match:
            return False

        _, fpath, mime, _, _, _, dlna_pn = match
        size = os.path.getsize(fpath)
        utils.log(_LOG_SRC, f"Icon {self.command} {req_path} from {self.client_address[0]} ({os.path.basename(fpath)}, {mime}, {size}B)", level=4)
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("SERVER", SERVER_STRING)
        self.send_header("EXT", "")
        self.send_header("DATE", self.date_time_string())
        self.send_header("transferMode.dlna.org", "Interactive")
        if dlna_pn:
            self.send_header("contentFeatures.dlna.org", dlna_pn)
        self.send_header("Connection", "close")
        self.end_headers()
        if send_body:
            with open(fpath, 'rb') as img:
                self.wfile.write(img.read())
        return True

    def do_OPTIONS(self):
        """Handle CORS preflight requests from mobile Cast apps (like YouTube app)."""
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        """Handle UPnP (DLNA and DIAL) GET requests."""
        host_ip = self.headers.get('Host', f"{DLNA_IP}:{DLNA_PORT}")

        # --- virtual refresh trigger item ---
        if self.path.startswith("/virtual_refresh_stream"):
            # parse optional playlist query parameter for targeted folder refresh
            parsed_url = urllib.parse.urlparse(self.path)
            query_params = urllib.parse.parse_qs(parsed_url.query)
            target_pl = query_params.get('playlist', [None])[0]
            if target_pl:
                target_pl = urllib.parse.unquote(target_pl)

            # check if playlist is enabled
            active_configs = utils.get_playlists_config()
            enabled_titles = [pl['title'] for pl in active_configs if pl.get('enabled', True)]
            custom_configs = utils.get_custom_playlists_registry()
            enabled_titles.extend(r['name'] for r in custom_configs if r.get('enabled', True))

            if target_pl and target_pl not in enabled_titles:
                utils.log(_LOG_SRC, f"Ignored sync request for disabled playlist: {target_pl}", level=2, type='W')
                self.send_response(403)
                self.end_headers()
                return

            utils.log(_LOG_SRC, f"Refresh stream triggered for '{target_pl or 'all'}'. Launching background sync...")
            trigger_sync(target_pl)
            self._send_dummy_audio()

        # --- virtual settings items ---
        elif self.path.startswith("/virtual_setting_set"):
            utils.log(_LOG_SRC, f"DLNA setting request {self.path} from {self.client_address[0]}", level=4)
            if not utils.load_config().getboolean('dlna', 'enable_settings_menu', fallback=True):
                utils.log(_LOG_SRC, "Ignored /virtual_setting_set: enable_settings_menu is off", level=4)
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return

            parsed_url = urllib.parse.urlparse(self.path)
            path_parts = [urllib.parse.unquote(p) for p in parsed_url.path.split('/') if p]
            if len(path_parts) >= 2 and path_parts[0] == 'virtual_setting_set':
                s_key = path_parts[1].strip()
                s_val = path_parts[2] if len(path_parts) >= 3 else ''
            else:
                query_params = urllib.parse.parse_qs(parsed_url.query)
                s_key = query_params.get('key', [''])[0].strip()
                s_val = query_params.get('val', [''])[0]

            resp_fmt = s_val if (s_key == 'dummy_format_native' and s_val in utils.DUMMY_FORMATS) else (
                utils.load_config().get('dlna', 'dummy_format', fallback='mp3').strip().lower() or 'mp3'
            )

            if s_key == 'noop':
                self._send_dummy_audio(fmt_override=resp_fmt)
                return

            now = time.time()
            debounce_key = ('dummy_format' if s_key == 'dummy_format_native' else s_key, s_val)
            should_apply = True
            with _setting_set_lock:
                expired = [k for k, ts in _setting_set_cache.items() if now - ts > 2]
                for k in expired:
                    del _setting_set_cache[k]
                if debounce_key in _setting_set_cache:
                    should_apply = False
                else:
                    _setting_set_cache[debounce_key] = now

            if should_apply:
                if not _apply_dlna_setting(s_key, s_val):
                    utils.log(_LOG_SRC, f"Rejected invalid DLNA setting: {s_key}={s_val}", level=2, type='W')
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                utils.bump_system_update_id()
            else:
                utils.log(_LOG_SRC, f"Debounced duplicate DLNA setting change: {s_key}={s_val}", level=4)

            self._send_dummy_audio(fmt_override=resp_fmt)

        # --- server icon ---
        elif self._send_icon(urllib.parse.urlparse(self.path).path, send_body=True):
            return

        # --- DLNA MediaServer description (desc.xml) ---
        elif self.path == "/desc.xml":
            desc_content = get_device_desc(is_dial=False).encode('utf-8')
            self.send_response(200)
            self.send_header("CONTENT-TYPE", "text/xml; charset=\"utf-8\"")
            self.send_header("CONTENT-LENGTH", str(len(desc_content)))
            self.send_header("APPLICATION-URL", f"http://{host_ip}/apps/")
            self.send_header("SERVER", SERVER_STRING)
            self.send_header("EXT", "")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(desc_content)

        # --- DIAL Receiver description (dd.xml) ---
        elif self.path == "/dd.xml":
            utils.log(_LOG_SRC, f"DIAL GET {self.path} from {self.client_address[0]}", "dial", level=4)
            desc_content = get_device_desc(is_dial=True).encode('utf-8')
            self.send_response(200)
            self.send_header("CONTENT-TYPE", "text/xml; charset=\"utf-8\"")
            self.send_header("CONTENT-LENGTH", str(len(desc_content)))
            self.send_header("APPLICATION-URL", f"http://{host_ip}/apps/")
            self.send_header("SERVER", SERVER_STRING)
            self.send_header("EXT", "")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(desc_content)

        # --- ContentDirectory SCPD XML (cds.xml) ---
        elif self.path == "/cds.xml":
            data = CDS_XML.encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "text/xml; charset=\"utf-8\"")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        # --- ConnectionManager SCPD XML (cm.xml) ---
        elif self.path == "/cm.xml":
            data = CM_XML.encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "text/xml; charset=\"utf-8\"")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        # --- DIAL YouTube app (Cast V1) status query ---
        elif self.path.startswith("/apps/YouTube"):
            utils.log(_LOG_SRC, f"DIAL GET {self.path} from {self.client_address[0]}", "dial", level=4)
            ensure_dial_screen()
            state_body = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<service xmlns="urn:dial-multiscreen-org:schemas:dial">\n'
                '  <name>YouTube</name>\n'
                '  <options allowStop="true"/>\n'
                f'  <state>{_dial_app_state}</state>\n'
                f'  {"""<link rel="run" href="run"/>""" if _dial_app_state == "running" else ""}\n'
                '  <additionalData>\n'
                f'    <screenId>{DIAL_SCREEN_ID}</screenId>\n'
                '  </additionalData>\n'
                '</service>'
            ).strip().encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "text/xml; charset=\"utf-8\"")
            self.send_header("Content-Length", str(len(state_body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Location")
            self.end_headers()
            self.wfile.write(state_body)
            return
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

    def do_HEAD(self):
        """Respond to HTTP HEAD requests (some clients ping this before GET)."""
        if self.path.startswith("/virtual_refresh_stream"):
            self._send_dummy_audio(send_body=False)
            return
        if self.path.startswith("/virtual_setting_set"):
            parts = [urllib.parse.unquote(p) for p in urllib.parse.urlparse(self.path).path.split('/') if p]
            fmt_ov = parts[2] if (len(parts) >= 3 and parts[1] == 'dummy_format_native' and parts[2] in utils.DUMMY_FORMATS) else None
            self._send_dummy_audio(send_body=False, fmt_override=fmt_ov)
            return
        if self._send_icon(urllib.parse.urlparse(self.path).path, send_body=False):
            return
        self.send_response(200)
        self.send_header("SERVER", SERVER_STRING)
        self.send_header("EXT", "")
        self.send_header("CONTENT-LENGTH", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_SUBSCRIBE(self):
        """Accept event subscriptions and track /evt callbacks for GENA NOTIFY."""
        cb_hdr = self.headers.get('CALLBACK', '')
        sid_hdr = self.headers.get('SID', '').strip()
        nt_hdr = self.headers.get('NT', '').strip()
        timeout_hdr = self.headers.get('TIMEOUT', 'Second-1800')

        utils.log(
            _LOG_SRC,
            f"UPnP SUBSCRIBE {self.path} from {self.client_address[0]} "
            f"(Callback={cb_hdr or '-'}, SID={sid_hdr or '-'}, NT={nt_hdr or '-'}, Timeout={timeout_hdr})",
            level=4,
        )

        m_to = re.search(r'Second-(\d+)', timeout_hdr, re.IGNORECASE)
        timeout_sec = max(60, min(86400, int(m_to.group(1)))) if m_to else 1800
        now = time.time()

        if self.path == "/evt":
            m_cb = re.search(r'<(https?://[^>]+)>', cb_hdr, re.IGNORECASE)
            if m_cb:
                cb_url = m_cb.group(1).strip()
                sid = f"uuid:{uuid.uuid4()}"
                with _gena_lock:
                    expired = [s for s, info in _gena_subs.items() if info['expires'] < now]
                    for s in expired:
                        del _gena_subs[s]
                    while len(_gena_subs) >= MAX_DLNA_CONNECTIONS:
                        oldest = min(_gena_subs, key=lambda k: _gena_subs[k]['expires'])
                        del _gena_subs[oldest]
                    _gena_subs[sid] = {'callback': cb_url, 'expires': now + timeout_sec, 'seq': 0}

                self.send_response(200)
                self.send_header("SERVER", SERVER_STRING)
                self.send_header("EXT", "")
                self.send_header("SID", sid)
                self.send_header("TIMEOUT", f"Second-{timeout_sec}")
                self.send_header("CONTENT-LENGTH", "0")
                self.send_header("Connection", "close")
                self.end_headers()

                init_id = utils.get_system_update_id()
                def _send_initial():
                    time.sleep(0.05)
                    _send_gena_event(sid, cb_url, 0, init_id)
                threading.Thread(target=_send_initial, daemon=True).start()
                return

            elif sid_hdr:
                with _gena_lock:
                    sub = _gena_subs.get(sid_hdr)
                    if sub:
                        sub['expires'] = now + timeout_sec
                if sub:
                    self.send_response(200)
                    self.send_header("SERVER", SERVER_STRING)
                    self.send_header("EXT", "")
                    self.send_header("SID", sid_hdr)
                    self.send_header("TIMEOUT", f"Second-{timeout_sec}")
                    self.send_header("CONTENT-LENGTH", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                self.send_response(412)
                self.send_header("CONTENT-LENGTH", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return

        self.send_response(200)
        self.send_header("SERVER", SERVER_STRING)
        self.send_header("EXT", "")
        self.send_header("SID", sid_hdr or f"uuid:{uuid.uuid4()}")
        self.send_header("TIMEOUT", f"Second-{timeout_sec}")
        self.send_header("CONTENT-LENGTH", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_UNSUBSCRIBE(self):
        """Acknowledge when the client cancels the subscription."""
        sid_hdr = self.headers.get('SID', '').strip()
        utils.log(_LOG_SRC, f"UPnP UNSUBSCRIBE {self.path} from {self.client_address[0]} (SID={sid_hdr or '-'})", level=4)
        if sid_hdr:
            with _gena_lock:
                _gena_subs.pop(sid_hdr, None)
        self.send_response(200)
        self.send_header("CONTENT-LENGTH", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_POST(self):
        """Handle UPnP SOAP POST control requests and DIAL app launches."""

        # --- ConnectionManager control endpoint (/cm_ctl) ---
        if self.path == "/cm_ctl":
            content_length = int(self.headers.get('Content-Length', 0))
            self.rfile.read(content_length)

            response_body = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
                '  <s:Body>\n'
                '    <u:GetProtocolInfoResponse xmlns:u="urn:schemas-upnp-org:service:ConnectionManager:1">\n'
                '      <Source>http-get:*:video/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000,http-get:*:video/mpeg:DLNA.ORG_OP=11;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000,http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000,http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000</Source>\n'
                '      <Sink></Sink>\n'
                '    </u:GetProtocolInfoResponse>\n'
                '  </s:Body>\n'
                '</s:Envelope>'
            ).strip()
            self._send_soap_xml(response_body)

        # --- DIAL YouTube app launch request (/apps/YouTube) ---
        elif self.path.startswith("/apps/YouTube"):
            global _dial_app_state
            _dial_app_state = "running"

            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length).decode('utf-8', errors='ignore') if content_length > 0 else ""

            # parse parameters from both URL and POST body
            parsed_url = urllib.parse.urlparse(self.path)
            url_params = urllib.parse.parse_qs(parsed_url.query)
            body_params = urllib.parse.parse_qs(post_data)

            video_id = url_params.get('v', [None])[0] or body_params.get('v', [None])[0]
            pairing_code = url_params.get('pairingCode', [None])[0] or body_params.get('pairingCode', [None])[0] or body_params.get('pairing_code', [None])[0]

            utils.log(_LOG_SRC, f"DIAL connection received. Data: '{post_data or parsed_url.query}'", "dial", level=4)

            # direct video ID passed
            if video_id:
                dial_mode = utils.load_config().get('dlna', 'dial_mode', fallback='').strip().lower() or 'default'
                utils.log(_LOG_SRC, f"DIAL cast received for video: '{video_id}'. Playing to UPnP renderer (mode: {dial_mode})...", "dial", type='S')
                threading.Thread(target=play_to_renderer, args=('default', video_id, 'youtube', dial_mode), daemon=True).start()
            # modern YouTube Lounge pairing code passed
            elif pairing_code:
                threading.Thread(target=start_lounge_listener, args=(pairing_code,), daemon=True).start()

            host_ip = self.headers.get('Host', f"{DLNA_IP}:{DLNA_PORT}")
            self.send_response(201)
            self.send_header("Location", f"http://{host_ip}/apps/YouTube/run")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # --- ContentDirectory control endpoint (/ctl) ---
        elif self.path == "/ctl":
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length).decode('utf-8', errors='ignore')
            soap_action = self.headers.get('SOAPACTION', '')

            # --- handle GetSearchCapabilities
            utils.log(_LOG_SRC, f"SOAP /ctl from {self.client_address[0]}: {soap_action}", level=5, type='D')
            if "GetSearchCapabilities" in soap_action or "<u:GetSearchCapabilities" in post_data:
                response_body = (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
                    '  <s:Body>\n'
                    '    <u:GetSearchCapabilitiesResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">\n'
                    '      <SearchCaps></SearchCaps>\n'
                    '    </u:GetSearchCapabilitiesResponse>\n'
                    '  </s:Body>\n'
                    '</s:Envelope>'
                ).strip()
                self._send_soap_xml(response_body)

            # --- handle GetSortCapabilities
            elif "GetSortCapabilities" in soap_action or "<u:GetSortCapabilities" in post_data:
                response_body = (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
                    '  <s:Body>\n'
                    '    <u:GetSortCapabilitiesResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">\n'
                    '      <SortCaps></SortCaps>\n'
                    '    </u:GetSortCapabilitiesResponse>\n'
                    '  </s:Body>\n'
                    '</s:Envelope>'
                ).strip()
                self._send_soap_xml(response_body)

            # --- handle GetSystemUpdateID
            elif "GetSystemUpdateID" in soap_action or "<u:GetSystemUpdateID" in post_data:
                response_body = (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
                    '  <s:Body>\n'
                    '    <u:GetSystemUpdateIDResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">\n'
                    f'      <Id>{utils.get_system_update_id()}</Id>\n'
                    '    </u:GetSystemUpdateIDResponse>\n'
                    '  </s:Body>\n'
                    '</s:Envelope>'
                ).strip()
                self._send_soap_xml(response_body)

            elif "X_GetFeatureList" in soap_action or "<u:X_GetFeatureList" in post_data:
                # Samsung AllShare / ES-series compatibility
                features = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<Features xmlns="urn:schemas-upnp-org:av:avs" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                    'xsi:schemaLocation="urn:schemas-upnp-org:av:avs http://www.upnp.org/schemas/av/avs.xsd">'
                    '<Feature name="samsung.com_BASICVIEW" version="1">'
                    '<container id="0" type="object.item.audioItem"/>'
                    '<container id="0" type="object.item.videoItem"/>'
                    '<container id="0" type="object.item.imageItem"/>'
                    '</Feature>'
                    '</Features>'
                )
                response_body = (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
                    '  <s:Body>\n'
                    '    <u:X_GetFeatureListResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">\n'
                    f'      <FeatureList>{utils.xml_escape(features)}</FeatureList>\n'
                    '    </u:X_GetFeatureListResponse>\n'
                    '  </s:Body>\n'
                    '</s:Envelope>'
                ).strip()
                self._send_soap_xml(response_body)

            # --- handle Browse
            elif "Browse" in soap_action or "<u:Browse" in post_data:
                obj_id = "0"
                browse_flag = "BrowseDirectChildren"
                start_idx = 0
                req_count = 0

                # extract requested ObjectID from SOAP payload (0 = root folder)
                m_id = re.search(r'<ObjectID[^>]*>(.*?)</ObjectID>', post_data, re.IGNORECASE)
                if m_id: obj_id = html.unescape(m_id.group(1).strip())

                m_flag = re.search(r'<BrowseFlag[^>]*>(.*?)</BrowseFlag>', post_data, re.IGNORECASE)
                if m_flag: browse_flag = m_flag.group(1).strip()

                # extract start index and requested items count
                m_start = re.search(r'<StartingIndex[^>]*>(\d+)</StartingIndex>', post_data, re.IGNORECASE)
                if m_start: start_idx = int(m_start.group(1))

                m_count = re.search(r'<RequestedCount[^>]*>(\d+)</RequestedCount>', post_data, re.IGNORECASE)
                if m_count: req_count = int(m_count.group(1))

                utils.log(_LOG_SRC, f"Browse '{obj_id}' ({browse_flag}, Start: {start_idx}, Count: {req_count})", level=4)

                cur_cfg = utils.load_config()
                enable_refresh = cur_cfg.getboolean('dlna', 'enable_refresh_items', fallback=True)
                refresh_sub = cur_cfg.getboolean('dlna', 'refresh_in_subfolder', fallback=True)
                enable_settings = cur_cfg.getboolean('dlna', 'enable_settings_menu', fallback=True)

                # --- fetch current configuration to check which playlists are enabled
                # online playlists
                active_configs = utils.get_playlists_config()
                enabled_playlist_titles = [pl['title'] for pl in active_configs if pl.get('enabled', True)]
                # custom playlists
                custom_registry = utils.get_custom_playlists_registry()
                enabled_custom = [r for r in custom_registry if r['enabled']]

                # load playlist data from json
                library = {}
                if os.path.exists(utils.JSON_PATH):
                    try:
                        with open(utils.JSON_PATH, "r", encoding="utf-8") as f:
                            library = json.load(f)
                    except Exception: pass

                # pre-calculate stream address bases
                proxy_base = utils.get_stream_base_url()
                host_ip = self.headers.get('Host', f"{DLNA_IP}:{DLNA_PORT}")
                _, _, audio_proto, _, dummy_class = utils.get_dummy_info()

                root_child_count = (
                    (1 if enable_refresh else 0)
                    + (1 if enable_settings else 0)
                    + len(enabled_custom)
                    + sum(1 for k in library.keys() if k in enabled_playlist_titles)
                )

                # collect all potential items in a list for slicing
                all_items = []

                if browse_flag == "BrowseMetadata":
                    if obj_id == "0":
                        all_items.append(_settings_container_xml("0", "-1", FRIENDLY_NAME, root_child_count))
                    elif obj_id == "virtual_refresh_all_dir":
                        all_items.append(_settings_container_xml(obj_id, "0", "[Refresh All Playlists...]", 1))
                    elif obj_id == "virtual_refresh_item":
                        all_title = "[Refresh in progress...]" if sync.is_busy() else "[Click to Refresh All Playlists]"
                        parent = "virtual_refresh_all_dir" if refresh_sub else "0"
                        all_items.append(f"""
                        <item id="virtual_refresh_item" parentID="{parent}" restricted="1">
                            <dc:title>{all_title}</dc:title>
                            <upnp:class>{dummy_class}</upnp:class>
                            <res protocolInfo="{audio_proto}">http://{host_ip}/virtual_refresh_stream</res>
                        </item>""")
                    elif obj_id.startswith("virtual_refresh_dir_"):
                        all_items.append(_settings_container_xml(obj_id, "0", "[Refresh Playlist...]", 1))
                    elif obj_id.startswith("virtual_refresh_folder_"):
                        encoded_folder = obj_id.replace("virtual_refresh_folder_", "", 1)
                        target_pl_name = urllib.parse.unquote(encoded_folder)
                        safe_folder = urllib.parse.quote(target_pl_name)
                        pl_title = "[Refresh in progress...]" if sync.is_syncing(target_pl_name) else "[Click to Refresh Playlist]"
                        parent = f"virtual_refresh_dir_{safe_folder}" if refresh_sub else safe_folder
                        all_items.append(f"""
                        <item id="virtual_refresh_folder_{safe_folder}" parentID="{utils.xml_escape(parent)}" restricted="1">
                            <dc:title>{pl_title}</dc:title>
                            <upnp:class>{dummy_class}</upnp:class>
                            <res protocolInfo="{audio_proto}">http://{host_ip}/virtual_refresh_stream?playlist={safe_folder}</res>
                        </item>""")
                    elif obj_id == "virtual_settings_menu":
                        all_items.append(_settings_container_xml(obj_id, "0", "[Settings]", 8))
                    elif obj_id.startswith("virtual_settings_"):
                        all_items.append(_settings_container_xml(obj_id, "virtual_settings_menu", "[Settings]"))
                    elif obj_id.startswith("virtual_setting_"):
                        item_xml = _find_setting_item_xml(obj_id, cur_cfg, audio_proto, host_ip)
                        if item_xml:
                            all_items.append(item_xml)
                    elif obj_id.startswith("cpl_file:"):
                        parts = obj_id.split(':', 1)
                        reg_name = urllib.parse.unquote(parts[1])
                        reg_entry = next((r for r in enabled_custom if r['name'] == reg_name), None)
                        if reg_entry:
                            file_path = os.path.join(utils.CONFIG_DIR, reg_entry['file'])
                            nodes, _ = get_custom_node_and_mode(file_path, "")
                            cc = len(nodes or []) + (1 if (enable_refresh and reg_entry.get('precache')) else 0)
                            all_items.append(_settings_container_xml(obj_id, "0", reg_name, cc))
                        else:
                            all_items.append(_settings_container_xml(obj_id, "0", reg_name))
                    elif obj_id.startswith("cpl_path:"):
                        parts = obj_id.split(':', 2)
                        reg_name = urllib.parse.unquote(parts[1])
                        internal_path = parts[2] if len(parts) > 2 else ""
                        reg_entry = next((r for r in enabled_custom if r['name'] == reg_name), None)
                        if reg_entry and internal_path:
                            try:
                                file_path = os.path.join(utils.CONFIG_DIR, reg_entry['file'])
                                indices = [int(x) for x in internal_path.split('/')]
                                parent_internal = '/'.join(str(x) for x in indices[:-1])
                                safe_reg_name = urllib.parse.quote(reg_name)
                                parent_id = f"cpl_path:{safe_reg_name}:{parent_internal}" if parent_internal else f"cpl_file:{safe_reg_name}"
                                nodes, inherited_mode = get_custom_node_and_mode(file_path, parent_internal)
                                if nodes and 0 <= indices[-1] < len(nodes):
                                    all_items.append(build_custom_item_xml(nodes[indices[-1]], obj_id, parent_id, proxy_base, inherited_mode))
                            except (ValueError, IndexError):
                                pass
                    else:
                        folder_name = urllib.parse.unquote(obj_id)
                        if folder_name in enabled_playlist_titles:
                            pl_data = library.get(folder_name, {})
                            p_items = pl_data.get('items', []) if isinstance(pl_data, dict) else pl_data
                            cc = len(p_items) + (1 if enable_refresh else 0)
                            all_items.append(_settings_container_xml(obj_id, "0", folder_name, cc))
                        else:
                            for pl_title in enabled_playlist_titles:
                                pl_data = library.get(pl_title)
                                if not isinstance(pl_data, dict):
                                    continue
                                p_items = pl_data.get('items', [])
                                pl_service = pl_data.get('service', 'auto')
                                found = next(((i, e) for i, e in enumerate(p_items) if e.get('id') in (obj_id, folder_name)), None)
                                if found:
                                    idx, entry = found
                                    v_id = entry.get('id')
                                    proxy_url = entry.get('proxy_url')
                                    safe_pl_id = urllib.parse.quote(pl_title)
                                    if entry.get('is_error'):
                                        all_items.append(f"""
                                        <item id="{utils.xml_escape(v_id)}" parentID="{utils.xml_escape(safe_pl_id)}" restricted="1">
                                            <dc:title>{utils.xml_escape(entry.get('title'))}</dc:title>
                                            <upnp:class>{dummy_class}</upnp:class>
                                            <res protocolInfo="{audio_proto}">{utils.xml_escape(proxy_url)}</res>
                                        </item>""")
                                    else:
                                        title = utils.xml_escape(utils.format_item_title(entry, enum_idx=idx + 1))
                                        channel = utils.xml_escape(entry.get('channel', ''))
                                        creator_tags = f"<dc:creator>{channel}</dc:creator><upnp:artist>{channel}</upnp:artist><upnp:author>{channel}</upnp:author>" if channel else ""
                                        dur = utils.format_duration_dlna(entry.get('duration'))
                                        dur_attr = f' duration="{dur}"' if dur else ""
                                        is_audio_item = any(p in proxy_url for p in ("/play-audio/", "/redirect-audio/", "/proxy-audio/", "/audio/"))
                                        is_no_remux_item = any(p in proxy_url for p in ("/play-no-remux/", "/redirect-no-remux/", "/proxy-no-remux/", "/no-remux/"))
                                        if is_audio_item:
                                            upnp_class = "object.item.audioItem.musicTrack"
                                            proto = "http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                                        else:
                                            upnp_class = "object.item.videoItem.movie"
                                            enable_remux = cur_cfg.getboolean('proxy', 'enable_remux', fallback=False)
                                            remux_to_ts = cur_cfg.get('proxy', 'remux_target_format', fallback='ts').strip().lower() == 'ts'
                                            internal_ts = cur_cfg.getboolean('proxy', 'remux_use_internal_ts_muxer', fallback=True)
                                            srv_has_dash = bool(utils.get_service_config(pl_service).get('format_dash'))
                                            if "/remux/mp4/" in proxy_url or is_no_remux_item:
                                                is_ts = False
                                            elif "/remux/ts/" in proxy_url:
                                                is_ts = True
                                            elif "/remux/" in proxy_url:
                                                is_ts = remux_to_ts
                                            elif enable_remux and remux_to_ts:
                                                cached = utils.get_cached_url(v_id, service_name=pl_service)
                                                is_ts = cached.get('is_dash', False) if isinstance(cached, dict) else srv_has_dash
                                            else:
                                                is_ts = False
                                            if is_ts:
                                                op_flag = "11" if internal_ts else "00"
                                                proto = f"http-get:*:video/mpeg:DLNA.ORG_PN=AVC_TS_HD_EU;DLNA.ORG_OP={op_flag};DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                                            else:
                                                proto = "http-get:*:video/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                                        all_items.append(f"""
                                        <item id="{utils.xml_escape(v_id)}" parentID="{utils.xml_escape(safe_pl_id)}" restricted="1">
                                            <dc:title>{title}</dc:title>{creator_tags}
                                            <upnp:class>{upnp_class}</upnp:class>
                                            <res protocolInfo="{proto}"{dur_attr}>{utils.xml_escape(proxy_url)}</res>
                                        </item>""")
                                    break

                # --- root directory ---
                elif obj_id == "0":
                    if enable_refresh:
                        if refresh_sub:
                            all_items.append(_settings_container_xml("virtual_refresh_all_dir", "0", "[Refresh All Playlists...]", 1))
                        else:
                            all_title = "[Refresh in progress...]" if sync.is_busy() else "[Click to Refresh All Playlists]"
                            all_items.append(f"""
                            <item id="virtual_refresh_item" parentID="0" restricted="1">
                                <dc:title>{all_title}</dc:title>
                                <upnp:class>{dummy_class}</upnp:class>
                                <res protocolInfo="{audio_proto}">http://{host_ip}/virtual_refresh_stream</res>
                            </item>""")

                    if enable_settings:
                        all_items.append(_settings_container_xml("virtual_settings_menu", "0", "[Settings]", 8))

                    for reg in enabled_custom:
                        safe_reg_name = urllib.parse.quote(reg['name'])
                        all_items.append(_settings_container_xml(f"cpl_file:{safe_reg_name}", "0", reg['name']))

                    for folder_name in library.keys():
                        if folder_name in enabled_playlist_titles:
                            safe_id = urllib.parse.quote(folder_name)
                            pl_data = library.get(folder_name, {})
                            p_items = pl_data.get('items', []) if isinstance(pl_data, dict) else pl_data
                            cc = len(p_items) + (1 if enable_refresh else 0)
                            all_items.append(_settings_container_xml(safe_id, "0", folder_name, cc))

                # --- browse root refresh subfolder / trigger ---
                elif obj_id in ("virtual_refresh_all_dir", "virtual_refresh_item"):
                    parent = "virtual_refresh_all_dir" if refresh_sub else "0"
                    all_title = "[Refresh in progress...]" if sync.is_busy() else "[Click to Refresh All Playlists]"
                    all_items.append(f"""
                    <item id="virtual_refresh_item" parentID="{parent}" restricted="1">
                        <dc:title>{all_title}</dc:title>
                        <upnp:class>{dummy_class}</upnp:class>
                        <res protocolInfo="{audio_proto}">http://{host_ip}/virtual_refresh_stream</res>
                    </item>""")

                # --- browse virtual settings menu ---
                elif obj_id.startswith("virtual_settings_"):
                    if enable_settings:
                        all_items.extend(_build_settings_nodes(obj_id, cur_cfg, audio_proto, host_ip))

                # --- browse playlist refresh subfolder / trigger ---
                elif obj_id.startswith("virtual_refresh_dir_") or obj_id.startswith("virtual_refresh_folder_"):
                    prefix = "virtual_refresh_dir_" if obj_id.startswith("virtual_refresh_dir_") else "virtual_refresh_folder_"
                    encoded_folder = obj_id.replace(prefix, "", 1)
                    target_pl_name = urllib.parse.unquote(encoded_folder)
                    safe_folder = urllib.parse.quote(target_pl_name)
                    pl_title = "[Refresh in progress...]" if sync.is_syncing(target_pl_name) else "[Click to Refresh Playlist]"
                    parent = f"virtual_refresh_dir_{safe_folder}" if refresh_sub else safe_folder
                    all_items.append(f"""
                    <item id="virtual_refresh_folder_{safe_folder}" parentID="{utils.xml_escape(parent)}" restricted="1">
                        <dc:title>{pl_title}</dc:title>
                        <upnp:class>{dummy_class}</upnp:class>
                        <res protocolInfo="{audio_proto}">http://{host_ip}/virtual_refresh_stream?playlist={safe_folder}</res>
                    </item>""")

                # --- inside custom playlist folder ---
                elif obj_id.startswith("cpl_file:") or obj_id.startswith("cpl_path:"):
                    # format: cpl_path:[RegistryName]:[0/1/2]
                    parts = obj_id.split(':', 2)
                    reg_name = urllib.parse.unquote(parts[1])
                    internal_path = parts[2] if len(parts) > 2 else ""

                    # find matching file in registry
                    reg_entry = next((r for r in enabled_custom if r['name'] == reg_name), None)
                    if reg_entry:
                        safe_reg_name = urllib.parse.quote(reg_name)

                        # virtual refresh item for custom playlists with precache enabled
                        if enable_refresh and not internal_path and reg_entry.get('precache'):
                            if refresh_sub:
                                all_items.append(_settings_container_xml(f"virtual_refresh_dir_{safe_reg_name}", obj_id, "[Refresh Playlist...]", 1))
                            else:
                                pl_title = "[Refresh in progress...]" if sync.is_syncing(reg_name) else "[Click to Refresh Playlist]"
                                all_items.append(f"""
                                <item id="virtual_refresh_folder_{safe_reg_name}" parentID="{utils.xml_escape(obj_id)}" restricted="1">
                                    <dc:title>{pl_title}</dc:title>
                                    <upnp:class>{dummy_class}</upnp:class>
                                    <res protocolInfo="{audio_proto}">http://{host_ip}/virtual_refresh_stream?playlist={safe_reg_name}</res>
                                </item>""")

                        file_path = os.path.join(utils.CONFIG_DIR, reg_entry['file'])
                        nodes, inherited_mode = get_custom_node_and_mode(file_path, internal_path)

                        if nodes and isinstance(nodes, list):
                            for i, node in enumerate(nodes):
                                new_internal = f"{internal_path}/{i}" if internal_path else str(i)
                                child_id = f"cpl_path:{urllib.parse.quote(reg_name)}:{new_internal}"
                                all_items.append(build_custom_item_xml(node, child_id, obj_id, proxy_base, inherited_mode))

                # --- inside online playlist folder ---
                else:
                    requested_folder = urllib.parse.unquote(obj_id)
                    if requested_folder in enabled_playlist_titles:
                        safe_folder_id = urllib.parse.quote(requested_folder)

                        # folder specific refresh item
                        if enable_refresh:
                            if refresh_sub:
                                all_items.append(_settings_container_xml(f"virtual_refresh_dir_{safe_folder_id}", obj_id, "[Refresh Playlist...]", 1))
                            else:
                                pl_title = "[Refresh in progress...]" if sync.is_syncing(requested_folder) else "[Click to Refresh Playlist]"
                                all_items.append(f"""
                                <item id="virtual_refresh_folder_{safe_folder_id}" parentID="{utils.xml_escape(obj_id)}" restricted="1">
                                    <dc:title>{pl_title}</dc:title>
                                    <upnp:class>{dummy_class}</upnp:class>
                                    <res protocolInfo="{audio_proto}">http://{host_ip}/virtual_refresh_stream?playlist={safe_folder_id}</res>
                                </item>""")

                        # playlist items
                        if requested_folder in library:
                            pl_data = library[requested_folder]
                            items = pl_data.get('items', []) if isinstance(pl_data, dict) else pl_data
                            pl_service = pl_data.get('service', 'auto') if isinstance(pl_data, dict) else 'auto'
                            enable_remux = cur_cfg.getboolean('proxy', 'enable_remux', fallback=False)
                            remux_to_ts = cur_cfg.get('proxy', 'remux_target_format', fallback='ts').strip().lower() == 'ts'
                            internal_ts = cur_cfg.getboolean('proxy', 'remux_use_internal_ts_muxer', fallback=True)
                            srv_cfg = utils.get_service_config(pl_service)
                            srv_has_dash = bool(srv_cfg.get('format_dash'))

                            for idx, entry in enumerate(items):
                                v_id = entry.get('id')
                                proxy_url = entry.get('proxy_url')

                                if entry.get('is_error'):
                                    all_items.append(f"""
                                    <item id="{utils.xml_escape(v_id)}" parentID="{utils.xml_escape(obj_id)}" restricted="1">
                                        <dc:title>{utils.xml_escape(entry.get('title'))}</dc:title>
                                        <upnp:class>{dummy_class}</upnp:class>
                                        <res protocolInfo="{audio_proto}">{utils.xml_escape(proxy_url)}</res>
                                    </item>""")
                                    continue

                                # format title dynamically using shared utils helper
                                title = utils.xml_escape(utils.format_item_title(entry, enum_idx=idx + 1))
                                channel = utils.xml_escape(entry.get('channel', ''))
                                creator_tags = f"<dc:creator>{channel}</dc:creator><upnp:artist>{channel}</upnp:artist><upnp:author>{channel}</upnp:author>" if channel else ""

                                dur = utils.format_duration_dlna(entry.get('duration'))
                                dur_attr = f' duration="{dur}"' if dur else ""

                                is_audio_item = any(p in proxy_url for p in ("/play-audio/", "/redirect-audio/", "/proxy-audio/", "/audio/"))
                                is_no_remux_item = any(p in proxy_url for p in ("/play-no-remux/", "/redirect-no-remux/", "/proxy-no-remux/", "/no-remux/"))

                                if is_audio_item:
                                    upnp_class = "object.item.audioItem.musicTrack"
                                    proto = "http-get:*:audio/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                                else:
                                    upnp_class = "object.item.videoItem.movie"
                                    if "/remux/mp4/" in proxy_url or is_no_remux_item:
                                        is_ts = False
                                    elif "/remux/ts/" in proxy_url:
                                        is_ts = True
                                    elif "/remux/" in proxy_url:
                                        is_ts = remux_to_ts
                                    else:
                                        # default route (/play/...)
                                        if enable_remux and remux_to_ts:
                                            cached = utils.get_cached_url(v_id, service_name=pl_service)
                                            if isinstance(cached, dict):
                                                is_ts = cached.get('is_dash', False)
                                            else:
                                                is_ts = srv_has_dash
                                        else:
                                            is_ts = False

                                    if is_ts:
                                        op_flag = "11" if internal_ts else "00"
                                        proto = f"http-get:*:video/mpeg:DLNA.ORG_PN=AVC_TS_HD_EU;DLNA.ORG_OP={op_flag};DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                                    else:
                                        proto = "http-get:*:video/mp4:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"

                                all_items.append(f"""
                                <item id="{utils.xml_escape(v_id)}" parentID="{utils.xml_escape(obj_id)}" restricted="1">
                                    <dc:title>{title}</dc:title>{creator_tags}
                                    <upnp:class>{upnp_class}</upnp:class>
                                    <res protocolInfo="{proto}"{dur_attr}>{utils.xml_escape(proxy_url)}</res>
                                </item>""")

                total_matches = len(all_items)
                # if req_count is 0, take everything from start_idx
                end_idx = total_matches if req_count == 0 else start_idx + req_count
                sliced_list = all_items[start_idx:end_idx]
                number_returned = len(sliced_list)

                # construct inner XML
                inner_didl = (
                    '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                    'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
                    'xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/">'
                    f'{"".join(sliced_list)}'
                    '</DIDL-Lite>'
                )

                response_body = (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
                    '  <s:Body>\n'
                    '    <u:BrowseResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">\n'
                    f'      <Result>{utils.xml_escape(inner_didl)}</Result>\n'
                    f'      <NumberReturned>{number_returned}</NumberReturned>\n'
                    f'      <TotalMatches>{total_matches}</TotalMatches>\n'
                    f'      <UpdateID>{utils.get_system_update_id()}</UpdateID>\n'
                    '    </u:BrowseResponse>\n'
                    '  </s:Body>\n'
                    '</s:Envelope>'
                ).strip()
                self._send_soap_xml(response_body)

            else:
                utils.log(_LOG_SRC, f"Unhandled SOAP action from {self.client_address[0]}: {soap_action}", level=4)
                fault_body = (
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">\n'
                    '  <s:Body>\n'
                    '    <s:Fault>\n'
                    '      <faultcode>s:Client</faultcode>\n'
                    '      <faultstring>UPnPError</faultstring>\n'
                    '      <detail>\n'
                    '        <UPnPError xmlns="urn:schemas-upnp-org:control-1-0">\n'
                    '          <errorCode>401</errorCode>\n'
                    '          <errorDescription>Invalid Action</errorDescription>\n'
                    '        </UPnPError>\n'
                    '      </detail>\n'
                    '    </s:Fault>\n'
                    '  </s:Body>\n'
                    '</s:Envelope>'
                ).strip()
                self._send_soap_xml(fault_body, status=500)

    def do_DELETE(self):
        """Handle DIAL application stop requests."""
        if self.path.startswith("/apps/YouTube"):
            global _dial_app_state, _active_lounge_session
            _dial_app_state = "stopped"
            with _lounge_session_lock:
                _active_lounge_session = None
            utils.log(_LOG_SRC, "DIAL session ended by client.", "dial")
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

# ==============================================================================
# --- discovery engines (SSDP beacon & active M-SEARCH listener) ---
# ==============================================================================

def run_ssdp_beacon():
    """Periodically broadcasts the 3 UPnP-required NOTIFY packets to the local network."""
    config = utils.load_config()
    ssdp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    ssdp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, 'SO_REUSEPORT'):
        try:
            ssdp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except Exception:
            pass

    adv_ip = DLNA_IP if DLNA_IP != '0.0.0.0' else utils.get_local_ip()
    location_dlna = f"http://{adv_ip}:{DLNA_PORT}/desc.xml"
    location_dial = f"http://{adv_ip}:{DLNA_PORT}/dd.xml"

    targets = [
        ("upnp:rootdevice", f"{UUID}::upnp:rootdevice"),
        (UUID, UUID),
        ("urn:schemas-upnp-org:device:MediaServer:1", f"{UUID}::urn:schemas-upnp-org:device:MediaServer:1")
    ]

    dial_enabled = config.getboolean('dlna', 'enable_dial_server', fallback=True)

    while True:
        # send DLNA beacons
        for nt, usn in targets:
            dlna_packet = (
                f"NOTIFY * HTTP/1.1\r\n"
                f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                f"NT: {nt}\r\n"
                f"NTS: ssdp:alive\r\n"
                f"USN: {usn}\r\n"
                f"LOCATION: {location_dlna}\r\n"
                f"CACHE-CONTROL: max-age=1800\r\n"
                f"SERVER: {SERVER_STRING}\r\n\r\n"
            ).encode('utf-8')
            try:
                ssdp_sock.sendto(dlna_packet, (SSDP_ADDR, SSDP_PORT))
            except Exception:
                pass

        # send DIAL beacons
        if dial_enabled:
            dial_packet = (
                f"NOTIFY * HTTP/1.1\r\n"
                f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                f"NT: {DIAL_ST}\r\n"
                f"NTS: ssdp:alive\r\n"
                f"USN: {DIAL_UUID}::{DIAL_ST}\r\n"
                f"LOCATION: {location_dial}\r\n"
                f"CACHE-CONTROL: max-age=1800\r\n"
                f"SERVER: {SERVER_STRING}\r\n"
                f"BOOTID.UPNP.ORG: 1\r\n\r\n"
            ).encode('utf-8')
            try:
                ssdp_sock.sendto(dial_packet, (SSDP_ADDR, SSDP_PORT))
            except Exception:
                pass

        time.sleep(20)

def run_ssdp_listener():
    """Listens for active M-SEARCH queries from clients and responds with matching ST headers."""
    config = utils.load_config()
    ssdp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    ssdp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, 'SO_REUSEPORT'):
        try:
            ssdp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except Exception:
            pass

    ssdp_sock.bind(('', SSDP_PORT))

    # join multicast group on all interfaces (0.0.0.0 is critical for Linux/Raspberry Pi)
    mreq = socket.inet_aton(SSDP_ADDR) + socket.inet_aton('0.0.0.0')
    ssdp_sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)

    actual_ip = DLNA_IP if DLNA_IP != '0.0.0.0' else utils.get_local_ip()
    location_dlna = f"http://{actual_ip}:{DLNA_PORT}/desc.xml"
    location_dial = f"http://{actual_ip}:{DLNA_PORT}/dd.xml"

    dial_enabled = config.getboolean('dlna', 'enable_dial_server', fallback=True)

    while True:
        try:
            data, addr = ssdp_sock.recvfrom(2048)
            message = data.decode('utf-8', errors='ignore')

            if "M-SEARCH" in message:
                msg_lower = message.lower()

                # handle DIAL queries
                if ("service:dial:1" in msg_lower or DIAL_UUID.lower() in msg_lower) and dial_enabled:
                    utils.log(_LOG_SRC, f"DIAL M-SEARCH from {addr[0]}", "dial", level=4)
                    dial_response = (
                        f"HTTP/1.1 200 OK\r\n"
                        f"CACHE-CONTROL: max-age=1800\r\n"
                        f"DATE: {time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime())}\r\n"
                        f"EXT:\r\n"
                        f"LOCATION: {location_dial}\r\n"
                        f"SERVER: {SERVER_STRING}\r\n"
                        f"ST: {DIAL_ST}\r\n"
                        f"USN: {DIAL_UUID}::{DIAL_ST}\r\n"
                        f"BOOTID.UPNP.ORG: 1\r\n"
                        f"CONTENT-LENGTH: 0\r\n\r\n"
                    ).encode('utf-8')
                    ssdp_sock.sendto(dial_response, addr)
                    continue

                # build list of target responses matching client request
                responses = []

                if "ssdp:all" in msg_lower:
                    responses = [
                        ("upnp:rootdevice", f"{UUID}::upnp:rootdevice"),
                        (UUID, UUID),
                        ("urn:schemas-upnp-org:device:MediaServer:1", f"{UUID}::urn:schemas-upnp-org:device:MediaServer:1")
                    ]
                elif "rootdevice" in msg_lower:
                    responses = [("upnp:rootdevice", f"{UUID}::upnp:rootdevice")]
                elif "mediaserver" in msg_lower:
                    responses = [("urn:schemas-upnp-org:device:MediaServer:1", f"{UUID}::urn:schemas-upnp-org:device:MediaServer:1")]
                elif UUID.lower() in msg_lower:
                    responses = [(UUID, UUID)]
                else:
                    responses = [("upnp:rootdevice", f"{UUID}::upnp:rootdevice")]

                # handle DLNA queries
                for st_val, usn_val in responses:
                    dlna_response = (
                        f"HTTP/1.1 200 OK\r\n"
                        f"CACHE-CONTROL: max-age=1800\r\n"
                        f"DATE: {time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime())}\r\n"
                        f"EXT:\r\n"
                        f"LOCATION: {location_dlna}\r\n"
                        f"SERVER: {SERVER_STRING}\r\n"
                        f"ST: {st_val}\r\n"
                        f"USN: {usn_val}\r\n"
                        f"CONTENT-LENGTH: 0\r\n"
                        f"\r\n"
                    )
                    ssdp_sock.sendto(dlna_response.encode('utf-8'), addr)
        except Exception:
            time.sleep(0.5)

def scan_for_renderers():
    """Broadcasts an M-SEARCH query to locate all active UPnP MediaRenderers."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.settimeout(2.5)

    search_msg = (
        f"M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
        f"MAN: \"ssdp:discover\"\r\n"
        f"MX: 2\r\n"
        f"ST: urn:schemas-upnp-org:service:AVTransport:1\r\n\r\n"
    ).encode('utf-8')

    try:
        sock.sendto(search_msg, (SSDP_ADDR, SSDP_PORT))
    except Exception:
        return

    discovered = load_renderers()
    changed = False
    start_time = time.time()

    while time.time() - start_time < 3.0:
        try:
            data, addr = sock.recvfrom(2048)
            resp = data.decode('utf-8', errors='ignore')
            m_loc = re.search(r'LOCATION:\s*(http[^\r\n]+)', resp, re.IGNORECASE)
            if not m_loc:
                continue

            location_url = m_loc.group(1).strip()

            # fetch desc.xml and extract AVTransport control URL
            req = urllib.request.Request(location_url, headers={'User-Agent': SERVER_STRING})
            with urllib.request.urlopen(req, timeout=2.5) as r_xml:
                xml_text = r_xml.read().decode('utf-8', errors='ignore')

            # parse friendlyName
            m_name = re.search(r'<friendlyName[^>]*>(.*?)</friendlyName>', xml_text, re.IGNORECASE)
            friendly_name = m_name.group(1).strip() if m_name else addr[0]

            # parse UDN
            m_udn = re.search(r'<UDN[^>]*>(.*?)</UDN>', xml_text, re.IGNORECASE)
            udn = m_udn.group(1).strip() if m_udn else f"uuid:{addr[0]}"

            # parse AVTransport service controlURL
            m_srv = re.search(r'<serviceType[^>]*>urn:schemas-upnp-org:service:AVTransport:1</serviceType>.*?<controlURL[^>]*>(.*?)</controlURL>', xml_text, re.IGNORECASE | re.DOTALL)
            if not m_srv:
                continue

            raw_ctrl = m_srv.group(1).strip()
            ctrl_url = urllib.parse.urljoin(location_url, raw_ctrl)

            existing = discovered.get(udn, {})
            best_last_used = existing.get('last_used', 0)

            # deduplicate stale entries sharing the same control_url, ip, and name (e.g. rotating UUIDs)
            cfg_def_low = utils.load_config().get('dlna', 'default_renderer', fallback='').strip().lower()
            stale_keys = []
            for old_udn, old_info in discovered.items():
                if old_udn == udn:
                    continue
                if (
                    old_info.get('control_url') == ctrl_url
                    and old_info.get('ip') == addr[0]
                    and old_info.get('name') == friendly_name
                ):
                    best_last_used = max(best_last_used, old_info.get('last_used', 0))
                    if old_udn.lower() != cfg_def_low:
                        stale_keys.append(old_udn)
            for sk in stale_keys:
                del discovered[sk]

            discovered[udn] = {
                'name': friendly_name,
                'control_url': ctrl_url,
                'location': location_url,
                'ip': addr[0],
                'last_seen': time.time(),
                'last_used': best_last_used
            }
            changed = True
        except Exception:
            break

    sock.close()
    config = utils.load_config()
    config_default = config.get('dlna', 'default_renderer', fallback='').strip().lower()
    now = time.time()
    # inactivity timeout of 7 days
    ttl_limit = 7 * 86400

    pruned_renderers = {}
    for udn_key, r_info in discovered.items():
        is_default = (udn_key.lower() == config_default) or (r_info.get('name', '').lower() == config_default)
        last_seen = r_info.get('last_seen', 0)

        # prune renderes not seen in the last 7 days, except configured default renderer
        if is_default or (now - last_seen <= ttl_limit):
            pruned_renderers[udn_key] = r_info
        else:
            changed = True
            utils.log(_LOG_SRC, f"UPnP renderer '{r_info.get('name', udn_key)}' gone for 7 days, pruned from list.")

    if changed:
        save_renderers(pruned_renderers)

def run_renderer_scanner():
    """Background worker that periodically refreshes the active renderers list."""
    time.sleep(3)
    while True:
        config = utils.load_config()
        if config.getboolean('dlna', 'enable_renderer_discovery', fallback=True):
            try:
                scan_for_renderers()
            except Exception as e:
                utils.log(_LOG_SRC, f"Renderer scan error: {e}", level=2, type='W')
        time.sleep(60)

# ==============================================================================
# --- server lifecycle initialization ---
# ==============================================================================

class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTPServer with a hard cap on concurrent connections."""
    daemon_threads = True
    _conn_semaphore = threading.BoundedSemaphore(MAX_DLNA_CONNECTIONS)

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError, socket.timeout)):
            return
        super().handle_error(request, client_address)

    def process_request(self, request, client_address):
        if not self._conn_semaphore.acquire(blocking=False):
            utils.log(_LOG_SRC, f"Connection limit reached; dropping DLNA request from {client_address[0]}", level=2, type='W')
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_semaphore.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_semaphore.release()

def start_dlna():
    """Unified entrypoint launching discovery threads and blocking HTTP server."""
    # initialize callback for notifying GENA subscribers
    utils.set_system_update_callback(_notify_gena_subscribers)
    # fire background SSDP NOTIFY beacon broadcast loop
    threading.Thread(target=run_ssdp_beacon, daemon=True).start()
    # fire active SSDP M-SEARCH multicast listener loop
    threading.Thread(target=run_ssdp_listener, daemon=True).start()
    # fire active MediaRenderer discovery scanner loop
    threading.Thread(target=run_renderer_scanner, daemon=True).start()

    # start main blocking HTTP server loop for DLNA requests
    server = BoundedThreadingHTTPServer((DLNA_IP, DLNA_PORT), DLNAHandler)
    server.serve_forever()

if __name__ == "__main__":
    start_dlna()
