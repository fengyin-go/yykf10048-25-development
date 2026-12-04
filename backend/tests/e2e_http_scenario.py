"""端到端 HTTP 场景：待分流回执全流程（对运行中的 uvicorn 执行）。"""
import json
import sys
import urllib.request

BASE = sys.argv[1]


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"}, method=method,
    )
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)


def create(module, values):
    return call("POST", f"/{module}", {"values": values})["entry"]


def action(module, entry_id, act):
    return call("POST", f"/{module}/{entry_id}/actions", {"action": act})


def find(module, key, value):
    items = call("GET", f"/{module}?size=200")["items"]
    return next(r for r in items if r.get(key) == value)


def pause_all_seed_endpoints():
    for row in call("GET", "/endpoint?size=200")["items"]:
        if row["status"] == "已确认":
            action("endpoint", row["id"], "暂停服务")


def make_endpoint(addr, state="已暂停"):
    e = create("endpoint", {
        "端点地址": addr, "协议类型": "HTTP", "认证方式": "Token",
        "速率上限": "100", "端点分组": "A类", "服务状态": state,
    })
    action("endpoint", e["id"], "端点确认")
    return find("endpoint", "端点地址", addr)


def make_lease(no, request_no, endpoint, task="A类任务", basis="受理依据-001"):
    return create("lease", {
        "租约编号": no, "任务类型": task, "分配时间": "2026-12-04 09:00",
        "过期时间": "2026-12-04 10:00", "受理端点": endpoint, "关联回执": request_no,
        "受理依据": basis,
    })


def make_rule(name="恢复路由"):
    return create("routing", {"规则名称": name, "匹配条件": "A类", "目标队列": "Q1"})


