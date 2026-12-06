#!/usr/bin/env python3
"""Headless Blender 5.3 GLB Studio Integrator & Cycles OptiX Renderer.

Imports a Hunyuan3D-2mv / generic .glb model, normalizes scale (1.26 m) and
grounding (Z=0), applies Pixar AgX 5-point studio lighting + shadow catcher,
keyframes a seamless 360-degree turntable, packs textures into `.blend`,
renders 6 turnaround views + `turnaround_sheet.png`, and optionally outputs an
H.264 MP4 turntable video.
"""

import argparse
import math
import os
import shutil
import sys
import tempfile
import time

import bmesh
import bpy
import numpy as np
from mathutils import Vector

TARGET_HEIGHT_M = 1.26


def clear_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def get_or_create_collection(name, parent=None):
    if name in bpy.data.collections:
        return bpy.data.collections[name]
    col = bpy.data.collections.new(name)
    if parent is None:
        bpy.context.scene.collection.children.link(col)
    else:
        parent.children.link(col)
    return col


def ensure_node_tree(entity):
    if getattr(entity, "node_tree", None) is None and hasattr(entity, "use_nodes"):
        entity.use_nodes = True
    return entity.node_tree


def compute_world_bbox(mesh_objects):
    min_v = Vector((float("inf"), float("inf"), float("inf")))
    max_v = Vector((float("-inf"), float("-inf"), float("-inf")))
    for obj in mesh_objects:
        if obj.type != "MESH":
            continue
        for corner in obj.bound_box:
            wc = obj.matrix_world @ Vector(corner)
            min_v.x = min(min_v.x, wc.x)
            min_v.y = min(min_v.y, wc.y)
            min_v.z = min(min_v.z, wc.z)
            max_v.x = max(max_v.x, wc.x)
            max_v.y = max(max_v.y, wc.y)
            max_v.z = max(max_v.z, wc.z)
    return min_v, max_v


def clean_mesh_object(obj):
    if obj.type != "MESH" or obj.data is None:
        return
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=0.0001)
    for f in bm.faces:
        f.smooth = True
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()


def upgrade_imported_materials(mesh_objects):
    """Preserve painted GLB textures while tuning AgX Pixar roughness & sheen."""
    processed = set()
    for obj in mesh_objects:
        if obj.type != "MESH" or not obj.data:
            continue
        for slot in obj.material_slots:
            mat = slot.material
            if not mat or mat.name in processed:
                continue
            processed.add(mat.name)
            nt = ensure_node_tree(mat)
            if not nt:
                continue
            nodes = nt.nodes
            links = nt.links
            bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
            if not bsdf:
                continue
            if "Specular IOR Level" in bsdf.inputs:
                bsdf.inputs["Specular IOR Level"].default_value = 0.36
            if "Sheen Weight" in bsdf.inputs:
                bsdf.inputs["Sheen Weight"].default_value = 0.22
            if "Sheen Roughness" in bsdf.inputs:
                bsdf.inputs["Sheen Roughness"].default_value = 0.58

            rough_in = bsdf.inputs.get("Roughness")
            if rough_in is not None:
                if rough_in.is_linked:
                    src = rough_in.links[0].from_socket
                    if src.node.type != "MAP_RANGE":
                        links.remove(rough_in.links[0])
                        mr = nodes.new("ShaderNodeMapRange")
                        mr.location = (bsdf.location.x - 240, bsdf.location.y - 120)
                        mr.clamp = True
                        mr.inputs["From Min"].default_value = 0.0
                        mr.inputs["From Max"].default_value = 1.0
                        mr.inputs["To Min"].default_value = 0.36
                        mr.inputs["To Max"].default_value = 0.88
                        links.new(src, mr.inputs["Value"])
                        links.new(mr.outputs["Result"], rough_in)
                else:
                    rough_in.default_value = max(0.38, min(0.85, float(rough_in.default_value)))


