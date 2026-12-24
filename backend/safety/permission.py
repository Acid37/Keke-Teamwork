"""命令风险策略，用于 console 工具执行前的静态放行/拒绝。"""

from __future__ import annotations

from backend.safety.command_risk import CommandRisk, classify_command


class PermissionManager:
    """基于风险分级的非交互命令策略。

    不中途等待人工确认：
    - read_only: 自动放行
    - normal:    自动放行
    - dangerous: 默认拒绝；YOLO 模式下放行
    """

    def __init__(self, *, yolo_mode: bool = False):
        self._yolo_mode = yolo_mode

    def check(self, command: str, max_command_risk: str = "dangerous") -> str:
        """返回 allow / deny。

        max_command_risk 为 Agent 的风险预算上限。若命令风险超过此预算，
        直接 deny。例如 max_command_risk="read_only" 的 Agent 不能执行
        任何 normal 或 dangerous 命令。
        """
        if not command.strip():
            return "deny"

        risk = classify_command(command)
        risk_order = {"read_only": 0, "normal": 1, "dangerous": 2}
        budget = risk_order.get(max_command_risk, 1)
        cmd_risk = risk_order.get(risk.value, 1)
        if cmd_risk > budget:
            return "deny"

        if risk == CommandRisk.dangerous and not self._yolo_mode:
            return "deny"
        return "allow"

    def set_yolo_mode(self, enabled: bool) -> None:
        """更新活动会话的高危命令放行策略。"""
        self._yolo_mode = enabled
