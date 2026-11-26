#!/usr/bin/env bash
# 按课次短信核查 API 可调用样例（需先启动服务：docker compose up --build）
# 用法：bash examples/verification-demo.sh [BASE_URL]
set -euo pipefail

BASE_URL="${1:-http://localhost:8000}"
S="ses204"
# 2024-10-01T00:00:00Z（含）至 2024-10-11T00:00:00Z（不含）
W_START=1727740800
W_END=1728604800
DAY=86400

post() {
  local path="$1"
  local body="${2:-}"
  if [ -n "$body" ]; then
    curl -s -X POST "$BASE_URL$path" -H 'Content-Type: application/json' -d "$body"
  else
    curl -s -X POST "$BASE_URL$path"
  fi
}
get() { curl -s "$BASE_URL$1"; }

echo "== 1) 试发数据：stu1 正常 / stu3 静默组误发 / stux 名单外误发 / stu2 仅站内信（漏发） =="
post /v1/records/batch "[
  {\"op\":\"insert\",\"record_type\":\"reminder\",\"record_id\":\"sms-1\",
   \"student_id\":\"stu1\",\"session_id\":\"$S\",\"ts\":$((W_START+DAY)),\"channel\":\"sms\"},
  {\"op\":\"insert\",\"record_type\":\"reminder\",\"record_id\":\"sms-2\",
   \"student_id\":\"stu3\",\"session_id\":\"$S\",\"ts\":$((W_START+2*DAY)),\"channel\":\"sms\"},
  {\"op\":\"insert\",\"record_type\":\"reminder\",\"record_id\":\"sms-3\",
   \"student_id\":\"stux\",\"session_id\":\"$S\",\"ts\":$((W_START+3*DAY)),\"channel\":\"sms\"},
  {\"op\":\"insert\",\"record_type\":\"reminder\",\"record_id\":\"app-1\",
   \"student_id\":\"stu2\",\"session_id\":\"$S\",\"ts\":$((W_START+DAY)),\"channel\":\"in_app\"}
]"
echo

echo "== 2) 登记核查版 v1 =="
post "/v1/verifications/$S/versions" "{
  \"session_id\":\"$S\",\"version\":1,
  \"window_start\":$W_START,\"window_end\":$W_END,
  \"roster\":[
    {\"student_id\":\"stu1\",\"group\":\"sms\"},
    {\"student_id\":\"stu2\",\"group\":\"sms\"},
    {\"student_id\":\"stu3\",\"group\":\"silent\"},
    {\"student_id\":\"stu4\",\"group\":\"silent\"}
  ]}"
echo

echo "== 3) 计算 v1 =="
post "/v1/verifications/$S/versions/1/compute"
echo

echo "== 4) 启用 v1 =="
post "/v1/verifications/$S/versions/1/activate"
echo

echo "== 5) 现行结果（漏发 stu2；静默误发 sms-2；名单外误发 sms-3） =="
get "/v1/verifications/$S/result"
echo

echo "== 6) 改报随现行清单即时生效：补报 stu2 短信后漏发清空 =="
post /v1/records/batch "[
  {\"op\":\"insert\",\"record_type\":\"reminder\",\"record_id\":\"sms-4\",
   \"student_id\":\"stu2\",\"session_id\":\"$S\",\"ts\":$((W_START+4*DAY)),\"channel\":\"sms\"}
]" >/dev/null
get "/v1/verifications/$S/result"
echo

echo "== 7) 建 v2、计算、启用（计算后若有改报，启用时自动重算） =="
post "/v1/verifications/$S/versions" "{
  \"session_id\":\"$S\",\"version\":2,
  \"window_start\":$W_START,\"window_end\":$W_END,
  \"roster\":[
    {\"student_id\":\"stu1\",\"group\":\"sms\"},
    {\"student_id\":\"stu2\",\"group\":\"sms\"},
    {\"student_id\":\"stu3\",\"group\":\"silent\"},
    {\"student_id\":\"stu4\",\"group\":\"silent\"}
  ]}" >/dev/null
post "/v1/verifications/$S/versions/2/compute" >/dev/null
post "/v1/verifications/$S/versions/2/activate"
echo

echo "== 8) 低版号覆盖高版号 -> 409 =="
curl -s -o /dev/null -w "HTTP %{http_code}\n" -X POST \
  "$BASE_URL/v1/verifications/$S/versions/1/activate"

echo "== 9) 版本历史 / 旧版结果（旧版已冻结仍可查） =="
get "/v1/verifications/$S/versions"
echo
get "/v1/verifications/$S/versions/1/result"
echo
