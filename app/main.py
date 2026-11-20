"""FastAPI service: unpack a single-manifest OCI Image Layout tar into rootfs.tar.

Also: verify an original .deb against the image and attribute every
mismatching package file to the first layer where it diverged.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from . import debverify
from .sample_image import build_sample_deb, build_sample_image
from .unpacker import CHUNK, UnpackError, unpack_image

logger = logging.getLogger("oci-unpacker")

WORK_ROOT = os.environ.get(
    "UNPACK_WORKDIR", os.path.join(tempfile.gettempdir(), "oci-unpacker")
)
SAMPLE_IMAGE_PATH = os.path.join(WORK_ROOT, "sample-image.tar")
SAMPLE_DEB_PATH = os.path.join(WORK_ROOT, "sample-package.deb")


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(WORK_ROOT, exist_ok=True)
    # Drop leftovers from previous runs so a crash never leaks state between
    # requests.
    for name in os.listdir(WORK_ROOT):
        if name.startswith("req-"):
            shutil.rmtree(os.path.join(WORK_ROOT, name), ignore_errors=True)
    build_sample_image(SAMPLE_IMAGE_PATH)
    build_sample_deb(SAMPLE_DEB_PATH)
    yield


app = FastAPI(
    title="OCI Image Unpacker",
    version="1.1.0",
    description=(
        "Upload an OCI Image Layout tar containing exactly one manifest and "
        "get the reconstructed `rootfs.tar` back.\n\n"
        "* verifies blob presence, size and SHA-256, plus config `diff_ids`;\n"
        "* supports plain and gzip layers;\n"
        "* whiteouts / opaque markers only delete lower-layer content;\n"
        "* hardlink overwrite is byte-safe for the other end;\n"
        "* paths and links can never escape the per-request sandbox;\n"
        "* any missing/corrupt/illegal input fails the whole request.\n\n"
        "`POST /verify-deb` checks an original `.deb` against the image "
        "before release: package name/version/architecture must match the "
        "image's dpkg records, every package file (and hardlinks to earlier "
        "regular files) is located via the final diversions table and "
        "compared chunk by chunk, and every mismatch is attributed to the "
        "first layer (from 1) where the file stopped matching.\n\n"
        "Try it: download `GET /sample-image` (and `GET /sample-deb`), then "
        "upload them to `POST /unpack` (or `POST /verify-deb`)."
    ),
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def root():
    return {
        "service": "oci-image-unpacker",
        "docs": "/docs",
        "endpoints": {
            "unpack": "POST /unpack",
            "verify_deb": "POST /verify-deb",
            "sample_image": "GET /sample-image",
            "sample_deb": "GET /sample-deb",
            "healthz": "GET /healthz",
        },
    }


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok"}


@app.get(
    "/sample-image",
    summary="Download a sample OCI Image Layout tar",
    response_description="sample-image.tar -- a single-manifest OCI Image Layout "
    "with deletions, an opaque directory and a hardlink overwrite",
    responses={200: {"content": {"application/x-tar": {}}}},
)
def sample_image():
    if not os.path.isfile(SAMPLE_IMAGE_PATH):
        raise HTTPException(status_code=404, detail="sample image not available")
    return FileResponse(
        SAMPLE_IMAGE_PATH, media_type="application/x-tar", filename="sample-image.tar"
    )


@app.get(
    "/sample-deb",
    summary="Download the sample .deb matching the sample image",
    response_description="demo-pkg_1.0-1_amd64.deb -- the original package of "
    "the demo-pkg files inside the sample image",
    responses={200: {"content": {"application/vnd.debian.binary-package": {}}}},
)
def sample_deb():
    if not os.path.isfile(SAMPLE_DEB_PATH):
        raise HTTPException(status_code=404, detail="sample deb not available")
    return FileResponse(
        SAMPLE_DEB_PATH,
        media_type="application/vnd.debian.binary-package",
        filename="demo-pkg_1.0-1_amd64.deb",
    )


@app.post(
    "/unpack",
    summary="Unpack an OCI Image Layout tar into rootfs.tar",
    response_description="The reconstructed root filesystem as rootfs.tar",
    responses={
        200: {"content": {"application/x-tar": {}}},
        400: {
            "description": "Missing blobs, corrupt data, digest/diff_id mismatch "
            "or illegal paths -- nothing is returned."
        },
    },
)
def unpack(
    file: UploadFile = File(
        ..., description="OCI Image Layout tar containing exactly one manifest"
    ),
):
    # Every request gets its own scratch directory: requests never interfere
    # with each other, and a failed request leaves nothing behind.
    work = tempfile.mkdtemp(prefix="req-", dir=WORK_ROOT)
    try:
        upload_path = os.path.join(work, "upload.tar")
        with open(upload_path, "wb") as out:
            shutil.copyfileobj(file.file, out, CHUNK)
        rootfs_tar = unpack_image(upload_path, work)
    except UnpackError as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        logger.exception("unexpected error while unpacking")
        raise HTTPException(status_code=500, detail="internal error")
    return FileResponse(
        rootfs_tar,
        media_type="application/x-tar",
        filename="rootfs.tar",
        background=BackgroundTask(partial(shutil.rmtree, work, ignore_errors=True)),
    )


@app.post(
    "/verify-deb",
    summary="Verify an original .deb against the image, layer by layer",
    response_description="JSON report: per package file the in-package path, "
    "the checked image path, a status (一致 / 缺失 / 非普通文件 / 字节不同) "
    "and, for mismatches, the first layer (from 1) where the file diverged "
    "(从未一致 if it never matched).",
    responses={
        400: {
            "description": "Invalid image or .deb, or package "
            "name/version/architecture not matching the image's dpkg "
            "records -- only an error is returned."
        },
    },
)
def verify_deb(
    image: UploadFile = File(
        ..., description="OCI Image Layout tar containing exactly one manifest"
    ),
    deb: UploadFile = File(
        ..., description="the original .deb package to check against the image"
    ),
):
    # Same isolation as /unpack: one scratch directory per request.
    work = tempfile.mkdtemp(prefix="req-", dir=WORK_ROOT)
    try:
        image_path = os.path.join(work, "image.tar")
        with open(image_path, "wb") as out:
            shutil.copyfileobj(image.file, out, CHUNK)
        deb_path = os.path.join(work, "package.deb")
        with open(deb_path, "wb") as out:
            shutil.copyfileobj(deb.file, out, CHUNK)
        result = debverify.verify_deb(image_path, deb_path, work)
    except UnpackError as exc:
        shutil.rmtree(work, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        logger.exception("unexpected error while verifying deb")
        raise HTTPException(status_code=500, detail="internal error")
    shutil.rmtree(work, ignore_errors=True)
    return result
