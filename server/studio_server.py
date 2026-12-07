#!/usr/bin/env python3
"""
Universal 3D x MiniMax H3 + Blender Cycles OptiX One-Stop Studio Server for Google Colab L4
  - 任意の 3D モデル (.glb/.obj) や Blender シーン (.blend)、参照画像・動画・音声で利用可能
  - /api/health: GPU・ComfyUI・Blender 稼働状況 + 認証要否
  - /api/generate: MiniMax H3 (Ref2VA / FL2VA / T2VA) ワークフロー動的構築＆投入
  - /api/render_blend: Blender Cycles OptiX 静止画・アニメーション描画ジョブ投入
  - /api/status/<job_id>: 進捗ポーリング & 完成ファイル URL 返却
  - /api/output/<filename> / /api/render_output/<job_id>/<filename>: 成果物ダウンロード
  - /api/shutdown_runtime: google.colab.runtime.unassign() による安全な L4 ランタイム終了
"""

from __future__ import annotations

import collections
import hmac
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import uvicorn

COMFY_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
COMFY_ROOT = Path(os.environ.get("COMFY_ROOT", "/content/ComfyUI"))
COMFY_INPUT = COMFY_ROOT / "input"
COMFY_OUTPUT = COMFY_ROOT / "output"
STUDIO_HTML = Path(__file__).resolve().parent.parent / "frontend" / "studio.html"
CAMERA_PRESETS_PATH = Path(__file__).resolve().parent.parent / "templates" / "camera_presets.json"
FORMA_PRESETS_PATH = Path(__file__).resolve().parent.parent / "templates" / "forma_presets.json"
BLENDER_SCRIPT = Path(__file__).resolve().parent / "blender_render_optix.py"
HY3D_SCRIPT = Path(__file__).resolve().parent / "hunyuan3d_runner.py"
FORMA_SCRIPT = Path(__file__).resolve().parent / "forma_runner.py"
BLENDER_V5_SCRIPT = Path(__file__).resolve().parent / "blender_integrate_v5.py"
STUDIO_API_TOKEN = os.environ.get("STUDIO_API_TOKEN", "").strip()
GPU_LOCK = threading.Lock()
JOBS_LOCK = threading.Lock()
ACTIVE_PROCS_LOCK = threading.Lock()
PROBE_CACHE_TTL_SEC = 30.0
MAX_JOBS = 40
JOB_TTL_SEC = 3 * 3600
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_MEDIA_BYTES = 350 * 1024 * 1024
MAX_SCRIPT_CHARS = 200_000
ALLOWED_ORIGINS = [
    o.strip() for o in os.environ.get("STUDIO_CORS_ORIGINS", "").split(",") if o.strip()
]


class _UploadTooLargeError(Exception):
    pass


def _resolve_render_root() -> Path:
    env_root = os.environ.get("RENDER_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    colab_dir = Path("/content")
    if colab_dir.exists() and os.access(colab_dir, os.W_OK):
        return colab_dir / "blender_renders"
    return Path(__file__).resolve().parent.parent / "renders"


RENDER_ROOT = _resolve_render_root()

app = FastAPI(title="Universal 3D x MiniMax H3 & Blender Cycles Studio")
if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    try:
        response = await call_next(request)
    except _UploadTooLargeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=413)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
    return response


JOBS: dict[str, dict] = {}
ACTIVE_PROCS: dict[str, subprocess.Popen] = {}
_PROBE_CACHE: dict[str, tuple[float, object]] = {}
_FILE_CACHE: dict[Path, tuple[tuple[int, int], object]] = {}


def _cached_probe(key: str, fn):
    now = time.monotonic()
    hit = _PROBE_CACHE.get(key)
    if hit is not None and (now - hit[0]) < PROBE_CACHE_TTL_SEC:
        return hit[1]
    val = fn()
    _PROBE_CACHE[key] = (now, val)
    return val


def _read_cached_text(path: Path) -> str:
    st = path.stat()
    sig = (st.st_mtime_ns, st.st_size)
    hit = _FILE_CACHE.get(path)
    if hit is not None and hit[0] == sig:
        return hit[1]  # type: ignore[return-value]
    text = path.read_text(encoding="utf-8")
    _FILE_CACHE[path] = (sig, text)
    return text


def _read_cached_json(path: Path):
    st = path.stat()
    sig = (st.st_mtime_ns, st.st_size)
    cache_key = Path(f"{path}#json")
    hit = _FILE_CACHE.get(cache_key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    data = json.loads(path.read_text(encoding="utf-8"))
    _FILE_CACHE[cache_key] = (sig, data)
    return data


def _clamp_int(val, default: int, lo: int, hi: int) -> int:
    try:
        n = int(default if val is None or val == "" else val)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def _clamp_float(val, default: float, lo: float, hi: float) -> float:
    try:
        n = float(default if val is None or val == "" else val)
    except (TypeError, ValueError):
        n = default
    if n != n or n in (float("inf"), float("-inf")):
        return default
    return max(lo, min(hi, n))


def _safe_child_path(base: Path, *parts: str) -> Path | None:
    try:
        base_resolved = base.resolve()
        clean_parts = [Path(p).name for p in parts if p]
        if len(clean_parts) != len(parts):
            return None
        cand = base_resolved.joinpath(*clean_parts).resolve()
        if not cand.is_relative_to(base_resolved):
            return None
        return cand
    except Exception:
        return None


async def _read_upload_bounded(upload, max_bytes: int, label: str) -> bytes:
    buf = bytearray()
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise _UploadTooLargeError(
                f"Uploaded '{label}' exceeds limit of {max_bytes // (1024 * 1024)} MB"
            )
    return bytes(buf)


def _evict_old_jobs_locked(now: float) -> None:
    expired_dirs: list[Path] = []
    # Remove timed-out finished jobs first
    for jid, info in list(JOBS.items()):
        if info.get("state") in ("done", "error", "cancelled"):
            if (now - float(info.get("created_at", now))) > JOB_TTL_SEC:
                JOBS.pop(jid, None)
                expired_dirs.append(RENDER_ROOT / jid)
    # Enforce MAX_JOBS cap by evicting oldest finished jobs
    if len(JOBS) > MAX_JOBS:
        finished = sorted(
            (
                (float(info.get("created_at", now)), jid)
                for jid, info in JOBS.items()
                if info.get("state") in ("done", "error", "cancelled")
            ),
            key=lambda x: x[0],
        )
        for _, jid in finished[: max(0, len(JOBS) - MAX_JOBS)]:
            JOBS.pop(jid, None)
            expired_dirs.append(RENDER_ROOT / jid)
    for d in expired_dirs:
        shutil.rmtree(d, ignore_errors=True)


def _register_job(job_id: str, initial: dict) -> None:
    now = time.time()
    payload = dict(initial)
    payload.setdefault("created_at", now)
    with JOBS_LOCK:
        JOBS[job_id] = payload
        _evict_old_jobs_locked(now)


def _update_job(job_id: str, **fields) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(fields)


def _get_job(job_id: str) -> dict | None:
    with JOBS_LOCK:
        item = JOBS.get(job_id)
        return dict(item) if item is not None else None


def _is_job_cancelled(job_id: str) -> bool:
    with JOBS_LOCK:
        item = JOBS.get(job_id)
        return bool(item and item.get("cancelled"))


def _stream_subprocess(
    job_id: str,
    cmd: list[str],
    timeout_sec: int,
    on_line=None,
    log_tail: collections.deque[str] | None = None,
) -> tuple[int, bool]:
    """Run a subprocess with cancellation, line callback, wall-clock watchdog, and guaranteed cleanup."""
    if _is_job_cancelled(job_id):
        return -15, True
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    timed_out = threading.Event()

    def _on_timeout():
        timed_out.set()
        try:
            proc.kill()
        except Exception:
            pass

    timer = threading.Timer(float(timeout_sec), _on_timeout)
    timer.daemon = True
    timer.start()
    with ACTIVE_PROCS_LOCK:
        ACTIVE_PROCS[job_id] = proc
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            clean = line.rstrip()
            if clean:
                if log_tail is not None:
                    log_tail.append(clean)
                if on_line is not None:
                    on_line(clean)
        rc = proc.wait()
        return rc, timed_out.is_set()
    finally:
        timer.cancel()
        with ACTIVE_PROCS_LOCK:
            if ACTIVE_PROCS.get(job_id) is proc:
                ACTIVE_PROCS.pop(job_id, None)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass


def _probe_gpu() -> str:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            text=True,
            timeout=3,
        ).strip()
        return out.splitlines()[0] if out else "NVIDIA GPU"
    except Exception:
        return "CPU"


