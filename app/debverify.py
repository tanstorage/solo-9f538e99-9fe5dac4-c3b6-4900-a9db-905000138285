"""Verify an original .deb against the reconstructed image rootfs.

Flow of ``POST /verify-deb`` (all within the single request, JSON back):

* the uploaded OCI Image Layout tar goes through the exact same image
  verification and layer stacking as ``/unpack`` (shared ``apply_layers``),
  with a :class:`~app.unpacker.LayerJournal` recording actual per-layer
  changes for later layer attribution;
* the uploaded .deb (ar archive) provides ``Package`` / ``Version`` /
  ``Architecture`` from its control.tar -- all three must match an
  installed stanza of the image's ``/var/lib/dpkg/status``;
* every regular file of data.tar, and every hardlink whose target is a
  regular file seen earlier in the same data.tar, is checked;
* the check path is located via the image's *final*
  ``/var/lib/dpkg/diversions`` table: the package that registered a
  diversion keeps checking the original path, every other package checks
  the diverted-to path, local diversions (owner ``:``) apply to all
  packages, and without a table entry the original path is used;
* symlinks in intermediate directories are resolved against the image
  root (absolute targets stay inside the rootfs, as in containers);
* contents are compared chunk by chunk; per file the JSON report gives
  the in-package path, the checked image path and a status of
  一致 / 缺失 / 非普通文件 / 字节不同;
* for every inconsistent file the report adds the first layer (numbered
  from 1) at whose end the finally located path stopped matching -- based
  on layer-end states only, counting actual whiteout/opaque deletions;
  a same-layer delete+restore of identical bytes never counts as a
  divergence.  Files that never matched are noted 从未一致;
* any invalid input or processing failure aborts the whole request with
  an error -- no partial report is returned.
"""

from __future__ import annotations

import bz2
import dataclasses
import gzip
import hashlib
import io
import lzma
import os
import stat
import tarfile

from .unpacker import (
    CHUNK,
    MAX_SYMLINK_DEPTH,
    LayerJournal,
    UnpackError,
    apply_layers,
    first_divergence_layer,
    resolve_within,
)

try:  # zstd is the default data.tar compression of newer dpkg (Ubuntu 24.04+)
    import zstandard as _zstd
except ImportError:  # pragma: no cover - dependency is declared, be safe
    _zstd = None

STATUS_OK = "一致"
STATUS_MISSING = "缺失"
STATUS_NOT_REGULAR = "非普通文件"
STATUS_DIFFER = "字节不同"

_MAX_CONTROL_TAR = 64 * 1024 * 1024  # decompressed control.tar size cap
_MAX_CONTROL_FILE = 1024 * 1024      # single `control` file size cap


# ---------------------------------------------------------------------------
# .deb parsing (ar archive -> control.tar + data.tar)
# ---------------------------------------------------------------------------


def _ar_members(deb_path):
    """Return [(name, data_offset, data_size)] for each member of the ar."""
    members = []
    with open(deb_path, "rb") as f:
        if f.read(8) != b"!<arch>\n":
            raise UnpackError("deb: not an ar archive (bad magic)")
        while True:
            hdr = f.read(60)
            if not hdr:
                break
            if len(hdr) != 60 or hdr[58:60] != b"`\n":
                raise UnpackError("deb: corrupt ar member header")
            raw_name = hdr[0:16].decode("utf-8", "replace").strip()
            try:
                size = int(hdr[48:58].decode("ascii").strip())
            except ValueError:
                raise UnpackError("deb: corrupt ar member size")
            if size < 0:
                raise UnpackError("deb: corrupt ar member size")
            offset = f.tell()
            next_off = offset + size + (size & 1)  # members pad to even
            if raw_name.startswith("#1/"):  # BSD long name stored in the data
                try:
                    nlen = int(raw_name[3:])
                except ValueError:
                    raise UnpackError("deb: corrupt BSD long-name member")
                if nlen <= 0 or nlen > size:
                    raise UnpackError("deb: corrupt BSD long-name member")
                name = f.read(nlen).decode("utf-8", "replace")
                offset += nlen
                size -= nlen
            elif raw_name in ("/", "//"):
                name = raw_name  # symbol table / long-name table: skipped
            elif raw_name.startswith("/"):
                raise UnpackError("deb: unsupported GNU long-name reference")
            else:
                name = raw_name.rstrip("/")
            members.append((name, offset, size))
            f.seek(next_off)
    return members


