def method_plan(evidence, title="团队分工先明确责任"):
    return {"methodVersion": "dbs-full-title-v1", "contentPromise": "明确团队分工的执行责任",
        "audience": "需要明确分工的团队负责人",
        "anchors": [{"quote": evidence, "use": "保留团队分工的具体问题"}],
        "angles": [{"topic": "怎样明确执行责任", "audience": "团队负责人",
                    "whyCare": "看完可以了解责任如何落实", "evidence": evidence, "titleExample": title}],
        "selectedAngle": 0, "baselineComparison": "用原文实际讲清的执行责任表达主题"}
