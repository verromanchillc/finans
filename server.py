import json, sqlite3, secrets, hashlib, hmac, math, os, logging, mimetypes
from contextlib import contextmanager
from datetime import timedelta
from http import HTTPStatus
from urllib.parse import urlsplit
from collections import defaultdict, deque
from datetime import date, datetime, timezone
from urllib.request import urlopen, Request
import xml.etree.ElementTree as ET
import threading, time
from pathlib import Path
from http.cookies import SimpleCookie
ROOT=Path(__file__).resolve().parent
# Railway mounts a persistent volume before starting the application.
CLOUD = bool(os.environ.get('RAILWAY_ENVIRONMENT') or os.environ.get('RAILWAY_ENVIRONMENT_ID') or os.environ.get('FINANCE_CLOUD')=='1')
volume = os.environ.get('RAILWAY_VOLUME_MOUNT_PATH')
if CLOUD and not volume:
 raise RuntimeError('Attach a persistent Railway Volume at /data before starting the service.')
DB = Path(os.environ.get('FINANCE_DB_PATH') or (str(Path(volume)/'finance.sqlite3') if volume else str(ROOT/'finance.sqlite3')))
if CLOUD and not DB.resolve().is_relative_to(Path(volume).resolve()):
 raise RuntimeError('The database must be on the persistent volume.')
DB.parent.mkdir(parents=True,exist_ok=True)
os.umask(0o077)
@contextmanager
def db():
 c=sqlite3.connect(DB,timeout=10); c.execute('PRAGMA foreign_keys=ON')
 try:
  with c: yield c
 finally: c.close()
with db() as c:
 c.execute('PRAGMA journal_mode=WAL')
 c.executescript('CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, salt TEXT NOT NULL, password TEXT NOT NULL, data TEXT NOT NULL DEFAULT "{}"); CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id)); CREATE TABLE IF NOT EXISTS leaderboard_consent(user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE);')
 if 'expires' not in [r[1] for r in c.execute('PRAGMA table_info(sessions)')]:
  c.execute('ALTER TABLE sessions ADD COLUMN expires INTEGER NOT NULL DEFAULT 0')
 c.execute('DELETE FROM sessions WHERE expires<=?',(int(time.time()),))
# Official rates: RUB per single unit, cached across server restarts.
with db() as c:
 c.execute('CREATE TABLE IF NOT EXISTS fx_cache (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, fetched_day TEXT NOT NULL)')
FX_LOCK=threading.Lock()
FX_RETRY=0
FX_CODES=('USD','EUR','CNY','GBP','KZT','JPY')
def parse_rates(raw):
 root=ET.fromstring(raw); rates={'RUB':1.0}
 for row in root.findall('Valute'):
  code=row.findtext('CharCode')
  if code in FX_CODES:
   value=float(row.findtext('Value').replace(',','.'))/int(row.findtext('Nominal'))
   if not math.isfinite(value) or value<=0: raise ValueError('Invalid rate')
   rates[code]=value
 if not all(k in rates for k in FX_CODES): raise ValueError('Incomplete rates')
 effective=datetime.strptime(root.attrib['Date'],'%d.%m.%Y').date().isoformat()
 return {'rates':rates,'date':effective,'source':'Банк России','fetched_at':datetime.now(timezone.utc).isoformat()}
def exchange_rates():
 global FX_RETRY
 with FX_LOCK:
  with db() as c: row=c.execute('SELECT payload,fetched_day FROM fx_cache WHERE id=1').fetchone()
  day=datetime.now(timezone(timedelta(hours=3))).date().isoformat()
  if row and row[1]==day: return dict(json.loads(row[0]),stale=False)
  if time.monotonic()>=FX_RETRY:
   try:
    with urlopen(Request('https://www.cbr.ru/scripts/XML_daily.asp',headers={'User-Agent':'PersonalFinance/24'}),timeout=7) as response:
     payload=parse_rates(response.read(250000))
    with db() as c: c.execute('INSERT OR REPLACE INTO fx_cache VALUES(1,?,?)',(json.dumps(payload,ensure_ascii=False),day))
    return dict(payload,stale=False)
   except Exception as exc:
    logging.warning("Currency refresh failed: %s",type(exc).__name__)
    FX_RETRY=time.monotonic()+900
  return dict(json.loads(row[0]),stale=True) if row else {'rates':{'RUB':1},'date':None,'source':'Банк России','stale':True}
