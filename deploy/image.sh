#!/usr/bin/env bash
# Build and push the image Render runs ($PNIT_REGISTRY, linux/amd64), tag the commit, then push the
# branch. Afterwards redeploy the web service: Manual Deploy > Deploy latest reference.
set -e
cd "$(dirname "$0")/.."  # the repo root: npm's package.json, the Dockerfile and its build context

usage() {
  echo "Usage: $0 [-h|--help] [-f|--force]
    --force allow uncommitted changes to be deployed" >&2
}

force=false
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    -f|--force) force=true ;;
    *) usage; exit 1 ;;
  esac
  shift
done

if [ "$force" != true ] && [ -n "$(git status --porcelain)" ]; then
  echo "Error: there are uncommitted changes. Commit or stash them before deploying, or use -f to force." >&2
  exit 1
fi

# Nothing on origin that isn't here: a deploy from behind it would undo what's there (and the push after would fail).
git fetch --quiet origin || { echo "Error: couldn't fetch from origin to check for changes not pulled; not deploying." >&2; exit 1; }
upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo origin/main)"
behind="$(git rev-list --count "HEAD..$upstream")"
if [ "$behind" -gt 0 ]; then
  echo "Error: $upstream has $behind commit(s) not pulled here. Pull them before deploying." >&2
  exit 1
fi

# Every test on this code (backend, frontend, Postgres, the smoke test); nothing is deployed if one fails.
./test-everything.sh || { echo "Error: a test failed; not deploying." >&2; exit 1; }

# Image repository (required) and platform (Render runs linux/amd64 only)
: "${PNIT_REGISTRY:?not set: the image repository to push to, e.g. your-dockerhub-user/pnit}"
: "${PNIT_ARCHITECTURE:=linux/amd64}"

# Version: the deploy time in UTC and the commit, YYYY-MM-DD_hh.mm.ss_<short sha>, unless given.
# The app shows it on its About page.
if [ -z "${PNIT_VERSION:-}" ]; then
  PNIT_VERSION="$(date -u +%Y-%m-%d_%H.%M.%S)_$(git rev-parse --short HEAD)"
fi

echo "Using Docker registry coordinates '$PNIT_REGISTRY:$PNIT_VERSION'"

# Verify we can actually push to the target registry before doing the (slow) build.
# Only handles Docker Hub (docker.io); other registries get a best-effort reminder instead.
check_docker_hub_push_access() {
  local target="$1"
  local host repo first_segment

  case "$target" in
    */*)
      first_segment="${target%%/*}"
      if [[ "$first_segment" == *.* || "$first_segment" == *:* || "$first_segment" == "localhost" ]]; then
        host="$first_segment"
        repo="${target#*/}"
      else
        host="docker.io"
        repo="$target"
      fi
      ;;
    *)
      host="docker.io"
      repo="$target"
      ;;
  esac

  if [ "$host" != "docker.io" ]; then
    echo "Registry host '$host' is not Docker Hub; skipping automated push-access check." >&2
    echo "If 'docker push' later fails with an auth error, run: docker login $host" >&2
    return 0
  fi

  if ! command -v jq >/dev/null 2>&1; then
    echo "Warning: 'jq' not found, skipping automated Docker Hub auth check." >&2
    return 0
  fi

  local hub_repo="$repo"
  case "$hub_repo" in */*) ;; *) hub_repo="library/$hub_repo" ;; esac

  local server_key="https://index.docker.io/v1/"
  local creds_store cred_json username secret

  creds_store="$(jq -r '.credsStore // empty' "$HOME/.docker/config.json" 2>/dev/null)"
  if [ -n "$creds_store" ] && command -v "docker-credential-$creds_store" >/dev/null 2>&1; then
    cred_json="$(printf '%s' "$server_key" | "docker-credential-$creds_store" get 2>/dev/null)"
    username="$(printf '%s' "$cred_json" | jq -r '.Username // empty' 2>/dev/null)"
    secret="$(printf '%s' "$cred_json" | jq -r '.Secret // empty' 2>/dev/null)"
  fi

  if [ -z "$username" ] || [ -z "$secret" ]; then
    local auth_b64 decoded
    auth_b64="$(jq -r --arg s "$server_key" '.auths[$s].auth // empty' "$HOME/.docker/config.json" 2>/dev/null)"
    if [ -n "$auth_b64" ]; then
      decoded="$(printf '%s' "$auth_b64" | base64 -d 2>/dev/null)"
      username="${decoded%%:*}"
      secret="${decoded#*:}"
    fi
  fi

  if [ -z "$username" ] || [ -z "$secret" ]; then
    echo "Error: Docker is not logged in to Docker Hub." >&2
    echo "Recover with: docker login" >&2
    echo "Then re-run this script." >&2
    return 1
  fi

  local token
  token="$(curl -fsS -u "${username}:${secret}" \
    "https://auth.docker.io/token?service=registry.docker.io&scope=repository:${hub_repo}:push,pull" 2>/dev/null \
    | jq -r '.token // empty')"

  if [ -z "$token" ]; then
    echo "Error: Could not authenticate to Docker Hub as '${username}'." >&2
    echo "Your saved credentials may be stale or expired." >&2
    echo "Recover with: docker login" >&2
    echo "Then re-run this script." >&2
    return 1
  fi

  local payload granted
  payload="$(printf '%s' "$token" | cut -d. -f2 | tr '_-' '/+')"
  case $(( ${#payload} % 4 )) in
    2) payload="${payload}==" ;;
    3) payload="${payload}=" ;;
  esac
  granted="$(printf '%s' "$payload" | base64 -d 2>/dev/null | jq -r '[.access[]?.actions[]?] | join(",")' 2>/dev/null)"

  case ",$granted," in
    *,push,*)
      echo "Docker Hub auth OK: '${username}' has push access to '${hub_repo}'."
      return 0
      ;;
    *)
      echo "Error: logged in to Docker Hub as '${username}', but that account lacks push access to '${hub_repo}'." >&2
      echo "Recover by either:" >&2
      echo "  - running 'docker login' as an account with write access to ${hub_repo}, or" >&2
      echo "  - setting PNIT_REGISTRY to a repo '${username}' can push to." >&2
      return 1
      ;;
  esac
}

check_docker_hub_push_access "$PNIT_REGISTRY" || exit 1

# The pages' scripts are built here, not in the image: type-checked, bundled, minified and
# content-hashed into build/ui-dist/ (not ui/dist/, run-dev.sh's), which the Dockerfile copies.
if ! command -v npm >/dev/null 2>&1; then
  echo "Error: needs Node.js and npm, to build the pages' scripts." >&2
  exit 1
fi
(set -x && npm ci && npm run build)

echo "Building for architecture: ${PNIT_ARCHITECTURE}"
(set -x && docker build --platform "${PNIT_ARCHITECTURE}" \
  --build-arg PNIT_VERSION="${PNIT_VERSION}" \
  -t pnit \
  -t "${PNIT_REGISTRY}:${PNIT_VERSION}" \
  -t "${PNIT_REGISTRY}:latest" \
  .)
docker push "${PNIT_REGISTRY}:${PNIT_VERSION}"
docker push "${PNIT_REGISTRY}:latest"

# Tag this commit with the deployed version and push the tag
tag="release-v${PNIT_VERSION}"
git tag -a "$tag" -m "Deploy pnit version ${PNIT_VERSION} to ${PNIT_REGISTRY}"
git push origin "$tag"

# Last, the branch: what's deployed is on origin (the check above made sure this only adds to it).
git push
