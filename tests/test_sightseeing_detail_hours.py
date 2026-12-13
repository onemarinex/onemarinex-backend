from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.api.v1.routes_sightseeing import get_single_sightseeing
from app.api.v1.routes_sightseeing import get_sightseeing, get_sightseeing_by_filters


def test_detail_returns_registered_hours_without_invented_timings():
    vendor = SimpleNamespace(
        id=1, port_id=1, name="Venue", location_name="Port", distance_from_port=1,
        rating=4, phone="1", lat=1, lng=1, images=[], menu_items=[],
        other_information={"open_time": "01:00", "close_time": "04:00"},
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = vendor
    with patch("app.api.v1.routes_sightseeing.strict_port_timezone", return_value="Asia/Kolkata"):
        detail = get_single_sightseeing(1, db=db)
    assert (detail["open_time"], detail["close_time"], detail["port_timezone"]) == ("01:00", "04:00", "Asia/Kolkata")
    assert detail["timings"] is None


def test_sightseeing_lists_return_the_port_clock_and_hours():
    vendor = SimpleNamespace(id=1, port_id=1, name='Venue', location_name='Port', distance_from_port=1,
        rating=4, phone='1', lat=1, lng=1, images=[], menu_items=[],
        other_information={'open_time': '01:00', 'close_time': '04:00', 'working_days': ['Sunday']})
    db = MagicMock()
    with patch('app.api.v1.routes_sightseeing.page_all', return_value=[vendor]), \
         patch('app.api.v1.routes_sightseeing.strict_port_timezone', return_value='Europe/London'):
        for rows in (get_sightseeing(db=db), get_sightseeing_by_filters(db=db)):
            assert (rows[0]['open_time'], rows[0]['close_time'], rows[0]['port_timezone']) == ('01:00', '04:00', 'Europe/London')
            assert rows[0]['working_days'] == ['Sun']
            assert rows[0]['timings'] is None
