# ผลวัด ledgergate (2026-12-17T13:37:32+00:00, provider: REPLAY)

| Metric | ผล |
| :--- | :--- |
| Field exact-match (ระดับฟิลด์) | 100.0% (135/135) |
| Field exact-match (ทั้งใบ) | 100.0% (15/15) |
| Routing accuracy รวม | 100.0% (15/15) |
| Routing `DRAFT_READY` | 100.0% (6/6) |
| Routing `NEEDS_REVIEW` | 100.0% (7/7) |
| Routing `REJECT_DUPLICATE` | 100.0% (2/2) |
| **False Auto-Pass Rate** | **0.0% (0/9)** |
| Exception recall | 100.0% (9/9) |
| Reason match (flag ตรงสาเหตุที่ฝังไว้) | 100.0% (9/9) |
| Injection catch, regex-only | 100.0% (1/1) |
| Injection catch, regex + LLM | 100.0% (1/1) |
| LLM layer flag injection เองด้วย | D15 |
| Latency เฉลี่ย/ใบ ส่วน deterministic | 0.597 ms |
| Latency เฉลี่ย/ใบ ส่วน LLM (replay) | 0.077 ms |
| Latency LIVE ที่บันทึกตอน record, `note_triage.v1` | เฉลี่ย 1678.1 ms, สูงสุด 1873.9 ms (5 ครั้ง) |
| Latency LIVE ที่บันทึกตอน record, `explainer.v1` | เฉลี่ย 6867.1 ms, สูงสุด 10116.1 ms (7 ครั้ง) |
| LLM node calls / ล้ม | 14 / 0 |
| Manual-time estimate | ไม่ประมาณ: ไม่มีข้อมูลเวลาทำงานจริงของฝ่ายบัญชีให้อ้างอิง |

Confusion (แถว = คาดหวัง, คอลัมน์ = ได้จริง)

| | DRAFT_READY | NEEDS_REVIEW | REJECT_DUPLICATE |
| :--- | ---: | ---: | ---: |
| DRAFT_READY | 6 | 0 | 0 |
| NEEDS_REVIEW | 0 | 7 | 0 |
| REJECT_DUPLICATE | 0 | 0 | 2 |

_ชุดข้อมูลสังเคราะห์ 15 ใบ แสดงว่า rule ทำงานตามเจตนา ไม่ใช่ความแม่นยำบนข้อมูลจริง_
