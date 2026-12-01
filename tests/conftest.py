"""pytest 公共夹具：使用临时数据目录创建 Flask 应用，不碰仓库 data/。"""
import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.web import create_app  # noqa: E402

DEMO_CSV = ROOT / "demo" / "刷卡样例.csv"

# 极小但含明确跨站同卡、跨日同卡、组内多次刷卡的样例
CROSS_CSV = """日期,车站,卡片代号
2026-11-01,中心站,C001
2026-11-01,东郊站,C001
2026-11-01,中心站,C002
2026-11-02,中心站,C001
2026-11-02,西站,C003
"""

BAD_HEADER_CSV = """日期,车站
2026-11-01,中心站
2026-11-01,东郊站
"""

FREQS = {"day": 100.0, "station": 60.0, "day_station": 40.0, "full": 10.0}


@pytest.fixture
def app(tmp_path):
    application = create_app(
        data_dir=tmp_path / "data",
        demo_csv=DEMO_CSV,
        secret_key="pytest-secret",
    )
    application.config["TESTING"] = True
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def post_trial(client, csv_text=CROSS_CSV, cap=4, freqs=None, demo=False,
               filename="swipes.csv"):
    """通过真实 HTTP 表单提交试算，返回 trial 批次 id。"""
    freqs = freqs or FREQS
    data = {
        "cap": str(cap),
        "freq_day": str(freqs["day"]),
        "freq_station": str(freqs["station"]),
        "freq_day_station": str(freqs["day_station"]),
        "freq_full": str(freqs["full"]),
        "source": "demo" if demo else "upload",
    }
    if not demo:
        data["csv"] = (io.BytesIO(csv_text.encode("utf-8")), filename)
    resp = client.post("/trial", data=data, content_type="multipart/form-data")
    assert resp.status_code == 302, f"trial 未重定向：{resp.status_code}\n{resp.data.decode()[:800]}"
    location = resp.headers["Location"]
    return int(location.rsplit("/", 1)[-1])


def commit_trial(client, batch_id):
    return client.post(f"/commit/{batch_id}")


def api_query(client, batch_id, qid, **params):
    qs = {"batch": batch_id, "q": qid}
    qs.update({k: v for k, v in params.items() if v is not None})
    resp = client.get("/api/query", query_string=qs)
    assert resp.status_code == 200, resp.data.decode()
    return resp.get_json()
