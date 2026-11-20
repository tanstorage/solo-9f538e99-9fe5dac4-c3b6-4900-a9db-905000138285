"""End-to-end tests for POST /verify-deb."""

from __future__ import annotations

import gzip

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.sample_image import MT_LAYER, MT_LAYER_GZ, assemble_layout, build_deb
from test_unpack import make_layer


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def status_stanza(*pkgs):
    """dpkg status text for (name, version, arch) tuples, all installed."""
    return "".join(
        f"Package: {n}\n"
        f"Status: install ok installed\n"
        f"Architecture: {a}\n"
        f"Version: {v}\n"
        f"Description: test package {n}\n"
        f"\n"
        for n, v, a in pkgs
    )


STATUS1 = status_stanza(("demo-pkg", "1.0-1", "amd64"))


def dpkg_entries(status=STATUS1, diversions=None):
    entries = [
        ("var", "dir", None),
        ("var/lib", "dir", None),
        ("var/lib/dpkg", "dir", None),
    ]
    if status is not None:
        entries.append(("var/lib/dpkg/status", "file", status))
    if diversions is not None:
        entries.append(("var/lib/dpkg/diversions", "file", diversions))
    return entries


def make_image(*layers, gzip_first=False):
    """Wrap make_layer-crafted layers into a full OCI Image Layout tar."""
    specs = []
    for i, entries in enumerate(layers):
        raw = make_layer(entries)
        if gzip_first and i == 0:
            specs.append((MT_LAYER_GZ, gzip.compress(raw, mtime=0), raw))
        else:
            specs.append((MT_LAYER, raw, raw))
    return assemble_layout(specs)


def verify(client, image, deb):
    return client.post(
        "/verify-deb",
        files={
            "image": ("image.tar", image, "application/x-tar"),
            "deb": ("pkg.deb", deb, "application/vnd.debian.binary-package"),
        },
    )


def by_path(data):
    return {f["package_path"]: f for f in data["files"]}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# sample image + sample deb (as served by the app)
# ---------------------------------------------------------------------------


def test_sample_roundtrip(client):
    image = client.get("/sample-image").content
    deb = client.get("/sample-deb").content
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["package"] == "demo-pkg"
    assert data["version"] == "1.0-1"
    assert data["architecture"] == "amd64"
    assert data["layer_count"] == 2

    files = by_path(data)

    f = files["usr/bin/demo-tool"]
    assert f["check_path"] == "/usr/bin/demo-tool"
    assert f["status"] == "字节不同"
    assert f["diverged_layer"] == 2

    f = files["usr/share/demo-pkg/data.txt"]
    assert f["status"] == "缺失"
    assert f["diverged_layer"] == 2

    # deleted and restored byte-identically within layer 2: still consistent
    f = files["usr/bin/demo-ok"]
    assert f["status"] == "一致"
    assert "diverged_layer" not in f

    # hardlink to a preceding regular file of the package
    assert files["usr/bin/demo-ok-hard"]["status"] == "一致"

    # local diversion: checked at the diverted-to path
    f = files["usr/bin/demo-diverted"]
    assert f["check_path"] == "/usr/bin/demo-diverted.real"
    assert f["status"] == "一致"

    # intermediate-directory symlink resolved against the image root
    f = files["lib/demo-lib.so.1"]
    assert f["check_path"] == "/usr/lib/demo-lib.so.1"
    assert f["status"] == "一致"

    assert data["summary"] == {
        "total": 6, "一致": 4, "缺失": 1, "非普通文件": 0, "字节不同": 1,
    }


# ---------------------------------------------------------------------------
# statuses
# ---------------------------------------------------------------------------


