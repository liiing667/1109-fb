import os
import sys

# 让测试无需安装即可导入仓库根目录下的 archive_copy 包
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from archive_copy.app import create_app  # noqa: E402
from archive_copy.db import get_connection  # noqa: E402
from archive_copy.seed import seed_demo  # noqa: E402


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "test_archive.sqlite")


@pytest.fixture()
def conn(db_path):
    connection = get_connection(db_path)
    seed_demo(connection)
    connection.commit()
    yield connection
    connection.close()


@pytest.fixture()
def seed_ids(conn):
    # seed_demo 的返回值在 conn fixture 内部，这里重新查一遍关键 ID
    rows = {
        "alice": conn.execute(
            "SELECT id FROM users WHERE username='alice'"
        ).fetchone()["id"],
        "bob": conn.execute(
            "SELECT id FROM users WHERE username='bob'"
        ).fetchone()["id"],
        "source_id": conn.execute(
            "SELECT id FROM applications ORDER BY id LIMIT 1"
        ).fetchone()["id"],
    }
    atts = conn.execute(
        "SELECT id, name FROM attachments ORDER BY id"
    ).fetchall()
    rows["att_by_name"] = {r["name"]: r["id"] for r in atts}
    rems = conn.execute("SELECT id, text FROM remarks ORDER BY id").fetchall()
    rows["remark_by_text"] = {r["text"]: r["id"] for r in rems}
    return rows


@pytest.fixture()
def app(db_path):
    application = create_app(db_path)
    application.config.update(TESTING=True)
    return application


@pytest.fixture()
def client(app):
    return app.test_client()
