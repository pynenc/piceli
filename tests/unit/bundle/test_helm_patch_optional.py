"""0.106.0: a value may patch an object another value makes optional.

In the fixture ``helm_intake_app``, ``collector.enabled`` (A) makes the intake
Service optional and ``preview.enabled`` (B) patches that Service with one more
port. The Service renders only when A holds, and with the extra port only
when B holds too. The text tests read the template and evaluate its
``if``/``else`` structure with a small evaluator (no ``helm`` needed); the
ones that need ``helm`` skip without it (the CI job ``comparisons`` runs them).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.unit.bundle.test_helm_requires import (
    HELM,
    REQUIRE,
    SERVICE,
    _kinds,
    _refused,
    _template,
    _write,
)


@pytest.fixture
def helm() -> str:
    if HELM is None:
        if REQUIRE:
            pytest.fail("PICELI_COMPARISONS=require but helm is not on PATH")
        pytest.skip("needs helm on PATH")
    return HELM


A = "(($.Values.collector | default dict).enabled)"
B = "(($.Values.preview | default dict).enabled)"
PORTS = [
    {"name": "intake", "port": 4318, "protocol": "TCP", "targetPort": 4318},
    {"name": "preview", "port": 8126, "protocol": "TCP", "targetPort": 8126},
]
PATCH = "[{'op': 'replace', 'path': '/spec/ports', 'value': " + repr(PORTS) + "}]"
COLLECTOR = (
    "'collector.enabled': HelmOptional('Run the collector', "
    "objects=[intake, intake_policy], default=True)"
)
PREVIEW = (
    f"'preview.enabled': HelmOptional('Preview intake', patches=[(intake, {PATCH})])"
)
PLAIN = "optional={" + COLLECTOR + "}"
PATCHED = "optional={" + COLLECTOR + ", " + PREVIEW + "}"
TAG = re.compile(r"\{\{(-?) (.*?) \}\}")


def _evaluate(text: str, flags: dict[str, bool]) -> str:
    """The template with its ``if``/``else``/``end`` lines resolved from
    ``flags`` (test expression → bool), left trims applied as Go does."""
    pieces: list[str] = []
    stack: list[bool] = []  # whether each open branch is being written
    position = 0
    for match in TAG.finditer(text):
        word = match.group(2).split(" ", 1)
        if word[0] not in ("if", "else", "end"):
            continue
        chunk = text[position : match.start()]
        if match.group(1):
            chunk = chunk.rstrip()
        if all(stack):
            pieces.append(chunk)
        position = match.end()
        if word[0] == "if":
            stack.append(flags[word[1]])
        elif word[0] == "else":
            stack[-1] = not stack[-1]
        else:
            stack.pop()
    pieces.append(text[position:])
    return "".join(pieces)


def test_a_patch_of_an_optional_object_nests_inside_its_gate(tmp_path: Path) -> None:
    out = _write(tmp_path, PATCHED, "preview")
    lines = (out / SERVICE).read_text().splitlines()
    assert lines[1] == f"{{{{- if {A} }}}}"
    assert lines[2] == f"{{{{- if {B} }}}}"
    assert lines[-1] == "{{- end }}" and lines[-2] == "{{- end }}"
    assert lines.count("{{- else }}") == 1
    values = yaml.safe_load((out / "values.yaml").read_text())
    assert values["collector"] == {"enabled": True}
    assert values["preview"] == {"enabled": False}
    readme = (out / "README.md").read_text()
    assert "`preview.enabled` (true or false): Preview intake; true patches" in readme


def test_the_object_renders_as_before_when_the_patch_is_off(tmp_path: Path) -> None:
    plain = _write(tmp_path, PLAIN, "plain")
    patched = _write(tmp_path, PATCHED, "preview")
    before = _evaluate((plain / SERVICE).read_text(), {A: True})
    after = _evaluate((patched / SERVICE).read_text(), {A: True, B: False})
    assert after == before
    assert "8126" not in after and "- port: 4318" in after
    assert (
        _evaluate((plain / SERVICE).read_text(), {A: False}).strip()
        == ((plain / SERVICE).read_text().splitlines()[0])
    )


def test_both_values_add_the_port_and_a_off_leaves_nothing(tmp_path: Path) -> None:
    out = _write(tmp_path, PATCHED, "preview")
    both = _evaluate((out / SERVICE).read_text(), {A: True, B: True})
    assert (
        "  - name: preview\n    port: 8126\n    protocol: TCP\n    targetPort: 8126\n"
    ) in both
    for b in (True, False):
        gone = _evaluate((out / SERVICE).read_text(), {A: False, B: b})
        assert gone.splitlines() == [(out / SERVICE).read_text().splitlines()[0]]


def test_the_other_files_do_not_change(tmp_path: Path) -> None:
    plain = _write(tmp_path, PLAIN, "plain")
    patched = _write(tmp_path, PATCHED, "preview")
    for path in sorted((plain / "templates").glob("*.yaml")):
        if path.name != Path(SERVICE).name:
            assert (patched / "templates" / path.name).read_bytes() == path.read_bytes()


def test_a_value_that_waits_on_another_is_still_nested(tmp_path: Path) -> None:
    change = PATCHED.replace(
        "HelmOptional('Preview intake', ",
        "HelmOptional('Preview intake', when=['relayOnly'], ",
    )
    out = _write(tmp_path, change, "preview")
    lines = (out / SERVICE).read_text().splitlines()
    assert lines[1] == f"{{{{- if {A} }}}}"
    assert lines[2] == f"{{{{- if and {B} ($.Values.relayOnly) }}}}"


def test_the_value_that_makes_an_object_optional_may_not_patch_it(
    tmp_path: Path,
) -> None:
    own = (
        "optional={'collector.enabled': HelmOptional('x', objects=[intake], "
        f"patches=[(intake, {PATCH})])}}"
    )
    assert "also patched by the value that makes them optional" in _refused(
        tmp_path, own, "own"
    )
    twice = (
        "optional={"
        + COLLECTOR
        + ", "
        + PREVIEW
        + ", 'other.on': HelmOptional('y', patches=[(intake, "
        + PATCH
        + ")])}"
    )
    assert "two values patch the same" in _refused(tmp_path, twice, "twice")


@pytest.mark.parametrize(
    ("collector", "preview"),
    [("true", "true"), ("true", "false"), ("false", "true"), ("false", "false")],
)
def test_helm_renders_the_patch_only_with_both_values(
    helm: str,
    tmp_path: Path,
    collector: str,
    preview: str,
) -> None:
    out = _write(tmp_path, PATCHED, "preview")
    result = _template(
        helm, out, "--set", f"collector.enabled={collector}",
        "--set", f"preview.enabled={preview}",
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    services = [
        item
        for item in yaml.safe_load_all(result.stdout)
        if item and item["kind"] == "Service"
    ]
    if collector == "false":
        assert ("Service", "agent-intake") not in _kinds(result.stdout)
        return
    (service,) = services
    ports = [port["port"] for port in service["spec"]["ports"]]
    assert ports == ([4318, 8126] if preview == "true" else [4318])