def test_all_consistent(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a-content\n"),
        ("usr/bin/b", "file", b"b-content\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/a", b"a-content\n"), ("usr/bin/b", b"b-content\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"] == {
        "total": 2, "一致": 2, "缺失": 0, "非普通文件": 0, "字节不同": 0,
    }
    files = by_path(data)
    assert files["usr/bin/a"]["check_path"] == "/usr/bin/a"
    for f in data["files"]:
        assert f["status"] == "一致"
        assert "diverged_layer" not in f


def test_missing_never_consistent(client):
    image = make_image(dpkg_entries())
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/ghost", b"x\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/ghost"]
    assert f["status"] == "缺失"
    assert f["diverged_layer"] is None
    assert f["note"] == "从未一致"


def test_not_regular_directory_and_symlink(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/asdir", "dir", None),
        ("etc", "dir", None),
        ("etc/motd", "file", b"motd\n"),
        ("usr/bin/aslink", "symlink", "/etc/motd"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [
        ("usr/bin/asdir", b"whatever\n"),
        ("usr/bin/aslink", b"whatever\n"),
    ])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    files = by_path(r.json())
    for path in ("usr/bin/asdir", "usr/bin/aslink"):
        assert files[path]["status"] == "非普通文件"
        assert files[path]["diverged_layer"] is None
        assert files[path]["note"] == "从未一致"


def test_bytes_differ_by_size(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"much longer content here\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"short\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert by_path(r.json())["usr/bin/a"]["status"] == "字节不同"


# ---------------------------------------------------------------------------
# layer attribution
# ---------------------------------------------------------------------------


def test_divergence_layer_attribution(client):
    layer1 = dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a-v1\n"),
        ("usr/bin/b", "file", b"b-v1\n"),
        ("usr/bin/c", "file", b"c-v1\n"),
    ]
    layer2 = [("usr/bin/b", "file", b"b-v2\n")]
    layer3 = [("usr/bin/a", "file", b"a-v3\n"), ("usr/bin/b", "file", b"b-v3\n")]
    image = make_image(layer1, layer2, layer3)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [
        ("usr/bin/a", b"a-v1\n"),
        ("usr/bin/b", b"b-v1\n"),
        ("usr/bin/c", b"c-v1\n"),
    ])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["layer_count"] == 3
    files = by_path(data)
    # last consistent at layer 2 end, first divergence is layer 3
    assert files["usr/bin/a"]["status"] == "字节不同"
    assert files["usr/bin/a"]["diverged_layer"] == 3
    # changed in layer 2 (and again in 3): divergence starts at layer 2
    assert files["usr/bin/b"]["status"] == "字节不同"
    assert files["usr/bin/b"]["diverged_layer"] == 2
    assert files["usr/bin/c"]["status"] == "一致"


def test_whiteout_deletion_attribution(client):
    layer1 = dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/gone", "file", b"gone\n"),
    ]
    layer2 = [("usr/bin/.wh.gone", "file", b"")]
    image = make_image(layer1, layer2)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/gone", b"gone\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/gone"]
    assert f["status"] == "缺失"
    assert f["diverged_layer"] == 2


def test_opaque_dir_deletion_attribution(client):
    layer1 = dpkg_entries() + [
        ("app", "dir", None),
        ("app/x", "file", b"x-content\n"),
    ]
    layer2 = [("app/.wh..wh..opq", "file", b"")]
    image = make_image(layer1, layer2)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("app/x", b"x-content\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["app/x"]
    assert f["status"] == "缺失"
    assert f["diverged_layer"] == 2


def test_whiteout_of_whole_directory_tree(client):
    layer1 = dpkg_entries() + [
        ("app", "dir", None),
        ("app/sub", "dir", None),
        ("app/sub/x", "file", b"x\n"),
        ("app/sub/y", "file", b"y\n"),
        ("app/top", "file", b"top\n"),
    ]
    layer2 = [("app/.wh.sub", "file", b"")]
    image = make_image(layer1, layer2)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [
        ("app/sub/x", b"x\n"),
        ("app/sub/y", b"y\n"),
        ("app/top", b"top\n"),
    ])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    files = by_path(r.json())
    # every file under the removed directory is attributed to layer 2
    assert files["app/sub/x"]["status"] == "缺失"
    assert files["app/sub/x"]["diverged_layer"] == 2
    assert files["app/sub/y"]["status"] == "缺失"
    assert files["app/sub/y"]["diverged_layer"] == 2
    assert files["app/top"]["status"] == "一致"


