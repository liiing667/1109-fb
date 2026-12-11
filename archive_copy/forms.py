"""实际 Flask 管理表单。

环境中未安装 WTForms，这里实现一个轻量但行为一致的表单基类：
从 ``flask.request.form`` 取值、做类型转换与校验、保留用户原始输入
（包括被清空的可选字段），接口形态与 WTForms 接近，便于日后替换。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from flask import Request

from .service import CopyFormData, SourceSnapshot


class ValidationError(ValueError):
    pass


class Field:
    def __init__(self, name: str, label: str, required: bool = False,
                 default: str = ""):
        self.name = name
        self.label = label
        self.required = required
        self.default = default
        self.data: str = default
        self.errors: list[str] = []

    def parse(self, raw: str | None) -> None:
        value = (raw or "").strip()
        if self.required and not value:
            self.errors.append(f"{self.label}不能为空")
        self.data = value


class MultiCheckboxField:
    """多勾选框；未勾选任何项时得到空列表（即“明确删除/不携带”）。"""

    def __init__(self, name: str, label: str,
                 valid_choices: Iterable[int] = ()):
        self.name = name
        self.label = label
        self.valid_choices = set(valid_choices)
        self.data: list[int] = []
        self.errors: list[str] = []

    def parse(self, values: list[str]) -> None:
        result: list[int] = []
        for raw in values:
            try:
                result.append(int(raw))
            except (TypeError, ValueError):
                self.errors.append(f"{self.label} 含非法取值：{raw!r}")
        invalid = [v for v in result if v not in self.valid_choices]
        if invalid:
            self.errors.append(
                f"{self.label} 含本次表单不允许的选项：{sorted(set(invalid))}"
            )
        self.data = result


@dataclass
class CopyApplicationForm:
    """“复制为新申请”管理表单。"""

    title: Field = field(default_factory=lambda: Field("title", "标题", required=True))
    # body 是可选字段：清空后提交必须得到空字符串，而不是回填来源值
    body: Field = field(default_factory=lambda: Field("body", "正文（可选）"))
    attachments: MultiCheckboxField | None = None
    remarks: MultiCheckboxField | None = None
    snapshot_raw: str = ""
    errors: list[str] = field(default_factory=list)

    @classmethod
    def from_request(
        cls, request: Request, attachment_choices: Iterable[int],
        remark_choices: Iterable[int],
    ) -> "CopyApplicationForm":
        form = cls()
        form.title.parse(request.form.get("title"))
        form.body.parse(request.form.get("body"))
        form.attachments = MultiCheckboxField(
            "attachment_ids", "携带的附属条目", set(attachment_choices)
        )
        form.attachments.parse(request.form.getlist("attachment_ids"))
        form.remarks = MultiCheckboxField(
            "remark_ids", "携带的备注", set(remark_choices)
        )
        form.remarks.parse(request.form.getlist("remark_ids"))
        form.snapshot_raw = request.form.get("snapshot", "")
        try:
            # 快照必须能解析，否则拒绝（防止绕过并发检测）
            SourceSnapshot.from_json(form.snapshot_raw)
        except (ValueError, KeyError, TypeError) as exc:
            form.errors.append(f"来源快照无效，请重新打开复制页：{exc}")
        form.errors.extend(
            err for fld in (form.title, form.body, form.attachments, form.remarks)
            for err in fld.errors
        )
        return form

    def validate(self) -> bool:
        return not self.errors

    def to_service_data(self) -> CopyFormData:
        assert self.attachments is not None and self.remarks is not None
        return CopyFormData(
            title=self.title.data,
            body=self.body.data,
            selected_attachment_ids=self.attachments.data,
            selected_remark_ids=self.remarks.data,
        )
