// K8s Hub — CI pipeline (Jenkins on lab1, http://lab1:30081).
//
//   test (backend ∥ frontend) → build + push 2 images (kaniko) → write the new
//   tag into environments/lab1/values.yaml of the GitOps repository
//   (hoango277/K8s-Hub-Gitops) → git push there → Argo CD deploys
//
// Jenkins never runs kubectl/helm against the cluster: its only outputs are
// images in the registry and a commit in the GitOps repository. Argo CD is the
// one path that changes the cluster, so the deploy history IS that
// repository's history and a rollback is `git revert` of a tag commit there.
// This repository holds code only, so CI commits never land here (no build
// loop, no "[ci skip]"). Plan and reasons: docs/ke-hoach/ci-cd.md.
//
// Needs: Kubernetes, Git, Credentials Binding, JUnit plugins. Credentials
// (Username with password, IDs set in `environment` below):
//   REGISTRY_CREDS — username + token allowed to push images (GHCR: write:packages)
//   GITOPS_CREDS   — username + token allowed to push to K8s-Hub-Gitops
// On lab1 both point at one GitHub token (`k8shub-cicd`). Two IDs are kept so
// the GitOps push can move to a token scoped to that one repository without
// touching the stages.
// Only DEPLOY_BRANCH builds/pushes images and bumps the tag; other branches
// and pull requests run the tests only.

