#!/usr/bin/env python3
"""
Hunyuan3D-2mv (+ Hunyuan3D-Paint) Subprocess Worker for Google Colab L4.

Features:
  - Accepts either a single 3-view turnaround sheet (`--sheet`, auto-splits into
    front / left / back with sneaker-safe border-floodfill RGBA cutouts) OR
    individual view paths (`--front`, `--left`, `--right`, `--back`).
  - Automatically picks multi-view `tencent/Hunyuan3D-2mv` when >=2 views are
    supplied, or `tencent/Hunyuan3D-2` when only `--front` is supplied.
  - Explicitly frees VRAM between ShapeGen and Paint stages so 24GB L4 stays safe.
  - Supports `--slice-only` to validate turnaround sheet slicing without CUDA.
"""

import argparse
import gc
import os
import sys
from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image

OUT_SIZE = 1024
TARGET_HEIGHT_RATIO = 0.86


def _compute_centered_grad(arr: np.ndarray) -> np.ndarray:
    gx = np.zeros(arr.shape[:2], dtype=np.float32)
    gy = np.zeros(arr.shape[:2], dtype=np.float32)
    gx[:, 1:-1] = 0.5 * np.abs(arr[:, 2:, :] - arr[:, :-2, :]).max(axis=2)
    gy[1:-1, :] = 0.5 * np.abs(arr[2:, :, :] - arr[:-2, :, :]).max(axis=2)
    return np.maximum(gx, gy)


