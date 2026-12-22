"""A storage probe that runs before a client chart installs (0.94.0).

A claim in a storage class the cluster's nodes cannot attach (a disk type a
machine type does not support, a class bound to another zone, an exhausted
quota) leaves the app Pending with no message. Helm's ``lookup`` is empty
under ``helm template`` (Argo CD), so the check runs in the cluster, as Helm
hooks ``pre-install``:

- a ServiceAccount, a Role (create, get and delete claims and pods, list
  events), its RoleBinding, a ClusterRole that only reads storage classes and
  its ClusterRoleBinding (named after the release namespace and name), a
  NetworkPolicy that lets the probe reach the API server, and
- a Job running :data:`SCRIPT` (POSIX ``sh`` and ``curl``, the way
  ``app.cluster_identity`` reads the cluster) in the image given, or since
  0.97.0, without one, :data:`PYTHON_SCRIPT` (the same steps and lines with
  Python's standard library) in :data:`DEFAULT_IMAGE`: it creates a claim of
  ``size`` in ``storageClass`` and a pod that mounts it, waits until the pod
  runs, and deletes both. When the pod does not start in time it prints one
  line with the newest warning event and the other storage classes, and
  fails the install.

0.117.0: ``StorageProbe(choose=True)`` with no class set tries the cluster's
classes, the default one first, and then creates the claims the StatefulSets
will adopt with the class that attached (:data:`CHOOSE_SCRIPT`).

0.119.0: the events are read on every poll and a final one ends the class at
once; the test claim has the size of the app's claims; the Jobs of a release
share their answers per class, size and placement (a ConfigMap, Python script
only); the classes are tried in a stated order; and a pod that is lost before
it gives an answer is run again by its Job.

The pod copies the scheduling and the user of the app's workload that mounts
a claim. 0.116.0: when several workloads mount claims and differ in
scheduling or user, there is one Job per distinct placement, each with its
own pod, and every line it prints names its workloads.

Every object, and the pod the script creates, passes the bundle's safety
gate. Chart only: a kustomize bundle has no hook to run it before the app.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from piceli.bundle.build import PART_OF, BundleError

#: The component label of the probe Job's pod and of the pod it creates.
COMPONENT = "app.kubernetes.io/component"
JOB_COMPONENT = "storage-probe"
VOLUME_COMPONENT = "storage-probe-volume"
#: The user the probe runs as when the app's claim workload names none.
NOBODY = 65534
#: Placeholders the script replaces in :func:`pod_json` and :func:`claim_json`.
NAME_TOKEN = "@NAME@"
IMAGE_TOKEN = "@IMAGE@"
CLASS_TOKEN = "@CLASS@"
PULL_TOKEN = "@PULL@"
#: Hook order: the RBAC and the policy before the Job.
WEIGHTS = {
    "ServiceAccount": "-30",
    "Role": "-25",
    "ClusterRole": "-25",
    "RoleBinding": "-20",
    "ClusterRoleBinding": "-20",
    "NetworkPolicy": "-15",
    "ConfigMap": "-15",
    "Job": "-10",
}
HOOK_ANNOTATIONS = {
    "helm.sh/hook": "pre-install",
    "helm.sh/hook-delete-policy": "before-hook-creation,hook-succeeded",
}
#: 0.97.0: the image a probe without ``image=`` runs: Piceli's own controller
#: image (it has ``sh`` and Python, not ``curl``), pinned here by digest.
#: ``image.registry`` rewrites its host for a mirror like any chart image.
DEFAULT_IMAGE = (
    "ghcr.io/pynenc/piceli-controller@sha256:"
    "fb997ba5d7493d8535883009b9f71d16278f1202ccdca15467f849ba703346f3"
)  # 0.96.0
#: 0.117.0: how many classes ``choose`` tries at most; the Job's deadline
#: covers that many waits.
CANDIDATES = 5
#: 0.117.0: the annotation (under the bundle's domain) on each claim the probe
#: created, saying which class it chose and why the earlier ones failed.
CHOICE_ANNOTATION = "storage-class-choice"
#: 0.119.0: how often a Job runs again after a pod lost without an answer.
RETRIES = 3
#: 0.119.0: the size of the test claim when no claim's size is known.
FALLBACK_SIZE = "1Gi"
#: 0.119.0: which messages of a ``ProvisioningFailed`` or ``FailedAttachVolume``
#: event are final (extended regular expressions, case ignored, for ``grep -E``
#: and Python alike): the first must match, the second must not. Any other
#: event waits for the timeout, since the cluster tries those again.
FINAL_EVENT = (
    "InvalidArgument|InvalidParameter|OutOfRange|PermissionDenied|Unimplemented"
    "|Unsupported|not supported|cannot be used|incompatible|badRequest|Error 400"
    "|quota|LimitExceeded|minimum|too small|storageclass.* not found"
)
RETRIED_EVENT = (
    "timed? ?out|deadline|rate ?limit|too many requests|throttl|per minute"
    "|unavailable|already exists|try again"
)
#: 0.119.0: disk types from cheap to dear, per provisioner: ``(provisioners,
#: the parameters that name the type, the types)``. List prices per GiB; only
#: the order counts.
COST_ORDER = (
    (
        ("pd.csi.storage.gke.io", "kubernetes.io/gce-pd"),
        ("type",),
        ("pd-standard", "hyperdisk-throughput", "hyperdisk-balanced", "pd-balanced",
         "pd-ssd", "pd-extreme", "hyperdisk-extreme"),
    ),
    (
        ("ebs.csi.aws.com", "kubernetes.io/aws-ebs"),
        ("type",),
        ("sc1", "st1", "standard", "gp3", "gp2", "io1", "io2"),
    ),
    (
        ("disk.csi.azure.com", "kubernetes.io/azure-disk"),
        ("skuname", "storageaccounttype"),
        ("standard_lrs", "standardssd_lrs", "standardssd_zrs", "premiumv2_lrs",
         "premium_lrs", "premium_zrs", "ultrassd_lrs"),
    ),
)  # fmt: skip
_DIGEST = re.compile(r"@sha256:[a-f0-9]{64}$")
_SIZE = re.compile(r"^[0-9]+(Ki|Mi|Gi|Ti|Pi|k|M|G|T|P)?$")
#: A Kubernetes object name: safe inside the scripts' quoted strings.
_OBJECT_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
_SMALL = {
    "requests": {"cpu": "10m", "memory": "16Mi"},
    "limits": {"cpu": "100m", "memory": "64Mi"},
}
_CONTAINER_SECURITY = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "readOnlyRootFilesystem": True,
    "runAsNonRoot": True,
    "seccompProfile": {"type": "RuntimeDefault"},
}

#: The Job's script. Environment: ``PROBE_NAME`` (the claim and pod),
#: ``PROBE_IMAGE``, ``PROBE_CLASS`` (empty: the default class),
#: ``PROBE_TIMEOUT`` and ``PROBE_POLL`` (seconds), ``PROBE_CLAIM`` and
#: ``PROBE_POD`` (JSON with the placeholders above), ``PROBE_PULL_SECRETS``
#: (a JSON list), ``PROBE_SIZES`` (0.119.0: a JSON list, the sizes to check;
#: empty: the claim's own); ``SERVICE_ACCOUNT_DIR`` for tests. Exit 1 is an
#: answer (the class does not attach); any other failure is not, and the Job
#: runs again.
SCRIPT = r"""set -u
sa="${SERVICE_ACCOUNT_DIR:-/var/run/secrets/kubernetes.io/serviceaccount}"
host="${KUBERNETES_SERVICE_HOST:?not in a pod}"
case "$host" in *:*) host="[$host]" ;; esac
base="https://$host:${KUBERNETES_SERVICE_PORT:-443}"
token="$(cat "$sa/token")"
ns="$(cat "$sa/namespace")"
name="${PROBE_NAME:?}"
class="${PROBE_CLASS:-}"
timeout="${PROBE_TIMEOUT:-180}"
poll="${PROBE_POLL:-2}"
pods="/api/v1/namespaces/$ns/pods"
claims="/api/v1/namespaces/$ns/persistentvolumeclaims"
nl='
'
default=""

