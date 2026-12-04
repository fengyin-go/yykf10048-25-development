"""回执核验领域服务。

回执分三类回写待分流与租约：
- 失败反馈：只能留痕，端点恢复后才到达的失败反馈不能撤掉已受理请求；
- 未开始证明：明确该次受理未开始且以后也不会开始，释放受理资格，
  原请求可到其他端点继续办理；
- 受理答复：晚到的受理答复不得让同一请求变回双份受理。
"""
from __future__ import annotations

from app.services.base import BaseModuleService

# 回执状态到处理方式的映射，登记后确认时据此驱动跨模块状态。
PROOF_NOT_STARTED = "未开始"
FEEDBACK_FAILURE = "失败反馈"
REPLY_ACCEPTED = "受理答复"


class CallbackService(BaseModuleService):
    MODULE = "callback"
    ENTITY = "回执"
    OPERATION_TERM = "回执确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "回执编号", "关联租约", "回执状态", "关联请求", "受理端点",
        "证明材料", "回执时间", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["回执编号", "关联租约", "回执状态"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"回执确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    @staticmethod
    def _dispatch_service():
        from app.services.dispatch import DispatchService
        return DispatchService()

    def _run_action(self, entry_id: int, action: str):
        entry = self.find(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action != "回执确认":
            return super()._run_action(entry_id, action)

        entry["status"] = "已确认"
        entry["pending"] = False
        cross_message = self._apply_to_dispatch(entry)
        if cross_message:
            entry["附注"] = f"{entry.get('附注', '')} {cross_message}".strip()
        self.after_action(entry, action)
        return entry, f"{self.ENTITY}已{action}：{cross_message or '核验完成'}"

    def _apply_to_dispatch(self, entry: dict) -> str:
        request_no = str(entry.get("关联请求") or "").strip()
        endpoint = str(entry.get("受理端点") or "").strip()
        kind = str(entry.get("回执状态") or "").strip()
        proof = str(entry.get("证明材料") or "").strip()
        if not request_no:
            return "回执未关联待分流请求，仅做本模块核验"

        dispatch = self._dispatch_service()
        receipt = dispatch.find_by_request(request_no)
        if receipt is None:
            return f"未找到请求 {request_no} 的待分流回执，仅做本模块核验"

        if kind == PROOF_NOT_STARTED:
            message = dispatch.mark_not_started(receipt, endpoint, proof or "未开始证明")
            self._release_lease(request_no)
            return message
        if kind == FEEDBACK_FAILURE:
            return dispatch.apply_failure_feedback(
                receipt, endpoint, proof or "端点暂不可用失败反馈"
            )
        if kind == REPLY_ACCEPTED:
            return dispatch.apply_accept_reply(receipt, endpoint)
        return "回执状态未声明跨模块处理，仅做本模块核验"

    @staticmethod
    def _release_lease(request_no: str) -> None:
        """未开始证明采信后撤回原租约，使原请求可在其他端点重新建立可执行租约。"""
        from app.store import store
        for lease in store.rows("lease"):
            if lease.get("关联回执") == request_no and lease.get("status") in ("已确认", "已开始"):
                lease["status"] = "已撤回"
                lease["pending"] = False
                lease["abnormal"] = True
                lease["附注"] = (
                    f"{lease.get('附注', '')} 受理端点补交未开始证明，租约撤回".strip()
                )
