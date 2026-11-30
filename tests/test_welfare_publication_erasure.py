"""Approved fulfilment atomically erases personal survey data and publication links."""
from types import SimpleNamespace

import pytest
import app.db.base  # noqa: F401

from app.db.models.data_deletion import DataDeletionRequest
from app.db.models.user import User
from app.db.models.welfare_feedback import WelfareFeedback
from app.db.models.welfare_publication import WelfarePublicationEmbargo, WelfarePublicationMember, WelfarePublicationSource
from app.services import data_deletion, welfare_publication
from test_welfare_publication_catalogue import add_source, at, begin, db, freeze, published, responses  # noqa: F401


def approved_request(db, status="APPROVED"):
    DataDeletionRequest.__table__.create(db.get_bind())
    request = DataDeletionRequest(user_id=1, status=status)
    db.add(request)
    db.commit()
    return request


def test_approved_fulfilment_removes_personal_data_before_success(db):
    begin(db)
    add_source(db, responses(range(1, 7), 12))
    freeze(db, at(1, 1))
    before = published(db)
    request = approved_request(db)
    data_deletion.mark_fulfilled(db, request=request, actor=SimpleNamespace(id=1, role="superadmin"), note="Reviewed erasure")
    db.commit()
    assert request.status == "FULFILLED" and request.fulfilled_at
    assert db.query(WelfareFeedback).filter_by(user_id=1).count() == 0
    assert db.query(WelfarePublicationSource).filter_by(user_id=1).count() == 0
    assert db.get(WelfarePublicationMember, 1) is None
    assert db.get(User, 1).welfare_publication_opt_out
    assert published(db) == before


@pytest.mark.parametrize("status, role", [("REQUESTED", "superadmin"), ("APPROVED", "crew")])
def test_unapproved_or_unauthorized_request_erases_nothing(db, status, role):
    add_source(db, responses(range(1, 7), 12))
    request = approved_request(db, status)
    with pytest.raises(data_deletion.DeletionError):
        data_deletion.mark_fulfilled(db, request=request, actor=SimpleNamespace(id=1, role=role), note="Reviewed")
    db.rollback()
    assert db.query(WelfareFeedback).filter_by(user_id=1).count() == 1
    assert not db.get(User, 1).welfare_publication_opt_out
    assert request.status == status


def test_failed_erasure_cannot_mark_request_fulfilled(db, monkeypatch):
    add_source(db, responses(range(1, 7), 12))
    request = approved_request(db)
    def fail(*args):
        raise RuntimeError("fixture erasure failure")
    monkeypatch.setattr(welfare_publication, "erase_publication_links", fail)
    with pytest.raises(RuntimeError, match="fixture erasure failure"):
        data_deletion.mark_fulfilled(db, request=request, actor=SimpleNamespace(id=1, role="superadmin"), note="Reviewed")
    db.rollback()
    assert request.status == "APPROVED"
    assert db.query(WelfareFeedback).filter_by(user_id=1).count() == 1


def test_rollback_restores_erasure_and_embargo_atomically(db):
    begin(db)
    add_source(db, responses(range(1, 7), 12))
    freeze(db, at(1, 1))
    welfare_publication.erase_publication_links(db, 1)
    db.rollback()
    assert db.get(WelfarePublicationMember, 1) is not None
    assert db.query(WelfarePublicationEmbargo).count() == 0
    assert not db.get(User, 1).welfare_publication_opt_out
    assert db.query(WelfareFeedback).filter_by(user_id=1).count() == 1