def check(label, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {label} {detail}")
    if not cond:
        check.failed += 1
check.failed = 0


# ---- 场景 0：暂停 A 类全部端点 ----
pause_all_seed_endpoints()
e1 = make_endpoint("E1")
e2 = make_endpoint("E2")
check("E1/E2 已暂停", e1["服务状态"] == "已暂停" and e2["服务状态"] == "已暂停")

# ---- 场景 1：R25 挂起，保留原请求/任务类型/受理依据/等待原因 ----
lease = make_lease("L-R25-1", "R25", "E1")
res = action("lease", lease["id"], "租约确认")
check("无可用端点时租约确认被拒并挂起", res["ok"] is False and "R25" in res["message"])
r25 = find("dispatch", "请求编号", "R25")
check("R25 生成待分流回执", r25["status"] == "待分流")
check("保留任务类型与受理依据", r25["任务类型"] == "A类任务" and r25["受理依据"] == "受理依据-001")
check("记录等待原因且原始请求留痕", "等待" in r25["等待原因"] and "A类任务" in r25["原始请求"])
check("未派发前无受理端点/资格", not r25.get("受理端点") and not r25.get("派发资格"))

# ---- 场景 2：规则确认入口必须采用待分流回执 ----
rule = make_rule()
res = action("routing", rule["id"], "规则确认")
check("规则确认采用 R25 并签发唯一资格",
      res["ok"] and res["entry"]["关联回执"] == "R25")
r25 = find("dispatch", "请求编号", "R25")
check("回执进入待受理且资格唯一", r25["status"] == "待受理" and r25["派发资格"] == "DISP-R25")
rule2 = make_rule("规则二")
res2 = action("routing", rule2["id"], "规则确认")
check("无待分流回执时规则确认被拒", res2["ok"] is False and "待分流回执" in res2["message"])

# ---- 场景 3：E1/E2 同时恢复，同编号登记只一份有效派发资格 ----
action("endpoint", e1["id"], "恢复服务")
action("endpoint", e2["id"], "恢复服务")
l1 = make_lease("L-R25-E1", "R25", "E1")
l2 = make_lease("L-R25-E2", "R25", "E2")
r_e1 = action("lease", l1["id"], "租约确认")
r_e2 = action("lease", l2["id"], "租约确认")
check("E1 受理成功", r_e1["ok"])
check("E2 同请求受理被拒",
      r_e2["ok"] is False and ("一个端点" in r_e2["message"] or "重复建立可执行租约" in r_e2["message"]),
      r_e2["message"])
r25 = find("dispatch", "请求编号", "R25")
check("只一个受理端点、一份资格",
      r25["status"] == "已受理" and r25["受理端点"] == "E1" and r25["派发资格"] == "DISP-R25")
check("受理结果回写租约编号", r25["租约编号"] == "L-R25-E1")

# ---- 场景 4：E1 已开始后离线，E2 重送不能再建可执行租约；R26 独立可办理 ----
action("lease", l1["id"], "开始执行")
action("endpoint", e1["id"], "暂停服务")
retry = make_lease("L-R25-RETRY", "R25", "E2")
res = action("lease", retry["id"], "租约确认")
check("已开始租约阻断同请求重送", res["ok"] is False and "重复建立可执行租约" in res["message"])
r26_lease = make_lease("L-R26-1", "R26", "E2")
res = action("lease", r26_lease["id"], "租约确认")
check("独立 R26 可正常办理", res["ok"])

# ---- 场景 5：R27 未开始证明后可到 E2 继续；晚到受理答复不变双份 ----
# 先暂停其余运行中端點，制造无可用端点场景
action("endpoint", e2["id"], "暂停服务")
e3 = make_endpoint("E3")
r27_park = make_lease("L-R27-1", "R27", "E3")
action("lease", r27_park["id"], "租约确认")
rule3 = make_rule("R27路由")
action("routing", rule3["id"], "规则确认")
action("endpoint", e3["id"], "恢复服务")
action("lease", r27_park["id"], "租约确认")
r27 = find("dispatch", "请求编号", "R27")
check("R27 已由 E3 受理", r27["status"] == "已受理" and r27["受理端点"] == "E3")
proof = create("callback", {
    "回执编号": "C-R27-1", "关联租约": "L-R27-1", "关联请求": "R27",
    "受理端点": "E3", "回执状态": "未开始", "证明材料": "拒绝开始凭据",
})
res = action("callback", proof["id"], "回执确认")
check("未开始证明采信并释放", res["ok"] and "可继续" in res["message"])
r27 = find("dispatch", "请求编号", "R27")
check("R27 可继续且无受理端点", r27["status"] == "可继续" and not r27.get("受理端点"))
released = find("lease", "租约编号", "L-R27-1")
check("原租约已撤回", released["status"] == "已撤回")
action("dispatch", r27["id"], "恢复派发")
action("endpoint", e2["id"], "恢复服务")
l27 = make_lease("L-R27-E2", "R27", "E2")
res = action("lease", l27["id"], "租约确认")
check("原请求可在 E2 继续办理", res["ok"] and find("dispatch", "请求编号", "R27")["受理端点"] == "E2")
reply = create("callback", {
    "回执编号": "C-R27-2", "关联租约": "L-R27-1", "关联请求": "R27",
    "受理端点": "E3", "回执状态": "受理答复", "证明材料": "迟到回包",
})
res = action("callback", reply["id"], "回执确认")
check("晚到受理答复不变双份", res["ok"] and "晚到" in res["message"])
r27 = find("dispatch", "请求编号", "R27")
check("受理归属仍为 E2", r27["status"] == "已受理" and r27["受理端点"] == "E2")

# ---- 场景 6：恢复后才到的失败反馈不能撤已受理请求 ----
feedback = create("callback", {
    "回执编号": "C-R25-1", "关联租约": "L-R25-E1", "关联请求": "R25",
    "受理端点": "E1", "回执状态": "失败反馈", "证明材料": "恢复后才到达",
})
res = action("callback", feedback["id"], "回执确认")
check("晚到失败反馈不撤受理", res["ok"] and "保持有效" in res["message"])
r25 = find("dispatch", "请求编号", "R25")
check("R25 仍为 E1 已受理", r25["status"] == "已受理" and r25["受理端点"] == "E1")

print(f"\n共 {check.failed} 项失败")
sys.exit(1 if check.failed else 0)
