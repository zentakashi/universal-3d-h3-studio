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

import collections
import hmac
import json
import mimetypes
import os
import re
import shutil
import subprocess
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
BLENDER_SCRIPT = Path(__file__).resolve().parent / "blender_render_optix.py"
STUDIO_API_TOKEN = os.environ.get("STUDIO_API_TOKEN", "").strip()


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
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
JOBS: dict[str, dict] = {}


def detect_gpu() -> str:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            text=True,
            timeout=3,
        ).strip()
        return out.splitlines()[0] if out else "NVIDIA GPU"
    except Exception:
        return "CPU"


def is_comfy_ready() -> bool:
    try:
        urllib.request.urlopen(f"{COMFY_URL}/system_stats", timeout=1.5)
        return True
    except Exception:
        return False


def find_blender_bin() -> str | None:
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


def get_blender_version(bin_path: str | None) -> str | None:
    if not bin_path:
        return None
    try:
        out = subprocess.check_output([bin_path, "--version"], text=True, timeout=3).strip()
        return out.splitlines()[0] if out else None
    except Exception:
        return None


def verify_auth(request: Request) -> JSONResponse | None:
    if not STUDIO_API_TOKEN:
        return None
    supplied = ""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        supplied = auth_header[7:].strip()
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
    target_fps = int(cfg.get("fps", 24))
    if target_fps not in (24, 30, 60):
        target_fps = 24
    return gen_w, gen_h, target_w, target_h, target_fps


def resolve_blender_dimensions(cfg: dict) -> tuple[int, int]:
    """Return (width, height) override for Blender, or (0, 0) to keep .blend resolution."""
    w = int(cfg.get("width") or 0)
    h = int(cfg.get("height") or 0)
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


def build_comfy_workflow(
    cfg: dict,
    saved_imgs: list[str],
    saved_vids: list[str],
    saved_auds: list[str],
) -> dict:
    mode = cfg.get("mode", "ref2va").lower()
    gen_w, gen_h, _, _, _ = resolve_video_spec(cfg)
    frames = int(cfg.get("frames", 124))
    steps = int(cfg.get("steps", 8))
    prompt_text = cfg.get("prompt", "")

    dit_kw = ["ref2va", "fl2va"] if mode == "ref2va" else ["fl2va", "ref2va"]
    dit_name = find_model("diffusion_models", dit_kw)
    te_name = find_model("text_encoders", ["qwen3vl", "minimax"])
    vvae_name = find_model("vae", ["video_vae"])
    avae_name = find_model("vae", ["audio_vae"])
    lora_name = find_model("loras", ["hyperflow", "turbo"])

    wf: dict[str, dict] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": dit_name, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": te_name, "type": "minimax_h3"}},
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
            "video_vae": ["3", 0],
            "audio_vae": ["4", 0],
            "prompt": prompt_text,
            "width": gen_w,
            "height": gen_h,
            "length": frames,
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
            "video_vae": ["3", 0],
            "audio_vae": ["4", 0],
            "prompt": prompt_text,
            "width": gen_w,
            "height": gen_h,
            "length": frames,
        }
        if mode == "fl2va" and len(saved_imgs) >= 1:
            wf["10"] = {"class_type": "LoadImage", "inputs": {"image": saved_imgs[0]}}
            fl_inputs["start_image"] = ["10", 0]
        if mode == "fl2va" and len(saved_imgs) >= 2:
            wf["11"] = {"class_type": "LoadImage", "inputs": {"image": saved_imgs[1]}}
            fl_inputs["end_image"] = ["11", 0]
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
    wf["37"] = {
        "class_type": "VHS_VideoCombine",
        "inputs": {
            "images": ["36", 0],
            "frame_rate": 24,
            "loop_count": 0,
            "filename_prefix": f"h3_{mode}",
            "format": "video/h264-mp4",
            "save_output": True,
        },
    }
    return wf


