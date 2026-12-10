# Building and shipping K8s Hub (CI)

Two repositories, two jobs:

| Repository | Holds | Changed by |
|---|---|---|
| **hoango277/K8s-Hub** (this one) | code, `backend/Dockerfile`, `frontend/Dockerfile`, `Jenkinsfile` | developers |
| **[hoango277/K8s-Hub-Gitops](https://github.com/hoango277/K8s-Hub-Gitops)** | Helm chart, `environments/lab1/values.yaml`, sandbox, Argo CD apps | Jenkins (image tags) and whoever changes the deployment |

```
git push (this repo) ─► Jenkins (lab1:30081)
                          1. backend: ruff + pytest ┐ parallel
                          2. frontend: tsc + eslint ┘
                          3. kaniko: build + push ─► ghcr.io/hoango277/k8s-hub-{backend,frontend}:<sha>
                          4. clone K8s-Hub-Gitops, yq: tag = <sha>, commit + push
                                                        │
                                   Argo CD (lab1:30080) ◄┘ syncs K8s-Hub-Gitops → namespace k8s-hub
```

Jenkins never touches the cluster and never commits to this repository. Deploying, rolling back
and the one-time cluster setup (Secret, Argo CD) are described in the
[K8s-Hub-Gitops README](https://github.com/hoango277/K8s-Hub-Gitops#readme).
Design decisions: `docs/ke-hoach/ci-cd.md`.

The other folders here are not part of the product deployment: `dev-workspace/` (code-server pod
for coding inside lab1), `rca-lab/` (namespace and fast alerts for evaluating RCA),
`observability/` (Helm values of Alloy).

## Jenkins setup (one time)

1. Plugins: Kubernetes, Git, GitHub Branch Source, Credentials Binding, JUnit.
2. Credential (Manage Jenkins → Credentials), *Username with password*, ID `k8shub-cicd`:
   GitHub user + a classic token with `write:packages` (push to GHCR) and `repo` (push to
   K8s-Hub-Gitops). The Jenkinsfile reads two IDs, `REGISTRY_CREDS` and `GITOPS_CREDS`, both
   set to `k8shub-cicd`; to narrow the blast radius later, create a fine-grained token with
   `contents: write` on K8s-Hub-Gitops only and point `GITOPS_CREDS` at it. The same
   credential can be the Multibranch source's scan credential (avoids GitHub API rate limits).
3. New item → *Multibranch Pipeline* → GitHub source `hoango277/K8s-Hub`, script path
   `Jenkinsfile`. Add a GitHub webhook to `http://<jenkins>/github-webhook/` if GitHub can reach
   Jenkins; otherwise use *Scan Multibranch Pipeline Triggers* with a periodic interval.
4. Base-image cache: `kubectl apply -f deploy/jenkins/kaniko-cache-pvc.yaml` (PVC `kaniko-cache`
   in namespace `jenkins`). The build pod mounts it at `/cache`; an init container
   (`kaniko-warmer`) pulls `python:3.14-slim` and `node:22-alpine` into it once, and later builds
   read the base layers from disk instead of Docker Hub. The pod stays `Pending` without the PVC,
   so apply it before the Jenkinsfile change reaches `main`.

Only `main` builds and pushes images and bumps the tag; other branches and pull requests run the
tests only. Builds of one branch never overlap (`disableConcurrentBuilds`), so an older build
cannot overwrite the tag of a newer one.

After the first push, make the two GHCR packages public (GitHub → Packages → Package settings)
or give the cluster a pull secret (K8s-Hub-Gitops README, step 1).

## The images

| Image | Base | Notes |
|---|---|---|
| `k8s-hub-backend` | `python:3.14-slim` | `pip install -r requirements.txt -c requirements.lock`; copies `app/`, `migrations/`, `skills/`, `alembic.ini`; uid 10001 |
| `k8s-hub-frontend` | `node:22-alpine` | Next.js `output: "standalone"`; `BACKEND_URL` read at request time, so one image fits every environment; uid 1000 |

- **New Python dependency**: add it to `requirements.txt` (and `pyproject.toml`), run the tests,
  then regenerate `backend/requirements.lock` (command in its header) — CI and the image install
  from it.
- **New folder the backend reads at runtime**: add a `COPY` to `backend/Dockerfile`.
- **New setting**: add it to `backend.env` in `environments/lab1/values.yaml` (non-secret) or
  `secrets.example.env` (secret) in
  K8s-Hub-Gitops — `.env` never goes into the image.

Build and run them locally:

```bash
docker build -t k8s-hub-backend backend/ && docker build -t k8s-hub-frontend frontend/
docker network create k8shub
docker run -d --name be --network k8shub --network-alias backend \
  -e DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db -e JWT_SECRET=dev k8s-hub-backend
docker run -d --name fe --network k8shub -p 3000:3000 -e BACKEND_URL=http://backend:8000 k8s-hub-frontend
```