# api METHOD PATH [BODY]: sets $code (HTTP status; 000: unreachable) and $body (one line)
api() {
  if [ $# -ge 3 ]; then
    out="$(curl -sS --max-time 20 --cacert "$sa/ca.crt" -H "Authorization: Bearer $token" \
      -H "Content-Type: application/json" -X "$1" --data "$3" -w '\n%{http_code}' "$base$2")"
  else
    out="$(curl -sS --max-time 20 --cacert "$sa/ca.crt" -H "Authorization: Bearer $token" \
      -X "$1" -w '\n%{http_code}' "$base$2")"
  fi
  code="${out##*"$nl"}"
  body="$(printf '%s' "${out%"$nl"*}" | tr -d '\n')"
}

# value KEY JSON: the last string value of KEY in JSON (one line), unescaped
value() {
  printf '%s\n' "$2" | sed -nE 's/.*"'"$1"'": *"(([^"\\]|\\.)*)".*/\1/p' |
    sed 's/\\n/ /g; s/\\"/"/g; s/\\\\/\\/g'
}

# items JSON: one line per object of a JSON list, each from its "metadata"
items() {
  printf '%s\n' "$1" | sed 's/"metadata": */\
"metadata":/g'
}

# stamp EVENT: its newest time as YYYYMMDDHHMMSS (0: none)
stamp() {
  for key in lastTimestamp lastObservedTime eventTime firstTimestamp; do
    at="$(value "$key" "$1" | sed -n 's/^\([0-9]*\)-\([0-9]*\)-\([0-9]*\)T\([0-9]*\):\([0-9]*\):\([0-9]*\).*/\1\2\3\4\5\6/p')"
    if [ -n "$at" ]; then echo "$at"; return; fi
  done
  echo 0
}

# newest EVENTS: "REASON: MESSAGE" of the newest Warning event
newest() {
  best="" best_at=-1
  while IFS= read -r item; do
    [ "$(value type "$item")" = Warning ] || continue
    at="$(stamp "$item")"
    [ "$at" -ge "$best_at" ] || continue
    best_at="$at"
    best="$(value reason "$item"): $(value message "$item")"
  done <<EOF
$(items "$1")
EOF
  printf '%s' "$best"
}

# classes: $names, every storage class; $default, the one marked default
classes() {
  names=""
  api GET /apis/storage.k8s.io/v1/storageclasses
  case "$code" in 2??) ;; *) return 0 ;; esac
  while IFS= read -r item; do
    n="$(printf '%s\n' "$item" | sed -n 's/^"metadata": *{"name": *"\([^"]*\)".*/\1/p')"
    [ -n "$n" ] || continue
    names="$names $n"
    case "$item" in
      *'is-default-class":"true"'*|*'is-default-class": "true"'*) default="${default:-$n}" ;;
    esac
  done <<EOF
$(items "$body")
EOF
}

what() {
  if [ -n "$class" ]; then printf 'storage class "%s"' "$class"
  elif [ -n "$default" ]; then printf 'the default storage class "%s"' "$default"
  else printf 'the default storage class'
  fi
}

# final EVENTS: "REASON: MESSAGE" of an event that will not get better
final() {
  while IFS= read -r item; do
    case "$(value reason "$item")" in ProvisioningFailed|FailedAttachVolume) ;; *) continue ;; esac
    text="$(value message "$item")"
    printf '%s' "$text" | grep -Eiq '@FINAL@' || continue
    if printf '%s' "$text" | grep -Eiq '@RETRIED@'; then continue; fi
    printf '%s: %s' "$(value reason "$item")" "$text"
    return
  done <<EOF
$(items "$1")
EOF
}

# ours EVENTS: the events of this run's claim and pod (their names are reused)
ours() {
  while IFS= read -r item; do
    of="$(printf '%s\n' "$item" | sed -n 's/.*"involvedObject": *{[^}]*"uid": *"\([^"]*\)".*/\1/p')"
    if [ -n "$of" ] && [ -n "$uids" ]; then
      case "$uids" in *" $of "*) ;; *) continue ;; esac
    fi
    printf '%s\n' "$item"
  done <<EOF
$(items "$1")
EOF
}

elapsed() { echo $(( $(date +%s) - start )); }

cleanup() {
  api DELETE "$pods/$name?gracePeriodSeconds=0"
  api DELETE "$claims/$name"
}

# create PATH JSON WHAT: create an object, waiting out one an earlier run left
create() {
  while :; do
    api POST "$1" "$2"
    case "$code" in
      2??) return 0 ;;
      409) ;;
      000|"") printf '%s\n' "storage probe: cannot reach the API server at $base"; exit 2 ;;
      *) printf '%s\n' "storage probe: the cluster refused the $3 (HTTP $code: $(value message "$body"))"; exit 1 ;;
    esac
    if [ "$(elapsed)" -ge "$timeout" ]; then
      printf '%s\n' "storage probe: the $3 $name of an earlier run is still being deleted"
      exit 1
    fi
    sleep "$poll"
  done
}

lost() {
  printf '%s\n' "storage probe: the check did not finish: its pod was lost ($1); run the command again"
  exit 2
}

