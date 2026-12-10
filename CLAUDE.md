# K8s Hub

Nền tảng vận hành Kubernetes có AI hỗ trợ. Backend FastAPI + LangGraph, frontend
Next.js. Xem `README.md` để biết kiến trúc dự kiến, nhưng nhớ rằng README mô tả
**kế hoạch** — phần lớn kho mã hiện vẫn là file khung chỉ có docstring kèm `TODO`.

## Quy tắc thường trực: đọc `docs/` trước, kế hoạch nằm trong `docs/ke-hoach/`

**Đầu mỗi phiên làm việc, đọc `docs/README.md` trước** rồi tới `docs/hien-trang-codebase.md` và kế
hoạch liên quan trong `docs/ke-hoach/`. Chỉ đọc mã sau đó, để kiểm chứng và đi vào chi tiết.

**Mọi kế hoạch phải nằm trong `docs/ke-hoach/<chu-de>.md`**, kể cả kế hoạch viết ở chế độ plan (file
trong `~/.claude/plans/` không nằm trong kho, phiên sau và người khác không thấy). Chép vào `docs/`
ngay khi kế hoạch được duyệt. Mỗi file kế hoạch có bảng "Tiến độ" ở đầu; xong một giai đoạn thì cập
nhật bảng đó cùng lúc với báo cáo hiện trạng. Thêm file mới vào bảng trong `docs/README.md`.

Kế hoạch ghi điều *định làm*; báo cáo hiện trạng ghi điều *đã chạy được*. Hai thứ không thay nhau.

## Quy tắc thường trực: cập nhật báo cáo hiện trạng

**Mỗi khi thay đổi mã nguồn, cập nhật luôn `docs/hien-trang-codebase.md` cho khớp.**

Không đợi được nhắc. Áp dụng cho: viết module mới, vá lỗi, nối một tích hợp,
thêm hoặc bớt phụ thuộc, biến một file khung thành mã thật. Làm xong phần việc
chính thì cập nhật báo cáo ngay trong cùng lượt, rồi nói ngắn gọn đã sửa mục nào.

Vì sao quan trọng: kho này có rất nhiều file khung rỗng và README thì nói về kế
hoạch, nên `docs/hien-trang-codebase.md` là tài liệu duy nhất nói đúng những gì
thực sự chạy được. Một bản lạc hậu còn tệ hơn không có, vì người đọc sẽ tin nó.

Skill `cap-nhat-hien-trang` mô tả quy trình quét lại kho mã và bố cục bảy mục của
báo cáo. Dùng nó khi cập nhật.

## Môi trường phát triển

```bash
# Backend — Python nằm trong venv, KHÔNG phải `python` trên PATH
cd backend && PYTHONUTF8=1 .venv/Scripts/python.exe -m uvicorn app.main:app --reload
cd backend && PYTHONUTF8=1 .venv/Scripts/python.exe -m pytest -q
cd backend && .venv/Scripts/python.exe -m ruff check app/

# Frontend
cd frontend && npm run dev
cd frontend && npm run typecheck
```

Cài lại phụ thuộc: `pip install -r backend/requirements-dev.txt`. Máy không có
`uv` dù README có nhắc tới.

## Triển khai: GitOps, không `kubectl apply` tay

**Hai repo**: repo này chỉ chứa mã + Dockerfile + `Jenkinsfile`; mọi thứ triển khai
(Helm chart, `environments/lab1/values.yaml`, sandbox, Argo CD) nằm ở
**`hoango277/K8s-Hub-Gitops`** (bản clone cạnh repo này: `D:/SCHOOL/K8s-Hub-Gitops`).
Hướng dẫn `deploy/README.md` + README của repo GitOps, lý do `docs/ke-hoach/ci-cd.md`.
Jenkins test → build image bằng kaniko → commit tag mới vào repo GitOps;
**Argo CD là đường duy nhất thay đổi namespace `k8s-hub`** (selfHeal xoá sửa tay).
Đừng chép chart/manifest triển khai trở lại repo này — hai bản sẽ lệch nhau.

