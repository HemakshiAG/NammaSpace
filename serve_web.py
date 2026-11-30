# Local HTTP Server for Namma Space with Autonomous Reconstruction Pipeline
import email.message
import email.parser
import email.policy
import http.server
import json
import mimetypes
import os
import shutil
import socket
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import pipeline_worker

# MIME types configuration
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("application/octet-stream", ".splat")
mimetypes.add_type("application/octet-stream", ".ksplat")
mimetypes.add_type("application/octet-stream", ".ply")

ROOT_DIR = Path(__file__).parent.resolve()
WEB_DIR = ROOT_DIR / "web"
UPLOADS_DIR = ROOT_DIR / "uploads"
JOBS_DIR = UPLOADS_DIR / "jobs"
JOBS_FILE = UPLOADS_DIR / "jobs.json"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # 500 MB safety ceiling
ALLOWED_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".zip", ".splat", ".ksplat", ".ply"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi"}
SCENE_ASSETS = ["scene.splat", "scene.ksplat", "scene.ply", "cameras.json", "quality_report.json", "nav_data.json"]

# Global pipeline state
PIPELINE_STATE = {
    "job_id": None,
    "status": "idle",       # "idle", "processing", "completed", "error"
    "stage": "",
    "progress": 0,
    "message": "Ready for video upload.",
    "details": None,
    "error": None,
}
STATE_LOCK = threading.Lock()


def _load_jobs() -> list[dict]:
    if not JOBS_FILE.exists():
        return []
    try:
        data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_jobs(jobs: list[dict]) -> None:
    tmp = JOBS_FILE.with_name("jobs.json.tmp")
    tmp.write_text(json.dumps(jobs[:30], indent=2), encoding="utf-8")
    os.replace(tmp, JOBS_FILE)


def _reconcile_interrupted_jobs() -> int:
    """Transition stale 'processing' jobs left by crashes/restarts to 'interrupted'."""
    with STATE_LOCK:
        jobs = _load_jobs()
        changed = 0
        now_ts = int(time.time())
        for j in jobs:
            if j.get("status") == "processing":
                j["status"] = "interrupted"
                j["completed_at"] = now_ts
                j["error"] = "Server restarted before reconstruction completed. Re-upload or retry."
                changed += 1
        if changed:
            _save_jobs(jobs)
        return changed


def _record_job_create(job_id: str, filename: str, job_type: str, size_mb: float) -> None:
    with STATE_LOCK:
        jobs = _load_jobs()
        entry = {
            "job_id": job_id,
            "filename": filename,
            "type": job_type,
            "size_mb": round(size_mb, 2),
            "status": "processing",
            "created_at": int(time.time()),
            "completed_at": None,
            "details": None,
            "error": None,
        }
        jobs.insert(0, entry)
        _save_jobs(jobs)


def _record_job_finish(job_id: str | None, status: str, details=None, error=None) -> None:
    if not job_id:
        return
    with STATE_LOCK:
        jobs = _load_jobs()
        for j in jobs:
            if j.get("job_id") == job_id:
                j["status"] = status
                j["completed_at"] = int(time.time())
                j["details"] = details
                j["error"] = error
                break
        _save_jobs(jobs)


def _snapshot_web_assets_for_job(job_id: str) -> list[str]:
    job_out = JOBS_DIR / job_id
    job_out.mkdir(parents=True, exist_ok=True)
    saved = []
    for name in SCENE_ASSETS:
        src = WEB_DIR / name
        if src.exists():
            _atomic_copy_file(src, job_out / name)
            saved.append(name)
    return saved


def _activate_job_assets(job_id: str) -> dict:
    job_out = (JOBS_DIR / Path(job_id).name).resolve()
    if not job_out.is_relative_to(JOBS_DIR.resolve()) or not job_out.exists():
        raise FileNotFoundError(f"Job '{job_id}' assets not found.")
    activated = []
    for name in SCENE_ASSETS:
        src = job_out / name
        dst = WEB_DIR / name
        if src.exists():
            _atomic_copy_file(src, dst)
            activated.append(name)
        elif name in {"scene.ksplat", "scene.ply", "quality_report.json", "nav_data.json"} and dst.exists():
            dst.unlink()
    scene_file = "scene.ksplat" if "scene.ksplat" in activated else ("scene.ply" if "scene.ply" in activated else "scene.splat")
    return {"job_id": job_id, "activated": activated, "scene": scene_file}