def digest(p,s): return hashlib.pbkdf2_hmac('sha256',p.encode(),bytes.fromhex(s),300000).hex()
def overspend(data,month):
 """Total positive category overruns / total category limits, percentage."""
 try:
  finance=data.get('finance',{})
  limits={}
  def category(v): return v.strip().lower() if isinstance(v,str) else ''
  def number(v):
   if isinstance(v,bool) or not isinstance(v,(int,float)): return 0
   try: x=float(v)
   except (ValueError,TypeError,OverflowError): return 0
   return x if math.isfinite(x) and x>0 else 0
  for b in finance.get('budgets',[]):
   if not isinstance(b,dict): continue
   cat=category(b.get('category'))
   limit=number(b.get('limit'))
   if cat and limit: limits[cat]=limit
  if not limits: return None
  expenses={k:0 for k in limits}
  for tx in finance.get('transactions',[]):
   if not isinstance(tx,dict) or tx.get('kind')!='expense': continue
   cat=category(tx.get('category'))
   day=tx.get('date')
   if cat in limits and isinstance(day,str) and day.startswith(month+'-'):
    expenses[cat]+=number(tx.get('amount'))
  pct=sum(max(0,expenses[k]-v) for k,v in limits.items())/sum(limits.values())*100
  return math.floor(pct*10+0.5)/10 if math.isfinite(pct) and math.isfinite(pct*10) else None
 except (AttributeError,TypeError,ValueError,ZeroDivisionError,OverflowError): return None
def leaderboard_data(c,user):
 month=date.today().strftime('%Y-%m')
 enabled=bool(c.execute('SELECT 1 FROM leaderboard_consent WHERE user_id=?',(user[0],)).fetchone())
 own=overspend(json.loads(user[2]),month)
 rows=[]
 if enabled:
  ranked=[]
  for uid,raw in c.execute('SELECT users.id,users.data FROM users JOIN leaderboard_consent ON users.id=leaderboard_consent.user_id'):
   try: pct=overspend(json.loads(raw),month)
   except (ValueError,TypeError): continue
   if pct is not None: ranked.append((pct,uid))
  ranked.sort()
  rank=0;last=None
  for i,(pct,uid) in enumerate(ranked,1):
   if pct!=last: rank=i;last=pct
   rows.append({'rank':rank,'label':'Вы' if uid==user[0] else 'Участник '+str(i).zfill(2),'percent':pct,'self':uid==user[0]})
 return {'month':month,'enabled':enabled,'self_percent':own,'rows':rows}
# WSGI application, served by Gunicorn in the cloud. Local launch needs only Python.
SESSION_AGE=7*24*3600
MAX_BODY=2_000_000
STATIC={'/':'index.html','/index.html':'index.html','/game.html':'game.html','/app.js':'app.js','/style.css':'style.css','/city-map.jpg':'city-map.jpg'}
AUTH_LOCK=threading.Lock()
AUTH_BUCKETS={}

def allow_auth(name,ip,action):
 now=time.monotonic()
 with AUTH_LOCK:
  for key,items in list(AUTH_BUCKETS.items()):
   while items and items[0]<=now-600: items.popleft()
   if not items: del AUTH_BUCKETS[key]
  keys=[('global',action),('name',name.casefold()),('ip',ip,action)]
  limits=[240,12,30 if action=='login' else 12]
  if len(AUTH_BUCKETS)>10000: return False
  if any(len(AUTH_BUCKETS.get(key,()))>=limit for key,limit in zip(keys,limits)): return False
  for key in keys: AUTH_BUCKETS.setdefault(key,deque()).append(now)
  return True

def session_token(env):
 try:
  cookies=SimpleCookie(env.get('HTTP_COOKIE','')); raw=cookies['session'].value if 'session' in cookies else ''
  return raw if len(raw)==64 and all(ch in '0123456789abcdef' for ch in raw) else ''
 except Exception: return ''

