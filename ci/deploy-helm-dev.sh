#!/usr/bin/env bash
# deploy-helm-dev.sh - Install or upgrade the `da-services` Helm release on the oan_dev k3s node (develop)
# or the QA cluster (staging, DEPLOY_ENV=staging, credential oan-qa-kubeconfig).
# Called by Jenkins after the DA node deploy and "Package chart". Same as oan_a2c's ci/deploy-helm-dev.sh.
#
# Runs on the deploy agent with the kubeconfig Jenkins holds as `oan-dev-kubeconfig` (oan-helm chart
# oan-cluster-access, which must list this namespace); the agent needs helm and kubectl, no AWS access:
# the node pulls from ECR with its own IAM role. `helm upgrade --install` makes the first install and
# every upgrade. The chart generates the admin and JWT Secrets once and keeps them across upgrades.
set -euo pipefail

: "${KUBECONFIG:?KUBECONFIG is required (credential oan-dev-kubeconfig)}"
: "${IMMUTABLE_TAG:?IMMUTABLE_TAG is required (<__version__>-<branch>.<build>)}"

# DEPLOY_ENV picks the values: dev (develop) or staging (the staging branch, a promoted chart).
DEPLOY_ENV="${DEPLOY_ENV:-dev}"

NS="${DA_NAMESPACE:-da-app}"
RELEASE="${DA_RELEASE:-da-services}"
CHART_TGZ="built-chart/oan-da-services-${IMMUTABLE_TAG}.tgz"
VALUES="helm/environments/${DEPLOY_ENV}/oan-da-services.yaml"

test -f "${CHART_TGZ}" || { echo "${CHART_TGZ} is missing: run package_chart.py package first" >&2; exit 1; }

echo "=== Deploying to ${DEPLOY_ENV}: release ${RELEASE}, namespace ${NS}, image tag ${IMMUTABLE_TAG} ==="

# The postgres password the create-site job uses, copied from the frappe-common release.
kubectl -n "${NS}" create secret generic oan-frappe-common-db \
  --from-literal=password="$(kubectl -n frappe-common get secret oan-frappe-common-db -o jsonpath='{.data.password}' | base64 -d)" \
  --dry-run=client -o yaml | kubectl apply -f -

# No --atomic: a failed first install would uninstall the release, generated Secrets included.
if ! helm upgrade --install "${RELEASE}" "${CHART_TGZ}" --namespace "${NS}" -f "${VALUES}" \
  --set frappe.image.tag="${IMMUTABLE_TAG}" \
  --wait --wait-for-jobs --timeout 30m; then
  echo "=== helm upgrade failed ==="
  helm -n "${NS}" history "${RELEASE}" --max 3 || true
  kubectl -n "${NS}" get jobs,pods || true
  exit 1
fi

# Asset-manifest cache bust.
# Frappe (v16) keeps the asset manifest (sites/assets/assets.json) in the cache Redis under one key shared
# by all sites, `assets_json`, and each process also holds an in-process copy (frappe.client_cache).
# The migrate job does clear that key (frappe.clear_cache / clear_global_cache), but it runs while the
# previous image's pods are still serving: the first request they answer writes the OLD manifest back,
# and the new pods then read it from Redis. Every /assets/.../*.bundle.<hash>.css|js they link carries
# the old hash, nginx returns 404, and the desk renders unstyled. Clearing the cache earlier, or in the
# migrate job, does not help: it has to happen after the rollout, which is why it is here.
# helm --wait has rolled every Frappe pod onto the new image by now, so: delete that one key (sessions
# and other cache entries stay, nobody is signed out), then restart the Frappe deployments so no
# process keeps an in-process copy read before the delete. Any later write comes from the new manifest.
# redis-queue (background jobs) is a separate instance and is not touched.
manual_fix() {
  cat >&2 <<MSG
The new release is live with a stale asset manifest. Fix it by hand:
  kubectl -n ${NS} exec <${RELEASE}-redis-cache-master pod> -- redis-cli DEL assets_json
  kubectl -n ${NS} rollout restart deploy -l app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/name=frappe
MSG
}

