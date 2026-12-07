#!/usr/bin/env python3
"""
Scene-agnostic Headless Blender Cycles OptiX Renderer for Google Colab L4.
Executed as:
  blender --background <scene.blend> --python server/blender_render_optix.py -- [args]
  blender --background --factory-startup --python server/blender_render_optix.py -- --import-model model.glb [args]

Web UI のステージで選んだカメラワーク（--camera-path の JSON）を、被写体のバウンディングボックスに
合わせてカメラのキーフレームへ変換して最終書き出しできます。
"""

import argparse
import json
import math
import os
import sys

import bpy
from mathutils import Matrix, Vector

# Web UI ステージのライティング・プリセット (frontend/studio.html の LIGHTS と同じ値)
STAGE_LIGHTS = {
    "nightNeon": {"sky": (0.03, 0.05, 0.11), "amb": (0.22, 0.26, 0.36), "kDir": (0.5, 0.8, 0.6), "kCol": (1.15, 0.72, 0.32), "fCol": (0.28, 0.72, 1.1)},
    "studio": {"sky": (0.12, 0.14, 0.18), "amb": (0.42, 0.44, 0.48), "kDir": (0.6, 0.9, 0.7), "kCol": (1.05, 1.02, 0.98), "fCol": (0.65, 0.76, 0.92)},
    "sunset": {"sky": (0.24, 0.15, 0.22), "amb": (0.38, 0.28, 0.34), "kDir": (-0.8, 0.35, 0.5), "kCol": (1.25, 0.62, 0.34), "fCol": (0.35, 0.42, 0.78)},
    "daylight": {"sky": (0.56, 0.72, 0.88), "amb": (0.62, 0.68, 0.75), "kDir": (0.5, 0.95, 0.4), "kCol": (1.15, 1.12, 1.04), "fCol": (0.65, 0.8, 0.98)},
}
STAGE_SPAN = 12.0  # ステージは被写体の最大辺を 12 に正規化し、XZ中央・底面 y=0 に置いている
STUDIO_FLOOR_NAME = "Studio_Floor"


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
    p.add_argument("--import-model", default="", help=".glb / .obj を空シーンへ読み込んで描画する")
    p.add_argument("--camera-path", default="", help="Web UI ステージのカメラワーク (JSON)")
    p.add_argument("--light", default="", help="ステージのライティング・プリセット名")
    return p.parse_args(argv)


def _y_up_to_z_up(v) -> Vector:
    """three.js / glTF (Y-up) の座標を Blender (Z-up) へ。glTF インポーターと同じ変換。"""
    return Vector((float(v[0]), -float(v[2]), float(v[1])))


def subject_bounds(scene: bpy.types.Scene) -> tuple[Vector, Vector]:
    """被写体（スタジオ床を除く可視メッシュ）のワールド座標バウンディングボックス。"""
    lo = Vector((math.inf, math.inf, math.inf))
    hi = Vector((-math.inf, -math.inf, -math.inf))
    found = False
    for obj in scene.objects:
        if obj.type != "MESH" or obj.name.startswith(STUDIO_FLOOR_NAME) or obj.hide_render:
            continue
        for corner in obj.bound_box:
            w = obj.matrix_world @ Vector(corner)
            lo = Vector((min(lo.x, w.x), min(lo.y, w.y), min(lo.z, w.z)))
            hi = Vector((max(hi.x, w.x), max(hi.y, w.y), max(hi.z, w.z)))
            found = True
    if not found:
        return Vector((-1.0, -1.0, 0.0)), Vector((1.0, 1.0, 2.0))
    return lo, hi


def _vertex_color_material(obj) -> None:
    """マテリアルの無いメッシュ（OBJ の頂点カラー等）に、頂点カラー付きの Principled BSDF を割り当てる。"""
    if obj.data.materials and any(m is not None for m in obj.data.materials):
        return
    mat = bpy.data.materials.new(f"{obj.name}_Mat")
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    attrs = getattr(obj.data, "color_attributes", None)
    if bsdf is not None and attrs is not None and len(attrs) > 0:
        attr_node = mat.node_tree.nodes.new("ShaderNodeVertexColor")
        attr_node.layer_name = attrs[0].name
        mat.node_tree.links.new(attr_node.outputs["Color"], bsdf.inputs["Base Color"])
    if bsdf is not None and "Roughness" in bsdf.inputs:
        bsdf.inputs["Roughness"].default_value = 0.45
    obj.data.materials.append(mat)


