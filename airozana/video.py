"""Cinematic vertical 9:16 Shorts/Reels renderer with motion, subtitles, and royalty-free music."""
import json
import logging
import math
import os
import random
import struct
import subprocess
import textwrap
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("airozana.video")

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
WIDTH, HEIGHT = 1080, 1920
FPS = 30

THEMES = {
    "facts": {
        "label": "INTERESTING FACTS",
        "bg_top": (4, 14, 52),
        "bg_bottom": (8, 38, 72),
        "glow": (34, 211, 238),     # cyan-teal
        "accent": "#22d3ee",
        "accent_ass": "&H00EED322", # BGR hex for ASS subtitles
        "brand": "#a78bfa",
        "chords": [(174.61, 220.00, 261.63), (196.00, 246.94, 293.66)],  # Fmaj -> G
    },
    "podcast": {
        "label": "PODCAST HIGHLIGHTS",
        "bg_top": (20, 12, 46),
        "bg_bottom": (54, 24, 48),
        "glow": (245, 158, 11),     # warm amber
        "accent": "#f59e0b",
        "accent_ass": "&H000B9EF5", # BGR hex for ASS subtitles
        "brand": "#c4b5fd",
        "chords": [(146.83, 174.61, 220.00), (164.81, 196.00, 246.94)],  # Dm -> Em
    },
}


def _lerp(a, b, t):
    return int(a + (b - a) * t)


def make_gradient_bg(theme, seed=0):
    """Create a rich vertical atmospheric gradient with radial glow and subtle geometric texture."""
    top, bot, glow = theme["bg_top"], theme["bg_bottom"], theme["glow"]
    # Render gradient on a small strip and upscale smoothly (super fast, crisp banding-free).
    strip = Image.new("RGB", (1, 128))
    for y in range(128):
        t = y / 127.0
        strip.putpixel((0, y), (_lerp(top[0], bot[0], t), _lerp(top[1], bot[1], t), _lerp(top[2], bot[2], t)))
    img = strip.resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR).convert("RGBA")

    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    # Soft atmospheric radial glow behind headline area
    cx = 540 + (seed % 3 - 1) * 140
    cy = 720 + (seed % 2) * 180
    for r in range(520, 40, -40):
        alpha = max(3, int(28 * (1 - r / 520)))
        od.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(glow[0], glow[1], glow[2], alpha))

    # Subtle bokeh / star particles for visual depth
    rng = random.Random(1000 + seed)
    for _ in range(28):
        px = rng.randint(40, WIDTH - 40)
        py = rng.randint(80, HEIGHT - 160)
        pr = rng.randint(3, 14)
        pa = rng.randint(18, 55)
        od.ellipse((px - pr, py - pr, px + pr, py + pr), fill=(glow[0], glow[1], glow[2], pa))

    # Subtle thin diagonal accent rings
    od.ellipse((WIDTH - 320, -180, WIDTH + 220, 360), outline=(glow[0], glow[1], glow[2], 32), width=3)
    od.ellipse((-240, HEIGHT - 420, 320, HEIGHT + 140), outline=(glow[0], glow[1], glow[2], 24), width=3)

    return Image.alpha_composite(img, overlay).convert("RGB")


def fit_text(draw, text, font_path, start_size=68, min_size=38, max_width=860, max_height=680):
    """Wrap text and shrink font size if needed so it fits cleanly inside the visual card."""
    for size in range(start_size, min_size - 1, -4):
        wrap_width = max(12, int(20 * (68 / size)))
        wrapped = textwrap.fill(text, wrap_width)
        font = ImageFont.truetype(font_path, size)
        spacing = int(size * 0.34)
        bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, align="center", spacing=spacing)
        if (bbox[2] - bbox[0]) <= max_width and (bbox[3] - bbox[1]) <= max_height:
            return wrapped, font, spacing
    font = ImageFont.truetype(font_path, min_size)
    return textwrap.fill(text, 30), font, int(min_size * 0.34)