def detect_gpu() -> str:
    return _cached_probe("gpu", _probe_gpu)  # type: ignore[return-value]


def is_comfy_ready() -> bool:
    try:
        urllib.request.urlopen(f"{COMFY_URL}/system_stats", timeout=1.5)
        return True
    except Exception:
        return False


def free_comfy_vram() -> None:
    """Ask ComfyUI to unload models cleanly so Hunyuan3D/Blender get full L4 VRAM."""
    try:
        req = urllib.request.Request(
            f"{COMFY_URL}/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=3.0)
    except Exception:
        pass


def _probe_hunyuan3d_dir() -> str | None:
    candidates: list[str] = []
    env_dir = os.environ.get("HUNYUAN3D_DIR", "").strip()
    if env_dir:
        candidates.append(env_dir)
    candidates.extend([
        "/content/Hunyuan3D-2",
        str(Path(__file__).resolve().parent.parent / "Hunyuan3D-2"),
    ])
    for cand in candidates:
        p = Path(cand)
        if (p / "hy3dgen").is_dir():
            return str(p)
    return None


def find_hunyuan3d_dir() -> str | None:
    return _cached_probe("hy3d_dir", _probe_hunyuan3d_dir)  # type: ignore[return-value]


def _probe_forma_cmd() -> list[str] | None:
    env_bin = os.environ.get("FORMA_BIN", "").strip()
    if env_bin and Path(env_bin).exists():
        return [env_bin]
    for cand in ("forma", "forma-3d"):
        found = shutil.which(cand)
        if found:
            return [found]
    for root in (Path("/tmp/npm-cache/_npx"), Path.home() / ".npm" / "_npx"):
        if root.is_dir():
            bins = sorted(root.glob("*/node_modules/.bin/forma-3d"))
            if bins:
                return [str(bins[-1])]
    npx_bin = shutil.which("npx")
    if npx_bin:
        return [npx_bin, "-y", "forma-3d"]
    return None


def find_forma_cmd() -> list[str] | None:
    return _cached_probe("forma_cmd", _probe_forma_cmd)  # type: ignore[return-value]


def _probe_blender_bin() -> str | None:
    candidates: list[str] = []
    env_bin = os.environ.get("BLENDER_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    which_bin = shutil.which("blender")
    if which_bin:
        candidates.append(which_bin)
    candidates.extend(["/content/blender/blender", "/usr/local/bin/blender"])
    for cand in candidates:
        p = Path(cand)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def find_blender_bin() -> str | None:
    return _cached_probe("blender_bin", _probe_blender_bin)  # type: ignore[return-value]


def _probe_blender_version(bin_path: str | None) -> str | None:
    if not bin_path:
        return None
    try:
        out = subprocess.check_output([bin_path, "--version"], text=True, timeout=3).strip()
        return out.splitlines()[0] if out else None
    except Exception:
        return None


def get_blender_version(bin_path: str | None) -> str | None:
    if not bin_path:
        return None
    return _cached_probe(f"blender_ver:{bin_path}", lambda: _probe_blender_version(bin_path))  # type: ignore[return-value]


def verify_auth(request: Request) -> JSONResponse | None:
    if not STUDIO_API_TOKEN:
        return None
    supplied = ""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        supplied = auth_header[7:].strip()
    elif request.cookies.get("studio_session"):
        supplied = request.cookies.get("studio_session", "").strip()
    elif "token" in request.query_params:
        supplied = request.query_params.get("token", "").strip()
    if supplied and hmac.compare_digest(supplied, STUDIO_API_TOKEN):
        return None
    return JSONResponse({"error": "Unauthorized"}, status_code=401)


def find_model(subdir: str, keywords: list[str]) -> str | None:
    folder = COMFY_ROOT / "models" / subdir
    if not folder.exists():
        return None
    files = sorted(folder.glob("*.safetensors"))
    for kw in keywords:
        for f in files:
            if kw.lower() in f.name.lower():
                return f.name
    return files[0].name if files else None


ASPECT_SPECS: dict[str, dict[str, tuple[int, int]]] = {
    "16:9": {"gen": (1280, 704), "720p": (1280, 720), "1080p": (1920, 1080), "4k": (3840, 2160)},
    "9:16": {"gen": (704, 1280), "720p": (720, 1280), "1080p": (1080, 1920), "4k": (2160, 3840)},
    "4:3":  {"gen": (960, 704),  "720p": (960, 720),  "1080p": (1440, 1080), "4k": (2880, 2160)},
    "3:4":  {"gen": (704, 960),  "720p": (720, 960),  "1080p": (1080, 1440), "4k": (2160, 2880)},
    "1:1":  {"gen": (736, 736),  "720p": (720, 720),  "1080p": (1080, 1080), "4k": (2160, 2160)},
}


def resolve_video_spec(cfg: dict) -> tuple[int, int, int, int, int]:
    """Return (gen_w, gen_h, target_w, target_h, target_fps)."""
    aspect = str(cfg.get("aspect_ratio", "16:9"))
    tier = str(cfg.get("resolution_tier", "720p")).lower()
    if aspect not in ASPECT_SPECS:
        aspect = "16:9"
    if tier not in ("720p", "1080p"):
        tier = "720p"
    gen_w, gen_h = ASPECT_SPECS[aspect]["gen"]
    target_w, target_h = ASPECT_SPECS[aspect][tier]
    target_fps = _clamp_int(cfg.get("fps"), 24, 8, 60)
    if target_fps not in (24, 30, 60):
        target_fps = 24
    return gen_w, gen_h, target_w, target_h, target_fps


def resolve_blender_dimensions(cfg: dict) -> tuple[int, int]:
    """Return (width, height) override for Blender, or (0, 0) to keep .blend resolution."""
    w = _clamp_int(cfg.get("width"), 0, 0, 4096)
    h = _clamp_int(cfg.get("height"), 0, 0, 4096)
    if w > 0 and h > 0:
        return w, h
    aspect = str(cfg.get("aspect_ratio", "scene"))
    if aspect in ASPECT_SPECS:
        tier = str(cfg.get("resolution_tier", "1080p")).lower()
        if tier not in ("720p", "1080p", "4k"):
            tier = "1080p"
        return ASPECT_SPECS[aspect][tier]
    return 0, 0


def master_output_video(raw_mp4: Path, target_w: int, target_h: int, target_fps: int) -> Path:
    """Scale to exact 720p/1080p and interpolate to 30/60fps when needed."""
    out_mp4 = raw_mp4.with_name(f"{raw_mp4.stem}_{target_w}x{target_h}_{target_fps}fps.mp4")
    vf_parts = [f"scale={target_w}:{target_h}:flags=lanczos"]
    if target_fps > 24:
        vf_parts.append(f"minterpolate=fps={target_fps}:mi_mode=mci:mc_mode=aobmc:vsbmc=1")
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(raw_mp4),
            "-vf", ",".join(vf_parts),
            "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            str(out_mp4),
        ],
        check=True,
    )
    return out_mp4


