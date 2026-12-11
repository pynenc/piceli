"""A network-policy probe that runs after a client chart installs (0.113.0).

A chart's NetworkPolicies isolate the app only where the cluster's network
plugin enforces them; elsewhere the API server stores them and nothing
happens. The probe tells which, as Helm hooks ``post-install`` and
``post-upgrade``:

- a ServiceAccount, a Role (create, get and delete pods, create and update
  ConfigMaps, list NetworkPolicies, all in the release namespace) and its
  RoleBinding,
- a NetworkPolicy that lets the probe's Job reach the API server, and one
  that denies every egress of the probe's test pod (``<name>-client``),
- a Job running :data:`POLICY_SCRIPT` (Python's standard library) in
  :data:`~piceli.bundle.probe.DEFAULT_IMAGE` or the image given.

The script first connects to the API server itself (the control: the same
address must be reachable without the deny policy), then creates the test
pod, which tries the same address for a few seconds (:data:`CLIENT_SCRIPT`)
and reports ``connected``, ``refused``, ``timeout`` or ``unreachable`` as its
termination message. Connected means NetworkPolicies are ``not enforced``;
blocked means ``enforced``; anything else (the control fails, the test pod
does not finish, another policy also admits its traffic) is ``unknown`` with
the reason. The result goes to the ConfigMap ``<name>`` (keys ``result`` and
``detail``), which stays after the hooks are deleted, and to the Job's log.
The Job always succeeds: the probe warns, it never fails an install.

Why egress to the API server, not ingress to a pod of the namespace: every
bundle carries ``<bundle>-default-deny``, which selects every pod of the
namespace and admits ingress from (and egress to) every other pod of it.
NetworkPolicies add up, so a deny policy on a test target in the namespace
would always be overruled by it and the probe would read ``not enforced`` on
every cluster. The API server is outside the namespace, every pod knows its
address (``KUBERNETES_SERVICE_HOST``), and no policy of the chart admits it
for the test pod; one that might (an app policy selecting it with egress to
any address on the API server's port) makes the result ``unknown``.

Every object, and the pod the script creates, passes the bundle's safety
gate. Chart only: a kustomize bundle has no hooks.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from piceli.bundle.build import PART_OF, BundleError
from piceli.bundle.probe import (
    _CONTAINER_SECURITY,
    _DIGEST,
    _SMALL,
    COMPONENT,
    DEFAULT_IMAGE,
    IMAGE_TOKEN,
    NAME_TOKEN,
    NOBODY,
    PULL_TOKEN,
    _pod_security,
    as_json,
)

#: The component label of the probe Job's pod, and of the test pod it makes.
JOB_COMPONENT = "policy-probe"
CLIENT_COMPONENT = "policy-probe-client"
#: What the probe finds (the ConfigMap's ``result``).
RESULTS = ("enforced", "not enforced", "unknown")
#: Hook order: the RBAC and the policies before the Job.
WEIGHTS = {
    "ServiceAccount": "-30",
    "Role": "-25",
    "RoleBinding": "-20",
    "NetworkPolicy": "-15",
    "Job": "-10",
}
HOOK_ANNOTATIONS = {
    "helm.sh/hook": "post-install,post-upgrade",
    "helm.sh/hook-delete-policy": "before-hook-creation,hook-succeeded",
}
#: A service mesh sidecar would answer the test pod's connection itself
#: (and read ``not enforced``): the test pod asks for none.
NO_SIDECAR = {
    "sidecar.istio.io/inject": "false",
    "linkerd.io/inject": "disabled",
}

#: ``connect(host, port, wait)``, shared by both scripts.
_CONNECT = r"""

def connect(host, port, wait):
    # "connected", "refused", "timeout", "unreachable" or "error: <reason>"
    try:
        with socket.create_connection((host, int(port)), timeout=wait):
            return "connected"
    except ConnectionRefusedError:
        return "refused"
    except (socket.timeout, TimeoutError):
        return "timeout"
    except OSError as error:
        if error.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EACCES, errno.EPERM):
            return "unreachable"
        return "error: " + (error.strerror or type(error).__name__)
    except (ValueError, TypeError) as error:
        return "error: " + type(error).__name__
