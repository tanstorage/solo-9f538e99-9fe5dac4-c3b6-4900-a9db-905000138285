"""Build the sample OCI Image Layout tar and the sample .deb.

The sample image has two layers (layer 1 gzip-compressed, layer 2 a plain
tar) and exercises every tricky behaviour of the unpacker:

* plain deletions via ``.wh.<name>`` whiteouts;
* an opaque directory (``.wh..wh..opq``) that hides lower-layer content
  while same-layer additions survive;
* a whiteout that appears *after* the same-layer file it names -- the new
  file must survive because whiteouts only delete lower-layer content;
* one end of a hardlink pair being overwritten -- the other end must keep
  its original bytes;
* relative and absolute symlinks;
* permission bits (0755 executables, 0600 secrets, 0700 directory).

It also carries dpkg metadata and files of a fictional ``demo-pkg`` so the
``POST /verify-deb`` flow can be tried end to end with the sample .deb
built by :func:`build_sample_deb`:

* ``usr/bin/demo-tool`` matches the .deb in layer 1 and is overwritten with
  different bytes in layer 2 (status 字节不同, diverged at layer 2);
* ``usr/share/demo-pkg/data.txt`` is deleted by a layer-2 whiteout
  (status 缺失, diverged at layer 2);
* ``usr/bin/demo-ok`` is deleted and restored byte-identically within
  layer 2 -- still 一致, no divergence is recorded;
* ``usr/bin/demo-ok-hard`` is a hardlink to ``usr/bin/demo-ok`` in both
  the .deb and the image;
* ``usr/bin/demo-diverted`` is locally diverted to
  ``usr/bin/demo-diverted.real`` via ``/var/lib/dpkg/diversions``;
* ``lib/demo-lib.so.1`` resolves through the intermediate-directory
  symlink ``lib -> usr/lib`` to ``usr/lib/demo-lib.so.1``.

Expected final rootfs (unpacker demo files)::

    app/data/keep.txt       "keep me\n"
    app/data/rebuilt.txt    "rebuilt: new\n"      (same-layer whiteout must not delete it)
    bin/tool                "tool-v2\n"  mode 0755 (overwritten end of the hardlink pair)
    bin/tool-link           "tool-v1\n"            (other end keeps original bytes)
    bin/tool-alias          symlink -> "tool"
    etc/motd                "hello from sample image\n"
    etc/motd-link           symlink -> "/etc/motd"
    secret/public.txt       "now public\n"         (opaque dir: token.txt is gone)

Removed from the lower layer: ``app/config.txt``, ``app/data/remove.txt``,
``secret/token.txt``.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile

MT_INDEX = "application/vnd.oci.image.index.v1+json"
MT_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
MT_CONFIG = "application/vnd.oci.image.config.v1+json"
MT_LAYER = "application/vnd.oci.image.layer.v1.tar"
MT_LAYER_GZ = "application/vnd.oci.image.layer.v1.tar+gzip"

FIXED_MTIME = 1_700_000_000  # deterministic output

DPKG_STATUS = """\
Package: demo-pkg
Status: install ok installed
Priority: optional
Architecture: amd64
Version: 1.0-1
Description: sample package for POST /verify-deb