def import_model_into_empty_scene(scene: bpy.types.Scene, model_path: str) -> None:
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    ext = os.path.splitext(model_path)[1].lower()
    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=model_path)
    elif ext == ".obj":
        if hasattr(bpy.ops.wm, "obj_import"):
            bpy.ops.wm.obj_import(filepath=model_path)
        else:
            bpy.ops.import_scene.obj(filepath=model_path)
    else:
        raise RuntimeError(f"Unsupported model format: {ext}")
    for obj in scene.objects:
        if obj.type == "MESH":
            _vertex_color_material(obj)
    print(f"[RENDER] Imported model: {os.path.basename(model_path)}", flush=True)


def setup_studio_environment(scene: bpy.types.Scene, light_name: str, add_floor: bool) -> None:
    """ステージのライティング・プリセットに近いワールド色・キー/フィルライト・床を用意する。"""
    preset = STAGE_LIGHTS.get(light_name) or STAGE_LIGHTS["studio"]
    lo, hi = subject_bounds(scene)
    span = max(hi.x - lo.x, hi.y - lo.y, hi.z - lo.z, 1e-3)
    center = (lo + hi) * 0.5

    world = scene.world or bpy.data.worlds.new("Studio_World")
    scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    bg = nt.nodes.get("Background")
    out = nt.nodes.get("World Output")
    if bg is not None and out is not None:
        # カメラから見える背景はステージの空色、物体を照らす環境光はステージの ambient 色にする
        sky, amb = preset["sky"], preset["amb"]
        bg.inputs["Color"].default_value = (amb[0], amb[1], amb[2], 1.0)
        bg.inputs["Strength"].default_value = 0.6
        bg_cam = nt.nodes.new("ShaderNodeBackground")
        bg_cam.inputs["Color"].default_value = (sky[0], sky[1], sky[2], 1.0)
        bg_cam.inputs["Strength"].default_value = 1.0
        light_path = nt.nodes.new("ShaderNodeLightPath")
        mix = nt.nodes.new("ShaderNodeMixShader")
        nt.links.new(light_path.outputs["Is Camera Ray"], mix.inputs["Fac"])
        nt.links.new(bg.outputs["Background"], mix.inputs[1])
        nt.links.new(bg_cam.outputs["Background"], mix.inputs[2])
        nt.links.new(mix.outputs["Shader"], out.inputs["Surface"])

    def _add_sun(name: str, direction, color, strength: float) -> None:
        data = bpy.data.lights.new(name, type="SUN")
        peak = max(color) or 1.0
        data.color = tuple(min(1.0, c / peak) for c in color)
        data.energy = strength * peak
        data.angle = math.radians(3.0)
        obj = bpy.data.objects.new(name, data)
        scene.collection.objects.link(obj)
        obj.rotation_euler = _y_up_to_z_up(direction).normalized().to_track_quat("Z", "Y").to_euler()

    kd = preset["kDir"]
    _add_sun("Studio_Key", kd, preset["kCol"], 3.0)
    _add_sun("Studio_Fill", (-kd[0], kd[1] * 0.6, -kd[2]), preset["fCol"], 0.9)

    if add_floor:
        bpy.ops.mesh.primitive_plane_add(size=span * 8.0, location=(center.x, center.y, lo.z - span * 0.002))
        floor = bpy.context.active_object
        floor.name = STUDIO_FLOOR_NAME
        mat = bpy.data.materials.new("Studio_Floor_Mat")
        mat.use_nodes = True
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf is not None:
            bsdf.inputs["Base Color"].default_value = (0.08, 0.1, 0.14, 1.0)
            bsdf.inputs["Roughness"].default_value = 0.6
        floor.data.materials.append(mat)


