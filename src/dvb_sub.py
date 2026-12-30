# ==============================================================================
# yt-dlna: src/dvb_sub.py
# Lightweight media gateway, proxying streaming playlists to DLNA/UPnP clients
#
# Copyright (c) 2026 Fabian Schneider (@fabianswebworld) and contributors
# Licensed under the MIT License - see LICENSE file for details.
# SPDX-License-Identifier: MIT
# ==============================================================================

import html
import json
import re
import struct

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
    PILLOW_AVAILABLE = True
except ImportError:
    PILLOW_AVAILABLE = False

PAGE_ID = 0x0001
CLUT_ID = 0x00
REGION_ID = 0x00
OBJECT_ID = 0x0000

VALID_STYLES = ("box", "dropshadow", "outline", "none")

ISO639_MAP = {
    "de": "deu", "en": "eng", "fr": "fra", "es": "spa", "it": "ita",
    "nl": "nld", "pl": "pol", "pt": "por", "ru": "rus", "ja": "jpn",
    "ko": "kor", "zh": "zho", "sv": "swe", "da": "dan", "no": "nor",
    "fi": "fin", "cs": "ces", "sk": "slk", "hu": "hun", "tr": "tur",
    "el": "ell", "ro": "ron", "uk": "ukr", "ar": "ara", "he": "heb",
}

NAMED_COLORS = {
    "white": (255, 255, 255),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
    "aqua": (0, 255, 255),
    "green": (0, 255, 0),
    "lime": (0, 255, 0),
    "magenta": (255, 0, 255),
    "fuchsia": (255, 0, 255),
    "red": (255, 0, 0),
    "blue": (0, 128, 255),
    "orange": (255, 165, 0),
}

# precomputed 256-entry lookup tables for fast C-level quantization in Pillow
_LUT_AA_IDX = [0 if v < 85 else (2 if v < 175 else 3) for v in range(256)]
_LUT_AA_MASK = [0 if v < 85 else 255 for v in range(256)]
_LUT_NONE_AA_IDX = [0 if v < 48 else (1 if v < 120 else (2 if v < 192 else 3)) for v in range(256)]
_LUT_NONE_AA_MASK = [0 if v < 48 else 255 for v in range(256)]
_LUT_BIN_MASK = [255 if v >= 128 else 0 for v in range(256)]

def base_lang(lang_code):
    return (lang_code or "").split("-", 1)[0].split("_", 1)[0].strip().lower()

def iso639_2(lang_code):
    base = base_lang(lang_code) or "und"
    if base in ISO639_MAP:
        return ISO639_MAP[base]
    if len(base) == 3 and base.isalpha():
        return base
    return "und"

def _clamp01(val, default=1.0):
    try:
        return max(0.0, min(1.0, float(val)))
    except Exception:
        return default

def _alpha_to_t(alpha):
    return max(0, min(255, int(round(255 * (1.0 - _clamp01(alpha))))))

def _rgb_to_ycrcb(r, g, b):
    y = max(0, min(255, round(16 + 0.256788 * r + 0.504129 * g + 0.097906 * b)))
    cr = max(0, min(255, round(128 + 0.439216 * r - 0.367788 * g - 0.071427 * b)))
    cb = max(0, min(255, round(128 - 0.148223 * r - 0.290993 * g + 0.439216 * b)))
    return y, cr, cb

def _parse_color(val):
    if not val:
        return None
    v = val.strip().lower()
    if v in NAMED_COLORS:
        return NAMED_COLORS[v]
    m = re.match(r"^#?([0-9a-f]{6})$", v)
    if m:
        hx = m.group(1)
        return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
    return None

def compute_canvas(video_w, video_h, max_res_str=""):
    s = (max_res_str or "").strip().lower()
    if not s or s == "0":
        return max(2, video_w & ~1), max(2, video_h & ~1), 720
    try:
        max_w, max_h = [int(x) for x in s.split("x", 1)]
    except Exception:
        max_w, max_h = 1280, 720
    if max_w <= 0 or max_h <= 0:
        return max(2, video_w & ~1), max(2, video_h & ~1), 720
    if video_w <= max_w and video_h <= max_h:
        return max(2, video_w & ~1), max(2, video_h & ~1), max_h
    scale = min(max_w / video_w, max_h / video_h)
    return max(2, int(round(video_w * scale)) & ~1), max(2, int(round(video_h * scale)) & ~1), max_h

