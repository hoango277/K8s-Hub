# Kế hoạch: RCA tự đề xuất bản sửa của AI

*Người dùng yêu cầu ngày 06/12/2026: "sau khi RCA xong AI nên tạo luôn phần sửa, người dùng chỉ vào ấn
approve thôi là xong". Đây là **kế hoạch**; những gì chạy thật ghi ở `docs/hien-trang-codebase.md`
mục 3.12.*

## Tiến độ

| Hạng mục | Trạng thái | Ghi chú |
|---|---|---|
| 1. Backend: chọn bản sửa + đề xuất sau báo cáo | **Xong** (06/12/2026) | `remediation.auto_pick`, `remediation.propose`, `report.propose_ai_fix`; 4 test mới trong `test_rca_engine.py` |
| 2. Giao diện: thẻ duyệt + lý do khi không đề xuất | **Xong** (06/12/2026) | `report-panel.tsx`, `fix-row.tsx`, `hypotheses.tsx`, kiểu `RcaAutoFix` |
| 3. Chạy thử đầu-cuối trên lab1 | Chưa | Cần merge PR để bản mới lên lab1, rồi một run có báo cáo AI với fix cụ thể (vd. kịch bản `bad-image` của `rca-lab`) |

## Trước đây

AI chỉ **chọn** một fix trong danh sách ứng viên `remediation.py` tính sẵn (rollback image, scale lại).
Người xem phải bấm **Propose** thì mới có đề xuất (dry-run + diff) trong bảng `approvals`, rồi
engineer/admin mới duyệt được. Hai lần bấm, và đề xuất chỉ có khi có người mở trang.

## Thiết kế

- **Khi nào tự đề xuất** (`remediation.auto_pick`, hàm thuần): AI chọn một fix **cụ thể** (không phải
  lời khuyên), cho đúng nguyên nhân nó gọi là gốc (`root_cause_rank`) **và** đã `confirmed`, và fix đó
  nằm trong 3 sự kiện đầu chuỗi của nguyên nhân ấy (đúng chỗ `candidates` tìm fix). Yếu hơn thế (AI
  `unclear`, không chọn gốc, fix của nguyên nhân khác) thì giữ nút Propose như cũ: một fix cho nguyên
  nhân AI còn nghi ngờ không nên nằm trong hàng chờ duyệt trông như đã được bảo đảm.
- **Ứng viên tính lại** từ graph đã lưu, không tin bản `fix` trong báo cáo.
- **Đề xuất, không thực thi.** Cùng đường với nút Propose (`remediation.propose`): vai trò `user` nên
  không bao giờ tự chạy, kể cả `K8S_EXECUTION_MODE=auto`; dry-run phía server + diff; hết hạn sau
  `APPROVAL_TTL_MINUTES` như mọi đề xuất. Người yêu cầu là người tạo run (`alertmanager`/scanner với
  run hệ thống).
- **Thời điểm:** trong `report.write_report`, sau validator và **trước** khi đánh dấu báo cáo `done`;
  báo cáo, `report.auto_fix` và `rca_runs.approval_id` ghi cùng một lần, nên trang không có lúc hiện
  báo cáo mà chưa có thẻ duyệt. Mọi đường có báo cáo đều đi qua: alert, quét định kỳ, nút chạy kèm báo
  cáo, nút Rewrite.
- **Không đề xuất lại**: run đã có `approval_id` (kể cả bị từ chối) thì bỏ qua — từ chối là một quyết
  định, không phải thứ để tự thử lại. Muốn đề xuất lại thì bấm tay.
- **Prompt injection:** bằng chứng bị gắn cờ trong báo cáo đi vào `risk_flags` của đề xuất, để thẻ duyệt
  hiện cảnh báo như đề xuất từ chat.
- **Không bao giờ làm hỏng báo cáo:** lỗi dry-run, chế độ `read_only`, lỗi cụm hay CSDL chỉ thành
  `auto_fix.status = "failed"` kèm lý do; báo cáo vẫn lưu, nút Propose vẫn dùng được.
- **Giao diện:** thẻ duyệt ngay dưới tóm tắt AI (đã có) kèm một dòng "The AI proposed its fix…"; hàng
  fix tương ứng thay nút bằng "Proposed. Approve it in the AI summary above." (nút trở lại khi đề xuất bị
  từ chối/hết hạn/lỗi); `failed` thì một dòng lý do; `skipped` chỉ hiện lý do khi AI có chọn fix cụ thể.

## Không làm

- Không thêm biến môi trường bật/tắt: đề xuất không thay đổi gì trên cụm, và `read_only` đã chặn sẵn.
- Không tự thực thi trong bất kỳ chế độ nào (quy tắc trong `CLAUDE.md`, mục RCA).