def has_audio_stream(path: Path) -> bool:
    """ffprobe で音声ストリームの有無を確認する (確認できない場合は False)。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return bool(r.stdout.strip())
    except Exception:
        return False


def build_comfy_workflow(
    cfg: dict,
    saved_imgs: list[str],
    saved_vids: list[str],
    saved_auds: list[str],
) -> dict:
    mode = str(cfg.get("mode", "ref2va") or "ref2va").lower()
    gen_w, gen_h, _, _, _ = resolve_video_spec(cfg)
    frames = _clamp_int(cfg.get("frames"), 124, 9, 241)
    # MiniMax H3 は 17k+5 フレームにスナップされるため、送信前に合わせておく
    frames = max(22, min(243, ((frames - 5 + 8) // 17) * 17 + 5))
    steps = _clamp_int(cfg.get("steps"), 8, 1, 50)
    prompt_text = str(cfg.get("prompt", "") or "")[:4000]

    dit_kw = ["ref2va", "fl2va"] if mode == "ref2va" else ["fl2va", "ref2va"]
    dit_name = find_model("diffusion_models", dit_kw)
    te_name = find_model("text_encoders", ["qwen3vl", "minimax"])
    vvae_name = find_model("vae", ["video_vae"])
    avae_name = find_model("vae", ["audio_vae"])
    lora_name = find_model("loras", ["hyperflow", "turbo"])

    wf: dict[str, dict] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": dit_name, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": te_name, "type": "minimax"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vvae_name}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": avae_name}},
    }

    model_ref = ["1", 0]
    if lora_name and steps <= 10:
        wf["5"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["1", 0], "lora_name": lora_name, "strength_model": 1.0},
        }
        model_ref = ["5", 0]

    nid = 10
    if mode == "ref2va":
        ref_inputs: dict = {
            "clip": ["2", 0],
            "vae": ["3", 0],
            "audio_vae": ["4", 0],
            "prompt": prompt_text,
            "width": gen_w,
            "height": gen_h,
            "length": frames,
            "ref_image_size": "match",
        }
        for idx, fn in enumerate(saved_imgs[:9]):
            wf[str(nid)] = {"class_type": "LoadImage", "inputs": {"image": fn}}
            ref_inputs[f"ref_image_{idx}"] = [str(nid), 0]
            nid += 1
        for idx, fn in enumerate(saved_vids[:3]):
            wf[str(nid)] = {
                "class_type": "VHS_LoadVideo",
                "inputs": {"video": fn, "force_rate": 24, "frame_load_cap": frames},
            }
            ref_inputs[f"ref_video_{idx}"] = [str(nid), 0]
            nid += 1
        for idx, fn in enumerate(saved_auds[:3]):
            wf[str(nid)] = {"class_type": "LoadAudio", "inputs": {"audio": fn}}
            ref_inputs[f"ref_audio_{idx}"] = [str(nid), 0]
            nid += 1
        wf["30"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": ref_inputs}
    else:
        fl_inputs: dict = {
            "clip": ["2", 0],
            "vae": ["3", 0],
            "prompt": prompt_text,
            "width": gen_w,
            "height": gen_h,
            "length": frames,
        }
        if mode == "fl2va" and len(saved_imgs) >= 1:
            wf["10"] = {"class_type": "LoadImage", "inputs": {"image": saved_imgs[0]}}
            fl_inputs["first_frame"] = ["10", 0]
        if mode == "fl2va" and len(saved_imgs) >= 2:
            wf["11"] = {"class_type": "LoadImage", "inputs": {"image": saved_imgs[1]}}
            fl_inputs["last_frame"] = ["11", 0]
        wf["30"] = {"class_type": "MiniMaxH3ImageToVideo", "inputs": fl_inputs}

    wf["31"] = {"class_type": "BasicGuider", "inputs": {"model": model_ref, "conditioning": ["30", 0]}}
    wf["32"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    wf["33"] = {"class_type": "BasicScheduler", "inputs": {"model": model_ref, "scheduler": "simple", "steps": steps, "denoise": 1.0}}
    wf["34"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": int(time.time()) % 2**31}}
    wf["35"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {
            "noise": ["34", 0],
            "guider": ["31", 0],
            "sampler": ["32", 0],
            "sigmas": ["33", 0],
            "latent_image": ["30", 1],
        },
    }
    wf["36"] = {"class_type": "VAEDecode", "inputs": {"samples": ["35", 0], "vae": ["3", 0]}}
    # 音声と映像は同じ AV latent で一緒にデノイズされるため、音声VAEで音声も復号して MP4 に多重化する
    wf["38"] = {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["35", 0], "vae": ["4", 0]}}
    wf["37"] = {
        "class_type": "VHS_VideoCombine",
        "inputs": {
            "images": ["36", 0],
            "audio": ["38", 0],
            "frame_rate": 24,
            "loop_count": 0,
            "filename_prefix": f"h3_{mode}",
            "format": "video/h264-mp4",
            "save_output": True,
        },
    }
    return wf


def run_comfy_job(
    job_id: str,
    wf: dict,
    prefix: str,
    target_w: int,
    target_h: int,
    target_fps: int,
    uploaded_paths: list[Path] | None = None,
):
    with GPU_LOCK:
        try:
            if _is_job_cancelled(job_id):
                _update_job(job_id, state="cancelled", message="キャンセルされました")
                return
            _update_job(job_id, message="GPU準備中 (ComfyUI キュー投入)...")
            req = urllib.request.Request(
                f"{COMFY_URL}/prompt",
                data=json.dumps({"prompt": wf}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                prompt_id = json.loads(resp.read().decode())["prompt_id"]
            poll_job(job_id, prompt_id, prefix, target_w, target_h, target_fps)
        except Exception as e:
            _update_job(job_id, state="error", error=str(e))
        finally:
            for up in uploaded_paths or ():
                try:
                    up.unlink(missing_ok=True)
                except Exception:
                    pass


def poll_job(job_id: str, prompt_id: str, prefix: str, target_w: int, target_h: int, target_fps: int):
    t0 = time.time()
    try:
        while True:
            if _is_job_cancelled(job_id):
                try:
                    req = urllib.request.Request(
                        f"{COMFY_URL}/interrupt",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(req, timeout=2.0)
                except Exception:
                    pass
                _update_job(job_id, state="cancelled", message="キャンセルされました")
                return
            time.sleep(2.5)
            el = time.time() - t0
            _update_job(
                job_id,
                progress=min(88, 30 + int(el / 2.4)),
                message=f"MiniMax H3 推論中... ({int(el)}秒経過)",
            )

            hist = json.loads(urllib.request.urlopen(f"{COMFY_URL}/history/{prompt_id}", timeout=5).read().decode())
            if prompt_id in hist:
                mp4 = None
                for out in hist[prompt_id].get("outputs", {}).values():
                    for k in ("gifs", "videos", "mp4"):
                        for it in out.get(k, []):
                            if str(it.get("filename", "")).endswith(".mp4"):
                                mp4 = it["filename"]
                                break
                if not mp4:
                    cands = sorted(COMFY_OUTPUT.glob(f"{prefix}*.mp4"), key=os.path.getmtime)
                    if cands:
                        mp4 = cands[-1].name
                if mp4:
                    raw_path = _safe_child_path(COMFY_OUTPUT, mp4)
                    if raw_path is None or not raw_path.is_file():
                        _update_job(job_id, state="error", error="出力MP4パスが不正です。")
                        return
                    _update_job(
                        job_id,
                        progress=94,
                        message=f"{target_w}×{target_h} / {target_fps}fps マスタリング中...",
                    )
                    final_path = master_output_video(raw_path, target_w, target_h, target_fps)
                    audio_ok = has_audio_stream(final_path)
                    audio_note = "音声あり" if audio_ok else "⚠ 音声トラックなし"
                    _update_job(
                        job_id,
                        state="done",
                        progress=100,
                        message=f"生成完了 ({target_w}×{target_h} · {target_fps}fps · {audio_note})",
                        video_url=f"/api/output/{final_path.name}",
                        has_audio=audio_ok,
                    )
                else:
                    _update_job(job_id, state="error", error="出力MP4が見つかりませんでした。")
                return
    except Exception as e:
        _update_job(job_id, state="error", error=str(e))


def run_blender_job(
    job_id: str,
    blender_bin: str,
    blend_path: Path | None,
    out_dir: Path,
    cfg: dict,
    model_path: Path | None = None,
    camera_path_file: Path | None = None,
):
    """blend_path: .blend シーン / model_path: .glb・.obj を空シーンに読み込む場合 (どちらか一方)。
    camera_path_file: Web UI ステージのカメラワーク JSON (指定時はそのカメラで描画)。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    mode = str(cfg.get("mode", "still")).lower()
    if mode not in ("still", "animation"):
        mode = "still"
    engine = str(cfg.get("engine", "CYCLES")).upper()
    if engine not in ("CYCLES", "BLENDER_EEVEE_NEXT"):
        engine = "CYCLES"
    device = str(cfg.get("device", "OPTIX")).upper()
    if device not in ("OPTIX", "CUDA", "CPU"):
        device = "OPTIX"
    samples = _clamp_int(cfg.get("samples"), 128, 1, 2048)
    file_format = str(cfg.get("file_format", "PNG")).upper()
    if file_format not in ("PNG", "JPEG", "OPEN_EXR"):
        file_format = "PNG"
    denoise = 1 if cfg.get("denoise", True) else 0
    camera = str(cfg.get("camera", "") or "")[:128]
    fps = _clamp_int(cfg.get("fps"), 0, 0, 120)
    w, h = resolve_blender_dimensions(cfg)

    cmd = [blender_bin, "--background"]
    if model_path is not None:
        cmd.append("--factory-startup")
    cmd.append("-Y")  # Disable Python auto-execution inside untrusted .blend files
    if model_path is None:
        cmd.append(str(blend_path))
    cmd.extend([
        "--python",
        str(BLENDER_SCRIPT),
        "--",
        "--out-dir", str(out_dir),
        "--mode", mode,
        "--engine", engine,
        "--device", device,
        "--samples", str(samples),
        "--file-format", file_format,
        "--denoise", str(denoise),
    ])
    if model_path is not None:
        cmd.extend(["--import-model", str(model_path)])
    light = str(cfg.get("light", "") or "")
    if light in ("nightNeon", "studio", "sunset", "daylight"):
        cmd.extend(["--light", light])
    if camera_path_file is not None:
        cmd.extend(["--camera-path", str(camera_path_file)])
        # カメラワークのキーフレームが 1..N を決めるため、明示のフレーム範囲は渡さない
        cfg = {k: v for k, v in cfg.items() if k not in ("frame_start", "frame_end")}
        if mode == "animation":
            cfg["frame_start"] = 1
            cfg["frame_end"] = int(cfg.get("_camera_frames", 1))
    if w > 0 and h > 0:
        cmd.extend(["--width", str(w), "--height", str(h)])
    if fps > 0:
        cmd.extend(["--fps", str(fps)])
    if cfg.get("frame") is not None:
        cmd.extend(["--frame", str(_clamp_int(cfg.get("frame"), 1, 0, 100000))])
    if cfg.get("frame_start") is not None:
        cmd.extend(["--frame-start", str(_clamp_int(cfg.get("frame_start"), 1, 0, 100000))])
    if cfg.get("frame_end") is not None:
        cmd.extend(["--frame-end", str(_clamp_int(cfg.get("frame_end"), 60, 0, 100000))])
    if camera and camera_path_file is None:
        cmd.extend(["--camera", camera])

    log_tail: collections.deque[str] = collections.deque(maxlen=40)
    frame_start = cfg.get("frame_start")
    frame_end = cfg.get("frame_end")
    total_frames = (
        max(1, _clamp_int(frame_end, 1, 0, 100000) - _clamp_int(frame_start, 1, 0, 100000) + 1)
        if mode == "animation" and frame_start is not None and frame_end is not None
        else None
    )

    def _on_blender_line(clean: str) -> None:
        m_fra = re.search(r"Fra:(\d+)", clean)
        m_smp = re.search(r"Sample\s+(\d+)/(\d+)", clean)
        if m_fra or m_smp:
            cur_fra = int(m_fra.group(1)) if m_fra else None
            if m_smp:
                s_cur, s_tot = int(m_smp.group(1)), max(1, int(m_smp.group(2)))
                if mode == "still":
                    pct = min(92, 10 + int(82 * s_cur / s_tot))
                elif total_frames and cur_fra is not None and frame_start is not None:
                    f_idx = max(0, cur_fra - _clamp_int(frame_start, 1, 0, 100000))
                    pct = min(92, 10 + int(82 * (f_idx + s_cur / s_tot) / total_frames))
                else:
                    st_now = _get_job(job_id) or {}
                    pct = min(90, int(st_now.get("progress", 15)))
                msg = (
                    f"Frame {cur_fra} · Sample {s_cur}/{s_tot}"
                    if cur_fra is not None
                    else f"Sample {s_cur}/{s_tot}"
                )
                _update_job(job_id, progress=pct, message=msg)
            elif cur_fra is not None:
                _update_job(job_id, message=f"Rendering Frame {cur_fra}...")

    try:
        with GPU_LOCK:
            if _is_job_cancelled(job_id):
                _update_job(job_id, state="cancelled", message="キャンセルされました")
                return
            free_comfy_vram()
            _update_job(job_id, message=f"Blender ({engine}/{device}) レンダリング開始...")
            rc, timed_out = _stream_subprocess(
                job_id,
                cmd,
                timeout_sec=3600,
                on_line=_on_blender_line,
                log_tail=log_tail,
            )
        if _is_job_cancelled(job_id):
            _update_job(job_id, state="cancelled", message="キャンセルされました", log_tail=list(log_tail))
            return
        if timed_out:
            _update_job(
                job_id,
                state="error",
                error="Blender render timed out after 3600s",
                log_tail=list(log_tail),
            )
            return
        if rc != 0:
            _update_job(
                job_id,
                state="error",
                error=f"Blender exited with code {rc}",
                log_tail=list(log_tail),
            )
            return

        if mode == "still":
            cands = sorted(p for p in out_dir.glob("render.*") if p.is_file())
            if not cands:
                cands = sorted(p for p in out_dir.iterdir() if p.is_file())
            if not cands:
                _update_job(
                    job_id,
                    state="error",
                    error="レンダリング画像が見つかりませんでした。",
                    log_tail=list(log_tail),
                )
                return
            out_file = cands[0]
            _update_job(
                job_id,
                state="done",
                progress=100,
                message=f"Blender レンダリング完了 ({out_file.name})",
                output_url=f"/api/render_output/{job_id}/{out_file.name}",
                output_filename=out_file.name,
                log_tail=list(log_tail),
            )
        else:
            if file_format == "OPEN_EXR":
                exrs = sorted(out_dir.glob("frame_*.exr"))
                if not exrs:
                    _update_job(
                        job_id,
                        state="error",
                        error="EXR 連番フレームが見つかりませんでした。",
                        log_tail=list(log_tail),
                    )
                    return
                zip_path = out_dir / "render_frames_exr.zip"
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for fp in exrs:
                        zf.write(fp, fp.name)
                _update_job(
                    job_id,
                    state="done",
                    progress=100,
                    message=f"EXR アニメーション完了 ({len(exrs)} frames)",
                    output_url=f"/api/render_output/{job_id}/{zip_path.name}",
                    output_filename=zip_path.name,
                    log_tail=list(log_tail),
                )
            else:
                ext = "jpg" if file_format == "JPEG" else "png"
                frames_list = sorted(out_dir.glob(f"frame_*.{ext}"))
                if not frames_list:
                    _update_job(
                        job_id,
                        state="error",
                        error=f"{ext.upper()} 連番フレームが見つかりませんでした。",
                        log_tail=list(log_tail),
                    )
                    return
                out_mp4 = out_dir / "render_animation.mp4"
                enc_fps = fps if fps > 0 else 24
                _update_job(
                    job_id,
                    progress=95,
                    message=f"MP4 エンコード中 ({len(frames_list)} frames @ {enc_fps}fps)...",
                )
                subprocess.run(
                    [
                        "ffmpeg", "-y",
                        "-framerate", str(enc_fps),
                        "-pattern_type", "glob",
                        "-i", str(out_dir / f"frame_*.{ext}"),
                        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                        "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p",
                        str(out_mp4),
                    ],
                    check=True,
                )
                url = f"/api/render_output/{job_id}/{out_mp4.name}"
                _update_job(
                    job_id,
                    state="done",
                    progress=100,
                    message=f"Blender アニメーション完了 ({len(frames_list)} frames @ {enc_fps}fps)",
                    output_url=url,
                    video_url=url,
                    output_filename=out_mp4.name,
                    log_tail=list(log_tail),
                )
    except Exception as exc:
        _update_job(
            job_id,
            state="error",
            error=str(exc),
            log_tail=list(log_tail),
        )
    finally:
        for tmp in (blend_path, model_path, camera_path_file):
            if tmp is not None:
                tmp.unlink(missing_ok=True)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    resp = HTMLResponse(_read_cached_text(STUDIO_HTML))
    token_q = request.query_params.get("token", "").strip()
    if STUDIO_API_TOKEN and token_q and hmac.compare_digest(token_q, STUDIO_API_TOKEN):
        is_https = (
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
        )
        resp.set_cookie(
            key="studio_session",
            value=STUDIO_API_TOKEN,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/",
        )
    return resp