- Secret của app **không bao giờ vào Git**: chart chỉ trỏ `existingSecret`; khoá mới
  thì thêm vào `secrets.example.env` của repo GitOps. **Ngoại lệ duy nhất** (người dùng
  quyết định 30/11/2026, repo GitOps đã chuyển private): `LANGFUSE_SECRET_KEY` nằm ở
  `backend.secretEnv` trong `environments/lab1/values.yaml`, chart render thành Secret
  `k8s-hub-backend-env` (không bao giờ ConfigMap). Repo mà public lại thì xoay khoá trước.
- Thêm/nâng phụ thuộc Python: sửa `requirements.txt` (+ `pyproject.toml`), chạy test,
  rồi **sinh lại `backend/requirements.lock`** — image và CI cài theo file đó.
- Backend giữ **1 replica, `Recreate`** (RCA chạy trong tiến trình). Thêm thư mục mà
  backend đọc lúc chạy thì nhớ `COPY` trong `backend/Dockerfile` (từng quên `skills/`).
- Biến môi trường mới của backend: thêm vào `backend.env` trong
  `environments/lab1/values.yaml` của repo GitOps (không bí mật; file cấu hình duy nhất)
  hoặc `secrets.example.env` (bí mật) — `.env` không có trong image.

## Ba cái bẫy hay mất thời gian

- **`PYTHONUTF8=1` là bắt buộc.** Console Windows dùng cp1252, log tiếng Việt sẽ
  ném `UnicodeEncodeError` và che mất lỗi thật.
- **`git` báo "dubious ownership"** vì kho được tạo từ một tài khoản Windows khác.
  Dùng `find` thay `git ls-files`, hoặc `git -c safe.directory=D:/SCHOOL/K8s-Hub`.
- **Hạ tầng nằm trên cụm Kubernetes `lab1`**, không phải localhost và không dựng
  bằng Docker ở máy phát triển. `.env` trỏ Postgres tới `lab1:30432`. Kho không
  có `docker-compose.yml` — đừng gợi ý `docker compose up`.

## Quy chuẩn giao diện (UI/UX)

**Mọi trang phải đẹp và theo đúng các quy chuẩn dưới đây** — kể cả trang chưa có
tính năng. Đối chiếu danh sách này trước khi coi một trang là xong.

**Hệ thống thiết kế**
- Chỉ dùng token màu trong `src/app/globals.css` (`var(--primary)`,
  `var(--muted-foreground)`, `var(--destructive)`...). Không viết mã màu cứng —
  token là thứ giữ cho chế độ sáng/tối khớp nhau.
- **Hệ màu theo Groq** (người dùng chọn 10/11/2026; quy tắc + nguồn tra cứu:
  `docs/ke-hoach/he-mau-giao-dien.md`). **Tương phản cao như console.groq.com**: chữ
  gần đen `--foreground` trên nền gần trắng (`--canvas`), thẻ trắng `--card` + đường kẻ
  mảnh thay bóng đổ, chữ phụ `--muted-foreground` ≈ 7:1; viền thứ gõ/bấm được (ô nhập,
  ô chọn, nút viền, chip) dùng `--input` đậm hơn `--border`. Nền giấy be + chữ nâu của
  groq.com đã thử và bị chê "khó nhìn" — đừng quay lại tông nhạt. **Một màu nhấn cam**
  (`--primary` nút, `--brand` chữ/icon/dải)
  chỉ cho nút chính, thứ đang chọn, focus, kết luận chính — 3–5 chỗ mỗi màn hình.
  **Không dùng xanh dương làm màu chủ đạo** (đã thử, bị từ chối). Màu trạng thái chỉ
  khi có nghĩa và khác cam: ô-liu `--success`, mù tạt `--warning`, đỏ thẫm
  `--destructive`; thông tin thụ động để trung tính. Màu nằm trên dấu nhỏ (icon, badge,
  dải trái), không tô cả thẻ theo loại. Badge 5 tone: `neutral`, `accent` (viền cam),
  `success`, `warning`, `danger`. Nhãn nhỏ phía trên khối dùng tiện ích `eyebrow`.
