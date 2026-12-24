"""0.132.0: alarm targets per environment and event, and Slack.

No network: messages go to a loopback receiver or a recorded send.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.gitops.alarms import (
    CONTROLLER,
    ENVIRONMENT,
    EVENTS,
    RUN_EVENTS,
    Alarm,
    Alarms,
    AlarmSender,
    unreached,
)
from piceli.gitops.state import DirectoryChannel
from piceli.infra import CompositionError, Notify
from piceli.infra.composition import Composition, load_composition
from piceli.k8s.cli import app as cli
from piceli.train import Train, TrainError
from piceli.train.notify import SLACK_LIMIT, slack_escape
from tests.unit.test_gitops_alarms import (
    DEPLOYED,
    NOW,
    _failed,
    _iso,
    _status,
    receiver,
)

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "composition"
OPS = "https://ops.example.org/hook"
PROD = "https://prod.example.org/hook"
NTFY = "https://ntfy.example.org/deploys"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """``(host, title)`` of every POST; ``down.example.org`` never answers."""
    found: list[tuple[str, str]] = []

    def post(url: str, body: bytes, headers: Any, timeout: float) -> None:
        host = url.split("/")[2]
        if host == "down.example.org":
            raise TimeoutError
        found.append((host.split(".")[0], headers.get("Title") or json.loads(body)["title"]))  # fmt: skip

    monkeypatch.setattr("piceli.train.notify._post", post)
    return found


def _poll(alarms: Alarms, memory: dict[str, Any], **envs: Any) -> None:
    AlarmSender(alarms).run(memory, _status(**envs), NOW, _iso(NOW))


# ------------------------------------------------------------- declaration


def test_a_declaration_without_filters_is_the_same_data_as_before() -> None:
    assert Notify.webhook(url_env="HOOK").to_dict() == {
        "kind": "webhook", "when": "always", "timeout": 10.0,
        "url": None, "url_env": "HOOK", "headers_env": {},
    }  # fmt: skip
    assert Notify.ntfy(NTFY).to_dict() == {
        "kind": "ntfy", "when": "always", "timeout": 10.0,
        "url": NTFY, "url_env": None, "token_env": None,
    }  # fmt: skip
    assert Notify.desktop().to_dict() == {
        "kind": "desktop", "when": "always", "timeout": 10.0,
    }  # fmt: skip


def test_filters_and_slack_round_trip() -> None:
    alarms = Alarms(
        targets=[
            Notify.webhook(url_env="OPS_URL"),
            Notify.slack(url_env="SLACK_URL", only=["production", "wp-*"]),
            Notify.ntfy(url_env="NTFY_URL", events=["env-failed"]),
            Notify.desktop(only=["staging"]),
        ],
        secret="piceli-alarms",
    )
    assert alarms.variables == ("OPS_URL", "SLACK_URL", "NTFY_URL")
    assert Alarms.from_dict(json.loads(json.dumps(alarms.to_dict()))) == alarms
    with pytest.raises(ValueError, match=r"Alarms\(secret=\)"):
        Alarms(targets=[Notify.slack(url_env="SLACK_URL")])


@pytest.mark.parametrize(
    ("bad", "words"),
    [
        ({"events": ["env-fail"]}, "unknown event 'env-fail'.*env-failed, env-waiting"),
        ({"events": "env-failed"}, "events= is a list"),
        ({"only": "production"}, "only= is a list"),
        ({"only": []}, "only= is a list"),
        ({"only": ["prod?"]}, "'prod\\?' is no environment name"),
        ({"url_env": "https://hooks.example.org/T0"}, "environment variable"),
    ],
)
def test_a_wrong_filter_is_rejected_when_declared(
    bad: dict[str, Any], words: str
) -> None:
    with pytest.raises(TrainError, match=words) as error:
        Notify.slack(**{"url_env": "SLACK_URL", **bad})
    assert "hooks.example.org" not in str(error.value)


def test_a_train_has_no_alarms_to_choose() -> None:
    from piceli.train import Step

    with pytest.raises(TrainError, match="a train has none"):
        Train(
            "t",
            steps=[Step.command("test", ["true"])],
            notify=[Notify.desktop(events=["env-failed"])],
        )


def test_every_event_says_whether_it_is_about_an_environment() -> None:
    assert set(EVENTS.values()) == {ENVIRONMENT, CONTROLLER}
    assert Alarm("env-failed", "main", "r", "n").environment == "main"
    assert Alarm("builds-fallback", "main", "r", "n").environment == "main"
    assert Alarm("nix-release-failed", "web-1", "r", "n").environment is None


# ------------------------------------------------------------- nobody hears it


def test_an_alarm_that_would_reach_nobody_is_named() -> None:
    envs = ["staging", "production", "wp-*"]
    prod = Notify.webhook(PROD, only=["production"])
    for fine in (
        [],
        [Notify.desktop()],
        [Notify.webhook(OPS, when="failure")],
        [Notify.webhook(OPS), prod],
        [Notify.webhook(OPS, when="failure"), prod],
        [
            Notify.webhook(OPS, events=[e for e in EVENTS if e != "env-failed"]),
            Notify.ntfy(NTFY, events=["env-failed"]),
        ],
        [
            Notify.webhook(OPS, events=[e for e in EVENTS if EVENTS[e] == CONTROLLER]),
            Notify.ntfy(NTFY, only=["sta*", "production", "wp-*"]),
        ],
    ):
        assert unreached(Alarms(targets=fine), envs) is None, fine
    for targets, words in (
        ([prod], "env-failed of environment 'staging'"),
        ([Notify.webhook(OPS, only=["*"])], "no target gets nix-release-failed"),
        ([Notify.webhook(OPS, events=["env-failed"])], "env-waiting of environment"),
        ([Notify.desktop(), prod], "env-failed of environment 'staging'"),
    ):
        why = unreached(Alarms(targets=targets), envs)
        assert why is not None and words in why, why


def test_events_of_release_runs_need_a_target_only_with_a_release() -> None:
    """A list of every event written before 0.133.0 stays valid."""
    known = [event for event in EVENTS if event not in RUN_EVENTS]
    alarms = Alarms(targets=[Notify.webhook(OPS, events=known)])
    assert unreached(alarms, ["production"]) is None
    why = unreached(alarms, ["production"], releases=True)
    assert why is not None and "release-failed" in why and "release-waiting" in why


def test_the_composition_is_checked_where_its_environments_are_known(
    tmp_path: Path,
) -> None:
    text = (EXAMPLE / "infra.py").read_text()
    plain = "controller=Controller(on=REGISTRY_NODE),"
    assert text.count(plain) == 1

    def declare(number: int, targets: str) -> Composition:
        module = tmp_path / f"infra_{number}.py"
        module.write_text(
            text.replace(
                "from piceli.infra import ",
                "from piceli.gitops.alarms import CONTROLLER, EVENTS\n"
                "from piceli.infra import Alarms, Notify, ",
            ).replace(
                plain,
                f"controller=Controller(on=REGISTRY_NODE, alarms=Alarms([{targets}])),",
            )
        )
        return load_composition(module)

    rest = f"Notify.webhook({OPS!r}, events=[e for e in EVENTS if EVENTS[e] == CONTROLLER])"
    same = declare(1, f"Notify.webhook({OPS!r}), Notify.ntfy({NTFY!r}, only=['main'])")
    # The stored declaration does not hold the alarms: same digests.
    assert same.to_dict() == {
        **load_composition(EXAMPLE / "infra.py").to_dict(), "name": same.name}  # fmt: skip
    declare(2, f"{rest}, Notify.ntfy({NTFY!r}, only=['main', 'rc', 'wp-*'])")
    with pytest.raises(CompositionError, match="environment 'wp-\\*'") as error:
        declare(3, f"{rest}, Notify.ntfy({NTFY!r}, only=['main', 'rc'])")
    assert error.value.code == "composition-invalid"


# ------------------------------------------------------------- routing


def test_each_alarm_goes_to_the_targets_that_chose_it(
    sent: list[tuple[str, str]],
) -> None:
    alarms = Alarms(
        targets=[
            Notify.webhook(OPS),
            Notify.webhook(PROD, only=["prod*"]),
            Notify.ntfy(NTFY, events=["controller-restarted"]),
        ]
    )
    memory: dict[str, Any] = {"version": "0.27.0"}
    _poll(alarms, memory, staging=_failed(), production=_failed())
    assert sent == [
        ("ops", "piceli: production failed"),
        ("prod", "piceli: production failed"),
        ("ops", "piceli: staging failed"),
        ("ops", "piceli: controller restarted"),
        ("ntfy", "piceli: controller restarted"),
    ]
    sent.clear()
    _poll(alarms, memory, staging=DEPLOYED, production=DEPLOYED)
    assert sent == [
        ("ops", "piceli: production recovered"),
        ("prod", "piceli: production recovered"),
        ("ops", "piceli: staging recovered"),
    ]
    assert not memory["failures"]
    assert "example.org" not in json.dumps(memory)  # a digest, never a URL


def test_recovery_goes_to_the_targets_that_got_the_alarm(
    sent: list[tuple[str, str]],
) -> None:
    """The declaration changed while the alarm was open."""
    memory: dict[str, Any] = {}
    before = Alarms(targets=[Notify.webhook(OPS), Notify.webhook(PROD, only=["main"])])
    _poll(before, memory, main=_failed())
    after = Alarms(
        targets=[
            Notify.webhook(OPS),
            Notify.webhook(PROD, only=["production"]),
            Notify.ntfy(NTFY, only=["main"]),
        ]
    )
    sent.clear()
    kept = json.loads(json.dumps(memory))  # a restart
    _poll(after, kept, main=DEPLOYED)
    assert [host for host, _ in sent] == ["ops", "prod"]


def test_an_alarm_opened_before_the_upgrade_recovers_everywhere(
    sent: list[tuple[str, str]],
) -> None:
    memory: dict[str, Any] = {}
    _poll(Alarms(targets=[Notify.webhook(OPS), Notify.webhook(PROD)]), memory,
          main=_failed())  # fmt: skip
    assert "targets" not in memory["open"]["env-failed:main"]  # state unchanged
    sent.clear()
    narrowed = Alarms(
        targets=[Notify.webhook(OPS), Notify.webhook(PROD, only=["production"])]
    )
    _poll(narrowed, memory, main=DEPLOYED)
    assert [host for host, _ in sent] == ["ops", "prod"]


def test_a_target_that_is_down_hides_nothing_from_the_others(
    sent: list[tuple[str, str]],
) -> None:
    alarms = Alarms(
        targets=[
            Notify.webhook("https://down.example.org/hook", only=["main"]),
            Notify.webhook(OPS),
        ]
    )
    memory: dict[str, Any] = {}
    _poll(alarms, memory, main=_failed())
    _poll(alarms, memory, main=DEPLOYED)
    assert [host for host, _ in sent] == ["ops", "ops"]
    assert [(f["target"], f["state"], f["why"]) for f in memory["failures"]] == [
        ("webhook down.example.org", "firing", "timeout"),
        ("webhook down.example.org", "resolved", "timeout"),
    ]


def test_two_entries_for_one_destination_send_one_message(
    sent: list[tuple[str, str]],
) -> None:
    alarms = Alarms(
        targets=[
            Notify.webhook(OPS),
            Notify.webhook(PROD, only=["main"]),
            Notify.webhook(PROD, events=["env-failed"]),
        ]
    )
    _poll(alarms, {}, main=_failed())
    assert [host for host, _ in sent] == ["ops", "prod"]


def test_an_environment_added_after_the_install_is_never_silent(
    sent: list[tuple[str, str]],
) -> None:
    memory: dict[str, Any] = {}
    logs: list[str] = []
    alarms = Alarms(targets=[Notify.webhook(PROD, only=["production"])])
    AlarmSender(alarms, log=logs.append).run(
        memory, _status(qa=_failed()), NOW, _iso(NOW)
    )
    assert sent == []
    (failure,) = memory["failures"]
    assert (failure["alarm"], failure["target"], failure["why"]) == (
        "env-failed:qa", "any target", "no-target")  # fmt: skip
    assert any("env-failed:qa has no target" in line for line in logs)


# ------------------------------------------------------------- Slack


def test_slack_gets_its_own_format_and_no_text_becomes_a_link_or_mention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = _failed()
    failed["failure"] = {
        "log_tail": "<!channel> <https://evil.example.org|ok> a && b @here"
    }
    with receiver() as (url, got):
        monkeypatch.setenv("SLACK_URL", url + "/T0/s3cr3t")
        alarms = Alarms(targets=[Notify.slack(url_env="SLACK_URL")], secret="s")
        memory: dict[str, Any] = {}
        _poll(alarms, memory, main=failed)
    (message,) = got
    assert message["path"] == "/T0/s3cr3t"
    assert message["headers"]["Content-Type"] == "application/json"
    body = json.loads(message["body"])
    text = body["text"]
    assert text.startswith(":warning: piceli: main failed\nmain failed in stage build")
    assert "&lt;!channel&gt;" in text and "a &amp;&amp; b" in text
    assert "<" not in text and ">" not in text
    assert body["parse"] == "none" and "link_names" not in body
    assert body["blocks"] == [
        {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}}
    ]
    assert memory["sent"] == 1 and "s3cr3t" not in json.dumps(memory)


def test_a_long_slack_text_is_cut_between_characters() -> None:
    assert slack_escape("a<b>&") == "a&lt;b&gt;&amp;"
    cut = slack_escape("&" * SLACK_LIMIT)
    assert len(cut) <= SLACK_LIMIT and cut.endswith("&amp;...")


# ------------------------------------------------------------- the follower


def test_follow_raises_only_what_the_desktop_target_chose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from piceli.gitops.alarms import status_view

    alarms = Alarms(targets=[Notify.webhook(OPS), Notify.desktop(only=["production"])])
    failed = _status(staging=_failed(), production=_failed())
    over = _status(staging=DEPLOYED, production=DEPLOYED)
    for status in (failed, over):
        status["controller"]["alarms"] = json.loads(json.dumps(status_view(alarms, {})))
    shown: list[str] = []

    def send(self: Any, payload: Any, title: str, text: str) -> str:
        shown.append(title)
        return "sent"

    monkeypatch.setattr("piceli.train.notify.DesktopNotify.send_message", send)
    reads = iter([failed, over])
    monkeypatch.setattr(DirectoryChannel, "read_status", lambda self: next(reads))
    monkeypatch.setattr("piceli.k8s.cli.gitops_watch.time.sleep", lambda _s: None)
    done = CliRunner().invoke(
        cli,
        ["gitops", "alarms", "--state-dir", str(tmp_path), "--follow", "--polls", "2"],
    )
    assert done.exit_code == 0, done.output
    assert shown == ["piceli: production failed", "piceli: production recovered"]
    assert "ALARM staging failed" in done.stderr  # printed, not raised
