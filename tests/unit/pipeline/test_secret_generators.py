"""``Secrets`` takes generators only, and ``LiveSecret`` names a live key."""

from __future__ import annotations

from typing import Any

import pytest

from piceli import App, LiveSecret, Pipeline, Secrets, Target
from piceli.pipeline.errors import PipelineError

AS_TOML: Any = {"type": "import", "secret": {"name": "web-token", "key": "token"}}


def test_live_secret_is_the_import_generator() -> None:
    spec = LiveSecret("web-token", "token")
    assert spec.model_dump() == type(spec).model_validate(AS_TOML).model_dump()
    assert LiveSecret("web-token", "token", rotate="reimport").rotate == "reimport"
    assert Secrets(web_token=spec).inputs() == ("web_token",)


@pytest.mark.parametrize("value", [AS_TOML, "made-up", None])
def test_a_value_that_is_no_generator_is_refused_when_declared(value: Any) -> None:
    """0.130.0: a dict was accepted, and ``--plan`` ended in a traceback."""
    with pytest.raises(PipelineError) as raised:
        Secrets(web_token=value)
    assert raised.value.code == "pipeline-invalid"
    assert "'web_token'" in str(raised.value) and "LiveSecret(" in str(raised.value)
    assert "made-up" not in str(raised.value)  # it may be the secret itself
    target = Target.kubeconfig("k", context="c", namespace="shop")
    with pytest.raises(PipelineError, match="not a generator"):
        Pipeline(App("shop"), target, secrets={"web_token": value})