@app.get("/api/health")
def health():
    blender_bin = find_blender_bin()
    return {
        "status": "ok",
        "gpu": detect_gpu(),
        "comfy_ready": is_comfy_ready(),
        "blender_ready": bool(blender_bin),
        "blender_version": get_blender_version(blender_bin),
        "hunyuan3d_ready": bool(find_hunyuan3d_dir()),
        "forma_ready": bool(find_forma_cmd()),
        "auth_required": bool(STUDIO_API_TOKEN),
    }


@app.get("/api/camera_presets")
def camera_presets():
    if not CAMERA_PRESETS_PATH.is_file():
        return JSONResponse({"error": "camera_presets.json not found"}, status_code=404)
    return JSONResponse(
        _read_cached_json(CAMERA_PRESETS_PATH),
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get("/api/forma_presets")
def forma_presets():
    if not FORMA_PRESETS_PATH.is_file():
        return JSONResponse({"error": "forma_presets.json not found"}, status_code=404)
    return JSONResponse(
        _read_cached_json(FORMA_PRESETS_PATH),
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.post("/api/generate")
async def generate(request: Request):
    denied = verify_auth(request)
    if denied:
        return denied

    COMFY_INPUT.mkdir(parents=True, exist_ok=True)
    form = await request.form()
    try:
        cfg = json.loads(str(form.get("config", "{}") or "{}"))
    except json.JSONDecodeError as exc:
        return JSONResponse({"error": f"Invalid config JSON: {exc}"}, status_code=400)
    gen_w, gen_h, target_w, target_h, target_fps = resolve_video_spec(cfg)

    imgs, vids, auds = [], [], []
    uploaded_paths: list[Path] = []
    try:
        for key, val in form.multi_items():
            if key == "config" or not hasattr(val, "read"):
                continue
            limit = MAX_IMAGE_BYTES if key.startswith("ref_image_") else MAX_MEDIA_BYTES
            raw = await _read_upload_bounded(val, limit, key)
            orig = Path(val.filename or f"{key}.bin").name
            if key.startswith("ref_image_"):
                dst = COMFY_INPUT / f"{uuid.uuid4().hex[:8]}_{orig}"
                dst.write_bytes(raw)
                imgs.append(dst.name)
                uploaded_paths.append(dst)
            elif key.startswith("ref_video_"):
                tmp = COMFY_INPUT / f"raw_{uuid.uuid4().hex[:8]}_{orig}"
                tmp.write_bytes(raw)
                out_name = f"ref_24fps_{uuid.uuid4().hex[:8]}.mp4"
                out_path = COMFY_INPUT / out_name
                try:
                    subprocess.run([
                        "ffmpeg", "-y", "-i", str(tmp), "-t", "5.0",
                        "-vf", f"scale={gen_w}:{gen_h}:force_original_aspect_ratio=decrease,pad={gen_w}:{gen_h}:(ow-iw)/2:(oh-ih)/2,fps=24",
                        "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-an", str(out_path),
                    ], check=True)
                finally:
                    tmp.unlink(missing_ok=True)
                vids.append(out_name)
                uploaded_paths.append(out_path)
            elif key.startswith("ref_audio_"):
                dst = COMFY_INPUT / f"{uuid.uuid4().hex[:8]}_{orig}"
                dst.write_bytes(raw)
                auds.append(dst.name)
                uploaded_paths.append(dst)
    except _UploadTooLargeError as exc:
        for p in uploaded_paths:
            p.unlink(missing_ok=True)
        return JSONResponse({"error": str(exc)}, status_code=413)

    wf = build_comfy_workflow(cfg, imgs, vids, auds)
    job_id = uuid.uuid4().hex[:10]
    mode = str(cfg.get("mode", "ref2va") or "ref2va").lower()
    _register_job(job_id, {"state": "running", "progress": 20, "message": "ComfyUI キュー待機中..."})
    threading.Thread(
        target=run_comfy_job,
        args=(job_id, wf, f"h3_{mode}", target_w, target_h, target_fps, uploaded_paths),
        daemon=True,
    ).start()
    return {"job_id": job_id}


def run_hy3d_multiview_job(
    job_id: str,
    hy3d_dir: str,
    blender_bin: str | None,
    in_dir: Path,
    out_dir: Path,
    saved_inputs: dict[str, Path],
    cfg: dict,
):
    out_dir.mkdir(parents=True, exist_ok=True)
    log_tail: collections.deque[str] = collections.deque(maxlen=50)
    side_key = str(cfg.get("side_view_key", "left") or "left").lower()
    if side_key not in ("left", "right"):
        side_key = "left"
    cmd = [
        sys.executable,
        str(HY3D_SCRIPT),
        "--out-dir", str(out_dir),
        "--hy3d-dir", hy3d_dir,
        "--side-view-key", side_key,
        "--octree", str(_clamp_int(cfg.get("octree_resolution"), 380, 128, 512)),
        "--steps", str(_clamp_int(cfg.get("steps"), 35, 1, 60)),
        "--num-chunks", str(_clamp_int(cfg.get("num_chunks"), 20000, 1000, 100000)),
        "--seed", str(_clamp_int(cfg.get("seed"), 42, 0, 2**31 - 1)),
        "--paint", "1" if cfg.get("paint_textures", True) else "0",
    ]
    if "turnaround_sheet" in saved_inputs:
        cmd.extend(["--sheet", str(saved_inputs["turnaround_sheet"])])
    else:
        for k in ("front", "left", "right", "back"):
            if k in saved_inputs:
                cmd.extend([f"--{k}", str(saved_inputs[k])])

    final_glb_box: list[Path | None] = [None]

    def _on_hy3d_line(clean: str) -> None:
        if clean.startswith("[HY3D] PROGRESS "):
            parts = clean.split(" ", 3)
            if len(parts) >= 4:
                try:
                    _update_job(job_id, progress=_clamp_int(parts[2], 10, 0, 99), message=parts[3])
                except ValueError:
                    _update_job(job_id, message=parts[3])
        elif clean.startswith("[HY3D] DONE "):
            final_glb_box[0] = Path(clean.split("[HY3D] DONE ", 1)[1].strip())

    try:
        with GPU_LOCK:
            if _is_job_cancelled(job_id):
                _update_job(job_id, state="cancelled", message="キャンセルされました")
                return
            free_comfy_vram()
            _update_job(job_id, message="Hunyuan3D-2mv 3D生成を開始...")
            rc, timed_out = _stream_subprocess(
                job_id,
                cmd,
                timeout_sec=1800,
                on_line=_on_hy3d_line,
                log_tail=log_tail,
            )
            if _is_job_cancelled(job_id):
                _update_job(job_id, state="cancelled", message="キャンセルされました", log_tail=list(log_tail))
                return
            if timed_out:
                _update_job(job_id, state="error", error="Hunyuan3D timed out after 1800s", log_tail=list(log_tail))
                return
            if rc != 0:
                _update_job(
                    job_id,
                    state="error",
                    error=f"Hunyuan3D worker exited with code {rc}",
                    log_tail=list(log_tail),
                )
                return

            final_glb_path = final_glb_box[0]
            if final_glb_path is None or not final_glb_path.is_file():
                tex_cand = out_dir / "model_textured.glb"
                raw_cand = out_dir / "model_raw.glb"
                final_glb_path = tex_cand if tex_cand.is_file() else raw_cand

            if not final_glb_path.is_file():
                _update_job(
                    job_id,
                    state="error",
                    error="生成された GLB ファイルが見つかりませんでした。",
                    log_tail=list(log_tail),
                )
                return

            integrate_blender = bool(cfg.get("integrate_blender", True))
            blend_path = out_dir / "scene_v5.blend"
            turnaround_path = out_dir / "turnaround_sheet.png"
            video_path = out_dir / "turntable.mp4"

            if integrate_blender and blender_bin and BLENDER_V5_SCRIPT.is_file():
                _update_job(job_id, progress=86, message="Blender 5.3 Cycles OptiX で統合 & スタジオ描画中...")
                b_cmd = [
                    blender_bin,
                    "--background",
                    "-Y",
                    "--factory-startup",
                    "--python", str(BLENDER_V5_SCRIPT),
                    "--",
                    "--glb", str(final_glb_path),
                    "--out-blend", str(blend_path),
                    "--out-dir", str(out_dir),
                    "--samples", str(_clamp_int(cfg.get("render_samples"), 64, 1, 512)),
                    "--video-samples", str(_clamp_int(cfg.get("video_samples"), 32, 1, 256)),
                    "--video-frames", str(_clamp_int(cfg.get("video_frames"), 60, 4, 240)),
                    "--yaw-deg", str(_clamp_float(cfg.get("yaw_deg"), 0.0, -360.0, 360.0)),
                    "--backend", "OPTIX",
                ]
                if cfg.get("render_video", False):
                    b_cmd.append("--render-video")
                b_rc, b_timeout = _stream_subprocess(
                    job_id,
                    b_cmd,
                    timeout_sec=1800,
                    log_tail=log_tail,
                )
                if _is_job_cancelled(job_id):
                    _update_job(job_id, state="cancelled", message="キャンセルされました", log_tail=list(log_tail))
                    return
                if b_timeout or b_rc != 0:
                    err_msg = "Blender V5 integration timed out" if b_timeout else f"Blender V5 integration exited with code {b_rc}"
                    _update_job(job_id, state="error", error=err_msg, log_tail=list(log_tail))
                    return

        files_map = {
            p.name: f"/api/render_output/{job_id}/{p.name}"
            for p in sorted(out_dir.iterdir())
            if p.is_file()
        }
        res_payload: dict = {
            "state": "done",
            "progress": 100,
            "message": f"3D生成完了 ({final_glb_path.name})",
            "output_url": f"/api/render_output/{job_id}/{final_glb_path.name}",
            "output_filename": final_glb_path.name,
            "glb_url": f"/api/render_output/{job_id}/{final_glb_path.name}",
            "files": files_map,
            "log_tail": list(log_tail),
        }
        raw_glb = out_dir / "model_raw.glb"
        if raw_glb.is_file():
            res_payload["raw_glb_url"] = f"/api/render_output/{job_id}/{raw_glb.name}"
        if blend_path.is_file():
            res_payload["blend_url"] = f"/api/render_output/{job_id}/{blend_path.name}"
        if turnaround_path.is_file():
            res_payload["turnaround_url"] = f"/api/render_output/{job_id}/{turnaround_path.name}"
        if video_path.is_file():
            res_payload["video_url"] = f"/api/render_output/{job_id}/{video_path.name}"
        _update_job(job_id, **res_payload)
    except Exception as exc:
        _update_job(job_id, state="error", error=str(exc), log_tail=list(log_tail))
    finally:
        shutil.rmtree(in_dir, ignore_errors=True)


@app.post("/api/generate_3d_multiview")
async def generate_3d_multiview(request: Request):
    denied = verify_auth(request)
    if denied:
        return denied

    hy3d_dir = find_hunyuan3d_dir()
    if not hy3d_dir:
        return JSONResponse(
            {"error": "Hunyuan3D-2 not found on Colab L4. Enable INSTALL_HUNYUAN3D=True in Cell 1."},
            status_code=503,
        )

    form = await request.form()
    try:
        cfg = json.loads(str(form.get("config", "{}") or "{}"))
    except json.JSONDecodeError as exc:
        return JSONResponse({"error": f"Invalid config JSON: {exc}"}, status_code=400)

    job_id = f"hy3d_{uuid.uuid4().hex[:10]}"
    job_dir = RENDER_ROOT / job_id
    in_dir = job_dir / "in"
    out_dir = job_dir / "out"
    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    saved_inputs: dict[str, Path] = {}
    try:
        for field_name in ("turnaround_sheet", "front", "left", "right", "back"):
            item = form.get(field_name)
            if item is not None and hasattr(item, "read"):
                raw = await _read_upload_bounded(item, MAX_IMAGE_BYTES, field_name)
                if raw:
                    ext = Path(item.filename or f"{field_name}.png").suffix or ".png"
                    if len(ext) > 10 or not ext.startswith("."):
                        ext = ".png"
                    dst = in_dir / f"{field_name}{ext}"
                    dst.write_bytes(raw)
                    saved_inputs[field_name] = dst
    except _UploadTooLargeError as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        return JSONResponse({"error": str(exc)}, status_code=413)

    if not saved_inputs:
        shutil.rmtree(job_dir, ignore_errors=True)
        return JSONResponse(
            {"error": "Provide 'turnaround_sheet' or at least one view image ('front')."},
            status_code=400,
        )

    _register_job(job_id, {"state": "running", "progress": 5, "message": "入力画像を Colab L4 で受信しました"})
    threading.Thread(
        target=run_hy3d_multiview_job,
        args=(job_id, hy3d_dir, find_blender_bin(), in_dir, out_dir, saved_inputs, cfg),
        daemon=True,
    ).start()
    return {"job_id": job_id}


def run_forma_job(
    job_id: str,
    blender_bin: str | None,
    in_dir: Path,
    out_dir: Path,
    script_path: Path,
    cfg: dict,
):
    out_dir.mkdir(parents=True, exist_ok=True)
    log_tail: collections.deque[str] = collections.deque(maxlen=40)
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(cfg.get("name", "model_forma"))).strip("_") or "model_forma"
    unit = str(cfg.get("unit", "m") or "m").lower()
    if unit not in ("m", "cm", "mm", "um", "in", "ft"):
        unit = "m"
    cmd = [
        sys.executable,
        str(FORMA_SCRIPT),
        "--script-file", str(script_path),
        "--out-dir", str(out_dir),
        "--name", safe_name,
        "--strict", "1" if cfg.get("strict", True) else "0",
        "--render-size", str(_clamp_int(cfg.get("render_size"), 640, 128, 2048)),
        "--unit", unit,
    ]
    forma_report_box: list[dict | None] = [None]

    def _on_forma_line(clean: str) -> None:
        if clean.startswith("{") and "\"ok\"" in clean:
            try:
                forma_report_box[0] = json.loads(clean)
            except Exception:
                pass

    try:
        _update_job(job_id, progress=25, message="Forma B-Rep 水密ジオメトリを評価中 (Zero-GPU)...")
        rc, timed_out = _stream_subprocess(
            job_id,
            cmd,
            timeout_sec=180,
            on_line=_on_forma_line,
            log_tail=log_tail,
        )
        if _is_job_cancelled(job_id):
            _update_job(job_id, state="cancelled", message="キャンセルされました", log_tail=list(log_tail))
            return
        if timed_out:
            _update_job(job_id, state="error", error="Forma evaluation timed out after 180s", log_tail=list(log_tail))
            return
        if rc != 0:
            _update_job(
                job_id,
                state="error",
                error=f"Forma exited with code {rc}",
                log_tail=list(log_tail),
            )
            return

        glb_path = out_dir / f"{safe_name}.glb"
        if not glb_path.is_file():
            _update_job(
                job_id,
                state="error",
                error="Forma GLB output not found.",
                log_tail=list(log_tail),
            )
            return

        integrate_blender = bool(cfg.get("integrate_blender", False))
        blend_path = out_dir / "scene_v5.blend"
        turnaround_path = out_dir / "turnaround_sheet.png"
        video_path = out_dir / "turntable.mp4"

        if integrate_blender and blender_bin and BLENDER_V5_SCRIPT.is_file():
            with GPU_LOCK:
                if _is_job_cancelled(job_id):
                    _update_job(job_id, state="cancelled", message="キャンセルされました", log_tail=list(log_tail))
                    return
                free_comfy_vram()
                _update_job(job_id, progress=70, message="Blender 5.3 Cycles OptiX で統合中...")
                b_cmd = [
                    blender_bin,
                    "--background",
                    "-Y",
                    "--factory-startup",
                    "--python", str(BLENDER_V5_SCRIPT),
                    "--",
                    "--glb", str(glb_path),
                    "--out-blend", str(blend_path),
                    "--out-dir", str(out_dir),
                    "--samples", str(_clamp_int(cfg.get("render_samples"), 64, 1, 512)),
                    "--video-samples", str(_clamp_int(cfg.get("video_samples"), 32, 1, 256)),
                    "--video-frames", str(_clamp_int(cfg.get("video_frames"), 60, 4, 240)),
                    "--yaw-deg", str(_clamp_float(cfg.get("yaw_deg"), 0.0, -360.0, 360.0)),
                    "--backend", "OPTIX",
                ]
                if cfg.get("render_video", False):
                    b_cmd.append("--render-video")
                b_rc, b_timeout = _stream_subprocess(
                    job_id,
                    b_cmd,
                    timeout_sec=1800,
                    log_tail=log_tail,
                )
                if _is_job_cancelled(job_id):
                    _update_job(job_id, state="cancelled", message="キャンセルされました", log_tail=list(log_tail))
                    return
                if b_timeout or b_rc != 0:
                    err_msg = "Blender V5 integration timed out" if b_timeout else f"Blender V5 integration exited with code {b_rc}"
                    _update_job(job_id, state="error", error=err_msg, log_tail=list(log_tail))
                    return

        files_map = {
            p.name: f"/api/render_output/{job_id}/{p.name}"
            for p in sorted(out_dir.iterdir())
            if p.is_file()
        }
        res_payload: dict = {
            "state": "done",
            "progress": 100,
            "message": f"Forma 水密GLB 生成完了 ({glb_path.name})",
            "output_url": f"/api/render_output/{job_id}/{glb_path.name}",
            "output_filename": glb_path.name,
            "glb_url": f"/api/render_output/{job_id}/{glb_path.name}",
            "files": files_map,
            "log_tail": list(log_tail),
        }
        if forma_report_box[0] is not None:
            res_payload["forma_report"] = forma_report_box[0]
        preview_path = out_dir / "forma_preview.png"
        svg_path = out_dir / "forma_blueprint.svg"
        if preview_path.is_file():
            res_payload["preview_url"] = f"/api/render_output/{job_id}/{preview_path.name}"
        if svg_path.is_file():
            res_payload["blueprint_url"] = f"/api/render_output/{job_id}/{svg_path.name}"
        if blend_path.is_file():
            res_payload["blend_url"] = f"/api/render_output/{job_id}/{blend_path.name}"
        if turnaround_path.is_file():
            res_payload["turnaround_url"] = f"/api/render_output/{job_id}/{turnaround_path.name}"
        if video_path.is_file():
            res_payload["video_url"] = f"/api/render_output/{job_id}/{video_path.name}"
        _update_job(job_id, **res_payload)
    except Exception as exc:
        _update_job(job_id, state="error", error=str(exc), log_tail=list(log_tail))
    finally:
        shutil.rmtree(in_dir, ignore_errors=True)


@app.post("/api/generate_forma")
async def generate_forma(request: Request):
    denied = verify_auth(request)
    if denied:
        return denied

    if not find_forma_cmd():
        return JSONResponse(
            {"error": "forma-3d / npx not found on server. Install Node.js or `npm i -g forma-3d`."},
            status_code=503,
        )

    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        try:
            cfg = await request.json()
        except Exception as exc:
            return JSONResponse({"error": f"Invalid JSON: {exc}"}, status_code=400)
    else:
        form = await request.form()
        try:
            cfg = json.loads(str(form.get("config", "{}") or "{}"))
        except json.JSONDecodeError as exc:
            return JSONResponse({"error": f"Invalid config JSON: {exc}"}, status_code=400)

    script_text = str(cfg.get("script", "") or "").strip()
    if not script_text:
        return JSONResponse({"error": "Missing Forma-Pipe 'script' in request."}, status_code=400)
    if len(script_text) > MAX_SCRIPT_CHARS:
        return JSONResponse({"error": "Forma script exceeds 200KB limit."}, status_code=413)

    job_id = f"forma_{uuid.uuid4().hex[:10]}"
    job_dir = RENDER_ROOT / job_id
    in_dir = job_dir / "in"
    out_dir = job_dir / "out"
    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    script_path = in_dir / "input.forma"
    script_path.write_text(script_text, encoding="utf-8")

    _register_job(job_id, {"state": "running", "progress": 10, "message": "Forma-Pipe スクリプトを受信しました"})
    threading.Thread(
        target=run_forma_job,
        args=(job_id, find_blender_bin(), in_dir, out_dir, script_path, cfg),
        daemon=True,
    ).start()
    return {"job_id": job_id}


MAX_CAMERA_PATH_FRAMES = 2400
ALLOWED_MODEL_EXTS = (".glb", ".obj")


def sanitize_camera_path(raw) -> dict | None:
    """Web UI から届いたカメラワーク (ステージ座標の pos/tgt/up/fov の配列) を検証して正規化する。"""
    if not isinstance(raw, dict):
        return None
    frames_in = raw.get("frames")
    if not isinstance(frames_in, list) or not frames_in:
        return None
    frames_out = []

    def _vec3(v, default):
        if not isinstance(v, (list, tuple)) or len(v) != 3:
            return default
        out = []
        for x in v:
            try:
                fx = float(x)
            except (TypeError, ValueError):
                return default
            if fx != fx or abs(fx) > 1e6:  # NaN / 異常値
                return default
            out.append(round(fx, 5))
        return out

    for fr in frames_in[:MAX_CAMERA_PATH_FRAMES]:
        if not isinstance(fr, dict):
            return None
        pos = _vec3(fr.get("pos"), None)
        tgt = _vec3(fr.get("tgt"), None)
        if pos is None or tgt is None:
            return None
        frames_out.append({
            "pos": pos,
            "tgt": tgt,
            "up": _vec3(fr.get("up"), [0.0, 1.0, 0.0]),
            "fov": _clamp_float(fr.get("fov"), 46.0, 5.0, 120.0),
        })
    preset = re.sub(r"[^A-Za-z0-9_\-]", "", str(raw.get("preset", "custom")))[:40] or "custom"
    return {"preset": preset, "frames": frames_out}


@app.post("/api/render_blend")
async def render_blend(request: Request):
    denied = verify_auth(request)
    if denied:
        return denied

    blender_bin = find_blender_bin()
    if not blender_bin:
        return JSONResponse(
            {"error": "Blender binary not found on Colab L4. Enable INSTALL_BLENDER=True."},
            status_code=503,
        )

    form = await request.form()
    blend_item = form.get("blend_file")
    model_item = form.get("model_file")
    has_blend = blend_item is not None and hasattr(blend_item, "read")
    has_model = model_item is not None and hasattr(model_item, "read")
    if not has_blend and not has_model:
        return JSONResponse(
            {"error": "Missing blend_file (.blend) or model_file (.glb/.obj) in multipart form"},
            status_code=400,
        )
    model_ext = ""
    if not has_blend:
        model_ext = Path(str(getattr(model_item, "filename", "") or "")).suffix.lower()
        if model_ext not in ALLOWED_MODEL_EXTS:
            return JSONResponse({"error": "model_file must be .glb or .obj"}, status_code=400)
    upload_item = blend_item if has_blend else model_item
    upload_label = "blend_file" if has_blend else "model_file"

    try:
        raw_blend = await _read_upload_bounded(upload_item, MAX_MEDIA_BYTES, upload_label)
    except _UploadTooLargeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=413)
    if not raw_blend:
        return JSONResponse({"error": f"Uploaded {upload_label} is empty"}, status_code=400)

    cfg_raw = form.get("config", "{}")
    try:
        cfg = json.loads(str(cfg_raw or "{}"))
    except json.JSONDecodeError as exc:
        return JSONResponse({"error": f"Invalid config JSON: {exc}"}, status_code=400)
    if not isinstance(cfg, dict):
        return JSONResponse({"error": "config must be a JSON object"}, status_code=400)

    camera_path = None
    if cfg.get("camera_path") is not None:
        camera_path = sanitize_camera_path(cfg.get("camera_path"))
        if camera_path is None:
            return JSONResponse({"error": "Invalid camera_path"}, status_code=400)
    cfg.pop("camera_path", None)

    job_id = f"blend_{uuid.uuid4().hex[:10]}"
    job_dir = RENDER_ROOT / job_id
    out_dir = job_dir / "out"
    job_dir.mkdir(parents=True, exist_ok=True)
    model_path: Path | None = None
    if has_blend:
        blend_path = job_dir / "input.blend"
        blend_path.write_bytes(raw_blend)
    else:
        blend_path = None
        model_path = job_dir / f"input_model{model_ext}"
        model_path.write_bytes(raw_blend)
    camera_path_file: Path | None = None
    if camera_path is not None:
        camera_path_file = job_dir / "camera_path.json"
        camera_path_file.write_text(json.dumps(camera_path), encoding="utf-8")
        cfg["_camera_frames"] = len(camera_path["frames"])

    _register_job(
        job_id,
        {
            "state": "running",
            "progress": 5,
            "message": (
                f"{'Blender シーン' if has_blend else '3D モデル'}を受信しました ({len(raw_blend) / 1024:.1f} KB)"
                + (f" · カメラワーク {len(camera_path['frames'])} フレーム" if camera_path else "")
            ),
        },
    )
    threading.Thread(
        target=run_blender_job,
        args=(job_id, blender_bin, blend_path, out_dir, cfg),
        kwargs={"model_path": model_path, "camera_path_file": camera_path_file},
        daemon=True,
    ).start()
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def status(job_id: str, request: Request):
    denied = verify_auth(request)
    if denied:
        return denied
    return _get_job(job_id) or {"state": "error", "error": "Unknown job_id"}