# check [SIZE]: one claim and one pod; returns 0 when it attached, else sets $cause
check() {
  start="$(date +%s)"
  cleanup 2>/dev/null
  if [ -n "$class" ]; then
    claim="$(printf '%s' "$PROBE_CLAIM" | sed "s|@NAME@|$name|g; s|@CLASS@|$class|g")"
  else
    claim="$(printf '%s' "$PROBE_CLAIM" | sed "s|@NAME@|$name|g; s|,\"storageClassName\":\"@CLASS@\"||")"
  fi
  if [ -n "$1" ]; then
    claim="$(printf '%s' "$claim" | sed "s|\"storage\":\"[^\"]*\"|\"storage\":\"$1\"|")"
  fi
  pod="$(printf '%s' "$PROBE_POD" | sed "s|@NAME@|$name|g; s|@IMAGE@|$PROBE_IMAGE|g; s|\"@PULL@\"|${PROBE_PULL_SECRETS:-[]}|")"
  create "$claims" "$claim" claim
  [ -n "$class" ] || default="$(value storageClassName "$body")"
  uids="$(value uid "$body")"
  create "$pods" "$pod" pod
  uid="$(value uid "$body")"
  if [ -n "$uids" ] && [ -n "$uid" ]; then uids=" $uids $uid "; else uids=""; fi
  at=""
  [ -z "$1" ] || [ "$many" = 0 ] || at=" ($1)"
  phase=Pending
  while :; do
    api GET "$pods/$name"
    [ "$code" != 404 ] || lost deleted
    phase="$(value phase "$body")"
    waiting="$(printf '%s\n' "$body" | sed -n 's/.*"waiting": *{"reason": *"\([A-Za-z]*\)".*/\1/p')"
    case "$phase" in
      Running|Succeeded)
        printf '%s\n' "storage probe: $(what) attached on these nodes in $(elapsed)s$at"
        return 0 ;;
      Failed)
        gone="$(printf '%s\n' "$body" | sed -nE 's/.*"reason": *"(Evicted|NodeLost|NodeShutdown|Shutdown|Terminated|Preempting)".*/\1/p')"
        [ -z "$gone" ] || lost "$gone" ;;
    esac
    case "$waiting" in
      ""|ContainerCreating|PodInitializing) ;;
      *) printf '%s\n' "storage probe: $(what) attached on these nodes in $(elapsed)s$at (the probe container did not start: $waiting)"
         return 0 ;;
    esac
    api GET "/api/v1/namespaces/$ns/events?fieldSelector=involvedObject.name%3D$name"
    events="$(ours "$body")"
    cause="$(final "$events")"
    [ -z "$cause" ] || break
    if [ "$phase" = Failed ] || [ "$(elapsed)" -ge "$timeout" ]; then
      [ "$phase" != Unknown ] || lost "its node does not answer"
      cause="$(newest "$events")"
      [ -n "$cause" ] || cause="no warning event: the probe pod stayed ${phase:-Pending} for ${timeout}s"
      break
    fi
    sleep "$poll"
  done
  [ -z "$at" ] || cause="$1: $cause"
  return 1
}

printf '%s\n' "storage probe: started; when this is the last line, the check did not finish: its pod was lost; run the command again" >&2
trap 'cleanup 2>/dev/null' EXIT
trap 'exit 143' HUP INT TERM

sizes="$(printf '%s' "${PROBE_SIZES:-}" | tr -d '[]" ' | tr ',' ' ')"
many=0
case "$sizes" in *" "*) many=1 ;; esac
passed=1
for size in ${sizes:-""}; do
  check "$size" || { passed=0; break; }
done
[ "$passed" = 0 ] || exit 0

classes
chosen="${class:-$default}"
others=""
for n in $names; do
  [ "$n" = "$chosen" ] || others="${others:+$others, }$n"
done
if [ -n "$others" ]; then
  hint="set storageClass to one of: $others"
else
  hint="ask the cluster's administrator for a class these nodes can attach"
fi
printf '%s\n' "$(what) cannot attach on these nodes ($cause): $hint"
exit 1
""".replace("@FINAL@", FINAL_EVENT).replace("@RETRIED@", RETRIED_EVENT)


#: 0.97.0: :data:`SCRIPT` with Python's standard library, for an image with
#: Python and no ``curl`` (:data:`DEFAULT_IMAGE`). Same environment, same
#: API calls, same output lines; ``PROBE_API`` (a base URL) is for tests.
#: 0.119.0: ``PROBE_ANSWERS`` (a ConfigMap; empty: none) is where the Jobs of a
#: release share what they measured.
PYTHON_SCRIPT = r"""
import hashlib, json, os, re, signal, ssl, sys, time, urllib.error, urllib.request

sa = os.environ.get("SERVICE_ACCOUNT_DIR") or "/var/run/secrets/kubernetes.io/serviceaccount"
host = os.environ.get("KUBERNETES_SERVICE_HOST") or sys.exit("not in a pod")
if ":" in host:
    host = "[" + host + "]"
base = os.environ.get("PROBE_API") or (
    "https://" + host + ":" + (os.environ.get("KUBERNETES_SERVICE_PORT") or "443"))
token = open(sa + "/token").read().strip()
ns = open(sa + "/namespace").read().strip()
name = os.environ["PROBE_NAME"]
klass = os.environ.get("PROBE_CLASS") or ""
timeout = int(os.environ.get("PROBE_TIMEOUT") or "180")
poll = float(os.environ.get("PROBE_POLL") or "2")
pods = "/api/v1/namespaces/" + ns + "/pods"
claims = "/api/v1/namespaces/" + ns + "/persistentvolumeclaims"
context = None if base.startswith("http://") else ssl.create_default_context(cafile=sa + "/ca.crt")
default = ""
uids = set()
found_classes = []
start = int(time.time())
FINAL, RETRIED = re.compile("@FINAL@", re.I), re.compile("@RETRIED@", re.I)
LOST = ("Evicted", "NodeLost", "NodeShutdown", "Shutdown", "Terminated", "Preempting")


def say(line):
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def api(method, path, body=None):
    # (HTTP status, JSON document or {}); status 0: unreachable
    headers = {"Authorization": "Bearer " + token}
    data = None
    if body is not None:
        headers["Content-Type"] = (
            "application/merge-patch+json" if method == "PATCH" else "application/json")
        data = body.encode()
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20, context=context) as answer:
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


def one_line(text):
    return " ".join(str(text or "").splitlines())


def stamp(event):
    series = event.get("series") or {}
    for value in (event.get("lastTimestamp"), series.get("lastObservedTime"),
                  event.get("eventTime"), event.get("firstTimestamp")):
        found = re.match(r"([0-9]+)-([0-9]+)-([0-9]+)T([0-9]+):([0-9]+):([0-9]+)", str(value or ""))
        if found:
            return int("".join(found.groups()))
    return 0


def newest(events):
    best, best_at = "", -1
    for item in events.get("items") or ():
        if item.get("type") != "Warning":
            continue
        at = stamp(item)
        if at >= best_at:
            best_at = at
            best = one_line(item.get("reason")) + ": " + one_line(item.get("message"))
    return best