def import_and_normalize_glb(glb_path, yaw_deg=0.0):
    col_char = get_or_create_collection("Character_V5")
    before = set(bpy.data.objects.keys())
    bpy.ops.import_scene.gltf(filepath=glb_path)
    after = set(bpy.data.objects.keys())
    imported = [bpy.data.objects[name] for name in sorted(after - before)]
    mesh_objects = [o for o in imported if o.type == "MESH"]
    if not mesh_objects:
        raise RuntimeError(f"No mesh objects found after importing {glb_path}")

    for obj in imported:
        for col in list(obj.users_collection):
            col.objects.unlink(obj)
        col_char.objects.link(obj)

    for mobj in mesh_objects:
        clean_mesh_object(mobj)
    upgrade_imported_materials(mesh_objects)

    turntable_root = bpy.data.objects.new("V5_Turntable_Root", None)
    turntable_root.empty_display_type = "PLAIN_AXES"
    turntable_root.empty_display_size = 0.25
    col_char.objects.link(turntable_root)

    holder = bpy.data.objects.new("V5_Character_Holder", None)
    holder.empty_display_type = "ARROWS"
    holder.empty_display_size = 0.18
    col_char.objects.link(holder)
    holder.parent = turntable_root

    top_imported = [o for o in imported if o.parent not in imported]
    for obj in top_imported:
        mw = obj.matrix_world.copy()
        obj.parent = holder
        obj.matrix_parent_inverse = holder.matrix_world.inverted()
        obj.matrix_world = mw

    bpy.context.view_layer.update()
    holder.rotation_mode = "XYZ"
    holder.rotation_euler = (0.0, 0.0, math.radians(yaw_deg))
    bpy.context.view_layer.update()

    min_v, max_v = compute_world_bbox(mesh_objects)
    raw_h = max(1e-4, max_v.z - min_v.z)
    scale_f = TARGET_HEIGHT_M / raw_h
    holder.scale = (scale_f, scale_f, scale_f)
    bpy.context.view_layer.update()

    min_v2, max_v2 = compute_world_bbox(mesh_objects)
    cx = 0.5 * (min_v2.x + max_v2.x)
    cy = 0.5 * (min_v2.y + max_v2.y)
    holder.location = Vector((-cx, -cy, -min_v2.z))
    bpy.context.view_layer.update()
    return turntable_root


def setup_turntable_animation(turntable_root, video_frames=60, fps=24):
    scene = bpy.context.scene
    scene.frame_start = 1
    scene.frame_end = video_frames
    scene.render.fps = fps

    turntable_root.rotation_mode = "XYZ"
    turntable_root.rotation_euler = (0.0, 0.0, 0.0)
    turntable_root.keyframe_insert(data_path="rotation_euler", index=2, frame=1)
    turntable_root.rotation_euler = (0.0, 0.0, 2.0 * math.pi)
    turntable_root.keyframe_insert(data_path="rotation_euler", index=2, frame=video_frames + 1)

    if turntable_root.animation_data and turntable_root.animation_data.action:
        action = turntable_root.animation_data.action
        fcurves = getattr(action, "fcurves", None)
        if fcurves is None and hasattr(action, "layers"):
            for layer in action.layers:
                for strip in layer.strips:
                    for cb in getattr(strip, "channelbags", []):
                        for fc in cb.fcurves:
                            for kp in fc.keyframe_points:
                                kp.interpolation = "LINEAR"
        elif fcurves is not None:
            for fc in fcurves:
                for kp in fc.keyframe_points:
                    kp.interpolation = "LINEAR"
    scene.frame_set(1)


def make_principled_material(name, base_color=(0.8, 0.8, 0.8, 1.0), roughness=0.5):
    mat = bpy.data.materials.new(name=name)
    nt = ensure_node_tree(mat)
    bsdf = nt.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = base_color
        bsdf.inputs["Roughness"].default_value = roughness
    return mat


def point_camera(cam_obj, loc, target, lens=75.0):
    cam_obj.location = Vector(loc)
    cam_obj.data.lens = lens
    cam_obj.rotation_euler = (Vector(target) - Vector(loc)).to_track_quat("-Z", "Y").to_euler()


def setup_render_engine(samples=64, backend="AUTO", res_x=900, res_y=1200):
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.samples = samples
    scene.cycles.use_denoising = True
    scene.cycles.denoiser = "OPENIMAGEDENOISE"
    scene.cycles.use_adaptive_sampling = True
    scene.cycles.adaptive_threshold = 0.015
    scene.cycles.max_bounces = 8

    order = ["OPTIX", "CUDA", "METAL"] if backend == "AUTO" else [backend]
    selected_backend = "CPU"
    if backend != "CPU":
        try:
            prefs = bpy.context.preferences.addons["cycles"].preferences
            for candidate in order:
                try:
                    prefs.compute_device_type = candidate
                    prefs.get_devices()
                    devs = [d for d in prefs.devices if d.type == candidate]
                    if devs:
                        for d in prefs.devices:
                            d.use = d.type == candidate
                        selected_backend = candidate
                        break
                except Exception:
                    continue
        except Exception:
            selected_backend = "CPU"

    scene.cycles.device = "GPU" if selected_backend in ("OPTIX", "CUDA", "METAL") else "CPU"
    if hasattr(scene.cycles, "denoising_use_gpu"):
        scene.cycles.denoising_use_gpu = selected_backend in ("OPTIX", "CUDA")

    scene.render.resolution_x = res_x
    scene.render.resolution_y = res_y
    scene.render.resolution_percentage = 100
    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = "PNG"

    try:
        scene.view_settings.view_transform = "AgX"
        for look in ("AgX - Medium High Contrast", "AgX - High Contrast", "AgX - Punchy"):
            try:
                scene.view_settings.look = look
                break
            except Exception:
                continue
    except Exception:
        pass
    scene.view_settings.exposure = -0.18
    print(f"[BLENDER_V5] Cycles Backend: {selected_backend} | Device: {scene.cycles.device}", flush=True)