REDIS_POD="$(kubectl -n "${NS}" get pods \
  -l "app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/name=redis-cache,app.kubernetes.io/component=master" \
  -o name | head -n1)"
test -n "${REDIS_POD}" || { echo "no redis-cache master pod for release ${RELEASE} in ${NS}" >&2; manual_fix; exit 1; }
echo "=== Deleting the cached asset manifest (assets_json) in ${REDIS_POD} ==="
kubectl -n "${NS}" exec "${REDIS_POD}" -- redis-cli DEL assets_json

FRAPPE_DEPLOYS="$(kubectl -n "${NS}" get deployments \
  -l "app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/name=frappe" -o name)"
test -n "${FRAPPE_DEPLOYS}" || { echo "no Frappe deployments for release ${RELEASE} in ${NS}" >&2; manual_fix; exit 1; }
echo "=== Restarting Frappe deployments ==="
echo "${FRAPPE_DEPLOYS}"
# shellcheck disable=SC2086 # one argument per deployment
kubectl -n "${NS}" rollout restart ${FRAPPE_DEPLOYS}
for d in ${FRAPPE_DEPLOYS}; do
  kubectl -n "${NS}" rollout status "${d}" --timeout=10m
done

# Verify: every stylesheet and script the login page links must be served (a stale manifest shows up as
# 404s). Asked through the nginx Service from inside the gunicorn pod, so no ingress or DNS is involved;
# nginx names the site itself (nginx.environment.frappeSiteNameHeader in the environment values).
# The nginx Service carries the chart fullname (<release>-frappe), the deployments add -gunicorn, -nginx, ...
# Any failure here fails the deploy: a skipped check would let a stale manifest go green.
GUNICORN_DEPLOY="$(echo "${FRAPPE_DEPLOYS}" | grep -- '-gunicorn$' | head -n1 || true)"
test -n "${GUNICORN_DEPLOY}" || { echo "no gunicorn deployment for release ${RELEASE} in ${NS}" >&2; manual_fix; exit 1; }
NGINX_SVC="${GUNICORN_DEPLOY#deployment.apps/}"
NGINX_SVC="${NGINX_SVC%-gunicorn}"
NGINX_PORT="$(kubectl -n "${NS}" get svc "${NGINX_SVC}" -o jsonpath='{.spec.ports[0].port}')"
test -n "${NGINX_PORT}" || { echo "service ${NGINX_SVC} has no port" >&2; manual_fix; exit 1; }
echo "=== Verifying /login assets through service ${NGINX_SVC}:${NGINX_PORT} ==="
if ! kubectl -n "${NS}" exec -i "${GUNICORN_DEPLOY}" -- python3 - "http://${NGINX_SVC}:${NGINX_PORT}" <<'PY'
import re, sys, urllib.error, urllib.request
base = sys.argv[1]
try:
    html = urllib.request.urlopen(base + "/login", timeout=30).read().decode()
except (urllib.error.URLError, OSError) as e:
    sys.exit(f"could not load {base}/login: {e}")
assets = sorted(set(re.findall(r'/assets/[^"\'?]+\.(?:css|js)', html)))
if not assets:
    sys.exit("no stylesheets or scripts linked from /login")
bad = []
for path in assets:
    try:
        urllib.request.urlopen(base + path, timeout=30)
    except urllib.error.HTTPError as e:
        bad.append(f"{e.code} {path}")
    except (urllib.error.URLError, OSError) as e:
        bad.append(f"error {path}: {e}")
for line in bad:
    print(line)
if bad:
    sys.exit(f"{len(bad)} of {len(assets)} assets not served: stale asset manifest")
print(f"all {len(assets)} assets served")
PY
then
  manual_fix
  exit 1
fi

helm -n "${NS}" status "${RELEASE}"
kubectl -n "${NS}" get pods

echo "=== ${DEPLOY_ENV} deploy complete: ${RELEASE} ${IMMUTABLE_TAG} ==="
