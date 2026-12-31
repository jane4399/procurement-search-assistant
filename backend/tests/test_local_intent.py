"""Offline, synthetic regression checks. No real queries or supplier records."""
import pytest

from app import local_intent


# Development set used to tune the thresholds, including short follow-ups in
# an active search. These are not estimates of production accuracy.
POSITIVE = [
    ("Which vendor should I contact first?", "recommend"),
    ("Who can supply these parts?", "recommend"),
    ("优先联系哪一家供应商？", "recommend"),
    ("推荐一下靠谱的商家", "recommend"),
    ("Can you compare these suppliers?", "compare"),
    ("What are the pros and cons of the top two?", "compare"),
    ("请对比这两家供应商", "compare"),
    ("这几家各有什么优缺点？", "compare"),
    ("Who is cheapest?", "price"),
    ("How many cases do we need for 250 EA?", "price"),
    ("What's the total cost for 80 units?", "price"),
    ("这次采购谁的单价最低？", "price"),
    ("一共需要买几箱？", "price"),
    ("Which supplier has the shortest lead time?", "delivery"),
    ("Can they deliver by Friday?", "delivery"),
    ("谁能按时到货？", "delivery"),
    ("预计几天能送到？", "delivery"),
    ("What about backup suppliers?", "alternatives"),
    ("Our usual vendor is out of stock. Now what?", "alternatives"),
    ("常用商家都没货了怎么办？", "alternatives"),
    ("还有哪些备选供应商？", "alternatives"),
    ("Draft an RFQ", "rfq"),
    ("Write a request for a quotation", "rfq"),
    ("可以起草一封询价邮件吗？", "rfq"),
    ("帮忙写英文询价函", "rfq"),
]

# Generic supplier mentions are not a request for a recommendation. A draft is
# supported, but sending it, placing orders and editing records are not.
NEGATIVE = [
    "", "???", "xyzzy", "Vendor?", "What about this?", "帮我看看", "供应商",
    "What is the weather tomorrow?", "Compare two movies", "Recommend a novel",
    "Who is the US president?", "给我讲个故事", "今天的天气如何？", "推荐一本书",
    "Delete vendor notes", "Place an order with the cheapest supplier",
    "Send the RFQ now", "把询价邮件发给供应商", "删除供应商", "直接下单",
    "Cheapest or fastest?", "Price and lead time?", "价格和交期呢？", "哪家最便宜又能按时到货？",
]


# Separate check written after fixing the corpus and thresholds. One English
# and one Chinese paraphrase per task, plus unsupported and ambiguous input.
HELD_OUT = [
    ("Who should we call for this replacement part?", "recommend"),
    ("哪家公司有现货可以供货？", "recommend"),
    ("Could you show me a side-by-side comparison of my options?", "compare"),
    ("这些供应商的优缺点是什么？", "compare"),
    ("How much would six packs cost in total?", "price"),
    ("哪个卖家最便宜？", "price"),
    ("Would the shipment arrive on time?", "delivery"),
    ("周五前可以送到吗？", "delivery"),
    ("Can you suggest an alternative vendor?", "alternatives"),
    ("如果缺货还有其他商家吗？", "alternatives"),
    ("Prepare a quote request for these gloves.", "rfq"),
    ("请替我起草一个询价函。", "rfq"),
    ("Who will win the next election?", "clarify"),
    ("Compare the latest phones", "clarify"),
    ("What about tomorrow?", "clarify"),
    ("Can you email the supplier directly?", "clarify"),
    ("报价和交期都要看", "clarify"),
    ("帮忙订一张机票。", "clarify"),
    ("最快的火车是哪趟？", "clarify"),
    ("更新供应商的联系方式", "clarify"),
]


def test_held_out_routing():
    # Prefer asking for clarification over guessing the wrong task. Keep the
    # original baseline of nine supported routes; reject all eight negatives.
    routed = 0
    for question, expected in HELD_OUT:
        actual = local_intent.classify(question)
        assert actual in (expected, "clarify"), question
        routed += actual != "clarify"
    assert routed >= 9


@pytest.mark.parametrize(("question", "expected"), POSITIVE)
def test_supported_intent(question, expected):
    assert local_intent.classify(question) == expected


@pytest.mark.parametrize("question", NEGATIVE)
def test_abstains(question):
    assert local_intent.classify(question) == "clarify"


def test_regression_phrases_are_not_training_examples():
    examples = {phrase.casefold() for phrases in local_intent._EXAMPLES.values() for phrase in phrases}
    development = {question.casefold() for question, _ in POSITIVE} | {question.casefold() for question in NEGATIVE}
    held_out = {question.casefold() for question, _ in HELD_OUT}
    assert examples.isdisjoint(development)
    assert (examples | development).isdisjoint(held_out)