def _find_track_for_lang(pool, lang_pref):
    candidates = sorted(
        (k for k in pool.keys() if base_lang(k) == lang_pref),
        key=lambda k: (0 if k.lower().endswith("-orig") else (1 if k.lower() == lang_pref else 2), k),
    )
    for code in candidates:
        tracks = pool[code]
        for ext in ("json3", "vtt"):
            hit = next(
                (t for t in tracks if t.get("ext") == ext and t.get("url") and "tlang=" not in t["url"]),
                None,
            )
            if hit:
                return code, ext, hit["url"]
    return None

def pick_subtitle_tracks(info, lang_prefs, allow_auto=True, max_tracks=8):
    """Extracts all matching non-translated subtitle tracks for the configured languages."""
    prefs = []
    for item in (lang_prefs or []):
        bl = base_lang(item)
        if bl and bl not in prefs:
            prefs.append(bl)
    if not prefs:
        return []

    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    picked = []
    seen_langs = set()

    for pref in prefs:
        if pref in seen_langs:
            continue
        hit = _find_track_for_lang(manual, pref)
        tr_type = "manual"
        if not hit and allow_auto:
            hit = _find_track_for_lang(auto, pref)
            tr_type = "auto"
        if hit:
            code, ext, url = hit
            picked.append({"url": url, "lang": code, "ext": ext, "type": tr_type})
            seen_langs.add(pref)
            if len(picked) >= max_tracks:
                break

    return picked

def filter_tracks_for_mux(sub_tracks, lang_prefs, include_multiple=False, allow_auto=True, orig_lang=None, max_tracks=4):
    """Selects which cached subtitle tracks to actually mux into the TS stream."""
    if not sub_tracks:
        return []

    prefs = []
    for item in (lang_prefs or []):
        bl = base_lang(item)
        if bl and bl not in prefs:
            prefs.append(bl)

    eligible = [
        tr for tr in sub_tracks
        if tr.get("url") and (allow_auto or tr.get("type", tr.get("kind", "manual")) != "auto")
    ]
    if not eligible:
        return []

    if include_multiple:
        ordered = []
        for pref in prefs:
            for tr in eligible:
                if base_lang(tr.get("lang")) == pref and tr not in ordered:
                    ordered.append(tr)
                    break
        if not ordered:
            ordered = eligible
        return ordered[:max_tracks]

    orig_base = base_lang(orig_lang)
    order = ([orig_base] + [p for p in prefs if p != orig_base]) if orig_base in prefs else prefs

    # prefer manual over auto when choosing a single track
    for want_type in ("manual", "auto"):
        for pref in order:
            for tr in eligible:
                t_type = tr.get("type", tr.get("kind", "manual"))
                if t_type == want_type and base_lang(tr.get("lang")) == pref:
                    return [tr]
    return []

# --- ETSI EN 300 743 2-bit RLE encoder (Table 9) ---

class _BitWriter:
    def __init__(self):
        self.buf = bytearray()
        self.cur = 0
        self.bits = 0

    def write(self, val, nbits):
        while nbits > 0:
            space = 8 - self.bits
            take = min(space, nbits)
            shift = nbits - take
            self.cur = (self.cur << take) | ((val >> shift) & ((1 << take) - 1))
            self.bits += take
            nbits -= take
            if self.bits == 8:
                self.buf.append(self.cur)
                self.cur = 0
                self.bits = 0

    def align(self):
        if self.bits > 0:
            self.buf.append(self.cur << (8 - self.bits))
            self.cur = 0
            self.bits = 0