class _Section:
    """A read-only file-like view limited to [offset, offset+size)."""

    def __init__(self, path, offset, size):
        self._f = open(path, "rb")
        self._f.seek(offset)
        self._left = size

    def read(self, n=-1):
        if self._left <= 0:
            return b""
        if n is None or n < 0 or n > self._left:
            n = self._left
        data = self._f.read(n)
        self._left -= len(data)
        return data

    def close(self):
        self._f.close()


def _open_member_stream(deb_path, offset, size, member_name):
    """Decompressing reader for one ar member; returns (stream, raw)."""
    raw = _Section(deb_path, offset, size)
    if member_name.endswith((".tar.gz", ".tgz")):
        return gzip.GzipFile(fileobj=raw), raw
    if member_name.endswith(".tar.xz"):
        return lzma.LZMAFile(raw), raw
    if member_name.endswith(".tar.bz2"):
        return bz2.BZ2File(raw), raw
    if member_name.endswith((".tar.zst", ".tar.zstd")):
        if _zstd is None:
            raise UnpackError(
                "deb: zstd-compressed member but zstandard is not installed"
            )
        return _zstd.ZstdDecompressor().stream_reader(raw), raw
    if member_name.endswith(".tar.lz4"):
        raise UnpackError("deb: lz4-compressed members are not supported")
    if member_name.endswith(".tar"):
        return raw, raw
    raise UnpackError(f"deb: unsupported member compression: {member_name!r}")


def _read_member_bytes(deb_path, offset, size, member_name, limit):
    stream, raw = _open_member_stream(deb_path, offset, size, member_name)
    try:
        chunks = []
        total = 0
        while True:
            blk = stream.read(CHUNK)
            if not blk:
                break
            total += len(blk)
            if total > limit:
                raise UnpackError(f"deb: {member_name} exceeds {limit} bytes")
            chunks.append(blk)
        return b"".join(chunks)
    except UnpackError:
        raise
    except Exception as e:
        raise UnpackError(f"deb: cannot decompress {member_name}: {e}")
    finally:
        try:
            stream.close()
        except Exception:
            pass
        raw.close()


def _parse_deb_fields(text, what):
    """Parse the first paragraph of a debian control-style file."""
    fields = {}
    key = None
    for line in text.split("\n"):
        if not line.strip():
            break
        if line[0] in " \t" and key is not None:
            fields[key] += "\n" + line
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise UnpackError(f"deb: malformed {what} line: {line!r}")
        key = key.strip()
        fields[key] = value.strip()
    return fields


def _normalize_deb_name(name):
    """Normalize a data.tar member name to a rootfs-relative path.

    Returns None for ignorable names ('.', './'); raises UnpackError for
    absolute paths, '..' or NUL bytes -- such a deb is invalid input.
    """
    if not isinstance(name, str) or "\x00" in name:
        raise UnpackError(f"deb: invalid member name {name!r}")
    if name.startswith("/"):
        raise UnpackError(f"deb: absolute member name {name!r}")
    parts = []
    for p in name.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            raise UnpackError(f"deb: '..' in member name {name!r}")
        parts.append(p)
    return "/".join(parts) if parts else None


@dataclasses.dataclass
class DebFile:
    """One checkable file: a data.tar regular file, or a hardlink to one."""

    pkg_path: str      # normalized in-package path, e.g. "usr/bin/foo"
    size: int
    sha256: str
    content_path: str  # where the expected bytes are stored on disk


@dataclasses.dataclass
class DebInfo:
    package: str
    version: str
    architecture: str
    files: list  # of DebFile, in data.tar order


def _parse_control_member(deb_path, member):
    name, offset, size = member
    control_tar = _read_member_bytes(
        deb_path, offset, size, name, limit=_MAX_CONTROL_TAR
    )
    try:
        tf = tarfile.open(fileobj=io.BytesIO(control_tar), mode="r:")
    except tarfile.TarError as e:
        raise UnpackError(f"deb: corrupt control.tar: {e}")
    with tf:
        for m in tf:
            if m.isreg() and m.name.lstrip("./") == "control":
                if m.size > _MAX_CONTROL_FILE:
                    raise UnpackError("deb: control file too large")
                data = tf.extractfile(m).read()
                return data.decode("utf-8", "replace")
    raise UnpackError("deb: control.tar has no control file")