def setup_studio():
    col_studio = get_or_create_collection("Studio_V5")
    world = bpy.data.worlds.new("Studio_World_V5")
    bpy.context.scene.world = world
    nt = ensure_node_tree(world)
    nodes = nt.nodes
    links = nt.links
    nodes.clear()

    out = nodes.new("ShaderNodeOutputWorld")
    lp = nodes.new("ShaderNodeLightPath")
    bg_light = nodes.new("ShaderNodeBackground")
    bg_light.inputs["Color"].default_value = (0.94, 0.95, 0.97, 1.0)
    bg_light.inputs["Strength"].default_value = 0.24
    bg_cam = nodes.new("ShaderNodeBackground")
    bg_cam.inputs["Color"].default_value = (0.985, 0.988, 0.995, 1.0)
    bg_cam.inputs["Strength"].default_value = 4.6
    mix = nodes.new("ShaderNodeMixShader")
    links.new(lp.outputs["Is Camera Ray"], mix.inputs["Fac"])
    links.new(bg_light.outputs["Background"], mix.inputs[1])
    links.new(bg_cam.outputs["Background"], mix.inputs[2])
    links.new(mix.outputs["Shader"], out.inputs["Surface"])

    bm_fl = bmesh.new()
    bmesh.ops.create_grid(bm_fl, x_segments=2, y_segments=2, size=8.0)
    me_fl = bpy.data.meshes.new("Studio_Floor_Mesh")
    bm_fl.to_mesh(me_fl)
    bm_fl.free()
    me_fl.materials.append(make_principled_material("Mat_Studio_Floor_V5", (0.92, 0.92, 0.93, 1.0), 0.92))
    floor_obj = bpy.data.objects.new("Studio_Floor", me_fl)
    col_studio.objects.link(floor_obj)
    floor_obj.location = (0.0, 0.0, -0.0005)
    floor_obj.is_shadow_catcher = True

    def _add_area(name, loc, target, energy, sx, sy, color=(1.0, 1.0, 1.0)):
        ldata = bpy.data.lights.new(name=name, type="AREA")
        ldata.energy = energy
        ldata.shape = "RECTANGLE"
        ldata.size = sx
        ldata.size_y = sy
        ldata.color = color
        lobj = bpy.data.objects.new(name=name, object_data=ldata)
        col_studio.objects.link(lobj)
        lobj.location = Vector(loc)
        lobj.rotation_euler = (Vector(target) - Vector(loc)).to_track_quat("-Z", "Y").to_euler()

    center_target = (0.0, 0.0, 0.68)
    _add_area("Light_Key", (-1.75, -2.35, 1.95), center_target, 220.0, 1.35, 1.35, (1.0, 0.96, 0.91))
    _add_area("Light_Fill", (2.15, -1.90, 1.35), center_target, 68.0, 1.80, 1.60, (0.92, 0.96, 1.0))
    _add_area("Light_Rim_Hair", (0.95, 2.05, 1.95), (0.0, 0.0, 1.02), 240.0, 1.40, 1.10, (1.0, 0.95, 0.88))
    _add_area("Light_Rim_SideL", (-1.35, 1.85, 1.75), (0.0, 0.0, 0.90), 140.0, 1.20, 1.00, (0.97, 0.98, 1.0))
    _add_area("Light_TopHair", (-0.15, -0.75, 2.55), (0.0, 0.0, 1.08), 75.0, 1.15, 1.15, (1.0, 0.98, 0.96))

    cam_data = bpy.data.cameras.new("Main_Camera")
    cam_data.lens = 75.0
    cam_obj = bpy.data.objects.new("Main_Camera", cam_data)
    col_studio.objects.link(cam_obj)
    bpy.context.scene.camera = cam_obj
    point_camera(cam_obj, (-1.25, -2.75, 0.78), (0.0, 0.0, 0.63), lens=75.0)
    return cam_obj


