# 待分流回执与抢占受理：覆盖端点暂停/恢复、规则确认入口、并发唯一资格等场景
import json
import os
import threading

import pytest

os.environ.setdefault("WORKBENCH_DB", "/tmp/wb-dispatch-test.sqlite3")

from app.seed import SEED_ROWS
from app.services import SERVICES
from app.services.dispatch import DispatchService
from app.services.endpoint import EndpointService
from app.services.lease import LeaseService
from app.services.routing import RoutingService
from app.services.callback import CallbackService
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    """每个用例前把内存仓库重置回种子数据，并撤回种子自带的待分流回执。"""
    import sqlite3
    from contextlib import closing
    with closing(store.connect()) as db, db:
        db.execute("DELETE FROM modules")
        db.executemany(
            "INSERT INTO modules VALUES (?,?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
        )
    with store.edit("dispatch"):
        for row in store.rows("dispatch"):
            if row.get("status") == "待分流":
                row["status"] = "已撤回"
                row["pending"] = False
    # 种子自带的运行中端點与用例构造的场景无关，统一暂停，避免兜底匹配干扰待分流逻辑
    with store.edit("endpoint"):
        for row in store.rows("endpoint"):
            if row.get("status") == "已确认":
                row["服务状态"] = "已暂停"
    yield


def make_endpoint(addr, group="A类", state="运行中"):
    svc = EndpointService()
    entry, missing = svc.create_entry({
        "端点地址": addr, "协议类型": "HTTP", "认证方式": "Token",
        "速率上限": "100", "端点分组": group, "服务状态": state,
        "负责人": "运维", "附注": "",
    })
    assert entry and not missing
    entry, msg = svc.run_action(entry["id"], "端点确认")
    assert entry, msg
    return entry


def pause(addr_id):
    entry, msg = EndpointService().run_action(addr_id, "暂停服务")
    assert entry, msg
    return entry


def resume(addr_id):
    entry, msg = EndpointService().run_action(addr_id, "恢复服务")
    assert entry, msg
    return entry


def submit_lease(lease_no, request_no="", endpoint="", task_type="A类任务", basis="受理依据-001"):
    return LeaseService().create_entry({
        "租约编号": lease_no, "任务类型": task_type, "分配时间": "2026-12-04 09:00",
        "过期时间": "2026-12-04 10:00", "受理端点": endpoint, "关联回执": request_no,
        "受理依据": basis, "负责人": "调度员", "附注": "",
    })


def make_routing_rule():
    svc = RoutingService()
    entry, missing = svc.create_entry({
        "规则名称": "A类恢复路由", "匹配条件": "任务类型=A类任务",
        "目标队列": "A类队列", "优先级": "1", "负责人": "调度员", "附注": "",
    })
    assert entry and not missing
    return entry


def confirm_routing(rule_id):
    return RoutingService().run_action(rule_id, "规则确认")


def confirm_lease(lease_id):
    return LeaseService().run_action(lease_id, "租约确认")


def confirm_callback(callback_id):
    return CallbackService().run_action(callback_id, "回执确认")


def get_receipt(request_no):
    return DispatchService().find_by_request(request_no)