- Dùng lại component có sẵn trong `src/components/ui/` trước khi viết mới:
  `button`, `badge`, `page-header`, `empty-state`, `spinner`, `confirm-dialog`,
  `select`, `chip-group` (bộ lọc một lựa chọn), `back-link` (link quay lại).
  Không tự viết lại chuỗi class cho nút — dùng `Button`; link trông như nút dùng
  `buttonVariants(...)`.
- Font như console.groq.com: **Inter** cho chữ giao diện, **Space Grotesk** cho tiêu đề
  (`h1`–`h3` tự nhận, hoặc lớp `font-display`) và nhãn `eyebrow`, JetBrains Mono cho
  mã/tên tài nguyên (`next/font` trong `src/app/layout.tsx`, cả ba có bộ ký tự tiếng Việt).
- Khoảng cách theo thang 4px của Tailwind; bo góc: **nút và chip bo tròn hẳn kiểu
  viên thuốc** (`rounded-full`, như groq.com — đổi 10/11/2026), ô nhập/ô chọn
  `rounded-md`/`rounded-lg`, khối `rounded-lg`. Nội dung trang giới hạn `max-w-*`
  và căn giữa, không trải hết màn hình rộng.
- Mỗi trang mở đầu bằng `PageHeader`: tiêu đề, một câu mô tả trang dùng để làm
  gì, và nút hành động chính (nếu có) ở góc phải.

**Đủ bốn trạng thái** cho mọi vùng hiển thị dữ liệu: đang tải (skeleton hoặc
spinner, không để trắng), lỗi (nói rõ chuyện gì và làm gì tiếp), trống (giải
thích và chỉ đường, không chỉ ghi "không có dữ liệu"), có dữ liệu. Trang chưa
làm tính năng dùng `EmptyState` mô tả trang sẽ làm gì — không được `return null`.

**Form**
- Mọi ô nhập có `<label>` gắn `htmlFor`; placeholder không thay được nhãn.
- Kiểm tra phía client những gì backend sẽ từ chối (độ dài, định dạng) và báo
  lỗi ngay dưới đúng ô đó; lỗi từ máy chủ hiện gần nút gửi.
- Nút gửi hiện trạng thái đang xử lý và bị khoá trong lúc chờ, để không gửi đôi.

**Thao tác**
- Hành động phá huỷ hoặc khó đảo ngược (xoá, khoá tài khoản, đổi quyền) phải
  qua `ConfirmDialog` với `destructive`. Không dùng `window.confirm()`/`alert()`.
- Không dùng `<select>` gốc của trình duyệt — dùng `ui/select.tsx` (Radix).
- Sau mỗi thao tác phải có phản hồi thấy được (thông báo, đổi trạng thái tại chỗ).
- Ẩn hẳn những gì vai trò hiện tại không được dùng, thay vì để người dùng bấm
  vào rồi nhận lỗi 403.

**Truy cập (a11y)**
- Làm được mọi việc bằng bàn phím; `focus-visible` phải thấy rõ.
- Nút chỉ có icon phải có `aria-label`; icon trang trí có `aria-hidden`.
- Vùng bấm tối thiểu ~32px; chữ đủ tương phản trên cả nền sáng lẫn tối.
- Mọi hiệu ứng chuyển động phải tắt khi bật `prefers-reduced-motion`.

**Giọng văn giao diện**: ngắn, nói điều người dùng cần làm. Thông báo lỗi không
lộ chi tiết kỹ thuật thừa.

## Ngôn ngữ: TOÀN BỘ bằng tiếng Anh

**Mọi thứ trong mã nguồn và mọi thứ người dùng nhìn thấy đều viết bằng tiếng Anh**
(áp dụng từ 25/09/2026):