def poll_job(job_id: str, prompt_id: str, prefix: str, target_w: int, target_h: int, target_fps: int):
    t0 = time.time()
    try:
        while True:
            time.sleep(2.5)
            el = time.time() - t0
            JOBS[job_id]["progress"] = min(88, 30 + int(el / 2.4))
            JOBS[job_id]["message"] = f"MiniMax H3 推論中... ({int(el)}秒経過)"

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
                    raw_path = COMFY_OUTPUT / Path(mp4).name
                    JOBS[job_id]["progress"] = 94
                    JOBS[job_id]["message"] = f"{target_w}×{target_h} / {target_fps}fps マスタリング中..."
                    final_path = master_output_video(raw_path, target_w, target_h, target_fps)
                    JOBS[job_id].update({
                        "state": "done",
                        "progress": 100,
                        "message": f"生成完了 ({target_w}×{target_h} · {target_fps}fps)",
                        "video_url": f"/api/output/{final_path.name}",
                    })
                else:
                    JOBS[job_id].update({"state": "error", "error": "出力MP4が見つかりませんでした。"})
                return
    except Exception as e:
        JOBS[job_id].update({"state": "error", "error": str(e)})


def run_blender_job(job_id: str, blender_bin: str, blend_path: Path, out_dir: Path, cfg: dict):
    out_dir.mkdir(parents=True, exist_ok=True)
    mode = str(cfg.get("mode", "still")).lower()
    if mode not in ("still", "animation"):
        mode = "still"
    engine = str(cfg.get("engine", "CYCLES")).upper()
    device = str(cfg.get("device", "OPTIX")).upper()
    samples = max(1, int(cfg.get("samples", 128)))
    file_format = str(cfg.get("file_format", "PNG")).upper()
    if file_format not in ("PNG", "JPEG", "OPEN_EXR"):
        file_format = "PNG"
    denoise = 1 if cfg.get("denoise", True) else 0
    camera = str(cfg.get("camera", "") or "")
    fps = int(cfg.get("fps") or 0)
    w, h = resolve_blender_dimensions(cfg)

    cmd = [
        blender_bin,
        "--background",
        str(blend_path),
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
    ]
    if w > 0 and h > 0:
        cmd.extend(["--width", str(w), "--height", str(h)])
    if fps > 0:
        cmd.extend(["--fps", str(fps)])
    if cfg.get("frame") is not None:
        cmd.extend(["--frame", str(int(cfg["frame"]))])
    if cfg.get("frame_start") is not None:
        cmd.extend(["--frame-start", str(int(cfg["frame_start"]))])
    if cfg.get("frame_end") is not None:
        cmd.extend(["--frame-end", str(int(cfg["frame_end"]))])
    if camera:
        cmd.extend(["--camera", camera])

    log_tail: collections.deque[str] = collections.deque(maxlen=40)
    frame_start = cfg.get("frame_start")
    frame_end = cfg.get("frame_end")
    total_frames = (
        max(1, int(frame_end) - int(frame_start) + 1)
        if mode == "animation" and frame_start is not None and frame_end is not None
        else None
    )

    try:
        JOBS[job_id]["message"] = f"Blender ({engine}/{device}) レンダリング開始..."
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            clean = line.rstrip()
            if clean:
                log_tail.append(clean)
            m_fra = re.search(r"Fra:(\d+)", clean)
            m_smp = re.search(r"Sample\s+(\d+)/(\d+)", clean)
            if m_fra or m_smp:
                cur_fra = int(m_fra.group(1)) if m_fra else None
                if m_smp:
                    s_cur, s_tot = int(m_smp.group(1)), max(1, int(m_smp.group(2)))
                    if mode == "still":
                        pct = min(92, 10 + int(82 * s_cur / s_tot))
                    elif total_frames and cur_fra is not None and frame_start is not None:
                        f_idx = max(0, cur_fra - int(frame_start))
                        pct = min(92, 10 + int(82 * (f_idx + s_cur / s_tot) / total_frames))
                    else:
                        pct = min(90, JOBS[job_id].get("progress", 15))
                    JOBS[job_id]["progress"] = pct
                    JOBS[job_id]["message"] = (
                        f"Frame {cur_fra} · Sample {s_cur}/{s_tot}"
                        if cur_fra is not None
                        else f"Sample {s_cur}/{s_tot}"
                    )
                elif cur_fra is not None:
                    JOBS[job_id]["message"] = f"Rendering Frame {cur_fra}..."

        rc = proc.wait()
        if rc != 0:
            JOBS[job_id].update({
                "state": "error",
                "error": f"Blender exited with code {rc}",
                "log_tail": list(log_tail),
            })
            return

        if mode == "still":
            cands = sorted(p for p in out_dir.glob("render.*") if p.is_file())
            if not cands:
                cands = sorted(p for p in out_dir.iterdir() if p.is_file())
            if not cands:
                JOBS[job_id].update({
                    "state": "error",
                    "error": "レンダリング画像が見つかりませんでした。",
                    "log_tail": list(log_tail),
                })
                return
            out_file = cands[0]
            JOBS[job_id].update({
                "state": "done",
                "progress": 100,
                "message": f"Blender レンダリング完了 ({out_file.name})",
                "output_url": f"/api/render_output/{job_id}/{out_file.name}",
                "output_filename": out_file.name,
                "log_tail": list(log_tail),
            })
        else:
            if file_format == "OPEN_EXR":
                exrs = sorted(out_dir.glob("frame_*.exr"))
                if not exrs:
                    JOBS[job_id].update({
                        "state": "error",
                        "error": "EXR 連番フレームが見つかりませんでした。",
                        "log_tail": list(log_tail),
                    })
                    return
                zip_path = out_dir / "render_frames_exr.zip"
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for fp in exrs:
                        zf.write(fp, fp.name)
                JOBS[job_id].update({
                    "state": "done",
                    "progress": 100,
                    "message": f"EXR アニメーション完了 ({len(exrs)} frames)",
                    "output_url": f"/api/render_output/{job_id}/{zip_path.name}",
                    "output_filename": zip_path.name,
                    "log_tail": list(log_tail),
                })
            else:
                ext = "jpg" if file_format == "JPEG" else "png"
                frames_list = sorted(out_dir.glob(f"frame_*.{ext}"))
                if not frames_list:
                    JOBS[job_id].update({
                        "state": "error",
                        "error": f"{ext.upper()} 連番フレームが見つかりませんでした。",
                        "log_tail": list(log_tail),
                    })
                    return
                out_mp4 = out_dir / "render_animation.mp4"
                enc_fps = fps if fps > 0 else 24
                JOBS[job_id]["progress"] = 95
                JOBS[job_id]["message"] = f"MP4 エンコード中 ({len(frames_list)} frames @ {enc_fps}fps)..."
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
                JOBS[job_id].update({
                    "state": "done",
                    "progress": 100,
                    "message": f"Blender アニメーション完了 ({len(frames_list)} frames @ {enc_fps}fps)",
                    "output_url": url,
                    "video_url": url,
                    "output_filename": out_mp4.name,
                    "log_tail": list(log_tail),
                })
    except Exception as exc:
        JOBS[job_id].update({
            "state": "error",
            "error": str(exc),
            "log_tail": list(log_tail),
        })
    finally:
        blend_path.unlink(missing_ok=True)


