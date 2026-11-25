"""FreshRoute FR-01 gateway: REST ingest, optional MQTT consumer, WebSocket fanout.
Run: pip install -r requirements.txt && uvicorn server.app:app --host 127.0.0.1 --port 8000
Local prototyping only; secure with TLS/auth before publishing to internet.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.getenv('FR_DATA_DIR', ROOT / 'server' / 'data'))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / 'freshroute.sqlite3'
DEVICE_KEY = os.getenv('FR_DEVICE_KEY', 'change-device-key-for-local-testing')
ADMIN_KEY = os.getenv('FR_ADMIN_KEY', 'change-admin-key-for-local-testing')

app = FastAPI(title='FreshRoute IoT Communication API', version='1.0.0', docs_url='/api/docs', openapi_url='/api/openapi.json')
connected: set[WebSocket] = set()
loop_holder: dict[str, Any] = {}

# Crop guidance must be confirmed by a postharvest expert for the product, variety and maturity.
PROFILES = {
  'tomatoes': {'label':'Tomatoes · mature green', 'temp_min':12.5,'temp_max':15,'rh_min':90,'rh_max':95,'advisory':'Illustrative mature-green profile; maturity changes recommended conditions.'},
  'strawberries': {'label':'Strawberries', 'temp_min':0,'temp_max':2,'rh_min':90,'rh_max':95,'advisory':'Illustrative chilled handling profile; confirm packaging and condensation risks.'},
  'leafy_greens': {'label':'Leafy greens', 'temp_min':0,'temp_max':5,'rh_min':90,'rh_max':98,'advisory':'Illustrative profile; species have differing requirements.'},
  'mangoes': {'label':'Mangoes', 'temp_min':10,'temp_max':13,'rh_min':85,'rh_max':95,'advisory':'Illustrative only; stage/cultivar and chilling injury susceptibility vary.'},
  'peppers': {'label':'Fresh peppers', 'temp_min':7,'temp_max':12,'rh_min':90,'rh_max':95,'advisory':'Illustrative profile; verify for cultivar and maturity.'},
  'fish': {'label':'Chilled fish', 'temp_min':0,'temp_max':4,'rh_min':0,'rh_max':100,'advisory':'Reference-only placeholder. Fish requires a validated food-safety cold chain and HACCP controls.'}
}

def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA journal_mode=WAL')
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

def init_db():
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS shipments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            product TEXT NOT NULL,
            origin TEXT NOT NULL,
            destination TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'in_transit',
            device_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS telemetry(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shipment_code TEXT NOT NULL,
            device_id TEXT NOT NULL,
            ts TEXT NOT NULL,
            temp_c REAL,
            humidity_rh REAL,
            probe_temp_c REAL,
            latitude REAL,
            longitude REAL,
            shock_event INTEGER NOT NULL DEFAULT 0,
            door_open INTEGER NOT NULL DEFAULT 0,
            battery_v REAL,
            rssi INTEGER,
            record_no INTEGER,
            received_at TEXT NOT NULL,
            UNIQUE(device_id, record_no)
        );
        CREATE INDEX IF NOT EXISTS idx_telemetry_shipment ON telemetry(shipment_code, ts DESC);
        CREATE TABLE IF NOT EXISTS alerts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shipment_code TEXT NOT NULL,
            device_id TEXT NOT NULL,
            type TEXT NOT NULL,
            severity TEXT NOT NULL,
            message TEXT NOT NULL,
            ts TEXT NOT NULL,
            acknowledged INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_alerts_shipment ON alerts(shipment_code, ts DESC);
        ''')

def need_key(actual: Optional[str], expected: str, purpose: str):
    if not actual or not secrets.compare_digest(actual, expected):
        raise HTTPException(status_code=401, detail=f'{purpose} key required')

class ShipmentIn(BaseModel):
    code: str = Field(min_length=3,max_length=70,pattern=r'^[A-Za-z0-9_-]+$')
    product: str
    origin: str = Field(min_length=2,max_length=160)
    destination: str = Field(min_length=2,max_length=160)
    device_id: str = Field(min_length=3,max_length=80)

class TelemetryIn(BaseModel):
    model_config = ConfigDict(extra='ignore')
    shipment_id: str = Field(min_length=3,max_length=70)
    device_id: str = Field(min_length=3,max_length=80)
    ts: datetime
    temp_c: Optional[float] = Field(default=None,ge=-50,le=90)
    humidity_rh: Optional[float] = Field(default=None,ge=0,le=100)
    probe_temp_c: Optional[float] = Field(default=None,ge=-50,le=90)
    latitude: Optional[float] = Field(default=None,ge=-90,le=90)
    longitude: Optional[float] = Field(default=None,ge=-180,le=180)
    shock_event: bool = False
    door_open: bool = False
    battery_v: Optional[float] = Field(default=None,ge=0,le=30)
    rssi: Optional[int] = Field(default=None,ge=-150,le=0)
    record_no: Optional[int] = Field(default=None,ge=0)

    @field_validator('ts')
    @classmethod
    def timestamp_has_timezone(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError('timestamp must include UTC offset or Z')
        return v.astimezone(timezone.utc)

def rowdict(row):
    return dict(row) if row else None

def evaluate_alerts(profile, item:TelemetryIn):
    events=[]
    if item.temp_c is not None and (item.temp_c < profile['temp_min'] or item.temp_c > profile['temp_max']):
        events.append(('temperature','warning', f"Temperature {item.temp_c:.1f}°C outside configured {profile['temp_min']}–{profile['temp_max']}°C profile"))
    if item.humidity_rh is not None and (item.humidity_rh < profile['rh_min'] or item.humidity_rh > profile['rh_max']):
        events.append(('humidity','warning', f"Humidity {item.humidity_rh:.0f}% outside configured {profile['rh_min']}–{profile['rh_max']}% profile"))
    if item.shock_event:
        events.append(('shock','warning','A shock event was reported by the monitoring device'))
    if item.door_open:
        events.append(('door','info','Cargo access event detected'))
    return events

def ingest(item:TelemetryIn, source='http') -> dict:
    with db() as c:
        ship = c.execute('SELECT * FROM shipments WHERE code=?',(item.shipment_id,)).fetchone()
        if not ship:
            raise ValueError('shipment not registered')
        if ship['device_id'] != item.device_id:
            raise ValueError('device is not assigned to this shipment')
        iso=item.ts.astimezone(timezone.utc).isoformat().replace('+00:00','Z')
        try:
            cur=c.execute('''INSERT INTO telemetry(shipment_code,device_id,ts,temp_c,humidity_rh,probe_temp_c,
              latitude,longitude,shock_event,door_open,battery_v,rssi,record_no,received_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(
                item.shipment_id,item.device_id,iso,item.temp_c,item.humidity_rh,item.probe_temp_c,
                item.latitude,item.longitude,int(item.shock_event),int(item.door_open),item.battery_v,
                item.rssi,item.record_no,utcnow()))
        except sqlite3.IntegrityError:
            return {'accepted':True,'duplicate':True,'source':source}
        profile=PROFILES[ship['product']]
        events=evaluate_alerts(profile,item)
        # Deduplicate repeated alerts of same type for one shipment within 15 minutes.
        for typ,sev,msg in events:
            previous=c.execute('SELECT ts FROM alerts WHERE shipment_code=? AND type=? ORDER BY id DESC LIMIT 1',
               (item.shipment_id,typ)).fetchone()
            if previous:
                previous_dt=datetime.fromisoformat(previous['ts'].replace('Z','+00:00'))
                if item.ts-previous_dt < timedelta(minutes=15):
                    continue
            c.execute('INSERT INTO alerts(shipment_code,device_id,type,severity,message,ts) VALUES(?,?,?,?,?,?)',
               (item.shipment_id,item.device_id,typ,sev,msg,iso))
    return {'accepted':True,'duplicate':False,'alerts':len(events),'source':source}

async def announce():
    if not connected: return
    data=json.dumps({'type':'telemetry_update','ts':utcnow()})
    for ws in list(connected):
        try: await ws.send_text(data)
        except Exception: connected.discard(ws)

@app.on_event('startup')
async def startup():
    init_db()
    loop_holder['loop']=asyncio.get_running_loop()
    if os.getenv('FR_MQTT_HOST'):
        threading.Thread(target=mqtt_subscribe,daemon=True,name='freshroute-mqtt').start()

@app.get('/')
def website():
    return FileResponse(ROOT/'index.html')

@app.get('/assets/{filename}')
def assets(filename:str):
    if '/' in filename or '..' in filename:
        raise HTTPException(400,'invalid filename')
    p=ROOT/'assets'/filename
    if not p.is_file(): raise HTTPException(404,'not found')
    return FileResponse(p)

@app.get('/api/health')
def health():
    return {'ok':True,'service':'FreshRoute IoT gateway','demo':False,'ts':utcnow()}

@app.get('/api/profiles')
def profiles():
    return PROFILES

@app.get('/api/shipments')
def shipments():
    with db() as c:
        ships=[dict(x) for x in c.execute('SELECT * FROM shipments ORDER BY id DESC').fetchall()]
        for s in ships:
            sample=c.execute('SELECT * FROM telemetry WHERE shipment_code=? ORDER BY id DESC LIMIT 1',(s['code'],)).fetchone()
            s['latest']=rowdict(sample)
            s['profile']=PROFILES[s['product']]
            s['telemetry_count']=c.execute('SELECT COUNT(*) as n FROM telemetry WHERE shipment_code=?',(s['code'],)).fetchone()['n']
        return ships

@app.post('/api/shipments',status_code=201)
def create_shipment(item:ShipmentIn,x_admin_key:Optional[str]=Header(default=None)):
    need_key(x_admin_key,ADMIN_KEY,'admin')
    if item.product not in PROFILES: raise HTTPException(422,'unknown product')
    try:
        with db() as c:
            c.execute('''INSERT INTO shipments(code,product,origin,destination,status,device_id,created_at)
              VALUES(?,?,?,?,?,?,?)''',(item.code,item.product,item.origin,item.destination,'in_transit',item.device_id,utcnow()))
    except sqlite3.IntegrityError:
        raise HTTPException(409,'shipment code already exists')
    return {'created':True,'code':item.code}

@app.get('/api/shipments/{code}/telemetry')
def history(code:str,limit:int=120):
    limit=min(1000,max(1,limit))
    with db() as c:
        return [dict(x) for x in c.execute('SELECT * FROM (SELECT * FROM telemetry WHERE shipment_code=? ORDER BY id DESC LIMIT ?) ORDER BY id',(code,limit)).fetchall()]

@app.get('/api/alerts')
def alerts():
    with db() as c:
        return [dict(x) for x in c.execute('SELECT * FROM alerts ORDER BY id DESC LIMIT 200').fetchall()]

@app.post('/api/alerts/{alert_id}/ack')
def acknowledge(alert_id:int,x_admin_key:Optional[str]=Header(default=None)):
    need_key(x_admin_key,ADMIN_KEY,'admin')
    with db() as c:
        result=c.execute('UPDATE alerts SET acknowledged=1 WHERE id=?',(alert_id,))
        if result.rowcount==0: raise HTTPException(404,'alert not found')
    return {'acknowledged':True}

@app.post('/api/ingest',status_code=202)
async def ingest_route(item:TelemetryIn,x_device_key:Optional[str]=Header(default=None)):
    need_key(x_device_key,DEVICE_KEY,'device')
    try: result=ingest(item)
    except ValueError as e: raise HTTPException(422,str(e))
    if not result.get('duplicate'): await announce()
    return result

@app.websocket('/ws')
async def updates(ws:WebSocket):
    # Intended for trusted LAN testing only. Secure this endpoint before production deployment.
    await ws.accept()
    connected.add(ws)
    try:
        await ws.send_json({'type':'connected','ts':utcnow()})
        while True: await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        connected.discard(ws)

def mqtt_subscribe():
    """Optional MQTT ingestion bridge; set FR_MQTT_HOST/PORT/USER/PASSWORD, TLS flag.
    MQTT topic ACLs must restrict devices to assigned shipment topics in production.
    """
    try: import paho.mqtt.client as mqtt
    except ImportError:
        print('[FreshRoute] MQTT disabled: pip install paho-mqtt')
        return
    client=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id='freshroute-gateway')
    user=os.getenv('FR_MQTT_USER')
    if user: client.username_pw_set(user,os.getenv('FR_MQTT_PASSWORD',''))
    if os.getenv('FR_MQTT_TLS','0')=='1': client.tls_set()
    def on_connect(client, userdata, flags, reason_code, properties):
        if not reason_code.is_failure: client.subscribe('freshroute/v1/shipments/+/telemetry',qos=1)
        else: print('[FreshRoute] MQTT connection failed',reason_code)
    def on_message(client,userdata,message):
        try:
            obj=json.loads(message.payload.decode('utf8'))
            itm=TelemetryIn.model_validate(obj)
            result=ingest(itm,source='mqtt')
            if not result['duplicate'] and loop_holder.get('loop'):
                asyncio.run_coroutine_threadsafe(announce(),loop_holder['loop'])
        except Exception as ex:
            print('[FreshRoute] MQTT ignored payload:',str(ex))
    client.on_connect=on_connect
    client.on_message=on_message
    client.connect(os.getenv('FR_MQTT_HOST'),int(os.getenv('FR_MQTT_PORT','1883')),60)
    client.loop_forever(retry_first_connection=True)
