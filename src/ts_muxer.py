# ==============================================================================
# yt-dlna: src/ts_muxer.py
# Lightweight media gateway, proxying streaming playlists to DLNA/UPnP clients
#
# Copyright (c) 2026 Fabian Schneider (@fabianswebworld) and contributors
# Licensed under the MIT License - see LICENSE file for details.
# SPDX-License-Identifier: MIT
# ==============================================================================

import math
import struct
import threading
from collections import OrderedDict
import requests
import dvb_sub

TS_PKT_SIZE = 188
PID_PAT = 0x0000
PID_PMT = 0x1000
PID_VIDEO = 0x0100
PID_AUDIO = 0x0101
PID_SUB_BASE = 0x0102
PID_NULL = 0x1FFF

BASE_PTS_90K = 126000  # 1.4s lead so PCR < DTS <= PTS never underflows
PCR_INTERVAL_90K = 1800   # 20 ms
PAT_PMT_INTERVAL_90K = 22500  # 250 ms
MAX_AUDIO_PES_FRAMES = 6
MAX_AUDIO_PES_BYTES = 2400

NULL_PACKET = b'\x47\x1f\xff\x10' + b'\xff' * 184
ANNEXB_SC = b'\x00\x00\x00\x01'
H264_AUD = b'\x00\x00\x00\x01\x09\xf0'

class TSMuxError(Exception):
    """Raised when a DASH stream is unsupported or fails virtual TS muxing."""

class TSMuxOverflowError(TSMuxError):
    """Raised if a muxed segment exceeds its pre-allocated virtual slot size."""

class TSUpstreamAuthError(TSMuxError):
    """Raised when an upstream CDN Range request returns 403, 404, or 410."""
    def __init__(self, status_code, stream_label=""):
        self.status_code = status_code
        self.stream_label = stream_label
        super().__init__(f"Upstream {stream_label} range request failed (HTTP {status_code})")

