"""优先桶（Layer 0）分类测试

覆盖:
1. 关键词边界: "GTA" 命中 "GTA6"，但不命中 "AGTA"
2. 四种命中维度: 标题 / 标签 / UP主 mid / 分区 tid
3. 优先桶压过 UP 主白名单（白名单UP主的 GTA 视频不能被判成游戏实况）
4. 通用性: 新增同类窄桶只改配置，不改代码
5. 真实数据回归: 标签噪音不会把"游戏杂谈"拉进 GTA 桶
"""

from pathlib import Path

import pytest

from config import BiliConfig
from models import BiliVideo, BiliUP
from classifier import (
    FunnelClassifier,
    PriorityBucketClassifier,
    _keyword_hit,
)

WHITELIST_UP_MID = 423895  # 怕上火暴王老菊 → tmp_游戏实况
WHITELIST_UP_NAME = "怕上火暴王老菊"


def _config(llm_enabled: bool = False) -> BiliConfig:
    cfg = BiliConfig()
    if not llm_enabled:
        cfg.LLM_API_URL = ""  # 测试不触网
    return cfg


def _video(title: str, tags: str = "", mid: int = 0, name: str = "",
           tid: int = 0) -> BiliVideo:
    v = BiliVideo(bvid="BVtest", title=title, upper=BiliUP(mid=mid, name=name))
    v._tags = tags
    v._tid = tid
    return v


# ─── 1. 关键词边界 ────────────────────────────────────────────

@pytest.mark.parametrize("text,keyword,expected", [
    ("GTA6 最新实机演示", "GTA", True),
    ("【GTAOL】洛圣都日常", "GTA", True),
    ("GTASA 怀旧", "GTA", True),
    ("AGTA 是什么梗", "GTA", False),
    ("我的侠盗猎车手回忆", "侠盗猎车", True),
    ("Grand Theft Auto VI 预告", "Grand Theft Auto", True),
    ("", "GTA", False),
    ("GTA6", "", False),
])
def test_keyword_boundary(text, keyword, expected):
    assert _keyword_hit(text, keyword) is expected


# ─── 2. 四种命中维度 ──────────────────────────────────────────

def test_match_by_title():
    clf = PriorityBucketClassifier(_config().PRIORITY_BUCKETS)
    assert clf.classify(_video("GTA6 第三个预告片细节盘点")) == "tmp_GTA"


def test_match_by_tag():
    rules = [{"name": "tmp_测试桶", "title_keywords": [], "tag_keywords": ["黑神话"]}]
    clf = PriorityBucketClassifier(rules)
    assert clf.classify(_video("周末随便聊聊", tags="游戏,黑神话,单机")) == "tmp_测试桶"
    assert clf.classify(_video("周末随便聊聊", tags="游戏,单机")) is None


def test_match_by_up_mid():
    rules = [{"name": "tmp_测试桶", "title_keywords": [], "ups": [123456]}]
    clf = PriorityBucketClassifier(rules)
    assert clf.classify(_video("随便一个标题", mid=123456)) == "tmp_测试桶"
    assert clf.classify(_video("随便一个标题", mid=999)) is None


def test_match_by_tid():
    rules = [{"name": "tmp_测试桶", "title_keywords": [], "tids": [17]}]
    clf = PriorityBucketClassifier(rules)
    assert clf.classify(_video("随便一个标题", tid=17)) == "tmp_测试桶"
    assert clf.classify(_video("随便一个标题", tid=4)) is None


def test_invalid_video_ignored():
    clf = PriorityBucketClassifier(_config().PRIORITY_BUCKETS)
    v = _video("GTA6 预告")
    v.attr = 9  # 失效视频
    assert clf.classify(v) is None


# ─── 3. 优先桶压过 UP 白名单 ──────────────────────────────────

