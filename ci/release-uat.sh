#!/usr/bin/env bash
# =============================================================================
#  release-uat.sh — main: point UAT at the release this build published.
#  Deploys nothing. It reads the release candidate chart(s) N.N.N-rc.<build>
#  from repository/staging/ of oan-helm (ci/package_chart.py publish) and opens one pull request there that
#  moves the UAT release files, environments/ati/<chart>.chart ("<version> <sha256>").
#
#  Fails when a chart is not published or was built from another source tree.
#
#  Env: GH_TOKEN      token that can push a branch and open a pull request in oan-helm
#       BUILD_NUMBER  Jenkins build number, the N of -rc.N
#       DRY_RUN=1     print the change; no push, no pull request, no token needed
# =============================================================================
set -euo pipefail

CHARTS=(oan-da-services oan-da-services-gateway)
APP="${CHARTS[0]}"
SLUG="${OAN_HELM_SLUG:-Centre-for-Open-Societal-Systems/oan-helm}"
GIT_URL="${OAN_HELM_URL:-https://github.com/${SLUG}.git}"
API="${GITHUB_API:-https://api.github.com}"
DRY_RUN="${DRY_RUN:-0}"
die() { echo "FAIL: $*" >&2; exit 1; }
release_file() { echo "environments/ati/$1.chart"; }

: "${BUILD_NUMBER:?BUILD_NUMBER must be set}"
[ "${DRY_RUN}" = 1 ] || : "${GH_TOKEN:?GH_TOKEN must be set}"

cd "$(dirname "$0")/.."
VERSION="${RELEASE_VERSION:-$(BRANCH_NAME=main python3 ci/package_chart.py version)}"
[[ "${VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+-rc\.[0-9]+$ ]] || die "'${VERSION}' is not a release candidate version N.N.N-rc.N"
TREE="$(git rev-parse --verify 'HEAD^{tree}')"
SOURCE="$(git rev-parse HEAD)"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
HELM_REPO="${WORK}/oan-helm"
# Whether commit $1 has this source tree. Trees, not commits: a chart may name the develop commit its image was built from.
same_tree() {
  [[ "$1" =~ ^[0-9a-f]{40}$ ]] || return 1
  git cat-file -e "$1^{commit}" 2>/dev/null \
    || git fetch --quiet --no-tags --depth 1 origin "$1" 2>/dev/null || return 1
  [ "$(git rev-parse --verify --quiet "$1^{tree}")" = "${TREE}" ]
}
git clone --quiet --depth 1 --branch main --filter=blob:none --no-checkout "${GIT_URL}" "${HELM_REPO}"

CHANGED=()
BODY="Points UAT (ATI oan-cluster) at release candidate ${VERSION}.\\n"
for chart in "${CHARTS[@]}"; do
  archive="${WORK}/${chart}.tgz"
  git -C "${HELM_REPO}" show "HEAD:repository/staging/${chart}-${VERSION}.tgz" > "${archive}" 2>/dev/null \
    || die "${chart} ${VERSION} is not in repository/staging/ of oan-helm: check the stage that publishes it"
  tar -xzOf "${archive}" "${chart}/Chart.yaml" > "${WORK}/Chart.yaml"
  commit="$(sed -n 's/^ *oan\.org\/source-commit: *"\{0,1\}\([0-9a-f]\{40\}\).*/\1/p' "${WORK}/Chart.yaml" | head -1)"
  same_tree "${commit}" || die "${chart} ${VERSION} was built from another source tree (${commit:-unknown})"
  new="${VERSION} $(sha256sum < "${archive}" | cut -d' ' -f1)"
  old="$(git -C "${HELM_REPO}" show "HEAD:$(release_file "${chart}")" 2>/dev/null | tr -d '\r' || true)"
  echo "${chart}: UAT now: ${old:-nothing}"
  echo "${chart}: UAT new: ${new}"
  before="${old%% *}"
  [ "${old}" = "${new}" ] || CHANGED+=("${chart} ${new}")
  BODY+="\\n- ${chart}: ${before:-nothing} -> ${VERSION}"
done
if [ "${#CHANGED[@]}" = 0 ]; then echo "oan-helm already releases ${VERSION} to UAT."; exit 0; fi
if [ "${DRY_RUN}" = 1 ]; then echo "DRY_RUN: no pull request opened."; exit 0; fi

# The token goes through files and the environment, never through a URL or an argument.
printf 'header = "Authorization: Bearer %s"\nheader = "Accept: application/vnd.github+json"\n' "${GH_TOKEN}" > "${WORK}/curl.conf"
chmod 600 "${WORK}/curl.conf"
TITLE="release(uat): ${APP} ${VERSION}"

curl -fsS --retry 3 -K "${WORK}/curl.conf" "${API}/repos/${SLUG}/pulls?state=open&base=main&per_page=100" > "${WORK}/open.json"
if grep -qF "\"${TITLE}\"" "${WORK}/open.json"; then echo "A pull request for ${VERSION} is already open."; exit 0; fi

BRANCH="uat/${APP}-${VERSION}"
cd "${HELM_REPO}"
FILES=()
for chart in "${CHARTS[@]}"; do FILES+=("/$(release_file "${chart}")"); done
git sparse-checkout set --no-cone "${FILES[@]}"
git checkout --quiet -b "${BRANCH}"
mkdir -p environments/ati
for entry in "${CHANGED[@]}"; do
  read -r chart line <<< "${entry}"
  printf '%s\n' "${line}" > "$(release_file "${chart}")"
  git add --sparse "$(release_file "${chart}")"
done
git -c user.name=oan-uat-release -c user.email=ci@openagrinet.invalid commit --quiet -m "${TITLE}"
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader
GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "${GH_TOKEN}" | base64 | tr -d '\n')"
export GIT_CONFIG_VALUE_0
git push --quiet origin "HEAD:refs/heads/${BRANCH}"

BODY+="\\n- Source: oan_da_app_services main ${SOURCE}\\n\\nMerging approves the release. Then run environments/ati/install/da-app.sh for ONLY=da-services and ONLY=da-services-gateway from an up-to-date oan-helm main."
printf '{"title":"%s","head":"%s","base":"main","body":"%s"}' "${TITLE}" "${BRANCH}" "${BODY}" > "${WORK}/pr.json"
curl -fsS -K "${WORK}/curl.conf" -X POST --data-binary "@${WORK}/pr.json" "${API}/repos/${SLUG}/pulls" > "${WORK}/created.json" \
  || die "branch ${BRANCH} is pushed but the pull request was not opened: check that the token may open pull requests in ${SLUG}"
grep -o "\"html_url\": *\"[^\"]*/pull/[0-9]*\"" "${WORK}/created.json" | head -1
