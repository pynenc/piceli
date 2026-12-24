"""0.128.0: a development run and an image build of the same Rust source make
the same program (:mod:`piceli.dev.rust_paths`)."""

from __future__ import annotations

import hashlib
import shutil
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from piceli.artifacts.host_build import HostBuildGrant, HostBuildSpec
from piceli.artifacts.multi_platform import MultiPlatformHostBuild
from piceli.dev import rust_paths
from tests.unit.dev.test_pod import _archive, _run, _spec
from tests.unit.dev.test_rust_paths import CRATE, write_crate
from tests.unit.host_build_support import publish_base
from tests.unit.test_registry_delivery import FakeRegistry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

BUILD = ["cargo", "build", "--release", "--offline", "--locked"]
HOST_TOML = """
revision = "piceli.host-build.v1"
name = "shop"

[build]
tools = ["sh", "cargo"]
platforms = ["linux/arm64"]
commands = [["sh", "-c", "@PLATFORM@"]]
shared_commands = [["sh", "-c", "@SHARED@"]]

[context.src]
path = "crate"
include = ["**"]

[[output.image]]
name = "web"
repository = "example/web"
base = { image = "127.0.0.1:@PORT@/base/runtime", digest = "@BASE@" }
entrypoint = ["/usr/local/bin/web"]
target_files = { "web" = "/usr/local/bin/web" }
"""


@pytest.fixture
def registry() -> Iterator[FakeRegistry]:
    fake = FakeRegistry()
    yield fake
    fake.close()


def _host_build(root: Path, registry: FakeRegistry, platform: str, shared: str) -> Path:
    """Build the crate as an image build does; its cache."""
    write_crate(root / "crate")
    text = HOST_TOML.replace("@PLATFORM@", platform).replace("@SHARED@", shared)
    base = publish_base(registry)
    path = root / "host-build.toml"
    path.write_text(text.replace("@PORT@", str(registry.port)).replace("@BASE@", base))
    item = MultiPlatformHostBuild(
        HostBuildSpec.from_toml(path).with_cache_dir(root / "cache")
    )
    item.run(HostBuildGrant(item.plan().plan_hash, time.time() + 600), root / "out")
    return root / "cache"


def test_every_command_of_an_image_build_uses_the_fixed_names(
    tmp_path: Path, registry: FakeRegistry
) -> None:
    old = [
        tmp_path / "cache" / "target" / name / "release" / ".fingerprint"
        for name in ("arm64-4096", "shared")
    ]
    for path in old:
        path.mkdir(parents=True)
    write = 'printf %s \\"$RUSTC_WRAPPER\\" > \\"$CARGO_TARGET_DIR/web\\"'
    cache = _host_build(tmp_path, registry, write, write)
    seen = [path.read_text() for path in (cache / "target").glob("*/web")]
    assert seen == [str(rust_paths.install(cache))] * 2
    # Compiled once more after the update.
    assert not any(path.exists() for path in old)


@pytest.mark.skipif(shutil.which("cargo") is None, reason="needs cargo")
def test_a_development_run_and_an_image_build_make_the_same_program(
    tmp_path: Path, registry: FakeRegistry
) -> None:
    data = _archive({f"app/{name}": text for name, text in CRATE.items()})
    result, lines = _run(
        tmp_path, data, _spec(data, BUILD, env={"CARGO_INCREMENTAL": "0"})
    )
    assert result["state"] == "passed", lines
    [developed] = (tmp_path / "cache" / "lineages").glob("*/0/target/release/shop")
    build = "cd src && CARGO_INCREMENTAL=0 " + " ".join(BUILD)
    copy = ' && cp \\"$CARGO_TARGET_DIR/release/shop\\" \\"$CARGO_TARGET_DIR/web\\"'
    cache = _host_build(tmp_path / "image", registry, build + copy, "true")
    [shipped] = (cache / "target").glob("*/web")
    assert (
        hashlib.sha256(shipped.read_bytes()).hexdigest()
        == hashlib.sha256(developed.read_bytes()).hexdigest()
    )
