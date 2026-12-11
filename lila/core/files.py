"""Lila Framework v2.0.x Asynchronous File Uploader.

- Streams files to disk in chunks (no full-file RAM spike).
- Writes into ``public/uploads`` by default, served by ``App`` at ``/uploads``.
- Returns relative URLs only (never absolute server paths).
- Blocks active SVG/HTML uploads and validates size/extensions.
"""

import asyncio
import io
import os
import re
import sys
import uuid
import mimetypes
from typing import Union, List, Set, Optional, Dict, Any

from starlette.datastructures import UploadFile

from lila.core.config import get_base_path, get_data_path
from lila.core.request import Request
from lila.core.responses import JSONResponse
from lila.core.logger import Logger

try:
    from PIL import Image, ImageOps
    HAS_PIL = True
except ImportError:
    Image = None
    ImageOps = None
    HAS_PIL = False


DEFAULT_ALLOWED_EXTENSIONS: Set[str] = {
    "txt", "pdf", "png", "jpg", "jpeg", "webp", "gif",
    "mp4", "mov", "webm", "avi", "mkv", "mp3", "wav", "ogg", "flv", "wmv",
    "csv", "xlsx", "xls", "zip", "doc", "docx",
}
DEFAULT_MAX_FILE_SIZE = 15 * 1024 * 1024  # 15 MB
_CHUNK_SIZE = 1024 * 1024

if HAS_PIL:
    # Prevent decompression bombs from exhausting RAM.
    Image.MAX_IMAGE_PIXELS = 40_000_000

_ACTIVE_SNIFF_RE = re.compile(rb"^\s*(?:<!doctype\s+html|<html\b|<svg\b|<script\b|<\?xml[^>]*>\s*<svg\b)", re.IGNORECASE)


