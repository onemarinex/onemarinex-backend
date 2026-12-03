"""Local synthetic receipt inventory and declared current/recent trip states."""
from pathlib import Path
from datetime import datetime,timezone,timedelta
from sqlalchemy.orm import Session
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
def install(app):
    from app.api.v1 import routes_files,routes_expenses
    from app.services import storage
    from fastapi.staticfiles import StaticFiles
    assert storage.STORAGE_BACKEND=='local' and not storage.spaces_enabled()
    public=Path(storage.UPLOAD_DIR).resolve();private=Path(storage.PRIVATE_UPLOAD_DIR).resolve();cwd=Path.cwd().resolve()
    assert public.is_relative_to(cwd) and private.is_relative_to(cwd) and not private.is_relative_to(public)
    public.mkdir(parents=True,exist_ok=True);private.mkdir(parents=True,exist_ok=True)
    if not any(getattr(r,'path',None)=='/api/v1/files/upload' for r in app.routes):app.include_router(routes_files.router,prefix='/api/v1/files')
    if not any(getattr(r,'path',None)=='/api/v1/crew/expense-bills' for r in app.routes):app.include_router(routes_expenses.router,prefix='/api/v1/crew/expense-bills')
    if not any(getattr(r,'path',None)=='/uploads' for r in app.routes):app.mount('/uploads',StaticFiles(directory=str(public)),name='qa-production-equivalent-public-uploads')
    @app.get('/__fixture/batchb/receipt-files')
    def receipt_files():
        return {'backend':'local','private_ttl_seconds':storage.PRIVATE_URL_TTL_SECONDS,'private_files':[{'key':str(p.relative_to(private)).replace('\\','/'),'bytes':p.stat().st_size} for p in private.rglob('*') if p.is_file()],'public_files':[{'key':str(p.relative_to(public)).replace('\\','/'),'bytes':p.stat().st_size} for p in public.rglob('*') if p.is_file()],'scope':'Disposable local fixture roots only;no signed URLs or content returned'}
    @app.post('/__fixture/batchb/receipt-trip-states')
    def receipt_trip_states():
        from app.db.models.cab_booking import CabBooking
        with SessionLocal() as db:
            own=db.query(CabBooking).filter_by(booking_id='QA-FARE-OWN-COMPLETED').one();foreign=db.query(CabBooking).filter_by(booking_id='QA-FARE-FOREIGN-COMPLETED').one();now=datetime.now(timezone.utc);own.trip_completed_at=own.completed_at=own.final_return_at=now-timedelta(hours=2)
            values={c.name:getattr(own,c.name) for c in CabBooking.__table__.columns if c.name not in {'id','booking_id'}}
            old=CabBooking(**{**values,'trip_completed_at':now-timedelta(hours=25),'completed_at':now-timedelta(hours=25),'final_return_at':now-timedelta(hours=25)},booking_id='QA-M0611-OLD-OWN')
            active=CabBooking(**{**values,'status':'on_trip','trip_completed_at':None,'completed_at':None,'final_return_at':None,'final_fare':None,'trip_started_at':now-timedelta(minutes=30),'started_at':now-timedelta(minutes=30)},booking_id='QA-M0611-ACTIVE-OWN')
            db.add_all([old,active]);db.commit();return {'recent_id':own.id,'foreign_id':foreign.id,'old_id':old.id,'active_id':active.id,'fixture_only':True,'scope':'Declared saved trip-link controls;not lifecycle/owner-admission evidence'}
