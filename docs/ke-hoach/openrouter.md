# Tích hợp OpenRouter cho trợ lý vận hành Kubernetes

| Giai đoạn | Tiến độ |
|---|---|
| Đọc cấu hình, catalog model, luồng chat/tool và tài liệu OpenRouter | Xong |
| Thêm provider, key bí mật, model mặc định và giới hạn giá | Xong |
| Kiểm thử hồi quy + gọi tool/stream qua API thật với ngân sách nhỏ | Xong; tool dùng pod giả lập, không phải cluster thật |
| Cập nhật tài liệu, bàn giao nhánh để review | Xong; chưa merge/triển khai |

## Phạm vi

Nhánh `feat/openrouter-provider`. Thêm OpenRouter vào cơ chế provider hiện có;
chat dùng lại LangGraph và các tool Kubernetes, không thay luồng phê duyệt.
Không triển khai lên cluster hay merge trong bước tích hợp này.

Model mặc định: `openai/gpt-6-luna`. Catalog chỉ nhận model có đầu vào/đầu ra
văn bản và hỗ trợ tools. Dùng API OpenAI-compatible qua `langchain-openai`.
Giới hạn giá provider theo request và số token đầu ra để phù hợp key còn 5 USD;
không dùng model fallback sang model khác, không tự chạy quét RCA để thử API.
Giới hạn giá/token không phải hạn mức tổng chi tiêu của tài khoản.

Key đặt trong `.env` local bị Git ignore hoặc nhập ở Settings; không ghi key
vào tài liệu, test, log hay repo GitOps. Bổ sung tên biến không có giá trị cho
Hòa khi triển khai bằng Kubernetes Secret.

## Cấu hình và sử dụng

1. Cài backend theo `requirements-dev.txt` và `requirements.lock` mới.
2. Điền `OPENROUTER_API_KEY` ở Settings → API keys → OpenRouter, lưu rồi Test;
   hoặc đặt key trong `.env` local và khởi động lại backend. Không chép key lên Git.
3. Trong Chat chọn provider `openrouter`, model `openai/gpt-6-luna`.
4. Hỏi: “Kiểm tra pod web trong namespace demo, cho tôi biết trạng thái và lý do lỗi”.
   Nếu chưa có tên pod chính xác, yêu cầu liệt kê pod trong namespace trước.
5. Tool dùng kubeconfig của máy dev hoặc ServiceAccount trong pod như trước.
   OpenRouter chỉ là LLM; tự nó không có quyền truy cập cluster. Luồng phê duyệt
   thao tác ghi và `K8S_EXECUTION_MODE` không thay đổi.

Thứ tự provider mặc định vẫn là Groq → Google → OpenRouter; nếu có nhiều key,
chọn OpenRouter rõ trong Chat. Chỉ key OpenRouter thì nó tự thành mặc định.

Biến khởi động mới, không chứa giá trị key trong repo:

```dotenv
OPENROUTER_API_KEY=
OPENROUTER_MAX_INPUT_PRICE=0.20
OPENROUTER_MAX_OUTPUT_PRICE=1.0
OPENROUTER_MAX_TOKENS=2048
```

Giá tính bằng USD/triệu token. Catalog chỉ hiển thị model có tools, văn bản và
giá nằm trong trần; request có cùng trần `provider.max_price`, chọn endpoint
theo giá. Nếu cần model đắt hơn, thay trần sau khi cân nhắc ngân sách rồi restart.
Giới hạn output lấy mức nhỏ hơn giữa `LLM_MAX_TOKENS` và `OPENROUTER_MAX_TOKENS`;
retry lấy mức nhỏ hơn giữa cấu hình chung và 1. Với OpenAI GPT-5/6 qua OpenRouter,
temperature không được gửi vì model không hỗ trợ; Groq/Google không bị ảnh hưởng.

Hòa triển khai: thêm **tên** `OPENROUTER_API_KEY` vào `secrets.example.env` của repo
GitOps, đặt giá trị bằng Kubernetes Secret hiện dùng cho backend; thêm ba biến
giới hạn không bí mật vào `backend.env`. Không đặt key vào Helm values hay ConfigMap.
Repo GitOps chưa truy cập được trong phiên này nên phần đó chưa thực hiện.

## Kiểm chứng

Test config/hot reload/redaction; mapping tham số với SDK thật; catalog lọc
model phi văn bản/không có tools/giá vượt giới hạn; test HTTP mock; test agent
hồi quy. Smoke thật giới hạn vài request: gọi tool đọc với dữ liệu pod giả lập
được ghi rõ là fixture, trả kết quả và stream. Không mô tả fixture là cluster thật.

Chạy smoke thủ công từ `backend`:

```powershell
$env:PYTHONUTF8='1'
$env:DEBUG='false'
.venv/Scripts/python.exe -m scripts.smoke_openrouter --live
```

`--live` cho phép gọi API có phí. Script giới hạn 512 output token mỗi lần gọi,
không retry và có timeout; không tự chạy trong CI. Lần kiểm ngày 01/12/2026:
GPT-6 Luna gọi `get_pod_status`, đọc lỗi ImagePullBackOff từ fixture và trả lời
tiếng Việt; nhận tool start/end và 36 token events. Chi phí key tăng khoảng
0,0002 USD trong kiểm thử. Đã xác nhận API catalog trả 401 với key sai.

Kiểm tra hồi quy cuối: **478 test backend pass**; `ruff check app` và các file
mới pass; frontend `npm run typecheck` pass, `npm run lint` không có lỗi
(một cảnh báo cấu hình ESLint có sẵn). Kiểm tra diff không có key và `.env` bị
Git ignore. Toàn bộ bộ test tự động chạy không gọi API có phí.

## Nguồn

- https://openrouter.ai/blog/tutorials/langchain-chatopenrouter-setup/
- https://openrouter.ai/docs/guides/routing/provider-selection
- https://openrouter.ai/openai/gpt-6-luna
