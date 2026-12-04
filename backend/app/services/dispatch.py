"""待分流回执领域服务。

接收端点目标为空或暂不可用时，原执行请求不在租约侧失败，而是登记为待分流回执，
完整保留任务类型、受理依据与原始请求；端点恢复并经路由规则确认后再由租约登记抢占受理，
受理结果回写本待办。同一请求编号全流程只允许一份有效派发资格、一个受理端点。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService

# 尚未被任何端点受理、仍可继续办理的状态。
OPEN_STATUSES = ("待分流", "待受理", "可继续")
# 已经建立可执行租约的受理状态。
ACCEPTED_STATUSES = ("已受理", "已完成")


class DispatchService(BaseModuleService):
    MODULE = "dispatch"
    ENTITY = "待分流回执"
    OPERATION_TERM = "派发确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "请求编号", "任务类型", "受理依据", "原始请求", "等待原因",
        "派发资格", "受理端点", "租约编号", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["请求编号", "任务类型", "受理依据"]
    STATUS_ORDER = ["待分流", "待受理", "已受理", "可继续", "已完成", "已撤回"]
    ACTION_RULES = {
        "恢复派发": "待受理",
        "补登未开始": "可继续",
        "办理完成": "已完成",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = self._rows()
        request_no = str(values["请求编号"]).strip()
        if any(row.get("请求编号") == request_no for row in rows):
            return None, [f"请求编号 {request_no} 的待分流回执已存在，不得重复登记"]
        entry: dict[str, Any] = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1
        }
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = "待分流"
        entry["pending"] = True
        entry["abnormal"] = False
        entry.setdefault("等待原因", "暂无可用接收端点，等待恢复后重试")
        entry.setdefault("派发资格", "")
        entry.setdefault("受理端点", "")
        entry.setdefault("租约编号", "")
        rows.append(entry)
        self.after_create(entry)
        return entry, []

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.find(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if action == "恢复派发":
            if entry["status"] not in ("待分流", "可继续"):
                return None, "仅待分流或可继续状态的回执可在端点恢复后恢复派发"
            entry["status"] = "待受理"
            entry["pending"] = True
            self._issue_qualification(entry)
        elif action == "补登未开始":
            if entry["status"] != "已受理":
                return None, "仅已受理回执可凭未开始证明改判为可继续"
            entry["status"] = "可继续"
            entry["pending"] = True
        elif action == "办理完成":
            if entry["status"] != "已受理":
                return None, "仅已受理回执可登记办理完成"
            entry["status"] = target
            entry["pending"] = False
            entry["abnormal"] = False
            self.after_action(entry, action)
            return entry, f"{self.ENTITY}已{action}"
        entry["status"] = target
        entry["pending"] = target not in ("已完成", "已撤回")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        self.after_action(entry, action)
        return entry, f"{self.ENTITY}已{action}"

    # ---- 跨模块复用的领域辅助函数（均在调用方的写事务内执行） ----

    def _rows(self) -> list[dict[str, Any]]:
        from app.store import store
        return store.rows(self.MODULE)

    def find_by_request(self, request_no: str) -> dict[str, Any] | None:
        return next(
            (row for row in self._rows() if row.get("请求编号") == request_no),
            None,
        )

    @staticmethod
    def _issue_qualification(entry: dict[str, Any]) -> None:
        if not entry.get("派发资格"):
            entry["派发资格"] = f"DISP-{entry['请求编号']}"

    def park_request(self, values: dict[str, Any], reason: str) -> dict[str, Any]:
        """无可用端点时登记或复用待分流回执，原请求内容原样保留。"""
        request_no = str(values.get("关联回执") or "").strip()
        if not request_no:
            numbers = []
            for row in self._rows():
                tail = str(row.get("请求编号", ""))[1:]
                if tail.isdigit():
                    numbers.append(int(tail))
            request_no = f"R{max(numbers, default=24) + 1}"
        entry = self.find_by_request(request_no)
        if entry is None:
            entry, _ = self._create_entry({
                "请求编号": request_no,
                "任务类型": values.get("任务类型", ""),
                "受理依据": values.get("受理依据", ""),
                "原始请求": values.get("原始请求", ""),
                "等待原因": reason,
                "负责人": values.get("负责人", ""),
                "附注": values.get("附注", ""),
            })
            if entry is None:  # 理论上不会发生：必填值已由租约侧保证
                raise RuntimeError("待分流回执登记失败")
        else:
            entry["等待原因"] = reason
        return entry

    def issue_for_routing(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """路由规则确认时采用一条待分流回执，签发唯一派发资格。"""
        waiting = next(
            (row for row in self._rows() if row.get("status") == "待分流"),
            None,
        )
        if waiting is None:
            return None
        waiting["status"] = "待受理"
        waiting["pending"] = True
        self._issue_qualification(waiting)
        entry["关联回执"] = waiting["请求编号"]
        return waiting

    def claim(
        self,
        receipt: dict[str, Any],
        endpoint: str,
        lease_no: str,
    ) -> tuple[bool, str]:
        """端点凭租约登记受理回执；并发调用由写事务串行化，成功者唯一。"""
        status = receipt.get("status")
        if status == "已受理" or status == "已完成":
            if receipt.get("受理端点") == endpoint:
                return True, "该端点已受理此回执，重复提交保持原受理结果"
            return False, (
                f"待分流请求 {receipt.get('请求编号')} 已由端点 "
                f"{receipt.get('受理端点')} 受理，同一请求只允许一个端点接收"
            )
        if status == "待分流":
            return False, "待分流回执尚未经路由规则确认派发，不能直接受理"
        if status in ("已撤回",):
            return False, "待分流回执已撤回，不能再受理"
        if status not in ("待受理", "可继续"):
            return False, f"回执状态 {status} 不可受理"
        receipt["status"] = "已受理"
        receipt["pending"] = False
        receipt["abnormal"] = False
        receipt["受理端点"] = endpoint
        receipt["租约编号"] = lease_no
        return True, "受理成功，结果已回写分流待办"

    def mark_not_started(self, receipt: dict[str, Any], endpoint: str, proof: str) -> str:
        """收到明确的未开始证明后释放受理资格，经办人可持原请求到其他端点继续办理。"""
        note = f"端点 {endpoint} 补交未开始证明（{proof}），原请求可继续办理"
        if receipt.get("status") in ACCEPTED_STATUSES:
            if receipt.get("受理端点") not in ("", endpoint):
                return f"晚到的未开始证明来自 {endpoint}，当前受理端点为 {receipt.get('受理端点')}，已忽略"
            receipt["status"] = "可继续"
            receipt["pending"] = True
            receipt["附注"] = f"{receipt.get('附注', '')} {note}".strip()
            receipt["受理端点"] = ""
            receipt["租约编号"] = ""
            return "未开始证明已采信，回执改为可继续，原请求可到其他端点办理"
        if receipt.get("status") in OPEN_STATUSES:
            receipt["附注"] = f"{receipt.get('附注', '')} {note}".strip()
            return "回执尚未受理，未开始证明已留痕"
        return "回执已终态，未开始证明已忽略"

    def apply_failure_feedback(self, receipt: dict[str, Any], endpoint: str, detail: str) -> str:
        """失败反馈只能留痕；端点恢复后才到达的失败反馈不得撤掉已受理请求。"""
        note = f"端点 {endpoint} 失败反馈：{detail}"
        receipt["附注"] = f"{receipt.get('附注', '')} {note}".strip()
        if receipt.get("status") in ACCEPTED_STATUSES:
            return "失败反馈晚到，受理中的请求保持有效，不予撤销"
        return "失败反馈已留痕，回执继续等待可用端点"

    def apply_accept_reply(self, receipt: dict[str, Any], endpoint: str) -> str:
        """受理答复回写；晚到且资格已属其他端点时不得制造双份受理。"""
        if receipt.get("status") in ACCEPTED_STATUSES:
            if receipt.get("受理端点") == endpoint:
                return "受理答复与当前受理端点一致，已留痕"
            return (
                f"端点 {endpoint} 的受理答复晚到，请求已由 "
                f"{receipt.get('受理端点')} 受理，不再变更受理归属"
            )
        receipt["附注"] = (
            f"{receipt.get('附注', '')} 端点 {endpoint} 受理答复晚到，回执尚未受理".strip()
        )
        return "受理答复已留痕，回执尚未进入受理"
