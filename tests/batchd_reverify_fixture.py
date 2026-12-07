"""Batch D declared company-members fixture; private loopback QA only."""
from batchb_reverify_fixture import app
from app.db.session import SessionLocal,engine
from app.db.models.user import User
from app.db.models.shipping_company import ShippingCompany,CompanyUserMembership
from app.services.auth import get_password_hash
from fastapi import HTTPException
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
@app.post('/__fixture/batchd/company-members')
def company_members():
    with SessionLocal() as db:
        company=db.query(ShippingCompany).filter_by(legal_name='Fixture company').one_or_none()
        if company is None:raise HTTPException(400,'Declared fresh fixture required')
        if db.query(User).filter_by(email='viewer@example.com').first():raise HTTPException(409,'Fresh reset required')
        viewer=User(email='viewer@example.com',name='QA D Viewer',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        db.add(viewer);db.flush();membership=CompanyUserMembership(company_id=company.id,user_id=viewer.id,role='VIEWER',enabled=True);db.add(membership);db.commit()
        return {'company_id':company.id,'viewer_user_id':viewer.id,'fixture_only':True,'admins':['admin@example.com','admin2@example.com']}