- Giao diện: nhãn, nút, tiêu đề trang, thông báo, trạng thái trống, `aria-label`,
  `metadata.title`, định dạng ngày giờ (`date-fns` dùng locale mặc định `en-US`).
- Backend: `detail` của `HTTPException`, `message` của sự kiện lỗi SSE, thông báo
  của exception, mô tả trường (`Field(description=...)`) — những thứ này hiện ra
  trên giao diện — và cả log.
- Trợ lý AI: lời nhắc hệ thống, mô tả công cụ và kết quả công cụ bằng tiếng Anh.
  Riêng **câu trả lời** của trợ lý thì theo ngôn ngữ người dùng hỏi — hỏi tiếng
  Việt trả lời tiếng Việt, hỏi tiếng Anh trả lời tiếng Anh.
- Mã: comment, docstring, tên biến/hàm/lớp, tên test — ở cả backend, frontend và
  test. Không đặt tên kiểu `tro_ly`, `dangChay`; dùng `assistant`, `isStreaming`.

Còn giữ tiếng Việt: tài liệu viết cho người dùng (`CLAUDE.md` này,
`docs/hien-trang-codebase.md`, skill `cap-nhat-hien-trang`) và tên ràng buộc CSDL
đã nằm trong migration (ví dụ `role_hop_le`) — đổi chúng cần migration riêng.

## Tài khoản và phân quyền

Ba vai trò: `admin` (toàn quyền), `engineer` (sau này thêm/sửa/xoá skill, runbook),
`user` (hỏi đáp, chạy skill có sẵn — không thêm sửa xoá).

- **Admin có MỌI quyền.** Admin luôn qua mọi kiểm tra vai trò: `has_role` trong
  `app/api/deps.py` (backend) và `hasRole` trong `src/lib/roles.ts` (frontend,
  cho sidebar và `RoleGate`). Endpoint mới chỉ cần ghi vai trò thấp nhất được
  phép, ví dụ `require_role("engineer")`, không cần liệt kê thêm `"admin"`. Đừng
  so vai trò bằng `==`/`includes` trực tiếp — sẽ khoá mất admin.
- **Tài khoản chỉ KHOÁ, không XOÁ.** Không thêm `DELETE /users/{id}` hay nút xoá.
  Xoá sẽ kéo theo toàn bộ lịch sử hội thoại (ON DELETE CASCADE) và không đảo
  ngược được; khoá (`is_active=false`) thì mở lại được.
- Admin quản lý tài khoản: tạo, sửa tên, đổi vai trò, khoá/mở khoá, đặt lại mật
  khẩu. Hai thao tác bị chặn có chủ ý: tự hạ quyền/tự khoá chính mình, và làm
  mất admin đang hoạt động cuối cùng.
- Mọi vai trò tự sửa được tên hiển thị (`PATCH /auth/me`, trang My account) và tự
  đổi mật khẩu. Schema tự sửa chỉ nhận `display_name` (`extra="forbid"`) để không
  ai tự nâng quyền qua đó.
- Quyền thật luôn chặn ở backend; frontend chỉ ẩn những gì vai trò hiện tại không
  dùng được.

## Skill và Tool: hai tầng khác nhau

- **Skill = chuẩn Agent Skills**: mỗi skill là một thư mục chứa `SKILL.md` (YAML
  front matter có ít nhất `name`, `description`; phần dưới là hướng dẫn) cùng các
  thư mục tuỳ chọn `scripts/`, `references/`, `assets/`. Code ở
  `app/modules/skills/`. **Skill KHÔNG phải công cụ LangChain** — đừng gọi công cụ
  là "skill" trong mã hay giao diện.
- **Tool = code LLM gọi được**: đọc pod/mọi loại tài nguyên, metrics, log, trace,
  đề xuất thay đổi, và custom tool. Code ở `app/modules/tools/`. Skill hướng dẫn
  agent dùng tool nào.