def _crc32_mpeg2(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc

def _build_pat_payload():
    body = struct.pack('>BHHBBBHH', 0x00, 0xB00D, 0x0001, 0xC1, 0x00, 0x00, 0x0001, 0xE000 | PID_PMT)
    payload = b'\x00' + body + struct.pack('>I', _crc32_mpeg2(body))
    return payload + b'\xff' * (184 - len(payload))

def _build_pmt_payload(sub_streams=None):
    es_video = struct.pack('>BHH', 0x1B, 0xE000 | PID_VIDEO, 0xF000)  # H.264 video
    es_audio = struct.pack('>BHH', 0x0F, 0xE000 | PID_AUDIO, 0xF000)  # AAC ADTS audio
    es_subs = b''
    if sub_streams:
        for st in sub_streams:
            lang_3 = dvb_sub.iso639_2(st['lang']).encode('ascii')[:3]
            sub_desc = struct.pack('>BB3sBHH', 0x59, 8, lang_3, 0x10, dvb_sub.PAGE_ID, dvb_sub.PAGE_ID)
            es_subs += struct.pack('>BHH', 0x06, 0xE000 | st['pid'], 0xF000 | len(sub_desc)) + sub_desc
    tail = struct.pack('>HBBBHH', 0x0001, 0xC1, 0x00, 0x00, 0xE000 | PID_VIDEO, 0xF000) + es_video + es_audio + es_subs
    body = struct.pack('>BH', 0x02, 0xB000 | (len(tail) + 4)) + tail
    payload = b'\x00' + body + struct.pack('>I', _crc32_mpeg2(body))
    return payload + b'\xff' * (184 - len(payload))

_PAT_PAYLOAD = _build_pat_payload()
_PMT_PAYLOAD = _build_pmt_payload()

def _encode_ts90(val, marker_nibble):
    val &= 0x1FFFFFFFF
    return bytes((
        (marker_nibble << 4) | ((val >> 29) & 0x0E) | 1,
        (val >> 22) & 0xFF,
        ((val >> 14) & 0xFE) | 1,
        (val >> 7) & 0xFF,
        ((val << 1) & 0xFE) | 1,
    ))

def _encode_pcr(pcr_90k):
    base = pcr_90k & 0x1FFFFFFFF
    return bytes((
        (base >> 25) & 0xFF,
        (base >> 17) & 0xFF,
        (base >> 9) & 0xFF,
        (base >> 1) & 0xFF,
        ((base & 1) << 7) | 0x7E,
        0x00,
    ))

def _adts_header(frame_len, profile_minus_1, sf_idx, chan_cfg):
    total_len = frame_len + 7
    return bytes((
        0xFF,
        0xF1,  # MPEG-4, layer 0, no CRC
        ((profile_minus_1 & 0x03) << 6) | ((sf_idx & 0x0F) << 2) | ((chan_cfg >> 2) & 0x01),
        ((chan_cfg & 0x03) << 6) | ((total_len >> 11) & 0x03),
        (total_len >> 3) & 0xFF,
        ((total_len & 0x07) << 5) | 0x1F,
        0xFC,
    ))

def _iter_boxes(buf, start=0, end=None):
    if end is None:
        end = len(buf)
    pos = start
    while pos + 8 <= end:
        size = struct.unpack_from('>I', buf, pos)[0]
        btype = buf[pos + 4:pos + 8]
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack_from('>Q', buf, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        box_end = pos + size
        yield pos, btype, hdr, size, min(box_end, end), box_end > end
        if size < hdr:
            break
        pos = box_end

def _read_desc_len(buf, off):
    length = 0
    for _ in range(4):
        b = buf[off]
        off += 1
        length = (length << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return length, off

def _parse_avcc(payload):
    if len(payload) < 7:
        raise TSMuxError("Invalid avcC box")
    nalu_len_size = (payload[4] & 0x03) + 1
    num_sps = payload[5] & 0x1F
    off = 6
    sps_list = []
    for _ in range(num_sps):
        l = struct.unpack_from('>H', payload, off)[0]
        sps_list.append(bytes(payload[off + 2:off + 2 + l]))
        off += 2 + l
    num_pps = payload[off]
    off += 1
    pps_list = []
    for _ in range(num_pps):
        l = struct.unpack_from('>H', payload, off)[0]
        pps_list.append(bytes(payload[off + 2:off + 2 + l]))
        off += 2 + l
    sps_pps = b''.join(ANNEXB_SC + n for n in (sps_list + pps_list))
    return {'nalu_len_size': nalu_len_size, 'sps_pps': sps_pps}

def _parse_esds(payload):
    off = 4  # skip version+flags
    while off < len(payload):
        tag = payload[off]
        off += 1
        length, off = _read_desc_len(payload, off)
        end = off + length
        if tag == 0x03:  # ES_Descriptor
            flags = payload[off + 2]
            off += 3
            if flags & 0x80:
                off += 2
            if flags & 0x40:
                off += 1 + payload[off]
            if flags & 0x20:
                off += 2
        elif tag == 0x04:  # DecoderConfigDescriptor
            off += 13
        elif tag == 0x05:  # DecoderSpecificInfo (AudioSpecificConfig)
            asc = payload[off:end]
            if len(asc) < 2:
                raise TSMuxError("AudioSpecificConfig too short")
            aot = (asc[0] >> 3) & 0x1F
            sf_idx = ((asc[0] & 0x07) << 1) | ((asc[1] >> 7) & 0x01)
            chan_cfg = (asc[1] >> 3) & 0x0F
            if aot not in (1, 2, 3, 4) or sf_idx >= 13 or chan_cfg == 0:
                raise TSMuxError(f"Unsupported AAC AudioSpecificConfig (aot={aot}, sf_idx={sf_idx}, ch={chan_cfg})")
            return {'profile_minus_1': aot - 1, 'sf_idx': sf_idx, 'chan_cfg': chan_cfg}
        else:
            off = end
    raise TSMuxError("Missing AudioSpecificConfig in esds")

def _parse_moov(buf, start, end):
    info = {}
    for pos, btype, hdr, size, bend, _ in _iter_boxes(buf, start, end):
        if btype in (b'trak', b'mdia', b'minf', b'stbl'):
            info.update(_parse_moov(buf, pos + hdr, bend))
        elif btype == b'mdhd':
            ver = buf[pos + hdr]
            ts_off = pos + hdr + (12 if ver == 0 else 20)
            info['timescale'] = struct.unpack_from('>I', buf, ts_off)[0]
        elif btype == b'stsd':
            for sp, st, sh, ss, send, _ in _iter_boxes(buf, pos + hdr + 8, bend):
                info['sample_entry'] = st
                if st in (b'avc1', b'avc3') and sp + sh + 28 <= send:
                    info['width'], info['height'] = struct.unpack_from('>HH', buf, sp + sh + 24)
                child_start = sp + sh + (78 if st in (b'avc1', b'avc3') else 28 if st == b'mp4a' else 0)
                if child_start < send:
                    for cp, ct, ch, cs, cend, _ in _iter_boxes(buf, child_start, send):
                        if ct == b'avcC':
                            info['avcC'] = _parse_avcc(buf[cp + ch:cend])
                        elif ct == b'esds':
                            info['esds'] = _parse_esds(buf[cp + ch:cend])
        elif btype == b'mvex':
            for mp, mt, mh, ms, mend, _ in _iter_boxes(buf, pos + hdr, bend):
                if mt == b'trex':
                    _, def_dur, def_size, def_flags = struct.unpack_from('>IIII', buf, mp + mh + 8)
                    info['trex_def_dur'] = def_dur
                    info['trex_def_size'] = def_size
                    info['trex_def_flags'] = def_flags
    return info

def _parse_sidx(buf, pos, hdr, size, file_box_end):
    p = pos + hdr
    ver = buf[p]
    _, timescale = struct.unpack_from('>II', buf, p + 4)
    if ver == 0:
        ept, first_off = struct.unpack_from('>II', buf, p + 12)
        off = p + 20
    else:
        ept, first_off = struct.unpack_from('>QQ', buf, p + 12)
        off = p + 28
    _, ref_count = struct.unpack_from('>HH', buf, off)
    off += 4

    cur_off = file_box_end + first_off
    cur_dts = ept
    segs = []
    for _ in range(ref_count):
        if off + 12 > pos + size:
            break
        w0, dur, w2 = struct.unpack_from('>III', buf, off)
        if (w0 >> 31) & 1:
            raise TSMuxError("Nested sidx references are not supported")
        seg_size = w0 & 0x7FFFFFFF
        sap = (w2 >> 31) & 1
        segs.append({
            'offset': cur_off,
            'size': seg_size,
            'start_dts': cur_dts,
            'end_dts': cur_dts + dur,
            'dur': dur,
            'sap': sap,
        })
        cur_off += seg_size
        cur_dts += dur
        off += 12

    if not segs or not timescale:
        raise TSMuxError("Empty or invalid sidx box")
    return timescale, segs

def _parse_segment_samples(seg_buf, moov_info, is_video):
    """Parses moof+mdat inside a single segment buffer and returns list of (dts, pts, is_key, memoryview)."""
    moof_pos = moof_hdr = moof_end = None
    mdat_data_start = mdat_end = None

    for pos, btype, hdr, size, bend, _ in _iter_boxes(seg_buf):
        if btype == b'moof' and moof_pos is None:
            moof_pos, moof_hdr, moof_end = pos, hdr, bend
        elif btype == b'mdat' and mdat_data_start is None:
            mdat_data_start, mdat_end = pos + hdr, bend

    if moof_pos is None or mdat_data_start is None:
        raise TSMuxError("Segment missing moof or mdat box")

    def_dur = moov_info.get('trex_def_dur', 0)
    def_size = moov_info.get('trex_def_size', 0)
    def_flags = moov_info.get('trex_def_flags', 0)
    base_decode_time = 0
    trun_list = []

    for pos, btype, hdr, size, bend, _ in _iter_boxes(seg_buf, moof_pos + moof_hdr, moof_end):
        if btype == b'traf':
            for tp, tt, th, ts, tend, _ in _iter_boxes(seg_buf, pos + hdr, bend):
                if tt == b'tfhd':
                    flags = int.from_bytes(seg_buf[tp + th + 1:tp + th + 4], 'big')
                    off = tp + th + 8
                    if flags & 0x000001:
                        off += 8
                    if flags & 0x000002:
                        off += 4
                    if flags & 0x000008:
                        def_dur = struct.unpack_from('>I', seg_buf, off)[0]
                        off += 4
                    if flags & 0x000010:
                        def_size = struct.unpack_from('>I', seg_buf, off)[0]
                        off += 4
                    if flags & 0x000020:
                        def_flags = struct.unpack_from('>I', seg_buf, off)[0]
                        off += 4
                elif tt == b'tfdt':
                    ver = seg_buf[tp + th]
                    base_decode_time = struct.unpack_from('>I' if ver == 0 else '>Q', seg_buf, tp + th + 4)[0]
                elif tt == b'trun':
                    trun_list.append((tp + th, tend))

    if not trun_list:
        raise TSMuxError("Segment moof missing trun box")

    mv = memoryview(seg_buf)
    timescale = moov_info['timescale']
    cur_dts = base_decode_time
    samples = []

    data_pos = mdat_data_start
    for tr_start, tr_end in trun_list:
        ver = seg_buf[tr_start]
        flags = int.from_bytes(seg_buf[tr_start + 1:tr_start + 4], 'big')
        count = struct.unpack_from('>I', seg_buf, tr_start + 4)[0]
        off = tr_start + 8

        if flags & 0x000001:
            data_offset = struct.unpack_from('>i', seg_buf, off)[0]
            data_pos = moof_pos + data_offset
            off += 4

        first_flags = None
        if flags & 0x000004:
            first_flags = struct.unpack_from('>I', seg_buf, off)[0]
            off += 4

        has_dur = bool(flags & 0x000100)
        has_size = bool(flags & 0x000200)
        has_flags = bool(flags & 0x000400)
        has_cts = bool(flags & 0x000800)
        cts_fmt = '>i' if ver == 1 else '>I'

        for i in range(count):
            dur = struct.unpack_from('>I', seg_buf, off)[0] if has_dur else def_dur
            if has_dur:
                off += 4
            sz = struct.unpack_from('>I', seg_buf, off)[0] if has_size else def_size
            if has_size:
                off += 4
            if has_flags:
                sflags = struct.unpack_from('>I', seg_buf, off)[0]
                off += 4
            elif i == 0 and first_flags is not None:
                sflags = first_flags
            else:
                sflags = def_flags
            cts = struct.unpack_from(cts_fmt, seg_buf, off)[0] if has_cts else 0
            if has_cts:
                off += 4

            if data_pos + sz > mdat_end:
                raise TSMuxError("Sample extends beyond mdat")

            dts_90k = BASE_PTS_90K + (cur_dts * 90000) // timescale
            pts_90k = BASE_PTS_90K + ((cur_dts + cts) * 90000) // timescale
            if pts_90k < dts_90k:
                pts_90k = dts_90k
            is_key = ((sflags & 0x00010000) == 0) if is_video else False

            samples.append((dts_90k, pts_90k, is_key, mv[data_pos:data_pos + sz]))
            data_pos += sz
            cur_dts += dur

    return samples

def _avcc_to_annexb(sample_mv, nalu_len_size, sps_pps, is_key):
    parts = [H264_AUD]
    pos = 0
    total = len(sample_mv)
    has_sps = False
    nalus = []

    while pos + nalu_len_size <= total:
        nlen = int.from_bytes(sample_mv[pos:pos + nalu_len_size], 'big')
        pos += nalu_len_size
        if nlen <= 0 or pos + nlen > total:
            break
        nal_type = sample_mv[pos] & 0x1F
        if nal_type == 9:  # skip existing AUD
            pos += nlen
            continue
        if nal_type == 7:
            has_sps = True
        nalus.append(sample_mv[pos:pos + nlen])
        pos += nlen

    if is_key and not has_sps:
        parts.append(sps_pps)
    for nalu in nalus:
        parts.append(ANNEXB_SC)
        parts.append(nalu)
    return b''.join(parts)

def _packetize_pes(out_pkts, pid, pes_data, pcr_90k=None, random_access=False):
    mv = memoryview(pes_data)
    pos = 0
    total = len(mv)
    first = True

    while pos < total:
        rem = total - pos
        hdr_word = (0x4000 | pid) if first else pid
        want_pcr = first and (pcr_90k is not None)
        want_rai = first and random_access

        if want_pcr:
            # adaptation field: len(1) + flags(1) + pcr(6) = 8 bytes min
            max_payload = 176
            if rem >= max_payload:
                chunk = mv[pos:pos + max_payload]
                af_flags = 0x10 | (0x40 if want_rai else 0x00)
                pkt = struct.pack('>BHB', 0x47, hdr_word, 0x30) + bytes((7, af_flags)) + _encode_pcr(pcr_90k) + bytes(chunk)
                pos += max_payload
            else:
                stuff_len = max_payload - rem
                af_flags = 0x10 | (0x40 if want_rai else 0x00)
                pkt = (
                    struct.pack('>BHB', 0x47, hdr_word, 0x30)
                    + bytes((7 + stuff_len, af_flags))
                    + _encode_pcr(pcr_90k)
                    + (b'\xff' * stuff_len)
                    + bytes(mv[pos:])
                )
                pos = total
        elif rem >= 184 or (want_rai and rem == 183):
            if want_rai:
                # 1-byte len + 1-byte flags (RAI) = 2 bytes adaptation, 182 bytes payload
                pkt = struct.pack('>BHB', 0x47, hdr_word, 0x30) + b'\x01\x40' + bytes(mv[pos:pos + 182])
                pos += 182
            else:
                pkt = struct.pack('>BHB', 0x47, hdr_word, 0x10) + bytes(mv[pos:pos + 184])
                pos += 184
        elif rem == 183 and not want_rai:
            pkt = struct.pack('>BHB', 0x47, hdr_word, 0x30) + b'\x00' + bytes(mv[pos:])
            pos = total
        else:
            af_len = 183 - rem
            af_flags = 0x40 if want_rai else 0x00
            pkt = struct.pack('>BHB', 0x47, hdr_word, 0x30) + bytes((af_len, af_flags)) + (b'\xff' * (af_len - 1)) + bytes(mv[pos:])
            pos = total

        out_pkts.append(pkt)
        first = False

def _build_psi_pkt(pid, payload):
    return struct.pack('>BHB', 0x47, 0x4000 | pid, 0x10) + payload

class VirtualTSMuxer:
    """Deterministic segmented virtual MPEG-TS muxer over seekable fMP4 DASH URLs."""

    def __init__(self, v_url, a_url, sub_tracks=None, sub_cfg=None):
        self.v_url = v_url
        self.a_url = a_url
        self._sess = requests.Session()
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._audio_seg_cache = OrderedDict()  # idx -> list[(dts_90k, adts_bytes)]
        self._slot_cache = OrderedDict()       # seg_idx -> bytes (un-CC'd or base-CC'd slot)

        self.v_moov, self.v_ts, self.v_segs = self._probe_stream(v_url, expect_video=True)
        self.a_moov, self.a_ts, self.a_segs = self._probe_stream(a_url, expect_video=False)

        self.nalu_len_size = self.v_moov['avcC']['nalu_len_size']
        self.sps_pps = self.v_moov['avcC']['sps_pps']
        self.aac_prof = self.a_moov['esds']['profile_minus_1']
        self.aac_sf_idx = self.a_moov['esds']['sf_idx']
        self.aac_chan = self.a_moov['esds']['chan_cfg']

        self._sub_streams = self._init_sub_streams(sub_tracks, sub_cfg) if sub_tracks and sub_cfg else []
        self._pmt_payload = _build_pmt_payload(self._sub_streams) if self._sub_streams else _PMT_PAYLOAD

        # compute max audio byte rate across all sidx segments for safe slot sizing
        a_max_bps = max(
            (s['size'] / (s['dur'] / self.a_ts)) for s in self.a_segs if s['dur'] > 0
        )

        # pre-compute deterministic virtual byte slot map driven by video sidx segments
        self.slots = []
        v_off = 0
        n_subs = len(self._sub_streams)
        for idx, vseg in enumerate(self.v_segs):
            dur_s = vseg['dur'] / self.v_ts
            v_raw = vseg['size']
            a_raw_bound = int(math.ceil(dur_s * a_max_bps)) + 4096
            # extra allowance on final segment in case audio runs slightly longer than video
            if idx == len(self.v_segs) - 1:
                a_end_s = self.a_segs[-1]['end_dts'] / self.a_ts
                v_end_s = vseg['end_dts'] / self.v_ts
                if a_end_s > v_end_s:
                    a_raw_bound += int(math.ceil((a_end_s - v_end_s) * a_max_bps)) + 4096

            # generous per-frame/PSI/PCR overhead (handles static/quiet low-bitrate scenes too)
            frame_overhead = int(math.ceil(dur_s * 60)) * 240 + int(math.ceil(dur_s * 8)) * 220 + 24576
            sub_allowance = n_subs * max(49152, int(math.ceil(dur_s * 10240))) if n_subs else 0
            ts_hdr_overhead = int((v_raw + a_raw_bound) * 0.06)
            slot_size = ((v_raw + a_raw_bound + frame_overhead + sub_allowance + ts_hdr_overhead + TS_PKT_SIZE - 1) // TS_PKT_SIZE) * TS_PKT_SIZE

            t0_90k = (vseg['start_dts'] * 90000) // self.v_ts
            t1_90k = (vseg['end_dts'] * 90000) // self.v_ts

            self.slots.append({
                'idx': idx,
                'v_start': v_off,
                'v_end': v_off + slot_size,
                'size': slot_size,
                't0_90k': t0_90k,
                't1_90k': t1_90k,
            })
            v_off += slot_size

        self.total_size = v_off

    def close(self):
        try:
            self._sess.close()
        except Exception:
            pass

    def _init_sub_streams(self, sub_tracks, sub_cfg):
        if not dvb_sub.PILLOW_AVAILABLE:
            return []
        font_path = sub_cfg.get('font_path', '')
        if not font_path:
            return []
        vid_w = self.v_moov.get('width') or 1920
        vid_h = self.v_moov.get('height') or 1080
        can_w, can_h, ref_h = dvb_sub.compute_canvas(vid_w, vid_h, sub_cfg.get('max_resolution', ''))
        try:
            enc = dvb_sub.DVBSubEncoder(
                can_w,
                can_h,
                font_path,
                font_size=sub_cfg.get('font_size', 32),
                ref_h=ref_h,
                bottom_margin=sub_cfg.get('bottom_margin', 0.07),
                line_spacing=sub_cfg.get('line_spacing'),
                style=sub_cfg.get('style', 'box'),
                box_opacity=sub_cfg.get('box_opacity', 0.7),
                dropshadow_opacity=sub_cfg.get('dropshadow_opacity', 0.6),
                outline_opacity=sub_cfg.get('outline_opacity', 1.0),
                text_opacity=sub_cfg.get('text_opacity', 1.0),
                brightness=sub_cfg.get('brightness', 1.0),
            )
        except Exception:
            return []

        streams = []
        for idx, tr in enumerate(sub_tracks):
            sub_url = tr.get('url')
            if not sub_url:
                continue
            try:
                sr = self._sess.get(sub_url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=(5, 10))
                if sr.status_code != 200:
                    continue
                cues = dvb_sub.parse_subtitle_cues(sr.text, tr.get('ext', 'json3'))
                if not cues:
                    continue
            except Exception:
                continue
            streams.append({
                'pid': PID_SUB_BASE + idx,
                'lang': tr.get('lang', 'und'),
                'cues': cues,
                'enc': enc,
                'pes_cache': {},
                'clear_cache': {},
            })
        return streams

    def _get_sub_events_for_window(self, t0_90k, t1_90k, is_first):
        if not self._sub_streams:
            return []
        events = []
        for st in self._sub_streams:
            pid = st['pid']
            cues = st['cues']
            enc = st['enc']
            pes_cache = st['pes_cache']
            clear_cache = st['clear_cache']
            for c_idx, (s_ms, e_ms, styled_lines) in enumerate(cues):
                cs = s_ms * 90
                ce = e_ms * 90
                if ce <= t0_90k:
                    continue
                if cs >= t1_90k:
                    break
                # emit cue if it starts in this segment or is already active across segment start
                emit_t = t0_90k if cs < t0_90k else cs
                ver_show = (c_idx * 2) & 0x0F
                pes = pes_cache.get(c_idx)
                if pes is None:
                    pes = enc.encode_cue(styled_lines, ver=ver_show)
                    pes_cache[c_idx] = pes
                events.append((BASE_PTS_90K + emit_t, 2, BASE_PTS_90K + emit_t, False, (pid, pes)))
                # emit clear display set if cue ends inside this segment with a gap before the next cue
                if t0_90k < ce <= t1_90k:
                    next_s = cues[c_idx + 1][0] * 90 if (c_idx + 1) < len(cues) else None
                    if next_s is None or (next_s - ce) > 4500:
                        ver_clr = (c_idx * 2 + 1) & 0x0F
                        cpes = clear_cache.get(ver_clr)
                        if cpes is None:
                            cpes = enc.encode_clear(ver=ver_clr)
                            clear_cache[ver_clr] = cpes
                        events.append((BASE_PTS_90K + ce, 2, BASE_PTS_90K + ce, False, (pid, cpes)))
        return events

    def try_update_streams(self, new_mux):
        """Swaps upstream URLs/session from new_mux if container layout is identical."""
        if (
            new_mux.total_size != self.total_size
            or new_mux.v_ts != self.v_ts
            or new_mux.a_ts != self.a_ts
            or new_mux.nalu_len_size != self.nalu_len_size
            or new_mux.sps_pps != self.sps_pps
            or new_mux.aac_prof != self.aac_prof
            or new_mux.aac_sf_idx != self.aac_sf_idx
            or new_mux.aac_chan != self.aac_chan
            or new_mux.v_segs != self.v_segs
            or new_mux.a_segs != self.a_segs
            or len(new_mux._sub_streams) != len(self._sub_streams)
        ):
            return False
        with self._lock:
            self.v_url = new_mux.v_url
            self.a_url = new_mux.a_url
            self._sess = new_mux._sess
        return True

    def _fetch_range(self, url, start, end, label=""):
        with self._lock:
            sess = self._sess
        r = sess.get(url, headers={'Range': f'bytes={start}-{end}'}, timeout=(5, 15))
        if r.status_code in (403, 404, 410):
            raise TSUpstreamAuthError(r.status_code, label)
        if r.status_code not in (200, 206):
            raise TSMuxError(f"Upstream {label} range request failed (HTTP {r.status_code})")
        return r.content

    def _probe_stream(self, url, expect_video):
        label = "video" if expect_video else "audio"
        head = self._fetch_range(url, 0, 65535, label=label)
        moov_info = None
        sidx_res = None

        for pos, btype, hdr, size, bend, trunc in _iter_boxes(head):
            if btype == b'moov':
                if trunc:
                    mbuf = self._fetch_range(url, pos, pos + size - 1, label=label)
                    moov_info = _parse_moov(mbuf, hdr, len(mbuf))
                else:
                    moov_info = _parse_moov(head, pos + hdr, bend)
            elif btype == b'sidx':
                if trunc:
                    sbuf = self._fetch_range(url, pos, pos + size - 1, label=label)
                    sidx_res = _parse_sidx(sbuf, 0, hdr, size, pos + size)
                else:
                    sidx_res = _parse_sidx(head, pos, hdr, size, pos + size)

        if not moov_info or not sidx_res:
            raise TSMuxError("Stream lacks moov or sidx box (not seekable fMP4)")
        if expect_video and 'avcC' not in moov_info:
            raise TSMuxError("Video stream is not H.264/AVC")
        if not expect_video and 'esds' not in moov_info:
            raise TSMuxError("Audio stream is not AAC/mp4a")

        ts, segs = sidx_res
        return moov_info, ts, segs

    def _get_audio_seg_frames(self, a_idx):
        with self._lock:
            if a_idx in self._audio_seg_cache:
                self._audio_seg_cache.move_to_end(a_idx)
                return self._audio_seg_cache[a_idx]

        aseg = self.a_segs[a_idx]
        abuf = self._fetch_range(self.a_url, aseg['offset'], aseg['offset'] + aseg['size'] - 1, label="audio")
        raw_samples = _parse_segment_samples(abuf, self.a_moov, is_video=False)
        frames = [
            (dts, _adts_header(len(data), self.aac_prof, self.aac_sf_idx, self.aac_chan) + bytes(data))
            for dts, _, _, data in raw_samples
        ]

        with self._lock:
            self._audio_seg_cache[a_idx] = frames
            self._audio_seg_cache.move_to_end(a_idx)
            while len(self._audio_seg_cache) > 3:
                self._audio_seg_cache.popitem(last=False)
        return frames

    def _get_audio_bundles_for_window(self, t0_90k, t1_90k, is_first, is_last):
        selected = []
        for a_idx, aseg in enumerate(self.a_segs):
            a_t0 = (aseg['start_dts'] * 90000) // self.a_ts
            a_t1 = (aseg['end_dts'] * 90000) // self.a_ts
            if a_t1 <= t0_90k:
                continue
            if not is_last and a_t0 >= t1_90k:
                break
            frames = self._get_audio_seg_frames(a_idx)
            for dts, adts_data in frames:
                rel_dts = dts - BASE_PTS_90K
                if (is_first or rel_dts >= t0_90k) and (is_last or rel_dts < t1_90k):
                    selected.append((dts, adts_data))

        # group up to MAX_AUDIO_PES_FRAMES / MAX_AUDIO_PES_BYTES per PES packet
        bundles = []
        cur_pts = None
        cur_parts = []
        cur_bytes = 0
        for dts, data in selected:
            if cur_parts and (len(cur_parts) >= MAX_AUDIO_PES_FRAMES or cur_bytes + len(data) > MAX_AUDIO_PES_BYTES):
                bundles.append((cur_pts, b''.join(cur_parts)))
                cur_parts = []
                cur_bytes = 0
            if not cur_parts:
                cur_pts = dts
            cur_parts.append(data)
            cur_bytes += len(data)
        if cur_parts:
            bundles.append((cur_pts, b''.join(cur_parts)))
        return bundles

    def _build_raw_slot(self, seg_idx):
        with self._lock:
            if seg_idx in self._slot_cache:
                self._slot_cache.move_to_end(seg_idx)
                return self._slot_cache[seg_idx], None

        slot = self.slots[seg_idx]
        vseg = self.v_segs[seg_idx]
        vbuf = self._fetch_range(self.v_url, vseg['offset'], vseg['offset'] + vseg['size'] - 1, label="video")
        v_samples = _parse_segment_samples(vbuf, self.v_moov, is_video=True)
        a_bundles = self._get_audio_bundles_for_window(
            slot['t0_90k'], slot['t1_90k'],
            is_first=(seg_idx == 0),
            is_last=(seg_idx == len(self.slots) - 1),
        )

        # merge video frames, audio PES bundles, and optional DVB subtitle events in decode-timestamp order
        events = [(dts, 0, pts, is_key, data) for dts, pts, is_key, data in v_samples]
        events.extend((dts, 1, dts, False, data) for dts, data in a_bundles)
        events.extend(self._get_sub_events_for_window(slot['t0_90k'], slot['t1_90k'], is_first=(seg_idx == 0)))
        events.sort(key=lambda x: (x[0], x[1]))

        slot_pkts = slot['size'] // TS_PKT_SIZE
        pkts = [
            _build_psi_pkt(PID_PAT, _PAT_PAYLOAD),
            _build_psi_pkt(PID_PMT, self._pmt_payload),
        ]
        last_pcr_dts = None
        last_psi_dts = events[0][0] if events else 0

        for dts, kind, pts, is_key, data in events:
            if dts - last_psi_dts >= PAT_PMT_INTERVAL_90K:
                pkts.append(_build_psi_pkt(PID_PAT, _PAT_PAYLOAD))
                pkts.append(_build_psi_pkt(PID_PMT, self._pmt_payload))
                last_psi_dts = dts

            if kind == 0:
                annexb = _avcc_to_annexb(data, self.nalu_len_size, self.sps_pps, is_key)
                if pts != dts:
                    pes_hdr = b'\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a' + _encode_ts90(pts, 0x03) + _encode_ts90(dts, 0x01)
                else:
                    pes_hdr = b'\x00\x00\x01\xe0\x00\x00\x80\x80\x05' + _encode_ts90(pts, 0x02)
                pcr = None
                if last_pcr_dts is None or (dts - last_pcr_dts) >= PCR_INTERVAL_90K:
                    pcr = max(0, dts - 900)
                    last_pcr_dts = dts
                _packetize_pes(pkts, PID_VIDEO, pes_hdr + annexb, pcr_90k=pcr, random_access=is_key)
            elif kind == 1:
                pes_len = 3 + 5 + len(data)
                pes_hdr = b'\x00\x00\x01\xc0' + struct.pack('>HBBB', pes_len, 0x80, 0x80, 5) + _encode_ts90(pts, 0x02)
                _packetize_pes(pkts, PID_AUDIO, pes_hdr + data)
            else:
                sub_pid, sub_payload = data
                pes_len = 3 + 5 + len(sub_payload)
                if pes_len <= 65535:
                    sub_pkts = []
                    pes_hdr = b'\x00\x00\x01\xbd' + struct.pack('>HBBB', pes_len, 0x84, 0x80, 5) + _encode_ts90(pts, 0x02)
                    _packetize_pes(sub_pkts, sub_pid, pes_hdr + sub_payload)
                    # keep safe headroom so unusually dense subtitle bursts never overflow the slot
                    if len(pkts) + len(sub_pkts) + 16 <= slot_pkts:
                        pkts.extend(sub_pkts)

        real_count = len(pkts)
        if real_count > slot_pkts:
            raise TSMuxOverflowError(
                f"Segment {seg_idx} overflowed slot ({real_count * TS_PKT_SIZE} > {slot['size']} bytes)"
            )

        pad_count = slot_pkts - real_count
        if pad_count == 0:
            raw_slot = b''.join(pkts)
        else:
            # distribute 0x1FFF null packets evenly across the segment to avoid PCR gaps
            gaps = min(pad_count, max(1, real_count // 32))
            step = max(1, real_count // gaps)
            out = bytearray(slot['size'])
            wp = 0
            emitted_pad = 0
            for i, pkt in enumerate(pkts):
                out[wp:wp + TS_PKT_SIZE] = pkt
                wp += TS_PKT_SIZE
                if emitted_pad < pad_count and ((i + 1) % step == 0 or i == real_count - 1):
                    remaining_gaps = max(1, gaps - (i // step))
                    take = pad_count - emitted_pad if i == real_count - 1 else min(
                        pad_count - emitted_pad,
                        max(1, (pad_count - emitted_pad) // remaining_gaps),
                    )
                    if take > 0:
                        pad_bytes = NULL_PACKET * take
                        out[wp:wp + len(pad_bytes)] = pad_bytes
                        wp += len(pad_bytes)
                        emitted_pad += take
            if wp != slot['size']:
                rem_nulls = (slot['size'] - wp) // TS_PKT_SIZE
                out[wp:] = NULL_PACKET * rem_nulls
            raw_slot = bytes(out)

        stats = (real_count * TS_PKT_SIZE, slot['size'])
        with self._lock:
            self._slot_cache[seg_idx] = raw_slot
            self._slot_cache.move_to_end(seg_idx)
            while len(self._slot_cache) > 2:
                self._slot_cache.popitem(last=False)
        return raw_slot, stats

    def _find_slot_idx(self, byte_pos):
        lo, hi = 0, len(self.slots) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            s = self.slots[mid]
            if byte_pos < s['v_start']:
                hi = mid - 1
            elif byte_pos >= s['v_end']:
                lo = mid + 1
            else:
                return mid
        return len(self.slots) - 1

    def find_slot_by_time(self, time_s):
        """Finds the segment index containing the given time in seconds."""
        t_90k = int(time_s * 90000)
        lo, hi = 0, len(self.slots) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            s = self.slots[mid]
            if t_90k < s['t0_90k']:
                hi = mid - 1
            elif t_90k >= s['t1_90k']:
                lo = mid + 1
            else:
                return mid
        return max(0, min(len(self.slots) - 1, lo))

    @property
    def duration_s(self):
        return self.slots[-1]['t1_90k'] / 90000.0 if self.slots else 0.0

    def prepare_for_byte(self, byte_pos):
        """Fetches and muxes the slot covering byte_pos (no-op if already cached)."""
        self._build_raw_slot(self._find_slot_idx(byte_pos))

    def iter_range(self, start=0, end=None, chunk_size=188 * 348, on_auth_refresh=None):
        """Yields exact bytes for HTTP Range [start, end] (inclusive) with continuous CCs."""
        if end is None or end >= self.total_size:
            end = self.total_size - 1
        if start > end or start >= self.total_size:
            return

        cc = {PID_PAT: 0, PID_PMT: 0, PID_VIDEO: 0, PID_AUDIO: 0}
        for st in self._sub_streams:
            cc[st['pid']] = 0
        seg_idx = self._find_slot_idx(start)
        last_refresh_seg = -1
        refresh_count = 0

        while seg_idx < len(self.slots):
            slot = self.slots[seg_idx]
            if slot['v_start'] > end:
                break

            cur_v, cur_a = self.v_url, self.a_url
            try:
                raw_slot, _ = self._build_raw_slot(seg_idx)
            except TSUpstreamAuthError:
                if on_auth_refresh and seg_idx != last_refresh_seg and refresh_count < 3:
                    last_refresh_seg = seg_idx
                    refresh_count += 1
                    if on_auth_refresh(cur_v, cur_a):
                        continue
                raise

            buf = bytearray(raw_slot)
            # stamp continuous 4-bit continuity counters per PID across this response
            for off in range(0, len(buf), TS_PKT_SIZE):
                pid = ((buf[off + 1] & 0x1F) << 8) | buf[off + 2]
                if pid in cc:
                    buf[off + 3] = (buf[off + 3] & 0xF0) | cc[pid]
                    cc[pid] = (cc[pid] + 1) & 0x0F

            slice_start = max(0, start - slot['v_start'])
            slice_end = min(len(buf), end - slot['v_start'] + 1)
            for off in range(slice_start, slice_end, chunk_size):
                yield bytes(buf[off:min(off + chunk_size, slice_end)])

            seg_idx += 1
