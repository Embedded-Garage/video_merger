"""FFmpeg/ffprobe helpers: probing, compatibility check and command building."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from fractions import Fraction

FFMPEG = os.environ.get("FFMPEG_BIN", shutil.which("ffmpeg") or "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", shutil.which("ffprobe") or "ffprobe")
VAAPI_DEVICE = os.environ.get("VAAPI_DEVICE", "/dev/dri/renderD128")

# --------------------------------------------------------------------------------------
# Codec / encoder tables
# --------------------------------------------------------------------------------------

CODECS = {
    # codec id: {hw: encoder}
    "h264": {"cpu": "libx264", "vaapi": "h264_vaapi", "nvenc": "h264_nvenc"},
    "hevc": {"cpu": "libx265", "vaapi": "hevc_vaapi", "nvenc": "hevc_nvenc"},
    "av1": {"cpu": "libsvtav1", "vaapi": "av1_vaapi", "nvenc": "av1_nvenc"},
    "vp9": {"cpu": "libvpx-vp9", "vaapi": "vp9_vaapi"},
}
CODEC_LABELS = {"h264": "H.264 / AVC", "hevc": "H.265 / HEVC", "av1": "AV1", "vp9": "VP9"}
DEFAULT_CRF = {"h264": 20, "hevc": 23, "av1": 32, "vp9": 32}

CONTAINERS = {
    "mp4": {"video": {"h264", "hevc", "av1", "vp9"}, "audio": {"aac", "opus"}},
    "mkv": {"video": {"h264", "hevc", "av1", "vp9"}, "audio": {"aac", "opus"}},
    "webm": {"video": {"av1", "vp9"}, "audio": {"opus"}},
    "mov": {"video": {"h264", "hevc"}, "audio": {"aac"}},
}
AUDIO_ENCODERS = {"aac": "aac", "opus": "libopus"}

# short side of the frame for each preset
RESOLUTION_PRESETS = {"2160p": 2160, "1440p": 1440, "1080p": 1080, "720p": 720, "480p": 480}

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mts", ".m2ts", ".3gp", ".mpg", ".mpeg", ".wmv"}


async def _run(*args: str, timeout: float | None = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "timeout"
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def available_encoders() -> dict:
    """Detects which encoders this ffmpeg build has and which HW backends look usable."""
    _, out, _ = await _run(FFMPEG, "-hide_banner", "-encoders", timeout=20)
    names = set(re.findall(r"^\s*[VAS][\.A-Z]{5}\s+(\S+)", out, re.M))
    hw = {"cpu": True, "vaapi": os.path.exists(VAAPI_DEVICE), "nvenc": False}
    if any(n.endswith("_nvenc") for n in names):
        hw["nvenc"] = os.path.exists("/dev/nvidia0") or bool(os.environ.get("NVIDIA_VISIBLE_DEVICES"))
    result = {}
    for codec, encs in CODECS.items():
        result[codec] = {h: (enc in names and hw.get(h, False)) for h, enc in encs.items()}
    audio = {a: (enc in names) for a, enc in AUDIO_ENCODERS.items()}
    return {"video": result, "audio": audio, "hw": hw}


# --------------------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------------------


def _fps(value: str | None) -> float:
    try:
        f = Fraction(value or "0")
        return float(f) if f else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def _rotation(stream: dict) -> int:
    rot = 0
    for sd in stream.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    if not rot and "rotate" in (stream.get("tags") or {}):
        rot = int(stream["tags"]["rotate"])
    return abs(rot) % 360


def parse_probe(data: dict) -> dict:
    fmt = data.get("format", {}) or {}
    streams = data.get("streams", []) or []
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    tags = {k.lower(): val for k, val in (fmt.get("tags") or {}).items()}
    if v:
        tags.update({k.lower(): val for k, val in (v.get("tags") or {}).items() if k.lower() not in tags})
    created = (
        tags.get("com.apple.quicktime.creationdate")
        or tags.get("creation_time")
        or tags.get("date")
        or None
    )
    duration = float(fmt.get("duration") or (v or {}).get("duration") or 0) or 0.0
    info = {
        "duration": round(duration, 3),
        "created": created,
        "format": fmt.get("format_name"),
        "video": None,
        "audio": None,
    }
    if v:
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        rot = _rotation(v)
        dw, dh = (h, w) if rot in (90, 270) else (w, h)
        info["video"] = {
            "codec": v.get("codec_name"),
            "profile": v.get("profile"),
            "width": w,
            "height": h,
            "display_width": dw,
            "display_height": dh,
            "rotation": rot,
            "fps": round(_fps(v.get("avg_frame_rate")) or _fps(v.get("r_frame_rate")), 3),
            "fps_raw": v.get("avg_frame_rate") or v.get("r_frame_rate"),
            "pix_fmt": v.get("pix_fmt"),
        }
    if a:
        info["audio"] = {
            "codec": a.get("codec_name"),
            "sample_rate": int(a.get("sample_rate") or 0),
            "channels": int(a.get("channels") or 0),
        }
    return info


async def probe(source: str, headers: dict | None = None, timeout: float = 60) -> dict:
    """Probe a local file or an HTTP(S) URL (with optional request headers)."""
    args = [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams"]
    if headers and source.startswith("http"):
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    args.append(source)
    code, out, err = await _run(*args, timeout=timeout)
    if code != 0:
        raise RuntimeError(err.strip().splitlines()[-1] if err.strip() else "ffprobe failed")
    return parse_probe(json.loads(out))


# --------------------------------------------------------------------------------------
# Compatibility (stream copy possible?)
# --------------------------------------------------------------------------------------


def copy_compatibility(infos: list[dict], container: str) -> tuple[bool, str]:
    """Return (ok, reason). Stream copy needs identical stream parameters in every clip."""
    if not infos:
        return False, "Brak klipów"
    if any(not i or not i.get("video") for i in infos):
        return False, "Nie wszystkie pliki mają rozpoznany strumień wideo"
    ref = infos[0]
    rv, ra = ref["video"], ref["audio"]
    for i in infos[1:]:
        v, a = i["video"], i["audio"]
        for key, label in (("codec", "kodek"), ("width", "szerokość"), ("height", "wysokość"),
                           ("pix_fmt", "format pikseli"), ("rotation", "obrót")):
            if v.get(key) != rv.get(key):
                return False, f"Różny parametr: {label} ({rv.get(key)} vs {v.get(key)})"
        if abs((v.get("fps") or 0) - (rv.get("fps") or 0)) > 0.05:
            return False, f"Różny FPS ({rv.get('fps')} vs {v.get('fps')})"
        if bool(a) != bool(ra):
            return False, "Część klipów nie ma dźwięku"
        if a and ra:
            for key in ("codec", "sample_rate", "channels"):
                if a.get(key) != ra.get(key):
                    return False, f"Różny dźwięk: {key} ({ra.get(key)} vs {a.get(key)})"
    vcodec = rv.get("codec")
    if container in ("mp4", "mov") and vcodec not in {"h264", "hevc", "av1", "vp9", "mpeg4"}:
        return False, f"Kodek {vcodec} nie pasuje do kontenera {container}"
    if container == "webm" and vcodec not in CONTAINERS["webm"]["video"]:
        return False, f"Kodek {vcodec} nie pasuje do kontenera webm"
    if ra and container == "webm" and ra.get("codec") not in ("opus", "vorbis"):
        return False, "Dźwięk nie pasuje do kontenera webm"
    if ra and container in ("mp4", "mov") and ra.get("codec") not in ("aac", "mp3", "opus", "ac3", "alac"):
        return False, f"Dźwięk {ra.get('codec')} nie pasuje do kontenera {container}"
    return True, "Wszystkie klipy mają identyczne parametry"


# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------


@dataclass
class RenderSettings:
    mode: str = "auto"  # auto | copy | reencode
    codec: str = "h264"
    hw: str = "cpu"  # cpu | vaapi | nvenc
    resolution: str = "source"  # source | largest | 2160p..480p | custom
    custom_width: int = 1920
    custom_height: int = 1080
    orientation: str = "auto"  # auto | landscape | portrait
    fit: str = "pad"  # pad | blur | crop | stretch
    fps: str = "source"  # source | 24 | 25 | 30 | 50 | 60
    rate_control: str = "crf"  # crf | bitrate
    crf: int | None = None
    bitrate_kbps: int = 8000
    preset: str = "medium"  # fast | medium | slow
    container: str = "mp4"
    audio: str = "aac"  # aac | opus | none
    audio_bitrate_kbps: int = 192
    fade: float = 0.0  # seconds of fade-in/out at start/end of the whole movie
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "RenderSettings":
        s = cls()
        for k, v in (d or {}).items():
            if k == "crf":
                try:
                    s.crf = int(v) if v not in (None, "") else None
                except (TypeError, ValueError):
                    pass
                continue
            if hasattr(s, k) and v is not None and v != "":
                cur = getattr(s, k)
                try:
                    if isinstance(cur, bool):
                        v = bool(v)
                    elif isinstance(cur, int) and not isinstance(cur, bool):
                        v = int(v)
                    elif isinstance(cur, float):
                        v = float(v)
                except (TypeError, ValueError):
                    continue
                setattr(s, k, v)
        return s

    def validate(self) -> None:
        if self.mode not in ("auto", "copy", "reencode"):
            raise ValueError("Nieznany tryb")
        if self.codec not in CODECS:
            raise ValueError("Nieznany kodek")
        if self.hw not in CODECS[self.codec]:
            raise ValueError(f"Akceleracja {self.hw} nie obsługuje {self.codec}")
        if self.container not in CONTAINERS:
            raise ValueError("Nieznany kontener")
        if self.codec not in CONTAINERS[self.container]["video"]:
            raise ValueError(f"Kontener {self.container} nie obsługuje kodeka {self.codec}")
        if self.audio != "none" and self.audio not in CONTAINERS[self.container]["audio"]:
            raise ValueError(f"Kontener {self.container} nie obsługuje dźwięku {self.audio}")
        if self.resolution not in ("source", "largest", "custom", *RESOLUTION_PRESETS):
            raise ValueError("Nieznana rozdzielczość")
        if self.fit not in ("pad", "blur", "crop", "stretch"):
            raise ValueError("Nieznane dopasowanie")
        if self.fps != "source":
            f = float(self.fps)
            if not 1 <= f <= 240:
                raise ValueError("FPS poza zakresem")
        if self.resolution == "custom" and not (16 <= self.custom_width <= 8192 and 16 <= self.custom_height <= 8192):
            raise ValueError("Rozdzielczość poza zakresem")
        if not 0 <= self.fade <= 10:
            raise ValueError("Fade poza zakresem 0–10 s")


def _even(x: float) -> int:
    x = int(round(x))
    return max(2, x - (x % 2))


def target_geometry(s: RenderSettings, infos: list[dict]) -> tuple[int, int]:
    vids = [i["video"] for i in infos if i.get("video")]
    first = vids[0] if vids else {"display_width": 1920, "display_height": 1080}
    fw, fh = first["display_width"] or 1920, first["display_height"] or 1080

    if s.orientation == "landscape":
        portrait = False
    elif s.orientation == "portrait":
        portrait = True
    else:
        portrait = fh > fw

    if s.resolution == "custom":
        return _even(s.custom_width), _even(s.custom_height)
    if s.resolution == "source":
        w, h = fw, fh
        if (h > w) != portrait:
            w, h = h, w
        return _even(w), _even(h)
    if s.resolution == "largest":
        short = max(min(v["display_width"], v["display_height"]) for v in vids) if vids else 1080
    else:
        short = RESOLUTION_PRESETS[s.resolution]
    long_ = short * 16 / 9
    return (_even(short), _even(long_)) if portrait else (_even(long_), _even(short))


def target_fps(s: RenderSettings, infos: list[dict]) -> str:
    if s.fps != "source":
        return str(s.fps)
    for i in infos:
        v = i.get("video")
        if v and v.get("fps_raw") and _fps(v["fps_raw"]) > 0:
            f = _fps(v["fps_raw"])
            # cap silly VFR values coming from phones (e.g. 120 for slow-mo is fine, 1000 is not)
            if f > 240:
                return "60"
            return v["fps_raw"]
    return "30"


# --------------------------------------------------------------------------------------
# Command builders
# --------------------------------------------------------------------------------------

PROGRESS_ARGS = ["-progress", "pipe:1", "-nostats", "-loglevel", "error"]


def _concat_escape(path: str) -> str:
    return path.replace("'", "'\\''")


def build_copy_cmd(paths: list[str], list_file: str, out: str, container: str) -> list[str]:
    with open(list_file, "w", encoding="utf-8") as f:
        for p in paths:
            f.write(f"file '{_concat_escape(os.path.abspath(p))}'\n")
    cmd = [FFMPEG, "-y", *PROGRESS_ARGS, "-f", "concat", "-safe", "0", "-i", list_file,
           "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
    if container in ("mp4", "mov"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(out)
    return cmd


def _video_encoder_args(s: RenderSettings) -> list[str]:
    enc = CODECS[s.codec][s.hw]
    crf = s.crf if s.crf is not None else DEFAULT_CRF[s.codec]
    args = ["-c:v", enc]
    bitrate = s.rate_control == "bitrate"
    br = f"{s.bitrate_kbps}k"
    rc_bitrate = ["-b:v", br, "-maxrate", f"{int(s.bitrate_kbps * 1.5)}k", "-bufsize", f"{s.bitrate_kbps * 2}k"]

    if s.hw == "cpu":
        if enc in ("libx264", "libx265"):
            args += ["-preset", {"fast": "veryfast", "medium": "medium", "slow": "slow"}[s.preset]]
            args += rc_bitrate if bitrate else ["-crf", str(crf)]
            if enc == "libx264":
                args += ["-pix_fmt", "yuv420p", "-profile:v", "high"]
            else:
                args += ["-pix_fmt", "yuv420p", "-x265-params", "log-level=error"]
        elif enc == "libsvtav1":
            args += ["-preset", {"fast": "10", "medium": "8", "slow": "5"}[s.preset], "-pix_fmt", "yuv420p"]
            args += ["-b:v", br] if bitrate else ["-crf", str(crf)]
        elif enc == "libvpx-vp9":
            args += ["-deadline", "good", "-cpu-used", {"fast": "5", "medium": "2", "slow": "1"}[s.preset],
                     "-row-mt", "1", "-pix_fmt", "yuv420p"]
            args += rc_bitrate if bitrate else ["-crf", str(crf), "-b:v", "0"]
    elif s.hw == "vaapi":
        args += rc_bitrate if bitrate else ["-rc_mode", "CQP", "-qp", str(crf)]
    elif s.hw == "nvenc":
        args += ["-preset", {"fast": "p2", "medium": "p4", "slow": "p6"}[s.preset], "-rc", "vbr"]
        args += rc_bitrate if bitrate else ["-cq", str(crf), "-b:v", "0"]
        args += ["-pix_fmt", "yuv420p"]
    if s.codec == "hevc" and s.container in ("mp4", "mov"):
        args += ["-tag:v", "hvc1"]  # Apple/QuickTime compatibility
    return args


def build_reencode_cmd(paths: list[str], infos: list[dict], s: RenderSettings, out: str) -> tuple[list[str], dict]:
    W, H = target_geometry(s, infos)
    fps = target_fps(s, infos)
    with_audio = s.audio != "none"
    n = len(paths)

    cmd = [FFMPEG, "-y", *PROGRESS_ARGS]
    if s.hw == "vaapi":
        cmd += ["-vaapi_device", VAAPI_DEVICE]
    for p in paths:
        cmd += ["-i", p]

    parts: list[str] = []
    for i, info in enumerate(infos):
        post = f"setsar=1,fps={fps},format=yuv420p"
        if s.fit == "pad":
            parts.append(
                f"[{i}:v:0]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,{post}[v{i}]"
            )
        elif s.fit == "crop":
            parts.append(
                f"[{i}:v:0]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},{post}[v{i}]"
            )
        elif s.fit == "stretch":
            parts.append(f"[{i}:v:0]scale={W}:{H},{post}[v{i}]")
        else:  # blur background
            bw, bh = _even(W / 8), _even(H / 8)
            parts.append(
                f"[{i}:v:0]split=2[bg{i}][fg{i}];"
                f"[bg{i}]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
                f"boxblur=4:2,scale={W}:{H},setsar=1[bgs{i}];"
                f"[fg{i}]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1[fgs{i}];"
                f"[bgs{i}][fgs{i}]overlay=(W-w)/2:(H-h)/2,{post}[v{i}]"
            )
        if with_audio:
            if info.get("audio"):
                parts.append(
                    f"[{i}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
                )
            else:
                dur = max(0.04, float(info.get("duration") or 0.04))
                parts.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={dur:.3f},"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
                )

    concat_in = "".join(f"[v{i}]" + (f"[a{i}]" if with_audio else "") for i in range(n))
    vout, aout = "vcat", "acat"
    parts.append(f"{concat_in}concat=n={n}:v=1:a={1 if with_audio else 0}[{vout}]" + (f"[{aout}]" if with_audio else ""))

    total = sum(float(i.get("duration") or 0) for i in infos)
    if s.fade and total > 2 * s.fade:
        st = total - s.fade
        parts.append(f"[{vout}]fade=t=in:st=0:d={s.fade},fade=t=out:st={st:.3f}:d={s.fade}[vfade]")
        vout = "vfade"
        if with_audio:
            parts.append(f"[{aout}]afade=t=in:st=0:d={s.fade},afade=t=out:st={st:.3f}:d={s.fade}[afade]")
            aout = "afade"
    if s.hw == "vaapi":
        parts.append(f"[{vout}]format=nv12,hwupload[vhw]")
        vout = "vhw"

    cmd += ["-filter_complex", ";".join(parts), "-map", f"[{vout}]"]
    if with_audio:
        cmd += ["-map", f"[{aout}]"]
    cmd += _video_encoder_args(s)
    if with_audio:
        cmd += ["-c:a", AUDIO_ENCODERS[s.audio], "-b:a", f"{s.audio_bitrate_kbps}k", "-ac", "2"]
    else:
        cmd += ["-an"]
    if s.container in ("mp4", "mov"):
        cmd += ["-movflags", "+faststart"]
    threads = os.environ.get("FFMPEG_THREADS")
    if threads:
        cmd += ["-threads", threads]
    cmd.append(out)
    return cmd, {"width": W, "height": H, "fps": fps, "encoder": CODECS[s.codec][s.hw]}


async def run_ffmpeg(cmd: list[str], total_duration: float, on_progress, proc_holder: dict | None = None) -> None:
    """Runs ffmpeg, calls on_progress(fraction 0..1) while parsing `-progress pipe:1`."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    if proc_holder is not None:
        proc_holder["proc"] = proc
    stderr_chunks: list[bytes] = []

    async def read_err():
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)
            if len(stderr_chunks) > 200:
                del stderr_chunks[:100]

    err_task = asyncio.create_task(read_err())
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        key, _, val = line.decode(errors="replace").strip().partition("=")
        if key in ("out_time_us", "out_time_ms") and val.isdigit() and total_duration > 0:
            await on_progress(min(1.0, int(val) / 1_000_000 / total_duration))
    await proc.wait()
    await err_task
    if proc.returncode != 0:
        msg = b"".join(stderr_chunks).decode(errors="replace").strip().splitlines()
        tail = " | ".join(msg[-3:]) if msg else f"kod wyjścia {proc.returncode}"
        raise RuntimeError(f"ffmpeg: {tail}")
