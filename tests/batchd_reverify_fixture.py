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
# D-specific approved shared fixture. These are synthetic prerequisites, never
# proof of registry onboarding, migration readiness or application operations.
from datetime import datetime,timezone
from sqlalchemy import update,text
from pydantic import BaseModel
from typing import Literal
from batcha_reverify_fixture import set_clock
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.agent_profile import AgentProfile
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.vessel_call import VesselCall
from app.db.models.vessel import Vessel
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import Driver
from app.db.models.shipping_company import VesselRoleClaim
class SharedFixture(BaseModel):
    variant:Literal['base','no-vz-rule','registry','registry-inactive-published','registry-t04','registry-t05']='base'
@app.post('/__fixture/batchd/shared')
def shared_fixture(body:SharedFixture):
    set_clock(datetime(2026,6,15,12,tzinfo=timezone.utc),freeze=False)
    with SessionLocal() as db:
        old=db.query(Port).filter_by(code='port_visakhapatnam').one_or_none()
        original=db.query(ShippingCompany).filter_by(legal_name='Fixture company').one_or_none()
        if old is None or original is None or db.get(Port,701) is not None or db.get(ShippingCompany,801) is not None:
            raise HTTPException(409,'Fresh inherited reset required before approved D fixture')
        actors={u.email.split('@')[0]:u for u in db.query(User).all()}
        sa=actors['superadmin']
        # M14-02 registry variant: VZ active/published and MB inactive/hidden.
        # London (703) and Dubai (704) are deliberately absent so PM-T01 can
        # create the exact approved Z with no canonical-key collision.
        if body.variant=='registry':
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False)]
            inactive={702};no_rule=set()
        elif body.variant=='registry-inactive-published':
            # PM-T03 second variant: MB is already published to crew but still
            # inactive, so activation alone must make it crew-available without
            # changing the publication flag.
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',True)]
            inactive={702};no_rule=set()
        elif body.variant=='registry-t04':
            # PM-T04: Z (703) is a hidden/inactive no-call port with reviewed
            # London geography; U (704) is an imported hidden port whose zone is
            # deliberately unverified (no rule and a non-fallback country).
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False),(703,'QA London','port_qa_london','GB','Europe/London',False),(704,'QA Olympus','port_qa_olympus','GR','Europe/Athens',False)]
            inactive={702,703,704};no_rule={704}
        elif body.variant=='registry-t05':
            # PM-T05: MB (702) is active but hidden, so activation is already
            # satisfied and only publication changes. U (703) is inactive but
            # published, so it must never become crew-available.
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False),(703,'QA Unavailable','port_qa_u','IN','Asia/Kolkata',True)]
            inactive={703};no_rule=set()
        else:
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False),(703,'QA London','port_qa_london','GB','Europe/London',False),(704,'QA Dubai','port_qa_dubai','AE','Asia/Dubai',False)]
            inactive=set();no_rule=set()
        for pid,name,code,country,zone,visible in port_data:
            port=Port(id=pid,name=name,code=code,is_active=(pid not in inactive),crew_visible=visible);db.add(port);db.flush()
            # Approved legacy string codes are declared fixture aliases. The
            # application's ORM normalizer is not edited or replaced.
            db.execute(update(Port.__table__).where(Port.__table__.c.id==pid).values(code=code))
            db.add(PortGeography(port_id=pid,country_code=country,evidence_reference='QA-D-approved-synthetic-geography-'+str(pid),updated_by_user_id=sa.id))
            if not (pid==701 and body.variant=='no-vz-rule') and pid not in no_rule:
                db.add(PortRule(port_name=code,timezone=zone,opening_time='06:00',closing_time='18:00',working_days=['Mon','Tue','Wed','Thu','Fri','Sat','Sun'],helpline_number='+12025550109' if pid==701 else None,rules=[{'title':'QA global port guidance','description':'Shared all agencies','icon_type':'time'}] if pid==701 else []))
        # Move only the fresh, declared base call/providers into VZ; no protected
        # application history exists in this private database at this point.
        for vessel in db.query(Vessel):
            vessel.name='QA Vessel';vessel.imo_number='1234567';vessel.eta=datetime(2026,6,14,tzinfo=timezone.utc);vessel.etd=datetime(2026,6,16,tzinfo=timezone.utc)
        for call in db.query(VesselCall).filter_by(port_id=old.id):
            call.port_id=701;call.port_name='QA Vizag';call.port_timezone='Asia/Kolkata';call.vessel_name='QA Vessel';call.imo_number='1234567';call.started_at=datetime(2026,6,1,tzinfo=timezone.utc);call.eta=datetime(2026,6,14,tzinfo=timezone.utc);call.etd=datetime(2026,6,16,tzinfo=timezone.utc)
        for assignment in db.query(CrewAssignment):assignment.started_at=datetime(2026,6,1,1,tzinfo=timezone.utc)
        for agency in db.query(AgentProfile):agency.assigned_port='port_qa_vizag';agency.location='QA Vizag';agency.support_number=None;agency.agency_rules=None
        for provider in db.query(AggregatorProfile).filter_by(operating_port_id=old.id):provider.operating_port_id=701
        for rule in db.query(PortRule).filter(PortRule.port_name.in_([old.name,old.code])):db.delete(rule)
        db.flush();db.delete(old)
        company_a=ShippingCompany(id=801,legal_name='QA Shipping A',normalized_name='QA SHIPPING A',status='VERIFIED')
        company_b=ShippingCompany(id=802,legal_name='QA Shipping B',normalized_name='QA SHIPPING B',status='VERIFIED')
        db.add_all([company_a,company_b]);db.flush()
        for member in db.query(CompanyUserMembership).filter_by(company_id=original.id):member.company_id=801
        for claim in db.query(VesselRoleClaim).filter_by(company_id=original.id):
            claim.company_id=801;claim.imo_number='1234567';claim.effective_start=datetime(2026,6,1,tzinfo=timezone.utc);claim.effective_end=datetime(2026,7,1,tzinfo=timezone.utc)
        viewer=User(email='viewer@example.com',name='QA D Viewer',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        cb=User(email='cb@example.com',name='QA D Company B Admin',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        crew=User(email='crew@example.com',name='QA D Crew',role='crew',hashed_password=get_password_hash('fixture-only-secret'))
        db.add_all([viewer,cb,crew]);db.flush()
        db.add_all([CompanyUserMembership(company_id=801,user_id=viewer.id,role='VIEWER',enabled=True),CompanyUserMembership(company_id=802,user_id=cb.id,role='ADMIN',enabled=True)])
        db.add(CrewProfile(user_id=crew.id,full_name=crew.name,passport_number='QA7614001',nationality='IN',rank='AB',linkage_status='COMPLETE'))
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one();driver.email='driver.qa@example.com';driver.hashed_password=get_password_hash('QA-Driver-Only-2026!');driver.is_temp_password=0
        db.flush()
        db.execute(text("select setval(pg_get_serial_sequence('ports','id'),:v,true)"),{'v':max(p[0] for p in port_data)})
        db.execute(text("select setval(pg_get_serial_sequence('shipping_companies','id'),802,true)"))
        db.execute(text("select setval(pg_get_serial_sequence('vessel_calls','id'),1000000,false)"))
        db.commit()
        port_ids={'VZ':701,'MB':702}
        if body.variant=='registry-t04':port_ids.update({'LN':703,'U':704})
        if body.variant=='registry-t05':port_ids['U']=703
        return {'fixture_only':True,'source':'D-Architecture shared blocks314-320','variant':body.variant,'company_id':801,'company_b_id':802,'viewer_user_id':viewer.id,'crew_user_id':crew.id,'agent_id':actors['agent'].id,'port_id':701,'port_code':'port_qa_vizag','port_ids':port_ids,'clock':'2026-06-15T12:00:00Z ticking','browser_timezone':'Asia/Tokyo','driver_and_crew_credentials_separate':True,'new_registry_target_Z_created':False}
@app.post('/__fixture/batchd/missing-vz-rule')
def missing_vz_rule():
    with SessionLocal() as db:
        if db.get(Port,701) is None or db.get(ShippingCompany,801) is None:
            raise HTTPException(400,'Approved D fixture required')
        rules=db.query(PortRule).filter_by(port_name='port_qa_vizag').all()
        if len(rules)!=1:raise HTTPException(409,'One declared global rule required')
        for rule in rules:db.delete(rule)
        db.commit();return {'fixture_only':True,'variant':'approved M14-03 missing-global-row clone','port_id':701,'historical_call_timezone_unchanged':True}
