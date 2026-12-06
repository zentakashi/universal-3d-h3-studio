#!/usr/bin/env python3
"""
Headless Runner for `wrong-nebula/forma` (`forma-3d` WASM or native `forma`).

Evaluates a declarative Forma-Pipe script with `--scene --strict`, exporting:
  - `<out_dir>/<name>.glb`        (watertight manifold glTF 2.0)
  - `<out_dir>/forma_preview.png` (zero-GPU 4-view studio PNG render)
  - `<out_dir>/forma_blueprint.svg` (3-view orthographic SVG blueprint)
  - structured JSON summary on stdout (`[FORMA] DONE ...`)
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


def resolve_forma_cmd() -> list[str]:
    env_bin = os.environ.get("FORMA_BIN", "").strip()
    if env_bin and Path(env_bin).exists():
        return [env_bin]
    for cand in ("forma", "forma-3d"):
        found = shutil.which(cand)
        if found:
            return [found]
    # Check local npx cache before hitting network
    for root in (Path("/tmp/npm-cache/_npx"), Path.home() / ".npm" / "_npx"):
        if root.is_dir():
            bins = sorted(root.glob("*/node_modules/.bin/forma-3d"))
            if bins:
                return [str(bins[-1])]
    npx_bin = shutil.which("npx")
    if npx_bin:
        return [npx_bin, "-y", "forma-3d"]
    raise RuntimeError(
        "Neither `forma`, `forma-3d`, nor `npx` was found. Install Node.js or `npm i -g forma-3d`."
    )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run Forma-Pipe geometry evaluation and export")
    p.add_argument("--script-file", required=True, help="Path to .forma script file")
    p.add_argument("--out-dir", required=True, help="Output directory")
    p.add_argument("--name", default="model_forma", help="Output GLB base name (without extension)")
    p.add_argument("--strict", type=int, choices=[0, 1], default=1, help="Strict manifold validation")
    p.add_argument("--render-size", type=int, default=640, help="4-view PNG preview size")
    p.add_argument("--unit", default="m", choices=["m", "cm", "mm", "um", "in", "ft"])
    return p.parse_args()


def main() -> None:
    args = parse_args()
    script_path = Path(args.script_file).resolve()
    if not script_path.is_file():
        raise SystemExit(f"Forma script not found: {script_path}")

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in args.name).strip("_") or "model_forma"
    glb_path = out_dir / f"{safe_name}.glb"
    preview_path = out_dir / "forma_preview.png"
    svg_path = out_dir / "forma_blueprint.svg"

    render_size = max(128, min(2048, int(args.render_size)))
    cmd = resolve_forma_cmd() + [
        "eval",
        "--scene",
        "--strict" if args.strict else "--no-strict",
        "--unit", args.unit,
        "--out", str(glb_path),
        "--render", str(preview_path),
        "--view", "quad",
        "--size", str(render_size),
        "--draw", str(svg_path),
        "--json",
        str(script_path),
    ]

    env = os.environ.copy()
    if os.path.basename(cmd[0]) == "npx" and not env.get("NPM_CONFIG_CACHE"):
        cache_dir = Path("/tmp/npm-cache")
        if cache_dir.is_dir():
            env["NPM_CONFIG_CACHE"] = str(cache_dir)

    print(f"[FORMA] Running: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    if proc.stdout:
        print(proc.stdout.strip(), flush=True)
    if proc.stderr:
        print(proc.stderr.strip(), file=sys.stderr, flush=True)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)

    if not glb_path.is_file() or glb_path.stat().st_size == 0:
        raise RuntimeError(f"Forma did not produce GLB at {glb_path}")

    print(f"[FORMA] DONE {glb_path}", flush=True)


if __name__ == "__main__":
    main()