def _emit_run(bw, color, length):
    while length > 0:
        if color == 0:
            if length == 1:
                bw.write(0b0001, 4)
                length -= 1
            elif length == 2:
                bw.write(0b000001, 6)
                length -= 2
            elif 3 <= length <= 10:
                bw.write((0b001 << 5) | ((length - 3) << 2), 8)
                length = 0
            elif length == 11:
                bw.write(0b0001, 4)
                bw.write((0b001 << 5) | (7 << 2), 8)
                length = 0
            elif 12 <= length <= 27:
                bw.write((0b000010 << 6) | ((length - 12) << 2), 12)
                length = 0
            elif length == 28:
                bw.write(0b0001, 4)
                bw.write((0b000010 << 6) | (15 << 2), 12)
                length = 0
            else:
                chunk = min(length, 284)
                bw.write((0b000011 << 10) | ((chunk - 29) << 2), 16)
                length -= chunk
        else:
            if length == 1:
                bw.write(color, 2)
                length -= 1
            elif length == 2:
                bw.write((color << 2) | color, 4)
                length -= 2
            elif 3 <= length <= 10:
                bw.write((0b001 << 5) | ((length - 3) << 2) | color, 8)
                length = 0
            elif length == 11:
                bw.write(color, 2)
                bw.write((0b001 << 5) | (7 << 2) | color, 8)
                length = 0
            elif 12 <= length <= 27:
                bw.write((0b000010 << 6) | ((length - 12) << 2) | color, 12)
                length = 0
            elif length == 28:
                bw.write(color, 2)
                bw.write((0b000010 << 6) | (15 << 2) | color, 12)
                length = 0
            else:
                chunk = min(length, 284)
                bw.write((0b000011 << 10) | ((chunk - 29) << 2) | color, 16)
                length -= chunk

def _encode_2bit_field(raw_bytes, width, start_row, height):
    bw = _BitWriter()
    for y in range(start_row, height, 2):
        bw.write(0x10, 8)
        row_off = y * width
        row_end = row_off + width
        i = row_off
        while i < row_end:
            c = raw_bytes[i]
            j = i + 1
            while j < row_end and raw_bytes[j] == c:
                j += 1
            _emit_run(bw, c, j - i)
            i = j
        bw.write(0b000000, 6)
        bw.align()
        bw.write(0xF0, 8)
    return bytes(bw.buf)

def _dvb_seg(seg_type, payload):
    return struct.pack(">BBHH", 0x0F, seg_type, PAGE_ID, len(payload)) + payload

