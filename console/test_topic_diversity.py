#!/usr/bin/env python3
"""AI 选题批次多样性回归测试。"""
from __future__ import annotations

from unittest import mock

import app


def test_topic_plan_covers_categories_and_styles():
    categories = app.vertical_info("shanghai_benefits")["categories"]
    plan = app.build_topic_plan(categories, 10)
    assert len(plan) == 10
    assert all(row["category"] in categories for row in plan)
    assert len({row["category"] for row in plan}) == len(categories)
    assert len({row["style"] for row in plan}) >= 7


def test_title_similarity_rejects_same_template():
    assert app.topic_titles_too_similar(
        "上海本周消费券怎么领，先看这三个条件",
        "上海这周消费券怎么领，先看这三个条件",
    )
    assert not app.topic_titles_too_similar(
        "同一家超市两个平台，100元账单差多少",
        "9.9元套餐到店后，账单为什么变了",
    )


def test_model_batch_filters_near_duplicate_titles():
    similar = []
    titles = [
        "上海本周消费券怎么领，先看这三个条件",
        "上海这周消费券怎么领，先看这三个条件",
        "同一家超市两个平台，100元账单差多少",
        "9.9元套餐到店后，账单为什么变了",
        "月底前到期的停车券，哪些还能核销",
        "周末两个人100元，上海怎么安排",
    ]
    for index, title in enumerate(titles):
        similar.append({
            "title": title,
            "category": "消费券与补贴",
            "title_style": "直接问句" if index < 2 else "账单计算",
            "brief": "- 核对来源和资格\n- 核对有效期\n- 计算到手价\n- 给出核验时间",
            "topic_card": {"goal": "search", "information_gain": "核对公开来源与售价"},
        })

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            import json
            return json.dumps({
                "output_text": json.dumps({"topics": similar}, ensure_ascii=False)
            }).encode("utf-8")

    with mock.patch.object(app, "deepseek_api_key", return_value="test-key"), \
            mock.patch.object(app.urllib.request, "urlopen", return_value=Response()), \
            mock.patch.object(app, "used_topics", return_value=set()), \
            mock.patch.object(app, "audience_for_vertical", return_value="上海读者"):
        result = app.model_topics_fast(
            "a", "shanghai_benefits", count=6)

    assert 1 <= len(result) <= 5
    for index, left in enumerate(result):
        for right in result[index + 1:]:
            assert not app.topic_titles_too_similar(
                left["topic"], right["topic"])


if __name__ == "__main__":
    test_topic_plan_covers_categories_and_styles()
    test_title_similarity_rejects_same_template()
    test_model_batch_filters_near_duplicate_titles()
    print("topic-diversity-ok")
