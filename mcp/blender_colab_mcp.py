#!/usr/bin/env python3
"""
Zero-Dependency Local MCP Server: Blender -> Google Colab L4 (Cycles OptiX)
Supports:
  - Local Blender (port 9876 via ahujasid/blender-mcp or blender_colab_addon.py)
  - Direct .blend file upload -> Colab L4 Cycles OptiX rendering -> Local download
  - Automatic L4 runtime shutdown ONLY after output download is verified

Protocol: MCP stdio (newline-delimited JSON-RPC 2.0)
Only standard library modules are required (Python 3.10+).
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
USER_AGENT = "Universal3D-Blender-Colab-MCP/1.0"
MAX_SOCKET_RESP_BYTES = 16 * 1024 * 1024

STATE: dict[str, Any] = {
    "colab_url": os.environ.get("COLAB_STUDIO_URL", "").strip().rstrip("/"),
    "colab_token": os.environ.get("COLAB_STUDIO_TOKEN", "").strip(),
    "blender_host": os.environ.get("BLENDER_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1",
    "blender_port": int(os.environ.get("BLENDER_MCP_PORT", "9876") or 9876),
    "blender_token": os.environ.get("BLENDER_MCP_TOKEN", "").strip(),
    "output_dir": os.environ.get("OUTPUT_DIR", "").strip() or str((Path.cwd() / "colab_renders").resolve()),
}


def log(msg: str) -> None:
    print(f"[blender-colab-mcp] {msg}", file=sys.stderr, flush=True)


def _validate_http_url(url: str) -> str:
    clean = str(url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid server URL scheme or host (expected http/https): {url!r}")
    return clean


def _resolve_same_origin_download(base_url: str, rel_url: str) -> str:
    raw = str(rel_url or "").strip()
    if not raw:
        raise ValueError("Empty download URL")
    base_parsed = urllib.parse.urlparse(_validate_http_url(base_url))
    if raw.startswith("http://") or raw.startswith("https://"):
        dl_parsed = urllib.parse.urlparse(_validate_http_url(raw))
        if (dl_parsed.scheme, dl_parsed.netloc) != (base_parsed.scheme, base_parsed.netloc):
            raise ValueError(f"Blocked cross-origin download URL: {raw!r}")
        return raw
    if not raw.startswith("/"):
        raw = "/" + raw
    return _validate_http_url(f"{base_parsed.scheme}://{base_parsed.netloc}{raw}")


def _auth_headers() -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    if STATE["colab_token"]:
        headers["Authorization"] = f"Bearer {STATE['colab_token']}"
    return headers


def _require_colab_url() -> str:
    url = STATE["colab_url"].strip().rstrip("/")
    if not url:
        raise RuntimeError(
            "COLAB_STUDIO_URL is not configured. Call configure_colab_server(url=..., token=...) first."
        )
    return _validate_http_url(url)


def _http_json(method: str, url: str, timeout: float = 20.0) -> dict[str, Any]:
    _validate_http_url(url)
    req = urllib.request.Request(url, method=method, headers=_auth_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc


def _build_multipart_body(
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
) -> tuple[bytes, str]:
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    b_boundary = boundary.encode("ascii")
    parts: list[bytes] = []

    for name, val in fields.items():
        parts.append(
            b"--" + b_boundary + b"\r\n"
            + f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            + val.encode("utf-8")
            + b"\r\n"
        )

    raw_bytes = file_path.read_bytes()
    safe_name = file_path.name.replace('"', "_")
    parts.append(
        b"--" + b_boundary + b"\r\n"
        + f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'.encode("utf-8")
        + b"Content-Type: application/octet-stream\r\n\r\n"
        + raw_bytes
        + b"\r\n"
    )
    parts.append(b"--" + b_boundary + b"--\r\n")
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _http_upload_blend(url: str, blend_path: Path, cfg: dict[str, Any], timeout: float = 300.0) -> dict[str, Any]:
    return _http_upload_multifile(
        url,
        fields={"config": json.dumps(cfg)},
        files={"blend_file": blend_path},
        timeout=timeout,
    )


def _http_upload_multifile(
    url: str,
    fields: dict[str, str],
    files: dict[str, Path],
    timeout: float = 300.0,
) -> dict[str, Any]:
    _validate_http_url(url)
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    b_boundary = boundary.encode("ascii")
    parts: list[bytes] = []

    for name, val in fields.items():
        parts.append(
            b"--" + b_boundary + b"\r\n"
            + f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            + val.encode("utf-8")
            + b"\r\n"
        )

    for file_field, file_path in files.items():
        raw_bytes = file_path.read_bytes()
        safe_name = file_path.name.replace('"', "_")
        parts.append(
            b"--" + b_boundary + b"\r\n"
            + f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'.encode("utf-8")
            + b"Content-Type: application/octet-stream\r\n\r\n"
            + raw_bytes
            + b"\r\n"
        )
    parts.append(b"--" + b_boundary + b"--\r\n")
    body = b"".join(parts)

    headers = _auth_headers()
    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    headers["Content-Length"] = str(len(body))
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} uploading to {url}: {err_body}") from exc


def _download_file(url: str, dest_dir: Path, filename: str, timeout: float = 300.0) -> Path:
    _validate_http_url(url)
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name or f"colab_render_{uuid.uuid4().hex[:6]}.bin"
    dest_path = dest_dir / safe_name
    req = urllib.request.Request(url, method="GET", headers=_auth_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest_path, "wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} downloading {url}: {err_body}") from exc

    if not dest_path.is_file() or dest_path.stat().st_size <= 0:
        raise RuntimeError(f"Downloaded file is empty or missing: {dest_path}")
    return dest_path


def _send_blender_command(host: str, port: int, code: str, timeout: float = 120.0) -> dict[str, Any]:
    req_obj: dict[str, Any] = {"type": "execute_code", "params": {"code": code}}
    if STATE.get("blender_token"):
        req_obj["token"] = STATE["blender_token"]
    payload = (json.dumps(req_obj) + "\n").encode("utf-8")
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(payload)
        buf = bytearray()
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout as exc:
                raise TimeoutError(f"Timed out waiting for Blender MCP response on {host}:{port}") from exc
            if not data:
                break
            buf.extend(data)
            if len(buf) > MAX_SOCKET_RESP_BYTES:
                raise RuntimeError(f"Blender MCP response exceeded {MAX_SOCKET_RESP_BYTES} bytes")
            if b"\n" in data or buf.rstrip().endswith(b"}"):
                raw_text = buf.decode("utf-8", errors="replace").strip()
                try:
                    return json.loads(raw_text)
                except json.JSONDecodeError:
                    continue
    raw_text = buf.decode("utf-8", errors="replace").strip()
    if not raw_text:
        raise RuntimeError(f"Empty response from Blender MCP socket at {host}:{port}")
    return json.loads(raw_text)


def _extract_packed_path(resp: dict[str, Any], expected_path: str) -> str:
    if resp.get("status") == "error":
        raise RuntimeError(f"Blender returned error: {resp.get('message') or resp}")

    texts: list[str] = []
    res = resp.get("result")
    if isinstance(res, str):
        texts.append(res)
    elif isinstance(res, dict):
        for v in res.values():
            if isinstance(v, str):
                texts.append(v)
    texts.append(json.dumps(resp, ensure_ascii=False))

    marker = "__COLAB_EXPORT__:"
    for blob in texts:
        for line in blob.splitlines():
            if marker in line:
                json_part = line.split(marker, 1)[1].strip()
                try:
                    info = json.loads(json_part)
                    if info.get("path"):
                        return str(info["path"])
                except json.JSONDecodeError:
                    pass
    return expected_path


def _build_render_config(args: dict[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "mode": args.get("mode", "still"),
        "samples": int(args.get("samples", 128)),
        "device": args.get("device", "OPTIX"),
        "engine": args.get("engine", "CYCLES"),
        "aspect_ratio": args.get("aspect_ratio", "scene"),
        "resolution_tier": args.get("resolution_tier", "1080p"),
        "width": int(args.get("width", 0) or 0),
        "height": int(args.get("height", 0) or 0),
        "fps": int(args.get("fps", 24) or 24),
        "file_format": args.get("file_format", "PNG"),
        "denoise": bool(args.get("denoise", True)),
        "camera": str(args.get("camera", "") or ""),
    }
    for opt_key in ("frame", "frame_start", "frame_end"):
        if args.get(opt_key) is not None:
            cfg[opt_key] = int(args[opt_key])
    return cfg


def _poll_and_maybe_download(
    base_url: str,
    job_id: str,
    output_dir: Path,
    wait: bool,
    shutdown_after: bool,
) -> dict[str, Any]:
    if not wait:
        return {
            "job_id": job_id,
            "state": "running",
            "message": "Render job queued on Colab L4. Poll with get_colab_job_status(job_id).",
        }

    while True:
        st = _http_json("GET", f"{base_url}/api/status/{urllib.parse.quote(job_id)}", timeout=20.0)
        state = st.get("state")
        if state == "done":
            rel_url = st.get("output_url") or st.get("video_url")
            if not rel_url:
                raise RuntimeError(f"Job {job_id} finished without output_url: {st}")
            dl_url = _resolve_same_origin_download(base_url, str(rel_url))
            fname = st.get("output_filename") or Path(urllib.parse.urlparse(dl_url).path).name
            saved_path = _download_file(dl_url, output_dir, fname)
            result: dict[str, Any] = {
                "job_id": job_id,
                "state": "done",
                "message": st.get("message", "Render completed"),
                "saved_file": str(saved_path),
                "size_bytes": saved_path.stat().st_size,
            }
            if shutdown_after:
                # Only shut down AFTER file is saved and verified > 0 bytes
                try:
                    shut = _http_json("POST", f"{base_url}/api/shutdown_runtime", timeout=15.0)
                    result["runtime_shutdown"] = shut
                except Exception as exc:
                    result["runtime_shutdown_warning"] = str(exc)
            return result
        if state == "error":
            tail = "\n".join(st.get("log_tail", [])[-15:])
            err = st.get("error", "Unknown Colab render error")
            raise RuntimeError(f"Colab render failed ({job_id}): {err}\n{tail}".strip())
        time.sleep(2.5)


def tool_configure_colab_server(args: dict[str, Any]) -> dict[str, Any]:
    raw_url = str(args.get("url", "")).strip()
    if not raw_url:
        raise ValueError("'url' is required")
    url = _validate_http_url(raw_url)
    STATE["colab_url"] = url
    if "token" in args and args["token"] is not None:
        STATE["colab_token"] = str(args["token"]).strip()
    if args.get("output_dir"):
        STATE["output_dir"] = str(Path(str(args["output_dir"])).expanduser().resolve())
    if args.get("blender_host"):
        STATE["blender_host"] = str(args["blender_host"]).strip()
    if args.get("blender_port"):
        port = int(args["blender_port"])
        if port > 0:
            STATE["blender_port"] = port

    health = _http_json("GET", f"{url}/api/health", timeout=15.0)
    return {
        "configured": {
            "colab_url": STATE["colab_url"],
            "token_set": bool(STATE["colab_token"]),
            "output_dir": STATE["output_dir"],
            "blender_socket": f"{STATE['blender_host']}:{STATE['blender_port']}",
        },
        "health": health,
    }


def tool_colab_health_check(_: dict[str, Any]) -> dict[str, Any]:
    url = _require_colab_url()
    health = _http_json("GET", f"{url}/api/health", timeout=15.0)
    return {"colab_url": url, "health": health}


def tool_render_blend_file_on_colab(args: dict[str, Any]) -> dict[str, Any]:
    url = _require_colab_url()
    blend_path = Path(str(args.get("blend_path", ""))).expanduser().resolve()
    if not blend_path.is_file():
        raise FileNotFoundError(f".blend file not found: {blend_path}")

    out_dir = Path(str(args.get("output_dir") or STATE["output_dir"])).expanduser().resolve()
    cfg = _build_render_config(args)
    queued = _http_upload_blend(f"{url}/api/render_blend", blend_path, cfg)
    job_id = queued["job_id"]
    return _poll_and_maybe_download(
        base_url=url,
        job_id=job_id,
        output_dir=out_dir,
        wait=bool(args.get("wait", True)),
        shutdown_after=bool(args.get("shutdown_after_render", False)),
    )


def tool_pack_and_render_active_blender_scene(args: dict[str, Any]) -> dict[str, Any]:
    url = _require_colab_url()
    host = STATE["blender_host"]
    port = int(STATE["blender_port"])

    fd, tmp_name = tempfile.mkstemp(prefix="blender_colab_", suffix=".blend")
    os.close(fd)
    tmp_blend = Path(tmp_name)
    out_dir = Path(str(args.get("output_dir") or STATE["output_dir"])).expanduser().resolve()

    export_code = f"""