@app.get("/", response_class=HTMLResponse)
def index():
    return STUDIO_HTML.read_text(encoding="utf-8")


@app.get("/api/health")
def health():
    blender_bin = find_blender_bin()
    return {
        "status": "ok",
        "gpu": detect_gpu(),
        "comfy_ready": is_comfy_ready(),
        "blender_ready": bool(blender_bin),
        "blender_version": get_blender_version(blender_bin),
        "auth_required": bool(STUDIO_API_TOKEN),
    }


@app.get("/api/camera_presets")
def camera_presets():
    if not CAMERA_PRESETS_PATH.is_file():
        return JSONResponse({"error": "camera_presets.json not found"}, status_code=404)
    return JSONResponse(json.loads(CAMERA_PRESETS_PATH.read_text(encoding="utf-8")))


@app.post("/api/generate")
async def generate(request: Request):
    denied = verify_auth(request)
    if denied:
        return denied

    COMFY_INPUT.mkdir(parents=True, exist_ok=True)
    form = await request.form()
    cfg = json.loads(str(form.get("config", "{}")))
    gen_w, gen_h, target_w, target_h, target_fps = resolve_video_spec(cfg)

    imgs, vids, auds = [], [], []
    for key, val in form.multi_items():
        if key == "config" or not hasattr(val, "read"):
            continue
        raw = await val.read()
        orig = Path(val.filename or f"{key}.bin").name
        if key.startswith("ref_image_"):
            dst = COMFY_INPUT / f"{uuid.uuid4().hex[:8]}_{orig}"
            dst.write_bytes(raw)
            imgs.append(dst.name)
        elif key.startswith("ref_video_"):
            tmp = COMFY_INPUT / f"raw_{uuid.uuid4().hex[:8]}_{orig}"
            tmp.write_bytes(raw)
            out_name = f"ref_24fps_{uuid.uuid4().hex[:8]}.mp4"
            out_path = COMFY_INPUT / out_name
            subprocess.run([
                "ffmpeg", "-y", "-i", str(tmp), "-t", "5.0",
                "-vf", f"scale={gen_w}:{gen_h}:force_original_aspect_ratio=decrease,pad={gen_w}:{gen_h}:(ow-iw)/2:(oh-ih)/2,fps=24",
                "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-an", str(out_path),
            ], check=True)
            tmp.unlink(missing_ok=True)
            vids.append(out_name)
        elif key.startswith("ref_audio_"):
            dst = COMFY_INPUT / f"{uuid.uuid4().hex[:8]}_{orig}"
            dst.write_bytes(raw)
            auds.append(dst.name)

    wf = build_comfy_workflow(cfg, imgs, vids, auds)
    req = urllib.request.Request(
        f"{COMFY_URL}/prompt",
        data=json.dumps({"prompt": wf}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        prompt_id = json.loads(resp.read().decode())["prompt_id"]

    job_id = uuid.uuid4().hex[:10]
    mode = cfg.get("mode", "ref2va").lower()
    JOBS[job_id] = {"state": "running", "progress": 25, "message": "ComfyUI キューに投入しました"}
    threading.Thread(
        target=poll_job,
        args=(job_id, prompt_id, f"h3_{mode}", target_w, target_h, target_fps),
        daemon=True,
    ).start()
    return {"job_id": job_id, "prompt_id": prompt_id}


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
    if blend_item is None or not hasattr(blend_item, "read"):
        return JSONResponse({"error": "Missing blend_file in multipart form"}, status_code=400)

    raw_blend = await blend_item.read()
    if not raw_blend:
        return JSONResponse({"error": "Uploaded blend_file is empty"}, status_code=400)

    cfg_raw = form.get("config", "{}")
    try:
        cfg = json.loads(str(cfg_raw or "{}"))
    except json.JSONDecodeError as exc:
        return JSONResponse({"error": f"Invalid config JSON: {exc}"}, status_code=400)

    job_id = f"blend_{uuid.uuid4().hex[:10]}"
    job_dir = RENDER_ROOT / job_id
    out_dir = job_dir / "out"
    job_dir.mkdir(parents=True, exist_ok=True)
    blend_path = job_dir / "input.blend"
    blend_path.write_bytes(raw_blend)

    JOBS[job_id] = {
        "state": "running",
        "progress": 5,
        "message": f"Blender シーンを受信しました ({len(raw_blend) / 1024:.1f} KB)",
    }
    threading.Thread(
        target=run_blender_job,
        args=(job_id, blender_bin, blend_path, out_dir, cfg),
        daemon=True,
    ).start()
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def status(job_id: str, request: Request):
    denied = verify_auth(request)
    if denied:
        return denied
    return JOBS.get(job_id, {"state": "error", "error": "Unknown job_id"})


@app.get("/api/output/{filename}")
def get_output(filename: str, request: Request):
    denied = verify_auth(request)
    if denied:
        return denied
    target = COMFY_OUTPUT / Path(filename).name
    if not target.exists():
        return JSONResponse({"error": "Not found"}, status_code=404)
    return FileResponse(str(target), media_type="video/mp4", filename=target.name)


@app.get("/api/render_output/{job_id}/{filename}")
def get_render_output(job_id: str, filename: str, request: Request):
    denied = verify_auth(request)
    if denied:
        return denied
    target = RENDER_ROOT / Path(job_id).name / "out" / Path(filename).name
    if not target.is_file():
        return JSONResponse({"error": "Not found"}, status_code=404)
    mime, _ = mimetypes.guess_type(target.name)
    return FileResponse(str(target), media_type=mime or "application/octet-stream", filename=target.name)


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