def ours(events):
    # The events of this run's claim and pod: their names are reused.
    kept = []
    for item in events.get("items") or ():
        uid = (item.get("involvedObject") or {}).get("uid")
        if not uids or not uid or uid in uids:
            kept.append(item)
    return {"items": kept}


def final(events):
    # An event that will not get better, as "REASON: MESSAGE".
    for item in events.get("items") or ():
        text = one_line(item.get("message"))
        if (item.get("reason") in ("ProvisioningFailed", "FailedAttachVolume")
                and FINAL.search(text) and not RETRIED.search(text)):
            return one_line(item.get("reason")) + ": " + text
    return ""


def classes():
    global default, found_classes
    names = []
    code, found = api("GET", "/apis/storage.k8s.io/v1/storageclasses")
    if not 200 <= code < 300:
        return names
    found_classes = found.get("items") or []
    for item in found_classes:
        meta = item.get("metadata") or {}
        if not meta.get("name"):
            continue
        names.append(meta["name"])
        marked = (meta.get("annotations") or {}).get("storageclass.kubernetes.io/is-default-class")
        if marked == "true":
            default = default or meta["name"]
    return names


def what():
    if klass:
        return 'storage class "%s"' % klass
    if default:
        return 'the default storage class "%s"' % default
    return "the default storage class"


def elapsed():
    return int(time.time()) - start


def cleanup():
    api("DELETE", pods + "/" + name + "?gracePeriodSeconds=0")
    api("DELETE", claims + "/" + name)


def create(path, body, kind):
    while True:
        code, found = api("POST", path, body)
        if 200 <= code < 300:
            return found
        if code == 0:
            say("storage probe: cannot reach the API server at " + base)
            sys.exit(2)
        if code != 409:
            say("storage probe: the cluster refused the %s (HTTP %d: %s)"
                % (kind, code, one_line(found.get("message"))))
            sys.exit(1)
        if elapsed() >= timeout:
            say("storage probe: the %s %s of an earlier run is still being deleted" % (kind, name))
            sys.exit(1)
        time.sleep(poll)


def stop(*_):
    sys.exit(143)


def lost(why):
    say("storage probe: the check did not finish: its pod was lost (%s); run the command again" % why)
    sys.exit(2)


def measure(size):
    # One claim of size and one pod: (attached, "in 5s" or the cause).
    global default, start
    start = int(time.time())
    cleanup()
    claim = os.environ["PROBE_CLAIM"].replace("@NAME@", name)
    if klass:
        claim = claim.replace("@CLASS@", klass)
    else:
        claim = claim.replace(',"storageClassName":"@CLASS@"', "")
    if size:
        claim = json.loads(claim)
        claim["spec"]["resources"]["requests"]["storage"] = size
        claim = json.dumps(claim)
    pod = (os.environ["PROBE_POD"].replace("@NAME@", name)
           .replace("@IMAGE@", os.environ.get("PROBE_IMAGE") or "")
           .replace('"@PULL@"', os.environ.get("PROBE_PULL_SECRETS") or "[]"))
    made = create(claims, claim, "claim")
    if not klass:
        default = str((made.get("spec") or {}).get("storageClassName") or "")
    both = {(made.get("metadata") or {}).get("uid"),
            (create(pods, pod, "pod").get("metadata") or {}).get("uid")}
    uids.clear()
    if None not in both:
        uids.update(both)
    phase = "Pending"
    while True:
        code, found = api("GET", pods + "/" + name)
        if code == 404:
            lost("deleted")
        status = found.get("status") or {}
        phase = str(status.get("phase") or "")
        waiting = ""
        for item in (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or []):
            reason = ((item.get("state") or {}).get("waiting") or {}).get("reason")
            if reason:
                waiting = str(reason)
                break
        if phase in ("Running", "Succeeded"):
            return True, "in %ds" % elapsed()
        if phase == "Failed" and status.get("reason") in LOST:
            lost(status["reason"])
        if phase != "Failed" and waiting not in ("", "ContainerCreating", "PodInitializing"):
            return True, "in %ds (the probe container did not start: %s)" % (elapsed(), waiting)
        _code, events = api("GET", "/api/v1/namespaces/" + ns + "/events?fieldSelector=involvedObject.name%3D" + name)
        events = ours(events)
        cause = final(events)
        if cause:
            return False, cause
        if phase == "Failed" or elapsed() >= timeout:
            if phase == "Unknown":
                lost("its node does not answer")
            return False, newest(events) or (
                "no warning event: the probe pod stayed %s for %ds" % (phase or "Pending", timeout))
        time.sleep(poll)


def answer(size):
    # measure(size), or what another Job of this release measured for the same
    # class, size and placement.
    shared = os.environ.get("PROBE_ANSWERS") or ""
    if not shared:
        return measure(size)
    spec = json.loads(os.environ["PROBE_POD"]).get("spec") or {}
    where = {key: spec[key] for key in ("nodeSelector", "tolerations", "affinity") if spec.get(key)}
    key = hashlib.sha256(json.dumps([klass, size, where], sort_keys=True).encode()).hexdigest()
    path = "/api/v1/namespaces/" + ns + "/configmaps/" + shared
    _code, found = api("GET", path)
    try:
        ok, text, named_ = json.loads((found.get("data") or {})[key])
    except (KeyError, TypeError, ValueError):
        ok, text = measure(size)
        api("PATCH", path, json.dumps({"data": {key: json.dumps([ok, text, default])}}))
        return ok, text
    if not klass:
        globals()["default"] = named_
    return ok, text + (", as already checked" if ok else "")


def main():
    sizes = json.loads(os.environ.get("PROBE_SIZES") or "[]") or [""]
    for size in sizes:
        ok, text = answer(size)
        if ok:
            took, _, rest = text.partition(" (")
            say("storage probe: %s attached on these nodes %s%s%s" % (
                what(), took, " (%s)" % size if len(sizes) > 1 else "", " (" + rest if rest else ""))
            continue
        cause = "%s: %s" % (size, text) if len(sizes) > 1 else text
        names = classes()  # sets the default one, when the claim named none
        others = [item for item in names if item != (klass or default)]
        if others:
            hint = "set storageClass to one of: " + ", ".join(others)
        else:
            hint = "ask the cluster's administrator for a class these nodes can attach"
        say("%s cannot attach on these nodes (%s): %s" % (what(), cause, hint))
        return 1
    return 0


sys.stderr.write("storage probe: started; when this is the last line, the check did not finish: "
                 "its pod was lost; run the command again\n")
sys.stderr.flush()
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGHUP, stop)
try:
    cleanup()
    code = main()
finally:
    cleanup()
