"""Generate Blender assets from reference images via opt-in external providers."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import shutil
import tempfile
import time
import tomllib
from collections.abc import Generator
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from .. import instance
from ..helpers import (
    BlenderAgentError,
    ImportFailedError,
    InvalidInputError,
    OperatorFailedError,
    composite_undo,
    get_collection,
)
from ..server import handler
from .import_ops import import_gltf

_MESHY_ENDPOINT = "https://api.meshy.ai"
_MESHY_TIMEOUT = 840.0
_REQUEST_TIMEOUT = 30.0
_SUPPORTED = ["meshy"]


def _user_agent() -> str:
    try:
        with Path(__file__).resolve().parents[1].joinpath("blender_manifest.toml").open("rb") as manifest:
            version = tomllib.load(manifest).get("version", "0.2.0")
    except (OSError, ValueError):
        version = "0.2.0"
    return f"mcp-blender-agent/{version}"


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BlenderAgentError("Timed out waiting for Meshy Image to 3D.", error_code="BLENDER_TIMEOUT")
    return remaining


def _meshy_task(
    url: str, key: str, user_agent: str, deadline: float, payload: dict[str, Any] | None = None
) -> tuple[dict[str, Any], float]:
    headers = {"User-Agent": user_agent}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=json.dumps(payload).encode() if payload is not None else None, headers=headers)
    request.add_unredirected_header("Authorization", f"Bearer {key}")
    with urlopen(request, timeout=min(_REQUEST_TIMEOUT, _remaining(deadline))) as response:
        result = json.load(response)
        try:
            delay = max(1, int(response.headers.get("Retry-After", "5")))
        except ValueError:
            delay = 5
    if not isinstance(result, dict):
        raise OperatorFailedError("Meshy returned an invalid task response.")
    return result, delay


def _import_mesh(filepath: str, name: str | None, collection: Any) -> list[str]:
    import bpy  # type: ignore

    view_layer = bpy.context.view_layer
    active = view_layer.objects.active
    previous_mode = active.mode if active is not None else "OBJECT"
    selected = list(bpy.context.selected_objects)
    before = set(bpy.data.objects.keys())
    with composite_undo("Generate Image to 3D"):
        try:
            if previous_mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            imported_names = import_gltf({"filepath": filepath})["refs"]["objectNames"]
            if not imported_names:
                raise ImportFailedError("Meshy GLB import did not create any objects.")
            imported = [bpy.data.objects[obj_name] for obj_name in imported_names]
            if name:
                primary = next((obj for obj in imported if obj.type == "MESH"), imported[0])
                primary.name = name
            if collection is not None:
                for obj in imported:
                    if collection.objects.get(obj.name) is None:
                        collection.objects.link(obj)
                    for original in list(obj.users_collection):
                        if original != collection:
                            original.objects.unlink(obj)
        except Exception as exc:
            for obj in list(bpy.data.objects):
                if obj.name not in before:
                    bpy.data.objects.remove(obj, do_unlink=True)
            if isinstance(exc, ImportFailedError):
                raise
            raise ImportFailedError("Could not import the Meshy GLB into Blender.") from exc
        finally:
            for obj in bpy.context.selected_objects:
                obj.select_set(False)
            for obj in selected:
                obj.select_set(True)
            view_layer.objects.active = active
            if previous_mode != "OBJECT" and active.mode != previous_mode:
                bpy.ops.object.mode_set(mode=previous_mode)
    instance.mark_touched()
    return sorted(obj.name for obj in imported)


def _generate_meshy(
    image_path: str, key: str, body: dict[str, Any]
) -> Generator[float, None, dict[str, Any]]:
    mime, _ = mimetypes.guess_type(image_path)
    if mime not in {"image/jpeg", "image/png", "image/webp"}:
        raise InvalidInputError("Meshy requires a JPEG, PNG or WebP image.")
    try:
        with open(image_path, "rb") as image:
            image_bytes = image.read(20_000_001)
    except OSError:
        raise InvalidInputError("Could not read imagePath.") from None
    if not 0 < len(image_bytes) <= 20_000_000:
        raise InvalidInputError("Meshy requires a non-empty image of at most 20 MB.")

    collection_name = body.get("importInto")
    if collection_name:
        get_collection(collection_name)
    payload = {
        "image_url": f"data:{mime};base64,{base64.b64encode(image_bytes).decode('ascii')}",
        "ai_model": "latest",
        "should_texture": True,
        "texture_model": "meshy-7",
    }
    polycount = body.get("targetPolycount")
    if polycount is not None:
        if type(polycount) is not int or not 100 <= polycount <= 300_000:
            raise InvalidInputError("Meshy targetPolycount must be an integer between 100 and 300000.")
        payload.update(should_remesh=True, target_polycount=polycount)

    base_url = (os.environ.get("BLENDER_AGENT_IMG23D_ENDPOINT") or _MESHY_ENDPOINT).strip().rstrip("/")
    if urlsplit(base_url).scheme not in {"http", "https"} or not urlsplit(base_url).netloc:
        raise InvalidInputError("BLENDER_AGENT_IMG23D_ENDPOINT must be an HTTP(S) base URL.")
    user_agent = _user_agent()
    deadline = time.monotonic() + _MESHY_TIMEOUT
    try:
        task, delay = _meshy_task(f"{base_url}/openapi/v2/image-to-3d", key, user_agent, deadline, payload)
        task_id = task.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise OperatorFailedError("Meshy did not return an Image to 3D task ID.")
        task_url = f"{base_url}/openapi/v2/tasks/{quote(task_id, safe='')}"
        while task.get("status") in ("PENDING", "IN_PROGRESS"):
            yield min(delay, _remaining(deadline))
            task, delay = _meshy_task(task_url, key, user_agent, deadline)
        status = task.get("status")
        if status in ("FAILED", "CANCELED", "EXPIRED"):
            raise OperatorFailedError(f"Meshy Image to 3D task ended with status {status}.")
        if status != "SUCCEEDED":
            raise OperatorFailedError("Meshy returned an unexpected Image to 3D task status.")
        output = task.get("output")
        model_urls = output.get("model_urls") if isinstance(output, dict) else None
        glb_url = model_urls.get("glb") if isinstance(model_urls, dict) else None
        if not isinstance(glb_url, str) or urlsplit(glb_url).scheme not in {"http", "https"}:
            raise OperatorFailedError("Meshy did not return a downloadable GLB.")
        with tempfile.TemporaryDirectory(prefix="blender-agent-meshy-") as tmp:
            filepath = os.path.join(tmp, "model.glb")
            request = Request(glb_url, headers={"User-Agent": user_agent})
            with urlopen(request, timeout=min(_REQUEST_TIMEOUT, _remaining(deadline))) as response:
                with open(filepath, "wb") as model:
                    shutil.copyfileobj(response, model)
            collection = get_collection(collection_name) if collection_name else None
            object_names = _import_mesh(filepath, body.get("name"), collection)
    except HTTPError as exc:
        raise OperatorFailedError(f"Meshy Image to 3D request returned HTTP {exc.code}.") from None
    except TimeoutError:
        raise BlenderAgentError("Meshy Image to 3D request timed out.", error_code="BLENDER_TIMEOUT") from None
    except (OSError, ValueError):
        raise OperatorFailedError("Could not complete the Meshy Image to 3D request.") from None

    result = {
        "ok": True,
        "data": {"backend": "meshy", "taskId": task_id, "importedObjects": object_names},
        "refs": {"objectNames": object_names},
    }
    if body.get("removeBackground"):
        result["warnings"] = ["Meshy Image to 3D does not support removeBackground; the original image was used."]
    return result


@handler("POST", "/generate/image_to_3d", timeout=900.0)
def generate_image_to_3d(body: dict[str, Any]) -> dict[str, Any] | Generator[float, None, dict[str, Any]]:
    """Generate a mesh from a reference image via the configured backend."""
    image_path = body.get("imagePath")
    if not image_path or not os.path.isfile(str(image_path)):
        raise InvalidInputError("imagePath must be an existing image file")

    backend = os.environ.get("BLENDER_AGENT_IMG23D_BACKEND", "").strip().lower()
    if not backend:
        message = "No image-to-3D backend configured."
    elif backend != "meshy":
        message = f"Backend {backend!r} is selected but not bundled in this build."
        return {
            "ok": False,
            "errorCode": "BACKEND_NOT_IMPLEMENTED",
            "message": message,
            "data": {"backend": backend, "message": message},
        }
    else:
        key = os.environ.get("BLENDER_AGENT_IMG23D_KEY", "").strip() or os.environ.get("MESHY_API_KEY", "").strip()
        if key:
            return _generate_meshy(str(image_path), key, body)
        message = "Meshy is enabled but no API key is configured."

    return {
        "ok": False,
        "errorCode": "BACKEND_NOT_CONFIGURED",
        "message": message,
        "data": {
            "message": message,
            "supported": _SUPPORTED,
            "howToEnable": [
                "Set BLENDER_AGENT_IMG23D_BACKEND=meshy to enable the bundled Meshy backend.",
                "Set BLENDER_AGENT_IMG23D_KEY or MESHY_API_KEY in Blender's environment.",
            ],
        },
    }