class TestParkAndClaim:
    def test_paused_class_a_parks_r25_keeping_original_request(self):
        """暂停 A 类全部端点后提交 R25：登记待分流回执，保留任务类型、受理依据和等待原因。"""
        e1 = make_endpoint("https://e1.example", state="已暂停")
        e2 = make_endpoint("https://e2.example", state="已暂停")
        assert not EndpointService().available_endpoints("A类任务")

        lease, missing = submit_lease("LEAS-R25-1", request_no="R25")
        assert lease and not missing
        result, msg = confirm_lease(lease["id"])
        assert result is None and "回执编号 R25" in msg

        receipt = get_receipt("R25")
        assert receipt is not None
        assert receipt["status"] == "待分流"
        assert receipt["任务类型"] == "A类任务"
        assert receipt["受理依据"] == "受理依据-001"
        assert "等待" in receipt["等待原因"] or "暂停" in receipt["等待原因"]
        assert "A类任务" in receipt["原始请求"] and "受理依据-001" in receipt["原始请求"]
        assert not receipt.get("受理端点") and not receipt.get("派发资格")

    def test_routing_confirm_requires_dispatch_receipt(self):
        """规则确认入口必须采用待分流回执；没有待分流请求时不能确认。"""
        rule = make_routing_rule()
        # 先把种子里那条待分流回执撤掉，模拟没有待分流请求
        seeded = DispatchService().rows()
        for row in seeded:
            if row["status"] == "待分流":
                DispatchService().run_action(row["id"], "撤回记录")
        result, msg = confirm_routing(rule["id"])
        assert result is None and "待分流回执" in msg

        # 提交 R25 后产生待分流回执，规则确认才能通过并签发派发资格
        make_endpoint("https://e1.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R25-1", request_no="R25")
        assert confirm_lease(lease["id"])[0] is None
        result, msg = confirm_routing(rule["id"])
        assert result is not None and result["关联回执"] == "R25"
        assert get_receipt("R25")["status"] == "待受理"
        assert get_receipt("R25")["派发资格"] == "DISP-R25"

    def test_concurrent_claim_only_one_endpoint_accepted(self):
        """E1、E2 同时恢复，用同一编号登记时只有一份有效派发资格、一个受理端点。"""
        e1 = make_endpoint("https://e1.example", state="已暂停")
        e2 = make_endpoint("https://e2.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R25-1", request_no="R25")
        confirm_lease(lease["id"])
        rule = make_routing_rule()
        confirm_routing(rule["id"])

        resume(e1["id"])
        resume(e2["id"])

        l1, _ = submit_lease("LEAS-R25-E1", request_no="R25", endpoint="E1")
        l2, _ = submit_lease("LEAS-R25-E2", request_no="R25", endpoint="E2")
        r1, m1 = confirm_lease(l1["id"])
        r2, m2 = confirm_lease(l2["id"])
        assert r1 is not None and r2 is None
        assert ("只允许一个端点接收" in m2) or ("重复建立可执行租约" in m2)

        receipt = get_receipt("R25")
        assert receipt["status"] == "已受理"
        assert receipt["受理端点"] == "E1"
        assert receipt["租约编号"] == "LEAS-R25-E1"

        # 已受理端点重放同一提交保持幂等，不产生第二份资格
        r1_again, m_again = confirm_lease(l1["id"])
        assert r1_again is not None

    def test_threaded_concurrent_claim_single_winner(self):
        """真正并发：两个线程同时确认，写事务串行化后只有一个端点受理成功。"""
        make_endpoint("https://e1.example", state="已暂停")
        make_endpoint("https://e2.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R25-1", request_no="R25")
        confirm_lease(lease["id"])
        confirm_routing(make_routing_rule()["id"])
        for row in EndpointService().rows():
            if row["status"] == "已确认":
                resume(row["id"])

        l1, _ = submit_lease("LEAS-R25-E1", request_no="R25", endpoint="E1")
        l2, _ = submit_lease("LEAS-R25-E2", request_no="R25", endpoint="E2")
        outcomes = []

        def worker(lease_id, endpoint):
            _, msg = confirm_lease(lease_id)
            outcomes.append((endpoint, msg))

        t1 = threading.Thread(target=worker, args=(l1["id"], "E1"))
        t2 = threading.Thread(target=worker, args=(l2["id"], "E2"))
        t1.start(); t2.start()
        t1.join(); t2.join()
        winners = [name for name, msg in outcomes if "受理成功" in msg]
        assert len(winners) == 1
        assert get_receipt("R25")["受理端点"] in ("E1", "E2")


