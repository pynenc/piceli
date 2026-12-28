#!/bin/sh
# Pull Docker Hub images through a public cache first, Docker Hub second.
# A refusal or outage of Docker Hub failed a nightly run (2026-12-28) with
# nothing wrong in Piceli. The cache serves the same digests; an image it
# does not have, or any error it answers, falls through to Docker Hub.
# Only for throwaway CI machines: "engine" restarts the Docker engine.
#
# Usage: hub_mirror.sh engine             this machine's Docker engine; run it
#                                         before any container starts
#        hub_mirror.sh node CONTAINER     the containerd of one kind node
#        hub_mirror.sh pull IMAGE...      docker pull, with retries
set -eu
mirror=https://mirror.gcr.io

engine() {
  config=${DOCKER_DAEMON_JSON:-/etc/docker/daemon.json}
  current='{}'
  [ ! -s "$config" ] || current=$(cat "$config")
  # Keep the machine's own settings; add only the mirror.
  merged=$(printf '%s' "$current" | jq --arg m "$mirror" \
    '.["registry-mirrors"] = ([$m] + (.["registry-mirrors"] // []) | unique)')
  sudo mkdir -p "$(dirname "$config")"
  printf '%s\n' "$merged" | sudo tee "$config" > /dev/null
  sudo systemctl restart docker
  # Fail here, not in a later test, if the engine did not take the setting.
  docker info --format '{{json .RegistryConfig.Mirrors}}' | grep -F "$mirror"
}

node() {
  # containerd reads this directory on every pull, so no restart. Only the
  # docker.io entry: the registries Piceli adds have their own directories.
  docker exec -i "$1" sh -c \
    'mkdir -p /etc/containerd/certs.d/docker.io && cat > /etc/containerd/certs.d/docker.io/hosts.toml' <<EOF
server = "https://registry-1.docker.io"

[host."$mirror"]
  capabilities = ["pull", "resolve"]
EOF
}

pull() {
  for image in "$@"; do
    for wait in ${HUB_MIRROR_WAITS:-5 10 20 40 0}; do
      ! docker pull "$image" || continue 2
      [ "$wait" -gt 0 ] || break
      echo "hub_mirror: pulling $image failed; retrying in ${wait}s" >&2
      sleep "$wait"
    done
    echo "hub_mirror: could not pull $image" >&2
    return 1
  done
}

command=${1:-}
[ $# -eq 0 ] || shift
case "$command:$#" in
  engine:0) engine ;;
  node:1) node "$1" ;;
  pull:[1-9]*) pull "$@" ;;
  *)
    echo "usage: hub_mirror.sh engine | node CONTAINER | pull IMAGE..." >&2
    exit 2
    ;;
esac