def _look_rotation(pos: Vector, tgt: Vector, up: Vector, prev_euler=None):
    fwd = (tgt - pos)
    if fwd.length < 1e-9:
        fwd = Vector((0.0, 1.0, 0.0))
    fwd.normalize()
    right = fwd.cross(up)
    if right.length < 1e-6:
        right = fwd.cross(Vector((0.0, 0.0, 1.0)) if abs(fwd.z) < 0.99 else Vector((0.0, 1.0, 0.0)))
    right.normalize()
    true_up = right.cross(fwd)
    rot = Matrix((
        (right.x, true_up.x, -fwd.x),
        (right.y, true_up.y, -fwd.y),
        (right.z, true_up.z, -fwd.z),
    ))
    return rot.to_euler("XYZ", prev_euler) if prev_euler is not None else rot.to_euler("XYZ")


def apply_camera_path(scene: bpy.types.Scene, path_file: str) -> int:
    """ステージのカメラワーク（ステージ座標 / Y-up）を被写体サイズに合わせてキーフレーム化する。"""
    with open(path_file, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    frames = data.get("frames") or []
    if len(frames) < 1:
        raise RuntimeError("camera path has no frames")

    lo, hi = subject_bounds(scene)
    span = max(hi.x - lo.x, hi.y - lo.y, hi.z - lo.z, 1e-3)
    scale = span / STAGE_SPAN
    base = Vector(((lo.x + hi.x) * 0.5, (lo.y + hi.y) * 0.5, lo.z))

    cam_data = bpy.data.cameras.new("Studio_PathCam")
    cam_data.sensor_fit = "VERTICAL"  # three.js の fov は縦画角
    cam_data.clip_start = max(1e-4, span * 0.001)
    cam_data.clip_end = max(1000.0, span * 50.0)
    cam_obj = bpy.data.objects.new("Studio_PathCam", cam_data)
    scene.collection.objects.link(cam_obj)
    scene.camera = cam_obj

    try:  # 毎フレームのキーを直線補間にする (このプロセス内だけの設定)
        bpy.context.preferences.edit.keyframe_new_interpolation_type = "LINEAR"
    except Exception:
        pass
    prev = None
    for i, fr in enumerate(frames):
        frame_no = i + 1
        pos = base + _y_up_to_z_up(fr["pos"]) * scale
        tgt = base + _y_up_to_z_up(fr["tgt"]) * scale
        up = _y_up_to_z_up(fr.get("up") or (0.0, 1.0, 0.0))
        cam_obj.location = pos
        prev = _look_rotation(pos, tgt, up, prev)
        cam_obj.rotation_euler = prev
        cam_data.angle_y = math.radians(max(5.0, min(120.0, float(fr.get("fov", 46.0)))))
        cam_obj.keyframe_insert("location", frame=frame_no)
        cam_obj.keyframe_insert("rotation_euler", frame=frame_no)
        cam_data.keyframe_insert("lens", frame=frame_no)

    for owner in (cam_obj, cam_data):
        anim = owner.animation_data
        action = anim.action if anim else None
        fcurves = getattr(action, "fcurves", None) if action else None
        if fcurves:
            for fc in fcurves:
                for kp in fc.keyframe_points:
                    kp.interpolation = "LINEAR"

    scene.frame_start = 1
    scene.frame_end = len(frames)
    print(
        f"[RENDER] Camera path '{data.get('preset', 'custom')}' applied: {len(frames)} keyframes "
        f"(subject span={span:.3f})",
        flush=True,
    )
    return len(frames)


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

    if args.import_model:
        import_model_into_empty_scene(scene, args.import_model)
        setup_studio_environment(scene, args.light, add_floor=True)
    elif args.light:
        setup_studio_environment(scene, args.light, add_floor=False)

    configure_engine(scene, args)
    if args.camera_path:
        apply_camera_path(scene, args.camera_path)
        print(f"[RENDER] Active camera: {scene.camera.name}", flush=True)
    else:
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
        elif args.camera_path:
            scene.frame_set(scene.frame_start)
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