- Nạp skill theo **progressive disclosure**: chỉ `name` + `description` vào system
  prompt; thân SKILL.md qua `load_skill`, file phụ qua `read_skill_file`, script
  qua `run_skill_script`.
- Skill mẫu nằm trong repo (`backend/skills/<name>/`, chỉ đọc trên web); skill tạo
  hoặc import trên web lưu CSDL, có Import/Export `.zip` đúng chuẩn.
- Skill khai loại sự kiện RCA nó giúp điều tra bằng `metadata.rca-events` trong front
  matter (trường `metadata` của chuẩn, skill vẫn dùng được ở agent khác). RCA gợi ý skill
  cho một nguyên nhân bằng **bảng khớp tất định** theo chuỗi nhân quả
  (`skills/matching.py`), không để LLM chọn; tên loại sai thì parser từ chối.
- **MCP server bên ngoài: chỉ admin/engineer thêm, và họ chọn từng tool có cần
  phê duyệt hay không** (bỏ ngày 30/09, thêm lại 01/10/2026 theo yêu cầu người
  dùng). Tool mới **tắt + cần phê duyệt**, mặc kệ server tự nhận `readOnlyHint`.
  Tool cần phê duyệt thì lời gọi thành đề xuất trong bảng `approvals` (không có
  dry-run, thẻ hiện đúng tham số); tool được bỏ phê duyệt thì gọi thẳng. Chính
  sách đọc lúc gọi nên đổi là có hiệu lực ngay. Tắt phê duyệt phải qua
  `ConfirmDialog` destructive. Token server mã hoá, không lưu trong `plan`.
- **Custom tool theo kiểu kubectl-ai**: engineer khai báo trên web một CLI
  (`command` cố định, mô tả, cách dùng, danh sách **lệnh con chỉ đọc**). LLM chỉ
  viết phần đối số; chạy không qua shell. Lệnh khớp tiền tố chỉ đọc chạy ngay
  trong sandbox, còn lại thành đề xuất chờ duyệt. Luôn chặn Secret, `-w/--watch`,
  `logs -f`, `exec -it`, `port-forward`.
- **Script và lệnh chạy trong sandbox** (`SANDBOX_BACKEND`): `local` = tiến trình
  con trên backend (hàng rào, không cô lập); `kubernetes` = pod sandbox
  (`sandbox/sandbox.yaml` ở repo K8s-Hub-Gitops) — container `runner` không có token chạy script,
  container `cli` có ServiceAccount riêng (không đọc Secret) chạy lệnh. Ai sửa
  được skill/custom tool là chạy được mã ở đó, nên chỉ engineer+ tạo/sửa.
- Tool đọc cụm: LLM không viết PromQL/LogQL/TraceQL, kết quả luôn được tóm tắt,
  Secret không bao giờ được đọc.

## Thay đổi cụm: luôn qua phê duyệt

- Tool ghi (`scale_workload`, `restart_workload`, `set_image`, `delete_pod`, `delete_resource`,
  `apply_manifest`, lệnh ghi của custom tool, tool MCP đang "cần phê duyệt") **chỉ ĐỀ XUẤT**: dựng kế hoạch →
  kiểm tra (namespace được phép, namespace bảo vệ như `kube-system`, đối tượng
  tồn tại) → **dry-run phía server** + diff → lưu vào bảng `approvals`. Không có
  đường nào để LLM tự thay đổi cụm.
- Lượt chat **không treo** chờ người duyệt: đề xuất được lưu, lượt kết thúc;
  engineer/admin quyết định sau (thẻ trong chat hoặc trang Approvals). Kết quả
  được ghi lại vào hội thoại thành ghi chú hệ thống để lượt sau trợ lý biết.
- Thứ được chạy là **đúng `plan` đã lưu** lúc dry-run, không hỏi lại LLM. Đề
  xuất hết hạn sau `APPROVAL_TTL_MINUTES`. Sau khi chạy có bước kiểm tra lại
  (rollout xong chưa…). Dòng `approvals` không bao giờ xoá — nó là nhật ký.
