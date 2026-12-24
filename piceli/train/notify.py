"""Notifications when a train ends: a command, a webhook, the desktop.

Declare them on the train, ``Train(..., notify=[...])``:

- :meth:`Notify.command`: runs ``argv`` with the run's summary
  (``piceli.train.summary.v1``, :mod:`piceli.train.summary`) as JSON on
  standard input;
- :meth:`Notify.webhook`: ``POST``\\ s the summary as JSON to a URL (given,
  or read from an environment variable so a secret URL stays out of the
  spec), with headers read from environment variables;
- :meth:`Notify.desktop`: a desktop notification with the summary's
  headline (``osascript`` on macOS, ``notify-send`` elsewhere; nothing when
  neither exists);
- :meth:`Notify.ntfy` (0.28.0): the headline as an ntfy message (``POST``
  of plain text to a topic URL, https://ntfy.sh or a server of your own);
- :meth:`Notify.slack` (0.132.0): the headline as a Slack message (an
  incoming webhook, its URL read from an environment variable).

The same notifiers carry the GitOps controller's alarms (0.28.0,
``Controller(alarms=Alarms(targets=[...]))``, :mod:`piceli.gitops.alarms`):
:meth:`Notify.send_message` sends any message, a train summary or an alarm.
There a target may take only some alarms (0.132.0): ``only=`` environment
names, ``events=`` event names (:meth:`Notify.gets`).

``when="failure"`` notifies only for a run that did not succeed.
Notifications run once the run's result is written, one after the other,
each within its ``timeout``. A failing notifier never changes the run's
result: it is reported as one warning line with ``train-notify-failed``
and recorded in the run record's ``notify`` list.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass
from typing import Any, ClassVar, Literal
from urllib.parse import urlsplit

from piceli.train.model import TrainError
from piceli.train.summary import headline

#: Seconds a notifier may take by default.
DEFAULT_TIMEOUT = 10.0
_HEADER = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
#: ``only=``: an environment or branch name, ``*`` for any characters.
_ONLY = re.compile(r"[A-Za-z0-9*][A-Za-z0-9._/*-]{0,199}")
#: The longest text of a Slack block is 3000 characters, once escaped.
SLACK_LIMIT = 2900


def _invalid(message: str) -> TrainError:
    return TrainError("train-invalid", message)


def _names(value: Any, what: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if (
        isinstance(value, str)
        or not isinstance(value, Sequence)
        or not value
        or not all(isinstance(item, str) for item in value)
    ):
        raise _invalid(
            f"notify {what}= is a list of names (leave it out for every one)"
        )
    return tuple(dict.fromkeys(value))


def _matches(pattern: str, name: str) -> bool:
    """Whether ``name`` matches ``pattern``, where only ``*`` is special."""
    parts = (re.escape(part) for part in pattern.split("*"))
    return re.fullmatch(".*".join(parts), name) is not None


def takes(
    only: Sequence[str] | None,
    events: Sequence[str] | None,
    event: str,
    environment: str | None,
) -> bool:
    """:meth:`Notify.gets` for the filters ``only`` and ``events``."""
    if events is not None and event not in events:
        return False
    if only is None:
        return True
    return environment is not None and any(
        _matches(pattern, environment) for pattern in only
    )


@dataclass(frozen=True)
class Notify:
    """One notification sent when a run ends. Build with :meth:`command`,
    :meth:`webhook` or :meth:`desktop`.

    :param when: ``"always"`` (default) or ``"failure"`` (only a run whose
        result is not ``ok``).
    :param timeout: Seconds the notifier may take.
    :param only: Controller alarms only (0.132.0): the environments whose
        alarms this target gets, by name, ``*`` for any characters
        (``["production", "wp-*"]``). An alarm that is not about an
        environment then never goes here. ``None``: every alarm.
    :param events: Controller alarms only (0.132.0): the events this target
        gets (:data:`piceli.gitops.alarms.EVENTS`). ``None``: every event.
    """

    kind: ClassVar[str] = "notify"

    _: KW_ONLY
    when: Literal["always", "failure"] = "always"
    timeout: float = DEFAULT_TIMEOUT
    only: Sequence[str] | None = None
    events: Sequence[str] | None = None

    def __post_init__(self) -> None:
        if self.when not in {"always", "failure"}:
            raise _invalid('notify when must be "always" or "failure"')
        if not isinstance(self.timeout, int | float) or not 0 < self.timeout <= 300:
            raise _invalid("notify timeout must be between 0 and 300 seconds")
        object.__setattr__(self, "timeout", float(self.timeout))
        only = _names(self.only, "only")
        for name in only or ():
            if not _ONLY.fullmatch(name):
                raise _invalid(
                    f"notify only=: {name!r} is no environment name "
                    "(* stands for any characters)"
                )
        object.__setattr__(self, "only", only)
        events = _names(self.events, "events")
        if events is not None:
            from piceli.gitops.alarms import EVENTS

            for name in events:
                if name not in EVENTS:
                    raise _invalid(
                        f"notify events=: unknown event {name!r}; the events are "
                        + ", ".join(EVENTS)
                    )
        object.__setattr__(self, "events", events)

    @staticmethod
    def command(
        argv: Sequence[str],
        *,
        when: Literal["always", "failure"] = "always",
        timeout: float = DEFAULT_TIMEOUT,
    ) -> CommandNotify:
        """Run ``argv`` (in the caller's directory and environment) with the
        summary JSON on standard input; exit status 0 is success."""
        return CommandNotify(argv=tuple(argv), when=when, timeout=timeout)

    @staticmethod
    def webhook(
        url: str | None = None,
        *,
        url_env: str | None = None,
        headers_env: Mapping[str, str] | None = None,
        when: Literal["always", "failure"] = "always",
        timeout: float = DEFAULT_TIMEOUT,
        only: Sequence[str] | None = None,
        events: Sequence[str] | None = None,
    ) -> WebhookNotify:
        """``POST`` the summary JSON to ``url`` (or the URL in the environment
        variable ``url_env``). ``headers_env`` maps a header name to the
        environment variable holding its value (``{"Authorization":
        "TRAIN_HOOK_TOKEN"}``); values never enter the spec or the output.
        A 2xx response is success."""
        return WebhookNotify(
            url=url,
            url_env=url_env,
            headers_env=tuple(sorted((headers_env or {}).items())),
            when=when,
            timeout=timeout,
            only=only,
            events=events,
        )

    @staticmethod
    def desktop(
        *,
        when: Literal["always", "failure"] = "always",
        timeout: float = DEFAULT_TIMEOUT,
        only: Sequence[str] | None = None,
        events: Sequence[str] | None = None,
    ) -> DesktopNotify:
        """A desktop notification with the summary's headline: ``osascript``
        on macOS, ``notify-send`` elsewhere; skipped when neither exists."""
        return DesktopNotify(when=when, timeout=timeout, only=only, events=events)

    @staticmethod
    def ntfy(
        url: str | None = None,
        *,
        url_env: str | None = None,
        token_env: str | None = None,
        when: Literal["always", "failure"] = "always",
        timeout: float = DEFAULT_TIMEOUT,
        only: Sequence[str] | None = None,
        events: Sequence[str] | None = None,
    ) -> NtfyNotify:
        """An ntfy message (0.28.0): ``POST`` the headline as plain text to
        the topic URL ``url`` (or the URL in the environment variable
        ``url_env``), with its title in the ``Title`` header.
        ``token_env`` names the environment variable holding an access token
        (sent as ``Authorization: Bearer``). A 2xx response is success."""
        return NtfyNotify(
            url=url,
            url_env=url_env,
            token_env=token_env,
            when=when,
            timeout=timeout,
            only=only,
            events=events,
        )

    @staticmethod
    def slack(
        *,
        url_env: str,
        when: Literal["always", "failure"] = "always",
        timeout: float = DEFAULT_TIMEOUT,
        only: Sequence[str] | None = None,
        events: Sequence[str] | None = None,
    ) -> SlackNotify:
        """A Slack message (0.132.0): ``POST`` the title and text to the
        incoming webhook whose URL is in the environment variable
        ``url_env`` (the URL is a secret, so it is never given here). The
        text is sent as it is: nothing in it becomes a link or a mention.
        A 2xx response is success."""
        return SlackNotify(
            url_env=url_env, when=when, timeout=timeout, only=only, events=events
        )

    def wanted(self, summary: Mapping[str, Any]) -> bool:
        return self.when == "always" or summary.get("ok") is not True

    @property
    def filtered(self) -> bool:
        """Whether it takes only some alarms (``only=``, ``events=``)."""
        return self.only is not None or self.events is not None

    def gets(self, event: str, environment: str | None) -> bool:
        """Whether this target takes the alarm ``event`` (0.132.0).

        :param environment: The environment the alarm is about; ``None``:
            it is about none, which only a target without ``only=`` takes.
        """
        return takes(self.only, self.events, event, environment)

    def label(self) -> str:
        return self.kind

    def variables(self) -> tuple[str, ...]:
        """The environment variables this notifier reads (names only)."""
        return ()

    def send(self, summary: Mapping[str, Any]) -> str:
        """Send a train summary; returns ``sent`` or ``skipped`` (raises on failure)."""
        verdict = "succeeded" if summary.get("ok") else "needs attention"
        return self.send_message(
            summary, f"piceli train {summary.get('train')} {verdict}", headline(summary)
        )

    def send_message(self, payload: Mapping[str, Any], title: str, text: str) -> str:
        """Send one message (0.28.0): ``payload`` is the JSON a command or a
        webhook receives, ``title`` and ``text`` what a person reads (the
        desktop, ntfy). Returns ``sent`` or ``skipped``; raises on failure."""
        raise NotImplementedError

    def _fields(self) -> dict[str, Any]:
        return {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "when": self.when,
            "timeout": self.timeout,
            **self._fields(),
            # 0.132.0, only when set: other declarations keep their digests.
            **({"only": list(self.only)} if self.only is not None else {}),
            **({"events": list(self.events)} if self.events is not None else {}),
        }


@dataclass(frozen=True)
class CommandNotify(Notify):
    """:meth:`Notify.command`."""

    kind: ClassVar[str] = "command"

    argv: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        if isinstance(self.argv, str) or not all(
            isinstance(item, str) for item in self.argv
        ):
            raise _invalid("Notify.command argv must be a list of strings")
        if not self.argv or not self.argv[0]:
            raise _invalid("Notify.command argv is empty")
        object.__setattr__(self, "argv", tuple(self.argv))

    def label(self) -> str:
        return f"command {os.path.basename(self.argv[0])}"

    def send_message(self, payload: Mapping[str, Any], title: str, text: str) -> str:
        done = subprocess.run(
            list(self.argv),
            input=json.dumps(payload, sort_keys=True).encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=self.timeout,
            check=False,
            start_new_session=True,
        )
        if done.returncode != 0:
            raise OSError(f"exit {done.returncode}")
        return "sent"

    def _fields(self) -> dict[str, Any]:
        return {"argv": list(self.argv)}


def _check_url(url: str, what: str = "Notify.webhook") -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise _invalid(f"{what} url must be an http:// or https:// URL")


def _resolve_url(url: str | None, url_env: str | None) -> str:
    found = url or os.environ.get(url_env or "", "").strip()
    if not found:
        raise OSError("url unset")
    parts = urlsplit(found)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise OSError("url invalid")  # never the URL itself: it may hold a token
    return found


def _post(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> None:
    """``POST`` once (no retry, no redirect); raises ``OSError`` on a non-2xx."""
    from urllib3 import PoolManager, Timeout

    pool = PoolManager()
    try:
        response = pool.request(
            "POST",
            url,
            body=body,
            headers=dict(headers),
            timeout=Timeout(total=timeout),
            retries=False,
            redirect=False,
        )
    finally:
        pool.clear()
    if not 200 <= response.status < 300:
        raise OSError(f"status {response.status}")


@dataclass(frozen=True)
class WebhookNotify(Notify):
    """:meth:`Notify.webhook`."""

    kind: ClassVar[str] = "webhook"

    url: str | None = None
    url_env: str | None = None
    headers_env: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.url is None) == (self.url_env is None):
            raise _invalid("Notify.webhook needs one of url or url_env")
        if self.url is not None:
            if not isinstance(self.url, str):
                raise _invalid("Notify.webhook url must be a string")
            _check_url(self.url)
        if self.url_env is not None and not (
            isinstance(self.url_env, str) and _ENV.fullmatch(self.url_env)
        ):
            raise _invalid("Notify.webhook url_env must name an environment variable")
        pairs = tuple(self.headers_env)
        for pair in pairs:
            if (
                not isinstance(pair, tuple)
                or len(pair) != 2
                or not isinstance(pair[0], str)
                or not _HEADER.fullmatch(pair[0])
                or not isinstance(pair[1], str)
                or not _ENV.fullmatch(pair[1])
            ):
                raise _invalid(
                    "Notify.webhook headers_env maps header names to environment "
                    "variable names"
                )
        object.__setattr__(self, "headers_env", tuple(sorted(pairs)))

    def label(self) -> str:
        if self.url_env:
            return f"webhook ${self.url_env}"
        return f"webhook {urlsplit(self.url or '').hostname}"

    def variables(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                [*([self.url_env] if self.url_env else [])]
                + [variable for _, variable in self.headers_env]
            )
        )

    def send_message(self, payload: Mapping[str, Any], title: str, text: str) -> str:
        headers = {"Content-Type": "application/json"}
        for name, variable in self.headers_env:
            value = os.environ.get(variable)
            if value is None:
                raise OSError("header unset")
            headers[name] = value
        _post(
            _resolve_url(self.url, self.url_env),
            json.dumps(payload, sort_keys=True).encode(),
            headers,
            self.timeout,
        )
        return "sent"

    def _fields(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "url_env": self.url_env,
            "headers_env": dict(self.headers_env),
        }


def desktop_argv(
    title: str, body: str, *, platform: str | None = None
) -> list[str] | None:
    """The command showing a desktop notification here, or ``None``.

    The text goes in as arguments, never into a script: ``osascript`` reads
    them with ``on run argv``.
    """
    platform = platform or sys.platform
    if platform == "darwin":
        tool = shutil.which("osascript")
        if tool is None:
            return None
        return [
            tool,
            "-e",
            "on run argv",
            "-e",
            "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e",
            "end run",
            title,
            body,
        ]
    tool = shutil.which("notify-send")
    return None if tool is None else [tool, "--app-name=piceli", title, body]


@dataclass(frozen=True)
class DesktopNotify(Notify):
    """:meth:`Notify.desktop`."""

    kind: ClassVar[str] = "desktop"

    def send_message(self, payload: Mapping[str, Any], title: str, text: str) -> str:
        argv = desktop_argv(title, text)
        if argv is None:
            return "skipped"
        done = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=self.timeout,
            check=False,
        )
        if done.returncode != 0:
            raise OSError(f"exit {done.returncode}")
        return "sent"


@dataclass(frozen=True)
class NtfyNotify(Notify):
    """:meth:`Notify.ntfy` (0.28.0)."""

    kind: ClassVar[str] = "ntfy"

    url: str | None = None
    url_env: str | None = None
    token_env: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.url is None) == (self.url_env is None):
            raise _invalid("Notify.ntfy needs one of url or url_env")
        if self.url is not None:
            if not isinstance(self.url, str):
                raise _invalid("Notify.ntfy url must be a string")
            _check_url(self.url, "Notify.ntfy")
        for name, value in (("url_env", self.url_env), ("token_env", self.token_env)):
            if value is not None and not (
                isinstance(value, str) and _ENV.fullmatch(value)
            ):
                raise _invalid(f"Notify.ntfy {name} must name an environment variable")

    def label(self) -> str:
        if self.url_env:
            return f"ntfy ${self.url_env}"
        return f"ntfy {urlsplit(self.url or '').hostname}"  # never the topic

    def variables(self) -> tuple[str, ...]:
        return tuple(item for item in (self.url_env, self.token_env) if item)

    def send_message(self, payload: Mapping[str, Any], title: str, text: str) -> str:
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            # HTTP headers are latin-1: keep the title ASCII.
            "Title": title.encode("ascii", "replace").decode(),
            "Tags": "white_check_mark" if payload.get("ok") else "warning",
            "Priority": "default" if payload.get("ok") else "high",
        }
        if self.token_env:
            token = os.environ.get(self.token_env)
            if not token:
                raise OSError("token unset")
            headers["Authorization"] = f"Bearer {token}"
        _post(
            _resolve_url(self.url, self.url_env), text.encode(), headers, self.timeout
        )
        return "sent"

    def _fields(self) -> dict[str, Any]:
        return {"url": self.url, "url_env": self.url_env, "token_env": self.token_env}


def slack_escape(text: str, limit: int = SLACK_LIMIT) -> str:
    """``text`` with Slack's control characters (``&``, ``<``, ``>``) escaped,
    so it holds no link and no mention, cut to ``limit`` characters."""
    entities = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
    parts = [entities.get(char, char) for char in text]
    if sum(map(len, parts)) <= limit:
        return "".join(parts)
    size, kept = 3, []  # never cut inside an entity
    for part in parts:
        size += len(part)
        if size > limit:
            break
        kept.append(part)
    return "".join(kept) + "..."


@dataclass(frozen=True)
class SlackNotify(Notify):
    """:meth:`Notify.slack` (0.132.0)."""

    kind: ClassVar[str] = "slack"

    url_env: str = ""

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (isinstance(self.url_env, str) and _ENV.fullmatch(self.url_env)):
            raise _invalid("Notify.slack url_env must name an environment variable")

    def label(self) -> str:
        return f"slack ${self.url_env}"

    def variables(self) -> tuple[str, ...]:
        return (self.url_env,)

    def send_message(self, payload: Mapping[str, Any], title: str, text: str) -> str:
        icon = ":white_check_mark:" if payload.get("ok") else ":warning:"
        message = f"{icon} " + slack_escape(f"{title}\n{text}")
        body = {
            # What a phone notification shows. "parse": no URL becomes a link.
            "text": message,
            "parse": "none",
            "unfurl_links": False,
            "unfurl_media": False,
            # What the channel shows. "verbatim": no URL or name in the text
            # becomes a link or a mention; escaping covers the <...> forms.
            "blocks": [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": message, "verbatim": True},
                }
            ],
        }
        _post(
            _resolve_url(None, self.url_env),
            json.dumps(body, sort_keys=True).encode(),
            {"Content-Type": "application/json"},
            self.timeout,
        )
        return "sent"

    def _fields(self) -> dict[str, Any]:
        return {"url_env": self.url_env}


_KINDS: Mapping[str, type[Notify]] = {
    "command": CommandNotify,
    "webhook": WebhookNotify,
    "desktop": DesktopNotify,
    "ntfy": NtfyNotify,
    "slack": SlackNotify,
}


def notify_from_dict(data: Mapping[str, Any]) -> Notify:
    """The notifier :meth:`Notify.to_dict` wrote."""
    kind = _KINDS.get(str(data.get("kind")))
    if kind is None:
        raise _invalid(f"unknown notify kind {data.get('kind')!r}")
    common: dict[str, Any] = {
        "when": data.get("when", "always"),
        "timeout": data.get("timeout", DEFAULT_TIMEOUT),
        "only": data.get("only"),
        "events": data.get("events"),
    }
    if kind is CommandNotify:
        return CommandNotify(argv=tuple(data.get("argv") or ()), **common)
    if kind is WebhookNotify:
        return WebhookNotify(
            url=data.get("url"),
            url_env=data.get("url_env"),
            headers_env=tuple(sorted((data.get("headers_env") or {}).items())),
            **common,
        )
    if kind is NtfyNotify:
        return NtfyNotify(
            url=data.get("url"),
            url_env=data.get("url_env"),
            token_env=data.get("token_env"),
            **common,
        )
    if kind is SlackNotify:
        return SlackNotify(url_env=str(data.get("url_env") or ""), **common)
    return DesktopNotify(**common)


#: The fixed messages of a failed send: none can hold a URL or a secret.
_SAFE_REASON = re.compile(
    r"status \d{3}|exit -?\d+|(?:url|header|token) unset|url invalid"
)


def failure_reason(error: Exception) -> str:
    """Why a send failed, for ``piceli gitops alarms test`` (0.132.0):
    ``timeout``, one of this module's fixed messages (``status 403``, ``url
    unset``) or the error's type. Never another library's message: it may
    hold the URL."""
    if type(error) is OSError and _SAFE_REASON.fullmatch(str(error)):
        return str(error)
    return _failure_name(error)


def _failure_name(error: Exception) -> str:
    return (
        "timeout"
        if isinstance(error, subprocess.TimeoutExpired | TimeoutError)
        else type(error).__name__
    )


def send_all(
    notifiers: Sequence[Notify],
    summary: Mapping[str, Any],
    warn: Callable[[str], None],
) -> list[dict[str, Any]]:
    """Send a train summary with every wanted notifier; one outcome per
    notifier. Never raises."""
    return deliver_all(notifiers, summary, warn)


def deliver_all(
    notifiers: Sequence[Notify],
    payload: Mapping[str, Any],
    warn: Callable[[str], None],
    *,
    message: tuple[str, str] | None = None,
    code: str = "train-notify-failed",
) -> list[dict[str, Any]]:
    """Send ``payload`` with every wanted notifier (0.28.0): a train summary
    when ``message`` is ``None``, else ``(title, text)`` with
    :meth:`Notify.send_message`. A failure is one warning line with
    ``code`` and the notifier's label (never a URL or a token). Never raises."""
    summary = payload
    outcomes: list[dict[str, Any]] = []
    for index, notifier in enumerate(notifiers):
        label = notifier.label()
        if not notifier.wanted(summary):
            outcomes.append(
                {"notify": index, "kind": notifier.kind, "state": "not-wanted"}
            )
            continue
        try:
            state = (
                notifier.send(summary)
                if message is None
                else notifier.send_message(summary, *message)
            )
        except Exception as error:  # a notifier never changes the run's result
            why = _failure_name(error)
            warn(f"warning: notification {label} failed ({why}) [{code}]")
            outcomes.append(
                {
                    "notify": index,
                    "kind": notifier.kind,
                    "state": "failed",
                    "reason": code,
                    "why": why,
                }
            )
            continue
        outcomes.append({"notify": index, "kind": notifier.kind, "state": state})
    return outcomes
