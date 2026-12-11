# K8s Hub

Nền tảng hỗ trợ vận hành Kubernetes bằng AI: ra lệnh bằng ngôn ngữ tự nhiên, phân tích nguyên nhân gốc (RCA), và chạy runbook thông qua cơ chế skill.

## Use case

| Use case | Backend | Frontend |
|---|---|---|
| **K8s command through NL** | [nl_command/](backend/app/modules/nl_command/) | [chat/](frontend/src/app/(app)/chat/) |
| **RCA** | [rca/](backend/app/modules/rca/) | [rca/](frontend/src/app/(app)/rca/) |
| **Skills** | [skills/](backend/app/modules/skills/) | [skills/](frontend/src/app/(app)/skills/) |
| **Observability (của LLM)** | [observability/](backend/app/modules/observability/) — gửi trace lên Langfuse | giao diện Langfuse (không có trang riêng trong app) |

### Ba lớp observability

| Lớp | Giám sát gì | Công cụ | Vị trí |
|---|---|---|---|
| **A** *(use case)* | LLM/agent: prompt, token, cost, tool call, độ trễ từng bước | Langfuse | [modules/observability/](backend/app/modules/observability/) |
| **B** | Cụm K8s **đích** — nguồn evidence cho RCA | Prometheus, Loki *(chỉ đọc)* | [integrations/](backend/app/integrations/), [rca/detectors/](backend/app/modules/rca/detectors/) |
| **C** | Chính app K8s-Hub có sống/nhanh không | Prometheus scrape `/metrics`, logs → Loki | [core/telemetry.py](backend/app/core/telemetry.py) |

B và C dùng chung công cụ nhưng ngược chiều: B **đọc** cụm của người khác, C **ghi** số liệu của mình. Langfuse chỉ biết LLM *định* làm gì — phần *thực sự đã đổi gì trên cụm* nằm ở bảng `approvals` (kế hoạch, diff, người duyệt, kết quả, hoàn tác), xem ở trang Approvals.

## RCA: ba tầng

1. **Dịch vụ nào lỗi** — Multi-source BARO (BARO: Pham, Ha, Zhang, FSE 2024; bản nhiều nguồn trong RCAEval,
   WWW 2025), chạy bằng mã của tác giả (`fse-baro`, `RCAEval`) trên metrics (Prometheus) và log (Loki).
2. **Chuyện gì xảy ra trong Kubernetes** — đồ thị sự kiện kiểu Groot (ASE 2021). Luật nhân quả do nhóm viết, phát
   triển dựa trên tài liệu chính thức của Kubernetes (probe, resource limit, lập lịch, eviction, rollout, Service và
   endpoint), tài liệu Argo CD và Helm, và cách Groot nối lỗi lan theo lời gọi giữa các dịch vụ. Khi không biết một
   workload gọi ai, thay đổi gần nhất của workload bên cạnh là nghi phạm yếu (thay đổi là nguyên nhân thường gặp nhất,
   như Groot coi hoạt động của lập trình viên).
3. **Kiểm chứng và báo cáo** — LLM đọc thêm log, trace qua công cụ trong ngân sách cố định, chọn bản sửa trong danh
   sách ứng viên.

Kế hoạch: [docs/ke-hoach/rca-baro.md](docs/ke-hoach/rca-baro.md).

## Stack

**Backend** — FastAPI · LangGraph · Groq + Google Gemini · MCP · PostgreSQL + pgvector · Redis · kubernetes-asyncio · Langfuse

**OpenRouter** — thêm key ở Settings → API keys, rồi chọn `openrouter` và
`openai/gpt-6-luna` trong chat để hỏi về pod/logs bằng ngôn ngữ tự nhiên.
Dùng lại tools và luồng phê duyệt hiện có. Hướng dẫn cấu hình, giới hạn giá và
kiểm thử: [OpenRouter](docs/ke-hoach/openrouter.md).

**Frontend** — Next.js 15 · TypeScript · Tailwind v4 · shadcn/ui · assistant-ui · TanStack Query · Zustand

## Chạy local

Hạ tầng (PostgreSQL, Redis, Langfuse, Prometheus, Loki) chạy sẵn trên cụm
Kubernetes `lab1`, không dựng bằng Docker ở máy phát triển. Chỉ cần trỏ đúng địa
chỉ trong `backend/.env` — xem `backend/.env.example` để biết những khoá cần điền.

```bash
# 1. Backend
cd backend
python -m venv .venv && source .venv/Scripts/activate   # Windows Git Bash
pip install -r requirements-dev.txt
cp .env.example .env            # rồi sửa DATABASE_URL, khoá LLM, LANGFUSE_*
alembic upgrade head
PYTHONUTF8=1 uvicorn app.main:app --reload

# 2. Frontend
cd frontend
npm install
cp .env.local.example .env.local
npm run dev
```

`PYTHONUTF8=1` là bắt buộc trên Windows: console dùng cp1252 nên log tiếng Việt
sẽ ném `UnicodeEncodeError` và che mất lỗi thật.

| Service | URL |
|---|---|
| Frontend | http://localhost:3000 |
| Backend docs | http://localhost:8000/docs |
| Langfuse, Prometheus, Loki | trên cụm `lab1`, địa chỉ đặt trong `backend/.env` |

## Triển khai lên cụm (CI/CD)

GitOps, hai repo: repo này chứa mã, Dockerfile và [Jenkinsfile](Jenkinsfile); trạng thái triển khai (Helm chart, values theo môi trường, Argo CD) nằm ở [K8s-Hub-Gitops](https://github.com/hoango277/K8s-Hub-Gitops). Jenkins test → build image bằng kaniko → commit tag mới vào repo GitOps → Argo CD đồng bộ lên namespace `k8s-hub`. Hướng dẫn: [deploy/README.md](deploy/README.md).

## Nguyên tắc an toàn

Mọi hành động thay đổi cluster đi qua pipeline:

```
NL → intent → plan → dry-run/diff → approval gate → execute → verify → audit
```

Chế độ thực thi cấu hình qua `K8S_EXECUTION_MODE`: `read_only` | `require_approval` | `auto`.