- `K8S_EXECUTION_MODE`: `read_only` không đưa tool ghi cho LLM; `auto` chỉ bỏ
  qua phê duyệt khi người yêu cầu là engineer/admin.
- **Hoàn tác (Revert) cũng là một đề xuất**, không phải nút chạy ngay
  (`nl_command/revert.py`): lúc chạy, trạng thái các đối tượng ngay trước đó được chụp
  vào `approvals.before_state` (không bao giờ Secret); Revert dựng kế hoạch ngược từ đó
  rồi đi đúng đường propose (dry-run, diff, duyệt), dòng mới trỏ về gốc bằng
  `reverts_id`. **Luôn chờ duyệt** (vai trò `user`, như fix RCA), kể cả `auto`. Khôi
  phục đối tượng bằng PUT kèm `resourceVersion` hiện tại, để ai sửa xen giữa thì 409
  chứ không bị ghi đè âm thầm. Không hoàn tác: restart, lệnh custom tool, MCP, xoá
  namespace, pod có controller.

## Giám sát: mỗi thứ đúng một chỗ

- **Langfuse = mọi thứ về con AI**: token, chi phí, lời gọi công cụ, độ trễ từng
  bước, theo người dùng/hội thoại. **Không chép sang Prometheus** — hai nguồn sẽ
  lệch nhau. **App không có trang "AI observability"** (gỡ 11/11/2026 theo quyết định
  người dùng): giám sát AI xem trên giao diện Langfuse, thay đổi cụm xem ở trang
  Approvals. Đừng đề xuất dựng lại trang đó.
- **Prometheus (`/metrics`, `core/telemetry.py`) = chỉ sức khoẻ dịch vụ**: số
  request, lỗi, độ trễ, luồng SSE đang mở. Label ít giá trị, không bao giờ gắn
  theo người dùng/hội thoại/trace.
- **Trace của ứng dụng trên cụm = Tempo** (`TEMPO_URL`, đọc qua
  `integrations/tempo/client.py`), khác Langfuse (trace của chính con AI). LLM
  không bao giờ nhận TraceQL thô hay trace JSON thô: truy vấn dựng từ tham số đã
  kiểm, trace được tóm tắt trước (`summarize_trace`).
- **Log chỉ ra stdout** (`LOG_FORMAT=text|json`). App **không tự đẩy log lên
  Loki**: trên cụm, Alloy đã gom stdout của mọi pod.
- Không cấu hình cho Prometheus scrape máy dev. Khi backend chạy thành pod thì
  thêm ServiceMonitor cùng Deployment.

## RCA (chẩn đoán nguyên nhân gốc) — kiểu Groot

Kế hoạch đầy đủ: `docs/ke-hoach/rca-groot.md`. Những điểm không được làm trái:

- **Ba tầng** (10/12/2026, `docs/ke-hoach/rca-baro.md`): Multi-source BARO (`baro.py`) xếp hạng **dịch vụ** bằng
  **mã của tác giả** (`fse-baro`, `RCAEval`, ghim cứng) — chỉ dựng đầu vào, không viết lại hay "cải tiến" thuật
  toán trong repo này; đồ thị sự kiện giải thích **chuyện gì xảy ra** trong Kubernetes; LLM kiểm chứng. Luật do
  nhóm viết, dựa trên hành vi mà tài liệu Kubernetes / Argo CD / Helm mô tả, và luật lan theo lời gọi của Groot.
  Không ghi nguồn cho từng luật (người dùng quyết định 10/12/2026).
- **LLM không bao giờ nhận log/metric/trace thô.** Detector biến dữ liệu thành *sự kiện* có bằng
  chứng ≤ 300 ký tự; luật nối sự kiện; xếp hạng tất định; LLM chỉ kiểm chứng top-k và viết báo cáo
  trong ngân sách tool cố định.