sys.exit(code)
""".replace("@FINAL@", FINAL_EVENT).replace("@RETRIED@", RETRIED_EVENT)


#: 0.117.0: :data:`PYTHON_SCRIPT` for ``choose=True``: with ``PROBE_CLASS``
#: empty it runs the check once per candidate class, then creates the claims of
#: ``PROBE_ADOPT`` (their StatefulSets adopt them by name) with the one that
#: passed. ``PROBE_SKIP`` names StatefulSets the release does not install,
#: ``PROBE_SIZE`` (empty: as declared) is the claims' size and ``PROBE_NOTE``
#: the annotation that holds the answer. 0.119.0: ``PROBE_CLASSES`` (a JSON
#: list) are the classes to try, in order; empty: the default one, then by
#: cost where :data:`COST_ORDER` knows it, then by name.
_CHOOSER = r"""
def adopted():
    skip = json.loads(os.environ.get("PROBE_SKIP") or "[]")
    size = os.environ.get("PROBE_SIZE") or ""
    wanted = []
    for item in json.loads(os.environ.get("PROBE_ADOPT") or "[]"):
        if item["set"] in skip:
            continue
        claim = item["claim"]
        if size:
            claim["spec"]["resources"]["requests"]["storage"] = size
        wanted.append(claim)
    return wanted


def keep(wanted, chosen, note):
    for claim in wanted:
        name_ = claim["metadata"]["name"]
        claim["spec"]["storageClassName"] = chosen
        marks = claim["metadata"].setdefault("annotations", {})
        marks[os.environ.get("PROBE_NOTE") or "storage-class-choice"] = note
        code, found = api("POST", claims, json.dumps(claim))
        if not (200 <= code < 300 or code == 409):
            say("storage probe: could not create the claim %s (HTTP %d: %s)"
                % (name_, code, one_line(found.get("message"))))
            return 1
    say("storage probe: %d claim(s) created: %s" % (len(wanted), note))
    return 0


def check(candidate):
    # One run of the check above; (passed, its last line).
    global klass, start, say
    klass, start, told, lines = candidate, int(time.time()), say, []
    say = lines.append
    try:
        cleanup()
        code = main()
    except SystemExit as error:
        if error.code != 1:  # no answer: the Job runs again
            for line in lines:
                told(line)
            raise
        code = 1
    finally:
        say = told
        cleanup()
    return code == 0, lines[-1] if lines else "the check gave no answer"


def cost(item):
    # Where the class stands from cheap to dear; None: not known.
    given = {str(key).lower(): str(value).lower()
             for key, value in (item.get("parameters") or {}).items()}
    for provisioners, keys, kinds in COST_ORDER:
        if item.get("provisioner") in provisioners:
            for key in keys:
                if given.get(key) in kinds:
                    return kinds.index(given[key])
    return None


def ordered(names):
    # (the classes to try, the order in words)
    wanted = json.loads(os.environ.get("PROBE_CLASSES") or "[]")
    if wanted:
        return wanted, "storageProbe.classes"
    costs = {item["metadata"]["name"]: cost(item) for item in found_classes
             if (item.get("metadata") or {}).get("name")}
    rest = sorted((item for item in names if item != default),
                  key=lambda item: (costs[item] is None, costs[item] or 0, item))
    return ([default] if default else []) + rest, "the default class, then by cost, then by name"


def choose():
    if klass:
        cleanup()
        return main()
    wanted, missing, kept = adopted(), [], ""
    for claim in wanted:
        code, found = api("GET", claims + "/" + claim["metadata"]["name"])
        if code == 404:
            missing.append(claim)
        elif 200 <= code < 300:
            kept = kept or str((found.get("spec") or {}).get("storageClassName") or "")
    if wanted and not missing:
        say("storage probe: the claims exist already and are kept as they are")
        return 0
    names = classes()
    candidates, order = ordered(names)
    if kept:
        candidates, order = [kept], "the class of the claims that exist"
    if not candidates:
        cleanup()
        return main()
    say("storage probe: trying %s (order: %s)" % (", ".join(candidates[:CANDIDATES]), order))
    failed = []
    for candidate in candidates[:CANDIDATES]:
        passed, line = check(candidate)
        say(line.split(": set storageClass to")[0])
        if passed:
            note = "chose " + candidate
            if failed:
                note += "; " + "; ".join(failed)
            return keep(missing, candidate, note)
        cause = line.split(": set storageClass to")[0].split("these nodes ", 1)[-1]
        failed.append("%s: %s" % (candidate, cause.strip("()")))
    say("storage probe: no storage class attaches on these nodes: " + "; ".join(failed))
    return 1


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGHUP, stop)
try:
    code = choose()
finally:
    cleanup()
sys.exit(code)
"""
CHOOSE_SCRIPT = (
    PYTHON_SCRIPT.partition("signal.signal(signal.SIGTERM, stop)")[0]
    + f"CANDIDATES = {CANDIDATES}\nCOST_ORDER = {COST_ORDER!r}\n"
    + _CHOOSER
)


@dataclass(frozen=True)
class StorageProbe:
    """Check before install that the chart's storage class attaches (0.94.0).

    ``HelmChart(pipeline, storage_probe=StorageProbe(image=...))`` adds Helm
    ``pre-install`` hooks: a Job that creates a claim of ``size`` in the
    chart's ``storageClass`` and a pod mounting it, waits up to
    ``timeout_seconds`` for the pod to run, deletes both, and otherwise
    fails the install with one line naming the newest warning event and the
    storage classes to try. The chart values ``storageProbe.enabled`` and
    ``storageProbe.timeoutSeconds`` turn it off and change the wait. Only for
    an app with at least one claim.

    The pod runs where the workload that mounts a claim runs, as its user.
    0.116.0: every workload that mounts a claim is checked: one Job and pod
    per distinct scheduling and user among them, each line naming its
    workloads (one such workload renders as before).

    :param image: An image with ``sh`` and ``curl``, pinned by digest like
        every image of a chart (usually the app's own). 0.97.0: empty (the
        default): :data:`DEFAULT_IMAGE`, Piceli's controller image, runs
        :data:`PYTHON_SCRIPT`.
    :param timeout_seconds: The default wait for the pod, 10 to 3600.
    :param size: The probe claim's size (a whole quantity, ``1Gi``). 0.119.0:
        empty (the default): the sizes of the app's own claims, each distinct
        one checked (the chart value ``storage.size`` when set).
    :param choose: 0.117.0: when no storage class is set, try the cluster's
        classes (0.119.0: the chart value ``storageProbe.classes``, else the
        default one, then by cost, then by name; at most :data:`CANDIDATES`), each for
        up to ``timeout_seconds``, and create the claims of the app's
        StatefulSets with the first that attaches, before they are installed.
        A claim that exists is kept. Only claim templates are covered, and
        only with the default image (``image`` empty).

    Example::

        chart = HelmChart(pipeline, storage_probe=StorageProbe())
    """

    image: str = ""
    timeout_seconds: int = 180
    size: str = ""
    choose: bool = False

    @property
    def pinned(self) -> str:
        """The image the probe runs: ``image``, else :data:`DEFAULT_IMAGE`."""
        return self.image or DEFAULT_IMAGE

    @property
    def claim_text(self) -> str:
        """The test claim in words, for the chart's texts."""
        return f"a {self.size} claim" if self.size else "a claim of the app's own size"

    def command(self, workloads: Sequence[str] = ()) -> list[str]:
        """The Job's command: the ``sh`` script in a given image, the Python
        one in :data:`DEFAULT_IMAGE` (0.97.0). 0.116.0: with ``workloads``,
        its lines name them (:func:`named`)."""
        if self.image:
            return ["/bin/sh", "-c", named(SCRIPT, workloads)]
        script = CHOOSE_SCRIPT if self.choose else PYTHON_SCRIPT
        return ["python3", "-I", "-B", "-c", named(script, workloads)]

    def checked(self) -> StorageProbe:
        """``self``, or :class:`~piceli.bundle.build.BundleError` ``bundle-invalid``."""
        if not isinstance(self.image, str) or not _DIGEST.search(self.pinned):
            raise BundleError(
                "bundle-invalid",
                "storage_probe image must be pinned by digest in a registry "
                "(repository@sha256:...), like every image of a chart",
            )
        if self.choose and self.image:
            raise BundleError(
                "bundle-invalid",
                "storage_probe choose=True runs Piceli's own image: leave image empty",
            )
        timeout = self.timeout_seconds
        if (
            not isinstance(timeout, int)
            or isinstance(timeout, bool)
            or not (10 <= timeout <= 3600)
        ):
            raise BundleError(
                "bundle-invalid", "storage_probe timeout_seconds: 10 to 3600"
            )
        if not isinstance(self.size, str) or (
            self.size and not _SIZE.fullmatch(self.size)
        ):
            raise BundleError(
                "bundle-invalid",
                f"storage_probe size {self.size!r}: a quantity like 1Gi",
            )
        return self