def update_status(stage: str, progress: int, message: str, details=None, error=None, job_id=None):
    with STATE_LOCK:
        if job_id is not None:
            PIPELINE_STATE["job_id"] = job_id
        PIPELINE_STATE["stage"] = stage
        PIPELINE_STATE["progress"] = progress
        PIPELINE_STATE["message"] = message
        if stage == "completed":
            PIPELINE_STATE["status"] = "completed"
            PIPELINE_STATE["error"] = None
        elif stage == "error":
            PIPELINE_STATE["status"] = "error"
            PIPELINE_STATE["error"] = error
        else:
            PIPELINE_STATE["status"] = "processing"
            PIPELINE_STATE["error"] = None
        if details is not None:
            PIPELINE_STATE["details"] = details


CHUNK_SIZE = 1024 * 1024  # 1 MB streaming chunks


def _stream_uploaded_file(rfile, headers, content_length: int) -> Path:
    """
    Stream HTTP upload body to disk in 1 MB chunks so large videos never allocate
    hundreds of MB in RAM. Supports both multipart/form-data and raw body + X-Filename.
    """
    content_type = headers.get("Content-Type", "")
    fd, raw_tmp_str = tempfile.mkstemp(prefix="upload_raw_", dir=str(UPLOADS_DIR))
    raw_tmp = Path(raw_tmp_str)

    try:
        remaining = content_length
        with os.fdopen(fd, "wb") as tmp_f:
            while remaining > 0:
                chunk = rfile.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise ValueError("Unexpected EOF while reading upload stream.")
                tmp_f.write(chunk)
                remaining -= len(chunk)

        if "multipart/form-data" not in content_type:
            raw_name = headers.get("X-Filename", "uploaded_video.mp4")
            target_path = _sanitize_upload_filename(raw_name)
            os.replace(raw_tmp, target_path)
            return target_path

        msg_ct = email.message.Message()
        msg_ct["content-type"] = content_type
        boundary = msg_ct.get_param("boundary")
        if not boundary:
            raise ValueError("Missing multipart boundary.")
        boundary_bytes = boundary.encode("latin1")
        start_marker = b"--" + boundary_bytes
        end_delim = b"\r\n--" + boundary_bytes

        with open(raw_tmp, "rb") as rf:
            head_buf = rf.read(65536)
            pos = 0
            payload_start = None
            raw_filename = None

            while True:
                b_idx = head_buf.find(start_marker, pos)
                if b_idx == -1:
                    break
                line_end = head_buf.find(b"\r\n", b_idx)
                if line_end == -1:
                    break
                hdr_end = head_buf.find(b"\r\n\r\n", line_end + 2)
                if hdr_end == -1:
                    break

                part_hdr_bytes = head_buf[line_end + 2:hdr_end]
                part_msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(
                    part_hdr_bytes + b"\r\n\r\n"
                )
                fn = part_msg.get_filename()
                if fn:
                    raw_filename = fn
                    payload_start = hdr_end + 4
                    break
                pos = hdr_end + 4

            if raw_filename is None or payload_start is None:
                raise ValueError("No valid file field found in multipart payload.")

            target_path = _sanitize_upload_filename(raw_filename)
            part_tmp = target_path.with_name(target_path.name + ".part")
            rf.seek(payload_start)

            overlap = len(end_delim) - 1
            carry = b""
            found_end = False
            try:
                with open(part_tmp, "wb") as wf:
                    while True:
                        chunk = rf.read(CHUNK_SIZE)
                        if not chunk:
                            if carry:
                                wf.write(carry)
                            break
                        buf = carry + chunk
                        d_idx = buf.find(end_delim)
                        if d_idx != -1:
                            wf.write(buf[:d_idx])
                            found_end = True
                            break
                        if len(buf) > overlap:
                            wf.write(buf[:-overlap])
                            carry = buf[-overlap:]
                        else:
                            carry = buf
                if not found_end:
                    raise ValueError("Malformed multipart payload: closing boundary missing.")
                os.replace(part_tmp, target_path)
            except Exception:
                part_tmp.unlink(missing_ok=True)
                raise

        return target_path
    finally:
        raw_tmp.unlink(missing_ok=True)