- **Không có luật thì không có cạnh** trong đồ thị nhân quả, kể cả khi hai thực thể liên quan nhau.
- RCA đọc **nơi lưu** (Kubernetes API, Prometheus, Loki, Tempo, bảng `approvals`), không đọc collector.
  Alloy chỉ thu gom; lịch sử Kubernetes events (> 1 giờ) nằm trong Loki dưới
  `job="kubernetes-events"` (logfmt).
- Luật nhân quả là dữ liệu trong `modules/rca/rules.py`; thêm loại sự kiện thì thêm vào
  `model.EVENT_TYPES` và viết luật cho nó — sự kiện không có luật nào sẽ không bao giờ nối vào đồ thị.
- AI chỉ **chọn** bản sửa trong danh sách ứng viên do `remediation.py` tính; mọi thứ AI trả về qua
  `report.validate()` trước khi lưu. Đề xuất sửa từ RCA luôn dùng vai trò `user` để không bao giờ tự
  chạy, kể cả ở chế độ `auto`.
- Sau báo cáo, fix AI chọn được **tự đề xuất** (người dùng yêu cầu 06/12/2026: chỉ còn bấm Approve),
  nhưng chỉ khi `remediation.auto_pick` cho phép: fix cụ thể, đúng nguyên nhân gốc AI đã `confirmed`.
  Đề xuất, không bao giờ chạy; đừng nới điều kiện này khi người dùng chưa đồng ý.
- Không chép giá trị biến môi trường vào bằng chứng, chỉ tên biến.
- RCA đọc **cả cụm**; phạm vi phân tích = namespace được chọn + namespace nó phụ thuộc (hoặc cả cụm).
  Cạnh "gọi" luôn ghi nguồn (config/metric/trace/log/annotation).
- **Secret chỉ được đọc metadata** qua `resources.list_secret_metadata()` (thời điểm thay đổi, nhãn Helm) —
  không bao giờ `data`, không annotation. Đừng thêm đường nào khác đọc Secret.
- Trọng số học từ phản hồi (`rca_weights`) chỉ nhận phản hồi của engineer+ hoặc nhãn đánh giá, không
  bao giờ từ verdict của AI; hệ số luôn bị kẹp.
- Webhook `POST /rca/alerts` xác thực bằng `ALERTMANAGER_WEBHOOK_TOKEN` (chỉ trong `.env`, không bao
  giờ in ra). Để Alertmanager trên lab1 gọi được, backend phải chạy `--host 0.0.0.0`.
- `python -m rca_eval.run` **ghi vào cụm** (namespace `rca-lab`) và tạo dòng `approvals` — chỉ chạy khi
  người dùng đồng ý, không đưa vào CI.
- **Ai xem được run nào: một luật duy nhất** ở `modules/rca/access.py` (`user`: run của mình + run hệ
  thống; engineer+: tất cả) — API, hội thoại mở từ chẩn đoán và tool `get_diagnosis` đều dùng nó.
- **Kết quả RCA không bao giờ vào system prompt của chat.** Hội thoại mở bằng "Ask in chat"
  (`chat_threads.rca_run_id`) chỉ đưa id run + đối tượng (tên đã kiểm DNS-1123) vào mục CONVERSATION
  CONTEXT; bằng chứng, lý do AI… trích dữ liệu cụm nên chỉ đi qua tool `get_diagnosis` và được bọc
  untrusted như mọi dữ liệu cụm.

## Quy ước viết mã

Comment và docstring giải thích **vì sao** chứ không chỉ **làm gì** — kho này đã
theo lối đó khá nhất quán, nhất là ở những chỗ từng vấp lỗi. Giữ nguyên tinh
thần đó khi viết bằng tiếng Anh.

`app/schemas/events.py` và `frontend/src/types/events.ts` là một hợp đồng: sửa
một bên thì phải sửa bên kia, đã có test kiểm điều này.