# ------------------------------------------------------------ the app's claims


def _pod(manifest: Mapping[str, Any]) -> Mapping[str, Any] | None:
    from piceli.pipeline.compose import pod_specs

    found = pod_specs(manifest)
    return found[0] if found else None


def claim_owners(objects: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """0.116.0: every workload that mounts a claim (whole manifests), in order."""
    owners = []
    for manifest in objects:
        pod = _pod(manifest)
        if pod is None:
            continue
        templates = (manifest.get("spec") or {}).get("volumeClaimTemplates")
        claims = any(
            isinstance(volume, Mapping) and "persistentVolumeClaim" in volume
            for volume in pod.get("volumes") or ()
        )
        if templates or claims:
            owners.append(manifest)
    return owners


def claim_owner(objects: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """0.98.0: the first workload that mounts a claim (its whole manifest)."""
    owners = claim_owners(objects)
    return owners[0] if owners else None


def claim_workload(objects: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The pod spec of the first workload that mounts a claim, if any."""
    owner = claim_owner(objects)
    return None if owner is None else _pod(owner)


@dataclass(frozen=True)
class Placement:
    """0.116.0: one volume pod of the probe: the claim workloads that share
    its scheduling and user (the first one's pod spec stands for them)."""

    workloads: tuple[str, ...]
    pod: Mapping[str, Any] | None
    #: The chart's scheduling values reach these workloads (and the pod).
    placed: bool = False


def placements(
    objects: Sequence[Mapping[str, Any]],
    placed: Callable[[Mapping[str, Any]], bool] | None = None,
) -> list[Placement]:
    """0.116.0: one :class:`Placement` per distinct scheduling, user and
    ``placed`` among the claim workloads, in order; one with no pod when no
    workload mounts a claim."""
    groups: dict[tuple[str, tuple[int, int], bool], list[Mapping[str, Any]]] = {}
    for owner in claim_owners(objects):
        pod = _pod(owner)
        key = (
            as_json(scheduling(pod)),
            _user(pod),
            bool(placed and placed(owner)),
        )
        groups.setdefault(key, []).append(owner)
    if not groups:
        return [Placement((), None)]
    return [
        Placement(
            tuple(str((o.get("metadata") or {}).get("name") or "") for o in owners),
            _pod(owners[0]),
            key[2],
        )
        for key, owners in groups.items()
    ]


def claim_sizes(
    objects: Sequence[Mapping[str, Any]], workloads: Sequence[str] = ()
) -> list[str]:
    """0.119.0: the distinct sizes of the claims ``workloads`` (empty: every
    one) mount, templates and claim objects, in order; :data:`FALLBACK_SIZE`
    when none is known."""

    def size(spec: Any) -> Any:
        return (((spec or {}).get("resources") or {}).get("requests") or {}).get(
            "storage"
        )

    declared = {
        (item.get("metadata") or {}).get("name"): size(item.get("spec"))
        for item in objects
        if item.get("kind") == "PersistentVolumeClaim"
    }
    found: list[Any] = []
    for owner in claim_owners(objects):
        if workloads and (owner.get("metadata") or {}).get("name") not in workloads:
            continue
        for template in (owner.get("spec") or {}).get("volumeClaimTemplates") or ():
            found.append(size(template.get("spec")))
        for volume in (_pod(owner) or {}).get("volumes") or ():
            claim = volume.get("persistentVolumeClaim") or {}
            found.append(declared.get(claim.get("claimName")))
    if not claim_owners(objects):
        found = list(declared.values())
    known = [item for item in found if isinstance(item, str) and _SIZE.fullmatch(item)]
    return list(dict.fromkeys(known)) or [FALLBACK_SIZE]


def named(script: str, workloads: Sequence[str]) -> str:
    """0.116.0: ``script`` whose lines name ``workloads`` (``storage probe of
    web:``, ``on the nodes of web``); with none, ``script`` as it is."""
    shown = [name for name in workloads if _OBJECT_NAME.fullmatch(name)]
    if not shown:
        return script
    label = " and ".join(shown)
    return script.replace("storage probe:", f"storage probe of {label}:").replace(
        "these nodes", f"the nodes of {label}"
    )


def first_claim(objects: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The spec of the first claim (an object or a StatefulSet template)."""
    for manifest in objects:
        if manifest.get("kind") == "PersistentVolumeClaim":
            return manifest.get("spec") or {}
        for template in (manifest.get("spec") or {}).get("volumeClaimTemplates") or ():
            if isinstance(template, Mapping):
                return template.get("spec") or {}
    return None


def _user(pod: Mapping[str, Any] | None) -> tuple[int, int]:
    """``(user, group)`` of the claim workload, else ``nobody``."""
    if pod is None:
        return NOBODY, NOBODY
    contexts = [pod.get("securityContext")] + [
        container.get("securityContext")
        for container in pod.get("containers") or ()
        if isinstance(container, Mapping)
    ]
    for context in contexts:
        if isinstance(context, Mapping):
            user = context.get("runAsUser")
            if isinstance(user, int) and not isinstance(user, bool) and user > 0:
                group = context.get("runAsGroup")
                if isinstance(group, int) and not isinstance(group, bool) and group > 0:
                    return user, group
                return user, user
    return NOBODY, NOBODY


def scheduling(pod: Mapping[str, Any] | None) -> dict[str, Any]:
    """Where the claim workload runs: its node selector, tolerations and node
    affinity (never pod affinity: the app's pods do not exist yet)."""
    if pod is None:
        return {}
    result: dict[str, Any] = {}
    for key in ("nodeSelector", "tolerations"):
        if pod.get(key):
            result[key] = json.loads(json.dumps(pod[key]))
    node = (pod.get("affinity") or {}).get("nodeAffinity")
    if node:
        result["affinity"] = {"nodeAffinity": json.loads(json.dumps(node))}
    return result


# ------------------------------------------------------------------- objects


def _pod_security(user: int, group: int) -> dict[str, Any]:
    return {
        "runAsNonRoot": True,
        "runAsUser": user,
        "runAsGroup": group,
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _labels(bundle: str, component: str) -> dict[str, str]:
    return {PART_OF: bundle, COMPONENT: component}


def pod_manifest(
    bundle: str, annotation: Mapping[str, str], pod: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The pod the script creates, with the placeholders it replaces."""
    user, group = _user(pod)
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": NAME_TOKEN,
            "labels": _labels(bundle, VOLUME_COMPONENT),
            "annotations": dict(annotation),
        },
        "spec": {
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "command": ["/bin/sh", "-c", "test -d /probe"],
                    "image": IMAGE_TOKEN,
                    "name": "probe",
                    "resources": json.loads(json.dumps(_SMALL)),
                    "securityContext": json.loads(json.dumps(_CONTAINER_SECURITY)),
                    "volumeMounts": [{"mountPath": "/probe", "name": "probe"}],
                }
            ],
            "imagePullSecrets": PULL_TOKEN,
            "restartPolicy": "Never",
            "securityContext": _pod_security(user, group),
            "volumes": [
                {"name": "probe", "persistentVolumeClaim": {"claimName": NAME_TOKEN}}
            ],
            **scheduling(pod),
        },
    }


def claim_manifest(
    bundle: str, annotation: Mapping[str, str], size: str
) -> dict[str, Any]:
    """The claim the script creates (``storageClassName`` last in its JSON)."""
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": NAME_TOKEN,
            "labels": _labels(bundle, VOLUME_COMPONENT),
            "annotations": dict(annotation),
        },
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": size}},
            "storageClassName": CLASS_TOKEN,
        },
    }


def adopted_claims(
    annotation: Mapping[str, str],
    objects: Sequence[Mapping[str, Any]],
    workloads: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """0.117.0: the claims the StatefulSets named in ``workloads`` (empty:
    every one) would make for their claim templates, by the names they adopt:
    ``{"set": name, "claim": manifest without a storage class}``."""
    found = []
    for manifest in objects:
        if manifest.get("kind") != "StatefulSet":
            continue
        name = str((manifest.get("metadata") or {}).get("name"))
        if workloads and name not in workloads:
            continue
        spec = manifest.get("spec") or {}
        selector = (spec.get("selector") or {}).get("matchLabels") or {}
        replicas = spec.get("replicas", 1)
        for template in spec.get("volumeClaimTemplates") or ():
            meta = template.get("metadata") or {}
            body = json.loads(json.dumps(template.get("spec") or {}))
            if body.pop("storageClassName", None):
                continue  # its own class: nothing to choose
            for ordinal in range(replicas):
                claim = {
                    "apiVersion": "v1",
                    "kind": "PersistentVolumeClaim",
                    "metadata": {
                        "name": f"{meta.get('name')}-{name}-{ordinal}",
                        "labels": {**(meta.get("labels") or {}), **selector},
                        "annotations": {
                            **(meta.get("annotations") or {}),
                            **annotation,
                        },
                    },
                    "spec": body,
                }
                found.append({"set": name, "claim": claim})
    return found


def as_json(manifest: Mapping[str, Any]) -> str:
    """Compact JSON, keys sorted (the claim's ``storageClassName`` comes last)."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Names:
    """The values the hook objects hold: literals for the safety gate, Helm
    template sites for the chart."""

    name: str  # the claim, the pod, and the namespaced objects
    cluster: str  # the ClusterRole and its binding
    namespace: str  # the RoleBinding's subjects
    image: str
    timeout: Any  # the script's PROBE_TIMEOUT (a string)
    deadline: Any  # the Job's activeDeadlineSeconds (an integer)
    storage_class: str
    pull_secrets: str
    #: 0.97.0: the ``PROBE_POD`` value when the chart templates it (its
    #: scheduling values); ``None``: the pod's JSON as it is. 0.116.0: one
    #: per placement, by index (missing: ``None``).
    pods: tuple[Any, ...] = ()
    #: 0.116.0: the name of the Job (its claim and pod) of each placement
    #: after the first; the first one's is ``name``.
    jobs: tuple[Any, ...] = ()
    #: 0.117.0, ``choose``: the claims' size (``storage.size``), the
    #: StatefulSets this release leaves out, and the answer's annotation.
    size: Any = ""
    skip: Any = "[]"
    note: str = CHOICE_ANNOTATION
    #: 0.119.0: the templated ``PROBE_SIZES`` of each placement (missing: the
    #: declared sizes), and ``choose``'s ``PROBE_CLASSES``.
    sizes: tuple[Any, ...] = ()
    #: The deadline of each Job (missing: ``deadline``).
    deadlines: tuple[Any, ...] = ()
    classes: Any = "[]"

    def job(self, index: int) -> Any:
        """The Job name of placement ``index``."""
        return self.name if index == 0 else self.jobs[index - 1]

    def pod(self, index: int) -> Any:
        """The templated ``PROBE_POD`` of placement ``index``, or ``None``."""
        return self.pods[index] if index < len(self.pods) else None


def hook_objects(
    bundle: str,
    annotation: Mapping[str, str],
    probe: StorageProbe,
    objects: Sequence[Mapping[str, Any]],
    names: Names,
    where: Sequence[Placement] | None = None,
) -> list[dict[str, Any]]:
    """ServiceAccount, Role, ClusterRole, their bindings, the NetworkPolicy
    and the Jobs, in hook order. 0.116.0: one Job per placement (``where``,
    by default :func:`placements` of ``objects``)."""
    where = list(where) if where is not None else placements(objects)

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
    account = {
        "kind": "ServiceAccount",
        "name": names.name,
        "namespace": names.namespace,
    }
    sizes = [
        [probe.size] if probe.size else claim_sizes(objects, placement.workloads)
        for placement in where
    ]
    workloads = len(where) > 1
    chosen: list[list[dict[str, Any]]] = [
        [
            {"name": "PROBE_ADOPT", "value": json.dumps(
                adopted_claims(annotation, objects, placement.workloads),
                sort_keys=True, separators=(",", ":"))},
            {"name": "PROBE_SIZE", "value": names.size},
            {"name": "PROBE_SKIP", "value": names.skip},
            {"name": "PROBE_NOTE", "value": names.note},
            {"name": "PROBE_CLASSES", "value": names.classes},
        ]
        if probe.choose
        else []
        for placement in where
    ]  # fmt: skip
    # 0.119.0: several Jobs share what they measure through a ConfigMap that
    # Helm makes anew for each install (the Python script only).
    shares = workloads and not probe.image
    for index, extra in enumerate(chosen):
        value = names.sizes[index] if index < len(names.sizes) else None
        if value is None:
            value = json.dumps(sizes[index], separators=(",", ":"))
        extra.append({"name": "PROBE_SIZES", "value": value})
        if shares:
            extra.append({"name": "PROBE_ANSWERS", "value": names.name})
    answers = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": meta("ConfigMap", names.name),
        "data": {},
    }
    jobs = [
        _job(
            meta,
            probe,
            names,
            index,
            placement,
            as_json(claim_manifest(bundle, annotation, sizes[index][0])),
            pod_manifest(bundle, annotation, placement.pod),
            placement.workloads if workloads else (),
            _labels(bundle, JOB_COMPONENT),
            chosen[index],
        )
        for index, placement in enumerate(where)
    ]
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
                    "resources": ["persistentvolumeclaims", "pods"],
                    "verbs": ["create", "delete", "get"],
                },
                {"apiGroups": [""], "resources": ["events"], "verbs": ["list"]},
                *(
                    [
                        {
                            "apiGroups": [""],
                            "resources": ["configmaps"],
                            "resourceNames": [names.name],
                            "verbs": ["get", "patch"],
                        }
                    ]
                    if shares
                    else []
                ),
            ],
        },
        {
            "apiVersion": rbac,
            "kind": "ClusterRole",
            "metadata": meta("ClusterRole", names.cluster),
            "rules": [
                {
                    "apiGroups": ["storage.k8s.io"],
                    "resources": ["storageclasses"],
                    "verbs": ["get", "list"],
                }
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
            "subjects": [dict(account)],
        },
        {
            "apiVersion": rbac,
            "kind": "ClusterRoleBinding",
            "metadata": meta("ClusterRoleBinding", names.cluster),
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": names.cluster,
            },
            "subjects": [dict(account)],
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
        *([answers] if shares else []),
        *jobs,
    ]


def job_seconds(probe: StorageProbe, sizes: int) -> int:
    """0.119.0: the longest one Job waits, at the default timeout: every class
    it may try, at every size."""
    return probe.timeout_seconds * (CANDIDATES if probe.choose else 1) * sizes


def _job(
    meta: Callable[[str, str], dict[str, Any]],
    probe: StorageProbe,
    names: Names,
    index: int,
    placement: Placement,
    claim: str,
    probe_pod: Mapping[str, Any],
    workloads: Sequence[str],
    labels: Mapping[str, str],
    extra: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """The Job of one placement: its pod runs where the placement's
    workloads run, as their user."""
    user, group = _user(placement.pod)
    job_meta = meta("Job", names.job(index))
    job_meta["annotations"]["helm.sh/hook-output-log-policy"] = "hook-failed"
    templated = names.pod(index)
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": job_meta,
        "spec": {
            "activeDeadlineSeconds": names.deadlines[index]
            if index < len(names.deadlines)
            else names.deadline,
            # 0.119.0: exit 1 is an answer; a pod lost without one runs again.
            "backoffLimit": RETRIES,
            "podFailurePolicy": {
                "rules": [
                    {
                        "action": "FailJob",
                        "onExitCodes": {
                            "containerName": "probe",
                            "operator": "In",
                            "values": [1],
                        },
                    }
                ]
            },
            "template": {
                "metadata": {"labels": dict(labels)},
                "spec": {
                    "automountServiceAccountToken": True,
                    "containers": [
                        {
                            "command": probe.command(workloads),
                            "env": [
                                {"name": "PROBE_NAME", "value": names.job(index)},
                                {"name": "PROBE_IMAGE", "value": names.image},
                                {
                                    "name": "PROBE_CLASS",
                                    "value": names.storage_class,
                                },
                                {"name": "PROBE_TIMEOUT", "value": names.timeout},
                                {
                                    "name": "PROBE_PULL_SECRETS",
                                    "value": names.pull_secrets,
                                },
                                {"name": "PROBE_CLAIM", "value": claim},
                                {
                                    "name": "PROBE_POD",
                                    "value": as_json(probe_pod)
                                    if templated is None
                                    else templated,
                                },
                                *extra,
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
                    "securityContext": _pod_security(user, group),
                    "serviceAccountName": names.name,
                    "volumes": [
                        {
                            "name": "tmp",
                            "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"},
                        }
                    ],
                    **scheduling(placement.pod),
                },
            },
        },
    }


def literal_names(
    bundle: str, namespace: str, probe: StorageProbe, count: int = 1
) -> Names:
    """The names of a release named like the bundle, for the safety gate
    (0.116.0: ``count`` placements)."""
    return Names(
        jobs=tuple(f"{bundle}-storage-probe-{n}" for n in range(2, count + 1)),
        name=f"{bundle}-storage-probe",
        cluster=f"{namespace}:{bundle}:storage-probe",
        namespace=namespace,
        image=probe.pinned,
        timeout=str(probe.timeout_seconds),
        deadline=probe.timeout_seconds * (CANDIDATES if probe.choose else 1) + 60,
        storage_class="",
        pull_secrets="[]",
    )


def gate(
    bundle: str,
    namespace: str,
    annotation: Mapping[str, str],
    probe: StorageProbe,
    objects: Sequence[Mapping[str, Any]],
) -> None:
    """Every hook object and the pod the script creates pass the safety gate.

    :raises BundleError: ``bundle-unsafe-<rule>`` with the violations.
    """
    from piceli.bundle.safety import check, first_code

    where = placements(objects)
    names = literal_names(bundle, namespace, probe, len(where))
    manifests = hook_objects(bundle, annotation, probe, objects, names, where)
    manifests.extend(
        pod_manifest(bundle, annotation, placement.pod) for placement in where
    )
    violations = check(manifests)
    if violations:
        raise BundleError(
            first_code(violations),
            f"the storage probe breaks the safety gate: {violations[0].object} "
            f"breaks {violations[0].rule} ({violations[0].detail})",
            violations,
        )
