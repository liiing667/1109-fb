"""
printrun —— 印次号申领/发布/归还的幂等工作流与崩溃恢复演示。

组件分层：

* :mod:`printrun.bureau`      外部号源服务（真实系统的边界），持有唯一的
  权威号码池，所有响应都带可复验签名，并为每次网络往返留痕。
* :mod:`printrun.transport`   模拟网络：可注入故障、延迟，以及"晚回执"
  （响应在调用方已经超时之后才真正到达）。
* :mod:`printrun.ledger`      本机持久化台账（SQLite），记录申领意图、
  真实外部回执、在途状态、发布失败审计与恢复流水。
* :mod:`printrun.machine`     运行员日常使用的申领/发布/归还状态机。
* :mod:`printrun.recovery`    独立恢复程序，可在全新进程里只依据台账与
  外部服务的真实回执完成收尾。

设计要点（对应事故复盘结论）：

1. 每个外部操作在**发起网络调用之前**就以幂等键（idempotency key）落盘，
   因此崩溃后台账能区分"还未尝试"与"已经处理过/在途"。
2. 外部服务以幂等键去重，重试不会重复生效，完成过的操作只出现一次。
3. 外部回执（含签名、时间戳、服务端操作标识）逐字持久化；晚到的回执
   进入持久化收件箱，恢复时优先核对，绝不凭猜测重放。
4. 恢复只扫描"未解决"索引；上千条已完成恢复记录不参与检索。
"""

from .bureau import Bureau, Receipt, ReceiptError, RemoteFault
from .transport import Transport, TransportError, TimeoutFault
from .ledger import LocalLedger, LedgerError
from .machine import PrintRunMachine, WorkflowError
from .recovery import OperatorRecovery

__all__ = [
    "Bureau",
    "Receipt",
    "ReceiptError",
    "RemoteFault",
    "Transport",
    "TransportError",
    "TimeoutFault",
    "LocalLedger",
    "LedgerError",
    "PrintRunMachine",
    "WorkflowError",
    "OperatorRecovery",
]