"""

#: The test pod's script: after ``PROBE_SETTLE`` seconds (default 3, time
#: for the network plugin to apply the deny policy), up to ``PROBE_TRIES``
#: (3) connections to the API server, 2 seconds apart, stopping at the first
#: that is not ``connected``. The last outcome is the termination message
#: (``PROBE_MESSAGE`` for tests). It always exits 0.
CLIENT_SCRIPT = (
    r"""
import errno, os, socket, sys, time
"""
    + _CONNECT
    + r"""

def main():
    host = os.environ.get("KUBERNETES_SERVICE_HOST") or ""
    port = os.environ.get("KUBERNETES_SERVICE_PORT") or "443"
    if not host:
        return "error: no API server address in this pod"
    time.sleep(float(os.environ.get("PROBE_SETTLE") or "3"))
    outcome = "error: no connection tried"
    for number in range(int(os.environ.get("PROBE_TRIES") or "3")):
        if number:
            time.sleep(2)
        outcome = connect(host, port, 3)
        if outcome != "connected":
            break
    return outcome


try:
    outcome = main()
except Exception as error:
    outcome = "error: " + type(error).__name__
try:
    with open(os.environ.get("PROBE_MESSAGE") or "/dev/termination-log", "w") as out:
        out.write(outcome)
except OSError:
    pass
sys.stdout.write(outcome + "\n")
sys.exit(0)
"""
)

#: The Job's script. Environment: ``PROBE_NAME`` (the ConfigMap; the test
#: pod is ``<name>-client``), ``PROBE_IMAGE``, ``PROBE_TIMEOUT`` and
#: ``PROBE_POLL`` (seconds), ``PROBE_POD`` (the test pod's JSON with
#: ``@NAME@``, ``@IMAGE@`` and ``"@PULL@"``), ``PROBE_PULL_SECRETS`` (a JSON
#: list), ``PROBE_RESULT`` (the ConfigMap's JSON with ``@NAME@``);
#: ``SERVICE_ACCOUNT_DIR`` and ``PROBE_API`` (a base URL) for tests. The
#: decision is :func:`decide` inside it, run without a cluster by executing
#: the script under another ``__name__``. It always exits 0.
POLICY_SCRIPT = (
    r"""
import errno, json, os, signal, socket, ssl, sys, time, urllib.error, urllib.request
"""
    + _CONNECT
    + r"""

BLOCKED = ("refused", "timeout", "unreachable")
#: Ports an egress rule may admit the API server on, besides the service's.
API_PORTS = (443, 6443)
API = {}


class Stopped(Exception):
    pass