class DVBSubEncoder:
    def __init__(
        self,
        canvas_w,
        canvas_h,
        font_path,
        font_size=32,
        ref_h=720,
        bottom_margin=0.07,
        line_spacing=None,
        style="box",
        box_opacity=0.7,
        dropshadow_opacity=0.6,
        outline_opacity=1.0,
        text_opacity=1.0,
        brightness=1.0,
    ):
        if not PILLOW_AVAILABLE:
            raise RuntimeError("Pillow is not installed")
        self.canvas_w = canvas_w
        self.canvas_h = canvas_h
        if ref_h > 0 and canvas_h < ref_h:
            self.font_size = max(14, int(round(font_size * (canvas_h / ref_h))))
        else:
            self.font_size = max(14, int(font_size))
        self.bottom_margin = int(round(canvas_h * max(0.0, min(0.4, bottom_margin))))

        st = (style or "box").strip().lower()
        self.style = st if st in VALID_STYLES else "box"

        self.box_opacity = _clamp01(box_opacity, 0.7)
        self.dropshadow_opacity = _clamp01(dropshadow_opacity, 0.6)
        self.outline_opacity = _clamp01(outline_opacity, 1.0)
        self.text_opacity = _clamp01(text_opacity, 1.0)
        self.brightness = _clamp01(brightness, 1.0)

        self.box_t = _alpha_to_t(self.box_opacity)
        self.shadow_t = _alpha_to_t(self.dropshadow_opacity)
        self.shadow2_t = _alpha_to_t(self.dropshadow_opacity * 0.5)
        self.outline_t = _alpha_to_t(self.outline_opacity)
        self.outline2_t = _alpha_to_t(self.outline_opacity * 0.5)
        self.fg_t = _alpha_to_t(self.text_opacity)

        self.font = ImageFont.truetype(font_path, self.font_size)
        ascent, descent = self.font.getmetrics()
        self.line_h = ascent + descent
        self.pad_x = max(6, self.font_size // 3)
        self.pad_y = max(3, self.font_size // 10)
        if line_spacing is None or str(line_spacing).strip() == "":
            self.line_gap = 0
        else:
            try:
                self.line_gap = int(line_spacing)
            except Exception:
                self.line_gap = 0

        self.shadow_off = max(2, int(round(self.font_size / 16.0)))
        self.style_pad = 3 if self.style == "outline" else (self.shadow_off * 2 + 2 if self.style == "dropshadow" else 0)
        self.max_text_w = int(canvas_w * 0.86)

    def _scale_fg(self, rgb):
        b = self.brightness
        return (
            max(0, min(255, int(round(rgb[0] * b)))),
            max(0, min(255, int(round(rgb[1] * b)))),
            max(0, min(255, int(round(rgb[2] * b)))),
        )

    def _render_span_mask(self, text, is_bold, is_italic):
        adv = max(1, int(round(self.font.getlength(text))))
        bold_px = max(1, self.font_size // 28) if is_bold else 0
        shear = 0.20 if is_italic else 0.0
        extra_l = int(self.line_h * shear) + 2 if is_italic else 0
        extra_r = self.style_pad + 4
        w = adv + bold_px + extra_l + extra_r
        h = self.line_h + 2 + self.style_pad * 2
        img = Image.new("L", (w, h), 0)
        drw = ImageDraw.Draw(img)
        drw.text((extra_l, 1 + self.style_pad), text, font=self.font, fill=255)
        if bold_px:
            drw.text((extra_l + bold_px, 1 + self.style_pad), text, font=self.font, fill=255)
        if is_italic:
            img = img.transform(
                (w, h),
                Image.Transform.AFFINE,
                (1.0, shear, -shear * h * 0.5, 0.0, 1.0, 0.0),
                resample=Image.Resampling.BILINEAR,
            )
        return img, adv + bold_px

    def _spans_to_words(self, spans):
        # group span runs into atomic word chunks (preserving inline style per piece)
        words = []
        cur = []
        for text, color, bold, italic in spans:
            parts = re.split(r"(\s+)", text)
            for part in parts:
                if not part:
                    continue
                if part.isspace():
                    if cur:
                        words.append((cur, False))
                        cur = []
                    words.append(([(part, color, bold, italic)], True))
                else:
                    cur.append((part, color, bold, italic))
        if cur:
            words.append((cur, False))
        return words

    def _measure_spans(self, spans):
        return sum(self.font.getlength(t) for t, _, _, _ in spans)

    def _trim_spans(self, spans):
        out = list(spans)
        while out and not out[0][0].strip():
            out.pop(0)
        while out and not out[-1][0].strip():
            out.pop()
        if out:
            t, c, b, it = out[0]
            out[0] = (t.lstrip(), c, b, it)
        if out:
            t, c, b, it = out[-1]
            out[-1] = (t.rstrip(), c, b, it)
        return [s for s in out if s[0]]

    def _flatten_words(self, word_entries):
        spans = []
        for pieces, _ in word_entries:
            spans.extend(pieces)
        return self._trim_spans(spans)

    def _balanced_split(self, spans):
        words = self._spans_to_words(spans)
        non_ws = [i for i, (_, is_ws) in enumerate(words) if not is_ws]
        if len(non_ws) < 2:
            return None

        full_text = "".join(t for t, _, _, _ in spans).strip()
        half = len(full_text) / 2.0

        best = None
        acc = 0
        for i, (pieces, is_ws) in enumerate(words):
            acc += sum(len(t) for t, _, _, _ in pieces)
            if is_ws:
                continue
            diff = abs(acc - half)
            if best is None or diff < best[0]:
                best = (diff, i)

        if best is None:
            return None
        split_idx = best[1]
        left = self._flatten_words(words[:split_idx + 1])
        right = self._flatten_words(words[split_idx + 1:])
        if not left or not right:
            return None
        if self._measure_spans(left) <= self.max_text_w and self._measure_spans(right) <= self.max_text_w:
            return [left, right]
        return None

    def _wrap_spans(self, styled_lines):
        out = []
        for spans in styled_lines:
            cleaned = self._trim_spans(spans)
            if not cleaned:
                continue
            if self._measure_spans(cleaned) <= self.max_text_w:
                out.append(cleaned)
                continue

            # try balanced midpoint break into 2 lines first
            bal = self._balanced_split(cleaned)
            if bal:
                out.extend(bal)
                continue

            # fallback: greedy pixel-width wrap
            cur_line = []
            cur_w = 0.0
            for text, color, bold, italic in cleaned:
                parts = re.split(r"(\s+)", text)
                for part in parts:
                    if not part:
                        continue
                    pw = self.font.getlength(part)
                    if cur_line and part.strip() and (cur_w + pw > self.max_text_w):
                        out.append(self._trim_spans(cur_line))
                        cur_line = [(part, color, bold, italic)]
                        cur_w = pw
                    else:
                        if not cur_line and not part.strip():
                            continue
                        cur_line.append((part, color, bold, italic))
                        cur_w += pw
            if cur_line:
                trimmed = self._trim_spans(cur_line)
                if trimmed:
                    out.append(trimmed)
        return out

    def _closest_color_idx(self, c, c1, c2):
        d1 = (c[0] - c1[0]) ** 2 + (c[1] - c1[1]) ** 2 + (c[2] - c1[2]) ** 2
        d2 = (c[0] - c2[0]) ** 2 + (c[1] - c2[1]) ** 2 + (c[2] - c2[2]) ** 2
        return 2 if d1 <= d2 else 3

    def _make_cds_payload(self, ver, palette_rgba_t):
        parts = [bytes((CLUT_ID, (ver << 4) & 0xF0))]
        for idx, (r, g, b, t) in enumerate(palette_rgba_t):
            y, cr, cb = _rgb_to_ycrcb(r, g, b)
            parts.append(struct.pack(">BBBBBB", idx, 0x81, y, cr, cb, t))
        return b"".join(parts)

    def _build_palette(self, fg_colors):
        two_color_mode = len(fg_colors) >= 2
        if two_color_mode:
            c1 = self._scale_fg(fg_colors[0])
            c2 = self._scale_fg(fg_colors[1])
            bg_t = self.box_t if self.style == "box" else (
                self.shadow_t if self.style == "dropshadow" else (
                    self.outline_t if self.style == "outline" else 255
                )
            )
            return [
                (0, 0, 0, 255),
                (0, 0, 0, bg_t),
                (c1[0], c1[1], c1[2], self.fg_t),
                (c2[0], c2[1], c2[2], self.fg_t),
            ], True

        fg = self._scale_fg(fg_colors[0])
        if self.style == "box":
            src_a = self.text_opacity * 0.5
            dst_a = self.box_opacity
            out_a = src_a + dst_a * (1.0 - src_a)
            if out_a > 0.0:
                ratio = src_a / out_a
                mid = (
                    int(round(fg[0] * ratio)),
                    int(round(fg[1] * ratio)),
                    int(round(fg[2] * ratio)),
                )
            else:
                mid = fg
            bg0 = (0, 0, 0, 255) if dst_a > 0.0 else (fg[0], fg[1], fg[2], 255)
            return [
                bg0,
                (0, 0, 0, self.box_t),
                (mid[0], mid[1], mid[2], _alpha_to_t(out_a)),
                (fg[0], fg[1], fg[2], self.fg_t),
            ], False
        elif self.style == "dropshadow":
            return [
                (0, 0, 0, 255),
                (0, 0, 0, self.shadow_t),
                (0, 0, 0, self.shadow2_t),
                (fg[0], fg[1], fg[2], self.fg_t),
            ], False
        elif self.style == "outline":
            return [
                (0, 0, 0, 255),
                (0, 0, 0, self.outline_t),
                (0, 0, 0, self.outline2_t),
                (fg[0], fg[1], fg[2], self.fg_t),
            ], False
        else:
            # 'none': non-premultiplied 3-level alpha AA (entry 0 matches fg to avoid dark scaler fringes)
            return [
                (fg[0], fg[1], fg[2], 255),
                (fg[0], fg[1], fg[2], _alpha_to_t(self.text_opacity * 0.33)),
                (fg[0], fg[1], fg[2], _alpha_to_t(self.text_opacity * 0.67)),
                (fg[0], fg[1], fg[2], self.fg_t),
            ], False

    def encode_clear(self, ver=0):
        v = ver & 0x0F
        dds = _dvb_seg(0x14, struct.pack(">BHH", (v << 4) & 0xF0, self.canvas_w - 1, self.canvas_h - 1))
        pcs = _dvb_seg(0x10, bytes((20, (v << 4) | 0x0B)))
        eds = _dvb_seg(0x80, b"")
        return b"\x20\x00" + dds + pcs + eds + b"\xff"

    def encode_cue(self, styled_lines, ver=0):
        wrapped = self._wrap_spans(styled_lines)
        if not wrapped:
            return self.encode_clear(ver)

        fg_colors = []
        for spans in wrapped:
            for text, color, _, _ in spans:
                if text.strip() and color not in fg_colors:
                    fg_colors.append(color)
        if not fg_colors:
            fg_colors = [(255, 255, 255)]

        palette, two_color_mode = self._build_palette(fg_colors)

        rendered_lines = []
        max_box_w = 0
        for spans in wrapped:
            rendered_spans = []
            total_w = 0
            for text, color, bold, italic in spans:
                mask, adv = self._render_span_mask(text, bold, italic)
                rendered_spans.append((mask, adv, color))
                total_w += adv
            extra = self.pad_x if self.style == "box" else (self.style_pad + 4)
            box_w = total_w + 2 * extra
            max_box_w = max(max_box_w, box_w)
            rendered_lines.append((rendered_spans, total_w, box_w))

        reg_w = min(self.canvas_w & ~1, (max_box_w + 1) & ~1)
        box_h = self.line_h + 2 * self.pad_y
        step_y = max(1, box_h + self.line_gap)
        reg_h = min(self.canvas_h & ~1, ((len(rendered_lines) - 1) * step_y + box_h + self.style_pad * 2 + 1) & ~1)
        reg_x = max(0, ((self.canvas_w - reg_w) // 2) & ~1)
        reg_y = max(0, (self.canvas_h - self.bottom_margin - reg_h) & ~1)

        region_img = Image.new("L", (reg_w, reg_h), 0)
        reg_draw = ImageDraw.Draw(region_img)
        y_cursor = self.style_pad

        for rendered_spans, total_w, box_w in rendered_lines:
            if y_cursor + box_h + self.style_pad > reg_h:
                break
            if self.style == "box" and self.box_opacity > 0.0:
                bx0 = max(0, (reg_w - box_w) // 2)
                bx1 = min(reg_w, bx0 + box_w)
                if bx1 > bx0:
                    reg_draw.rectangle([bx0, y_cursor, bx1 - 1, min(reg_h - 1, y_cursor + box_h - 1)], fill=1)

            mask_h = self.line_h + 4 + self.style_pad * 2
            x_cursor = max(0, (reg_w - total_w) // 2)
            y_text = y_cursor + self.pad_y - self.style_pad

            if not two_color_mode:
                line_mask = Image.new("L", (reg_w, mask_h), 0)
                for mask, adv, _ in rendered_spans:
                    mw, mh = mask.size
                    lx0 = x_cursor - 2
                    crop_x0 = max(0, -lx0)
                    dest_x0 = max(0, lx0)
                    crop_w = min(mw, reg_w - lx0) - crop_x0
                    if crop_w > 0:
                        part = mask.crop((crop_x0, 0, crop_x0 + crop_w, min(mh, mask_h)))
                        existing = line_mask.crop((dest_x0, 0, dest_x0 + crop_w, part.size[1]))
                        line_mask.paste(ImageChops.lighter(existing, part), (dest_x0, 0))
                    x_cursor += adv

                if self.style == "box":
                    region_img.paste(line_mask.point(_LUT_AA_IDX), (0, y_text - 1), mask=line_mask.point(_LUT_AA_MASK))
                elif self.style == "dropshadow":
                    bin_m = line_mask.point(_LUT_BIN_MASK)
                    s1 = self.shadow_off
                    s2 = self.shadow_off * 2
                    region_img.paste(2, (s2, y_text - 1 + s2), mask=bin_m)
                    region_img.paste(1, (s1, y_text - 1 + s1), mask=bin_m)
                    region_img.paste(3, (0, y_text - 1), mask=bin_m)
                elif self.style == "outline":
                    bin_m = line_mask.point(_LUT_BIN_MASK)
                    outer = bin_m.filter(ImageFilter.MaxFilter(5))
                    inner = bin_m.filter(ImageFilter.MaxFilter(3))
                    region_img.paste(2, (0, y_text - 1), mask=outer)
                    region_img.paste(1, (0, y_text - 1), mask=inner)
                    region_img.paste(3, (0, y_text - 1), mask=bin_m)
                else:
                    region_img.paste(line_mask.point(_LUT_NONE_AA_IDX), (0, y_text - 1), mask=line_mask.point(_LUT_NONE_AA_MASK))
            else:
                for mask, adv, color in rendered_spans:
                    c_idx = self._closest_color_idx(color, fg_colors[0], fg_colors[1])
                    bin_m = mask.point(_LUT_BIN_MASK)
                    if self.style == "dropshadow":
                        s1 = self.shadow_off
                        region_img.paste(1, (x_cursor - 2 + s1, y_text - 1 + s1), mask=bin_m)
                    elif self.style == "outline":
                        ring = bin_m.filter(ImageFilter.MaxFilter(3))
                        region_img.paste(1, (x_cursor - 2, y_text - 1), mask=ring)
                    region_img.paste(c_idx, (x_cursor - 2, y_text - 1), mask=bin_m)
                    x_cursor += adv

            y_cursor += step_y

        raw_grid = region_img.tobytes()
        top_bytes = _encode_2bit_field(raw_grid, reg_w, 0, reg_h)
        bot_bytes = _encode_2bit_field(raw_grid, reg_w, 1, reg_h)
        ods_pad = b"\x00" if ((len(top_bytes) + len(bot_bytes)) & 1) else b""

        v = ver & 0x0F
        dds = _dvb_seg(0x14, struct.pack(">BHH", (v << 4) & 0xF0, self.canvas_w - 1, self.canvas_h - 1))
        pcs = _dvb_seg(0x10, struct.pack(">BBBBHH", 20, (v << 4) | 0x0B, REGION_ID, 0xFF, reg_x, reg_y))
        rcs = _dvb_seg(
            0x11,
            struct.pack(">BBHHBBBBHHH", REGION_ID, (v << 4) | 0x08, reg_w, reg_h, 0x24, CLUT_ID, 0, 0, OBJECT_ID, 0, 0),
        )
        cds = _dvb_seg(0x12, self._make_cds_payload(v, palette))
        ods = _dvb_seg(
            0x13,
            struct.pack(">HBHH", OBJECT_ID, (v << 4) & 0xF0, len(top_bytes), len(bot_bytes))
            + top_bytes + bot_bytes + ods_pad,
        )
        eds = _dvb_seg(0x80, b"")
        return b"\x20\x00" + dds + pcs + rcs + cds + ods + eds + b"\xff"


# --- Subtitle parsing (YouTube json3 + VTT/SRT fallback) ---

def _parse_inline_tags(text):
    tokens = re.split(r"(</?(?:b|i|font|c)(?:\.[^>]*|\s+[^>]*)?>)", text, flags=re.I)
    color_stack = [(255, 255, 255)]
    bold = 0
    italic = 0
    spans = []
    for tok in tokens:
        if not tok:
            continue
        low = tok.lower()
        if low == "<b>":
            bold += 1
        elif low == "</b>":
            bold = max(0, bold - 1)
        elif low == "<i>":
            italic += 1
        elif low == "</i>":
            italic = max(0, italic - 1)
        elif low.startswith("<font"):
            m = re.search(r'color=["\']?([^"\'\s>]+)', tok, re.I)
            parsed = _parse_color(m.group(1)) if m else None
            color_stack.append(parsed or color_stack[-1])
        elif low == "</font>":
            if len(color_stack) > 1:
                color_stack.pop()
        elif low.startswith("<c."):
            m = re.match(r"<c\.([^>.\s]+)", low)
            parsed = _parse_color(m.group(1)) if m else None
            color_stack.append(parsed or color_stack[-1])
        elif low == "</c>":
            if len(color_stack) > 1:
                color_stack.pop()
        elif tok.startswith("<"):
            continue
        else:
            clean = html.unescape(tok)
            if clean:
                spans.append((clean, color_stack[-1], bold > 0, italic > 0))
    return spans

def parse_json3_cues(raw_json):
    data = json.loads(raw_json)
    events = data.get("events") or []
    raw_cues = []
    for ev in events:
        segs = ev.get("segs")
        if not segs:
            continue
        txt = "".join(s.get("utf8", "") for s in segs).replace("\r", "").strip()
        if not txt:
            continue
        start_ms = int(ev.get("tStartMs", 0))
        dur_ms = int(ev.get("dDurationMs", 2500))
        if dur_ms <= 0:
            dur_ms = 2500
        lines = [ln.strip() for ln in txt.split("\n") if ln.strip()]
        if not lines:
            continue
        raw_cues.append((start_ms, start_ms + dur_ms, lines))

    cues = []
    for start_ms, end_ms, lines in raw_cues:
        if cues:
            prev_s, prev_e, prev_l = cues[-1]
            if start_ms < prev_e:
                cues[-1] = (prev_s, start_ms, prev_l)
        cues.append((start_ms, end_ms, lines[-2:]))

    final_cues = []
    for s_ms, e_ms, lines in cues:
        if e_ms - s_ms < 80:
            continue
        final_cues.append((s_ms, e_ms, [_parse_inline_tags(ln) for ln in lines]))
    return final_cues

def _vtt_ts_to_ms(ts):
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    if len(parts) == 3:
        h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
    else:
        h, m, s = 0, int(parts[0]), float(parts[1])
    return int(round((h * 3600 + m * 60 + s) * 1000))

def parse_vtt_cues(raw_text):
    raw_text = re.sub(r"<\d{2}:\d{2}:\d{2}\.\d{3}>", "", raw_text)
    blocks = re.split(r"\r?\n\r?\n+", raw_text)
    raw_cues = []
    for blk in blocks:
        lines = [l.strip() for l in blk.splitlines() if l.strip()]
        ts_idx = next((i for i, l in enumerate(lines) if "-->" in l), -1)
        if ts_idx < 0:
            continue
        m = re.match(r"([\d:,.]+)\s*-->\s*([\d:,.]+)", lines[ts_idx])
        if not m:
            continue
        s_ms, e_ms = _vtt_ts_to_ms(m.group(1)), _vtt_ts_to_ms(m.group(2))
        body = [l for l in lines[ts_idx + 1:] if l]
        if not body or e_ms <= s_ms:
            continue
        raw_cues.append((s_ms, e_ms, body[-2:]))

    final_cues = []
    for s_ms, e_ms, lines in raw_cues:
        if final_cues and s_ms < final_cues[-1][1]:
            ps, _, pl = final_cues[-1]
            final_cues[-1] = (ps, s_ms, pl)
        final_cues.append((s_ms, e_ms, lines))
    return [(s, e, [_parse_inline_tags(l) for l in ls]) for s, e, ls in final_cues if e - s >= 80]

def parse_subtitle_cues(raw_text, ext):
    if ext == "json3":
        return parse_json3_cues(raw_text)
    return parse_vtt_cues(raw_text)