import bpy, json
try:
    bpy.ops.file.pack_all()
except Exception as _pack_err:
    print("PACK_WARN:", _pack_err)
target = {json.dumps(str(tmp_blend))}
bpy.ops.wm.save_as_mainfile(filepath=target, copy=True)
print("__COLAB_EXPORT__:" + json.dumps({{"path": target, "scene": bpy.context.scene.name}}))
""".strip()

    try:
        resp = _send_blender_command(host, port, export_code, timeout=120.0)
        packed_path = Path(_extract_packed_path(resp, str(tmp_blend)))
        if not packed_path.is_file() or packed_path.stat().st_size == 0:
            raise RuntimeError(f"Exported .blend missing or empty at {packed_path}")

        cfg = _build_render_config(args)
        queued = _http_upload_blend(f"{url}/api/render_blend", packed_path, cfg)
        job_id = queued["job_id"]
        return _poll_and_maybe_download(
            base_url=url,
            job_id=job_id,
            output_dir=out_dir,
            wait=bool(args.get("wait", True)),
            shutdown_after=bool(args.get("shutdown_after_render", False)),
        )
    finally:
        tmp_blend.unlink(missing_ok=True)


def tool_get_colab_job_status(args: dict[str, Any]) -> dict[str, Any]:
    url = _require_colab_url()
    job_id = str(args.get("job_id", "")).strip()
    if not job_id:
        raise ValueError("'job_id' is required")
    st = _http_json("GET", f"{url}/api/status/{urllib.parse.quote(job_id)}", timeout=20.0)
    if st.get("state") == "done" and args.get("download_if_done", True):
        rel_url = st.get("output_url") or st.get("video_url")
        if rel_url:
            dl_url = _resolve_same_origin_download(url, str(rel_url))
            fname = st.get("output_filename") or Path(urllib.parse.urlparse(dl_url).path).name
            out_dir = Path(str(args.get("output_dir") or STATE["output_dir"])).expanduser().resolve()
            saved = _download_file(dl_url, out_dir, fname)
            st["saved_file"] = str(saved)
            st["size_bytes"] = saved.stat().st_size
            if args.get("shutdown_after_download", False):
                try:
                    st["runtime_shutdown"] = _http_json("POST", f"{url}/api/shutdown_runtime", timeout=15.0)
                except Exception as exc:
                    st["runtime_shutdown_warning"] = str(exc)
    return st


def tool_shutdown_colab_l4_runtime(_: dict[str, Any]) -> dict[str, Any]:
    url = _require_colab_url()
    return _http_json("POST", f"{url}/api/shutdown_runtime", timeout=15.0)


def tool_generate_3d_from_turnaround_on_colab(args: dict[str, Any]) -> dict[str, Any]:
    url = _require_colab_url()
    files: dict[str, Path] = {}
    mapping = (
        ("turnaround_sheet", "turnaround_sheet"),
        ("front_image", "front"),
        ("left_image", "left"),
        ("right_image", "right"),
        ("back_image", "back"),
    )
    for arg_key, form_key in mapping:
        raw = str(args.get(arg_key, "") or "").strip()
        if raw:
            p = Path(raw).expanduser().resolve()
            if not p.is_file():
                raise FileNotFoundError(f"Input image '{arg_key}' not found: {p}")
            files[form_key] = p

    if not files:
        raise ValueError("Provide 'turnaround_sheet' or at least 'front_image'.")

    cfg = {
        "side_view_key": str(args.get("side_view_key", "left") or "left"),
        "octree_resolution": int(args.get("octree_resolution", 380) or 380),
        "steps": int(args.get("steps", 35) or 35),
        "num_chunks": int(args.get("num_chunks", 20000) or 20000),
        "seed": int(args.get("seed", 42) or 42),
        "paint_textures": bool(args.get("paint_textures", True)),
        "integrate_blender": bool(args.get("integrate_blender", True)),
        "render_samples": int(args.get("render_samples", 64) or 64),
        "render_video": bool(args.get("render_video", False)),
        "video_frames": int(args.get("video_frames", 60) or 60),
        "video_samples": int(args.get("video_samples", 32) or 32),
        "yaw_deg": float(args.get("yaw_deg", 0.0) or 0.0),
    }

    out_dir = Path(str(args.get("output_dir") or STATE["output_dir"])).expanduser().resolve()
    queued = _http_upload_multifile(
        f"{url}/api/generate_3d_multiview",
        fields={"config": json.dumps(cfg)},
        files=files,
        timeout=300.0,
    )
    job_id = queued["job_id"]

    if not bool(args.get("wait", True)):
        return {
            "job_id": job_id,
            "state": "running",
            "message": "Hunyuan3D-2mv generation queued on Colab L4. Poll with get_colab_job_status(job_id).",
        }

    while True:
        st = _http_json("GET", f"{url}/api/status/{urllib.parse.quote(job_id)}", timeout=20.0)
        state = st.get("state")
        if state == "done":
            job_out_dir = out_dir / job_id
            downloaded: dict[str, dict[str, Any]] = {}
            files_map = st.get("files") or {}
            if not files_map and st.get("output_url"):
                fname = st.get("output_filename") or "model_textured.glb"
                files_map = {fname: st["output_url"]}

            for fname, rel_url in files_map.items():
                dl_url = _resolve_same_origin_download(url, str(rel_url))
                saved = _download_file(dl_url, job_out_dir, fname)
                downloaded[fname] = {"path": str(saved), "size_bytes": saved.stat().st_size}

            result: dict[str, Any] = {
                "job_id": job_id,
                "state": "done",
                "message": st.get("message", "3D generation completed"),
                "output_dir": str(job_out_dir),
                "downloaded_files": downloaded,
            }
            if bool(args.get("shutdown_after_render", False)):
                try:
                    result["runtime_shutdown"] = _http_json("POST", f"{url}/api/shutdown_runtime", timeout=15.0)
                except Exception as exc:
                    result["runtime_shutdown_warning"] = str(exc)
            return result
        if state == "error":
            tail = "\n".join(st.get("log_tail", [])[-20:])
            err = st.get("error", "Unknown Hunyuan3D error")
            raise RuntimeError(f"Colab 3D generation failed ({job_id}): {err}\n{tail}".strip())
        time.sleep(3.0)


def _http_post_json(url: str, payload: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    _validate_http_url(url)
    headers = _auth_headers()
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} posting JSON to {url}: {err_body}") from exc


def tool_generate_hardsurface_via_forma(args: dict[str, Any]) -> dict[str, Any]:
    script = str(args.get("script", "") or "").strip()
    if not script:
        raise ValueError("'script' (Forma-Pipe code) is required.")

    name = str(args.get("name", "forma_part") or "forma_part")
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name).strip("_") or "forma_part"
    execution = str(args.get("execution", "local") or "local").lower()
    strict = bool(args.get("strict", True))
    out_dir = Path(str(args.get("output_dir") or STATE["output_dir"])).expanduser().resolve()
    job_out_dir = out_dir / f"forma_{uuid.uuid4().hex[:8]}"
    job_out_dir.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {"execution": execution, "output_dir": str(job_out_dir)}
    glb_local_path: Path | None = None

    if execution == "colab":
        url = _require_colab_url()
        cfg = {
            "script": script,
            "name": safe_name,
            "strict": strict,
            "integrate_blender": bool(args.get("integrate_blender", False)),
            "render_samples": int(args.get("render_samples", 64) or 64),
        }
        queued = _http_post_json(f"{url}/api/generate_forma", cfg, timeout=60.0)
        job_id = queued["job_id"]
        while True:
            st = _http_json("GET", f"{url}/api/status/{urllib.parse.quote(job_id)}", timeout=20.0)
            state = st.get("state")
            if state == "done":
                downloaded: dict[str, Any] = {}
                files_map = st.get("files") or {}
                for fname, rel_url in files_map.items():
                    dl_url = _resolve_same_origin_download(url, str(rel_url))
                    saved = _download_file(dl_url, job_out_dir, fname)
                    downloaded[fname] = {"path": str(saved), "size_bytes": saved.stat().st_size}
                    if fname.endswith(".glb") and glb_local_path is None:
                        glb_local_path = saved
                result["job_id"] = job_id
                result["downloaded_files"] = downloaded
                if st.get("forma_report") is not None:
                    result["forma_report"] = st["forma_report"]
                break
            if state == "error":
                tail = "\n".join(st.get("log_tail", [])[-15:])
                raise RuntimeError(f"Colab Forma failed ({job_id}): {st.get('error')}\n{tail}".strip())
            time.sleep(1.5)
    else:
        forma_runner = Path(__file__).resolve().parent.parent / "server" / "forma_runner.py"
        if not forma_runner.is_file():
            raise FileNotFoundError(f"forma_runner.py not found: {forma_runner}")
        script_file = job_out_dir / f"{safe_name}.forma"
        script_file.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable,
                str(forma_runner),
                "--script-file", str(script_file),
                "--out-dir", str(job_out_dir),
                "--name", safe_name,
                "--strict", "1" if strict else "0",
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Local Forma failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}".strip())
        glb_local_path = job_out_dir / f"{safe_name}.glb"
        preview_png = job_out_dir / "forma_preview.png"
        blueprint_svg = job_out_dir / "forma_blueprint.svg"
        result["glb_path"] = str(glb_local_path)
        if preview_png.is_file():
            result["preview_png"] = str(preview_png)
        if blueprint_svg.is_file():
            result["blueprint_svg"] = str(blueprint_svg)
        for ln in proc.stdout.splitlines():
            if ln.startswith("{") and "\"ok\"" in ln:
                try:
                    result["forma_report"] = json.loads(ln)
                except Exception:
                    pass

    if bool(args.get("import_into_local_blender", False)) and glb_local_path and glb_local_path.is_file():
        imp_code = f"""