def _parse_data_member(deb_path, member, content_dir):
    """Stream data.tar; extract regular-file contents, return DebFiles."""
    name, offset, size = member
    stream, raw = _open_member_stream(deb_path, offset, size, name)
    files = []
    seen_regular = {}  # normalized path -> DebFile, for hardlink targets
    idx = 0
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tf:
            for m in tf:
                if not (m.isreg() or m.islnk()):
                    continue
                norm = _normalize_deb_name(m.name)
                if norm is None:
                    continue
                if m.isreg():
                    src = tf.extractfile(m)
                    if src is None:
                        raise UnpackError(f"deb: cannot read data.tar entry {m.name!r}")
                    content_path = os.path.join(content_dir, str(idx))
                    idx += 1
                    h = hashlib.sha256()
                    with open(content_path, "wb") as out:
                        for blk in iter(lambda: src.read(CHUNK), b""):
                            h.update(blk)
                            out.write(blk)
                    df = DebFile(norm, m.size, h.hexdigest(), content_path)
                    files.append(df)
                    seen_regular[norm] = df
                else:  # hardlink: checked only if it points at a regular
                    # file already seen earlier in the same data.tar
                    target = _normalize_deb_name(m.linkname)
                    t = seen_regular.get(target)
                    if t is not None:
                        files.append(DebFile(norm, t.size, t.sha256, t.content_path))
    except UnpackError:
        raise
    except Exception as e:
        raise UnpackError(f"deb: cannot read data.tar: {e}")
    finally:
        try:
            stream.close()
        except Exception:
            pass
        raw.close()
    return files


def parse_deb(deb_path, workdir):
    """Parse the uploaded .deb; raise UnpackError on anything invalid."""
    members = _ar_members(deb_path)
    control_member = None
    data_member = None
    for name, offset, size in members:
        if control_member is None and name.startswith("control.tar"):
            control_member = (name, offset, size)
        elif data_member is None and name.startswith("data.tar"):
            data_member = (name, offset, size)
    if control_member is None:
        raise UnpackError("deb: no control.tar member")
    if data_member is None:
        raise UnpackError("deb: no data.tar member")

    fields = _parse_deb_fields(
        _parse_control_member(deb_path, control_member), "control"
    )
    package = fields.get("Package")
    version = fields.get("Version")
    arch = fields.get("Architecture")
    if not package or not version or not arch:
        raise UnpackError("deb: control file lacks Package/Version/Architecture")

    content_dir = os.path.join(workdir, "deb-content")
    os.makedirs(content_dir)
    files = _parse_data_member(deb_path, data_member, content_dir)
    return DebInfo(package, version, arch, files)


# ---------------------------------------------------------------------------
# dpkg metadata of the final image
# ---------------------------------------------------------------------------


def _resolve_final(rootfs, rel):
    """Resolve *rel* inside *rootfs*, dereferencing the final component too.

    ``open()`` would follow a final symlink on the *host*, so dpkg metadata
    files must be fully resolved inside the rootfs before being read --
    anything escaping raises UnpackError like any other illegal path.
    """
    for _ in range(MAX_SYMLINK_DEPTH + 1):
        abs_path = resolve_within(rootfs, rel)
        if not os.path.islink(abs_path):
            return abs_path
        resolved_rel = os.path.relpath(abs_path, rootfs)
        target = os.readlink(abs_path)
        if target.startswith("/"):
            rel = target.lstrip("/")
        else:
            rel = os.path.join(os.path.dirname(resolved_rel), target)
    raise UnpackError(f"too many symlinks resolving {rel!r}")


def _read_dpkg_stanzas(rootfs):
    status_abs = _resolve_final(rootfs, "var/lib/dpkg/status")
    try:
        with open(status_abs, "rb") as f:
            text = f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        raise UnpackError(
            "image has no /var/lib/dpkg/status -- not a dpkg-based image"
        )
    except OSError as e:
        raise UnpackError(f"cannot read dpkg status: {e}")
    stanzas = []
    fields = {}
    key = None
    for line in text.split("\n"):
        if not line.strip():
            if fields:
                stanzas.append(fields)
                fields = {}
                key = None
            continue
        if line[0] in " \t" and key is not None:
            fields[key] += "\n" + line
            continue
        k, sep, v = line.partition(":")
        if not sep:
            continue
        key = k.strip()
        fields[key] = v.strip()
    if fields:
        stanzas.append(fields)
    return stanzas


