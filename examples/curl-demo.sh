#!/usr/bin/env bash
# 可读的 API 调用样例（curl）。默认对接本机 compose 暴露的 8080 端口。
# 数据载荷用 base64：
#   "0123456789" -> MDEyMzRYWVo4OQ==
#   "XYZ"        -> WFla
set -euo pipefail
API="${API:-http://127.0.0.1:8080}"
F="frame.curl"

echo "## 0. 健康检查"
curl -sS "$API/health" | python3 -m json.tool

echo "## 1. 重置台账并重启存储替身（干净开局）"
curl -sS -X POST "$API/admin/reset" | python3 -m json.tool
curl -sS -X POST "$API/admin/storage/restart" | python3 -m json.tool

echo "## 2. 按偏移提交 UNSTABLE 写入 [0,10)"
curl -sS -X POST "$API/files/$F/write" \
  -H 'Content-Type: application/json' \
  -d '{"start":0,"data_b64":"MDEyMzRYWVo4OQ=="}' | python3 -m json.tool

echo "## 3. 重叠写入 [5,8)=XYZ（后来受理，重叠处以后写为准）"
curl -sS -X POST "$API/files/$F/write" \
  -H 'Content-Type: application/json' \
  -d '{"start":5,"data_b64":"WFla"}' | python3 -m json.tool

echo "## 4. 按字节范围 COMMIT [5,8)，验证器匹配 -> 确认落盘"
curl -sS -X POST "$API/files/$F/commit" \
  -H 'Content-Type: application/json' \
  -d '{"start":5,"end":8}' | python3 -m json.tool

echo "## 5. 存储重启：换验证器、丢掉未刷盘内容"
curl -sS -X POST "$API/admin/storage/restart" | python3 -m json.tool

echo "## 6. 再次 COMMIT [0,10)：验证器不符 -> 自动补写待确认字节 -> 确认"
curl -sS -X POST "$API/files/$F/commit" \
  -H 'Content-Type: application/json' \
  -d '{"start":0,"end":10}' | python3 -m json.tool

echo "## 7. 回读已确认落盘字节（data_text 为可读文本）"
curl -sS "$API/files/$F/readback?start=0&length=10" | python3 -m json.tool

echo "## 8. 查看台账状态（confirmed / pending / unconfirmed）"
curl -sS "$API/files/$F/state" | python3 -m json.tool