def say(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def one_line(text):
    return " ".join(str(text or "").split())


def selects(selector, labels):
    # whether a NetworkPolicy's podSelector selects a pod with these labels
    selector = selector or {}
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for item in selector.get("matchExpressions") or ():
        key, operator, values = item.get("key"), item.get("operator"), item.get("values") or ()
        if operator == "In" and labels.get(key) not in values:
            return False
        if operator == "NotIn" and key in labels and labels[key] in values:
            return False
        if operator == "Exists" and key not in labels:
            return False
        if operator == "DoesNotExist" and key in labels:
            return False
    return True


def opens(rule, ports):
    # whether an egress rule may admit the API server: a peer beyond the
    # namespace's pods, on one of its ports
    peers = rule.get("to") or ()
    if peers and all(set(peer) <= {"podSelector"} for peer in peers):
        return False
    given = rule.get("ports") or ()
    if not given:
        return True
    for item in given:
        port = item.get("port")
        if port is None or isinstance(port, str):
            return True
        end = item.get("endPort") or port
        if any(port <= int(number) <= end for number in ports):
            return True
    return False


def admitting(policies, labels, ports, own=()):
    # names of the policies (not the probe's own) that may let a pod with
    # these labels reach the API server
    names = []
    for item in policies.get("items") or ():
        meta = item.get("metadata") or {}
        spec = item.get("spec") or {}
        if meta.get("name") in own:
            continue
        types = spec.get("policyTypes") or (
            ["Ingress", "Egress"] if spec.get("egress") is not None else ["Ingress"])
        if "Egress" not in types or not selects(spec.get("podSelector"), labels):
            continue
        if any(opens(rule, ports) for rule in spec.get("egress") or ()):
            names.append(str(meta.get("name") or "?"))
    return sorted(names)


def decide(control, outcome, others=()):
    # (result, detail) from the Job's own connection to the API server
    # (control), the test pod's (outcome) and the other policies that admit it
    if control != "connected":
        return ("unknown", "the probe's own pod cannot reach the API server either (%s), "
                "so a blocked test would prove nothing" % control)
    if others:
        return ("unknown", "the NetworkPolicy %s also lets the test pod reach the API "
                "server, so the test would prove nothing" % ", ".join(others))
    if outcome == "connected":
        return ("not enforced", "a pod whose NetworkPolicy denies all egress still reached "
                "the API server: the network plugin ignores NetworkPolicies, so the "
                "chart's policies do not isolate the app")
    if outcome in BLOCKED:
        return ("enforced", "a pod whose NetworkPolicy denies all egress could not reach "
                "the API server (%s)" % outcome)
    text = str(outcome or "")
    if text.startswith("error: "):
        text = text[len("error: "):]
    return "unknown", text or "the test pod gave no outcome"


def line(result, detail):
    if result == "enforced":
        return "policy probe: NetworkPolicies are enforced: " + detail
    if result == "not enforced":
        return "policy probe: WARNING: NetworkPolicies are not enforced: " + detail
    return "policy probe: cannot tell whether NetworkPolicies are enforced: " + detail


def outcome_of(pod):
    # (done, text): the test pod's outcome once it ended, else its state
    status = pod.get("status") or {}
    phase = str(status.get("phase") or "Pending")
    for item in status.get("containerStatuses") or ():
        state = item.get("state") or {}
        ended = state.get("terminated")
        if ended:
            return True, one_line(ended.get("message")) or (
                "error: the test pod ended without an outcome (exit %s)" % ended.get("exitCode"))
        reason = (state.get("waiting") or {}).get("reason")
        if reason:
            return False, phase + ": " + str(reason)
    if phase in ("Succeeded", "Failed"):
        return True, "error: the test pod ended %s without an outcome" % phase
    return False, phase


def api(method, path, body=None):
    # (HTTP status, JSON document or {}); status 0: unreachable
    headers = {"Authorization": "Bearer " + API["token"]}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = body.encode()
    request = urllib.request.Request(API["base"] + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20, context=API["context"]) as answer:
            code, text = answer.status, answer.read()
    except urllib.error.HTTPError as error:
        code, text = error.code, error.read()
    except (OSError, ValueError):
        return 0, {}
    try:
        found = json.loads(text or b"{}")
    except ValueError:
        found = {}
    return code, found if isinstance(found, dict) else {}


def place(pod, pods):
    # the test pod runs where this Job's pod may run
    me = os.environ.get("HOSTNAME") or ""
    if not me:
        return
    code, own = api("GET", pods + "/" + me)
    if not 200 <= code < 300:
        return
    spec = own.get("spec") or {}
    target = pod.setdefault("spec", {})
    for key in ("nodeSelector", "tolerations"):
        if spec.get(key):
            target[key] = spec[key]
    node = (spec.get("affinity") or {}).get("nodeAffinity")
    if node:
        target["affinity"] = {"nodeAffinity": node}


def cleanup():
    if API.get("pods") and API.get("client"):
        api("DELETE", API["pods"] + "/" + API["client"] + "?gracePeriodSeconds=0")


def create(path, body, timeout, poll, start):
    # "" once created, else why not (waiting out a test pod an earlier run left)
    while True:
        code, found = api("POST", path, body)
        if 200 <= code < 300:
            return ""
        if code == 0:
            return "cannot reach the API server at " + API["base"]
        if code != 409:
            return "the cluster refused the test pod (HTTP %d: %s)" % (code, one_line(found.get("message")))
        if time.time() - start >= timeout:
            return "the test pod of an earlier run is still being deleted"
        time.sleep(poll)


def probe():
    # (result, detail): the whole check, against the cluster
    sa = os.environ.get("SERVICE_ACCOUNT_DIR") or "/var/run/secrets/kubernetes.io/serviceaccount"
    host = os.environ.get("KUBERNETES_SERVICE_HOST") or ""
    if not host:
        return "unknown", "not in a pod (no KUBERNETES_SERVICE_HOST)"
    port = int(os.environ.get("KUBERNETES_SERVICE_PORT") or "443")
    timeout = int(os.environ.get("PROBE_TIMEOUT") or "120")
    poll = float(os.environ.get("PROBE_POLL") or "2")
    start = time.time()
    name = os.environ["PROBE_NAME"]
    API["name"] = name
    API["base"] = os.environ.get("PROBE_API") or "https://%s:%d" % (
        "[" + host + "]" if ":" in host else host, port)
    API["token"] = open(sa + "/token").read().strip()
    API["namespace"] = ns = open(sa + "/namespace").read().strip()
    API["context"] = None if API["base"].startswith("http://") else ssl.create_default_context(
        cafile=sa + "/ca.crt")
    control = connect(host, port, 5)
    if control != "connected":
        return decide(control, "")
    client = name + "-client"
    pods = "/api/v1/namespaces/" + ns + "/pods"
    pod = json.loads(os.environ["PROBE_POD"].replace("@NAME@", client)
                     .replace("@IMAGE@", os.environ.get("PROBE_IMAGE") or "")
                     .replace('"@PULL@"', os.environ.get("PROBE_PULL_SECRETS") or "[]"))
    labels = (pod.get("metadata") or {}).get("labels") or {}
    code, found = api("GET", "/apis/networking.k8s.io/v1/namespaces/" + ns + "/networkpolicies")
    if 200 <= code < 300:
        others = admitting(found, labels, (port,) + API_PORTS, own=(name, client))
        if others:
            return decide(control, "", others)
    place(pod, pods)
    API["pods"], API["client"] = pods, client
    cleanup()
    refused = create(pods, json.dumps(pod), timeout, poll, start)
    if refused:
        return "unknown", refused
    state = "Pending"
    while True:
        code, found = api("GET", pods + "/" + client)
        if 200 <= code < 300:
            done, text = outcome_of(found)
            if done:
                return decide(control, text)
            state = text
        if time.time() - start >= timeout:
            return "unknown", "the test pod did not finish in %ds (%s)" % (timeout, state)
        time.sleep(poll)


def write(result, detail):
    # keep the result in the ConfigMap PROBE_NAME: "" or why not
    if not API.get("namespace"):
        return "the probe did not reach the cluster"
    body = json.loads(os.environ["PROBE_RESULT"].replace("@NAME@", API["name"]))
    body["data"] = {"result": result, "detail": detail}
    text = json.dumps(body, sort_keys=True)
    path = "/api/v1/namespaces/" + API["namespace"] + "/configmaps"
    code, found = api("POST", path, text)
    if code == 409:
        code, found = api("PUT", path + "/" + API["name"], text)
    if 200 <= code < 300:
        return ""
    if code == 0:
        return "cannot reach the API server"
    return "HTTP %d: %s" % (code, one_line(found.get("message")))


def stop(*_):
    raise Stopped("stopped by a signal")


def main():
    try:
        result, detail = probe()
    except BaseException as error:
        result, detail = "unknown", "the probe stopped: " + (one_line(error) or type(error).__name__)
    try:
        failed = write(result, detail)
    except BaseException as error:
        failed = one_line(error) or type(error).__name__
    try:
        cleanup()
    except BaseException:
        pass
    say(line(result, detail))
    if failed:
        say("policy probe: could not keep the result in ConfigMap %s (%s)"
            % (API.get("name") or "?", failed))


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    try:
        main()
    finally:
        sys.exit(0)
"""
)


@dataclass(frozen=True)
class PolicyProbe:
    """Check after install whether NetworkPolicies are enforced (0.113.0).

    ``HelmChart(pipeline, policy_probe=PolicyProbe())`` adds Helm
    ``post-install`` and ``post-upgrade`` hooks: a Job checks whether the
    cluster's network plugin enforces NetworkPolicies (a test pod whose
    policy denies all egress tries to reach the API server) and writes
    ``enforced``, ``not enforced`` or ``unknown`` with a reason to the
    ConfigMap ``<release>-policy-probe`` (keys ``result`` and ``detail``).
    It never fails the install. The chart values ``policyProbe.enabled``
    and ``policyProbe.timeoutSeconds`` turn it off and change the wait.

    :param image: An image with ``python3``, pinned by digest like every
        image of a chart. Empty (the default):
        :data:`~piceli.bundle.probe.DEFAULT_IMAGE`, Piceli's controller image.
    :param timeout_seconds: The default wait for the test pod, 10 to 3600.

    Example::

        chart = HelmChart(pipeline, policy_probe=PolicyProbe())
    """

    image: str = ""
    timeout_seconds: int = 120

    @property
    def pinned(self) -> str:
        """The image the probe runs: ``image``, else ``DEFAULT_IMAGE``."""
        return self.image or DEFAULT_IMAGE

    def command(self) -> list[str]:
        """The Job's command."""
        return ["python3", "-I", "-B", "-c", POLICY_SCRIPT]

    def checked(self) -> PolicyProbe:
        """``self``, or :class:`~piceli.bundle.build.BundleError` ``bundle-invalid``."""
        if not isinstance(self.image, str) or not _DIGEST.search(self.pinned):
            raise BundleError(
                "bundle-invalid",
                "policy_probe image must be pinned by digest in a registry "
                "(repository@sha256:...), like every image of a chart",
            )
        timeout = self.timeout_seconds
        if (
            not isinstance(timeout, int)
            or isinstance(timeout, bool)
            or not (10 <= timeout <= 3600)
        ):
            raise BundleError(
                "bundle-invalid", "policy_probe timeout_seconds: 10 to 3600"
            )
        return self


