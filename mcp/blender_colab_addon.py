bl_info = {
    "name": "Colab L4 MCP Bridge",
    "author": "Universal 3D x MiniMax H3 Studio",
    "version": (1, 0, 0),
    "blender": (3, 6, 0),
    "location": "View3D > Sidebar (N) > Colab L4",
    "description": "Lightweight local TCP bridge (port 9876) compatible with blender-colab-l4 MCP server",
    "category": "System",
}

import contextlib
import hmac
import io
import json
import os
import queue
import socket
import threading
import traceback

import bpy

MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
MCP_SHARED_TOKEN = os.environ.get("BLENDER_MCP_TOKEN", "").strip()

_SERVER_SOCKET = None
_SERVER_THREAD = None
_RUNNING = False
_TASK_QUEUE: "queue.Queue[tuple[str, queue.Queue]]" = queue.Queue()


def _timer_pump() -> float:
    while not _TASK_QUEUE.empty():
        code, reply_q = _TASK_QUEUE.get_nowait()
        buf = io.StringIO()
        try:
            ns = {"bpy": bpy}
            with contextlib.redirect_stdout(buf):
                exec(compile(code, "<mcp_bridge>", "exec"), ns, ns)
            reply_q.put({"status": "success", "result": {"executed": True, "result": buf.getvalue()}})
        except Exception as exc:
            reply_q.put({
                "status": "error",
                "message": f"{exc}\n{traceback.format_exc()}",
            })
    return 0.05 if _RUNNING else None


def _handle_client(conn: socket.socket) -> None:
    try:
        conn.settimeout(10.0)
        buf = bytearray()
        req = None
        while True:
            data = conn.recv(65536)
            if not data:
                break
            buf.extend(data)
            if len(buf) > MAX_PAYLOAD_BYTES:
                raise ValueError(f"Payload exceeds {MAX_PAYLOAD_BYTES} bytes limit")
            if b"\n" in data or buf.rstrip().endswith(b"}"):
                try:
                    req = json.loads(buf.decode("utf-8"))
                    break
                except json.JSONDecodeError:
                    continue

        if req is None and buf:
            req = json.loads(buf.decode("utf-8"))
        if req is None:
            return

        if MCP_SHARED_TOKEN:
            supplied = str(req.get("token", ""))
            if not supplied or not hmac.compare_digest(supplied, MCP_SHARED_TOKEN):
                conn.sendall(
                    (json.dumps({"status": "error", "message": "Unauthorized MCP bridge token"}) + "\n").encode("utf-8")
                )
                return

        cmd_type = req.get("type", "")
        params = req.get("params") or {}
        if cmd_type == "execute_code":
            code = str(params.get("code", ""))
            reply_q: "queue.Queue[dict]" = queue.Queue(maxsize=1)
            _TASK_QUEUE.put((code, reply_q))
            resp = reply_q.get(timeout=180.0)
        else:
            resp = {"status": "error", "message": f"Unsupported command type: {cmd_type}"}

        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception as exc:
        with contextlib.suppress(Exception):
            conn.sendall((json.dumps({"status": "error", "message": str(exc)}) + "\n").encode("utf-8"))
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _accept_loop(port: int) -> None:
    global _SERVER_SOCKET, _RUNNING
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(4)
    srv.settimeout(0.5)
    _SERVER_SOCKET = srv
    while _RUNNING:
        try:
            conn, _ = srv.accept()
            threading.Thread(target=_handle_client, args=(conn,), daemon=True).start()
        except socket.timeout:
            continue
        except OSError:
            break


def start_bridge(port: int = 9876) -> None:
    global _RUNNING, _SERVER_THREAD
    if _RUNNING:
        return
    _RUNNING = True
    if not bpy.app.timers.is_registered(_timer_pump):
        bpy.app.timers.register(_timer_pump, persistent=True)
    _SERVER_THREAD = threading.Thread(target=_accept_loop, args=(port,), daemon=True)
    _SERVER_THREAD.start()


def stop_bridge() -> None:
    global _RUNNING, _SERVER_SOCKET
    _RUNNING = False
    if bpy.app.timers.is_registered(_timer_pump):
        bpy.app.timers.unregister(_timer_pump)
    if _SERVER_SOCKET is not None:
        with contextlib.suppress(Exception):
            _SERVER_SOCKET.close()
        _SERVER_SOCKET = None


class COLABL4_OT_StartBridge(bpy.types.Operator):
    bl_idname = "colabl4.start_bridge"
    bl_label = "Start MCP Bridge (9876)"

    def execute(self, context):
        port = context.scene.colab_l4_port
        start_bridge(port)
        self.report({"INFO"}, f"Colab L4 MCP Bridge listening on 127.0.0.1:{port}")
        return {"FINISHED"}


class COLABL4_OT_StopBridge(bpy.types.Operator):
    bl_idname = "colabl4.stop_bridge"
    bl_label = "Stop MCP Bridge"

    def execute(self, context):
        stop_bridge()
        self.report({"INFO"}, "Colab L4 MCP Bridge stopped")
        return {"FINISHED"}


class COLABL4_PT_Panel(bpy.types.Panel):
    bl_label = "Colab L4 MCP Bridge"
    bl_idname = "COLABL4_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Colab L4"

    def draw(self, context):
        layout = self.layout
        layout.prop(context.scene, "colab_l4_port")
        layout.label(text=f"Status: {'Running' if _RUNNING else 'Stopped'}")
        if _RUNNING:
            layout.operator("colabl4.stop_bridge", icon="PAUSE")
        else:
            layout.operator("colabl4.start_bridge", icon="PLAY")


CLASSES = (COLABL4_OT_StartBridge, COLABL4_OT_StopBridge, COLABL4_PT_Panel)


def register():
    bpy.types.Scene.colab_l4_port = bpy.props.IntProperty(name="Port", default=9876, min=1024, max=65535)
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    stop_bridge()
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.Scene, "colab_l4_port"):
        del bpy.types.Scene.colab_l4_port


if __name__ == "__main__":
    register()