pipeline {
  agent {
    kubernetes {
      // One pod per build, deleted afterwards. Every container idles on
      // `cat` (tty) until a stage runs commands in it; they share the
      // workspace. kaniko builds images without a Docker daemon and without
      // privileged mode — one container per image so the two builds can run
      // in parallel (kaniko unpacks the base image into its own filesystem).
      // Google archived kaniko in 06/2025; the image below still works but is
      // frozen. To move to a maintained fork (chainguard-dev/kaniko,
      // osscontainertools/kaniko), change the `image:` lines only.
      //
      // Base-image cache: the init container kaniko-warmer puts the base images
      // of both Dockerfiles into the PVC kaniko-cache (deploy/jenkins/
      // kaniko-cache-pvc.yaml), skipping those already there; the executors
      // read them with --cache-dir=/cache instead of pulling from Docker Hub.
      // Keep its --image list in step with the FROM lines (a missing one is
      // simply pulled as before). Layer caching stays in the registry.
      yaml '''
apiVersion: v1
kind: Pod
spec:
  automountServiceAccountToken: false
  volumes:
    - name: kaniko-cache
      persistentVolumeClaim:
        claimName: kaniko-cache
  initContainers:
    - name: kaniko-warmer
      image: gcr.io/kaniko-project/warmer:v1.23.2
      args: [--cache-dir=/cache, --image=python:3.14-slim, --image=node:22-alpine]
      volumeMounts:
        - { name: kaniko-cache, mountPath: /cache }
      resources:
        requests: { cpu: 50m, memory: 128Mi }
        limits: { cpu: 500m, memory: 512Mi }
  containers:
    - name: python
      image: python:3.14-slim
      command: [cat]
      tty: true
      resources:
        requests: { cpu: 100m, memory: 512Mi }
        limits: { cpu: "1", memory: 1536Mi }
    - name: node
      image: node:22-alpine
      command: [cat]
      tty: true
      resources:
        requests: { cpu: 100m, memory: 512Mi }
        limits: { cpu: "1", memory: 2Gi }
    - name: kaniko-backend
      image: gcr.io/kaniko-project/executor:v1.23.2-debug
      command: [/busybox/cat]
      tty: true
      volumeMounts:
        - { name: kaniko-cache, mountPath: /cache }
      resources:
        requests: { cpu: 100m, memory: 512Mi }
        limits: { cpu: "1", memory: 2Gi }
    - name: kaniko-frontend
      image: gcr.io/kaniko-project/executor:v1.23.2-debug
      command: [/busybox/cat]
      tty: true
      volumeMounts:
        - { name: kaniko-cache, mountPath: /cache }
      resources:
        requests: { cpu: 100m, memory: 1Gi }
        limits: { cpu: "2", memory: 3Gi }
    - name: yq
      image: mikefarah/yq:4.44.3
      command: [cat]
      tty: true
      # The image runs as uid 1000, but the git container (root) has just
      # cloned the GitOps repo; root can edit its files in place.
      securityContext: { runAsUser: 0 }
    - name: git
      image: alpine/git:v2.47.2
      command: [cat]
      tty: true
'''
    }
  }

  options {
    // Builds of one branch run in commit order, so an older build can never
    // overwrite the tag a newer one already wrote.
    disableConcurrentBuilds()
    timeout(time: 45, unit: 'MINUTES')
    buildDiscarder(logRotator(numToKeepStr: '30'))
  }

  environment {
    REGISTRY      = 'ghcr.io'
    IMAGE_PREFIX  = 'ghcr.io/hoango277'
    // GHCR links a package to its repository through this image label.
    SOURCE_URL    = 'https://github.com/hoango277/K8s-Hub'
    DEPLOY_BRANCH = 'main'
    // Where the deployment lives: Argo CD watches GITOPS_BRANCH of this repo.
    GITOPS_REPO   = 'github.com/hoango277/K8s-Hub-Gitops.git'
    GITOPS_BRANCH = 'main'
    VALUES_FILE   = 'environments/lab1/values.yaml'
    // Jenkins credential IDs (Manage Jenkins → Credentials).
    REGISTRY_CREDS = 'k8shub-cicd'
    GITOPS_CREDS   = 'k8shub-cicd'
    PYTHONUTF8    = '1'
  }

  stages {
    stage('Prepare') {
      steps {
        script {
          env.IMAGE_TAG = env.GIT_COMMIT.take(7)
          currentBuild.description = "${env.IMAGE_TAG}${isDeployBranch() ? ' → lab1' : ' (tests only)'}"
        }
      }
    }

    stage('Test') {
      parallel {
        stage('Backend') {
          steps {
            container('python') {
              dir('backend') {
                // requirements.lock pins what was tested (see its header).
                // The contract test also reads ../frontend/src/types/events.ts,
                // which is why the whole repository is checked out.
                sh '''
                  pip install --quiet --disable-pip-version-check --root-user-action=ignore \
                    -r requirements-dev.txt -c requirements.lock
                  ruff check app/
                  python -m pytest -q -p no:cacheprovider --junitxml=../reports/backend-junit.xml
                '''
              }
            }
          }
        }
        stage('Frontend') {
          steps {
            container('node') {
              dir('frontend') {
                // `next build` runs inside the image build below; tsc and
                // eslint here fail faster and with clearer messages.
                sh '''
                  npm ci --no-audit --no-fund
                  npm run typecheck
                  npx eslint src
                '''
              }
            }
          }
        }
      }
    }

    stage('Build & push images') {
      when { expression { isDeployBranch() } }
      steps {
        withCredentials([usernamePassword(credentialsId: env.REGISTRY_CREDS,
                                          usernameVariable: 'REG_USER',
                                          passwordVariable: 'REG_PASS')]) {
          script {
            parallel(
              backend: { kaniko('kaniko-backend', 'backend') },
              frontend: { kaniko('kaniko-frontend', 'frontend') }
            )
          }
        }
      }
    }

    stage('Deploy: update image tag in GitOps repo') {
      when { expression { isDeployBranch() } }
      steps {
        withCredentials([usernamePassword(credentialsId: env.GITOPS_CREDS,
                                          usernameVariable: 'GIT_USER',
                                          passwordVariable: 'GIT_TOKEN')]) {
          // A fresh shallow clone of the GitOps repo inside the workspace:
          // always the tip of its main, whatever was pushed there meanwhile.
          container('git') {
            sh '''
              rm -rf gitops
              git clone --quiet --depth 1 --branch "$GITOPS_BRANCH" \
                "https://${GIT_USER}:${GIT_TOKEN}@${GITOPS_REPO}" gitops
              git config --global --add safe.directory "$WORKSPACE/gitops"
            '''
          }
          container('yq') {
            sh '''
              # One tag for both images (chart 0.2.0: image.repository + image.tag).
              yq -i '.image.tag = strenv(IMAGE_TAG)' "gitops/$VALUES_FILE"
            '''
          }
          container('git') {
            dir('gitops') {
              sh '''
                if git diff --quiet -- "$VALUES_FILE"; then
                  echo "$VALUES_FILE already at $IMAGE_TAG"
                  exit 0
                fi
                # The message links back to the app commit and the build, so
                # the GitOps history says what each deploy contained.
                printf 'ci: deploy k8s-hub %s to lab1\\n\\nSource: %s/commit/%s\\nBuild: %s\\n' \
                  "$IMAGE_TAG" "$SOURCE_URL" "$GIT_COMMIT" "$BUILD_URL" \
                  | git -c user.name="k8s-hub-ci" -c user.email="jenkins@k8s-hub.invalid" \
                      commit --quiet -F - -- "$VALUES_FILE"
                # One retry if someone pushed in between; a second failure
                # fails the build loudly rather than deploying something stale.
                git push --quiet origin "HEAD:$GITOPS_BRANCH" || {
                  git pull --quiet --rebase origin "$GITOPS_BRANCH"
                  git push --quiet origin "HEAD:$GITOPS_BRANCH"
                }
                echo "Pushed $IMAGE_TAG to the GitOps repo — Argo CD (application k8s-hub) will sync it."
              '''
            }
          }
        }
      }
    }
  }

  post {
    always {
      junit allowEmptyResults: true, testResults: 'reports/*.xml'
    }
  }
}