def _match_dpkg_record(stanzas, deb):
    """Package name, version and architecture must match an installed record."""
    stanza = None
    for st in stanzas:
        name = st.get("Package", "")
        if name == deb.package or name == f"{deb.package}:{deb.architecture}":
            if st.get("Status") == "install ok installed":
                stanza = st
                break
    if stanza is None:
        raise UnpackError(
            f"package {deb.package!r} is not installed according to the "
            "image's dpkg status"
        )
    if stanza.get("Version") != deb.version:
        raise UnpackError(
            f"version mismatch for {deb.package!r}: dpkg status has "
            f"{stanza.get('Version')!r}, deb has {deb.version!r}"
        )
    if stanza.get("Architecture") != deb.architecture:
        raise UnpackError(
            f"architecture mismatch for {deb.package!r}: dpkg status has "
            f"{stanza.get('Architecture')!r}, deb has {deb.architecture!r}"
        )


def _read_diversions(rootfs):
    """The image's final diversions table: original -> (diverted_to, owner).

    Owner is a package name, or ':' for local diversions.  A missing table
    means: everything stays at its original path.
    """
    div_abs = _resolve_final(rootfs, "var/lib/dpkg/diversions")
    try:
        with open(div_abs, "rb") as f:
            text = f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise UnpackError(f"cannot read diversions: {e}")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) % 3 != 0:
        raise UnpackError("corrupt diversions file: line count not a multiple of 3")
    table = {}
    for i in range(0, len(lines), 3):
        table[lines[i]] = (lines[i + 1], lines[i + 2])
    return table


def _locate(pkg_path, package, diversions):
    """Where to look for a package file, given the final diversions table."""
    abs_path = "/" + pkg_path
    entry = diversions.get(abs_path)
    if entry is None:
        return abs_path  # no table entry: original path
    dest, owner = entry
    if owner == ":":
        return dest  # local diversion: applies to every package
    if owner == package:
        return abs_path  # the registering package checks the original path
    return dest  # any other package checks the diverted-to path


# ---------------------------------------------------------------------------
# per-file check
# ---------------------------------------------------------------------------


def _files_equal(path_a, path_b):
    """Chunked byte comparison of two regular files."""
    with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
        while True:
            ba = fa.read(CHUNK)
            bb = fb.read(CHUNK)
            if ba != bb:
                return False
            if not ba:
                return True


def _check_file(final_abs, deb_file):
    try:
        st = os.lstat(final_abs)
    except FileNotFoundError:
        return STATUS_MISSING
    if not stat.S_ISREG(st.st_mode):
        return STATUS_NOT_REGULAR
    if st.st_size != deb_file.size:
        return STATUS_DIFFER
    return STATUS_OK if _files_equal(final_abs, deb_file.content_path) else STATUS_DIFFER


# ---------------------------------------------------------------------------
# top level
# ---------------------------------------------------------------------------


def verify_deb(image_path, deb_path, workdir):
    """Verify the .deb against the image; return the JSON-able report.

    Raises UnpackError on any invalid input or processing failure -- the
    whole request then fails, no partial report is produced.
    """
    deb = parse_deb(deb_path, workdir)

    # Same image verification + layer stacking as /unpack, plus a journal
    # of actual per-layer changes for divergence attribution.
    journal = LayerJournal(os.path.join(workdir, "rootfs"))
    rootfs, layer_count = apply_layers(image_path, workdir, journal)

    _match_dpkg_record(_read_dpkg_stanzas(rootfs), deb)
    diversions = _read_diversions(rootfs)

    files_out = []
    counts = {
        STATUS_OK: 0,
        STATUS_MISSING: 0,
        STATUS_NOT_REGULAR: 0,
        STATUS_DIFFER: 0,
    }
    for df in deb.files:
        located = _locate(df.pkg_path, deb.package, diversions)
        # Intermediate-directory symlinks resolve against the image root;
        # the final component itself is never dereferenced.
        final_abs = resolve_within(rootfs, located.lstrip("/"))
        check_rel = os.path.relpath(final_abs, rootfs)
        status = _check_file(final_abs, df)
        item = {
            "package_path": df.pkg_path,
            "check_path": "/" + check_rel,
            "status": status,
        }
        if status != STATUS_OK:
            layer = first_divergence_layer(
                journal.history.get(check_rel, []), df.sha256, layer_count
            )
            item["diverged_layer"] = layer
            if layer is None:
                item["note"] = "从未一致"
        files_out.append(item)
        counts[status] += 1

    return {
        "package": deb.package,
        "version": deb.version,
        "architecture": deb.architecture,
        "layer_count": layer_count,
        "summary": {"total": len(files_out), **counts},
        "files": files_out,
    }