Package: other-pkg
Status: install ok installed
Priority: optional
Architecture: amd64
Version: 2.3-1
Description: another installed package
"""

# one local diversion (owner ':'): every package, demo-pkg included, finds
# /usr/bin/demo-diverted at /usr/bin/demo-diverted.real instead
DPKG_DIVERSIONS = """\
/usr/bin/demo-diverted
/usr/bin/demo-diverted.real
:
"""

SAMPLE_DEB_FILES = [
    ("usr/bin/demo-tool", b"demo-tool v1\n"),
    ("usr/bin/demo-ok", b"demo-ok\n"),
    ("usr/bin/demo-diverted", b"diverted content\n"),
    ("usr/share/demo-pkg/data.txt", b"demo data\n"),
    ("lib/demo-lib.so.1", b"demo lib v1\n"),
]
SAMPLE_DEB_HARDLINKS = [("usr/bin/demo-ok-hard", "usr/bin/demo-ok")]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ti(name, type_, mode, size=0, linkname=""):
    ti = tarfile.TarInfo(name)
    ti.type = type_
    ti.mode = mode
    ti.mtime = FIXED_MTIME
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.size = size
    ti.linkname = linkname
    return ti


def _add_file(tf, name, data: bytes, mode=0o644):
    tf.addfile(_ti(name, tarfile.REGTYPE, mode, size=len(data)), io.BytesIO(data))


def _add_dir(tf, name, mode=0o755):
    tf.addfile(_ti(name, tarfile.DIRTYPE, mode))


def _add_symlink(tf, name, target):
    tf.addfile(_ti(name, tarfile.SYMTYPE, 0o777, linkname=target))


def _add_hardlink(tf, name, target):
    tf.addfile(_ti(name, tarfile.LNKTYPE, 0o644, linkname=target))


def _add_whiteout(tf, name):
    _add_file(tf, name, b"", 0o000)


def _layer1_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        _add_dir(tf, "etc")
        _add_file(tf, "etc/motd", b"hello from sample image\n")
        _add_dir(tf, "bin")
        _add_file(tf, "bin/tool", b"tool-v1\n", 0o755)
        _add_hardlink(tf, "bin/tool-link", "bin/tool")
        _add_dir(tf, "app")
        _add_file(tf, "app/config.txt", b"config v1\n")
        _add_dir(tf, "app/data")
        _add_file(tf, "app/data/keep.txt", b"keep me\n")
        _add_file(tf, "app/data/remove.txt", b"remove me\n")
        _add_file(tf, "app/data/rebuilt.txt", b"rebuilt: old\n")
        _add_dir(tf, "secret", 0o700)
        _add_file(tf, "secret/token.txt", b"secret-token\n", 0o600)
        # dpkg metadata + demo-pkg files for POST /verify-deb
        _add_dir(tf, "var")
        _add_dir(tf, "var/lib")
        _add_dir(tf, "var/lib/dpkg")
        _add_file(tf, "var/lib/dpkg/status", DPKG_STATUS.encode())
        _add_file(tf, "var/lib/dpkg/diversions", DPKG_DIVERSIONS.encode())
        _add_dir(tf, "usr")
        _add_dir(tf, "usr/bin")
        _add_file(tf, "usr/bin/demo-tool", b"demo-tool v1\n", 0o755)
        _add_file(tf, "usr/bin/demo-ok", b"demo-ok\n")
        _add_hardlink(tf, "usr/bin/demo-ok-hard", "usr/bin/demo-ok")
        _add_file(tf, "usr/bin/demo-diverted.real", b"diverted content\n")
        _add_dir(tf, "usr/share")
        _add_dir(tf, "usr/share/demo-pkg")
        _add_file(tf, "usr/share/demo-pkg/data.txt", b"demo data\n")
        _add_symlink(tf, "lib", "usr/lib")
        _add_dir(tf, "usr/lib")
        _add_file(tf, "usr/lib/demo-lib.so.1", b"demo lib v1\n")
    return buf.getvalue()


def _layer2_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        # plain whiteouts: delete lower-layer files
        _add_whiteout(tf, "app/data/.wh.remove.txt")
        _add_whiteout(tf, "app/.wh.config.txt")
        # opaque directory: hide everything the lower layers put into secret/
        _add_whiteout(tf, "secret/.wh..wh..opq")
        _add_file(tf, "secret/public.txt", b"now public\n")
        # overwrite ONE end of the bin/tool <-> bin/tool-link hardlink pair
        _add_file(tf, "bin/tool", b"tool-v2\n", 0o755)
        _add_symlink(tf, "bin/tool-alias", "tool")
        _add_symlink(tf, "etc/motd-link", "/etc/motd")
        # same-layer new file followed by its own whiteout: the whiteout only
        # affects lower layers, so the new content must survive
        _add_file(tf, "app/data/rebuilt.txt", b"rebuilt: new\n")
        _add_whiteout(tf, "app/data/.wh.rebuilt.txt")
        # /verify-deb demo: tamper with one package file, delete another,
        # and delete+restore a third one byte-identically in the same layer
        _add_file(tf, "usr/bin/demo-tool", b"demo-tool v1 TAMPERED\n", 0o755)
        _add_whiteout(tf, "usr/share/demo-pkg/.wh.data.txt")
        _add_whiteout(tf, "usr/bin/.wh.demo-ok")
        _add_file(tf, "usr/bin/demo-ok", b"demo-ok\n")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# generic single-manifest OCI Image Layout tar builder
# ---------------------------------------------------------------------------


def assemble_layout(layers) -> bytes:
    """Assemble a single-manifest OCI Image Layout tar (returned as bytes).

    *layers*: list of ``(media_type, stored_blob, plain_tar)`` in order;
    for uncompressed layers ``stored_blob is plain_tar``.
    """
    config = {
        "architecture": "amd64",
        "os": "linux",
        "created": "2026-01-01T00:00:00Z",
        "rootfs": {
            "type": "layers",
            "diff_ids": [f"sha256:{_sha256(plain)}" for _, _, plain in layers],
        },
        "history": [
            {"created": f"2026-01-01T00:00:{i:02d}Z", "comment": f"layer {i + 1}"}
            for i in range(len(layers))
        ],
    }
    config_b = json.dumps(config, sort_keys=True).encode()

    manifest = {
        "schemaVersion": 2,
        "mediaType": MT_MANIFEST,
        "config": {
            "mediaType": MT_CONFIG,
            "digest": f"sha256:{_sha256(config_b)}",
            "size": len(config_b),
        },
        "layers": [
            {
                "mediaType": media_type,
                "digest": f"sha256:{_sha256(blob)}",
                "size": len(blob),
            }
            for media_type, blob, _ in layers
        ],
    }
    manifest_b = json.dumps(manifest, sort_keys=True).encode()

    index = {
        "schemaVersion": 2,
        "mediaType": MT_INDEX,
        "manifests": [{
            "mediaType": MT_MANIFEST,
            "digest": f"sha256:{_sha256(manifest_b)}",
            "size": len(manifest_b),
            "annotations": {"org.opencontainers.image.ref.name": "sample:latest"},
        }],
    }
    index_b = json.dumps(index, sort_keys=True).encode()

    blobs = {f"blobs/sha256/{_sha256(config_b)}": config_b,
             f"blobs/sha256/{_sha256(manifest_b)}": manifest_b}
    for _, blob, _ in layers:
        blobs[f"blobs/sha256/{_sha256(blob)}"] = blob

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        _add_file(tf, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        _add_file(tf, "index.json", index_b)
        _add_dir(tf, "blobs")
        _add_dir(tf, "blobs/sha256")
        for name in sorted(blobs):
            _add_file(tf, name, blobs[name])
    return buf.getvalue()


def build_sample_image(dest_path: str) -> None:
    layer1 = _layer1_tar()
    layer2 = _layer2_tar()
    layer1_gz = gzip.compress(layer1, compresslevel=9, mtime=FIXED_MTIME)
    data = assemble_layout([
        (MT_LAYER_GZ, layer1_gz, layer1),
        (MT_LAYER, layer2, layer2),
    ])
    tmp = dest_path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest_path)


# ---------------------------------------------------------------------------
# .deb builder (sample package + test helper)
# ---------------------------------------------------------------------------


def build_ar(members) -> bytes:
    """A minimal GNU ar archive from [(name, data_bytes)]."""
    out = io.BytesIO()
    out.write(b"!<arch>\n")
    for name, data in members:
        header = (
            f"{name + '/':<16}{FIXED_MTIME:<12}{0:<6}{0:<6}"
            f"{0o100644:<8o}{len(data):<10}`\n"
        )
        out.write(header.encode("ascii"))
        out.write(data)
        if len(data) % 2:
            out.write(b"\n")
    return out.getvalue()


def _compress(data: bytes, how) -> bytes:
    if how == "gz":
        return gzip.compress(data, compresslevel=9, mtime=FIXED_MTIME)
    if how == "xz":
        import lzma
        return lzma.compress(data, preset=6)
    if how == "zst":
        import zstandard
        return zstandard.ZstdCompressor().compress(data)
    if how is None:
        return data
    raise ValueError(f"unsupported compression {how!r}")


def build_deb(package, version, architecture, files, hardlinks=(),
              compress="gz") -> bytes:
    """Build a minimal .deb (returned as bytes).

    *files*: ``[(path, data_bytes)]`` regular files, kept in order;
    *hardlinks*: ``[(path, target_path)]`` appended after the files;
    *compress*: compression of control.tar/data.tar: "gz", "xz", "zst"
    or None (plain tar).
    """
    control = (
        f"Package: {package}\n"
        f"Version: {version}\n"
        f"Architecture: {architecture}\n"
        f"Maintainer: Sample <sample@example.invalid>\n"
        f"Description: sample package {package}\n"
    )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        _add_file(tf, "./control", control.encode())
    control_tar = buf.getvalue()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for path, data in files:
            _add_file(tf, "./" + path, data)
        for path, target in hardlinks:
            _add_hardlink(tf, "./" + path, "./" + target)
    data_tar = buf.getvalue()

    suffix = {"gz": ".gz", "xz": ".xz", "zst": ".zst", None: ""}[compress]
    return build_ar([
        ("debian-binary", b"2.0\n"),
        (f"control.tar{suffix}", _compress(control_tar, compress)),
        (f"data.tar{suffix}", _compress(data_tar, compress)),
    ])


def build_sample_deb(dest_path: str) -> None:
    data = build_deb(
        "demo-pkg", "1.0-1", "amd64",
        SAMPLE_DEB_FILES, SAMPLE_DEB_HARDLINKS,
    )
    tmp = dest_path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest_path)
