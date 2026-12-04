"""接收端点领域服务。

除地址与速率上限外，还登记端点分组（对应可承接的任务类型）与服务状态；
暂停后的端点不再参与待分流请求的受理，恢复后按待分流回执重新派发。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class EndpointService(BaseModuleService):
    MODULE = "endpoint"
    ENTITY = "接收端点"
    OPERATION_TERM = "端点确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "端点地址", "协议类型", "认证方式", "速率上限",
        "端点分组", "服务状态", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["端点地址", "协议类型", "认证方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "端点确认": "已确认",
        "提交确认": "待确认",
        "暂停服务": "已确认",
        "恢复服务": "已确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values):
        entry, missing = super()._create_entry(values)
        if entry is None:
            return entry, missing
        entry.setdefault("端点分组", "")
        if not entry.get("服务状态"):
            entry["服务状态"] = "运行中"
        return entry, []

    def _run_action(self, entry_id: int, action: str):
        entry = self.find(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in ("暂停服务", "恢复服务"):
            if entry.get("status") != "已确认":
                return None, "仅已确认的接收端点可暂停或恢复服务"
            target_state = "已暂停" if action == "暂停服务" else "运行中"
            if entry.get("服务状态") == target_state:
                return None, f"端点当前已是{target_state}状态"
            entry["服务状态"] = target_state
            return entry, f"{self.ENTITY}已{action}"
        return super()._run_action(entry_id, action)

    def available_endpoints(self, task_type: str) -> list[dict]:
        """返回可承接该任务类型的运行中端點：优先同分组匹配，无分组匹配时全体运行中端點兜底。"""
        rows = [
            row for row in self.rows()
            if row.get("status") == "已确认" and row.get("服务状态", "运行中") == "运行中"
        ]
        grouped = [row for row in rows if row.get("端点分组") and task_type in str(row["端点分组"])]
        return grouped or rows
