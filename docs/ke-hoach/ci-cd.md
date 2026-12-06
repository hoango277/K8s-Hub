# Kế hoạch: đóng gói và CI/CD cho K8s-Hub (Docker → Jenkins → Argo CD → lab1)

*Ngày 30/11/2026. Người dùng yêu cầu: "build đồ án, viết helm, viết jenkins file, viết argocd… để viết vào luồng
CI/CD", rồi "push gitops lên `hoango277/K8s-Hub-Gitops`". Đây là **kế hoạch**; trạng thái chạy thật ghi ở
`docs/hien-trang-codebase.md` mục 5.*

## Tiến độ

| Hạng mục | Trạng thái |
|---|---|
| 1. Dockerfile backend + frontend (chạy non-root, Next.js `standalone`, khoá phiên bản phụ thuộc cho image) | **Xong** (30/11/2026) — `requirements.lock` lấy từ venv dev (resolve mới kéo `langfuse 5.x` chưa thử) |
| 2. Helm chart `charts/k8s-hub` (backend, frontend, RBAC, Job migration, ServiceMonitor) + `environments/lab1/values.yaml` | **Xong** — nằm ở repo GitOps; viết lại gọn thành bản 0.2.0 (01/12/2026): 4 template, mọi cấu hình ở `environments/lab1/values.yaml`, một `image.tag` |
| 3. `Jenkinsfile` (test → build image bằng kaniko → đẩy registry → commit tag vào repo GitOps) | **Xong** — chưa chạy trên Jenkins thật; bước đổi tag đã chạy giả lập với đúng image và lệnh |
| 4. Argo CD: `AppProject` + `Application` cho app và sandbox | **Xong** — chưa apply |
| 5. Kiểm tra cục bộ: build 2 image, chạy test trong container, chạy thử 2 container, `helm lint`/`template`, kiểm schema | **Xong** — Docker + kaniko build được, 460 test pass trên Linux, kubeconform hợp lệ hết |
| 6. Tách repo GitOps `hoango277/K8s-Hub-Gitops` (chart, values, sandbox, Argo CD) và đẩy lên GitHub | **Xong** (30/11/2026) — commit `07233e2`; bản clone ở `D:/SCHOOL/K8s-Hub-Gitops` |
| 7. Cài lên lab1 (tạo Secret, credential Jenkins, apply Argo CD) | **Xong** (người dùng, 01–02/12/2026; kiểm qua SSH 06/12) — Jenkins commit `2e3f420` (`ci: deploy k8s-hub d4919eb to lab1`); Argo CD `k8s-hub` + `k8s-hub-sandbox` Synced/Healthy; frontend NodePort 30800, backend ClusterIP 8000. Webhook RCA trỏ Service (`deploy/rca-lab/base.yaml`) đã apply 06/12/2026 |

## Hai repo

| Repo | Chứa | Ai sửa |
|---|---|---|
| `hoango277/K8s-Hub` (app) | mã, `backend/Dockerfile`, `frontend/Dockerfile`, `Jenkinsfile`, `backend/requirements.lock` | lập trình viên |
| `hoango277/K8s-Hub-Gitops` | `charts/k8s-hub/`, `environments/lab1/values.yaml`, `sandbox/sandbox.yaml`, `argocd/`, `secrets.example.env` | Jenkins (chỉ dòng `image.tag`) và người đổi cấu hình triển khai |

Vì sao tách (thay vì để chart trong `deploy/` của repo app như bản đầu):
- **Không có vòng lặp build**: commit đổi tag của CI nằm ở repo khác, nên repo app không cần `[ci skip]`.
- **Quyền hẹp hơn**: token của Jenkins chỉ ghi được repo GitOps, không sửa được mã.
- **Lịch sử triển khai sạch**: log của repo GitOps = danh sách lần triển khai, mỗi commit ghi commit app và
  build Jenkins tương ứng; quay lại = `git revert` một commit ở đó. Lịch sử repo app không lẫn commit máy.
- Argo CD chỉ cần đọc một repo nhỏ, không chứa mã.

## Luồng tổng thể (GitOps)