def test_hardlink_overwrite_keeps_other_end_consistent(client):
    # layer 1: x and x-link share one inode (content v1); layer 2 replaces
    # only x (content v2) -- x-link must still serve v1
    layer1 = dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/x", "file", b"v1\n"),
        ("usr/bin/x-link", "hardlink", "usr/bin/x"),
    ]
    layer2 = [("usr/bin/x", "file", b"v2\n")]
    image = make_image(layer1, layer2)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [
        ("usr/bin/x", b"v1\n"),
        ("usr/bin/x-link", b"v1\n"),
    ])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    files = by_path(r.json())
    assert files["usr/bin/x"]["status"] == "字节不同"
    assert files["usr/bin/x"]["diverged_layer"] == 2
    assert files["usr/bin/x-link"]["status"] == "一致"


def test_same_layer_delete_restore_stays_consistent(client):
    layer1 = dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/x", "file", b"same\n"),
    ]
    # whiteout AND byte-identical re-add in the same layer: layer-end state
    # is unchanged, so no divergence is recorded
    layer2 = [("usr/bin/.wh.x", "file", b""), ("usr/bin/x", "file", b"same\n")]
    image = make_image(layer1, layer2)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/x", b"same\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/x"]
    assert f["status"] == "一致"
    assert "diverged_layer" not in f


def test_delete_restore_then_real_change_attributes_to_real_change(client):
    layer1 = dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/x", "file", b"same\n"),
    ]
    layer2 = [("usr/bin/.wh.x", "file", b""), ("usr/bin/x", "file", b"same\n")]
    layer3 = [("usr/bin/x", "file", b"changed\n")]
    image = make_image(layer1, layer2, layer3)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/x", b"same\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/x"]
    assert f["status"] == "字节不同"
    assert f["diverged_layer"] == 3


def test_restored_to_matching_content_in_later_layer_is_consistent(client):
    layer1 = dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/x", "file", b"orig\n"),
    ]
    layer2 = [("usr/bin/x", "file", b"tampered\n")]
    layer3 = [("usr/bin/x", "file", b"orig\n")]
    image = make_image(layer1, layer2, layer3)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/x", b"orig\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert by_path(r.json())["usr/bin/x"]["status"] == "一致"


def test_replaced_by_symlink_attributes_to_that_layer(client):
    layer1 = dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/x", "file", b"orig\n"),
        ("etc", "dir", None),
        ("etc/target", "file", b"t\n"),
    ]
    layer2 = [("usr/bin/x", "symlink", "/etc/target")]
    image = make_image(layer1, layer2)
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/x", b"orig\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/x"]
    assert f["status"] == "非普通文件"
    assert f["diverged_layer"] == 2


def test_gzip_layer_image(client):
    image = make_image(
        dpkg_entries() + [
            ("usr", "dir", None),
            ("usr/bin", "dir", None),
            ("usr/bin/a", "file", b"a\n"),
        ],
        [("usr/bin/b", "file", b"b\n")],
        gzip_first=True,
    )
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/a", b"a\n"), ("usr/bin/b", b"b\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["一致"] == 2


# ---------------------------------------------------------------------------
# diversions
# ---------------------------------------------------------------------------

DIVERSIONS = (
    "/usr/bin/keep\n"
    "/usr/bin/keep.diverted\n"
    "demo-pkg\n"
    "/usr/bin/shared\n"
    "/usr/bin/shared.real\n"
    ":\n"
)

DIVERSION_STATUS = status_stanza(
    ("demo-pkg", "1.0-1", "amd64"), ("other-pkg", "2.0-1", "amd64")
)


def diversion_image(client=None):
    return make_image(dpkg_entries(DIVERSION_STATUS, DIVERSIONS) + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/keep", "file", b"keep-original\n"),
        ("usr/bin/keep.diverted", "file", b"keep-diverted\n"),
        ("usr/bin/shared", "file", b"shared-original\n"),
        ("usr/bin/shared.real", "file", b"shared-real\n"),
    ])


