"""Flask 管理端：复制归档材料为新申请。

路由一览：
* ``/``                         申请列表
* ``/applications/<id>``        申请详情（成功/失败后均可复查原件）
* ``/applications/<id>/copy``   复制管理表单（GET 渲染 / POST 提交）
* ``/applications/<id>/batches`` 复制审计批次（成功与失败尝试都在）
* ``/notifications``            边侧通知
* ``/login/<user_id>``          切换当前管理员（演示权限差异）
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any

from flask import Flask, flash, g, redirect, render_template, request, session, url_for

from . import db
from .forms import CopyApplicationForm
from .service import (
    CopyError,
    SourceSnapshot,
    copy_application,
    get_application_detail,
    list_copy_batches,
    load_source_for_form,
    reject_copy,
)


def create_app(db_path: str = ":memory:") -> Flask:
    app = Flask(
        __name__,
        template_folder=os.path.join(os.path.dirname(__file__), "templates"),
    )
    app.config["SECRET_KEY"] = "archive-copy-demo-secret"
    app.config["DB_PATH"] = db_path

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = db.get_connection(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(exc: BaseException | None) -> None:
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    def current_actor() -> sqlite3.Row | None:
        user_id = session.get("user_id")
        if not user_id:
            return None
        return db.get_user(get_db(), user_id)

    @app.before_request
    def inject_sidebar() -> None:
        actor = current_actor()
        g.actor = actor
        if actor is not None:
            g.notifications = db.list_notifications(get_db(), actor["id"])
        else:
            g.notifications = []

    # ----------------------------------------------------------- 会话/入口

    @app.route("/login/<int:user_id>", methods=["POST"])
    def login(user_id: int):
        user = db.get_user(get_db(), user_id)
        if user is None:
            flash("用户不存在", "error")
            return redirect(url_for("index"))
        session["user_id"] = user_id
        flash(f"已切换为管理员 {user['username']}", "success")
        return redirect(request.referrer or url_for("index"))

    @app.route("/logout", methods=["POST"])
    def logout():
        session.pop("user_id", None)
        flash("已退出", "success")
        return redirect(url_for("index"))

    @app.route("/")
    def index():
        conn = get_db()
        apps = list(conn.execute(
            """SELECT a.*, u.username AS owner_name
               FROM applications a JOIN users u ON u.id = a.owner_id
               ORDER BY a.id"""
        ))
        users = list(conn.execute("SELECT * FROM users ORDER BY id"))
        return render_template("index.html", apps=apps, users=users)

    # ----------------------------------------------------------- 详情复查

    @app.route("/applications/<int:application_id>")
    def detail(application_id: int):
        conn = get_db()
        data = get_application_detail(conn, application_id)
        if data is None:
            flash("申请不存在", "error")
            return redirect(url_for("index"))
        batches = list_copy_batches(conn, application_id)
        source = None
        if data["application"]["source_id"]:
            source = get_application_detail(
                conn, data["application"]["source_id"]
            )
        return render_template(
            "detail.html", data=data, batches=batches, source=source
        )

    @app.route("/applications/<int:application_id>/batches")
    def batches(application_id: int):
        conn = get_db()
        rows = list_copy_batches(conn, application_id)
        parsed = [
            {
                "row": row,
                "snapshot": SourceSnapshot.from_json(row["source_snapshot"]),
            }
            for row in rows
        ]
        return render_template(
            "batches.html", application_id=application_id, batches=parsed
        )

    # ----------------------------------------------------------- 复制表单

    @app.route("/applications/<int:source_id>/copy", methods=["GET", "POST"])
    def copy(source_id: int):
        actor = current_actor()
        if actor is None:
            flash("请先选择一位管理员登录", "error")
            return redirect(url_for("index"))
        conn = get_db()

        if request.method == "GET":
            try:
                page = load_source_for_form(conn, source_id, actor)
            except CopyError as exc:
                flash(str(exc), "error")
                return redirect(url_for("index"))
            form = CopyApplicationForm()
            # 预填来自来源的默认值；页面允许清空，提交后以页面值为准
            form.title.data = page["source"]["title"]
            form.body.data = page["source"]["body"]
            return render_template(
                "copy.html",
                page=page,
                form=form,
                snapshot_raw=page["snapshot"].to_json(),
            )

        # POST：先以来源当前可选范围构造表单（勾选项必须来自页面合法选项）
        try:
            page = load_source_for_form(conn, source_id, actor)
        except CopyError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))

        # 合法选项限定为“属于该来源”的条目；是否有权限、是否已撤回等
        # 安全判定交给服务层，以便拒绝时也能留下失败审计与边侧通知。
        attachment_choices = [item["row"]["id"] for item in page["attachments"]]
        remark_choices = [item["row"]["id"] for item in page["remarks"]]
        form = CopyApplicationForm.from_request(
            request, attachment_choices, remark_choices
        )

        if not form.validate():
            for err in form.errors:
                flash(err, "error")
            return render_template(
                "copy.html",
                page=page,
                form=form,
                snapshot_raw=form.snapshot_raw,
            ), 400
        snapshot = SourceSnapshot.from_json(form.snapshot_raw)

        try:
            new_id = copy_application(
                conn,
                source_id=source_id,
                actor_id=actor["id"],
                form=form.to_service_data(),
                snapshot=snapshot,
            )
        except CopyError as exc:
            # 业务事务已回滚：单独登记失败审计 + 边侧通知
            reject_copy(
                conn,
                source_id=source_id,
                actor_id=actor["id"],
                form=form.to_service_data(),
                snapshot=snapshot,
                reason=str(exc),
            )
            flash(f"复制被拒绝：{exc}", "error")
            return redirect(url_for("detail", application_id=source_id))

        flash(f"复制成功，新申请 #{new_id} 已创建为草稿", "success")
        return redirect(url_for("detail", application_id=new_id))

    @app.route("/notifications")
    def notifications():
        return render_template("notifications.html")

    @app.errorhandler(404)
    def not_found(err: Any):
        return render_template("error.html", message="页面不存在"), 404

    return app
