"""Render job queue: download clips from Nextcloud, run ffmpeg, upload the result."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from urllib.parse import quote

from nc_py_api import AsyncNextcloudApp

import ffmpeg_tools as ft

LOG = logging.getLogger("video_merger")

DATA_DIR = os.environ.get("APP_PERSISTENT_STORAGE") or "/tmp/video_merger_data"
WORK_DIR = os.environ.get("VM_WORK_DIR") or os.path.join(DATA_DIR, "work")
JOBS_FILE = os.path.join(DATA_DIR, "jobs.json")
MAX_PARALLEL = max(1, int(os.environ.get("VM_MAX_PARALLEL_JOBS", "1")))
KEEP_FINISHED = 30  # per user


@dataclass
class Job:
    id: str
    user: str
    files: list[str]
    output_path: str
    settings: dict
    status: str = "queued"  # queued | downloading | rendering | uploading | done | error | cancelled
    progress: float = 0.0
    message: str = ""
    mode_used: str = ""
    created: float = field(default_factory=time.time)
    finished: float | None = None
    result_path: str = ""
    result_size: int = 0
    meta: dict = field(default_factory=dict)

    def public(self) -> dict:
        d = asdict(self)
        d.pop("user", None)
        return d


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.procs: dict[str, dict] = {}
        self.workers: list[asyncio.Task] = []
        os.makedirs(WORK_DIR, exist_ok=True)
        self._load()

    # ---------------- persistence ----------------
    def _load(self) -> None:
        try:
            with open(JOBS_FILE, encoding="utf-8") as f:
                for raw in json.load(f):
                    job = Job(**raw)
                    if job.status not in ("done", "error", "cancelled"):
                        job.status, job.message = "error", "Przerwane przez restart aplikacji"
                        job.finished = time.time()
                    self.jobs[job.id] = job
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            LOG.warning("Cannot load jobs: %s", e)
        shutil.rmtree(WORK_DIR, ignore_errors=True)
        os.makedirs(WORK_DIR, exist_ok=True)

    def _save(self) -> None:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            tmp = JOBS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump([asdict(j) for j in self.jobs.values()], f)
            os.replace(tmp, JOBS_FILE)
        except Exception as e:  # noqa: BLE001
            LOG.warning("Cannot save jobs: %s", e)

    def _prune(self, user: str) -> None:
        finished = sorted(
            (j for j in self.jobs.values() if j.user == user and j.status in ("done", "error", "cancelled")),
            key=lambda j: j.created,
        )
        for j in finished[:-KEEP_FINISHED]:
            self.jobs.pop(j.id, None)

    # ---------------- public API ----------------
    def start(self) -> None:
        for _ in range(MAX_PARALLEL):
            self.workers.append(asyncio.create_task(self._worker()))

    async def stop(self) -> None:
        for jid in list(self.procs):
            self._kill(jid)
        for w in self.workers:
            w.cancel()

    def submit(self, user: str, files: list[str], output_path: str, settings: dict) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], user=user, files=files, output_path=output_path, settings=settings)
        self.jobs[job.id] = job
        self._prune(user)
        self._save()
        self.queue.put_nowait(job.id)
        return job

    def list(self, user: str) -> list[dict]:
        jobs = sorted((j for j in self.jobs.values() if j.user == user), key=lambda j: j.created, reverse=True)
        out = []
        for j in jobs:
            d = j.public()
            if j.status == "queued":
                d["queue_position"] = sum(
                    1 for o in self.jobs.values() if o.status == "queued" and o.created < j.created
                ) + 1
            out.append(d)
        return out

    def cancel(self, user: str, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.user != user:
            return False
        if job.status in ("done", "error", "cancelled"):
            self.jobs.pop(job_id, None)  # "cancel" on a finished job removes it from the list
            self._save()
            return True
        job.status, job.message, job.finished = "cancelled", "Anulowano", time.time()
        self._kill(job_id)
        self._save()
        return True

    def _kill(self, job_id: str) -> None:
        holder = self.procs.get(job_id)
        proc = holder and holder.get("proc")
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    # ---------------- worker ----------------
    async def _worker(self) -> None:
        while True:
            job_id = await self.queue.get()
            job = self.jobs.get(job_id)
            if not job or job.status != "queued":
                continue
            try:
                await self._run(job)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if job.status != "cancelled":
                    LOG.exception("Job %s failed", job.id)
                    job.status, job.message = "error", str(e)[:500]
                    await self._notify(job, ok=False)
            finally:
                job.finished = job.finished or time.time()
                self.procs.pop(job.id, None)
                shutil.rmtree(os.path.join(WORK_DIR, job.id), ignore_errors=True)
                self._save()

    def _check_cancel(self, job: Job) -> None:
        if job.status == "cancelled":
            raise asyncio.CancelledError  # handled as a normal stop below

    async def _run(self, job: Job) -> None:
        nc = AsyncNextcloudApp()
        await nc.set_user(job.user)
        workdir = os.path.join(WORK_DIR, job.id)
        os.makedirs(workdir, exist_ok=True)
        s = ft.RenderSettings.from_dict(job.settings)
        s.validate()

        try:
            # 1) download -------------------------------------------------------
            job.status, job.message = "downloading", "Pobieranie klipów"
            local: list[str] = []
            n = len(job.files)
            for idx, remote in enumerate(job.files):
                self._check_cancel(job)
                ext = os.path.splitext(remote)[1].lower() or ".mp4"
                dst = os.path.join(workdir, f"in_{idx:04d}{ext}")
                job.message = f"Pobieranie {idx + 1}/{n}: {posixpath.basename(remote)}"
                await nc.files.download2stream(remote, dst)
                local.append(dst)
                job.progress = round(15 * (idx + 1) / n, 1)

            # 2) probe & decide ---------------------------------------------------
            self._check_cancel(job)
            infos = [await ft.probe(p) for p in local]
            for remote, info in zip(job.files, infos):
                if not info.get("video"):
                    raise RuntimeError(f"Brak strumienia wideo: {remote}")
            total = sum(i["duration"] for i in infos) or 1.0
            ok_copy, reason = ft.copy_compatibility(infos, s.container)
            use_copy = s.mode == "copy" or (s.mode == "auto" and ok_copy)
            if s.mode == "copy" and not ok_copy:
                raise RuntimeError(f"Nie da się połączyć bez przekodowania: {reason}")

            ext = s.container
            out_local = os.path.join(workdir, f"output.{ext}")
            if use_copy:
                job.mode_used = "copy"
                cmd = ft.build_copy_cmd(local, os.path.join(workdir, "list.txt"), out_local, s.container)
                job.meta = {"note": "Bez przekodowania (stream copy)"}
            else:
                job.mode_used = "reencode"
                cmd, meta = ft.build_reencode_cmd(local, infos, s, out_local)
                job.meta = meta

            # 3) render -----------------------------------------------------------
            job.status = "rendering"
            job.message = "Łączenie (kopiowanie strumieni)" if use_copy else f"Renderowanie {job.meta.get('width')}x{job.meta.get('height')} {job.meta.get('encoder')}"
            started = time.time()

            async def on_progress(frac: float) -> None:
                job.progress = round(15 + 80 * frac, 1)
                el = time.time() - started
                if frac > 0.02:
                    eta = el / frac - el
                    job.meta["eta_s"] = int(eta)
                    job.meta["speed"] = round(frac * total / el, 2) if el > 0 else None

            holder: dict = {}
            self.procs[job.id] = holder
            await ft.run_ffmpeg(cmd, total, on_progress, holder)
            self._check_cancel(job)

            # 4) upload -----------------------------------------------------------
            job.status, job.message, job.progress = "uploading", "Wysyłanie do Nextclouda", 96
            target = await self._unique_path(nc, job.output_path)
            folder = posixpath.dirname(target)
            if folder and folder != "/":
                await nc.files.makedirs(folder, exist_ok=True)
            await nc.files.upload_stream(target, out_local)
            job.result_path = target
            job.result_size = os.path.getsize(out_local)
            job.status, job.progress = "done", 100
            job.message = f"Gotowe w {int(time.time() - started)} s"
            await self._notify(job, ok=True)
        except asyncio.CancelledError:
            if job.status != "cancelled":
                raise
            job.message = "Anulowano"

    async def _unique_path(self, nc: AsyncNextcloudApp, path: str) -> str:
        base, ext = posixpath.splitext(path)
        candidate, i = path, 2
        while await nc.files.by_path(candidate) is not None:
            candidate = f"{base} ({i}){ext}"
            i += 1
        return candidate

    async def _notify(self, job: Job, ok: bool) -> None:
        try:
            nc = AsyncNextcloudApp()
            await nc.set_user(job.user)
            folder = posixpath.dirname(job.result_path or job.output_path) or "/"
            link = f"{nc.app_cfg.endpoint}/index.php/apps/files/?dir={quote(folder)}"
            if ok:
                await nc.notifications.create(
                    f"Film gotowy: {posixpath.basename(job.result_path)}",
                    f"Połączono {len(job.files)} klipów. {job.message}",
                    link=link,
                )
            else:
                await nc.notifications.create("Błąd łączenia filmów", job.message[:300], link=link)
        except Exception as e:  # noqa: BLE001
            LOG.warning("Notification failed: %s", e)
