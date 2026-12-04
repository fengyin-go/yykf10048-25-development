"""租约分配领域服务。

恢复后的端点凭待分流回执，用租约登记受理原执行请求：
- 提交登记时若无可用接收端点，不直接失败，而是挂起并保留原请求生成待分流回执；
- 确认租约时对回执做抢占式受理，同一请求全流程只允许一份可执行租约；
- 受理结果回写分流待办；已开始（含离线）的租约不允许再为同一请求建立可执行租约。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class LeaseService(BaseModuleService):
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "租约编号", "任务类型", "分配时间", "过期时间",
        "受理端点", "关联回执", "受理依据", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已开始", "已确认", "已撤回"]
    ACTION_RULES = {
        "租约确认": "已确认",
        "开始执行": "已开始",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---- 跨模块读取 ----

    @staticmethod
    def _endpoint_service():
        from app.services.endpoint import EndpointService
        return EndpointService()

    @staticmethod
    def _dispatch_service():
        from app.services.dispatch import DispatchService
        return DispatchService()

    def _dispatch_rows(self):
        from app.store import store
        return store.rows("dispatch")

    def _receipt_for(self, request_no: str):
        return next(
            (row for row in self._dispatch_rows() if row.get("请求编号") == request_no),
            None,
        )

    def _executable_lease_for_request(self, request_no: str, exclude_id: int | None = None):
        """同一请求编号已存在的可执行（已确认或已开始、未撤回）租约。"""
        return next(
            (
                row for row in self.rows()
                if row.get("关联回执") == request_no
                and row.get("status") in ("已确认", "已开始")
                and row.get("id") != exclude_id
            ),
            None,
        )

    def after_create(self, entry):
        from app.store import store
        ttype = entry.get("任务类型", "")
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                rem = int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def _run_action(self, entry_id: int, action: str):
        entry = self.find(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action not in self.ACTION_RULES:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "租约确认":
            return self._confirm_lease(entry)
        if action == "开始执行":
            if entry.get("status") != "已确认":
                return None, "仅已确认租约可开始执行"
            entry["status"] = "已开始"
            entry["pending"] = False
            return entry, "租约已开始执行"
        # 提交确认 / 撤回记录沿用通用流转
        target = self.ACTION_RULES[action]
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        self.after_action(entry, action)
        return entry, f"{self.ENTITY}已{action}"

    def _confirm_lease(self, entry: dict):
        request_no = str(entry.get("关联回执") or "").strip()
        endpoint = str(entry.get("受理端点") or "").strip()
        receipt = self._receipt_for(request_no) if request_no else None

        if receipt is None:
            # 无回执的直连受理：必须有可用端点，否则挂起原请求
            if not self._endpoint_service().available_endpoints(entry.get("任务类型", "")):
                return None, self._park(entry, "接收端点已暂停或暂无可用端点，保留原请求等待恢复后重试")
            entry["status"] = "已确认"
            entry["pending"] = False
            self.after_action(entry, action="租约确认")
            return entry, "租约已确认"

        # 凭待分流回执受理：先校验回执派发状态（待分流未派发直接拒绝），
        # 再做同一请求可执行租约的唯一约束，最后抢占受理。
        if receipt.get("status") == "待分流":
            return None, "待分流回执尚未经路由规则确认派发，不能直接受理"
        duplicate = self._executable_lease_for_request(request_no, exclude_id=entry["id"])
        if duplicate is not None:
            return None, (
                f"请求 {request_no} 已存在{duplicate.get('status')}租约"
                f"（编号 {duplicate.get('租约编号')}），不得为同一请求重复建立可执行租约"
            )
        ok, message = self._dispatch_service().claim(receipt, endpoint, str(entry.get("租约编号")))
        if not ok:
            return None, message
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["附注"] = f"{entry.get('附注', '')} 受理结果已回写分流待办".strip()
        self.after_action(entry, action="租约确认")
        return entry, message

    def _park(self, entry: dict, reason: str) -> str:
        """保留原请求的任务类型与受理依据，挂起登记为待分流回执。"""
        receipt = self._dispatch_service().park_request(
            {
                "关联回执": entry.get("关联回执") or f"R{entry['id']}",
                "任务类型": entry.get("任务类型"),
                "受理依据": entry.get("受理依据"),
                "原始请求": self._serialize_original(entry),
                "负责人": entry.get("负责人"),
                "附注": entry.get("附注"),
            },
            reason,
        )
        entry["关联回执"] = receipt["请求编号"]
        entry["status"] = "待确认"
        entry["pending"] = True
        entry["abnormal"] = True
        entry["附注"] = (
            f"{entry.get('附注', '')} 无可用端点，原请求挂起为待分流回执 {receipt['请求编号']}".strip()
        )
        return f"{reason}（回执编号 {receipt['请求编号']}）"

    @staticmethod
    def _serialize_original(entry: dict) -> str:
        kept = {key: entry.get(key, "") for key in ("租约编号", "任务类型", "受理依据", "受理端点")}
        return "；".join(f"{key}={value}" for key, value in kept.items())

    def after_action(self, entry, action):
        from app.store import store
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True})
