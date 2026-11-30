"""Video Merger — Nextcloud ExApp that joins videos from a folder into one movie."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import re
import time
from base64 import b64encode
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from nc_py_api import AsyncNextcloudApp
from nc_py_api.ex_app import AppAPIAuthMiddleware, anc_app, run_app, set_handlers
from pydantic import BaseModel, Field

import ffmpeg_tools as ft
from jobs import JobManager

logging.basicConfig(level=os.environ.get("VM_LOG_LEVEL", "INFO"))
LOG = logging.getLogger("video_merger")

APP_ID = os.environ.get("APP_ID", "video_merger")
MENU_NAME = "main"
SETTINGS_KEY = "last_settings"

JOBS: JobManager | None = None
ENCODERS: dict = {}
PENDING: dict[str, dict] = {}  # user -> selection coming from the Files app action
PROBE_CACHE: dict[tuple[str, str, str], dict] = {}  # (user, path, etag) -> info
PROBE_SEM = asyncio.Semaphore(int(os.environ.get("VM_PROBE_PARALLEL", "4")))

NcDep = Annotated[AsyncNextcloudApp, Depends(anc_app)]


# ---------------------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    global JOBS, ENCODERS  # noqa: PLW0603
    set_handlers(app, enabled_handler)
    ENCODERS = await ft.available_encoders()
    LOG.info("Encoders: %s", ENCODERS)
    JOBS = JobManager()
    JOBS.start()
    yield
    await JOBS.stop()


APP = FastAPI(lifespan=lifespan)
APP.add_middleware(AppAPIAuthMiddleware)


async def enabled_handler(enabled: bool, nc: AsyncNextcloudApp) -> str:
    try:
        if enabled:
            await nc.ui.resources.set_script("top_menu", MENU_NAME, "js/video_merger-main")
            await nc.ui.top_menu.register(MENU_NAME, "Video Merger", "img/app.svg")
            await nc.ui.files_dropdown_menu.register_ex(
                "vm_folder", "Połącz filmy z folderu…", "/api/action",
                mime="httpd/unix-directory", icon="img/app-dark.svg", permissions=1,
            )
            await nc.ui.files_dropdown_menu.register_ex(
                "vm_files", "Połącz zaznaczone filmy…", "/api/action",
                mime="video", icon="img/app-dark.svg", permissions=1,
            )
        else:
            await nc.ui.resources.delete_script("top_menu", MENU_NAME, "js/video_merger-main")
            await nc.ui.top_menu.unregister(MENU_NAME)
            await nc.ui.files_dropdown_menu.unregister("vm_folder")
            await nc.ui.files_dropdown_menu.unregister("vm_files")
    except Exception as e:  # noqa: BLE001
        LOG.exception("enabled_handler failed")
        return str(e)[:200]
    return ""


# ---------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------


def _norm(path: str) -> str:
    path = "/" + (path or "").strip().strip("/")
    path = posixpath.normpath(path)
    if ".." in path.split("/"):
        raise HTTPException(400, "Nieprawidłowa ścieżka")
    return "/" if path in ("", ".") else path


def _is_video(node) -> bool:
    mime = (node.info.mimetype or "").lower()
    return mime.startswith("video/") or os.path.splitext(node.name)[1].lower() in ft.VIDEO_EXT


def _node_dict(node) -> dict:
    lm = node.info.last_modified
    return {
        "path": "/" + node.user_path.strip("/"),
        "name": node.name,
        "size": node.info.size,
        "mtime": int(lm.timestamp()) if lm else 0,
        "mime": node.info.mimetype,
        "fileid": node.info.fileid,
        "etag": node.etag_unquoted if hasattr(node, "etag_unquoted") else node.etag,
    }


def _dav_headers(nc: AsyncNextcloudApp, user: str) -> dict:
    cfg = nc.app_cfg
    token = b64encode(f"{user}:{cfg.app_secret}".encode()).decode()
    return {
        "AA-VERSION": cfg.aa_version,
        "EX-APP-ID": cfg.app_name,
        "EX-APP-VERSION": cfg.app_version,
        "AUTHORIZATION-APP-API": token,
    }


def _dav_url(nc: AsyncNextcloudApp, user: str, path: str) -> str:
    return f"{nc.app_cfg.dav_endpoint}/files/{quote(user)}/{quote(path.lstrip('/'))}"


def _sanitize_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip().strip(".")
    return name[:180] or "polaczone"


# ---------------------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------------------


@APP.get("/api/state")
async def api_state(nc: NcDep):
    saved = None
    try:
        raw = await nc.preferences_ex.get_value(SETTINGS_KEY)
        saved = json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        saved = None
    return {
        "user": await nc.user,
        "encoders": ENCODERS,
        "codecs": ft.CODEC_LABELS,
        "default_crf": ft.DEFAULT_CRF,
        "containers": {k: {"video": sorted(v["video"]), "audio": sorted(v["audio"])} for k, v in ft.CONTAINERS.items()},
        "settings": saved,
    }


@APP.get("/api/folders")
async def api_folders(nc: NcDep, path: str = "/"):
    path = _norm(path)
    try:
        nodes = await nc.files.listdir(path)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, f"Nie można otworzyć folderu: {e}") from None
    folders = sorted((n.name for n in nodes if n.is_dir), key=str.lower)
    return {"path": path, "folders": folders}


@APP.get("/api/videos")
async def api_videos(nc: NcDep, path: str = "/", recursive: bool = False):
    path = _norm(path)
    result: list[dict] = []
    queue, depth_of = [path], {path: 0}
    max_depth = 5 if recursive else 0
    while queue and len(result) < 2000:
        cur = queue.pop(0)
        try:
            nodes = await nc.files.listdir(cur)
        except Exception as e:  # noqa: BLE001
            if cur == path:
                raise HTTPException(404, f"Nie można otworzyć folderu: {e}") from None
            continue
        for n in nodes:
            if n.is_dir:
                if depth_of[cur] < max_depth:
                    sub = "/" + n.user_path.strip("/")
                    depth_of[sub] = depth_of[cur] + 1
                    queue.append(sub)
            elif _is_video(n):
                result.append(_node_dict(n))
    user = await nc.user
    for r in result:
        cached = PROBE_CACHE.get((user, r["path"], r["etag"]))
        if cached:
            r["info"] = cached
    return {"path": path, "videos": result}


class ProbeReq(BaseModel):
    files: list[dict] = Field(default_factory=list)  # [{path, etag}]


@APP.post("/api/probe")
async def api_probe(req: ProbeReq, nc: NcDep):
    user = await nc.user
    headers = _dav_headers(nc, user)

    async def one(item: dict):
        path, etag = _norm(item.get("path", "")), str(item.get("etag", ""))
        key = (user, path, etag)
        if key in PROBE_CACHE:
            return path, PROBE_CACHE[key]
        async with PROBE_SEM:
            try:
                info = await ft.probe(_dav_url(nc, user, path), headers=headers, timeout=90)
                PROBE_CACHE[key] = info
                return path, info
            except Exception as e:  # noqa: BLE001
                return path, {"error": str(e)[:200]}

    results = await asyncio.gather(*(one(i) for i in req.files[:500]))
    if len(PROBE_CACHE) > 20000:
        PROBE_CACHE.clear()
    return {p: info for p, info in results}


class CheckReq(BaseModel):
    infos: list[dict]
    container: str = "mp4"


@APP.post("/api/check")
async def api_check(req: CheckReq):
    if req.container not in ft.CONTAINERS:
        raise HTTPException(400, "Nieznany kontener")
    ok, reason = ft.copy_compatibility(req.infos, req.container)
    return {"copy_possible": ok, "reason": reason}


class JobReq(BaseModel):
    files: list[str]
    output_folder: str
    output_name: str
    settings: dict = Field(default_factory=dict)


@APP.post("/api/jobs")
async def api_jobs_create(req: JobReq, nc: NcDep):
    if not req.files:
        raise HTTPException(400, "Nie wybrano żadnych klipów")
    if len(req.files) > 500:
        raise HTTPException(400, "Za dużo klipów (max 500)")
    s = ft.RenderSettings.from_dict(req.settings)
    try:
        s.validate()
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if s.mode != "copy":
        enc_ok = ENCODERS.get("video", {}).get(s.codec, {}).get(s.hw)
        if not enc_ok:
            raise HTTPException(400, f"Koder {s.codec}/{s.hw} nie jest dostępny w tym kontenerze")
    files = [_norm(f) for f in req.files]
    name = _sanitize_name(req.output_name)
    if not name.lower().endswith("." + s.container):
        name = f"{os.path.splitext(name)[0] if '.' in name else name}.{s.container}"
    out_path = posixpath.join(_norm(req.output_folder), name)
    user = await nc.user
    try:
        await nc.preferences_ex.set_value(SETTINGS_KEY, json.dumps(req.settings))
    except Exception:  # noqa: BLE001
        pass
    job = JOBS.submit(user, files, out_path, req.settings)
    return job.public()


@APP.get("/api/jobs")
async def api_jobs_list(nc: NcDep):
    return {"jobs": JOBS.list(await nc.user)}


@APP.delete("/api/jobs/{job_id}")
async def api_jobs_cancel(job_id: str, nc: NcDep):
    if not JOBS.cancel(await nc.user, job_id):
        raise HTTPException(404, "Nie ma takiego zadania")
    return {"ok": True}


class ActionPayload(BaseModel):
    files: list[dict] = Field(default_factory=list)


@APP.post("/api/action")
async def api_file_action(payload: ActionPayload, nc: NcDep):
    """Called from the Files app context menu; remembers the selection and opens our page."""
    user = await nc.user
    folder, selected = "/", []
    for f in payload.files:
        directory = f.get("directory") or "/"
        name = f.get("name") or ""
        mime = f.get("mime") or ""
        if mime == "httpd/unix-directory":
            folder = _norm(posixpath.join(directory, name))
        else:
            folder = _norm(directory)
            selected.append(_norm(posixpath.join(directory, name)))
    PENDING[user] = {"folder": folder, "files": selected or None, "ts": time.time()}
    return JSONResponse({"redirect_handler": MENU_NAME})


@APP.get("/api/pending")
async def api_pending(nc: NcDep):
    item = PENDING.pop(await nc.user, None)
    if not item or time.time() - item["ts"] > 600:
        return {"folder": None, "files": None}
    return item


if __name__ == "__main__":
    os.chdir(Path(__file__).parent)
    run_app("main:APP", log_level="info")