def session_cookie(token,age=SESSION_AGE):
 return f'session={token}; Max-Age={age}; Path=/; HttpOnly; SameSite=Strict'+('; Secure' if CLOUD else '')

def get_user(c,token):
 return c.execute('SELECT users.id,name,data FROM users JOIN sessions ON users.id=sessions.user_id WHERE token=? AND expires>?',(token,int(time.time()))).fetchone()

def response(start,status,payload,content_type='application/json; charset=utf-8',cookie=None,head=False):
 b=json.dumps(payload,ensure_ascii=False,allow_nan=False).encode('utf-8') if not isinstance(payload,bytes) else payload
 headers=[('Content-Type',content_type),('Content-Length',str(len(b))),('Cache-Control','no-store'),('X-Content-Type-Options','nosniff'),('X-Frame-Options','DENY'),('Referrer-Policy','same-origin'),('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'" )]
 if CLOUD: headers.append(('Strict-Transport-Security','max-age=31536000'))
 if cookie: headers.append(('Set-Cookie',cookie))
 start(f'{status} {HTTPStatus(status).phrase}',headers)
 return [b''] if head else [b]

def same_origin(env):
 if env.get('HTTP_SEC_FETCH_SITE') in ('cross-site','same-site'): return False
 origin=env.get('HTTP_ORIGIN')
 if not origin: return True # Non-browser clients; JSON-only POST and SameSite cookie protect browser requests.
 parsed=urlsplit(origin)
 scheme='https' if CLOUD else env.get('wsgi.url_scheme','http')
 return parsed.scheme==scheme and parsed.netloc.lower()==env.get('HTTP_HOST','').lower() and not parsed.path and not parsed.query and not parsed.fragment

def application(env,start):
 method=env.get('REQUEST_METHOD','GET'); path=env.get('PATH_INFO','/'); token=session_token(env)
 def send(status,data,cookie=None): return response(start,status,data,cookie=cookie,head=method=='HEAD')
 try:
  if method in ('GET','HEAD'):
   if path=='/health':
    with db() as c: c.execute('SELECT 1 FROM users LIMIT 1').fetchone()
    return send(200,{'ok':True})
   if path=='/api/rates': return send(200,exchange_rates())
   if path=='/api/state':
    with db() as c: u=get_user(c,token)
    return send(200,{'name':u[1],'data':json.loads(u[2])} if u else {'name':None})
   if path=='/api/leaderboard':
    with db() as c:
     u=get_user(c,token)
     return send(200,leaderboard_data(c,u)) if u else send(401,{'error':'Войдите в аккаунт'})
   if path in STATIC:
    file=ROOT/STATIC[path]; mime=mimetypes.guess_type(file.name)[0] or 'application/octet-stream'
    if file.suffix in ('.html','.css','.js'): mime+='; charset=utf-8'
    return response(start,200,file.read_bytes(),mime,head=method=='HEAD')
   return send(404,{'error':'Не найдено'})
  if method!='POST': return send(405,{'error':'Метод не поддерживается'})
  if not same_origin(env): return send(403,{'error':'Запрос с другого сайта отклонён'})
  if env.get('CONTENT_TYPE','').split(';')[0].strip().lower()!='application/json': return send(415,{'error':'Требуется JSON'})
  n=int(env.get('CONTENT_LENGTH') or 0)
  if not 0<n<=MAX_BODY: return send(413,{'error':'Недопустимый размер запроса'})
  def invalid_constant(value): raise ValueError('Non-finite number')
  d=json.loads(env['wsgi.input'].read(n),parse_constant=invalid_constant)
  if not isinstance(d,dict): raise ValueError('Expected object')
  if path in ('/api/login','/api/register'):
   name=d.get('name'); p=d.get('password')
   if not isinstance(name,str) or not isinstance(p,str): raise ValueError('Invalid credentials')
   name=name.strip()
   if not 3<=len(name)<=50 or not 8<=len(p)<=128 or any(ord(ch)<32 for ch in name): raise ValueError('Invalid credentials')
   ip=env.get('REMOTE_ADDR','unknown')
   # Railway's proxy address can be shared. Global and name limits also apply.
   if CLOUD: ip=env.get('HTTP_X_FORWARDED_FOR',ip).split(',')[-1].strip()[:100]
   if not allow_auth(name,ip,path.rsplit('/',1)[1]): return send(429,{'error':'Слишком много попыток. Попробуйте через 10 минут.'})
   if path.endswith('register'):
    salt=secrets.token_hex(16); hashed=digest(p,salt)
    try:
     with db() as c: c.execute('INSERT INTO users(name,salt,password) VALUES(?,?,?)',(name,salt,hashed))
    except sqlite3.IntegrityError: return send(409,{'error':'Имя уже занято'})
   with db() as c: u=c.execute('SELECT id,salt,password FROM users WHERE name=?',(name,)).fetchone()
   calculated=digest(p,u[1] if u else '00'*16)
   if not u or not hmac.compare_digest(u[2],calculated): return send(401,{'error':'Неверное имя или пароль'})
   new_token=secrets.token_hex(32)
   with db() as c:
    c.execute('DELETE FROM sessions WHERE token=? OR expires<=?',(token,int(time.time())))
    c.execute('INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)',(new_token,u[0],int(time.time())+SESSION_AGE))
   return send(200,{'ok':True},session_cookie(new_token))
  if path=='/api/logout':
   with db() as c: c.execute('DELETE FROM sessions WHERE token=?',(token,))
   return send(200,{'ok':True},session_cookie('',0))
  with db() as c:
   u=get_user(c,token)
   if not u: return send(401,{'error':'Войдите в аккаунт'})
   if path=='/api/leaderboard/consent':
    enabled=d.get('enabled')
    if not isinstance(enabled,bool): return send(400,{'error':'Неверная настройка участия'})
    if enabled: c.execute('INSERT OR IGNORE INTO leaderboard_consent(user_id) VALUES(?)',(u[0],))
    else: c.execute('DELETE FROM leaderboard_consent WHERE user_id=?',(u[0],))
    result={'enabled':enabled}
   elif path=='/api/state':
    finance=d.get('finance'); pet=d.get('pet')
    if not isinstance(finance,dict) or not isinstance(pet,dict) or not all(isinstance(finance.get(k),list) for k in ('transactions','budgets')): raise ValueError('Invalid state')
    raw=json.dumps({'finance':finance,'pet':pet},ensure_ascii=False,allow_nan=False)
    if len(raw.encode('utf-8'))>MAX_BODY: return send(413,{'error':'Слишком много данных'})
    c.execute('UPDATE users SET data=? WHERE id=?',(raw,u[0])); result={'ok':True}
   else: return send(404,{'error':'Не найдено'})
  return send(200,result)
 except (ValueError,TypeError,KeyError,OverflowError,UnicodeError,RecursionError): return send(400,{'error':'Проверьте данные: имя от 3 символов, пароль от 8'})
 except Exception:
  logging.exception('Server request failed')
  return send(500,{'error':'Ошибка сервера. Попробуйте позже.'})

def start_rates_worker():
 def loop():
  while True:
   try: exchange_rates()
   except Exception: logging.exception('Currency worker failed')
   time.sleep(900)
 threading.Thread(target=loop,daemon=True,name='currency-refresh').start()

if __name__=='__main__':
 import webbrowser
 from wsgiref.simple_server import make_server, WSGIServer
 from socketserver import ThreadingMixIn
 class ThreadedServer(ThreadingMixIn,WSGIServer): daemon_threads=True
 port=int(os.environ.get('PORT','8000')); host='0.0.0.0' if CLOUD else '127.0.0.1'
 httpd=make_server(host,port,application,server_class=ThreadedServer)
 print(f'Приложение запущено: http://{host}:{port}. Не закрывайте это окно.',flush=True)
 start_rates_worker()
 if not CLOUD and os.environ.get('FINANCE_NO_BROWSER')!='1': threading.Timer(.5,lambda:webbrowser.open(f'http://127.0.0.1:{port}')).start()
 httpd.serve_forever()