def test_priority_beats_up_whitelist():
    cfg = _config()
    funnel = FunnelClassifier(cfg)

    gta = _video("GTA5 全流程实况 第1期", mid=WHITELIST_UP_MID, name=WHITELIST_UP_NAME)
    normal = _video("赛博朋克2077 全流程实况 第1期",
                    mid=WHITELIST_UP_MID, name=WHITELIST_UP_NAME)

    result = funnel.classify_all([gta, normal])

    assert result.get("tmp_GTA") == [gta], "白名单UP主的GTA视频应被优先桶截获"
    assert result.get("tmp_游戏实况") == [normal], "非GTA视频仍走白名单"


def test_tag_noise_does_not_pull_into_gta():
    """标签里有 GTA 但标题无关的游戏杂谈，不应进 GTA 桶"""
    cfg = _config()
    funnel = FunnelClassifier(cfg)
    v = _video("为什么越来越多的游戏公司不再使用自研引擎",
               tags="单机游戏,R星,GTA,游戏杂谈,虚幻引擎")
    result = funnel.classify_all([v])
    assert "tmp_GTA" not in result


# ─── 4. 通用性: 新增窄桶只改配置 ─────────────────────────────

def test_new_bucket_only_needs_config():
    cfg = _config()
    cfg.PRIORITY_BUCKETS = cfg.PRIORITY_BUCKETS + [{
        "name": "tmp_测试桶",
        "title_keywords": ["黑神话"],
        "tag_keywords": [],
        "ups": [],
        "tids": [],
    }]
    cfg.BUCKET_NAMES = cfg.BUCKET_NAMES + ["tmp_测试桶"]

    funnel = FunnelClassifier(cfg)
    v = _video("黑神话悟空 全boss无伤", mid=WHITELIST_UP_MID, name=WHITELIST_UP_NAME)
    result = funnel.classify_all([v])

    assert result.get("tmp_测试桶") == [v]
    assert "tmp_游戏实况" not in result


def test_gta_bucket_registered():
    cfg = _config()
    assert "tmp_GTA" in cfg.BUCKET_NAMES
    assert cfg.BUCKET_NAMES[-1] == "tmp_待分类", "兜底桶应排在最后"
    assert cfg.DEFAULT_BUCKET == "tmp_待分类"


# ─── 5. 真实数据回归 ─────────────────────────────────────────

REAL_CSV = Path(__file__).parent / "output" / "videos.csv"


@pytest.mark.skipif(not REAL_CSV.exists(), reason="缺少 output/videos.csv")
def test_real_data_hits():
    import pandas as pd

    df = pd.read_csv(REAL_CSV, dtype={"up_mid": "Int64"})
    clf = PriorityBucketClassifier(_config().PRIORITY_BUCKETS)

    hits = []
    for _, row in df.iterrows():
        v = _video(
            title=str(row.get("title", "") or ""),
            tags=str(row.get("tags", "") or ""),
            mid=int(row.get("up_mid", 0) or 0),
            name=str(row.get("up_name", "") or ""),
            tid=int(row.get("tid", 0) or 0),
        )
        if clf.classify(v) == "tmp_GTA":
            hits.append(v)

    print(f"\n[真实数据] GTA 命中 {len(hits)} 条:")
    for v in hits:
        print(f"  - [{v.upper.name}] {v.title[:60]}")

    assert len(hits) >= 20, "GTA 视频数量异常偏少，检查规则是否失效"

    # 每条命中都必须在标题里有 GTA 特征词（标签噪音不应生效）
    for v in hits:
        assert _keyword_hit(v.title, "GTA") or _keyword_hit(v.title, "侠盗猎车") \
            or _keyword_hit(v.title, "Grand Theft Auto") or _keyword_hit(v.title, "洛圣都") \
            or _keyword_hit(v.title, "Los Santos") or _keyword_hit(v.title, "罪恶都市") \
            or _keyword_hit(v.title, "Vice City") or _keyword_hit(v.title, "圣安地列斯") \
            or _keyword_hit(v.title, "San Andreas"), f"命中但标题无特征词: {v.title}"