def _sanitize_upload_filename(raw_filename: str) -> Path:
    """Strip directory components and verify target stays inside UPLOADS_DIR."""
    clean_name = Path(raw_filename.replace("\\", "/")).name.strip()
    if not clean_name or clean_name in {".", ".."} or clean_name.startswith("."):
        raise ValueError("Invalid filename.")

    ext = Path(clean_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported format: {ext or '(none)'}")

    target_path = (UPLOADS_DIR / clean_name).resolve()
    if not target_path.is_relative_to(UPLOADS_DIR.resolve()):
        raise ValueError("Invalid upload path.")
    return target_path


def _atomic_copy_stream(src_stream, dst_path: Path) -> None:
    tmp_path = dst_path.with_name(dst_path.name + ".tmp")
    with open(tmp_path, "wb") as dst:
        shutil.copyfileobj(src_stream, dst)
    os.replace(tmp_path, dst_path)


def _atomic_copy_file(src_path: Path, dst_path: Path) -> None:
    tmp_path = dst_path.with_name(dst_path.name + ".tmp")
    shutil.copy2(src_path, tmp_path)
    os.replace(tmp_path, dst_path)


def run_pipeline_thread(video_path: Path, job_id: str):
    try:
        def worker_callback(stage, pct, msg):
            update_status(stage, pct, msg)

        result = pipeline_worker.process_video_pipeline(video_path, WEB_DIR, callback=worker_callback)
        saved = _snapshot_web_assets_for_job(job_id)
        result["saved_assets"] = saved
        _record_job_finish(job_id, "completed", details=result)
        update_status("completed", 100, "Reconstruction Complete! 3D twin ready.", details=result)
    except Exception as e:
        import traceback
        traceback.print_exc()
        _record_job_finish(job_id, "error", error=str(e))
        update_status("error", 0, f"Reconstruction failed: {str(e)}", error=str(e))


class NammaSpaceHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def end_headers(self):
        # Mandatory headers for SharedArrayBuffer & WebAssembly multi-threaded sorting
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "credentialless")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        super().end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/status":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            with STATE_LOCK:
                data = json.dumps(PIPELINE_STATE).encode("utf-8")
            self.wfile.write(data)
            return

        if parsed.path == "/api/jobs":
            with STATE_LOCK:
                jobs = _load_jobs()
            self.send_json_response({"jobs": jobs})
            return

        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/jobs/activate":
            with STATE_LOCK:
                if PIPELINE_STATE["status"] == "processing":
                    self.send_json_response({"success": False, "error": "Cannot switch scene while processing."}, status=409)
                    return
            try:
                length = int(self.headers.get("Content-Length", 0))
                req_json = json.loads(self.rfile.read(min(length, 65536)).decode("utf-8"))
                job_id = str(req_json.get("job_id", "")).strip()
                res = _activate_job_assets(job_id)
                update_status("completed", 100, f"Activated job {job_id} ({res['scene']})", details=res, job_id=job_id)
                self.send_json_response({"success": True, **res})
            except FileNotFoundError as e:
                self.send_json_response({"success": False, "error": str(e)}, status=404)
            except Exception as e:
                self.send_json_response({"success": False, "error": str(e)}, status=400)
            return

        if parsed.path != "/api/upload":
            self.send_error(404, "Unknown endpoint")
            return

        with STATE_LOCK:
            if PIPELINE_STATE["status"] == "processing":
                self.send_json_response(
                    {"success": False, "error": "A reconstruction job is already in progress."},
                    status=409,
                )
                return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self.send_json_response({"success": False, "error": "Invalid Content-Length"}, status=400)
            return

        if content_length <= 0:
            self.send_json_response({"success": False, "error": "Empty payload"}, status=400)
            return
        if content_length > MAX_UPLOAD_BYTES:
            self.send_json_response(
                {"success": False, "error": f"Payload exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit"},
                status=413,
            )
            return

        try:
            target_path = _stream_uploaded_file(self.rfile, self.headers, content_length)
        except ValueError as e:
            self.send_json_response({"success": False, "error": str(e)}, status=400)
            return

        ext = target_path.suffix.lower()
        file_size_mb = target_path.stat().st_size / (1024 * 1024)
        job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        _record_job_create(job_id, target_path.name, ext.lstrip("."), file_size_mb)

        # Handle direct ZIP upload (Unpack .splat/.ksplat/.ply, cameras.json, quality_report.json, nav_data.json atomically)
        if ext == ".zip":
            update_status("unpacking", 50, "Unpacking 3D Gaussian twin assets...", job_id=job_id)
            try:
                extracted_scenes = set()
                extracted_cameras = False
                with zipfile.ZipFile(target_path, "r") as z:
                    valid_members = []
                    has_scene_member = False
                    for item in z.infolist():
                        if item.is_dir():
                            continue
                        member_name = Path(item.filename.replace("\\", "/")).name
                        if not member_name or member_name.startswith("._") or "__MACOSX" in item.filename:
                            continue
                        member_ext = Path(member_name).suffix.lower()
                        lower_name = member_name.lower()
                        if member_ext in {".splat", ".ksplat", ".ply"}:
                            has_scene_member = True
                            valid_members.append((item, "scene" + member_ext, member_ext))
                        elif lower_name in {"cameras.json", "quality_report.json", "nav_data.json"}:
                            valid_members.append((item, lower_name, member_ext))

                    if not has_scene_member:
                        raise ValueError("ZIP archive does not contain a .splat, .ksplat, or .ply scene file.")

                    # Clear stale spatial twin files from previous scenes before unpacking new bundle
                    for stale_name in SCENE_ASSETS:
                        stale_path = WEB_DIR / stale_name
                        if stale_path.exists():
                            try:
                                stale_path.unlink()
                            except OSError:
                                pass

                    for item, dst_name, member_ext in valid_members:
                        with z.open(item) as src:
                            _atomic_copy_stream(src, WEB_DIR / dst_name)
                        if member_ext in {".splat", ".ksplat", ".ply"}:
                            extracted_scenes.add(dst_name)
                        elif dst_name == "cameras.json":
                            extracted_cameras = True

                # Prefer fastest interactive stream first while keeping Studio Master (.ply) available via switch
                if "scene.ksplat" in extracted_scenes:
                    extracted_scene = "scene.ksplat"
                elif "scene.splat" in extracted_scenes:
                    extracted_scene = "scene.splat"
                else:
                    extracted_scene = "scene.ply"

                saved = _snapshot_web_assets_for_job(job_id)
                details = {"scene": extracted_scene, "cameras": extracted_cameras, "saved_assets": saved}
                _record_job_finish(job_id, "completed", details=details)
                update_status(
                    "completed",
                    100,
                    f"Pre-packaged 3D twin loaded ({extracted_scene}) & set as active demo!",
                    details=details,
                )
                self.send_json_response(
                    {"success": True, "type": "zip", "job_id": job_id, "scene": extracted_scene, "saved_assets": saved, "message": "Assets extracted"}
                )
            except Exception as e:
                _record_job_finish(job_id, "error", error=str(e))
                update_status("error", 0, f"Failed to unpack zip: {e}", error=str(e))
                self.send_json_response({"success": False, "error": str(e)}, status=500)
            return

        elif ext in {".splat", ".ksplat", ".ply"}:
            dst_name = "scene" + ext
            _atomic_copy_file(target_path, WEB_DIR / dst_name)
            saved = _snapshot_web_assets_for_job(job_id)
            details = {"scene": dst_name, "saved_assets": saved}
            _record_job_finish(job_id, "completed", details=details)
            update_status(
                "completed",
                100,
                f"3D scene loaded directly ({dst_name})!",
                details=details,
                job_id=job_id,
            )
            self.send_json_response({"success": True, "type": ext.lstrip("."), "job_id": job_id, "scene": dst_name})
            return

        # Handle Video Upload (.mp4, .mov, etc.)
        elif ext in VIDEO_EXTENSIONS:
            update_status(
                "queued",
                5,
                f"Video '{target_path.name}' uploaded ({file_size_mb:.1f} MB). Starting pipeline...",
                job_id=job_id,
            )
            threading.Thread(target=run_pipeline_thread, args=(target_path, job_id), daemon=True).start()
            self.send_json_response({"success": True, "type": "video", "job_id": job_id, "filename": target_path.name})
            return

    def send_json_response(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode("utf-8"))

    def log_message(self, format, *args):
        pass


def find_available_port(start_port=8080):
    for p in range(start_port, start_port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return start_port


if __name__ == "__main__":
    reconciled = _reconcile_interrupted_jobs()
    if reconciled:
        print(f"Recovered {reconciled} stale 'processing' job(s) -> 'interrupted'.", flush=True)
    port = find_available_port(8080)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), NammaSpaceHandler)
    print("=" * 70, flush=True)
    print("  NAMMA SPACE AUTONOMOUS WEB PORTAL & PIPELINE", flush=True)
    print(f"  Live Server: http://127.0.0.1:{port}/index.html", flush=True)
    print(f"  Direct Video Upload API: http://127.0.0.1:{port}/api/upload", flush=True)
    print("=" * 70, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer terminated.", flush=True)
