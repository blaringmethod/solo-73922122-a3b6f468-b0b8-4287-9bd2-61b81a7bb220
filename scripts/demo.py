"""Drive the live API through the demonstration: judge, publish, withdraw.

Shows the withdrawal-batch audit flow: batch ids returned by successful
withdrawals, one correction batching several withdrawn announcements, and
reconciliation by batch id.

Usage: python -I scripts/demo.py http://127.0.0.1:8011
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.load(exc)
        except json.JSONDecodeError:
            return exc.code, {"raw_error": exc.read().decode("utf-8", "replace")}


def show(title, pair):
    status, body = pair
    print(f"\n=== {title}  -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


show("1. 记录对时点（两组闪光，求固定时差）", call("PUT", "/api/sync-points", {
    "sync_points": [
        {"a_from_ms": 1000, "a_to_ms": 1010, "b_ms": 5000},
        {"a_from_ms": 2000, "a_to_ms": 2010, "b_ms": 6000},
    ],
}))

print("\n=== 2. 记录两次交棒（同一判定，用于演示一次更正撤下多条公告）")
show("  2a 交棒一", call("POST", "/api/handovers", {
    "label": "第 1 棒 → 第 2 棒",
    "zone_a_from_ms": 1470, "zone_a_to_ms": 1480, "handover_b_ms": 5470,
}))
show("  2b 交棒二", call("POST", "/api/handovers", {
    "label": "第 2 棒 → 第 3 棒",
    "zone_a_from_ms": 1470, "zone_a_to_ms": 1480, "handover_b_ms": 5470,
}))

show("3. 公布两条判定", call("POST", "/api/handovers/1/publication"))
show("  3b 交棒二公布", call("POST", "/api/handovers/2/publication"))
show("4. 观众查询（两条生效公告）", call("GET", "/api/public/announcements"))

show("5. 整组更正对时点（时差改变，两条公告在同一事务内一起撤下）",
     call("PUT", "/api/sync-points", {
         "sync_points": [
             {"a_from_ms": 1035, "a_to_ms": 1040, "b_ms": 5000},
             {"a_from_ms": 2035, "a_to_ms": 2040, "b_ms": 6000},
         ],
     }))
show("6. 观众查询（两条公告已随之撤下）", call("GET", "/api/public/announcements"))

show("7. 撤回流水：按实际落库批次倒序（更正批内含两条撤回）",
     call("GET", "/api/publications/retractions"))

# The batch id from the correction response reconciles to the same batch.
status, correction = call("PUT", "/api/sync-points", {
    # No active publication is affected by this correction's verdict logic on
    # the now-retracted rows; demonstrate the no-withdrawal no-batch rule.
    "sync_points": [
        {"a_from_ms": 1035, "a_to_ms": 1040, "b_ms": 5000},
        {"a_from_ms": 2035, "a_to_ms": 2040, "b_ms": 6000},
    ],
})
show("8. 再次更正但没有撤下任何公告（retraction_batch_id 为 null，不发批号）",
     (status, correction))

show("9. 更正后重新公布交棒一（需重新签名）",
     call("POST", "/api/handovers/1/publication"))
show("10. 裁判手动撤回（单独成批，响应返回批号）",
     call("POST", "/api/handovers/1/publication/retraction",
          {"reason": "裁判复核"}))

show("11. 撤回流水（手动批单独一条，批次倒序）",
     call("GET", "/api/publications/retractions"))

# Reconcile the latest manual batch by the id from its success response.
status, flow_body = call("GET", "/api/publications/retractions")
manual_batch_id = flow_body["batches"][0]["retraction_batch_id"]
show(f"12. 凭批号 {manual_batch_id} 对账（重启后仍可查同一批）",
     call("GET", f"/api/publications/retractions/batches/{manual_batch_id}"))

show("13. 核对不存在的批号返回 404",
     call("GET", "/api/publications/retractions/batches/999999"))

show("14. 退回无共同解的对时点（写库失败语义：旧记录与流水原样保留）",
     call("PUT", "/api/sync-points", {
         "sync_points": [
             {"a_from_ms": 1000, "a_to_ms": 1010, "b_ms": 5000},
             {"a_from_ms": 2000, "a_to_ms": 2010, "b_ms": 6100},
         ],
     }))
show("15. 当前对时点（旧记录未被破坏）", call("GET", "/api/sync-points"))
show("16. 最终撤回流水", call("GET", "/api/publications/retractions"))