import bpy, json
before = set(bpy.data.objects.keys())
bpy.ops.import_scene.gltf(filepath={json.dumps(str(glb_local_path))})
after = sorted(set(bpy.data.objects.keys()) - before)
print("__FORMA_IMPORT__:" + json.dumps({{"imported": after}}))
""".strip()
        resp = _send_blender_command(STATE["blender_host"], int(STATE["blender_port"]), imp_code, timeout=60.0)
        result["local_blender_import"] = resp

    return result


RENDER_PARAM_PROPERTIES: dict[str, Any] = {
    "mode": {"type": "string", "enum": ["still", "animation"], "default": "still"},
    "samples": {"type": "integer", "default": 128, "minimum": 1},
    "device": {"type": "string", "enum": ["OPTIX", "CUDA", "CPU"], "default": "OPTIX"},
    "engine": {"type": "string", "enum": ["CYCLES", "BLENDER_EEVEE_NEXT"], "default": "CYCLES"},
    "aspect_ratio": {"type": "string", "enum": ["scene", "16:9", "9:16", "4:3", "3:4", "1:1"], "default": "scene"},
    "resolution_tier": {"type": "string", "enum": ["720p", "1080p", "4k"], "default": "1080p"},
    "width": {"type": "integer", "default": 0},
    "height": {"type": "integer", "default": 0},
    "fps": {"type": "integer", "enum": [24, 30, 60], "default": 24},
    "frame": {"type": "integer"},
    "frame_start": {"type": "integer"},
    "frame_end": {"type": "integer"},
    "file_format": {"type": "string", "enum": ["PNG", "JPEG", "OPEN_EXR"], "default": "PNG"},
    "denoise": {"type": "boolean", "default": True},
    "camera": {"type": "string", "default": ""},
    "output_dir": {"type": "string", "default": ""},
    "wait": {"type": "boolean", "default": True},
    "shutdown_after_render": {"type": "boolean", "default": False},
}

TOOLS = [
    {
        "name": "configure_colab_server",
        "description": "Set the active Google Colab L4 Studio URL and optional Bearer API token without restarting the MCP client, then verify connection health.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Colab tunnel URL, e.g. https://xxxx.trycloudflare.com"},
                "token": {"type": "string", "default": "", "description": "STUDIO_API_TOKEN printed by Colab Cell 3"},
                "output_dir": {"type": "string", "default": ""},
                "blender_host": {"type": "string", "default": ""},
                "blender_port": {"type": "integer", "default": 0},
            },
            "required": ["url"],
        },
    },
    {
        "name": "colab_health_check",
        "description": "Check GPU status, Blender version, ComfyUI readiness, and auth status on the connected Colab L4 Studio server.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pack_and_render_active_blender_scene",
        "description": "Pack textures and save the active local Blender scene via TCP MCP bridge (port 9876), upload it to Colab L4 Cycles OptiX, download the rendered image/MP4/EXR, and optionally shut down the L4 runtime.",
        "inputSchema": {
            "type": "object",
            "properties": dict(RENDER_PARAM_PROPERTIES),
        },
    },
    {
        "name": "render_blend_file_on_colab",
        "description": "Upload a local .blend file directly to Colab L4 for Cycles OptiX rendering, wait for completion, and download the rendered result locally.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "blend_path": {"type": "string", "description": "Path to a local .blend file"},
                **RENDER_PARAM_PROPERTIES,
            },
            "required": ["blend_path"],
        },
    },
    {
        "name": "get_colab_job_status",
        "description": "Poll a Colab L4 render job by job_id and optionally download its output when done.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "download_if_done": {"type": "boolean", "default": True},
                "output_dir": {"type": "string", "default": ""},
                "shutdown_after_download": {"type": "boolean", "default": False},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "generate_3d_from_turnaround_on_colab",
        "description": "Upload a 3-view turnaround sheet (or individual front/left/back images) to Colab L4, run Hunyuan3D-2mv + Paint + optional Blender 5.3 Cycles OptiX integration, download .glb/.blend/renders locally, and optionally shut down L4 runtime.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "turnaround_sheet": {"type": "string", "description": "Path to a 3-view turnaround image (auto-sliced into front/left/back)"},
                "front_image": {"type": "string", "description": "Path to front image (when not using turnaround_sheet)"},
                "left_image": {"type": "string", "description": "Optional path to left profile image"},
                "right_image": {"type": "string", "description": "Optional path to right profile image"},
                "back_image": {"type": "string", "description": "Optional path to back image"},
                "side_view_key": {"type": "string", "enum": ["left", "right"], "default": "left"},
                "octree_resolution": {"type": "integer", "default": 380},
                "steps": {"type": "integer", "default": 35},
                "seed": {"type": "integer", "default": 42},
                "paint_textures": {"type": "boolean", "default": True},
                "integrate_blender": {"type": "boolean", "default": True},
                "render_samples": {"type": "integer", "default": 64},
                "render_video": {"type": "boolean", "default": False},
                "video_frames": {"type": "integer", "default": 60},
                "yaw_deg": {"type": "number", "default": 0.0},
                "output_dir": {"type": "string", "default": ""},
                "wait": {"type": "boolean", "default": True},
                "shutdown_after_render": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "generate_hardsurface_via_forma",
        "description": "Evaluate Forma-Pipe declarative CAD/B-Rep code locally (17ms, Zero Colab CU) or on Colab L4 to produce a watertight .glb, 4-view preview PNG, and 3-view SVG blueprint, and optionally import directly into active local Blender (TCP 9876).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "Forma-Pipe geometry script"},
                "name": {"type": "string", "default": "forma_part", "description": "Output asset base name"},
                "execution": {"type": "string", "enum": ["local", "colab"], "default": "local"},
                "strict": {"type": "boolean", "default": True},
                "integrate_blender": {"type": "boolean", "default": False, "description": "Colab only: also integrate into Blender 5.3 OptiX .blend"},
                "render_samples": {"type": "integer", "default": 64},
                "import_into_local_blender": {"type": "boolean", "default": False, "description": "Import the resulting .glb into active local Blender over TCP 9876"},
                "output_dir": {"type": "string", "default": ""},
            },
            "required": ["script"],
        },
    },
    {
        "name": "shutdown_colab_l4_runtime",
        "description": "Terminate the Google Colab L4 runtime immediately (calls google.colab.runtime.unassign()) to stop compute unit consumption.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

DISPATCH = {
    "configure_colab_server": tool_configure_colab_server,
    "colab_health_check": tool_colab_health_check,
    "pack_and_render_active_blender_scene": tool_pack_and_render_active_blender_scene,
    "render_blend_file_on_colab": tool_render_blend_file_on_colab,
    "generate_3d_from_turnaround_on_colab": tool_generate_3d_from_turnaround_on_colab,
    "generate_hardsurface_via_forma": tool_generate_hardsurface_via_forma,
    "get_colab_job_status": tool_get_colab_job_status,
    "shutdown_colab_l4_runtime": tool_shutdown_colab_l4_runtime,
}


def write_message(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_request(msg: dict[str, Any]) -> None:
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if req_id is None or method == "notifications/initialized" or method.startswith("notifications/"):
        return

    if method == "initialize":
        req_ver = params.get("protocolVersion", "2024-11-05")
        proto = req_ver if req_ver in SUPPORTED_PROTOCOLS else "2024-11-05"
        write_message({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "blender-colab-l4-mcp", "version": "1.0.0"},
            },
        })
    elif method == "ping":
        write_message({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "tools/list":
        write_message({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        fn = DISPATCH.get(name)
        if fn is None:
            write_message({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True},
            })
            return
        try:
            res = fn(args)
            write_message({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            })
        except Exception as exc:
            log(f"Tool {name} failed: {exc}")
            write_message({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            })
    else:
        write_message({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        })


def main() -> None:
    log(f"Started (colab_url={STATE['colab_url'] or 'unset'}, blender={STATE['blender_host']}:{STATE['blender_port']})")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            log(f"Invalid JSON input: {exc}")
            continue
        handle_request(msg)


if __name__ == "__main__":
    main()