// main in a Multibranch job (BRANCH_NAME), or origin/main in a plain Pipeline
// job (GIT_BRANCH). Pull requests never deploy.
def isDeployBranch() {
  if (env.CHANGE_ID) {
    return false
  }
  def branch = (env.BRANCH_NAME ?: env.GIT_BRANCH ?: '').toString()
  return branch == env.DEPLOY_BRANCH || branch == "origin/${env.DEPLOY_BRANCH}".toString()
}

// Build one image with kaniko and push it under the commit's short sha.
// The registry login is written inside the container from the bound
// credentials — single quotes keep the token out of Groovy string
// interpolation (and out of the build log). The kaniko debug image has no
// /bin/sh, only busybox: hence `shell:` and the shebang on the first line.
def kaniko(String containerName, String component) {
  container(name: containerName, shell: '/busybox/sh') {
    withEnv(["COMPONENT=${component}"]) {
      sh '''#!/busybox/sh
        set -e
        mkdir -p /kaniko/.docker
        AUTH=$(printf '%s:%s' "$REG_USER" "$REG_PASS" | base64 | tr -d '\\n')
        printf '{"auths":{"%s":{"auth":"%s"}}}' "$REGISTRY" "$AUTH" > /kaniko/.docker/config.json
        /kaniko/executor \
          --context "dir://$WORKSPACE/$COMPONENT" \
          --dockerfile "$WORKSPACE/$COMPONENT/Dockerfile" \
          --destination "$IMAGE_PREFIX/k8s-hub-$COMPONENT:$IMAGE_TAG" \
          --cache=true \
          --cache-repo "$IMAGE_PREFIX/k8s-hub-cache" \
          --cache-dir=/cache \
          --label "org.opencontainers.image.source=$SOURCE_URL" \
          --label "org.opencontainers.image.revision=$GIT_COMMIT" \
          --snapshot-mode=redo \
          --use-new-run
      '''
    }
  }
}