class TestStartedLeaseAndNotStarted:
    def test_started_lease_blocks_retry_but_independent_request_ok(self):
        """E1 已开始 R25 后离线：E2 重送不能为同一 R25 再建可执行租约，独立 R26 可办理。"""
        e1 = make_endpoint("https://e1.example", state="已暂停")
        make_endpoint("https://e2.example", state="已暂停")
        # 先挂起 R25 并恢复派发
        lease, _ = submit_lease("LEAS-R25-1", request_no="R25", endpoint="E1")
        assert confirm_lease(lease["id"])[0] is None
        confirm_routing(make_routing_rule()["id"])
        resume(e1["id"])

        confirmed, _ = confirm_lease(lease["id"])
        assert confirmed is not None and get_receipt("R25")["status"] == "已受理"
        started, msg = LeaseService().run_action(confirmed["id"], "开始执行")
        assert started is not None and started["status"] == "已开始"

        # E1 离线（暂停），E2 恢复后重送同一 R25
        for row in EndpointService().rows():
            if row.get("端点地址") == "https://e1.example":
                pause(row["id"])
            if row.get("端点地址") == "https://e2.example":
                resume(row["id"])
        retry, _ = submit_lease("LEAS-R25-RETRY", request_no="R25", endpoint="E2")
        result, msg = confirm_lease(retry["id"])
        assert result is None and "重复建立可执行租约" in msg
        assert get_receipt("R25")["受理端点"] == "E1"

        # 独立的 R26 不受影响，可正常受理
        r26, _ = submit_lease("LEAS-R26-1", request_no="R26", endpoint="E2")
        result, msg = confirm_lease(r26["id"])
        assert result is not None
        assert get_receipt("R26") is None or get_receipt("R26")["status"] != "待分流"

    def test_not_started_proof_frees_request_and_late_reply_keeps_single(self):
        """R27：E1 拒绝开始并补交未开始证明，原请求可在 E2 继续；晚到的 E1 受理答复不得变回双份。"""
        e1 = make_endpoint("https://e1.example", state="已暂停")
        make_endpoint("https://e2.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R27-1", request_no="R27", endpoint="E1")
        assert confirm_lease(lease["id"])[0] is None
        confirm_routing(make_routing_rule()["id"])
        resume(e1["id"])
        confirmed, _ = confirm_lease(lease["id"])
        assert confirmed is not None
        assert get_receipt("R27")["status"] == "已受理"

        # E1 补交未开始证明（回执模块）
        proof, _ = CallbackService().create_entry({
            "回执编号": "CALL-R27-1", "关联租约": "LEAS-R27-1", "关联请求": "R27",
            "受理端点": "E1", "回执状态": "未开始", "证明材料": "拒绝开始凭据-001",
            "回执时间": "2026-12-04 09:30", "负责人": "经办人", "附注": "",
        })
        result, msg = confirm_callback(proof["id"])
        assert result is not None and "可继续" in msg
        receipt = get_receipt("R27")
        assert receipt["status"] == "可继续" and receipt["受理端点"] == ""

        # 经办人持原请求到 E2 继续办理：可继续回执经恢复派发动作重新进入待受理
        result, _ = DispatchService().run_action(receipt["id"], "恢复派发")
        assert result is not None and get_receipt("R27")["status"] == "待受理"

        l2, _ = submit_lease("LEAS-R27-E2", request_no="R27", endpoint="E2")
        result, msg = confirm_lease(l2["id"])
        assert result is not None and get_receipt("R27")["受理端点"] == "E2"

        # 晚到的 E1 受理答复不能让同一请求变回双份
        reply, _ = CallbackService().create_entry({
            "回执编号": "CALL-R27-2", "关联租约": "LEAS-R27-1", "关联请求": "R27",
            "受理端点": "E1", "回执状态": "受理答复", "证明材料": "迟到回包",
            "回执时间": "2026-12-04 09:45", "负责人": "经办人", "附注": "",
        })
        result, msg = confirm_callback(reply["id"])
        assert result is not None and "晚到" in msg
        receipt = get_receipt("R27")
        assert receipt["status"] == "已受理" and receipt["受理端点"] == "E2"

    def test_late_failure_feedback_does_not_revoke_accepted_request(self):
        """端点恢复后才到达的失败反馈不能撤掉已受理请求。"""
        e2 = make_endpoint("https://e1.example", state="已暂停")
        make_endpoint("https://e2.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R28-1", request_no="R28", endpoint="E2")
        assert confirm_lease(lease["id"])[0] is None
        confirm_routing(make_routing_rule()["id"])
        resume(e2["id"])
        confirm_lease(lease["id"])
        assert get_receipt("R28")["status"] == "已受理"

        feedback, _ = CallbackService().create_entry({
            "回执编号": "CALL-R28-1", "关联租约": "LEAS-R28-1", "关联请求": "R28",
            "受理端点": "E1", "回执状态": "失败反馈", "证明材料": "恢复后才到达的失败回包",
            "回执时间": "2026-12-04 09:40", "负责人": "经办人", "附注": "",
        })
        result, msg = confirm_callback(feedback["id"])
        assert result is not None and "保持有效" in msg
        receipt = get_receipt("R28")
        assert receipt["status"] == "已受理" and receipt["受理端点"] == "E2"
        assert "失败反馈" in receipt["附注"]


class TestDispatchGuards:
    def test_duplicate_request_registration_rejected(self):
        """同一请求编号的待分流回执不得重复登记。"""
        make_endpoint("https://e1.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R29-1", request_no="R29")
        confirm_lease(lease["id"])
        entry, missing = DispatchService().create_entry({
            "请求编号": "R29", "任务类型": "A类任务", "受理依据": "依据",
        })
        assert entry is None and missing and "重复登记" in missing[0]

    def test_claim_requires_dispatched_qualification(self):
        """待分流状态未派发的回执不能被端点直接受理。"""
        # 两个端点都暂停，先制造 R30 待分流回执
        make_endpoint("https://e1.example", state="已暂停")
        make_endpoint("https://e2.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R30-1", request_no="R30")
        confirm_lease(lease["id"])  # 挂起生成 R30 待分流回执
        assert get_receipt("R30")["status"] == "待分流"
        # 恢复 E1 但跳过路由确认：回执仍是待分流，不能直接受理
        for row in EndpointService().rows():
            if row.get("端点地址") == "https://e1.example":
                resume(row["id"])
        l2, _ = submit_lease("LEAS-R30-E1", request_no="R30", endpoint="E1")
        result, msg = confirm_lease(l2["id"])
        assert result is None and "尚未经路由规则确认派发" in msg
        assert get_receipt("R30")["status"] == "待分流"

    def test_routing_issues_single_qualification_per_receipt(self):
        """同一回执经两次规则确认只签发一份派发资格。"""
        make_endpoint("https://e1.example", state="已暂停")
        lease, _ = submit_lease("LEAS-R31-1", request_no="R31")
        confirm_lease(lease["id"])
        rule1 = make_routing_rule()
        result, _ = confirm_routing(rule1["id"])
        assert result is not None
        rule2 = make_routing_rule()
        result2, _ = confirm_routing(rule2["id"])
        # 第二次确认采用下一条待分流（无则失败），R31 的资格编号保持不变
        receipt = get_receipt("R31")
        assert receipt["派发资格"] == "DISP-R31"
        if result2 is not None:
            assert result2["关联回执"] != "R31"
