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

# Asset-manifest cache bust (the k8s form of oan_a2c ci/deploy-ec2.sh).
# Frappe keeps the asset manifest (assets.json) in the cache Redis under ONE key shared by all sites.
# The redis-cache StatefulSet is not recreated on upgrade, so the previous image's manifest survives:
# the new pods read that cached key instead of their own sites/assets/assets.json, every
# /assets/.../*.bundle.<hash>.css they link carries the OLD hash, nginx returns 404, and the desk
# renders unstyled. `bench clear-cache` is per site and does not evict that shared key.
# helm --wait has already rolled every Frappe pod onto the new image, so: flush the cache Redis,
# then restart the Frappe deployments so no process keeps a copy it read before the flush.
# Anything written to the cache after this comes from the new image's manifest.
# The flush also drops cached sessions: users sign in again after a deploy.
REDIS_POD="$(kubectl -n "${NS}" get pods \
  -l "app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/name=redis-cache" \
  -o jsonpath='{.items[0].metadata.name}')"
test -n "${REDIS_POD}" || { echo "no redis-cache pod for release ${RELEASE} in ${NS}" >&2; exit 1; }
echo "=== Flushing the Frappe cache Redis (${REDIS_POD}) ==="
kubectl -n "${NS}" exec "${REDIS_POD}" -- redis-cli FLUSHALL

FRAPPE_DEPLOYS="$(kubectl -n "${NS}" get deployments \
  -l "app.kubernetes.io/instance=${RELEASE},app.kubernetes.io/name=frappe" -o name)"
test -n "${FRAPPE_DEPLOYS}" || { echo "no Frappe deployments for release ${RELEASE} in ${NS}" >&2; exit 1; }
echo "=== Restarting Frappe deployments ==="
echo "${FRAPPE_DEPLOYS}"
kubectl -n "${NS}" rollout restart ${FRAPPE_DEPLOYS}
for d in ${FRAPPE_DEPLOYS}; do
  kubectl -n "${NS}" rollout status "${d}" --timeout=10m
done

# Verify: every stylesheet the login page links must be served (a stale manifest shows up as 404s).
# Asked through the nginx Service from inside the gunicorn pod, so no ingress or DNS is involved; nginx
# names the site itself (nginx.environment.frappeSiteNameHeader in the environment values).
# The nginx Service carries the chart fullname (<release>-frappe), the deployments add -gunicorn, -nginx, ...
GUNICORN_DEPLOY="$(echo "${FRAPPE_DEPLOYS}" | grep -- '-gunicorn$' | head -n1)"
NGINX_SVC="${GUNICORN_DEPLOY#deployment.apps/}"
NGINX_SVC="${NGINX_SVC%-gunicorn}"
NGINX_PORT="$(kubectl -n "${NS}" get svc "${NGINX_SVC}" -o jsonpath='{.spec.ports[0].port}' 2>/dev/null || true)"
if [ -n "${GUNICORN_DEPLOY}" ] && [ -n "${NGINX_PORT}" ]; then
  echo "=== Verifying /login stylesheets through service ${NGINX_SVC}:${NGINX_PORT} ==="
  kubectl -n "${NS}" exec -i "${GUNICORN_DEPLOY}" -- python3 - "http://${NGINX_SVC}:${NGINX_PORT}" <<'PY'
import re, sys, urllib.error, urllib.request
base = sys.argv[1]
html = urllib.request.urlopen(base + "/login", timeout=30).read().decode()
assets = sorted(set(re.findall(r'/assets/[^"\']+\.css', html)))
if not assets:
    sys.exit("no stylesheets linked from /login")
bad = []
for path in assets:
    try:
        urllib.request.urlopen(base + path, timeout=30)
    except urllib.error.HTTPError as e:
        bad.append(f"{e.code} {path}")
for line in bad:
    print(line)
if bad:
    sys.exit(f"{len(bad)} of {len(assets)} stylesheets not served: stale asset manifest")
print(f"all {len(assets)} stylesheets served")
PY
else
  echo "WARN: nginx Service or gunicorn deployment not found; stylesheet check skipped" >&2
fi

helm -n "${NS}" status "${RELEASE}"
kubectl -n "${NS}" get pods

echo "=== ${DEPLOY_ENV} deploy complete: ${RELEASE} ${IMMUTABLE_TAG} ==="
