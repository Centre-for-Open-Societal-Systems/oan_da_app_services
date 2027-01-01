pipeline {
    agent any

    options {
        disableConcurrentBuilds()
        timeout(time: 150, unit: 'MINUTES')
    }

    environment {
        AWS_REGION      = 'ap-south-1'
        AWS_ACCOUNT_ID  = '379220350808'
        IMAGE_REGISTRY  = '379220350808.dkr.ecr.ap-south-1.amazonaws.com'
        // da_services' required_apps, installed into the bench before it. The branch is
        // resolved to a commit at build time so a new commit there rebuilds the bench layer.
        AUTH_APP_URL    = 'https://github.com/Centre-for-Open-Societal-Systems/oan_auth_service'
        AUTH_APP_BRANCH = 'develop'
        MSG_APP_URL     = 'https://github.com/Centre-for-Open-Societal-Systems/oan_messaging_service'
        MSG_APP_BRANCH  = 'develop'
        // develop is installed on the services-development (oan_dev) k3s node, i-09ad0ea954f499105
        // (stage "develop → oan_dev (helm)"), from the image pushed here with the tag <__version__>-develop.<build>.
        // The old DA node (65.0.132.192) is no longer used by this pipeline.
        ECR_REPO        = 'eoan/oan-da-services/da-services'
        // oan_dev's private address: APISIX binds its ports 80/443, the oan_dev verify calls it from the VPN agent.
        OAN_DEV_EDGE_IP = '10.0.1.131'
    }

    stages {

        stage('Checkout') {
            steps {
                checkout scm
                script {
                    // develop builds the image on this Jenkins agent and deploys it to services-development.
                    // staging builds nothing: it promotes the develop image to the QA cluster.
                    // Every other branch only runs the checks.
                    env.DEPLOY  = (env.BRANCH_NAME == 'develop') ? 'true' : 'false'
                    env.GIT_SHA = sh(returnStdout: true, script: 'git rev-parse HEAD').trim()
                    // The Helm chart version, also the image tag in eoan/oan-da-services/da-services (ci/package_chart.py version):
                    //   develop <__version__>-develop.<build>, built and pushed by "Build image" / "Push image" (HELM_IMAGE);
                    //   staging <__version__>-staging.<build>: the develop image of the same source tree, tagged again
                    //   by "Package chart" (promote). Nothing is rebuilt for the QA cluster.
                    env.HELM_IMAGE = ''
                    if (env.BRANCH_NAME == 'develop' || env.BRANCH_NAME == 'staging') {
                        env.IMMUTABLE_TAG = sh(returnStdout: true, script: 'python3 ci/package_chart.py version').trim()
                    }
                    if (env.BRANCH_NAME == 'develop') {
                        env.HELM_IMAGE    = "${env.IMAGE_REGISTRY}/${env.ECR_REPO}:${env.IMMUTABLE_TAG}"
                    }
                    echo "Branch ${env.BRANCH_NAME} -> deploy=${env.DEPLOY}, image ${env.HELM_IMAGE ?: '(none)'}"
                }
            }
        }

        stage('Lint') {
            steps {
                // Same checks as the GitHub Actions lint job, which also runs the latest ruff.
                // The bench test suite needs MariaDB and Redis; it runs in GitHub Actions (ci.yml).
                sh '''
                    docker run --rm --pull always --user "$(id -u):$(id -g)" \
                        -v "$PWD":/io -w /io ghcr.io/astral-sh/ruff:latest check --no-cache .
                    docker run --rm --user "$(id -u):$(id -g)" \
                        -v "$PWD":/io -w /io ghcr.io/astral-sh/ruff:latest format --check --no-cache .
                '''
            }
        }

        // Built with Docker on this Jenkins build agent (no cluster node involved).
        // The build context is this checkout, .git included (bench clones the app from it).
        stage('Build image') {
            when { environment name: 'DEPLOY', value: 'true' }
            steps {
                script {
                    env.AUTH_APP_REV = sh(returnStdout: true,
                        script: 'git ls-remote "$AUTH_APP_URL" "refs/heads/$AUTH_APP_BRANCH" | cut -f1').trim()
                    if (!env.AUTH_APP_REV) {
                        error("Cannot resolve ${env.AUTH_APP_URL} ${env.AUTH_APP_BRANCH}")
                    }
                    env.MSG_APP_REV = sh(returnStdout: true,
                        script: 'git ls-remote "$MSG_APP_URL" "refs/heads/$MSG_APP_BRANCH" | cut -f1').trim()
                    if (!env.MSG_APP_REV) {
                        error("Cannot resolve ${env.MSG_APP_URL} ${env.MSG_APP_BRANCH}")
                    }
                }
                sh '''
set -eu
# A Frappe build (bench init + assets) can use ~10G in Docker's data root.
docker_root=$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || echo /)
avail_gb=$(df -BG --output=avail "$docker_root" | tail -1 | tr -dc '0-9')
if [ "$avail_gb" -lt 15 ]; then
    echo "Only ${avail_gb}G free for Docker ($docker_root) on this Jenkins agent; pruning build cache and dangling images."
    docker builder prune -af > /dev/null || true
    docker image prune -f > /dev/null || true
    avail_gb=$(df -BG --output=avail "$docker_root" | tail -1 | tr -dc '0-9')
    if [ "$avail_gb" -lt 15 ]; then
        echo "Still only ${avail_gb}G free on the Jenkins agent; a Frappe build can use ~10G. Free space or grow the agent's disk."
        exit 1
    fi
fi

APPS_JSON=$(printf '[{"url": "%s", "branch": "%s"}, {"url": "%s", "branch": "%s"}]' \
    "$AUTH_APP_URL" "$AUTH_APP_BRANCH" "$MSG_APP_URL" "$MSG_APP_BRANCH")
echo "Building $HELM_IMAGE (da_services $GIT_SHA, oan_auth_service $AUTH_APP_BRANCH@$AUTH_APP_REV, oan_messaging_service $MSG_APP_BRANCH@$MSG_APP_REV)"
docker build --pull \
    -t "$HELM_IMAGE" \
    --build-arg "EXTRA_APPS_JSON=$APPS_JSON" \
    --build-arg "APPS_REVISION=$AUTH_APP_REV-$MSG_APP_REV" \
    --label "org.opencontainers.image.revision=$GIT_SHA" \
    --label "org.opencontainers.image.source=https://github.com/Centre-for-Open-Societal-Systems/oan_da_app_services" \
    --label "oan.auth-service.revision=$AUTH_APP_REV" \
    --label "oan.messaging-service.revision=$MSG_APP_REV" \
    .
                '''
            }
        }

        stage('Push image') {
            when { environment name: 'DEPLOY', value: 'true' }
            steps {
                withCredentials([[
                    $class: 'AmazonWebServicesCredentialsBinding',
                    credentialsId: 'aws-ecr-creds'
                ]]) {
                    // services-development pulls from ECR with its own IAM role, so the agent's copy is
                    // removed after the push and the build cache is capped to keep the agent's disk free.
                    sh '''
set -eu
# ECR does not create a repository on push.
aws ecr describe-repositories --region "$AWS_REGION" --repository-names "$ECR_REPO" >/dev/null 2>&1 \
    || aws ecr create-repository --region "$AWS_REGION" --repository-name "$ECR_REPO" >/dev/null

aws ecr get-login-password --region "$AWS_REGION" \
    | docker login --username AWS --password-stdin "$IMAGE_REGISTRY"
trap 'docker logout "$IMAGE_REGISTRY" > /dev/null; docker rmi "$HELM_IMAGE" > /dev/null 2>&1 || true' EXIT
docker push "$HELM_IMAGE"
docker builder prune -f --max-used-space 10gb > /dev/null || true
                    '''
                }
            }
        }

        // Flow (develop): Checkout (version) -> Build image -> Push image -> Package chart -> deploy -> Publish chart.
        // helm/oan-da-services is zipped with this build's image before the oan_dev deploy; the deploy installs
        // that archive, and the same archive is published to oan-helm afterwards.
        // staging: `promote` instead of `package` (as oan_a2c): the chart develop built from this source tree, its image
        // tagged <__version__>-staging.<build> in ECR. Fails if develop never built this tree: merge develop into staging.
        stage('Package chart') {
            when { anyOf { branch 'develop'; branch 'staging' } }
            steps {
                script {
                    env.IMAGE_TAG = env.IMMUTABLE_TAG
                    env.SOURCE_COMMIT = env.GIT_SHA
                    env.COMMIT_SUBJECT = sh(returnStdout: true, script: 'git log -1 --pretty=%s').trim()
                    env.IMAGE_REPOSITORY = "${env.IMAGE_REGISTRY}/${env.ECR_REPO}"
                    if (env.BRANCH_NAME == 'staging') {
                        // The workspace holds the staging branch only; promote needs the develop commits the chart index names.
                        withCredentials([gitUsernamePassword(credentialsId: scm.userRemoteConfigs[0].credentialsId, gitToolName: 'Default')]) {
                            sh 'git fetch --quiet --no-tags origin +refs/heads/develop:refs/remotes/origin/develop'
                        }
                    }
                }
                // promote tags the image in ECR (batch-get-image + put-image) with the same credential as "Push image".
                withCredentials([[
                    $class: 'AmazonWebServicesCredentialsBinding',
                    credentialsId: 'aws-ecr-creds'
                ]]) {
                    sh "python3 ci/package_chart.py ${env.BRANCH_NAME == 'staging' ? 'promote' : 'package'}"
                }
                // The deploy stages run on the VPN deploy agent, which gets the archive from here.
                stash name: 'built-chart', includes: 'built-chart/**'
            }
        }

        // The routes chart (apisix/k8s) is packaged on every develop and staging build: "develop → gateway (apisix)"
        // decides at deploy time whether to install it (gateway files changed, or the release is missing), so its
        // unstash must always find the archive. Packaging only copies apisix/k8s; publishing stays conditional.
        stage('Package gateway chart') {
            when { anyOf { branch 'develop'; branch 'staging' } }
            steps {
                sh 'python3 ci/package_chart.py gateway-package'
                stash name: 'built-gateway-chart', includes: 'built-gateway-chart/**'
            }
        }

        // ---- develop -> Helm release `da-services` on the oan_dev k3s node ----
        // services-development (oan_dev, i-09ad0ea954f499105), the only develop deploy target. Image built on the
        // Jenkins agent and pushed as eoan/oan-da-services/da-services:<__version__>-develop.<build> by "Push image".
        stage('develop → oan_dev (helm)') {
            when { beforeAgent true; branch 'develop' }
            agent { label 'oan-ci-deploy' }   // VPN agent with helm and kubectl that reaches the oan_dev API
            options { timeout(time: 45, unit: 'MINUTES') }
            steps {
                checkout scm
                unstash 'built-chart'
                withCredentials([file(credentialsId: 'oan-dev-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'bash ci/deploy-helm-dev.sh'
                }
            }
        }

        // develop -> APISIX routes (chart apisix/k8s) on the oan_dev node, after the app deploy.
        // Installs when the merged change touched the routes or the gateway values, or when the release is
        // missing. Not `changeset`: Jenkins compares with the previous build, so a branch's first build has an
        // empty changeset and skipped the install. The diff is against the first parent, as for a merge
        // commit; a shallow clone without it counts as changed (the install is idempotent).
        stage('develop → gateway (apisix)') {
            when { beforeAgent true; branch 'develop' }
            agent { label 'oan-ci-deploy' }
            options { timeout(time: 15, unit: 'MINUTES') }
            steps {
                checkout scm
                unstash 'built-gateway-chart'
                withCredentials([file(credentialsId: 'oan-dev-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh '''
                        changed=$(git diff --name-only HEAD^1 HEAD 2>/dev/null || echo apisix/)
                        if echo "$changed" | grep -qE '^(apisix/|da_services/api/|helm/environments/dev/oan-da-services-gateway\\.yaml$)'; then
                            echo "=== gateway files changed: deploying ==="
                        elif ! helm -n "${DA_NAMESPACE:-da-app}" status da-services-gateway >/dev/null 2>&1; then
                            echo "=== da-services-gateway is not installed: deploying ==="
                        else
                            echo "=== gateway unchanged and installed: skipping ==="
                            exit 0
                        fi
                        bash ci/deploy-gateway.sh
                    '''
                }
            }
        }

        // Through APISIX on oan_dev by its private address: public DNS may still point elsewhere.
        stage('Verify (oan_dev)') {
            when { beforeAgent true; branch 'develop' }
            agent { label 'oan-ci-deploy' }
            steps {
                sh '''
                    host=da-services.development.oanstaging.com
                    url="https://$host/v1/da-services/health"
                    for i in $(seq 1 10); do
                        body=$(curl -sL -m 10 --resolve "$host:443:$OAN_DEV_EDGE_IP" "$url" || true)
                        echo "attempt $i: $url -> $body"
                        echo "$body" | grep -q '"status": *"healthy"' && exit 0
                        sleep 6
                    done
                    echo "da-services did not report healthy at $url"
                    exit 1
                '''
            }
        }

        // ---- staging -> Helm release `da-services` on the QA cluster (qa.oanstaging.com), as oan_a2c ----
        // The only staging deploy (the DA node no longer runs a staging release). Installs the promoted
        // archive with helm/environments/staging; the kubeconfig is the jenkins-qa-deployer ServiceAccount
        // (oan-helm docs/qa-cluster.md), whose oan-cluster-access lists namespace da-app.
        stage('staging → QA cluster (helm)') {
            when { beforeAgent true; branch 'staging' }
            agent { label 'oan-ci-deploy' }   // VPN agent with helm and kubectl; must reach the QA API
            options { timeout(time: 45, unit: 'MINUTES') }
            steps {
                checkout scm
                unstash 'built-chart'
                withCredentials([file(credentialsId: 'oan-qa-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'DEPLOY_ENV=staging bash ci/deploy-helm-dev.sh'
                }
            }
        }

        // staging -> APISIX routes on the QA cluster, every staging build (the first installs them).
        stage('staging → QA cluster (apisix)') {
            when { beforeAgent true; branch 'staging' }
            agent { label 'oan-ci-deploy' }
            options { timeout(time: 15, unit: 'MINUTES') }
            steps {
                checkout scm
                sh 'rm -rf built-gateway-chart'
                unstash 'built-gateway-chart'
                withCredentials([file(credentialsId: 'oan-qa-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh 'GATEWAY_VALUES=helm/environments/staging/oan-da-services-gateway.yaml bash ci/deploy-gateway.sh'
                }
            }
        }

        // staging -> health check through the QA APISIX gateway (13.127.77.101). Uses the *.qa host, which the QA
        // wildcard DNS and certificate cover (same as oan_grievance_ui / oan_grievance_service staging).
        stage('Verify (QA)') {
            when { beforeAgent true; branch 'staging' }
            steps {
                sh '''
                    url="https://da-services.qa.oanstaging.com/v1/da-services/health"
                    for i in $(seq 1 20); do
                        body=$(curl -skL -m 10 "$url" || true)
                        echo "attempt $i: $url -> $body"
                        echo "$body" | grep -q '"status": *"healthy"' && exit 0
                        sleep 6
                    done
                    echo "da-services did not report healthy at $url"
                    exit 1
                '''
            }
        }

        // ---- Helm chart publish ----
        // Adds the archive built by 'Package chart' to repository/<branch>/ of oan-helm (develop or staging), only
        // after the oan_dev / QA deploy succeeded.
        stage('Publish chart') {
            when { anyOf { branch 'develop'; branch 'staging' } }
            steps {
                // UNSTABLE, not failed: the image is already deployed.
                catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE') {
                    withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                        sh 'python3 ci/package_chart.py publish'
                    }
                }
            }
        }

        stage('Publish gateway chart') {
            when {
                beforeAgent true
                anyOf {
                    branch 'staging'
                    allOf {
                        branch 'develop'
                        anyOf {
                            changeset 'apisix/**'
                            changeset 'da_services/api/**'
                            changeset 'helm/environments/dev/oan-da-services-gateway.yaml'
                        }
                    }
                }
            }
            steps {
                // UNSTABLE, not failed: the routes are already installed.
                catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE') {
                    withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                        sh 'python3 ci/package_chart.py gateway-publish'
                    }
                }
            }
        }

        // ---- main -> release candidate N.N.N-rc.<build>, then the UAT (ATI oan-cluster) pull request in oan-helm ----
        // Nothing is rebuilt: the staging chart of this same source tree and its image get the -rc version, and the chart is
        // published to repository/main/ of oan-helm. release-uat then opens the pull request that moves the UAT pin to it, and
        // the last stage installs it on UAT from the branch of that pull request, with helm/environments/uat of the released
        // commit. Merge the pull request once the build is green, so oan-helm records what UAT runs.
        stage('main → release candidate chart') {
            when { branch 'main' }
            steps {
                script {
                    env.IMMUTABLE_TAG = sh(returnStdout: true, script: 'python3 ci/package_chart.py version').trim()
                    env.IMAGE_TAG = env.IMMUTABLE_TAG
                    env.SOURCE_COMMIT = env.GIT_SHA
                    env.COMMIT_SUBJECT = sh(returnStdout: true, script: 'git log -1 --pretty=%s').trim()
                    env.IMAGE_REPOSITORY = "${env.IMAGE_REGISTRY}/${env.ECR_REPO}"
                    // The workspace holds main only; promote needs the staging and develop commits the chart index names.
                    withCredentials([gitUsernamePassword(credentialsId: scm.userRemoteConfigs[0].credentialsId, gitToolName: 'Default')]) {
                        sh 'git fetch --quiet --no-tags origin +refs/heads/staging:refs/remotes/origin/staging +refs/heads/develop:refs/remotes/origin/develop'
                    }
                }
                withCredentials([[
                    $class: 'AmazonWebServicesCredentialsBinding',
                    credentialsId: 'aws-ecr-creds'
                ]]) {
                    sh 'python3 ci/package_chart.py promote'
                    sh 'python3 ci/package_chart.py gateway-package'
                }
                withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                    sh 'python3 ci/package_chart.py publish'
                    sh 'python3 ci/package_chart.py gateway-publish'
                }
            }
        }

        stage('main → UAT release PR (oan-helm)') {
            when { branch 'main' }
            steps {
                withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                    sh 'python3 ci/package_chart.py release-uat'
                }
            }
        }

        // Nothing reaches UAT unless every GitHub check of this commit passed, as in oan_farmer_app_service. It waits up to 30
        // minutes for running ones, here and not in the next stage, which holds the only executor of its label.
        stage('main → checks green') {
            when { branch 'main' }
            steps {
                withCredentials([usernamePassword(credentialsId: 'oan-helm-fork-token', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                    sh '''#!/usr/bin/env bash
                        set -euo pipefail
                        check=$(mktemp)
                        trap 'rm -f "$check"' EXIT
                        curl -fsSL --retry 3 -o "$check" \
                            https://raw.githubusercontent.com/Centre-for-Open-Societal-Systems/oan-helm/main/scripts/ci/require_green_checks.sh
                        bash "$check" Centre-for-Open-Societal-Systems/oan_da_app_services HEAD
                    '''
                }
            }
        }

        // Every merge to main is installed on UAT, from the branch the release pull request was opened with: only the API and its routes,
        // never the releases of the UI, which have their own repository and release. The script stops before any change when the cluster is
        // not oan-cluster, the version cannot be told to be newer than what UAT runs (the first -rc after a -staging version of
        // the same N.N.N is installed by hand), or the dry run or the database backup fails.
        // No automatic rollback: Helm cannot undo a Frappe migration. After a failed install, fix the cause and start a build of
        // main by hand (only that may upgrade a failed release).
        stage('main → UAT oan-cluster (helm)') {
            when { beforeAgent true; branch 'main' }
            // The registries' prod deploys run here: ATI allows only the Jenkins controller's address. It has one executor,
            // shared with them, and neither helm nor kubectl: both run from the images those deploys use. Never build here.
            agent { label 'ati-prod-deploy' }
            options { timeout(time: 60, unit: 'MINUTES') }
            steps {
                script {
                    env.RETRY_FAILED = currentBuild.getBuildCauses('hudson.model.Cause$UserIdCause').isEmpty() ? '0' : '1'
                }
                withCredentials([file(credentialsId: 'uat-da-app-deployer-kubeconfig', variable: 'KUBECONFIG')]) {
                    sh '''#!/usr/bin/env bash
                        set -euo pipefail
                        release="uat/oan-da-services-$IMMUTABLE_TAG"
                        rm -rf oan-helm-uat uat-tools
                        trap 'rm -rf "$WORKSPACE/oan-helm-uat" "$WORKSPACE/uat-tools"' EXIT
                        git clone --quiet --depth 1 --filter=blob:none --sparse --no-checkout --branch "$release" \
                            https://github.com/Centre-for-Open-Societal-Systems/oan-helm.git oan-helm-uat
                        cd oan-helm-uat
                        git sparse-checkout set scripts/ci environments/ati
                        git checkout --quiet "$release"

                        # Commands on PATH, not functions: oan-helm's scripts start shells of their own. Temporary files
                        # go under the workspace, the only folder the containers see.
                        mkdir -p "$WORKSPACE/uat-tools/tmp"
                        tool() {
                            {
                                echo '#!/bin/sh'
                                echo 'exec docker run --rm -i --network host -u "$(id -u):$(id -g)" -e HOME=/tmp -e KUBECONFIG=/kubeconfig -v "$KUBECONFIG:/kubeconfig:ro" -v "$WORKSPACE:$WORKSPACE" -w "$PWD" '"$2"' "$@"'
                            } > "$WORKSPACE/uat-tools/$1"
                            chmod +x "$WORKSPACE/uat-tools/$1"
                        }
                        tool helm alpine/helm:3.19.0
                        tool kubectl registry.k8s.io/kubectl:v1.31.4
                        export PATH="$WORKSPACE/uat-tools:$PATH" TMPDIR="$WORKSPACE/uat-tools/tmp"

                        bash scripts/ci/deliver_uat_app.sh da-app da-services da-services-gateway

                        # The installer waits for the Deployments only: also wait for the release's Jobs (site-config
                        # runs bench migrate), so that a failed migration fails this build.
                        jobs=$(helm get manifest da-services -n da-app \
                            | awk '/^---/{job=0} /^kind: Job$/{job=1} job && /^  name: /{print $2; job=0}')
                        [ -n "$jobs" ] || { echo "STOP: no Jobs found in release da-services"; exit 1; }
                        for job in $jobs; do
                            state=""
                            for i in $(seq 1 90); do
                                state=$(kubectl get job "$job" -n da-app \
                                    -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type} {end}' || true)
                                case "$state" in *Complete*|*Failed*) break ;; esac
                                sleep 10
                            done
                            echo "job $job: ${state:-not finished}"
                            case "$state" in *Complete*) ;; *) echo "STOP: $job did not complete; the database may be partly migrated"; exit 1 ;; esac
                        done
                    '''
                }
            }
        }
    }

    post {
        failure {
            script {
                if (env.BRANCH_NAME == 'staging') {
                    echo "da-services staging build failed. Check the stage logs above; 'helm history da-services -n da-app' on the QA cluster shows the release state."
                } else {
                    echo "da-services ${env.BRANCH_NAME} build failed. Check the stage logs above; 'helm history da-services -n da-app' on services-development (oan_dev) shows the release state."
                }
            }
        }
    }
}
