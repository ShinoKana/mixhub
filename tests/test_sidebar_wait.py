"""How long the sidebar sleeps before it refreshes for a changed file."""
from mixhub.tui.hubtui.loop import refresh_delay


def test_database_writes_wait_out_the_rest_of_their_interval_instead_of_spinning():
    assert refresh_delay(pending=True, now_due=False, since_poll=0.3) == 0.5
    assert refresh_delay(pending=True, now_due=False, since_poll=0.9) == 0
    assert refresh_delay(pending=True, now_due=True, since_poll=0.1) == 0
    assert refresh_delay(pending=False, now_due=False, since_poll=0.1) is None