def _detect_three_segments(arr: np.ndarray) -> list[tuple[int, int]]:
    gx = np.abs(np.diff(arr, axis=1, prepend=arr[:, :1, :])).max(axis=2)
    gy = np.abs(np.diff(arr, axis=0, prepend=arr[:1, :, :])).max(axis=2)
    grad = np.maximum(gx, gy)
    col_hits = (grad > 6.5).sum(axis=0)
    active = col_hits > 3

    segs = []
    in_seg = False
    start = 0
    for x, flag in enumerate(active):
        if flag and not in_seg:
            start = x
            in_seg = True
        elif not flag and in_seg:
            if x - 1 - start >= max(40, arr.shape[1] // 20):
                segs.append((start, x - 1))
            in_seg = False
    if in_seg and len(active) - 1 - start >= max(40, arr.shape[1] // 20):
        segs.append((start, len(active) - 1))

    w = arr.shape[1]
    if len(segs) != 3:
        # Clean thirds fallback for tightly packed or stylized turnaround sheets
        t1 = w // 3
        t2 = (2 * w) // 3
        return [(0, t1), (t1, t2), (t2, w)]

    m01 = (segs[0][1] + segs[1][0]) // 2
    m12 = (segs[1][1] + segs[2][0]) // 2
    return [(0, m01), (m01, m12), (m12, w)]


def _fit_smooth_background(crop: np.ndarray) -> np.ndarray:
    h, w, _ = crop.shape
    border_mask = np.zeros((h, w), dtype=bool)
    border_mask[: min(16, h), :] = True
    border_mask[max(0, h - 12) :, :] = True
    border_mask[:, : min(14, w)] = True
    border_mask[:, max(0, w - 14) :] = True

    ys, xs = np.where(border_mask)
    xn = (xs / max(1, w - 1)) * 2.0 - 1.0
    yn = (ys / max(1, h - 1)) * 2.0 - 1.0
    design = np.column_stack([np.ones_like(xn), xn, yn, xn * xn, xn * yn, yn * yn])

    yy, xx = np.mgrid[0:h, 0:w]
    xxn = (xx / max(1, w - 1)) * 2.0 - 1.0
    yyn = (yy / max(1, h - 1)) * 2.0 - 1.0
    full_design = np.stack(
        [np.ones_like(xxn), xxn, yyn, xxn * xxn, xxn * yyn, yyn * yyn], axis=-1
    )

    bg = np.empty_like(crop, dtype=np.float32)
    for c in range(3):
        vals = crop[ys, xs, c]
        coef, _, _, _ = np.linalg.lstsq(design, vals, rcond=None)
        bg[:, :, c] = np.tensordot(full_design, coef, axes=([2], [0]))
    return np.clip(bg, 0.0, 255.0)


def _dilate_bool(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    out = mask.copy()
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dx == 0 and dy == 0:
                continue
            shifted = np.roll(np.roll(mask, dy, axis=0), dx, axis=1)
            if dy > 0:
                shifted[:dy, :] = False
            elif dy < 0:
                shifted[dy:, :] = False
            if dx > 0:
                shifted[:, :dx] = False
            elif dx < 0:
                shifted[:, dx:] = False
            out |= shifted
    return out


def _erode_bool(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    return ~_dilate_bool(~mask, radius=radius)


def _extract_foreground_mask(crop: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    h, w, _ = crop.shape
    bg = _fit_smooth_background(crop)
    diff = np.linalg.norm(crop - bg, axis=2)
    luma = crop.mean(axis=2)
    bg_luma = bg.mean(axis=2)
    chroma = crop.max(axis=2) - crop.min(axis=2)
    grad = _compute_centered_grad(crop)

    yy = np.arange(h)[:, None]
    floor_zone = yy > int(h * 0.87)
    is_floor_shadow = (
        floor_zone
        & (chroma < 8.5)
        & (grad < 6.8)
        & (luma < bg_luma + 12.0)
        & (luma > bg_luma - 55.0)
    )

    is_flat_neutral = (chroma < 7.5) & (grad < 4.5) & (luma > 212.0)
    barrier = (
        ((grad > 6.8) | (chroma > 12.0) | (luma < bg_luma - 24.0))
        & (~is_floor_shadow)
        & (~is_flat_neutral)
    )
    traversable = (~barrier) & ((diff < 24.0) | is_floor_shadow | is_flat_neutral)

    visited = np.zeros((h, w), dtype=bool)
    q = deque()
    for x in range(w):
        if traversable[0, x]:
            visited[0, x] = True
            q.append((0, x))
        if traversable[h - 1, x]:
            visited[h - 1, x] = True
            q.append((h - 1, x))
    for y in range(1, h - 1):
        if traversable[y, 0]:
            visited[y, 0] = True
            q.append((y, 0))
        if traversable[y, w - 1]:
            visited[y, w - 1] = True
            q.append((y, w - 1))

    while q:
        cy, cx = q.popleft()
        if cy > 0 and not visited[cy - 1, cx] and traversable[cy - 1, cx]:
            visited[cy - 1, cx] = True
            q.append((cy - 1, cx))
        if cy + 1 < h and not visited[cy + 1, cx] and traversable[cy + 1, cx]:
            visited[cy + 1, cx] = True
            q.append((cy + 1, cx))
        if cx > 0 and not visited[cy, cx - 1] and traversable[cy, cx - 1]:
            visited[cy, cx - 1] = True
            q.append((cy, cx - 1))
        if cx + 1 < w and not visited[cy, cx + 1] and traversable[cy, cx + 1]:
            visited[cy, cx + 1] = True
            q.append((cy, cx + 1))

    fg = ~visited
    leg_gap = (
        fg
        & (yy > int(h * 0.60))
        & (yy < int(h * 0.905))
        & (chroma < 8.5)
        & (grad < 4.8)
        & (luma > 205.0)
    )
    fg &= ~leg_gap

    rim2 = fg & (~_erode_bool(fg, radius=2))
    halo_bg = rim2 & (((diff < 22.0) & (chroma < 12.0)) | is_floor_shadow)
    fg &= ~halo_bg

    clean_fg = np.zeros((h, w), dtype=bool)
    try:
        from scipy import ndimage as _ndi  # type: ignore

        labeled, num_feat = _ndi.label(fg)
        if num_feat > 0:
            counts = np.bincount(labeled.ravel())
            counts[0] = 0
            best_label = int(np.argmax(counts))
            if best_label > 0:
                clean_fg = labeled == best_label
    except Exception:
        comp_visited = np.zeros((h, w), dtype=bool)
        best_comp = []
        ys_fg, xs_fg = np.where(fg)
        for y0, x0 in zip(ys_fg.tolist(), xs_fg.tolist()):
            if comp_visited[y0, x0]:
                continue
            comp = []
            cq = deque([(y0, x0)])
            comp_visited[y0, x0] = True
            while cq:
                cy, cx = cq.popleft()
                comp.append((cy, cx))
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < h and 0 <= nx < w and fg[ny, nx] and not comp_visited[ny, nx]:
                        comp_visited[ny, nx] = True
                        cq.append((ny, nx))
            if len(comp) > len(best_comp):
                best_comp = comp

        if best_comp:
            by, bx = zip(*best_comp)
            clean_fg[by, bx] = True

    if not clean_fg.any():
        clean_fg[:] = True

    inner = _erode_bool(clean_fg, radius=1)
    edge = clean_fg & (~inner)
    alpha = clean_fg.astype(np.float32)
    edge_alpha = np.clip((diff - 6.0) / 18.0, 0.35, 1.0)
    alpha[edge] = edge_alpha[edge]
    return clean_fg, alpha


def slice_turnaround_sheet(sheet_path: Path, views_dir: Path, side_view_key: str = "left") -> dict[str, Path]:
    views_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(sheet_path) as raw_im:
        arr = np.asarray(raw_im.convert("RGB"), dtype=np.float32)
    slices = _detect_three_segments(arr)
    view_names = ("front", side_view_key, "back")

    extracted = []
    max_fg_h = 1
    for name, (sx0, sx1) in zip(view_names, slices):
        crop = arr[:, sx0:sx1, :]
        fg, alpha = _extract_foreground_mask(crop)
        ys, xs = np.where(fg)
        y0, y1 = max(0, int(ys.min()) - 4), min(crop.shape[0] - 1, int(ys.max()) + 4)
        x0, x1 = max(0, int(xs.min()) - 4), min(crop.shape[1] - 1, int(xs.max()) + 4)
        sub_rgb = crop[y0 : y1 + 1, x0 : x1 + 1, :]
        sub_alpha = alpha[y0 : y1 + 1, x0 : x1 + 1]
        fg_h = y1 - y0 + 1
        max_fg_h = max(max_fg_h, fg_h)
        extracted.append((name, sub_rgb, sub_alpha))

    uniform_scale = (OUT_SIZE * TARGET_HEIGHT_RATIO) / float(max_fg_h)
    out_paths: dict[str, Path] = {}

    for name, sub_rgb, sub_alpha in extracted:
        sh, sw, _ = sub_rgb.shape
        new_w = max(1, int(round(sw * uniform_scale)))
        new_h = max(1, int(round(sh * uniform_scale)))

        white_comp = sub_rgb * sub_alpha[:, :, None] + 255.0 * (1.0 - sub_alpha[:, :, None])
        white_pil = Image.fromarray(np.clip(white_comp, 0, 255).astype(np.uint8))
        white_resized = white_pil.resize((new_w, new_h), Image.Resampling.LANCZOS)

        rgba_arr = np.dstack(
            [
                np.clip(sub_rgb, 0, 255).astype(np.uint8),
                np.clip(sub_alpha * 255.0, 0, 255).astype(np.uint8),
            ]
        )
        rgba_pil = Image.fromarray(rgba_arr)
        rgba_resized = rgba_pil.resize((new_w, new_h), Image.Resampling.LANCZOS)

        baseline_y = int(round(OUT_SIZE * (0.5 + TARGET_HEIGHT_RATIO * 0.5)))
        paste_y = max(0, baseline_y - new_h)
        paste_x = max(0, (OUT_SIZE - new_w) // 2)

        canvas_rgb = Image.new("RGB", (OUT_SIZE, OUT_SIZE), (255, 255, 255))
        canvas_rgb.paste(white_resized, (paste_x, paste_y))
        canvas_rgba = Image.new("RGBA", (OUT_SIZE, OUT_SIZE), (0, 0, 0, 0))
        canvas_rgba.paste(rgba_resized, (paste_x, paste_y))

        rgb_path = views_dir / f"{name}.png"
        rgba_path = views_dir / f"{name}_rgba.png"
        canvas_rgb.save(rgb_path)
        canvas_rgba.save(rgba_path)
        out_paths[name] = rgba_path
        print(f"[HY3D] Sliced {name}: {sw}x{sh} -> {rgb_path.name}, {rgba_path.name}", flush=True)

    return out_paths


def prepare_single_view(img_path: Path, out_path: Path) -> Path:
    with Image.open(img_path) as raw_im:
        if raw_im.mode != "RGBA":
            rgb = raw_im.convert("RGB")
            _, alpha = _extract_foreground_mask(np.asarray(rgb, dtype=np.float32))
            rgba_arr = np.dstack(
                [
                    np.asarray(rgb, dtype=np.uint8),
                    np.clip(alpha * 255.0, 0, 255).astype(np.uint8),
                ]
            )
            im = Image.fromarray(rgba_arr)
        else:
            im = raw_im.copy()
    im.thumbnail((OUT_SIZE, OUT_SIZE), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (OUT_SIZE, OUT_SIZE), (0, 0, 0, 0))
    px = (OUT_SIZE - im.width) // 2
    py = (OUT_SIZE - im.height) // 2
    canvas.paste(im, (px, py))
    canvas.save(out_path)
    im.close()
    canvas.close()
    return out_path


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Hunyuan3D-2mv / Paint Worker")
    p.add_argument("--sheet", default="", help="3-view turnaround sheet path")
    p.add_argument("--front", default="", help="Front view image path")
    p.add_argument("--left", default="", help="Left view image path")
    p.add_argument("--right", default="", help="Right view image path")
    p.add_argument("--back", default="", help="Back view image path")
    p.add_argument("--side-view-key", choices=["left", "right"], default="left")
    p.add_argument("--out-dir", required=True, help="Output directory")
    p.add_argument("--octree", type=int, default=380)
    p.add_argument("--steps", type=int, default=35)
    p.add_argument("--num-chunks", type=int, default=20000)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--paint", type=int, choices=[0, 1], default=1)
    p.add_argument("--paint-max-faces", type=int, default=40000, help="Max faces before UV unwrap/texturing")
    p.add_argument("--hy3d-dir", default=os.environ.get("HUNYUAN3D_DIR", "/content/Hunyuan3D-2"))
    p.add_argument("--slice-only", action="store_true", help="Only extract turnaround views and exit")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    out_dir = Path(args.out_dir).resolve()
    views_dir = out_dir / "views"
    views_dir.mkdir(parents=True, exist_ok=True)

    print("[HY3D] PROGRESS 10 入力画像を前処理中...", flush=True)
    view_paths: dict[str, Path] = {}
    if args.sheet:
        view_paths = slice_turnaround_sheet(Path(args.sheet), views_dir, side_view_key=args.side_view_key)
    else:
        for key in ("front", "left", "right", "back"):
            raw = getattr(args, key)
            if raw:
                view_paths[key] = prepare_single_view(Path(raw), views_dir / f"{key}_rgba.png")

    if not view_paths:
        raise SystemExit("No input image supplied (--sheet or --front).")

    if args.slice_only:
        print(f"[HY3D] SLICE_ONLY_OK views={sorted(view_paths.keys())}", flush=True)
        return

    hy3d_dir = str(Path(args.hy3d_dir))
    if hy3d_dir not in sys.path:
        sys.path.insert(0, hy3d_dir)

    import torch
    import trimesh
    from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU is required for Hunyuan3D inference.")

    loaded_imgs = {}
    try:
        for k, p in view_paths.items():
            with Image.open(p) as im:
                im.load()
                loaded_imgs[k] = im.copy()
        is_multiview = len(loaded_imgs) >= 2

        print("[HY3D] PROGRESS 25 Hunyuan3D 形状モデルを読み込み中...", flush=True)
        if is_multiview:
            shape_pipe = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained(
                "tencent/Hunyuan3D-2mv",
                subfolder="hunyuan3d-dit-v2-mv",
                use_safetensors=True,
                device="cuda",
            )
            shape_input = loaded_imgs
        else:
            shape_pipe = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained(
                "tencent/Hunyuan3D-2",
                device="cuda",
            )
            shape_input = next(iter(loaded_imgs.values()))

        print(f"[HY3D] PROGRESS 40 3Dジオメトリ生成中 (steps={args.steps}, octree={args.octree})...", flush=True)
        raw_mesh = shape_pipe(
            image=shape_input,
            num_inference_steps=args.steps,
            octree_resolution=args.octree,
            num_chunks=args.num_chunks,
            generator=torch.manual_seed(args.seed),
            output_type="trimesh",
        )[0]

        raw_glb = out_dir / "model_raw.glb"
        raw_mesh.export(str(raw_glb))
        print(f"[HY3D] PROGRESS 60 メッシュ生成完了 ({len(raw_mesh.vertices)} verts)", flush=True)

        del shape_pipe, raw_mesh, shape_input
        gc.collect()
        torch.cuda.empty_cache()

        final_glb = raw_glb
        if args.paint:
            from hy3dgen.texgen import Hunyuan3DPaintPipeline

            print("[HY3D] PROGRESS 70 Hunyuan3D-Paint テクスチャ生成中...", flush=True)
            paint_pipe = Hunyuan3DPaintPipeline.from_pretrained("tencent/Hunyuan3D-2")
            ref_key = "front" if "front" in loaded_imgs else next(iter(loaded_imgs.keys()))
            mesh_for_paint = trimesh.load(str(raw_glb), force="mesh")
            # UV展開(xatlas)はCPU処理で、20万頂点超だと数十分かかり1800秒の制限を超えるため、
            # 公式サンプルと同じく浮遊片・縮退面を除去し、面数を減らしてからテクスチャを焼く。
            try:
                from hy3dgen.shapegen import DegenerateFaceRemover, FaceReducer, FloaterRemover

                n_before = len(mesh_for_paint.faces)
                mesh_for_paint = FloaterRemover()(mesh_for_paint)
                mesh_for_paint = DegenerateFaceRemover()(mesh_for_paint)
                mesh_for_paint = FaceReducer()(mesh_for_paint, max_facenum=args.paint_max_faces)
                print(
                    f"[HY3D] PROGRESS 72 テクスチャ用にメッシュ最適化 ({n_before} → {len(mesh_for_paint.faces)} faces)",
                    flush=True,
                )
            except Exception as exc:  # 最適化に失敗しても元メッシュでテクスチャ生成を続行
                print(f"[HY3D] mesh cleanup skipped: {exc}", flush=True)
            print("[HY3D] PROGRESS 75 UV展開とマルチビュー描画中...", flush=True)
            textured_mesh = paint_pipe(mesh_for_paint, image=loaded_imgs[ref_key])

            textured_glb = out_dir / "model_textured.glb"
            textured_mesh.export(str(textured_glb))
            final_glb = textured_glb
            del paint_pipe, mesh_for_paint, textured_mesh
            gc.collect()
            torch.cuda.empty_cache()

        print(f"[HY3D] PROGRESS 90 3Dモデル生成完了: {final_glb.name}", flush=True)
        print(f"[HY3D] DONE {final_glb}", flush=True)
    finally:
        for im in loaded_imgs.values():
            im.close()
        loaded_imgs.clear()


if __name__ == "__main__":
    main()
