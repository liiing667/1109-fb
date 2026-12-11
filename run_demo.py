"""启动演示：python run_demo.py（使用 /tmp/archive_demo.sqlite）。"""
from archive_copy.app import create_app
from archive_copy.db import get_connection
from archive_copy.seed import seed_demo

DB_PATH = "/tmp/archive_demo.sqlite"

if __name__ == "__main__":
    import os

    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    conn = get_connection(DB_PATH)
    ids = seed_demo(conn)
    conn.commit()
    conn.close()
    print("演示数据：", ids)
    app = create_app(DB_PATH)
    app.run(debug=True, port=5000)