def try_fetch_pexels_image(query, dest_path):
    """Optional free-tier B-roll photo fetch ONLY if user configured PEXELS_API_KEY."""
    api_key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not api_key or not query:
        return None
    try:
        q = urllib.parse.quote(query[:80])
        url = f"https://api.pexels.com/v1/search?query={q}&orientation=portrait&per_page=1"
        req = urllib.request.Request(url, headers={"Authorization": api_key, "User-Agent": "AIRozanaBot/1.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read())
        photos = data.get("photos") or []
        if not photos:
            return None
        img_url = (photos[0].get("src") or {}).get("large2x") or (photos[0].get("src") or {}).get("large")
        if not img_url:
            return None
        req_img = urllib.request.Request(img_url, headers={"User-Agent": "AIRozanaBot/1.0"})
        with urllib.request.urlopen(req_img, timeout=15) as r:
            dest_path.write_bytes(r.read())
        return dest_path
    except Exception as e:
        log.warning("Optional Pexels B-roll fetch failed (falling back to generated visuals): %s", e)
        return None


def draw_scene_frame(scene_text, scene_idx, total_scenes, category, source_label="", broll_path=None):
    """Render a polished 1080x1920 vertical card with branding, progress bar, waveform graphic, and card depth."""
    theme = THEMES.get(category, THEMES["facts"])
    if broll_path and Path(broll_path).is_file():
        bg = Image.open(broll_path).convert("RGB")
        # Cover-crop to 1080x1920 and darken slightly for crisp legibility.
        bw, bh = bg.size
        scale = max(WIDTH / bw, HEIGHT / bh)
        bg = bg.resize((int(bw * scale) + 1, int(bh * scale) + 1), Image.Resampling.LANCZOS)
        left = (bg.width - WIDTH) // 2
        top = (bg.height - HEIGHT) // 2
        bg = bg.crop((left, top, left + WIDTH, top + HEIGHT)).convert("RGBA")
        dim = Image.new("RGBA", (WIDTH, HEIGHT), (4, 10, 30, 165))
        im = Image.alpha_composite(bg, dim).convert("RGBA")
    else:
        im = make_gradient_bg(theme, seed=scene_idx).convert("RGBA")

    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)

    # Top progress bar showing story progression
    bar_x0, bar_x1, bar_y = 70, WIDTH - 70, 96
    bar_w = bar_x1 - bar_x0
    gap = 12
    seg_w = (bar_w - gap * (total_scenes - 1)) / max(1, total_scenes)
    glow = theme["glow"]
    for i in range(total_scenes):
        sx0 = bar_x0 + i * (seg_w + gap)
        sx1 = sx0 + seg_w
        fill = (glow[0], glow[1], glow[2], 235) if i <= scene_idx else (255, 255, 255, 65)
        d.rounded_rectangle((sx0, bar_y, sx1, bar_y + 10), radius=5, fill=fill)

    # Brand header + category pill
    brand_font = ImageFont.truetype(FONT, 54)
    pill_font = ImageFont.truetype(FONT, 30)
    d.text((540, 185), "AIRozana", font=brand_font, fill=theme["brand"], anchor="mm")

    pill_text = theme["label"]
    pb = d.textbbox((0, 0), pill_text, font=pill_font)
    pw = (pb[2] - pb[0]) + 64
    px0, py0, px1, py1 = 540 - pw // 2, 238, 540 + pw // 2, 294
    d.rounded_rectangle((px0, py0, px1, py1), radius=28, fill=(glow[0], glow[1], glow[2], 42), outline=(glow[0], glow[1], glow[2], 200), width=2)
    d.text((540, 266), pill_text, font=pill_font, fill=theme["accent"], anchor="mm")

    # Frosted dark card behind key visual headline
    card_rect = (68, 450, WIDTH - 68, 1260)
    d.rounded_rectangle(card_rect, radius=42, fill=(7, 15, 42, 178), outline=(glow[0], glow[1], glow[2], 115), width=3)

    # Scene indicator badge inside card
    tag_text = "HOOK" if scene_idx == 0 else f"POINT {scene_idx + 1}/{total_scenes}"
    tag_font = ImageFont.truetype(FONT, 26)
    d.text((540, 520), tag_text, font=tag_font, fill=theme["accent"], anchor="mm")

    # Main visual statement (clean, punchy, auto-fitted)
    wrapped, body_font, spacing = fit_text(d, scene_text, FONT)
    d.multiline_text(
        (540, 860),
        wrapped,
        font=body_font,
        fill=(255, 255, 255, 255),
        anchor="mm",
        align="center",
        spacing=spacing,
    )

    # Decorative waveform bars (gives dynamic podcast/shorts energy below subtitle lane)
    rng = random.Random(42 + scene_idx * 17)
    num_bars = 24
    bar_gap = 26
    start_x = 540 - ((num_bars - 1) * bar_gap) // 2
    base_y = 1690
    for b_i in range(num_bars):
        amp = rng.randint(18, 72) if (b_i % 2 == 0 or abs(b_i - num_bars / 2) < 6) else rng.randint(14, 42)
        bx = start_x + b_i * bar_gap
        d.rounded_rectangle((bx - 6, base_y - amp, bx + 6, base_y + amp), radius=6, fill=(glow[0], glow[1], glow[2], 165))

    # Source attribution footer
    if source_label:
        src_font = ImageFont.truetype(FONT, 26)
        short_src = source_label[:48]
        d.text((540, 1815), f"Source: {short_src}", font=src_font, fill=(210, 220, 240, 210), anchor="mm")

    return Image.alpha_composite(im, overlay).convert("RGB")


def _fmt_ass_time(seconds):
    cs = max(0, int(round(seconds * 100)))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def build_ass_subtitles(scenes, durations, category, ass_path):
    """Build dynamic synchronized ASS subtitles (4-5 words per cue) timed to audio."""
    theme = THEMES.get(category, THEMES["facts"])
    header = "\n".join([
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {WIDTH}",
        f"PlayResY: {HEIGHT}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,DejaVu Sans,54,&H00FFFFFF,{theme['accent_ass']},&H00000000,&H99000000,-1,0,0,0,100,100,0,0,3,4,0,2,70,70,330,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ])
    lines = [header]
    cursor = 0.0
    for scene, dur in zip(scenes, durations):
        words = scene.split()
        if not words:
            cursor += dur
            continue
        chunk_size = 5
        chunks = [words[i:i + chunk_size] for i in range(0, len(words), chunk_size)]
        total_chars = sum(len(" ".join(c)) for c in chunks) or 1
        t = cursor
        for idx, chunk in enumerate(chunks):
            piece = " ".join(chunk)
            c_dur = dur * (len(piece) / total_chars)
            t_end = (cursor + dur) if idx == len(chunks) - 1 else min(cursor + dur, t + c_dur)
            safe = piece.replace("{", "").replace("}", "").replace("\n", " ")
            lines.append(f"Dialogue: 0,{_fmt_ass_time(t)},{_fmt_ass_time(t_end)},Default,,0,0,0,,{{\\fad(90,70)}}{safe}")
            t = t_end
        cursor += dur
    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ass_path


def synthesize_ambient_music(duration_sec, category, wav_path, sample_rate=24000):
    """Synthesize a calm, 100% royalty-free ambient pad bed (zero external assets)."""
    theme = THEMES.get(category, THEMES["facts"])
    chords = theme["chords"]
    total_frames = max(sample_rate, int(duration_sec * sample_rate))
    fade_frames = min(int(1.2 * sample_rate), total_frames // 4)
    chord_len = max(1, total_frames // max(1, len(chords) * 2))
    buf = bytearray()
    for n in range(total_frames):
        chord = chords[(n // chord_len) % len(chords)]
        t = n / sample_rate
        # Soft pulsing pad + fade-in/fade-out envelope
        lfo = 0.72 + 0.28 * math.sin(2.0 * math.pi * 0.22 * t)
        val = sum(math.sin(2.0 * math.pi * f * t) for f in chord) / len(chord)
        env = 1.0
        if n < fade_frames:
            env = n / float(fade_frames)
        elif n > total_frames - fade_frames:
            env = (total_frames - n) / float(fade_frames)
        sample = int(max(-1.0, min(1.0, val * lfo * env * 0.18)) * 32767)
        buf += struct.pack("<h", sample)
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(bytes(buf))
    return wav_path


def produce_video(scenes, out_dir, category="facts", source_label="", audio_path=None, seconds=30.0, visual_query=""):
    """Render a 1080x1920 vertical video with motion, crossfades, subtitles, and background music."""
    if not Path(FONT).is_file():
        raise RuntimeError(f"Required font not found: {FONT} (install fonts-dejavu-core)")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if not scenes or sum(len(s) for s in scenes) <= 0:
        raise ValueError("Scenes contain no renderable text")

    total_chars = sum(len(s) for s in scenes)
    durations = [max(2.0, seconds * (len(s) / total_chars)) for s in scenes]
    # Scale durations proportionally so total matches audio length exactly.
    scale = seconds / sum(durations)
    durations = [d * scale for d in durations]

    # Optional free-tier Pexels B-roll if user provides PEXELS_API_KEY
    broll = try_fetch_pexels_image(visual_query, out_dir / "broll.jpg")

    frame_paths = []
    for i, s in enumerate(scenes):
        frame = draw_scene_frame(s, i, len(scenes), category, source_label=source_label, broll_path=broll)
        fp = out_dir / f"s{i}.png"
        frame.save(fp, quality=95)
        frame_paths.append(fp)

    ass_path = build_ass_subtitles(scenes, durations, category, out_dir / "captions.ass")
    music_path = synthesize_ambient_music(seconds, category, out_dir / "bg_music.wav")
    out_video = out_dir / "video.mp4"

    # Build ffmpeg pipeline with smooth Ken Burns zoompan, xfade crossfades, burned-in ASS subtitles, and mixed music.
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for fp, dur in zip(frame_paths, durations):
        cmd += ["-loop", "1", "-t", f"{dur + 0.35:.3f}", "-i", str(fp)]

    music_idx = len(frame_paths)
    cmd += ["-i", str(music_path)]
    voice_idx = None
    if audio_path and Path(audio_path).is_file():
        voice_idx = music_idx + 1
        cmd += ["-i", str(audio_path)]

    filter_parts = []
    fade_d = 0.35
    for i, dur in enumerate(durations):
        frames = max(2, int(round((dur + fade_d) * FPS)))
        zoom_step = 0.0007 if i % 2 == 0 else 0.0005
        filter_parts.append(
            f"[{i}:v]scale=1160:2062,zoompan=z='min(zoom+{zoom_step},1.07)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS},format=yuv420p,setsar=1[v{i}]"
        )

    if len(frame_paths) == 1:
        last_v = "v0"
    else:
        last_v = "v0"
        offset = durations[0]
        for i in range(1, len(frame_paths)):
            out_v = f"xf{i}"
            actual_offset = max(0.2, offset - fade_d)
            filter_parts.append(f"[{last_v}][v{i}]xfade=transition=fade:duration={fade_d:.2f}:offset={actual_offset:.3f}[{out_v}]")
            last_v = out_v
            offset = actual_offset + durations[i]

    # Escape ASS path cleanly for ffmpeg subtitles filter (works inside any cwd).
    ass_escaped = str(ass_path.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    filter_parts.append(f"[{last_v}]subtitles='{ass_escaped}'[vout]")

    # Audio mixing: voice prominent (100%) + gentle royalty-free ambient pad (~16% of soft synth => very subtle).
    if voice_idx is not None:
        filter_parts.append(
            f"[{music_idx}:a]volume=0.45[bg];[{voice_idx}:a]volume=1.0[vo];[vo][bg]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
    else:
        filter_parts.append(f"[{music_idx}:a]volume=0.65[aout]")

    cmd += [
        "-filter_complex", ";".join(filter_parts),
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        "-t", f"{seconds:.2f}",
        str(out_video),
    ]
    subprocess.run(cmd, check=True)
    log.info("Produced cinematic video %s (%.1fs, %d bytes, category=%s)", out_video, seconds, out_video.stat().st_size, category)
    return out_video
