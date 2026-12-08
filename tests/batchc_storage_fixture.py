"""QA-only local/private object-store transport fixture. No network, no real keys."""
import os,io
from fastapi import HTTPException
from pydantic import BaseModel
from app.services import storage
from app.api.v1 import routes_files,routes_expenses
MODE='local'
CALLS=[]
OBJECTS={}
MIMES={}
ORIGINAL_CLIENT=storage._get_client
class Mode(BaseModel):
    mode:str
class FakePrivateStore:
    def upload_fileobj(self,fileobj,bucket,key,ExtraArgs):
        data=fileobj.read();OBJECTS[key]=data;MIMES[key]=ExtraArgs.get('ContentType','application/octet-stream')
        path=storage._private_path(key)
        if not path:raise ValueError('Isolated key only')
        os.makedirs(os.path.dirname(path),exist_ok=True)
        with open(path,'wb') as handle:handle.write(data)
        CALLS.append({'operation':'upload','public_acl':ExtraArgs.get('ACL')=='public-read','private':ExtraArgs.get('ACL')!='public-read','bytes':len(data)})
    def generate_presigned_url(self,operation,Params,ExpiresIn):
        CALLS.append({'operation':'presign','ttl_seconds':ExpiresIn,'only_original_object':Params['Key'] in OBJECTS})
        # Loopback fake private gateway; actual native HMAC verifier and clock enforce the requested TTL.
        return '/api/v1/files/private/'+storage.sign_private_key(Params['Key'],ttl_seconds=ExpiresIn)
    def delete_object(self,Bucket,Key):
        OBJECTS.pop(Key,None);MIMES.pop(Key,None);path=storage._private_path(Key)
        if path and os.path.isfile(path):os.remove(path)
        CALLS.append({'operation':'delete'})
    def get_object(self,Bucket,Key):
        return {'Body':io.BytesIO(OBJECTS[Key]),'ContentType':MIMES[Key]}
FAKE=FakePrivateStore()
def install(app):
    app.include_router(routes_files.router,prefix='/api/v1/files')
    app.include_router(routes_expenses.router,prefix='/api/v1/crew/expense-bills')
    @app.post('/__fixture/batchc/storage-mode')
    def mode(body:Mode):
        global MODE
        if body.mode not in {'local','fake-private'}:raise HTTPException(400,'Fixed isolated storage modes only')
        if storage.SPACES_KEY not in {'','QA_STORAGE_ONLY'} or storage.SPACES_SECRET not in {'','QA_STORAGE_ONLY'}:raise HTTPException(400,'Refuse real storage configuration')
        MODE=body.mode;CALLS.clear();OBJECTS.clear();MIMES.clear()
        storage.STORAGE_BACKEND='spaces' if MODE=='fake-private' else 'local'
        storage.SPACES_KEY=storage.SPACES_SECRET='QA_STORAGE_ONLY' if MODE=='fake-private' else ''
        storage.SPACES_BUCKET='qa-private-disposable' if MODE=='fake-private' else ''
        storage._get_client=(lambda:FAKE) if MODE=='fake-private' else ORIGINAL_CLIENT
        return {'mode':MODE,'network':'loopback only;no live provider','ttl_seconds':storage.PRESIGN_TTL_SECONDS if MODE=='fake-private' else storage.PRIVATE_URL_TTL_SECONDS}
    @app.get('/__fixture/batchc/storage-state')
    def state():return {'mode':MODE,'calls':list(CALLS),'fake_object_count':len(OBJECTS),'live_acl_verified':False,'private_file_root_outside_public':not os.path.realpath(storage.PRIVATE_UPLOAD_DIR).startswith(os.path.realpath(storage.UPLOAD_DIR)+os.sep)}
