"""Records-only paths of a source (0.99.0): the glob matcher, the
``Source(records=)`` declaration, its plain data and the mirror's changed
paths (local bare Git repositories in ``tmp_path``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from piceli.infra import CompositionError, Source
from piceli.infra.composition import Composition, load_composition
from piceli.infra.controller import CompositionConfig
from piceli.infra.records import matches, records_only
from piceli.infra.sources import SourceSet
from tests.unit.infra.git_support import Repo, example_files, git

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "composition"
RECORDS = ["config/release-signatures/**", "config/build-record.json"]


# ------------------------------------------------------------- the matcher


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("config/**", "config/a.sig", True),
        ("config/**", "config/a/b/c.sig", True),
        ("config/**", "config", False),  # everything inside, not the name
        ("config/**", "other/a.sig", False),
        ("a/**/b", "a/b", True),
        ("a/**/b", "a/x/y/b", True),
        ("a/**/b", "a/x/y/c", False),
        ("**", "x", True),
        ("**/*.sig", "deep/down/web.sig", True),
        ("**/*.sig", "web.sig", True),
        ("a/*/c", "a/b/c", True),
        ("a/*/c", "a/b/x/c", False),  # * never crosses /
        ("*.json", "build.json", True),
        ("*.json", "config/build.json", False),
        ("config/build-record.json", "config/build-record.json", True),
        ("config/build-record.json", "config/build-record.json.bak", False),
        ("config/build-record.json", "x/config/build-record.json", False),
        ("docs/", "docs/a.md", True),  # a directory prefix
        ("docs/", "docs/a/b.md", True),
        ("docs/", "docsx/a.md", False),
        ("web-?.sig", "web-1.sig", True),
    ],
)
def test_the_glob_matcher(pattern: str, path: str, expected: bool) -> None:
    assert matches([pattern], path) is expected


def test_records_only_needs_every_path_and_at_least_one() -> None:
    assert records_only(RECORDS, ["config/release-signatures/web.sig"])
    assert records_only(
        RECORDS, ["config/build-record.json", "config/release-signatures/a/b"]
    )
    assert not records_only(RECORDS, ["config/build-record.json", "web/index.html"])
    assert not records_only(RECORDS, [])  # an empty change is no records change
    assert not records_only((), ["config/build-record.json"])


# ------------------------------------------------------------ declaration


def test_a_source_keeps_its_records_as_a_tuple() -> None:
    source = Source("https://example.org/org/hosts.git", records=RECORDS)
    assert source.records == tuple(RECORDS)
    assert Source("https://example.org/org/hosts.git").records == ()
    assert hash(source)  # still usable as a follow= key


@pytest.mark.parametrize(
    "records",
    [
        "config/**",  # a string, not a list
        [""],
        ["  "],
        ["/config/**"],
        ["config/../secrets"],
        ["../x"],
        [3],
        [" config/**"],
    ],
)
def test_invalid_records_are_refused(records: Any) -> None:
    with pytest.raises(CompositionError) as refused:
        Source("https://example.org/org/hosts.git", records=records)
    assert refused.value.code == "composition-invalid"


def _composition(monkeypatch: pytest.MonkeyPatch) -> Composition:
    monkeypatch.setenv("COMPOSITION_SHOP_URL", "https://example.org/org/shop.git")
    monkeypatch.setenv("COMPOSITION_CATALOG_URL", "https://example.org/org/catalog.git")
    return load_composition(EXAMPLE / "infra.py")


def test_records_are_plain_data_only_when_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _composition(monkeypatch).to_dict()
    assert all("records" not in item for item in data["sources"])  # hash unchanged
    for item in data["sources"]:
        if item["name"] == "shop":
            item["records"] = list(RECORDS)
    again = Composition.from_dict(data)
    shop = {source.key: source for source in again.sources}["shop"]
    assert shop.records == tuple(RECORDS)
    assert {s["name"]: s.get("records") for s in again.to_dict()["sources"]} == {
        "catalog": None,
        "shop": RECORDS,
    }
    config = CompositionConfig(composition=data, poll_seconds=10)
    assert {s.key: s.records for s in config.sources}["shop"] == tuple(RECORDS)
    assert CompositionConfig.from_dict(config.to_dict()).sources == config.sources


# ------------------------------------------------------------ the mirror


def test_the_mirror_names_the_paths_a_fast_forward_changed(tmp_path: Path) -> None:
    shop = Repo(tmp_path / "remotes", "shop", example_files(EXAMPLE / "shop"))
    first = git(shop.work, "rev-parse", "HEAD")
    second = shop.commit(
        {"config/build-record.json": "{}\n", "config/release-signatures/a": "s\n"}
    )
    sources = SourceSet([Source(shop.url, name="shop")], tmp_path / "mirrors")
    assert sorted(sources.changed_paths("shop", first, second) or ()) == [
        "config/build-record.json",
        "config/release-signatures/a",
    ]
    assert sources.changed_paths("shop", second, second) == []
    # Backwards (not a fast-forward) and unknown commits: no answer.
    assert sources.changed_paths("shop", second, first) is None
    assert sources.changed_paths("shop", first, "f" * 40) is None
    assert sources.changed_paths("shop", "not-a-commit", second) is None