def _load_rgba_array(path):
    img = bpy.data.images.load(path, check_existing=False)
    try:
        w, h = img.size[0], img.size[1]
        arr = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(arr)
        return arr.reshape((h, w, 4))
    finally:
        bpy.data.images.remove(img)


def _save_rgba_array(arr, out_path):
    h, w, _ = arr.shape
    out_img = bpy.data.images.new("Tmp_Compose", width=w, height=h, alpha=True, float_buffer=False)
    try:
        out_img.pixels.foreach_set(np.clip(arr, 0.0, 1.0).ravel())
        out_img.filepath_raw = out_path
        out_img.file_format = "PNG"
        out_img.save()
    finally:
        bpy.data.images.remove(out_img)


def stitch_turnaround_sheet(rendered_paths, out_path):
    imgs = [_load_rgba_array(rendered_paths[k]) for k in ("front", "side_l", "back")]
    target_h = imgs[0].shape[0]
    total_w = sum(im.shape[1] for im in imgs)
    sheet = np.zeros((target_h, total_w, 4), dtype=np.float32)
    x_off = 0
    for im in imgs:
        w = im.shape[1]
        sheet[:, x_off : x_off + w, :] = im
        x_off += w
    _save_rgba_array(sheet, out_path)
    return out_path


def render_stills(cam_obj, out_dir, samples=64, fast_dims=False):
    os.makedirs(out_dir, exist_ok=True)
    scene = bpy.context.scene
    scene.frame_set(1)
    scene.cycles.samples = samples
    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = "PNG"

    views = (
        [
            ("front", (0.0, -3.05, 0.66), (0.0, 0.0, 0.63), 75.0, 320, 420),
            ("side_l", (3.05, 0.0, 0.66), (0.0, 0.0, 0.63), 75.0, 300, 420),
            ("back", (0.0, 3.05, 0.66), (0.0, 0.0, 0.63), 75.0, 320, 420),
            ("face_closeup", (0.0, -1.04, 1.02), (0.0, 0.0, 1.00), 85.0, 360, 360),
            ("side_face", (1.04, 0.0, 1.02), (0.0, 0.0, 1.00), 85.0, 320, 320),
            ("hero_3q", (-1.25, -2.75, 0.78), (0.0, 0.0, 0.63), 75.0, 360, 450),
        ]
        if fast_dims
        else [
            ("front", (0.0, -3.05, 0.66), (0.0, 0.0, 0.63), 75.0, 900, 1200),
            ("side_l", (3.05, 0.0, 0.66), (0.0, 0.0, 0.63), 75.0, 820, 1200),
            ("back", (0.0, 3.05, 0.66), (0.0, 0.0, 0.63), 75.0, 900, 1200),
            ("face_closeup", (0.0, -1.04, 1.02), (0.0, 0.0, 1.00), 85.0, 1080, 1080),
            ("side_face", (1.04, 0.0, 1.02), (0.0, 0.0, 1.00), 85.0, 900, 900),
            ("hero_3q", (-1.25, -2.75, 0.78), (0.0, 0.0, 0.63), 75.0, 1080, 1350),
        ]
    )

    rendered = {}
    for name, loc, target, lens, rx, ry in views:
        point_camera(cam_obj, loc, target, lens=lens)
        scene.render.resolution_x = rx
        scene.render.resolution_y = ry
        path = os.path.join(out_dir, f"{name}.png")
        scene.render.filepath = path
        bpy.ops.render.render(write_still=True)
        rendered[name] = path

    rendered["turnaround_sheet"] = stitch_turnaround_sheet(
        rendered, os.path.join(out_dir, "turnaround_sheet.png")
    )
    point_camera(cam_obj, (-1.25, -2.75, 0.78), (0.0, 0.0, 0.63), lens=75.0)
    return rendered


