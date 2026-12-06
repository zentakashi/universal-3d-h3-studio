#!/usr/bin/env python3
"""
Scene-agnostic Headless Blender Cycles OptiX Renderer for Google Colab L4.
Executed as:
  blender --background <scene.blend> --python server/blender_render_optix.py -- [args]
"""

import argparse
import os
import sys

import bpy


def parse_args() -> argparse.Namespace:
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    p = argparse.ArgumentParser(description="Headless Blender Cycles OptiX Renderer")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--mode", choices=["still", "animation"], default="still")
    p.add_argument("--engine", choices=["CYCLES", "BLENDER_EEVEE_NEXT"], default="CYCLES")
    p.add_argument("--device", choices=["OPTIX", "CUDA", "CPU"], default="OPTIX")
    p.add_argument("--samples", type=int, default=128)
    p.add_argument("--width", type=int, default=0)
    p.add_argument("--height", type=int, default=0)
    p.add_argument("--fps", type=int, default=0)
    p.add_argument("--frame", type=int, default=-999999)
    p.add_argument("--frame-start", type=int, default=-999999)
    p.add_argument("--frame-end", type=int, default=-999999)
    p.add_argument("--file-format", choices=["PNG", "JPEG", "OPEN_EXR"], default="PNG")
    p.add_argument("--denoise", type=int, choices=[0, 1], default=1)
    p.add_argument("--camera", default="")
    return p.parse_args(argv)


def configure_cycles_device(scene: bpy.types.Scene, requested_device: str) -> str:
    if requested_device == "CPU":
        scene.cycles.device = "CPU"
        print("[RENDER] Cycles device forced to CPU", flush=True)
        return "CPU"

    order = ["OPTIX", "CUDA"] if requested_device == "OPTIX" else ["CUDA", "OPTIX"]
    prefs = bpy.context.preferences.addons["cycles"].preferences
    for backend in order:
        try:
            prefs.compute_device_type = backend
            prefs.get_devices()
            gpu_found = False
            for dev in prefs.devices:
                if dev.type == backend:
                    dev.use = True
                    gpu_found = True
                    print(f"[RENDER] Enabled GPU device: {dev.name} ({backend})", flush=True)
                else:
                    dev.use = False
            if gpu_found:
                scene.cycles.device = "GPU"
                return backend
        except Exception as exc:
            print(f"[RENDER] Backend {backend} unavailable: {exc}", flush=True)

    scene.cycles.device = "CPU"
    print("[RENDER] No compatible GPU found; falling back to CPU", flush=True)
    return "CPU"


def configure_engine(scene: bpy.types.Scene, args: argparse.Namespace) -> None:
    if args.engine == "BLENDER_EEVEE_NEXT":
        try:
            scene.render.engine = "BLENDER_EEVEE_NEXT"
        except Exception:
            scene.render.engine = "BLENDER_EEVEE"
        return

    scene.render.engine = "CYCLES"
    selected_backend = configure_cycles_device(scene, args.device)
    scene.cycles.samples = max(1, args.samples)
    scene.cycles.use_adaptive_sampling = True
    scene.cycles.adaptive_threshold = 0.015

    use_denoise = bool(args.denoise)
    scene.cycles.use_denoising = use_denoise
    if use_denoise:
        for denoiser in ("OPENIMAGEDENOISE", "OPTIX"):
            try:
                scene.cycles.denoiser = denoiser
                break
            except Exception:
                continue
        if hasattr(scene.cycles, "denoising_use_gpu"):
            scene.cycles.denoising_use_gpu = selected_backend in ("OPTIX", "CUDA")


def resolve_camera(scene: bpy.types.Scene, camera_name: str) -> None:
    if camera_name:
        cam_obj = bpy.data.objects.get(camera_name)
        if cam_obj is None or cam_obj.type != "CAMERA":
            raise RuntimeError(f"Requested camera not found: {camera_name}")
        scene.camera = cam_obj
    elif scene.camera is None:
        cam_obj = next((obj for obj in bpy.data.objects if obj.type == "CAMERA"), None)
        if cam_obj is None:
            raise RuntimeError("No camera found in .blend scene")
        scene.camera = cam_obj
    print(f"[RENDER] Active camera: {scene.camera.name}", flush=True)


def main() -> None:
    args = parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    scene = bpy.context.scene

    configure_engine(scene, args)
    resolve_camera(scene, args.camera)

    if args.width > 0 and args.height > 0:
        scene.render.resolution_x = args.width
        scene.render.resolution_y = args.height
        scene.render.resolution_percentage = 100

    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = args.file_format
    if args.file_format == "OPEN_EXR":
        scene.render.image_settings.color_depth = "32"

    scene.render.use_file_extension = True

    if args.mode == "still":
        if args.frame != -999999:
            scene.frame_set(args.frame)
        scene.render.filepath = os.path.join(args.out_dir, "render")
        print(
            f"[RENDER] Still frame={scene.frame_current} "
            f"res={scene.render.resolution_x}x{scene.render.resolution_y} "
            f"format={args.file_format}",
            flush=True,
        )
        bpy.ops.render.render(write_still=True)
    else:
        if args.frame_start != -999999:
            scene.frame_start = args.frame_start
        if args.frame_end != -999999:
            scene.frame_end = args.frame_end
        if args.fps > 0:
            scene.render.fps = args.fps
            scene.render.fps_base = 1.0
        scene.render.filepath = os.path.join(args.out_dir, "frame_####")
        print(
            f"[RENDER] Animation frames={scene.frame_start}..{scene.frame_end} "
            f"fps={scene.render.fps} res={scene.render.resolution_x}x{scene.render.resolution_y} "
            f"format={args.file_format}",
            flush=True,
        )
        bpy.ops.render.render(animation=True)

    print("[RENDER] Done", flush=True)


if __name__ == "__main__":
    main()
