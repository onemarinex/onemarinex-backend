"""F11-02 concurrent read and F11-04 feed pagination (M11-02, M11-04).

SQLite file per test; the recipient context is patched so only the
list/count/read contract is under test (scope is covered elsewhere).
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import routes_notifications as routes
from app.db.models.crew_sos import CrewSos
from app.db.models.notification import Notification
from app.db.models.notification_read import NotificationRead
from app.db.models.user import User

CREW = SimpleNamespace(id=1, role="crew")
T = datetime(2026, 11, 1, tzinfo=timezone.utc)


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'n.sqlite'}")
    for model in (User, CrewSos, Notification, NotificationRead):
        model.__table__.create(engine)
    with patch.object(routes, "_recipient_context", return_value=("p", "v", set(), set(), None)):
        yield engine
    engine.dispose()


def test_concurrent_read_of_same_pair_leaves_one_row_and_no_error(engine):
    with Session(engine) as db:
        db.add(Notification(id=701, title="N", message="m", port_name="p", vessel="v"))
        db.commit()
        original_add = db.add

        def add_after_rival_commits(obj):
            # The rival request passed the same existence check and commits first.
            if isinstance(obj, NotificationRead):
                with Session(engine) as rival:
                    rival.add(NotificationRead(notification_id=701, user_id=1))
                    rival.commit()
            original_add(obj)

        with patch.object(db, "add", side_effect=add_after_rival_commits):
            assert routes.mark_notification_read(701, db=db, current_user=CREW) == {"status": "ok"}
        assert db.query(NotificationRead).count() == 1
        assert routes.get_unread_count(db=db, current_user=CREW) == {"count": 0}
        # A replay is still idempotent.
        assert routes.mark_notification_read(701, db=db, current_user=CREW) == {"status": "ok"}
        assert db.query(NotificationRead).count() == 1


def test_every_counted_item_is_reachable_by_cursor_including_ties(engine):
    with Session(engine) as db:
        for i in range(1, 506):
            # Pairs share a timestamp, so ordering must fall back to id.
            db.add(Notification(id=i, title=f"N{i}", message="m", port_name="p", vessel="v",
                                created_at=T + timedelta(minutes=i // 2)))
        db.add(Notification(id=9000, title="foreign", message="m", port_name="other", vessel="v",
                            created_at=T + timedelta(days=1)))
        db.commit()
        assert routes.get_unread_count(db=db, current_user=CREW) == {"count": 505}
        assert len(routes.list_notifications_for_crew(db=db, current_user=CREW)) == 500  # default unchanged

        seen, cursor, inserted = [], None, False
        while True:
            page = routes.list_notifications_for_crew(before_id=cursor, limit=50, db=db, current_user=CREW)
            if not page:
                break
            seen += [row.id for row in page]
            cursor = page[-1].id
            if not inserted:  # a newer row arriving mid-traversal shifts nothing
                db.add(Notification(id=600, title="new", message="m", port_name="p", vessel="v",
                                    created_at=T + timedelta(days=2)))
                db.commit()
                inserted = True
        assert len(seen) == len(set(seen)) == 505
        assert set(seen) == set(range(1, 506))
        assert seen[0] == 505 and seen[-1] == 1

        with pytest.raises(HTTPException) as error:  # a foreign row is not a cursor
            routes.list_notifications_for_crew(before_id=9000, db=db, current_user=CREW)
        assert error.value.status_code == 404
        # Reading the oldest (beyond the old 500 cap) decrements exactly once.
        routes.mark_notification_read(1, db=db, current_user=CREW)
        routes.mark_notification_read(1, db=db, current_user=CREW)
        assert routes.get_unread_count(db=db, current_user=CREW) == {"count": 505}  # 505 + new 600 - 1