def render_turntable_video(cam_obj, out_path, samples=32, video_frames=60, res_x=960, res_y=1200):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    scene = bpy.context.scene
    point_camera(cam_obj, (-0.45, -2.95, 0.72), (0.0, 0.0, 0.63), lens=75.0)
    scene.render.resolution_x = res_x
    scene.render.resolution_y = res_y
    scene.cycles.samples = samples
    scene.frame_start = 1
    scene.frame_end = video_frames
    scene.render.fps = 24

    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "VIDEO"
    scene.render.image_settings.file_format = "FFMPEG"
    scene.render.ffmpeg.format = "MPEG4"
    scene.render.ffmpeg.codec = "H264"
    scene.render.ffmpeg.constant_rate_factor = "MEDIUM"
    scene.render.filepath = out_path
    bpy.ops.render.render(animation=True)

    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = "PNG"
    scene.frame_set(1)
    return out_path


def _create_dummy_glb(glb_path):
    clear_scene()
    col = get_or_create_collection("Smoke_Proxy")
    bm = bmesh.new()
    bmesh.ops.create_uvsphere(bm, u_segments=24, v_segments=16, radius=0.45)
    for v in bm.verts:
        v.co.z = v.co.z * 1.45 + 0.65
    mesh = bpy.data.meshes.new("Smoke_Char_Mesh")
    bm.to_mesh(mesh)
    bm.free()
    mesh.materials.append(make_principled_material("Smoke_Mat", (0.22, 0.45, 0.85, 1.0), 0.55))
    obj = bpy.data.objects.new("Smoke_Char", mesh)
    col.objects.link(obj)
    bpy.ops.export_scene.gltf(filepath=glb_path, export_format="GLB")
    clear_scene()


def run_pipeline(args):
    t0 = time.time()
    clear_scene()
    turntable_root = import_and_normalize_glb(args.glb, yaw_deg=args.yaw_deg)
    setup_turntable_animation(turntable_root, video_frames=args.video_frames, fps=24)
    setup_render_engine(samples=args.samples, backend=args.backend)
    cam_obj = setup_studio()

    if args.out_blend:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_blend)), exist_ok=True)
        try:
            bpy.ops.file.pack_all()
        except Exception as exc:
            print(f"[BLENDER_V5] Warning pack_all: {exc}")
        bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(args.out_blend))

    rendered = render_stills(cam_obj, args.out_dir, samples=args.samples, fast_dims=args.smoke_test)
    if args.render_video:
        mp4_path = os.path.join(args.out_dir, "turntable.mp4")
        vrx, vry = (360, 450) if args.smoke_test else (960, 1200)
        render_turntable_video(
            cam_obj,
            mp4_path,
            samples=args.video_samples,
            video_frames=args.video_frames,
            res_x=vrx,
            res_y=vry,
        )
        rendered["video"] = mp4_path

    print(f"[BLENDER_V5] DONE in {time.time() - t0:.1f}s -> {args.out_dir}", flush=True)
    return rendered


def run_smoke_test(args):
    tmp_dir = tempfile.mkdtemp(prefix="u3d_v5_smoke_")
    try:
        dummy_glb = os.path.join(tmp_dir, "dummy.glb")
        _create_dummy_glb(dummy_glb)
        args.glb = dummy_glb
        args.out_blend = os.path.join(tmp_dir, "scene_v5.blend")
        args.out_dir = os.path.join(tmp_dir, "out")
        args.samples = 8
        args.video_samples = 4
        args.video_frames = 4
        args.render_video = True
        outputs = run_pipeline(args)
        for k in ("front", "side_l", "back", "turnaround_sheet", "video"):
            p = outputs.get(k)
            if not p or not os.path.isfile(p) or os.path.getsize(p) == 0:
                raise RuntimeError(f"Smoke test missing {k}: {p}")
        print("[BLENDER_V5] SMOKE_TEST_OK", sorted(outputs.keys()), flush=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    p = argparse.ArgumentParser(description="Integrate GLB into Blender 5.3 Studio")
    p.add_argument("--glb", default="")
    p.add_argument("--out-blend", default="")
    p.add_argument("--out-dir", default=".")
    p.add_argument("--samples", type=int, default=64)
    p.add_argument("--video-samples", type=int, default=32)
    p.add_argument("--video-frames", type=int, default=60)
    p.add_argument("--render-video", action="store_true")
    p.add_argument("--yaw-deg", type=float, default=0.0)
    p.add_argument("--backend", choices=["AUTO", "OPTIX", "CUDA", "METAL", "CPU"], default="AUTO")
    p.add_argument("--smoke-test", action="store_true")
    return p.parse_args(argv)


if __name__ == "__main__":
    cli_args = parse_args()
    if cli_args.smoke_test:
        run_smoke_test(cli_args)
    else:
        if not cli_args.glb:
            raise SystemExit("--glb is required unless --smoke-test is set.")
        run_pipeline(cli_args)