@app.post("/api/cancel/{job_id}")
def cancel_job(job_id: str, request: Request):
    denied = verify_auth(request)
    if denied:
        return denied
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return JSONResponse({"error": "Unknown job_id"}, status_code=404)
        job["cancelled"] = True
        if job.get("state") == "running":
            job["state"] = "cancelled"
            job["message"] = "キャンセル要求を受信しました..."
    with ACTIVE_PROCS_LOCK:
        proc = ACTIVE_PROCS.get(job_id)
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    return {"status": "cancelling", "job_id": job_id}


@app.get("/api/output/{filename}")
def get_output(filename: str, request: Request):
    denied = verify_auth(request)
    if denied:
        return denied
    target = _safe_child_path(COMFY_OUTPUT, filename)
    if target is None or not target.is_file():
        return JSONResponse({"error": "Not found"}, status_code=404)
    return FileResponse(str(target), media_type="video/mp4", filename=target.name)


@app.get("/api/render_output/{job_id}/{filename}")
def get_render_output(job_id: str, filename: str, request: Request):
    denied = verify_auth(request)
    if denied:
        return denied
    target = _safe_child_path(RENDER_ROOT, job_id, "out", filename)
    if target is None or not target.is_file():
        return JSONResponse({"error": "Not found"}, status_code=404)
    mime, _ = mimetypes.guess_type(target.name)
    headers = {}
    if target.suffix.lower() == ".svg":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        headers["Content-Disposition"] = f'attachment; filename="{target.name}"'
    return FileResponse(
        str(target),
        media_type=mime or "application/octet-stream",
        filename=target.name,
        headers=headers or None,
    )


@app.post("/api/shutdown_runtime")
def shutdown_runtime(request: Request):
    denied = verify_auth(request)
    if denied:
        return denied

    def _stop():
        time.sleep(1.0)
        try:
            from google.colab import runtime
            runtime.unassign()
        except Exception:
            os._exit(0)

    threading.Thread(target=_stop, daemon=True).start()
    return {"status": "shutting_down"}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=7860)