def _matches_magic(ext: str, head: bytes) -> bool:
    """Validates file header magic bytes against the declared extension."""
    if not head:
        return False
    # Never allow disguised active HTML/SVG/script payloads for non-text uploads.
    if ext not in ("txt", "csv") and _ACTIVE_SNIFF_RE.search(head[:512]):
        return False
    if ext in ("jpg", "jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == "gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == "pdf":
        return head.lstrip(b"\xef\xbb\xbf\r\n\t ").startswith(b"%PDF-")
    if ext in ("zip", "docx", "xlsx"):
        return head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    if ext in ("doc", "xls"):
        return head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    if ext == "wav":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if ext == "avi":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI "
    if ext == "ogg":
        return head.startswith(b"OggS")
    if ext == "mp3":
        return head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if ext in ("mp4", "mov"):
        return len(head) >= 12 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free")
    if ext in ("webm", "mkv"):
        return head.startswith(b"\x1a\x45\xdf\xa3")
    if ext == "flv":
        return head.startswith(b"FLV")
    if ext == "wmv":
        return head.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11")
    return True


def sanitize_filename(filename: str) -> str:
    """Sanitizes a filename, preserving Unicode letters (Chinese, accents, ...)."""
    clean = os.path.basename(str(filename or "file"))
    name, ext = os.path.splitext(clean)
    name = re.sub(r"[^\w.\-]", "_", name, flags=re.UNICODE).strip("._") or "file"
    name = name[:80]
    unique_suffix = uuid.uuid4().hex[:8]
    ext = ext.lower().strip()
    return f"{name}_{unique_suffix}{ext}"


def _public_url(target_dir: str, filename: str) -> str:
    """Returns a URL that App actually serves for the uploaded file."""
    public_root = os.path.realpath(get_base_path("public"))
    uploads_root = os.path.join(public_root, "uploads")
    real_target = os.path.realpath(target_dir)
    if getattr(sys, "frozen", False):
        data_uploads = os.path.realpath(get_data_path("uploads"))
        if real_target == data_uploads or real_target.startswith(data_uploads + os.sep):
            relative = os.path.relpath(real_target, data_uploads).replace("\\", "/")
            prefix = "" if relative == "." else relative + "/"
            return f"/uploads/{prefix}{filename}"
    if real_target == uploads_root or real_target.startswith(uploads_root + os.sep):
        relative = os.path.relpath(real_target, uploads_root).replace("\\", "/")
        prefix = "" if relative == "." else relative + "/"
        return f"/uploads/{prefix}{filename}"
    if real_target == public_root:
        return f"/public/{filename}"
    if real_target.startswith(public_root + os.sep):
        relative = os.path.relpath(real_target, public_root).replace("\\", "/")
        return f"/public/{relative}/{filename}"
    return f"/uploads/{filename}"


def _convert_and_save_webp(content: bytes, webp_path: str, quality: int) -> int:
    with Image.open(io.BytesIO(content)) as img:
        img.load()
        transposed = ImageOps.exif_transpose(img) if ImageOps is not None else img
        mode = "RGBA" if transposed.mode in ("RGBA", "LA", "P") else "RGB"
        if transposed.mode != mode:
            transposed = transposed.convert(mode)
        transposed.save(webp_path, "WEBP", quality=int(quality))
    return os.path.getsize(webp_path)


async def _stream_to_disk(
    item: UploadFile, dest_path: str, max_size: int, ext: str = "", validate_magic: bool = True
) -> int:
    total = 0
    tmp_path = f"{dest_path}.part"
    fh = await asyncio.to_thread(open, tmp_path, "wb")
    try:
        checked_magic = False
        while True:
            chunk = await item.read(_CHUNK_SIZE)
            if not chunk:
                break
            if not checked_magic:
                checked_magic = True
                if validate_magic and ext and not _matches_magic(ext, chunk[:512]):
                    raise ValueError("invalid_magic")
            total += len(chunk)
            if total > max_size:
                raise ValueError("too_large")
            await asyncio.to_thread(fh.write, chunk)
        await asyncio.to_thread(fh.close)
        fh = None
        if total == 0:
            raise ValueError("empty")
        await asyncio.to_thread(os.replace, tmp_path, dest_path)
        return total
    finally:
        if fh is not None:
            try:
                await asyncio.to_thread(fh.close)
            except Exception:
                pass
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _rollback_paths(paths: List[str]) -> None:
    for path in paths:
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


async def upload(
    request: Request,
    name_file: str = "file",
    upload_dir: Optional[str] = None,
    allowed_extensions: Optional[Set[str]] = None,
    max_file_size: Optional[int] = None,
    convert_to_webp: bool = False,
    webp_quality: int = 80,
    folder: Optional[str] = None,
    storage_driver: Optional[str] = None,
    validate_magic: bool = True,
) -> Union[JSONResponse, Dict[str, Any]]:
    """Handles async file uploads with validation and optional WebP optimization.

    ``STORAGE_DRIVER=s3`` (or ``storage_driver="s3"``) sends the validated files
    to the bucket (``lila.core.storage``) and returns its URL plus ``key``;
    ``folder`` groups them (``avatars/``) in the bucket or under public/uploads.
    """
    from lila.core.config import ENV_CONFIG
    from lila.core.storage import clean_key

    if request.method != "POST":
        return JSONResponse({"success": False, "message": "Method not allowed. Use POST."}, status_code=405)

    content_type = request.headers.get("content-type", "").lower()
    if "multipart/form-data" not in content_type:
        return JSONResponse(
            {"success": False, "message": "Expected multipart/form-data content type."}, status_code=400
        )

    driver = (storage_driver or str(ENV_CONFIG.get("STORAGE_DRIVER", "local") or "local")).lower()
    remote = driver != "local" and not upload_dir
    folder_key = clean_key(folder or "")
    if remote:
        import tempfile

        target_dir = tempfile.mkdtemp(prefix="lila-upload-")
    elif upload_dir:
        target_dir = upload_dir
    elif getattr(sys, "frozen", False):
        target_dir = get_data_path("uploads")
    else:
        target_dir = get_base_path("public", "uploads")
    if folder_key and not remote:
        target_dir = os.path.join(target_dir, folder_key)
    allowed = {str(ext).lower().lstrip(".") for ext in (allowed_extensions or DEFAULT_ALLOWED_EXTENSIONS)}
    max_size = int(max_file_size or DEFAULT_MAX_FILE_SIZE)
    written_paths: List[str] = []

    try:
        try:
            await asyncio.to_thread(os.makedirs, target_dir, exist_ok=True)
            form = await request.form()
            if hasattr(form, "getlist"):
                items = form.getlist(name_file)
            else:
                value = form.get(name_file)
                items = value if isinstance(value, list) else ([value] if value else [])
        except Exception as exc:
            Logger.error(f"File upload form parse error: {exc}", exception=exc)
            return JSONResponse({"success": False, "message": "Invalid multipart payload."}, status_code=400)

        if not items:
            return JSONResponse(
                {"success": False, "message": f"No file provided with field name '{name_file}'."}, status_code=400
            )

        saved_files: List[dict] = []
        for item in items:
            if not isinstance(item, UploadFile):
                continue
            raw_filename = item.filename or "uploaded_file"
            ext = raw_filename.rsplit(".", 1)[-1].lower() if "." in raw_filename else ""
            if ext not in allowed:
                _rollback_paths(written_paths)
                return JSONResponse(
                    {"success": False, "message": f"File extension '.{ext}' is not permitted."}, status_code=400
                )

            safe_name = sanitize_filename(raw_filename)
            dest_path = os.path.join(target_dir, safe_name)

            try:
                if convert_to_webp and HAS_PIL and ext in ("jpg", "jpeg", "png"):
                    content = await item.read(max_size + 1)
                    if len(content) > max_size:
                        _rollback_paths(written_paths)
                        return JSONResponse(
                            {"success": False, "message": f"File exceeds maximum allowed size ({max_size // (1024 * 1024)}MB)."},
                            status_code=400,
                        )
                    if not content:
                        _rollback_paths(written_paths)
                        return JSONResponse({"success": False, "message": "Uploaded file is empty."}, status_code=400)
                    if validate_magic and not _matches_magic(ext, content[:512]):
                        _rollback_paths(written_paths)
                        return JSONResponse(
                            {"success": False, "message": f"File content does not match '.{ext}' format."},
                            status_code=400,
                        )
                    webp_name = os.path.splitext(safe_name)[0] + ".webp"
                    webp_path = os.path.join(target_dir, webp_name)
                    try:
                        webp_size = await asyncio.to_thread(_convert_and_save_webp, content, webp_path, int(webp_quality))
                    except Exception as img_err:
                        Logger.warning(f"WebP conversion rejected invalid image: {img_err}")
                        _rollback_paths(written_paths + [webp_path])
                        return JSONResponse(
                            {"success": False, "message": "Uploaded image is invalid or corrupt."}, status_code=400
                        )
                    written_paths.append(webp_path)
                    saved_files.append({
                        "original_name": raw_filename,
                        "saved_name": webp_name,
                        "size": webp_size,
                        "mime": "image/webp",
                        "url": _public_url(target_dir, webp_name),
                    })
                    await item.close()
                    continue
                else:
                    size = await _stream_to_disk(item, dest_path, max_size, ext=ext, validate_magic=validate_magic)
                    written_paths.append(dest_path)
            except ValueError as exc:
                _rollback_paths(written_paths)
                reason = str(exc)
                if reason == "too_large":
                    return JSONResponse(
                        {"success": False, "message": f"File exceeds maximum allowed size ({max_size // (1024 * 1024)}MB)."},
                        status_code=400,
                    )
                if reason == "invalid_magic":
                    return JSONResponse(
                        {"success": False, "message": f"File content does not match '.{ext}' format."},
                        status_code=400,
                    )
                return JSONResponse({"success": False, "message": "Uploaded file is empty."}, status_code=400)
            except Exception as exc:
                _rollback_paths(written_paths)
                Logger.error(f"File upload write error: {exc}", exception=exc)
                return JSONResponse({"success": False, "message": "Upload failed."}, status_code=500)

            mime_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            saved_files.append({
                "original_name": raw_filename,
                "saved_name": safe_name,
                "size": size,
                "mime": mime_type,
                "url": _public_url(target_dir, safe_name),
            })
            await item.close()

        if remote:
            from lila.core.storage import storage

            try:
                store = storage(driver)
                for info in saved_files:
                    key = f"{folder_key}/{info['saved_name']}" if folder_key else info["saved_name"]
                    info["url"] = await store.put_file_async(os.path.join(target_dir, info["saved_name"]), key, info["mime"])
                    info["key"] = key
            except Exception as exc:
                Logger.error(f"File upload to {driver} storage failed: {exc}", exception=exc)
                return JSONResponse({"success": False, "message": "Upload failed."}, status_code=500)

        if len(saved_files) == 1:
            return {"success": True, **saved_files[0]}
        return {"success": True, "files": saved_files}
    finally:
        if remote:
            import shutil

            shutil.rmtree(target_dir, ignore_errors=True)
