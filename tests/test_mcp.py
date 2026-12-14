"""Офлайн-тест MCP-клієнта (agent/mcp_client.py), view_image і передачі картинок моделі (steploop.attach_tool_images).
MCP-сервер — фейковий python-скрипт у tempdir (stdio JSON-RPC), реальні налаштування не читаються (settings dict-ом)."""
import base64
import io
import json
import os
import sys
import tempfile
from pathlib import Path

from agent import images, mcp_client
from agent.steploop import IMAGE_MSG_MARK, IMAGES_DROPPED, attach_tool_images
from agent.toolkit import ToolContext, ToolRegistry, default_registry

PNG = None
try:
    from PIL import Image
    _b = io.BytesIO()
    Image.new("RGB", (40, 20), (200, 30, 30)).save(_b, "PNG")
    PNG = _b.getvalue()
except ImportError:
    pass

FAKE = r'''
import json, sys
PNG_B64 = sys.argv[1]
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    meth, rid = m["method"], m["id"]
    if meth == "initialize":
        res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"}}
    elif meth == "tools/list":
        if not m["params"].get("cursor"):
            res = {"tools": [{"name": "get_scene_info", "description": "scene",
                              "inputSchema": {"type": "object", "properties": {}}}], "nextCursor": "p2"}
        else:
            res = {"tools": [{"name": "shot", "description": "screenshot",
                              "inputSchema": {"type": "object", "properties": {"w": {"type": "integer"}},
                                              "required": ["w"]}},
                             {"name": "boom", "description": "fails", "inputSchema": {}}]}
    elif meth == "tools/call":
        n = m["params"]["name"]
        if n == "get_scene_info":
            res = {"content": [{"type": "text", "text": "Cube, Camera"}]}
        elif n == "shot":
            res = {"content": [{"type": "text", "text": "w=%s" % m["params"]["arguments"].get("w")},
                               {"type": "image", "data": PNG_B64, "mimeType": "image/png"}]}
        else:
            res = {"content": [{"type": "text", "text": "Blender not connected"}], "isError": True}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "nope"}}), flush=True)
        continue
    print("log noise not json", flush=True)
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
'''


def main() -> None:
    if PNG is None:
        print("SKIP: немає Pillow")
        return
    tmp = Path(tempfile.mkdtemp())
    srv_py = tmp / "fake_mcp.py"
    srv_py.write_text(FAKE, encoding="utf-8")
    b64 = base64.b64encode(PNG).decode()
    settings = {"mcp_servers": [{"name": "blender", "command": sys.executable, "args": [str(srv_py), b64]},
                                {"name": "dead", "command": str(tmp / "нема.exe")},
                                {"name": "off", "command": sys.executable, "enabled": False},
                                {"name": "few", "command": sys.executable, "args": [str(srv_py), b64],
                                 "tools": ["shot"]}]}
    os.environ.pop("LCA_NO_MCP", None)
    try:
        srvs = mcp_client.servers(settings)
        assert [s.name for s in srvs] == ["blender", "few"], [s.name for s in srvs]   # dead не стартував, off вимкнено
        assert [t["name"] for t in srvs[1].tools] == ["shot"]                       # лише дозволені тули
        srvs = srvs[:1]
        assert "dead" in mcp_client.status() and "помилка" in mcp_client.status()["dead"]
        assert [t["name"] for t in srvs[0].tools] == ["get_scene_info", "shot", "boom"]   # пагінація tools/list
        reg = ToolRegistry()
        for t in mcp_client.make_tools(srvs):
            reg.register(t)
        names = reg.names()
        assert names == ["mcp__blender__get_scene_info", "mcp__blender__shot", "mcp__blender__boom"]
        sch = {s["function"]["name"]: s["function"] for s in reg.schema()}
        assert sch["mcp__blender__shot"]["parameters"]["required"] == ["w"]
        assert sch["mcp__blender__shot"]["description"].startswith("[MCP blender]")

        asked = []
        ctx = ToolContext(root=tmp, permissions={"edits": "off", "shell": "auto"})
        assert reg.dispatch("mcp__blender__get_scene_info", {}, ctx) == "Cube, Camera"
        out = reg.dispatch("mcp__blender__shot", {"w": 3}, ctx)
        assert out.startswith("w=3") and "зображень: 1" in out and len(ctx.pending_images) == 1
        assert ctx.pending_images[0].startswith("data:image/")
        assert reg.dispatch("mcp__blender__boom", {}, ctx).startswith("помилка MCP-тула: Blender not connected")
        # дозволи як у консолі: off — ні; ask — питаємо (відмова)
        ctx_off = ToolContext(root=tmp, permissions={"shell": "off"})
        assert "вимкнені" in reg.dispatch("mcp__blender__get_scene_info", {}, ctx_off)
        ctx_ask = ToolContext(root=tmp, permissions={"shell": "ask"},
                              confirm=lambda t: asked.append(t) or False)
        assert "відхилено" in reg.dispatch("mcp__blender__get_scene_info", {}, ctx_ask) and asked
        # картинки йдуть моделі наступним user-повідомленням; старі прибираються
        msgs = [{"role": "user", "content": "task"}]
        attach_tool_images(msgs, ctx)
        assert msgs[-1]["content"].startswith(IMAGE_MSG_MARK) and len(msgs[-1]["images"]) == 1 and not ctx.pending_images
        attach_tool_images(msgs, ctx)                    # нових картинок нема — нічого не додаємо
        assert len(msgs) == 2
        ctx.pending_images += ["data:image/png;base64,AA"] * 6
        attach_tool_images(msgs, ctx)
        assert msgs[1]["content"] == IMAGES_DROPPED and "images" not in msgs[1]
        assert len(msgs[2]["images"]) == images.MAX_IMAGES_PER_REQUEST and "з 6" in msgs[2]["content"]
    finally:
        mcp_client.reset()
        os.environ["LCA_NO_MCP"] = "1"

    # view_image: уся картинка і збільшений фрагмент
    img = tmp / "render.png"
    Image.new("RGB", (400, 200), (10, 10, 10)).save(img)
    ctx = ToolContext(root=tmp)
    reg = default_registry()
    assert "view_image" in reg.names() and not [n for n in reg.names() if n.startswith("mcp__")]   # LCA_NO_MCP
    out = reg.dispatch("view_image", {"path": "render.png"}, ctx)
    assert "додано" in out and len(ctx.pending_images) == 1
    out = reg.dispatch("view_image", {"path": "render.png", "region": "0,0,0.25,0.5"}, ctx)
    assert "фрагмент" in out
    mime, data = images.split_data_url(ctx.pending_images[-1])
    w, h = Image.open(io.BytesIO(base64.b64decode(data))).size
    assert (w, h) == (400, 400), (w, h)                  # фрагмент 100x100 збільшено вчетверо (ZOOM_MAX)
    assert "region" in reg.dispatch("view_image", {"path": "render.png", "region": "0.5,0.5,0.1,0.1"}, ctx)
    (tmp / "a.txt").write_text("x")
    assert "не картинка" in reg.dispatch("view_image", {"path": "a.txt"}, ctx)
    assert "не знайдено" in reg.dispatch("view_image", {"path": "нема.png"}, ctx)
    assert images.parse_region([0.1, 0.2, 0.3, 0.4]) == (0.1, 0.2, 0.3, 0.4)
    print("OK: mcp — старт/пагінація/виклики/картинки/помилки/дозволи; view_image з region; картинки моделі в історії")


if __name__ == "__main__":
    os.environ.setdefault("LCA_NO_MCP", "1")
    main()
    print(json.dumps({"ok": True}))