```
 dev push ──► GitHub hoango277/K8s-Hub
                 │ webhook / quét định kỳ
                 ▼
             Jenkins (lab1:30081, agent = pod Kubernetes)
               1. Backend: ruff + pytest   ┐ song song
               2. Frontend: tsc + eslint   ┘
               3. kaniko build + push 2 image ──► ghcr.io/hoango277/k8s-hub-{backend,frontend}
                  tag = <7 ký tự đầu của commit>      (chỉ nhánh main)
               4. clone K8s-Hub-Gitops, yq sửa image.tag trong environments/lab1/values.yaml,
                  commit "ci: deploy k8s-hub <sha> to lab1" (kèm link commit app + build) + push
                 │
                 ▼
             GitHub hoango277/K8s-Hub-Gitops
                 │
                 ▼
             Argo CD (lab1:30080) theo dõi main của repo GitOps
               PreSync: Job `alembic upgrade head`
               Sync:    Deployment backend + frontend, RBAC, Service, ServiceMonitor; app thứ hai: sandbox
               prune + selfHeal: cụm luôn khớp Git
                 │
                 ▼
             namespace k8s-hub (+ k8s-hub-sandbox) trên lab1
               frontend (NodePort 30800) ──/api/backend──► backend:8000 ──► Postgres, Prometheus, Loki,
                                                                            Tempo, Langfuse, K8s API
```

Jenkins **không bao giờ** `kubectl apply` lên cụm. Thứ duy nhất nó ghi là image vào registry và một commit
đổi tag vào repo GitOps; Argo CD là đường duy nhất thay đổi cụm.

## 1. Image (repo app)

- **Backend** (`backend/Dockerfile`): `python:3.14-slim` (đúng bản đang chạy 460 test ở máy dev), cài bằng `pip`
  từ `requirements.txt`, **kèm `requirements.lock`** làm constraints. Lock chép từ venv dev đã qua test; một
  lần resolve mới trong Linux (11/2026) kéo về `langfuse 5.x` — bản lớn chưa ai thử với Langfuse 4.38 trên lab1.
  Copy `app/`, `migrations/`, `alembic.ini` và **`skills/`** (skill mẫu nằm ở đây; Dockerfile cũ quên thư
  mục này). Chạy user 10001, không ghi `.pyc`.
- **Frontend** (`frontend/Dockerfile`): build 3 tầng, `next.config.ts` thêm `output: "standalone"` (Dockerfile cũ
  đã copy `.next/standalone` nhưng config chưa bật nên build sẽ hỏng). `BACKEND_URL` đọc lúc chạy (route
  `/api/backend/*` là server-side), nên một image dùng được cho mọi môi trường. Thêm `.dockerignore` để không
  chép `node_modules` của Windows vào image.

## 2. Helm chart (repo GitOps, `charts/k8s-hub`)