# ------------------------------------------------------------------- objects


def _labels(bundle: str, component: str) -> dict[str, str]:
    return {PART_OF: bundle, COMPONENT: component}


def client_manifest(bundle: str, annotation: Mapping[str, str]) -> dict[str, Any]:
    """The test pod the script creates, with the placeholders it replaces."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": NAME_TOKEN,
            "labels": _labels(bundle, CLIENT_COMPONENT),
            "annotations": {**annotation, **NO_SIDECAR},
        },
        "spec": {
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "command": ["python3", "-I", "-B", "-c", CLIENT_SCRIPT],
                    "image": IMAGE_TOKEN,
                    "name": "probe",
                    "resources": json.loads(json.dumps(_SMALL)),
                    "securityContext": json.loads(json.dumps(_CONTAINER_SECURITY)),
                }
            ],
            "imagePullSecrets": PULL_TOKEN,
            "restartPolicy": "Never",
            "securityContext": _pod_security(NOBODY, NOBODY),
        },
    }


def result_manifest(bundle: str, annotation: Mapping[str, str]) -> dict[str, Any]:
    """The ConfigMap the script writes (its ``data`` set by the script)."""
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": NAME_TOKEN,
            "labels": _labels(bundle, JOB_COMPONENT),
            "annotations": dict(annotation),
        },
    }


@dataclass(frozen=True)
class Names:
    """The values the hook objects hold: literals for the safety gate, Helm
    template sites for the chart."""

    name: str  # the namespaced objects and the ConfigMap
    client: str  # the test pod's NetworkPolicy
    namespace: str  # the RoleBinding's subjects
    image: str
    timeout: Any  # the script's PROBE_TIMEOUT (a string)
    deadline: Any  # the Job's activeDeadlineSeconds (an integer)
    pull_secrets: str


def hook_objects(
    bundle: str,
    annotation: Mapping[str, str],
    probe: PolicyProbe,
    names: Names,
) -> list[dict[str, Any]]:
    """ServiceAccount, Role, RoleBinding, the two NetworkPolicies and the
    Job, in hook order."""

    def meta(kind: str, name: str) -> dict[str, Any]:
        return {
            "name": name,
            "labels": _labels(bundle, JOB_COMPONENT),
            "annotations": {
                **annotation,
                **HOOK_ANNOTATIONS,
                "helm.sh/hook-weight": WEIGHTS[kind],
            },
        }

    rbac = "rbac.authorization.k8s.io/v1"
    job_meta = meta("Job", names.name)
    # Helm 4 prints the result line whatever it is.
    job_meta["annotations"]["helm.sh/hook-output-log-policy"] = (
        "hook-succeeded,hook-failed"
    )
    return [
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": meta("ServiceAccount", names.name),
            "automountServiceAccountToken": True,
        },
        {
            "apiVersion": rbac,
            "kind": "Role",
            "metadata": meta("Role", names.name),
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["pods"],
                    "verbs": ["create", "delete", "get"],
                },
                {
                    "apiGroups": [""],
                    "resources": ["configmaps"],
                    "verbs": ["create", "update"],
                },
                {
                    "apiGroups": ["networking.k8s.io"],
                    "resources": ["networkpolicies"],
                    "verbs": ["list"],
                },
            ],
        },
        {
            "apiVersion": rbac,
            "kind": "RoleBinding",
            "metadata": meta("RoleBinding", names.name),
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": names.name,
            },
            "subjects": [
                {
                    "kind": "ServiceAccount",
                    "name": names.name,
                    "namespace": names.namespace,
                }
            ],
        },
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": meta("NetworkPolicy", names.name),
            "spec": {
                "podSelector": {"matchLabels": _labels(bundle, JOB_COMPONENT)},
                "policyTypes": ["Egress"],
                "egress": [
                    {
                        "ports": [
                            {"port": 443, "protocol": "TCP"},
                            {"port": 6443, "protocol": "TCP"},
                        ]
                    }
                ],
            },
        },
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": meta("NetworkPolicy", names.client),
            "spec": {
                "podSelector": {"matchLabels": _labels(bundle, CLIENT_COMPONENT)},
                "policyTypes": ["Egress"],
            },
        },
        {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": job_meta,
            "spec": {
                "activeDeadlineSeconds": names.deadline,
                "backoffLimit": 0,
                "template": {
                    "metadata": {"labels": _labels(bundle, JOB_COMPONENT)},
                    "spec": {
                        "automountServiceAccountToken": True,
                        "containers": [
                            {
                                "command": probe.command(),
                                "env": [
                                    {"name": "PROBE_NAME", "value": names.name},
                                    {"name": "PROBE_IMAGE", "value": names.image},
                                    {"name": "PROBE_TIMEOUT", "value": names.timeout},
                                    {
                                        "name": "PROBE_PULL_SECRETS",
                                        "value": names.pull_secrets,
                                    },
                                    {
                                        "name": "PROBE_POD",
                                        "value": as_json(
                                            client_manifest(bundle, annotation)
                                        ),
                                    },
                                    {
                                        "name": "PROBE_RESULT",
                                        "value": as_json(
                                            result_manifest(bundle, annotation)
                                        ),
                                    },
                                ],
                                "image": probe.pinned,
                                "name": "probe",
                                "resources": json.loads(json.dumps(_SMALL)),
                                "securityContext": json.loads(
                                    json.dumps(_CONTAINER_SECURITY)
                                ),
                                "terminationMessagePolicy": "FallbackToLogsOnError",
                                "volumeMounts": [{"mountPath": "/tmp", "name": "tmp"}],
                            }
                        ],
                        "restartPolicy": "Never",
                        "securityContext": _pod_security(NOBODY, NOBODY),
                        "serviceAccountName": names.name,
                        "volumes": [
                            {
                                "name": "tmp",
                                "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"},
                            }
                        ],
                    },
                },
            },
        },
    ]


def literal_names(bundle: str, namespace: str, probe: PolicyProbe) -> Names:
    """The names of a release named like the bundle, for the safety gate."""
    return Names(
        name=f"{bundle}-policy-probe",
        client=f"{bundle}-policy-probe-client",
        namespace=namespace,
        image=probe.pinned,
        timeout=str(probe.timeout_seconds),
        deadline=probe.timeout_seconds + 60,
        pull_secrets="[]",
    )


def gate(
    bundle: str, namespace: str, annotation: Mapping[str, str], probe: PolicyProbe
) -> None:
    """Every hook object and the test pod pass the safety gate.

    :raises BundleError: ``bundle-unsafe-<rule>`` with the violations.
    """
    from piceli.bundle.safety import check, first_code

    names = literal_names(bundle, namespace, probe)
    manifests = hook_objects(bundle, annotation, probe, names)
    manifests.append(client_manifest(bundle, annotation))
    violations = check(manifests)
    if violations:
        raise BundleError(
            first_code(violations),
            f"the policy probe breaks the safety gate: {violations[0].object} "
            f"breaks {violations[0].rule} ({violations[0].detail})",
            violations,
        )
