from datetime import timedelta

from app.workflow import FETCH_HEARTBEAT_TIMEOUT, FETCH_START_TO_CLOSE_TIMEOUT


def test_the_crawl_ceiling_leaves_room_inside_the_24h_workflow_limit():
    """A ~80k-model workspace needs ~13h at 60 requests/min, so 8h cannot finish
    it. The workflow's own limit is 24h; transform and publish follow the crawl."""
    assert timedelta(hours=13) < FETCH_START_TO_CLOSE_TIMEOUT <= timedelta(hours=20)


def test_a_hung_crawl_is_still_detected_in_minutes():
    assert FETCH_HEARTBEAT_TIMEOUT <= timedelta(minutes=5)