**Bản 0.2.0 (01/12/2026) — viết lại cho dễ đọc**, theo yêu cầu người dùng ("khó hiểu, nhiều cấu hình
thừa"). Nguyên tắc: một cụm, một môi trường, nên bỏ mọi núm chỉ chart dùng chung mới cần.

- **4 template**, mỗi file đọc từ trên xuống là hiểu: `backend.yaml` (ServiceAccount, ConfigMap, Secret,
  Deployment, Service, ServiceMonitor), `frontend.yaml`, `migrate-job.yaml`, `rbac.yaml`. Không còn
  `_helpers.tpl`: tên là `{{ .Release.Name }}-backend`, nhãn chỉ `app: <tên>`.
- **Một chỗ cấu hình**: `environments/lab1/values.yaml` gồm `image` (repository + một `tag` chung, Jenkins
  ghi), `frontend.nodePort`, `backend.existingSecret`/`env`/`secretEnv`, `serviceMonitor`. `values.yaml`
  của chart chỉ liệt kê khoá rỗng.
- **Bỏ**: nameOverride/fullnameOverride, imagePullSecrets (package GHCR để public), pullPolicy, số replica
  (cố định 1), nodeSelector/tolerations/affinity, podAnnotations, extraEnv, Ingress, NOTES.txt, RoleBinding
  theo namespace, núm tắt `list secrets`, núm cho xoá namespace (không bao giờ cấp), kiểm CRD của
  ServiceMonitor (bật/tắt bằng `serviceMonitor.enabled`). Tài nguyên CPU/RAM ghi thẳng trong template.
- `backend.env` render mọi giá trị thành chuỗi; danh sách viết sẵn dạng JSON (`CORS_ORIGINS:
  '["http://lab1:30800"]'`) thay vì logic đổi list sang JSON trong template.
- Thiếu `image.tag` → `required` báo "run the Jenkins job on main first" thay vì pod `ImagePullBackOff`.
- Đổi đường tag kéo theo Jenkinsfile: `yq -i '.image.tag = strenv(IMAGE_TAG)'`.

Bảng dưới là thiết kế bản 0.1 (giữ để biết lý do của từng thành phần; phần "tuỳ chọn" đã bỏ ở 0.2.0):

| Thành phần | Ghi chú |
|---|---|
| Backend Deployment | **1 replica, `strategy: Recreate`**: RCA chạy trong tiến trình và lúc khởi động backend đánh dấu run đang chạy là thất bại, nên hai pod chồng nhau khi rolling update sẽ giết run của nhau. Bộ quét RCA và kho skill cũng giữ trạng thái trong bộ nhớ |
| ConfigMap | biến không bí mật: URL Prometheus/Loki/Tempo/Langfuse theo DNS nội bộ, `LOG_FORMAT=json`, `K8S_EXECUTION_MODE`, sandbox… Đổi ConfigMap → checksum đổi → pod khởi động lại |
| Secret | **không nằm trong Git**: chart chỉ tham chiếu `existingSecret` (lab1: `k8s-hub-secrets`), tạo bằng `kubectl create secret … --from-env-file`. Thiếu tên → `helm template` báo lỗi rõ. Ngoại lệ (30/11/2026, người dùng chọn, repo GitOps private): `backend.secretEnv` giữ `LANGFUSE_SECRET_KEY` trong Git, render thành Secret riêng của chart `k8s-hub-backend-env` — không vào ConfigMap vì ClusterRole `view` và diff của Argo CD hiện rõ ConfigMap; nạp trước `existingSecret` nên khoá trong Secret tay vẫn thắng |
| Job migration | hook `pre-install,pre-upgrade` (Argo CD hiểu là PreSync), chạy `alembic upgrade head` trước khi pod mới lên |
| ServiceAccount `k8s-hub-backend` | đúng tên mà `sandbox/sandbox.yaml` đã cấp quyền `pods/exec` |
| RBAC đọc | ClusterRole `view` có sẵn (không có Secret) + ClusterRole bổ sung: nodes, PV, StorageClass, IngressClass, RBAC, CRD, metrics. Tuỳ chọn `secretMetadata`: quyền `list secrets` cho RCA đọc metadata — RBAC không giới hạn được chỉ metadata, giới hạn nằm ở mã (`list_secret_metadata`) |
| RBAC ghi | chỉ khi `K8S_EXECUTION_MODE` khác `read_only`: sửa workload/service/configmap/job/HPA/ingress… để chạy thay đổi đã duyệt (và dry-run phía server, vốn cần đúng quyền ghi). `writeNamespaces` rỗng = toàn cụm, có danh sách = RoleBinding từng namespace. Xoá namespace tắt mặc định |
| Frontend Deployment + Service NodePort 30800 | các NodePort đã dùng trên lab1: 30080/30081/30090/30093/30200/30300/30317/30318/30400/30432/30808/30830/30880/31100/31245 |
| ServiceMonitor | chỉ render khi cụm có CRD `monitoring.coreos.com/v1`; nhãn `release: kps` để kube-prometheus-stack nhận |
| Ingress | tuỳ chọn, tắt mặc định (lab1 dùng NodePort) |

## 3. Jenkinsfile (repo app)

- Agent là **pod Kubernetes** (plugin Kubernetes của Jenkins) với các container: `python:3.14-slim`, `node:22-alpine`,
  2 × `kaniko` (build image không cần Docker daemon, không cần privileged; mỗi image một container để build song
  song), `mikefarah/yq`, `alpine/git`.
- Kaniko: Google lưu trữ (archive) dự án tháng 6/2025, image `gcr.io/kaniko-project/executor` không còn cập
  nhật nhưng vẫn kéo được; Chainguard và cộng đồng (`osscontainertools/kaniko`) đang duy trì fork. Image để ở
  hai dòng `image:` để đổi sang fork mà không sửa pipeline.
- Credential Jenkins: hai biến `REGISTRY_CREDS` (đẩy image lên GHCR) và `GITOPS_CREDS` (push repo GitOps).
  Người dùng chọn dùng **một** token GitHub `k8shub-cicd` cho cả hai (30/11/2026) — đơn giản cho môi trường
  lab; muốn thu hẹp thì đổi `GITOPS_CREDS` sang fine-grained token chỉ ghi repo GitOps, không sửa stage.
- Chỉ nhánh `main` build/đẩy image và đổi tag; nhánh khác (`hoa`, PR) chỉ chạy test. `disableConcurrentBuilds`
  để build cũ không ghi đè tag của build mới; push lỗi do có commit chen giữa thì `pull --rebase` thử lại một lần.

## 4. Argo CD (repo GitOps, `argocd/`)

- `project.yaml`: AppProject `k8s-hub` chỉ cho **repo GitOps**, đích `k8s-hub` + `k8s-hub-sandbox`, tài nguyên cấp
  cụm chỉ `ClusterRole`, `ClusterRoleBinding`, `Namespace`.
- `k8s-hub.yaml`: Helm từ `charts/k8s-hub` với `../../environments/lab1/values.yaml` (Argo CD chấp nhận đường dẫn
  tương đối miễn còn trong repo), `automated: prune + selfHeal`, `CreateNamespace=true`, retry có backoff.
- `k8s-hub-sandbox.yaml`: đồng bộ `sandbox/sandbox.yaml`, để cụm dựng lại có sandbox mà không phải apply tay.

## 5. Kiểm tra (không cần cụm)

Build cả hai image bằng Docker Desktop **và** bằng kaniko với đúng cờ của Jenkinsfile; chạy ruff + pytest **trong**
`python:3.14-slim` như stage của Jenkins; chạy thử hai container nối nhau (health backend, trang login, proxy
`/api/backend/health`); `helm lint`, `helm template` với values lab1 (cả đường dẫn tương đối như Argo CD dùng);
kiểm schema manifest bằng kubeconform (kể cả CRD của Argo CD và Prometheus Operator); parse Jenkinsfile bằng
Groovy; giả lập bước đổi tag với `alpine/git` + `yq` trên bản sao repo GitOps.

## 6. Cài lên lab1 (việc của người dùng, hướng dẫn trong README repo GitOps + `deploy/README.md`)

1. Sửa kubeconfig (CA của cụm đã đổi) và dòng `lab1` trong file hosts.
2. Tạo namespace `k8s-hub` + Secret `k8s-hub-secrets` (CSDL riêng cho bản chạy trên cụm).
3. Jenkins: credential `k8shub-cicd`, job Multibranch trỏ vào repo app, quét định kỳ (GitHub khó gọi tới lab1).
4. `kubectl apply -f argocd/` của repo GitOps (thêm credential repo vào Argo CD nếu repo private).
5. Sau khi backend chạy thành pod: đổi URL webhook trong `deploy/rca-lab/base.yaml` sang
   `http://k8s-hub-backend.k8s-hub.svc:8000/api/v1/rca/alerts` (bỏ phụ thuộc IP máy dev) — **đã làm**, apply 06/12/2026.

## Không làm

- Lưu Secret trong Git (kể cả mã hoá) — cụm chưa có Sealed Secrets/External Secrets; thêm sau nếu cần.
- Jenkins deploy thẳng bằng `kubectl`/`helm upgrade` — trái GitOps, và Jenkins sẽ cần quyền admin cụm.
- Nhiều replica backend — cần worker/hàng đợi cho RCA trước (rủi ro 00 trong báo cáo hiện trạng).
- Giữ bản sao chart/manifest trong repo app — hai bản sẽ lệch nhau.
