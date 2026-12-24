# RCA ba tầng: Multi-source BARO tìm dịch vụ, đồ thị sự kiện giải thích, LLM kiểm chứng

Người dùng duyệt ngày 10/12/2026, sau khi xem các thuật toán đã công bố (BARO, MicroRCA, RCAEval, ChangeRCA,
RCACopilot, OpenRCA). Lý do: phần xếp hạng của RCA phải là **thuật toán đã công bố, chạy bằng mã của tác giả**, không
phải công thức tự đặt.

## Tiến độ

| # | Việc | Trạng thái |
|---|---|---|
| 1 | Tầng 1: `modules/rca/baro.py` dựng dữ liệu từ Prometheus + Loki, gọi BOCPD (`fse-baro`) và `mmbaro` (`RCAEval`) | mã + test xong (10/12/2026) |
| 2 | Ghép tầng 1 với đồ thị: thứ tự dịch vụ theo BARO, giải thích bằng nút gốc của đồ thị; sự kiện `MetricAnomaly` khi đồ thị không có gì | mã + test xong (10/12/2026) |
| 3 | Trang chẩn đoán hiện bảng xếp hạng BARO và bước tiến trình `baro` | mã xong (10/12/2026) |
| 4 | Build, triển khai lab1, chạy 18 kịch bản Chaos Mesh trên bản mới | xong (10–11/12/2026): nhánh merge (PR #14), sửa qua nhiều lần chạy (xem `hien-trang-codebase.md`), lần chạy cuối trên `b6ca0aa` (`K8s-Hub-docs/danh-gia-chaos/results/20261210-final5.*`): 15 lỗi đơn, dịch vụ bị lỗi hạng 1 ở 14/15, trong 3 kết quả đầu ở 15/15; BARO dùng riêng hạng 1 ở 6/15 (lượt front-end) |

## Ba tầng

1. **Dịch vụ nào lỗi: Multi-source BARO.** BARO (Pham, Ha, Zhang, FSE 2024, doi 10.1145/3660805) gồm BOCPD nhiều
   chiều để tìm lúc bất thường bắt đầu và RobustScorer (trung vị, IQR của giai đoạn bình thường) để xếp hạng từng
   chuỗi. Bản nhiều nguồn trong RCAEval (Pham et al., WWW 2025, doi 10.1145/3701716.3715290) chấm thêm số dòng log theo
   template (Drain3, ô 15 giây). K8s-Hub gọi nguyên các hàm đã công bố, không sửa:
   - `baro.anomaly_detection.bocpd` (gói `fse-baro` 0.2.2);
   - `RCAEval.e2e.baro.mmbaro` và `RCAEval.convert.derive.log_series` (gói `RCAEval` 1.12.3).

   K8s-Hub chỉ dựng đầu vào theo định dạng tác giả dùng:
   - metrics mỗi 15 giây theo workload: CPU (`container_cpu_usage_seconds_total`), bộ nhớ (working set), độ trễ p90 và
     số request 5xx mỗi giây (Beyla). Cột tên `<namespace>/<workload>_cpu|_mem|_latency-90|_error`;
   - `mmbaro` giả định metrics lấy mỗi giây và tự giữ 1 dòng trong 15, nên bảng 15 giây được trải ra từng giây bằng
     cách lặp giá trị (ffill): sau bước giữ 1/15 của tác giả, thuật toán thấy đúng các điểm 15 giây gốc;
   - log: mọi dòng của các namespace trong phạm vi (Loki), cột `<namespace>/<workload>_<template id>`. Quá
     `MAX_LOG_LINES` dòng thì bỏ nguồn log và ghi cảnh báo, không cắt bớt (cắt làm lệch số đếm);
   - `dataset="re2-ss"`: tiền xử lý tác giả dùng cho Sock Shop (bỏ cột hằng, bộ nhớ đổi ra MB, không dùng trace);
   - lúc bất thường bắt đầu = điểm đổi đầu tiên của BOCPD trên các cột độ trễ và lỗi, như `reproduce_baro` của tác giả,
     nhưng bỏ điểm đổi để lại dưới 4 điểm bình thường (ngưỡng của `robust_scorer_dict`) và điểm `n` mà `bocpd` luôn
     trả về ở cuối chuỗi (đầu ra phụ của bảng run-length, có cả khi dữ liệu chỉ là nhiễu — đã thử). BOCPD không thấy
     điểm đổi thì tầng 1 không có kết quả và lượt chẩn đoán dùng đồ thị như trước;
   - mọi cột độ trễ/lỗi đều hằng thì `bocpd` của tác giả lỗi (bảng rỗng): K8s-Hub kiểm trước và coi là không có bất
     thường;
   - log được đếm trước bằng một truy vấn metric của Loki (`count_over_time`), quá ngưỡng thì không kéo dòng nào;
   - lỗi bất kỳ ở tầng 1 không làm hỏng lượt chẩn đoán: thành cảnh báo, đồ thị xếp hạng một mình. Phần tính toán chạy
     trong thread;
   - (sửa 10/12/2026 sau các kịch bản s03–s05 trên lab1) thời điểm bất thường bắt đầu = sớm nhất giữa điểm đổi đầu
     tiên của BOCPD và lúc detector thấy request tăng bước. BOCPD của tác giả làm cho dữ liệu mỗi giây; trên 24 điểm
     15 giây nó thường không kết luận gì (độ trễ `catalogue` 0,01 → 0,9 s mà không thấy) hoặc trễ 1–2 phút. RCAEval
     cũng gọi `mmbaro` với thời điểm tiêm cho sẵn (bước phát hiện tách riêng). Vì vậy tầng 1 chạy sau các detector.

2. **Chuyện gì xảy ra trong Kubernetes: đồ thị sự kiện kiểu Groot** (giữ nguyên). Luật do nhóm viết, như Groot yêu
   cầu (bài báo không công bố bộ luật). Bộ luật dựa trên những gì: xem mục RCA trong `README.md` (chỉ ghi ở đó,
   không ghi trong mã — người dùng quyết định 10/12/2026).

3. **Kiểm chứng và báo cáo: LLM** (giữ nguyên, `report.py`): đọc log, trace qua công cụ, chọn bản sửa trong danh sách.

## Ghép tầng 1 và tầng 2 (`combine.py`, trước 23/12/2026 là `baro.combine`)

- Lấy mọi nút gốc của đồ thị theo thứ tự điểm của đồ thị (`ranking.rank(k=len)`).
- Duyệt dịch vụ theo thứ tự BARO. Với mỗi dịch vụ, chọn nút gốc cao điểm nhất **giải thích** được dịch vụ đó: nút gốc
  nằm trên dịch vụ, hoặc một sự kiện của dịch vụ nằm bên dưới nút gốc trong đồ thị (không chỉ trên chuỗi nặng nhất: chuỗi
  đó dừng ở triệu chứng đầu tiên). Ví dụ BARO xếp `front-end` đầu vì độ trễ tăng, đồ thị có `CpuThrottling(carts) →
  LatencySpike(carts) → LatencySpike(front-end)`, nên nguyên nhân hạng 1 là `CpuThrottling` của Pod `carts`, và chuỗi
  hiển thị được tính lại thành chuỗi ngắn nhất (BFS) xuống sự kiện của `front-end`.
- Dịch vụ đã được một nguyên nhân chọn trước đó giải thích thì bỏ qua (`carts` sau chuỗi trên), không sinh thêm mục.
- Dịch vụ không có nút gốc nào giải thích: tạo sự kiện `MetricAnomaly` trên workload, bằng chứng là cột BARO xếp cao
  nhất của nó (ví dụ `carts_cpu`), **xếp sau mọi nút gốc đã giải thích được dịch vụ của BARO**. Template log (dữ liệu của
  cụm) chỉ đi vào bằng chứng, nơi báo cáo bọc là dữ liệu không tin cậy; không bao giờ vào tóm tắt sự kiện hay mục
  SERVICE RANKING của ngữ cảnh LLM.
- (Sửa sau s07 lượt cuối: `MetricAnomaly` nay xếp SAU mọi nút gốc của đồ thị — pod chết không còn chuỗi metric, top 5
  của BARO toàn nhiễu.) Còn chỗ trong top 3 thì thêm các nút gốc đồ thị chưa dùng: thay đổi và trạng thái Kubernetes không để lại dấu vết
  trong metrics (image sai khi Pod cũ vẫn chạy, scale về 0 trong namespace không có tải).
- Vì sao `MetricAnomaly` xếp sau (sửa 10/12/2026 sau kịch bản s01 trên lab1, stress CPU `carts`): BARO xếp bộ nhớ của
  `orders-db`, `user`, `payment` (dịch vụ rảnh, chuỗi gần như hằng nên IQR rất nhỏ) trên `front-end` và `carts`; bản đầu
  tạo `MetricAnomaly` theo đúng thứ tự BARO nên ba mục đó chiếm hết top 3, đẩy `CpuThrottling(carts)` — nguyên nhân đúng,
  có bằng chứng Kubernetes — ra ngoài. Thứ tự của BARO vẫn quyết định thứ tự giữa các nút gốc với nhau.
- Lượt phân tích toàn cụm không chạy tầng 1 (quá nhiều chuỗi); chỉ chạy khi có namespace được chọn.

## Giới hạn của mã tác giả (giữ nguyên, không sửa)

- `mmnsigma` bỏ cột hằng **riêng trong giai đoạn bình thường** rồi chỉ chấm các cột còn ở cả hai giai đoạn: chuỗi
  5xx bằng 0 trước sự cố và tăng sau sự cố không được chấm như một metric. Lỗi đó vẫn được thấy qua số dòng log
  theo template (tầng 1) và sự kiện `ErrorRateSpike` của đồ thị (tầng 2).
- `bocpd` bỏ các cột có `queue-master` hoặc `rabbitmq_` trong tên khi tìm điểm đổi (lựa chọn của tác giả cho
  Sock Shop); các cột đó vẫn được `mmbaro` chấm.

## Không làm

- Không dùng ChangeRCA: phần chính (difference-in-differences) cần bản canary chạy song song với bản cũ; lab1 chạy một
  bản sao, rolling update.
- Không học trọng số cho tầng 1: BARO không có tham số học.

## Phụ thuộc mới

`fse-baro==0.2.2`, `RCAEval==1.12.3` (ghim cứng: thứ hạng chính là mã của tác giả, nâng phiên bản = phải đánh giá lại),
kéo theo numpy, pandas, scipy, scikit-learn, matplotlib (`requirements.lock` thêm 18 dòng). `drain3` đã có sẵn.
Cấu hình: `RCA_BARO_ENABLED` (mặc định bật, chỉ qua biến môi trường: trang Settings chưa có ô bật/tắt).