def test_diversion_registering_package_checks_original(client):
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/keep", b"keep-original\n")])
    r = verify(client, diversion_image(), deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/keep"]
    assert f["check_path"] == "/usr/bin/keep"
    assert f["status"] == "一致"


def test_diversion_other_package_checks_diverted_target(client):
    deb = build_deb("other-pkg", "2.0-1", "amd64",
                    [("usr/bin/keep", b"keep-diverted\n")])
    r = verify(client, diversion_image(), deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/keep"]
    assert f["check_path"] == "/usr/bin/keep.diverted"
    assert f["status"] == "一致"


def test_local_diversion_applies_to_every_package(client):
    for pkg, ver in (("demo-pkg", "1.0-1"), ("other-pkg", "2.0-1")):
        deb = build_deb(pkg, ver, "amd64",
                        [("usr/bin/shared", b"shared-real\n")])
        r = verify(client, diversion_image(), deb)
        assert r.status_code == 200, r.text
        f = by_path(r.json())["usr/bin/shared"]
        assert f["check_path"] == "/usr/bin/shared.real"
        assert f["status"] == "一致"


def test_no_diversions_file_uses_original_path(client):
    image = make_image(dpkg_entries(STATUS1, diversions=None) + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/x", "file", b"x\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/x", b"x\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    f = by_path(r.json())["usr/bin/x"]
    assert f["check_path"] == "/usr/bin/x"
    assert f["status"] == "一致"


# ---------------------------------------------------------------------------
# symlinks in intermediate directories
# ---------------------------------------------------------------------------


def test_intermediate_symlinks_resolved_against_image_root(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/lib", "dir", None),
        ("lib", "symlink", "usr/lib"),          # relative, usrmerge style
        ("lib64", "symlink", "/usr/lib"),       # absolute, rootfs-relative
        ("usr/lib/x.so", "file", b"x-so\n"),
        ("usr/lib/y.so", "file", b"y-so\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [
        ("lib/x.so", b"x-so\n"),
        ("lib64/y.so", b"y-so\n"),
    ])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    files = by_path(r.json())
    assert files["lib/x.so"]["check_path"] == "/usr/lib/x.so"
    assert files["lib/x.so"]["status"] == "一致"
    assert files["lib64/y.so"]["check_path"] == "/usr/lib/y.so"
    assert files["lib64/y.so"]["status"] == "一致"


# ---------------------------------------------------------------------------
# hardlinks inside the .deb
# ---------------------------------------------------------------------------


def test_deb_hardlink_checked_with_target_content(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/orig", "file", b"shared\n"),
        ("usr/bin/alias", "file", b"shared\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/orig", b"shared\n")],
                    hardlinks=[("usr/bin/alias", "usr/bin/orig")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    files = by_path(r.json())
    assert files["usr/bin/orig"]["status"] == "一致"
    assert files["usr/bin/alias"]["status"] == "一致"


def test_deb_hardlink_mismatch_reported(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/orig", "file", b"shared\n"),
        ("usr/bin/alias", "file", b"different\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/orig", b"shared\n")],
                    hardlinks=[("usr/bin/alias", "usr/bin/orig")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    files = by_path(r.json())
    assert files["usr/bin/orig"]["status"] == "一致"
    assert files["usr/bin/alias"]["status"] == "字节不同"
    assert files["usr/bin/alias"]["diverged_layer"] is None
    assert files["usr/bin/alias"]["note"] == "从未一致"


def test_deb_hardlink_to_non_preceding_file_is_skipped(client):
    image = make_image(dpkg_entries())
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [], hardlinks=[("usr/bin/alias", "usr/bin/nonexistent")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert r.json()["files"] == []
    assert r.json()["summary"]["total"] == 0


# ---------------------------------------------------------------------------
# dpkg record matching
# ---------------------------------------------------------------------------


def test_package_not_installed_rejected(client):
    image = make_image(dpkg_entries())
    deb = build_deb("no-such-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 400
    assert "not installed" in r.json()["detail"]


def test_version_mismatch_rejected(client):
    image = make_image(dpkg_entries())
    deb = build_deb("demo-pkg", "9.9-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 400
    assert "version mismatch" in r.json()["detail"]


def test_architecture_mismatch_rejected(client):
    image = make_image(dpkg_entries())
    deb = build_deb("demo-pkg", "1.0-1", "arm64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 400
    assert "architecture mismatch" in r.json()["detail"]


def test_not_installed_status_rejected(client):
    status = (
        "Package: demo-pkg\n"
        "Status: deinstall ok config-files\n"
        "Architecture: amd64\n"
        "Version: 1.0-1\n\n"
    )
    image = make_image(dpkg_entries(status))
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 400
    assert "not installed" in r.json()["detail"]


def test_multiarch_package_name_matched(client):
    status = (
        "Package: demo-pkg:amd64\n"
        "Status: install ok installed\n"
        "Architecture: amd64\n"
        "Version: 1.0-1\n\n"
    )
    image = make_image(dpkg_entries(status) + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["一致"] == 1


def test_missing_dpkg_status_rejected(client):
    image = make_image([("usr", "dir", None)])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 400
    assert "/var/lib/dpkg/status" in r.json()["detail"]


def test_dpkg_status_via_symlink_inside_rootfs(client):
    image = make_image(dpkg_entries(status=None) + [
        ("var/lib/dpkg/status-real", "file", STATUS1),
        ("var/lib/dpkg/status", "symlink", "/var/lib/dpkg/status-real"),
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["一致"] == 1


def test_dpkg_status_symlink_to_absolute_path_not_followed_on_host(client):
    # /etc/hostname exists on any Linux *host*: the symlink must be
    # interpreted rootfs-relatively (where it does not exist), never read
    # from the host filesystem
    image = make_image(dpkg_entries(status=None) + [
        ("var/lib/dpkg/status", "symlink", "/etc/hostname"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, image, deb)
    assert r.status_code == 400
    assert "/var/lib/dpkg/status" in r.json()["detail"]


# ---------------------------------------------------------------------------
# .deb container formats
# ---------------------------------------------------------------------------


def test_xz_compressed_deb(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/a", b"a\n")], compress="xz")
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["一致"] == 1


def test_zstd_compressed_deb(client):
    pytest.importorskip("zstandard")
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/a", b"a\n")], compress="zst")
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["一致"] == 1


def test_uncompressed_tar_deb(client):
    image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a\n"),
    ])
    deb = build_deb("demo-pkg", "1.0-1", "amd64",
                    [("usr/bin/a", b"a\n")], compress=None)
    r = verify(client, image, deb)
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["一致"] == 1


# ---------------------------------------------------------------------------
# invalid input / failure behaviour
# ---------------------------------------------------------------------------


def test_bad_deb_rejected(client):
    image = make_image(dpkg_entries())
    r = verify(client, image, b"this is not a deb at all")
    assert r.status_code == 400
    assert "ar archive" in r.json()["detail"]


def test_deb_without_data_tar_rejected(client):
    from app.sample_image import build_ar
    deb = build_ar([("debian-binary", b"2.0\n")])
    image = make_image(dpkg_entries())
    r = verify(client, image, deb)
    assert r.status_code == 400
    assert "control.tar" in r.json()["detail"]


def test_bad_image_rejected(client):
    deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, b"this is not a tar file", deb)
    assert r.status_code == 400


def test_failed_request_does_not_affect_others(client):
    good_image = make_image(dpkg_entries() + [
        ("usr", "dir", None),
        ("usr/bin", "dir", None),
        ("usr/bin/a", "file", b"a\n"),
    ])
    good_deb = build_deb("demo-pkg", "1.0-1", "amd64", [("usr/bin/a", b"a\n")])
    r = verify(client, good_image, b"garbage")
    assert r.status_code == 400
    r = verify(client, good_image, good_deb)
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["一致"] == 1
