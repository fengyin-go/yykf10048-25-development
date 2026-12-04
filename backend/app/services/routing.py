"""路由规则领域服务。

规则确认入口必须采用待分流回执：没有处于待分流状态的回执时不能完成确认；
确认时从分流待办取一条回执签发唯一派发资格，端点恢复后据该资格用租约登记受理。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class RoutingService(BaseModuleService):
    MODULE = "routing"
    ENTITY = "路由规则"
    OPERATION_TERM = "规则确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["规则名称", "匹配条件", "目标队列", "关联回执", "优先级", "负责人", "附注"]
    REQUIRED_FIELDS = ["规则名称", "匹配条件", "目标队列"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"规则确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    @staticmethod
    def _dispatch_service():
        from app.services.dispatch import DispatchService
        return DispatchService()

    def _run_action(self, entry_id: int, action: str):
        entry = self.find(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action != "规则确认":
            return super()._run_action(entry_id, action)

        receipt = self._dispatch_service().issue_for_routing(entry)
        if receipt is None:
            return None, "规则确认入口须采用待分流回执，当前没有待分流请求，暂不能确认"
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["关联回执"] = receipt["请求编号"]
        self.after_action(entry, action)
        return entry, (
            f"规则已确认并采用待分流回执 {receipt['请求编号']}，"
            f"派发资格 {receipt.get('派发资格')}"
        )
