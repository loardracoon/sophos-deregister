from pathlib import Path

TEMPLATE = (Path(__file__).parent.parent / "template.yaml").read_text()


def test_async_retries_disabled():
    # A retried reconcile would delete another MAX_DELETES_PER_RUN batch; failed events go straight to the DLQ.
    assert "MaximumRetryAttempts: 0" in TEMPLATE


def test_cloudtrail_lookup_allowed():
    assert "cloudtrail:LookupEvents" in TEMPLATE


def test_tag_strategy_requires_tag_key_rule():
    assert "Rules:" in TEMPLATE and "TagStrategyNeedsKey" in TEMPLATE
