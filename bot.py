import os, sqlite3, asyncio, tempfile, sys, re, calendar
from decimal import Decimal
from pathlib import Path
from datetime import date
from telegram import Update, InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters
BASE=Path(__file__).resolve().parent
DB_PATH=Path(os.getenv('ATTENDANCE_DB_PATH', str(BASE/'attendance_bot.db')))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
# Cloud backup: single writer, version-checked snapshots.
import base64, hashlib, json, urllib.request, time, logging
BACKUP_URL=os.getenv('BACKUP_API_URL','').strip()
BACKUP_KEY=os.getenv('BACKUP_API_KEY','').strip()
CLOUD_ENABLED=bool(BACKUP_URL and BACKUP_KEY)
CLOUD_INTERVAL=max(60,int(os.getenv('BACKUP_INTERVAL_SECONDS','3600')))
cloud_version=None
cloud_hash=None
cloud_status='لم تتم المزامنة بعد'
cloud_ready=False

def cloud_api(action, **fields):
    body=json.dumps(dict(action=action,key=BACKUP_KEY,**fields)).encode()
    req=urllib.request.Request(BACKUP_URL,data=body,headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=60) as res:
        raw=res.read()
        content_type=res.headers.get('Content-Type','unknown')
        try: result=json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError(f'Backup API returned non-JSON (HTTP {res.status}, {content_type}, {len(raw)} bytes). Check Web app deployment and permissions.') from exc
    if not isinstance(result,dict): raise RuntimeError('Invalid backup API response')
    if not result.get('ok'): raise RuntimeError(result.get('error','Cloud API failed'))
    return result

def validate_db(path):
    with sqlite3.connect(path) as conn:
        if conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise ValueError('Invalid SQLite database')
        tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'users','settings','payments','preferences','events'} <= tables: raise ValueError('Incomplete database')

def cloud_bootstrap():
    global cloud_version,cloud_hash,cloud_ready,cloud_status
    if bool(BACKUP_URL)!=bool(BACKUP_KEY): raise RuntimeError('Set both backup environment variables')
    if not CLOUD_ENABLED: return
    local=DB_PATH.exists() and DB_PATH.stat().st_size>0
    if local: validate_db(DB_PATH)
    try: result=cloud_api('restore')
    except Exception:
        if not local: raise RuntimeError('Cloud unavailable; refusing to initialize empty database')
        cloud_status='تعذر الاتصال - النسخ متوقف لحماية البيانات'; return
    if result.get('exists'):
        cloud_version=result['version']; cloud_hash=result['hash']
        if not local:
            data=result['data']
            if hashlib.sha256(data.encode()).hexdigest()!=cloud_hash: raise ValueError('Backup checksum mismatch')
            fd,tmp=tempfile.mkstemp(dir=DB_PATH.parent); os.close(fd)
            try:
                Path(tmp).write_bytes(base64.b64decode(data,validate=True)); validate_db(tmp); os.replace(tmp,DB_PATH)
            finally:
                if os.path.exists(tmp): os.unlink(tmp)
            cloud_status='تمت الاستعادة من Google Sheets'
        else:
            # Never assume a different local snapshot is newer than the cloud.
            with sqlite3.connect(DB_PATH) as conn:
                local_version=conn.execute('SELECT v FROM settings WHERE k=?',('cloud_base_version',)).fetchone()
            if not local_version or local_version[0]!=cloud_version:
                cloud_status='تعارض النسخ - المزامنة متوقفة'; return
    cloud_ready=True

cloud_bootstrap()

DB=sqlite3.connect(DB_PATH); DB.row_factory=sqlite3.Row
DB.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, lang TEXT DEFAULT 'ar', used INTEGER DEFAULT 0, credits INTEGER DEFAULT 0); CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT); CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, status TEXT DEFAULT 'pending', price TEXT);''')
for k,v in [('mode','free'),('price','50'),('quota','1'),('wallet',os.getenv('ATTENDANCE_WALLET',''))]: DB.execute('INSERT OR IGNORE INTO settings VALUES (?,?)',(k,v))
DB.commit()
ADMIN=int(os.getenv('ATTENDANCE_ADMIN_ID','0')); LOCK=asyncio.Semaphore(2)
def setting(k): return DB.execute('SELECT v FROM settings WHERE k=?',(k,)).fetchone()[0]
def user(uid):
 DB.execute('INSERT OR IGNORE INTO users(id) VALUES (?)',(uid,)); DB.commit(); return DB.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
def t(uid,ar,en): return ar if user(uid)['lang']=='ar' else en
def kb(*rows): return K([[B(label,callback_data=key) for label,key in row] for row in rows])
def home(uid):
 rows=[[(t(uid,'📊 إنشاء تقرير جديد','📊 New report'),'new')]]
 account=(t(uid,'👤 حسابي','👤 My account'),'account')
 if setting('mode')=='paid':
  rows.append([(t(uid,'💳 الأسعار والشحن','💳 Pricing & top-up'),'pricing'),account])
 else:
  rows.append([account])
 rows.append([('🌐 العربية / English','language'),(t(uid,'📚 دليل الاستخدام','📚 User guide'),'help')])
 return kb(*rows)
def welcome(uid):
 r=user(uid); balance=t(uid,'الاستخدام مجاني حالياً','Currently free') if setting('mode')=='free' else t(uid,f'تقارير مجانية: {max(0,int(setting("quota"))-r["used"])} | رصيد مدفوع: {r["credits"]}',f'Free reports: {max(0,int(setting("quota"))-r["used"])} | Paid credits: {r["credits"]}')
 return t(uid,'📊 Attendance Pro\n━━━━━━━━━━━━━━\nأهلاً بيك! حوّل ملف البصمة لتقرير جاهز في دقائق.\n\n','📊 Attendance Pro\n━━━━━━━━━━━━━━\nTurn your fingerprint file into a ready-to-use report.\n\n')+balance
async def panel(c,m,text,reply_markup=None):
 from telegram.error import BadRequest
 old=c.user_data.get('_panel')
 if old:
  try:
   return await c.bot.edit_message_text(chat_id=m.chat_id,message_id=old,text=text,reply_markup=reply_markup)
  except BadRequest as e:
   if 'not modified' in str(e).lower():return
 new=await m.reply_text(text,reply_markup=reply_markup);c.user_data['_panel']=new.message_id;return new
def reset(d):
 old=d.get('_panel');d.clear()
 if old:d['_panel']=old
def defaults(): return dict(start='08:00',end='17:00',weekend='Sunday',basis='30',late='15',early='15',ot='30',rest_ot='all',grace='full',from_date='',to_date='',holidays='',break_min='0')
async def start(u,c):
 uid=u.effective_user.id; user(uid)
 if c.user_data.get('busy'): return await u.effective_message.reply_text('Processing…')
 reset(c.user_data); await panel(c,u.effective_message,welcome(uid),reply_markup=home(uid))
async def config(c,msg,uid,d):
 s=d['settings']; ar=user(uid)['lang']=='ar'; labels=['الوردية','الراحة','أساس الشهر','التأخير / المبكر / الإضافي (دقائق)','الفترة','العطلات','الراحة بالدقائق'] if ar else ['Shift','Weekly off','Month basis','Late / early / OT (min)','Period','Holidays','Break minutes']; vals=[s['start']+' – '+s['end'],s['weekend'] or '—',s['basis'],s['late']+' / '+s['early']+' / '+s['ot'],(s['from_date']+' – '+s['to_date']) if s['from_date'] else ('تلقائي' if ar else 'Auto'),s['holidays'] or '—',s['break_min']]; text=t(uid,'⚙️ إعدادات التقرير\n━━━━━━━━━━━━━━\nراجع الإعدادات أو اضغط إنشاء التقرير.\n\n','⚙️ Report settings\n━━━━━━━━━━━━━━\nReview settings or generate your report.\n\n')+'\n'.join(f'{k}: {v}' for k,v in zip(labels,vals)); await panel(c,msg,text,reply_markup=kb([(t(uid,'تعديل الوردية','Shift'),'edit:shift'),(t(uid,'الراحة الأسبوعية','Weekly off'),'edit:weekend')],[(t(uid,'أساس الشهر','Month basis'),'basis'),(t(uid,'السماح بالدقائق','Thresholds'),'edit:threshold')],[(t(uid,'فترة التقرير','Period'),'edit:period'),(t(uid,'العطلات','Holidays'),'edit:holidays')],[(t(uid,'مدة الراحة','Break'),'edit:break'),(t(uid,'إضافي الراحة','Rest OT'),'rest')],[(t(uid,'قائمة الموظفين','Roster'),'aux:roster'),(t(uid,'الإجازات','Leaves'),'aux:leaves'),(t(uid,'الورديات','Shifts'),'aux:shifts')],[(t(uid,'إنشاء التقرير','Generate report'),'run')],[(t(uid,'إلغاء','Cancel'),'cancel')]))
async def admin(u,c):
 if u.effective_user.id!=ADMIN:return
 n=DB.execute('SELECT count(*),coalesce(sum(used),0) FROM users').fetchone(); await u.effective_message.reply_text(f'Users: {n[0]} | Reports: {n[1]}\nMode: {setting("mode")} | Price: {setting("price")} EGP | Free quota: {setting("quota")}\n/mode free or paid\n/price 50\n/quota 1\n/wallet 010xxxxxxxx')
def valid_price(value):
 value=value.strip().translate(str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫','01234567890123456789.'))
 if not re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,2})?',value): raise ValueError('Invalid price')
 n=Decimal(value)
 if not 0<n<=100000: raise ValueError('Invalid price')
 return format(n.normalize(),'f')

async def progress(c,m,uid,percent,ar,en):
 bar='█'*(percent//10)+'░'*(10-percent//10)
 try: await panel(c,m,t(uid,'⏳ جاري إنشاء التقرير','⏳ Generating report')+'\n━━━━━━━━━━━━━━\n'+bar+f'  {percent}%\n\n'+t(uid,ar,en))
 except Exception: pass  # UI failure must not interrupt report generation

async def adminset(u,c):
 if u.effective_user.id!=ADMIN:return
 k=u.message.text.split()[0].split('@')[0][1:]; v=' '.join(c.args)
 if k=='price':
  try: v=valid_price(v)
  except ValueError: return await u.message.reply_text('Invalid price')
 if (k=='mode' and v not in ('free','paid')) or (k=='quota' and (not v.isdigit() or int(v)>100000)) or (k=='wallet' and not re.fullmatch(r'01\d{9}',v)):return await u.message.reply_text('Invalid value')
 DB.execute('UPDATE settings SET v=? WHERE k=?',(v,k)); DB.commit(); await u.message.reply_text('Saved')
async def callback(u,c):
 q=u.callback_query; await q.answer(); uid=q.from_user.id; d=c.user_data; x=q.data; m=q.message
 if x.startswith(('approve:','reject:')):
  if uid!=ADMIN:return
  pid=int(x.split(':')[1]); p=DB.execute('SELECT * FROM payments WHERE id=? AND status="pending"',(pid,)).fetchone()
  if not p:return await m.reply_text('Already handled')
  ok=x.startswith('approve'); DB.execute('UPDATE payments SET status=? WHERE id=?',('approved' if ok else 'rejected',pid));
  if ok: wallet_move(p['uid'], cents(p['price']), 'deposit', pid); event('payment',float(p['price']))
  DB.commit(); await m.reply_text('Approved' if ok else 'Rejected'); await c.bot.send_message(p['uid'],t(p['uid'],'تم تأكيد الدفع. اضغط إنشاء التقرير أو ابدأ تقرير جديد.' if ok else 'تم رفض الدفع.','Payment approved. Generate your report or start a new one.' if ok else 'Payment rejected.')); return
 if d.get('busy'):return await panel(c,m,t(uid,'جاري التحليل','Processing'))
 if x=='home':reset(d);return await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x=='back':
  d['stage']='config' if 'file' in d else '';return await config(c,m,uid,d) if 'file' in d else await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x in ('pricing','account','help'):
  r=user(uid); price=setting('price'); texts={'pricing':t(uid,f'💳 الأسعار\nسعر التقرير: {price} جنيه\nالوضع الحالي: '+('مجاني' if setting('mode')=='free' else 'مدفوع'),f'💳 Pricing\nReport: {price} EGP\nMode: '+setting('mode')),'account':welcome(uid)+t(uid,f'\nالتقارير المنجزة: {r["used"]}',f'\nCompleted reports: {r["used"]}'),'help':t(uid,'ℹ️ ارفع ملف Excel أو CSV يحتوي على ID و Timestamp. راجع الإعدادات ثم اضغط إنشاء التقرير.','ℹ️ Upload Excel or CSV with ID and Timestamp. Review settings and generate.')}
  return await panel(c,m,texts[x],reply_markup=kb([(t(uid,'شحن الرصيد','Top up'),'buy')],[(t(uid,'رجوع','Back'),'home')]) if x=='pricing' else kb([(t(uid,'رجوع','Back'),'home')]))
 if x=='language':return await panel(c,m,'Language / اللغة',reply_markup=kb([('العربية','lang:ar'),('English','lang:en')]))
 if x.startswith('lang:'):
  DB.execute('UPDATE users SET lang=? WHERE id=?',(x[5:],uid));DB.commit();return await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x=='new':
  reset(d);d['stage']='file';d['settings']=defaults();return await panel(c,m,t(uid,'ارفع ملف Excel أو CSV بأعمدة ID و Timestamp.','Upload Excel or CSV with ID and Timestamp columns.'),reply_markup=kb([(t(uid,'رجوع','Back'),'home')]))
 if x=='cancel':reset(d);return await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x=='buy':
  if not setting('wallet') or not ADMIN:return await panel(c,m,t(uid,'الدفع غير متاح حالياً.','Payment unavailable.'))
  d['stage']='payment';d['price']=d.pop('topup_amount',setting('price'));return await panel(c,m,t(uid,f'حوّل {d["price"]} جنيه إلى {setting("wallet")} وأرسل صورة التحويل.',f'Transfer {d["price"]} EGP to {setting("wallet")} and send a screenshot.'))
 if 'file' not in d:return await panel(c,m,t(uid,'ابدأ تقرير جديد أولاً','Start a new report first'),reply_markup=home(uid))
 if x.startswith('aux:'):d['stage']=x;return await panel(c,m,t(uid,'ارفع الملف الاختياري بالأعمدة التالية: ','Upload optional file with columns: ')+{'roster':'ID, Name, Department','leaves':'ID, Date, Type (leave/late/early), Minutes','shifts':'ID, Date, Start, End'}[x[4:]])
 if x.startswith('edit:'):
  d['stage']=x;return await panel(c,m,{'shift':'08:00 17:00','weekend':'Sunday or Friday,Saturday or none','threshold':'15 15 30','period':'2026-11-01 2026-11-30 or auto','holidays':'2026-11-01,2026-11-02 or none','break':'30'}[x[5:]],reply_markup=kb([(t(uid,'رجوع','Back'),'back')]))
 if x=='basis':return await panel(c,m,'Month basis / أساس الشهر',reply_markup=kb([('30','set:basis:30'),('Actual / فعلي','set:basis:actual'),('Working / عمل','set:basis:working')]))
 if x=='rest':return await panel(c,m,'Rest overtime / إضافي الراحة',reply_markup=kb([('All / كامل','set:rest_ot:all'),('Excess / زائد','set:rest_ot:excess'),('None / لا','set:rest_ot:none')]))
 if x.startswith('set:'):
  _,k,v=x.split(':');d['settings'][k]=v;d['stage']='config';return await config(c,m,uid,d)
 if x=='run':
  r=user(uid); paid=setting('mode')=='paid' and r['used']>=int(setting('quota'))
  charge=cents(setting('price')) if paid else 0
  if paid and r['wallet_balance']<charge:return await panel(c,m,t(uid,'تحتاج شحن الرصيد','Top up your wallet'),reply_markup=kb([('Vodafone Cash','buy')]))
  d['busy']=True
  try:
   await progress(c,m,uid,10,'جاري تجهيز البيانات','Preparing data')
   async with LOCK:
    with tempfile.TemporaryDirectory() as tmp:
     async def download(item,name):
      path=Path(tmp)/(name+'.csv'); path.write_bytes(item); return str(path)
     inp=await download(d['file'],'punches'); out=Path(tmp)/'Attendance_Report.xlsx'; args=[sys.executable,str(BASE/'attendance_analyzer_v4.py'),inp,'--output',str(out),'--lang',r['lang']]
     for k,v in d['settings'].items():
      if v or k=='weekend':args.extend(['--'+k.replace('_','-'),v])
     for k in ('roster','leaves','shifts'):
      if k in d:args.extend(['--'+k,await download(d[k],k)])
     proc=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
     task=asyncio.create_task(proc.communicate())
     try:
      await progress(c,m,uid,30,'جاري تحليل البيانات وتجهيز Excel','Analyzing data and building Excel')
      deadline=asyncio.get_running_loop().time()+120
      percent=30
      while not task.done():
       remaining=deadline-asyncio.get_running_loop().time()
       if remaining<=0: raise asyncio.TimeoutError
       done,_=await asyncio.wait({task},timeout=min(2,remaining))
       if not done:
        percent=min(80,percent+10)
        await progress(c,m,uid,percent,'جاري المعالجة (تقدم تقديري)','Processing (estimated progress)')
      _,err=task.result()
     except (asyncio.TimeoutError,asyncio.CancelledError):
      if proc.returncode is None: proc.kill()
      await task
      raise
     if proc.returncode:raise ValueError('Invalid input or settings')
     await progress(c,m,uid,90,'تم إنشاء الملف، جاري الإرسال','File created, sending report')
     with out.open('rb') as f:await m.reply_document(f,filename=out.name,caption=t(uid,'تقرير الحضور جاهز','Your attendance report is ready'))
     DB.execute('UPDATE users SET used=used+1 WHERE id=?',(uid,));
     if paid: wallet_move(uid,-charge,'report')
     event('success');DB.commit()
   await progress(c,m,uid,100,'تم إرسال التقرير بنجاح','Report delivered successfully')
   old=d.get('_panel'); reset(d);d.pop('_panel',None);
   if old:
    try: await c.bot.delete_message(m.chat_id,old)
    except Exception: pass
   await panel(c,m,t(uid,'✅ التقرير جاهز.','✅ Report ready.'),reply_markup=home(uid))
  except Exception as e: event('failure'); DB.commit(); await panel(c,m,t(uid,'تعذر إنشاء التقرير. راجع الأعمدة والإعدادات. لم يتم خصم رصيد.','Report failed. Check columns and settings. No credit charged.'),kb([(t(uid,'رجوع','Back'),'back')]))
  finally:d.pop('busy',None)
async def receive(u,c):
 m=u.message;uid=m.from_user.id;d=c.user_data;stage=d.get('stage','');user(uid)
 if d.get('busy'):return
 if stage=='payment' and (m.photo or m.document):
  cur=DB.execute('INSERT INTO payments(uid,price) VALUES (?,?)',(uid,d['price']));DB.commit();pid=cur.lastrowid; await c.bot.copy_message(ADMIN,m.chat_id,m.message_id);await c.bot.send_message(ADMIN,f'Payment #{pid} | User {uid} | {d["price"]} EGP',reply_markup=kb([('Approve',f'approve:{pid}'),('Reject',f'reject:{pid}')]));d['stage']='config' if 'file' in d else '';return
 if m.document and (stage=='file' or stage.startswith('aux:')):
  ext=Path(m.document.file_name or '').suffix.lower()
  if ext not in ('.xlsx','.xls','.csv','.txt') or (m.document.file_size or 0)>10_000_000:return await m.reply_text('Excel / CSV only, max 10 MB')
  d['file' if stage=='file' else stage[4:]]=(m.document.file_id,ext);d['stage']='config';return await config(c,m,uid,d)
 if stage.startswith('edit:') and m.text:
  s=d['settings'];v=m.text.strip();k=stage[5:]
  try:
   if k=='shift':
    a,b=v.split();from datetime import datetime;datetime.strptime(a,'%H:%M');datetime.strptime(b,'%H:%M');assert a!=b;s.update(start=a,end=b)
   elif k=='weekend':
    assert v.lower()=='none' or all(i.strip().lower() in [j.lower() for j in calendar.day_name] for i in v.split(','));s['weekend']='' if v.lower()=='none' else v
   elif k=='threshold':
    a,b,z=map(int,v.split());assert all(0<=i<=1440 for i in (a,b,z));s.update(late=str(a),early=str(b),ot=str(z))
   elif k=='period':
    a,b=('','') if v=='auto' else v.split();assert not a or 0<=(date.fromisoformat(b)-date.fromisoformat(a)).days<=366;s.update(from_date=a,to_date=b)
   elif k=='holidays':
    if v!='none': [date.fromisoformat(i.strip()) for i in v.split(',')]
    s['holidays']='' if v=='none' else v
   elif k=='break':assert 0<=int(v)<1440;s['break_min']=v
  except (ValueError,AssertionError):return await m.reply_text(t(uid,'القيمة غير صحيحة، حاول مرة أخرى','Invalid value, try again'))
  d['stage']='config';return await config(c,m,uid,d)
 await panel(c,m,welcome(uid),reply_markup=home(uid))
def start_web_server():
 import threading
 from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
 class HealthHandler(BaseHTTPRequestHandler):
  def do_GET(self):
   self.send_response(200)
   self.send_header('Content-Type', 'text/plain; charset=utf-8')
   self.end_headers()
   self.wfile.write(b'Attendance Pro web process is running')
 server = ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '10000'))), HealthHandler)
 threading.Thread(target=server.serve_forever, daemon=True).start()
 print('HTTP server listening on port', server.server_port, flush=True)

def main():
 token=os.getenv('ATTENDANCE_BOT_TOKEN');
 if not token or not ADMIN:raise SystemExit('Set ATTENDANCE_BOT_TOKEN and ATTENDANCE_ADMIN_ID first')
 start_web_server()
 app=Application.builder().token(token).post_init(backup_start).post_shutdown(backup_stop).build();app.add_handler(CommandHandler('start',start));app.add_handler(CommandHandler('admin',admin));app.add_handler(CommandHandler(['mode','price','quota','wallet'],adminset));app.add_handler(CallbackQueryHandler(callback));app.add_handler(MessageHandler(~filters.COMMAND,receive));app.run_polling()
# UI and input normalization layer
import json, io
import pandas as pd
import xlsxwriter
from datetime import datetime, timedelta
from attendance_analyzer_v4 import read as read_table
DB.execute('CREATE TABLE IF NOT EXISTS preferences(uid INTEGER PRIMARY KEY, data TEXT)'); DB.commit()
old_callback=callback
old_receive=receive
old_panel=panel
old_reset=reset

def reset(d):
    old_reset(d)

def tr(uid, ar, en): return t(uid,ar,en)
def backrow(uid): return [(tr(uid,'↩ رجوع','↩ Back'),'back')]
async def panel(c,m,text,reply_markup=None):
    d=c.user_data; old=d.get('_panel'); mid=m.message_id
    if old and mid>old:
        try: await c.bot.delete_message(m.chat_id,old)
        except Exception: pass
        d.pop('_panel',None)
    return await old_panel(c,m,text,reply_markup)

def saved(uid):
    s=defaults(); r=DB.execute('SELECT data FROM preferences WHERE uid=?',(uid,)).fetchone()
    if r: s.update(json.loads(r[0]))
    return s

def config_text(uid,d):
    s=d['settings']
    ar=user(uid)['lang']=='ar'
    def dt(v):
        return date.fromisoformat(v).strftime('%d/%m/%Y') if v else ('تلقائي' if ar else 'Auto')
    def clock(v):
        h,m=map(int,v.split(':'))
        return f'{h%12 or 12:02d}:{m:02d} '+(('صباحاً' if h<12 else 'مساءً') if ar else ('AM' if h<12 else 'PM'))
    days=dict(zip(calendar.day_name,['الاثنين','الثلاثاء','الأربعاء','الخميس','الجمعة','السبت','الأحد']))
    off=', '.join(days.get(x,x) if ar else x for x in s['weekend'].split(',') if x) or ('بدون راحة أسبوعية' if ar else 'No weekly days off')
    basis={'30':('30 يوم ثابت','Fixed 30 days'),'actual':('أيام الشهر الفعلية','Actual calendar days'),'working':('أيام العمل فقط','Working days only')}[s['basis']][0 if ar else 1]
    rest={'all':('كامل ساعات العمل','All worked hours'),'excess':('الساعات الزائدة عن الوردية','Hours beyond normal shift'),'none':('لا يُحتسب إضافي','No overtime'),'separate':('عرض منفصل','Separate reporting')}[s['rest_ot']][0 if ar else 1]
    filename=d.get('filename','')
    grace_note = ('\nطريقة الحساب: الزائد عن السماح فقط' if ar else '\nCalculation: excess only') if s.get('grace')=='excess' else ''
    if ar:
        return f"📋 مراجعة إعدادات التقرير\nتأكد من صحة الإعدادات قبل إنشاء التقرير.\n━━━━━━━━━━━━━━\n📁 بيانات التقرير\nالملف: {filename}\nمن: {dt(s['from_date'])}\nإلى: {dt(s['to_date'])}\n\n🕒 نظام العمل\nبداية العمل: {clock(s['start'])}\nنهاية العمل: {clock(s['end'])}\nالاستراحة: {s['break_min']} دقيقة\nالراحة الأسبوعية: {off}\nأساس حساب الشهر: {basis}\n\n⚙️ قواعد الحضور والانصراف\nسماح التأخير: {s['late']} دقيقة\nسماح الانصراف المبكر: {s['early']} دقيقة\nالحد الأدنى للإضافي: {s['ot']} دقيقة\nإضافي أيام الراحة: {rest}{grace_note}"
    return f"📋 Review report settings\nCheck your settings before generating the report.\n━━━━━━━━━━━━━━\n📁 Report details\nFile: {filename}\nFrom: {dt(s['from_date'])}\nTo: {dt(s['to_date'])}\n\n🕒 Work schedule\nStart: {clock(s['start'])}\nEnd: {clock(s['end'])}\nBreak: {s['break_min']} min\nWeekly off: {off}\nMonth basis: {basis}\n\n⚙️ Attendance rules\nLate allowance: {s['late']} min\nEarly departure allowance: {s['early']} min\nMinimum overtime: {s['ot']} min\nRest-day overtime: {rest}{grace_note}"
def optional_button(uid,d,k,ar,en):
    label=tr(uid,ar,en)
    if k not in d: return ('➕ '+label,'aux:'+k)
    df=pd.read_csv(io.BytesIO(d[k]),dtype=str,keep_default_na=False)
    count=df['ID'].nunique() if k=='roster' else df['Date'].nunique() if k=='holidays' else len(df)
    return (f'✅ {label} ({count})','aux:'+k)

async def config(c,msg,uid,d,received=False):
    d['stage']='config'
    text=config_text(uid,d)
    if received:
        text=tr(uid,'✅ تم استلام الملف\nعدد الموظفين المكتشفين: ','✅ File received\nDetected employees: ')+str(d['count'])+'\n'+text
    text+='\n\n'+tr(uid,'📎 تقدر تضيف للتقرير (اختياري):','📎 Optional report data:')
    await panel(c,msg,text,kb(
        [optional_button(uid,d,'roster','أسماء الموظفين','Employee names'),optional_button(uid,d,'leaves','إجازات وأذونات','Leaves & permissions')],
        [optional_button(uid,d,'holidays','عطلات رسمية','Public holidays'),optional_button(uid,d,'shifts','شيفتات مختلفة','Different shifts')],
        [(tr(uid,'✏️ تعديل الإعدادات','✏️ Edit settings'),'options')],
        [(tr(uid,'🚀 إنشاء التقرير','🚀 Generate report'),'run')],
        [(tr(uid,'🏠 القائمة الرئيسية','🏠 Home'),'home')]))
async def options(c,m,uid,d):
    await panel(c,m,tr(uid,'⚙️ اختار الإعداد المطلوب','⚙️ Choose a setting'),kb([(tr(uid,'الوردية','Shift'),'edit:shift'),(tr(uid,'الراحة الأسبوعية','Weekly off'),'edit:weekend')],[(tr(uid,'التأخير','Late'),'pick:late'),(tr(uid,'المبكر','Early'),'pick:early'),(tr(uid,'الإضافي','Overtime'),'pick:ot')],[(tr(uid,'أساس الشهر','Month basis'),'basis'),(tr(uid,'مدة الاستراحة','Break'),'pick:break_min')],[(tr(uid,'الفترة','Period'),'edit:period'),(tr(uid,'إضافي الراحة','Rest OT'),'rest')],[(tr(uid,'إعدادات متقدمة','Advanced settings'),'advanced')],backrow(uid)))
SPECS={'file':(['ID','Timestamp'],['1001','2026-11-01 08:00:00']), 'roster':(['ID','Name','Department'],['1001','Ahmed','HR']), 'leaves':(['ID','From','To','Type','Minutes'],['1001','2026-11-01','2026-11-01','leave',0]), 'shifts':(['ID','Date','Start','End'],['1001','2026-11-01','08:00','17:00']), 'holidays':(['Date'],['2026-11-01'])}
def template(kind):
    cols,example=SPECS[kind]
    examples={
        'file': [['1001','2026-11-02 08:00:00'],['1001','2026-11-02 17:00:00'],['1002','2026-11-02 08:15:00']],
        'roster': [['1001','أحمد محمد','HR'],['1002','محمود علي','Accounts'],['1003','محمد حسن','Production']],
        'leaves': [['1001','2026-11-05','2026-11-07','leave',0],['1002','2026-11-10','2026-11-10','late',60],['1003','2026-11-15','2026-11-15','early',30]],
        'holidays': [['2026-11-10'],['2026-11-20'],['2026-11-21']],
        'shifts': [['1001','2026-11-05','07:00','15:00'],['1002','2026-11-05','14:00','22:00'],['1003','2026-11-05','22:00','06:00']]}
    notes={
        'file': [('ID: fingerprint employee code','ID: كود الموظف على جهاز البصمة'),('Timestamp: date and time of each punch','Timestamp: تاريخ ووقت كل بصمة')],
        'roster': [('ID: exact fingerprint code; one row per employee','ID: نفس كود البصمة؛ صف واحد لكل موظف'),('Name: employee name; Department: optional','Name: اسم الموظف؛ Department: القسم اختياري'),('Include employees with no punches if needed','ضيف الموظفين اللي مبصموش طول الفترة لو محتاج تحسب غيابهم')],
        'leaves': [('ID: exact fingerprint employee code','ID: نفس كود الموظف على جهاز البصمة'),('From / To: inclusive dates; same date for permissions','From / To: من وإلى تاريخ شاملين؛ الإذن في يوم واحد'),('leave: full-day leave; Minutes = 0','leave: إجازة يوم كامل أو أكثر؛ الدقائق = صفر'),('late: approved late arrival; Minutes = approved minutes','late: إذن تأخير؛ اكتب عدد الدقائق المسموح بها'),('early: approved early departure; Minutes = approved minutes','early: إذن انصراف مبكر؛ اكتب عدد الدقائق المسموح بها')],
        'holidays': [('Date: one public holiday per row','Date: تاريخ كل عطلة رسمية في صف منفصل'),('Do not enter weekly rest days here','متضيفش الراحة الأسبوعية هنا؛ موجودة في إعدادات البوت'),('Example dates are fictional, not official holidays','التواريخ في المثال افتراضية وليست عطلات رسمية')],
        'shifts': [('ID: exact fingerprint employee code','ID: نفس كود الموظف على جهاز البصمة'),('Date: shift start date; one shift per employee per day','Date: تاريخ بداية الشيفت؛ شيفت واحد لكل موظف في اليوم'),('Start / End: 24-hour time, e.g. 07:00','Start / End: وقت البداية والنهاية بنظام 24 ساعة'),('22:00 to 06:00 ends the following day','22:00 إلى 06:00 يعني نهاية الشيفت في اليوم التالي'),('Only enter exceptions to the default work schedule','ضيف بس الموظفين اللي مواعيدهم مختلفة عن النظام الأساسي')]}
    buf=io.BytesIO(); w=xlsxwriter.Workbook(buf,{'in_memory':True}); s=w.add_worksheet('Data'); a=w.add_worksheet('Example')
    h=w.add_format({'bold':True,'bg_color':'#17365D','font_color':'white','valign':'vcenter'})
    note=w.add_format({'text_wrap':True,'valign':'vcenter','font_color':'#17365D','bg_color':'#EFF6FF'})
    for sheet in (s,a):
        sheet.write_row(0,0,cols,h); sheet.set_row(0,28); sheet.freeze_panes(1,0); sheet.hide_gridlines(2)
    s.autofilter(0,0,500,len(cols)-1)
    for j,k in enumerate(cols):
        optional=k=='Department'; fmt={'bg_color':'#E8F3FF' if optional else '#FFF8DF','num_format':'@' if k in ('ID','Start','End') else 'General'}
        if k in ('Date','From','To'): fmt['num_format']='yyyy-mm-dd'; s.data_validation(1,j,5000,j,{'validate':'date','criteria':'between','minimum':datetime(2000,1,1),'maximum':datetime(2100,1,1)})
        if k=='Minutes': s.data_validation(1,j,5000,j,{'validate':'integer','criteria':'between','minimum':0,'maximum':1440})
        if k=='Type': s.data_validation(1,j,5000,j,{'validate':'list','source':['leave','late','early']})
        s.set_column(j,j,28 if k in ('Name','Timestamp') else 20,w.add_format(fmt)); a.set_column(j,j,24)
    for i,row in enumerate(examples[kind],1): a.write_row(i,0,row)
    last=max(3,len(cols)-1); a.set_column(len(cols),last,24) if len(cols)<=last else None
    r=len(examples[kind])+3
    a.merge_range(r,0,r,last,'Instructions / التعليمات — Fill Data only / املأ صفحة Data فقط',h); a.set_row(r,28)
    for en,ar in [('Keep the original headers; examples are for guidance only','متغيرش أسماء الأعمدة؛ الأمثلة للتوضيح فقط')]+notes[kind]:
        r+=1; a.merge_range(r,0,r,last,en+'\n'+ar,note); a.set_row(r,40)
    w.close(); return buf.getvalue()
async def extras(c,m,uid,d):
    return await config(c,m,uid,d)
async def upload_screen(c,m,uid,d,k):
    d['stage']='file' if k=='file' else 'aux:'+k
    await panel(c,m,tr(uid,'ارفع ملف Excel أو CSV، أو حمّل نموذج جاهز للتعبئة.','Upload Excel or CSV, or download a blank template.'),kb([(tr(uid,'📥 تحميل نموذج','📥 Download template'),'template:'+k)],[(tr(uid,'حذف الملف','Remove file'),'remove:'+k)] if k in d and k!='file' else backrow(uid),backrow(uid)) if k in d and k!='file' else kb([(tr(uid,'📥 تحميل نموذج','📥 Download template'),'template:'+k)],backrow(uid)))

def normalize(path,kind):
    df=read_table(path); df.columns=[str(x).strip() for x in df.columns]; df=df.loc[~df.astype(str).apply(lambda x:x.str.strip().eq('')).all(axis=1)].copy()
    aliases={'ID':['id','employee id','employee code','emp id','ac-no.','الكود','كود الموظف','رقم الموظف'],'Timestamp':['timestamp','datetime','date time','punch time','وقت البصمة','التاريخ والوقت'],'Date':['date','التاريخ'],'Time':['time','الوقت'],'Name':['name','employee name','الاسم'],'Department':['department','القسم'],'From':['from','من تاريخ'],'To':['to','إلى تاريخ','الى تاريخ'],'Type':['type','النوع'],'Minutes':['minutes','دقائق الإذن'],'Start':['start','بداية العمل'],'End':['end','نهاية العمل']}
    df=df.rename(columns={c:k for c in df.columns for k,vs in aliases.items() if c.lower() in vs})
    if df.columns.duplicated().any(): raise ValueError('Duplicate headers')
    if kind=='file' and 'Timestamp' not in df and {'Date','Time'}<=set(df): df['Timestamp']=df.Date+' '+df.Time
    if kind=='leaves' and 'Date' not in df:
        rows=[]
        for r in df.to_dict('records'):
            a,b=pd.Timestamp(r['From']),pd.Timestamp(r['To']); n=(b-a).days
            if not 0<=n<=366: raise ValueError('Invalid leave period')
            if r['Type'].lower()!='leave' and n: raise ValueError('Permission must be one day')
            for dt in pd.date_range(a,b): rows.append({'ID':r['ID'],'Date':dt.date().isoformat(),'Type':r['Type'],'Minutes':r.get('Minutes','0')})
        df=pd.DataFrame(rows,columns=['ID','Date','Type','Minutes'])
    required={'file':['ID','Timestamp'],'roster':['ID'],'leaves':['ID','Date','Type'],'shifts':['ID','Date','Start','End'],'holidays':['Date']}[kind]
    if not set(required)<=set(df): raise ValueError('Required: '+', '.join(required))
    if df.empty: raise ValueError('Empty file')
    for col in required:
        if df[col].astype(str).str.strip().eq('').any(): raise ValueError('Empty '+col)
    if 'ID' in df: df['ID']=df.ID.astype(str).str.strip()
    if kind=='roster' and df.ID.duplicated().any(): raise ValueError('Duplicate employee IDs')
    for col in ('Date','Timestamp'):
        if col in df:
            vals=[pd.Timestamp(v) for v in df[col]]
            if any(pd.isna(v) or v.tzinfo is not None for v in vals): raise ValueError('Invalid '+col)
            df[col]=[v.strftime('%Y-%m-%d %H:%M:%S' if col=='Timestamp' else '%Y-%m-%d') for v in vals]
    if kind=='leaves':
        df.Type=df.Type.str.lower().str.strip(); df['Minutes']=df.get('Minutes','0'); df.Minutes=df.Minutes.replace('', '0').astype(int)
        if not df.Type.isin(['leave','late','early']).all() or not df.Minutes.between(0,1440).all(): raise ValueError('Invalid leave type or minutes')
    if kind=='shifts':
        for col in ('Start','End'): df[col]=[datetime.strptime(str(v)[:5],'%H:%M').strftime('%H:%M') for v in df[col]]
        if df.duplicated(['ID','Date']).any() or (df.Start==df.End).any(): raise ValueError('Invalid or duplicate shift')
    return df

async def callback(u,c):
    q=u.callback_query; x=q.data; uid=q.from_user.id; d=c.user_data; m=q.message
    if x.startswith(('approve:','reject:')): return await old_callback(u,c)
    if d.get('busy'): return await q.answer(tr(uid,'جاري التحليل','Processing'))
    if x.startswith('adm:'):
        await q.answer()
        if uid!=ADMIN: return
        _,k,v=x.split(':'); DB.execute('UPDATE settings SET v=? WHERE k=?',(v,k)); DB.commit(); return await admin(u,c)
    if x=='new':
        await q.answer(); reset(d); d['settings']=saved(uid); d['settings'].update(from_date='',to_date='',holidays=''); return await upload_screen(c,m,uid,d,'file')
    if x.startswith('template:'):
        await q.answer(); k=x.split(':')[1]; await m.reply_document(template(k),filename=k+'_template.xlsx'); old=d.pop('_panel',None)
        if old:
            try: await c.bot.delete_message(m.chat_id,old)
            except Exception: pass
        return await upload_screen(c,m,uid,d,k)
    if x=='admin': await q.answer(); return await admin(u,c)
    if x=='advanced':
        await q.answer(); return await panel(c,m,tr(uid,'طريقة حساب الدقائق بعد بلوغ حد السماح','Calculation when threshold is reached'),kb([(tr(uid,'كامل المدة','Full duration'),'grace:full')],[(tr(uid,'الزائد عن السماح فقط','Excess only'),'grace:excess')],[(tr(uid,'رجوع','Back'),'options')]))
    if x in ('grace:full','grace:excess'):
        await q.answer(); d['settings']['grace']=x.split(':')[1]; return await config(c,m,uid,d)
    if x=='options': await q.answer(); return await options(c,m,uid,d)
    if x=='extras': await q.answer(); return await extras(c,m,uid,d)
    if x.startswith('aux:'): await q.answer(); return await upload_screen(c,m,uid,d,x[4:])
    if x.startswith('remove:'):
        await q.answer(); k=x[7:]; d.pop(k,None)
        if k=='holidays': d['settings']['holidays']=''
        return await extras(c,m,uid,d)
    if x.startswith('pick:'):
        await q.answer(); k=x[5:]; vals=[0,5,10,15,20,30,45,60,90]; return await panel(c,m,tr(uid,'اختار عدد الدقائق','Choose minutes'),kb(*[[(str(v),f'set:{k}:{v}') for v in vals[i:i+3]] for i in range(0,len(vals),3)],[(tr(uid,'قيمة أخرى','Custom'),'custom:'+k)],backrow(uid)))
    if x=='edit:shift':
        await q.answer(); return await panel(c,m,tr(uid,'اختار الوردية','Choose shift'),kb(*[[(a+' – '+b,'shift:'+a+','+b)] for a,b in [('08:00','17:00'),('09:00','17:00'),('08:00','16:00'),('14:00','22:00'),('22:00','06:00')]],[(tr(uid,'مخصص','Custom'),'custom:shift')],backrow(uid)))
    if x.startswith('shift:'):
        await q.answer(); a,b=x[6:].split(','); d['settings'].update(start=a,end=b); return await config(c,m,uid,d)
    if x=='edit:weekend' or x.startswith('week:'):
        await q.answer(); s=d['settings']; days=set(filter(None,s['weekend'].split(',')))
        if x.startswith('week:'): k=x[5:]; days.symmetric_difference_update({k}); s['weekend']=','.join(sorted(days))
        names=list(zip(calendar.day_name,['الاثنين','الثلاثاء','الأربعاء','الخميس','الجمعة','السبت','الأحد'])); return await panel(c,m,tr(uid,'حدد أيام الراحة ثم اضغط تم','Select weekly days off then Done'),kb(*[[(('✓ ' if en in days else '')+tr(uid,ar,en),'week:'+en) for en,ar in names[i:i+2]] for i in range(0,7,2)],[(tr(uid,'تم','Done'),'back')]))
    if x=='edit:period':
        await q.answer(); return await panel(c,m,tr(uid,'اختار فترة التقرير','Choose report period'),kb([(tr(uid,'فترة الملف','File period'),'period:auto'),(tr(uid,'الشهر الكامل','Full month'),'period:month')],[(tr(uid,'فترة مخصصة','Custom dates'),'custom:period')],backrow(uid)))
    if x.startswith('period:'):
        await q.answer(); a,b=d['detected'];
        if x.endswith('month'): a=a.replace(day=1); b=b.replace(day=calendar.monthrange(b.year,b.month)[1])
        d['settings'].update(from_date=a.isoformat(),to_date=b.isoformat()); return await config(c,m,uid,d)
    if x.startswith('custom:'):
        await q.answer(); k=x[7:]; d['stage']='custom:'+k; return await panel(c,m,{'shift':'08:00 17:00','period':'2026-11-01 2026-11-30'}.get(k,tr(uid,'اكتب عدد الدقائق','Enter minutes')),kb(backrow(uid)))
    if x=='run' and 'file' in d:
        s={k:v for k,v in d['settings'].items() if k not in ('from_date','to_date','holidays')}; DB.execute('INSERT OR REPLACE INTO preferences VALUES (?,?)',(uid,json.dumps(s))); DB.commit()
    return await old_callback(u,c)

async def receive(u,c):
    m=u.message; uid=m.from_user.id; d=c.user_data; stage=d.get('stage',''); user(uid)
    if d.get('busy'): return
    if stage=='payment':
        await old_receive(u,c)
        if m.photo or m.document:
            try: await m.delete()
            except Exception: pass
            return await panel(c,m,tr(uid,'تم إرسال الدفع للمراجعة','Payment sent for review'),kb(backrow(uid)))
        return
    if m.document and (stage=='file' or stage.startswith('aux:')):
        k='file' if stage=='file' else stage[4:]; ext=Path(m.document.file_name or '').suffix.lower()
        try:
            if ext not in ('.xlsx','.xls','.csv','.txt') or (m.document.file_size or 0)>10_000_000: raise ValueError('Excel / CSV, max 10 MB')
            with tempfile.TemporaryDirectory() as tmp:
                p=Path(tmp)/('input'+ext); await (await c.bot.get_file(m.document.file_id)).download_to_drive(p); df=await asyncio.to_thread(normalize,p,k)
            if k=='file':
                a,b=min(df.Timestamp),max(df.Timestamp); a,b=date.fromisoformat(a[:10]),date.fromisoformat(b[:10]);
                if (b-a).days>366: raise ValueError('Maximum period: 367 days')
                d['detected']=(a,b);
                if (a.year,a.month)==(b.year,b.month): a=a.replace(day=1); b=b.replace(day=calendar.monthrange(b.year,b.month)[1])
                d['settings'].update(from_date=a.isoformat(),to_date=b.isoformat()); d['filename']=m.document.file_name; d['count']=df.ID.nunique()
            if k=='holidays': d['settings']['holidays']=','.join(sorted(set(df.Date)))
            d[k]=df.to_csv(index=False).encode('utf-8-sig')
        except Exception as e:
            try: await m.delete()
            except Exception: pass
            return await panel(c,m,tr(uid,'⚠️ راجع الملف: ','⚠️ Check file: ')+str(e)[:180],kb([(tr(uid,'تحميل نموذج','Download template'),'template:'+k)],backrow(uid)))
        try: await m.delete()
        except Exception: pass
        if k=='file': d['stage']='config'
        if k=='file': return await config(c,m,uid,d,received=True)
        return await extras(c,m,uid,d)
    if stage.startswith('custom:') and m.text:
        k=stage[7:]; v=m.text.strip(); s=d['settings']
        try:
            if k=='shift':
                a,b=v.split(); datetime.strptime(a,'%H:%M'); datetime.strptime(b,'%H:%M'); assert a!=b; s.update(start=a,end=b)
            elif k=='period':
                a,b=map(date.fromisoformat,v.split()); assert 0<=(b-a).days<=366; s.update(from_date=a.isoformat(),to_date=b.isoformat())
            else: assert 0<=int(v)<=1440; s[k]=str(int(v))
        except Exception: return await panel(c,m,tr(uid,'قيمة غير صحيحة، حاول مرة أخرى','Invalid value, try again'),kb(backrow(uid)))
        try: await m.delete()
        except Exception: pass
        return await config(c,m,uid,d)
    try: await m.delete()
    except Exception: pass
    return await panel(c,m,tr(uid,'استخدم الأزرار للمتابعة','Use the buttons to continue'),kb(backrow(uid)))

async def admin(u,c):
    uid=u.effective_user.id
    if uid!=ADMIN:return
    n=DB.execute('SELECT count(*),coalesce(sum(used),0) FROM users').fetchone()
    await panel(c,u.effective_message,f'Admin | الإدارة\nUsers: {n[0]} | Reports: {n[1]}\nMode: {setting("mode")} | Price: {setting("price")} EGP | Quota: {setting("quota")}',kb([('Free','adm:mode:free'),('Paid','adm:mode:paid')],[(str(v)+' EGP',f'adm:price:{v}') for v in (25,50,100)],[(str(v)+' free',f'adm:quota:{v}') for v in (0,1,3)],[('Home','home')]))




# Admin dashboard and daily SQLite snapshots
from zoneinfo import ZoneInfo
import logging
DB.execute('CREATE TABLE IF NOT EXISTS events(kind TEXT, day TEXT, amount REAL DEFAULT 0)')
for k,v in [('last_backup',''),('maintenance','0')]: DB.execute('INSERT OR IGNORE INTO settings VALUES (?,?)',(k,v))
DB.commit()
def cairo_now(): return datetime.now(ZoneInfo('Africa/Cairo'))
def event(kind,amount=0): DB.execute('INSERT INTO events VALUES (?,?,?)',(kind,cairo_now().date().isoformat(),amount))
def scalar(sql,args=()): return DB.execute(sql,args).fetchone()[0]
async def send_backup(bot):
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'attendance_bot.db'
        with sqlite3.connect(path) as dest: DB.backup(dest)
        with path.open('rb') as f: await bot.send_document(ADMIN,f,filename='attendance_bot.db',caption='💾 نسخة احتياطية — '+cairo_now().strftime('%d/%m/%Y %H:%M'))
async def backup_loop(app):
    while True:
        try:
            today=cairo_now().date().isoformat()
            if setting('last_backup')!=today:
                await send_backup(app.bot)
                DB.execute('UPDATE settings SET v=? WHERE k="last_backup"',(today,)); DB.commit()
        except Exception: logging.exception('Daily backup failed; retrying')
        await asyncio.sleep(60)
async def backup_start(app): app.bot_data['backup_task']=asyncio.create_task(backup_loop(app))
async def backup_stop(app):
    task=app.bot_data.get('backup_task')
    if task:
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
async def admin(u,c):
    if u.effective_user.id!=ADMIN:return
    c.user_data.pop('admin_input',None)
    c.user_data.pop('pending_price',None)
    today=cairo_now().date().isoformat(); month=today[:7]+'%'
    pending=scalar('SELECT count(*) FROM payments WHERE status="pending"')
    n=scalar('SELECT count(*) FROM users'); success=scalar('SELECT coalesce(sum(used),0) FROM users')
    daily=scalar('SELECT count(*) FROM events WHERE kind="success" AND day=?',(today,)); failed=scalar('SELECT count(*) FROM events WHERE kind="failure"')
    income=lambda pattern: scalar('SELECT coalesce(sum(amount),0) FROM events WHERE kind="payment" AND day LIKE ?',(pattern,))
    text=f'🛡️ لوحة الإدارة | Attendance Pro\n━━━━━━━━━━━━━━\n📊 إحصائيات الاستخدام\nإجمالي العملاء: {n}\nتقارير اليوم: {daily}\nالتقارير الناجحة: {success}\nالتقارير الفاشلة: {failed}\n\n💰 الإحصائيات المالية\nإيرادات اليوم: {income(today):g} ج.م\nإيرادات الشهر: {income(month):g} ج.م\nمدفوعات قيد المراجعة: {pending}\n\n⚙️ إعدادات الخدمة\nحالة الخدمة: '+('صيانة' if setting('maintenance')=='1' else '🟢 تعمل')+'\nنظام التشغيل: '+('مجاني' if setting('mode')=='free' else 'مدفوع')+f'\nسعر التقرير: {setting("price")} ج.م\nالتجربة المجانية: {setting("quota")} تقرير\n\nآخر نسخة تلقائية: {setting("last_backup") or "لم ترسل بعد"}'
    await panel(c,u.effective_message,text,kb([(f'💳 مراجعة المدفوعات ({pending})','a:payments')],[('👥 إدارة العملاء','a:users'),('⚙️ إعدادات الخدمة','a:settings')],[('📊 تقرير الاستخدام','a:report'),('🎁 إضافة رصيد','a:credit')],[('📢 إرسال إعلان','a:broadcast'),('💾 نسخة احتياطية','a:backup')],[('☁️ النسخ السحابي','a:cloud')],[('🔄 تحديث البيانات','a:home'),('🏠 القائمة الرئيسية','home')]))
previous_callback=callback; previous_receive=receive
async def callback(u,c):
    x=u.callback_query.data; uid=u.effective_user.id; m=u.effective_message; d=c.user_data
    if not x.startswith('a:'):
        if uid!=ADMIN and setting('maintenance')=='1' and x in ('new','run','buy'):
            await u.callback_query.answer('الخدمة تحت الصيانة',show_alert=True);return
        return await previous_callback(u,c)
    await u.callback_query.answer()
    if uid!=ADMIN:return
    key=x[2:];
    if key!='price_confirm': d.pop('pending_price',None)
    back=[('↩ لوحة الإدارة','a:home')]; d.pop('admin_input',None)
    if key=='home':return await admin(u,c)
    if key=='settings':return await panel(c,m,f'⚙️ إعدادات الخدمة\n━━━━━━━━━━━━━━\nالنظام: {setting("mode")}\nالسعر: {setting("price")} ج.م\nالتجربة المجانية: {setting("quota")}\nالمحفظة: {setting("wallet") or "غير محددة"}\nالصيانة: {"مفعلة" if setting("maintenance")=="1" else "متوقفة"}',kb([(selected_label('مجاني',setting('mode')=='free'),'adm:mode:free'),(selected_label('مدفوع',setting('mode')=='paid'),'adm:mode:paid')],[('تعديل السعر','a:price'),('التجربة المجانية','a:quota')],[('رقم المحفظة','a:wallet'),('تبديل الصيانة','a:maintenance')],back))
    if key=='price':
        return await panel(c,m,f'💰 تعديل سعر التقرير\nالسعر الحالي: {setting("price")} ج.م\nاختر السعر أو اكتب سعراً مخصصاً.',kb(*[[(selected_label(str(v)+' ج.م',float(setting('price'))==v),f'a:price_pick:{v}') for v in group] for group in [(10,20,30),(50,75,100)]],[('✏️ إدخال سعر مخصص','a:price_custom')],back))
    if key=='price_custom':
        d['admin_input']='price';return await panel(c,m,f'✏️ السعر الحالي: {setting("price")} ج.م\nاكتب السعر الجديد، مثال: 35 أو 22.50',kb(back))
    if key.startswith('price_pick:'):
        try: d['pending_price']=valid_price(key.split(':',1)[1])
        except ValueError: return await admin(u,c)
        return await panel(c,m,f'تأكيد السعر الجديد: {d["pending_price"]} ج.م؟',kb([('✅ تأكيد','a:price_confirm')],[('إلغاء','a:price')]))
    if key=='price_confirm':
        v=d.pop('pending_price',None)
        if v is not None:
            DB.execute('UPDATE settings SET v=? WHERE k="price"',(valid_price(v),));DB.commit()
        return await admin(u,c)
    if key=='maintenance':
        DB.execute('UPDATE settings SET v=? WHERE k="maintenance"',('0' if setting('maintenance')=='1' else '1',));DB.commit();return await admin(u,c)
    if key=='backup':
        try: await send_backup(c.bot)
        except Exception: return await panel(c,m,'تعذر إرسال النسخة. حاول مرة أخرى.',kb(back))
        d.pop('_panel',None);return await admin(u,c)
    if key=='payments':
        rows=DB.execute('SELECT * FROM payments WHERE status="pending" ORDER BY id DESC LIMIT 20').fetchall()
        return await panel(c,m,'💳 المدفوعات المعلقة — راجع صورة التحويل الأصلية قبل الموافقة.\n'+('\n'.join(f'#{r["id"]} | {r["uid"]} | {r["price"]} ج.م' for r in rows) or 'لا توجد طلبات'),kb(*[[(f'قبول #{r["id"]}',f'approve:{r["id"]}'),('رفض',f'reject:{r["id"]}')] for r in rows],back))
    if key=='report':
        import csv
        buf=io.StringIO(); w=csv.writer(buf);w.writerow(['day','kind','count','amount']);w.writerows(DB.execute('SELECT day,kind,count(*),sum(amount) FROM events GROUP BY day,kind ORDER BY day DESC'));await m.reply_document(io.BytesIO(buf.getvalue().encode('utf-8-sig')),filename='usage.csv');d.pop('_panel',None);return await admin(u,c)
    if key=='confirm_broadcast':
        msg=d.pop('broadcast_text',None)
        if not msg:return await admin(u,c)
        ok=0
        for r in DB.execute('SELECT id FROM users').fetchall():
            try: await c.bot.send_message(r[0],msg);ok+=1
            except Exception: pass
            await asyncio.sleep(.06)
        return await panel(c,m,f'تم الإرسال إلى {ok} عميل',kb(back))
    prompts={'price':'اكتب السعر بالجنيه','quota':'اكتب عدد التقارير المجانية','wallet':'اكتب رقم المحفظة','users':'اكتب Telegram ID للعميل','credit':'اكتب ID العميل ثم مبلغ الرصيد بالجنيه، مثال: 123456 50','broadcast':'اكتب نص الإعلان'}
    if key in prompts:
        d['admin_input']=key;return await panel(c,m,(f'القيمة الحالية: {setting(key)}\n\n' if key in ('quota','wallet','price') else '')+prompts[key],kb(back))
async def receive(u,c):
    d=c.user_data;m=u.effective_message;k=d.get('admin_input')
    if u.effective_user.id!=ADMIN or not k:return await previous_receive(u,c)
    v=(m.text or '').strip();back=[('↩ لوحة الإدارة','a:home')]
    try:
        if k=='price':
            d['pending_price']=valid_price(v);d.pop('admin_input',None)
            try: await m.delete()
            except Exception: pass
            return await panel(c,m,f'تأكيد السعر الجديد: {d["pending_price"]} ج.م؟',kb([('✅ تأكيد','a:price_confirm')],[('إلغاء','a:price')]))
        if k in ('quota','wallet'):
            if k=='wallet': assert re.fullmatch(r'01\d{9}',v)
            else: assert v.isdigit() and 0<=int(v)<=100000 and (k!='price' or int(v)>0)
            DB.execute('UPDATE settings SET v=? WHERE k=?',(v,k));DB.commit()
        elif k=='users':
            r=DB.execute('SELECT * FROM users WHERE id=?',(int(v),)).fetchone();return await panel(c,m,f'العميل: {r["id"]}\nالتقارير: {r["used"]}\nالرصيد: {money(r["wallet_balance"])} ج.م' if r else 'العميل غير موجود',kb(back))
        elif k=='credit':
            uid,amount=v.split();uid=int(uid);assert DB.execute('SELECT 1 FROM users WHERE id=?',(uid,)).fetchone();wallet_move(uid,cents(valid_price(amount)),'admin_credit');DB.commit()
        elif k=='broadcast':
            assert 0<len(v)<=3500;d['broadcast_text']=v;d.pop('admin_input',None);return await panel(c,m,'تأكيد إرسال الإعلان؟\n\n'+v,kb([('تأكيد الإرسال','a:confirm_broadcast')],back))
    except (ValueError,AssertionError):return await panel(c,m,'قيمة غير صحيحة، حاول مرة أخرى.',kb(back))
    d.pop('admin_input',None)
    try: await m.delete()
    except Exception: pass
    return await admin(u,c)

# V9: current values and draft weekly selection.
DAY_AR = dict(zip(calendar.day_name, ['الاثنين','الثلاثاء','الأربعاء','الخميس','الجمعة','السبت','الأحد']))
CHOICES = {
 'basis': [('30','30 يوم ثابت','Fixed 30 days'),('actual','أيام الشهر الفعلية','Actual calendar days'),('working','أيام العمل فقط','Working days only')],
 'rest_ot': [('all','كامل ساعات العمل','All worked hours'),('excess','الزائد عن الوردية','Beyond shift'),('none','بدون إضافي','No overtime'),('separate','عرض منفصل','Separate reporting')],
 'grace': [('full','كامل المدة','Full duration'),('excess','الزائد عن السماح','Excess only')]
}
MIN_LABELS={'late':('سماح التأخير','Late allowance'),'early':('سماح الانصراف المبكر','Early allowance'),'ot':('الحد الأدنى للإضافي','Minimum overtime'),'break_min':('مدة الاستراحة','Break duration')}
def selected_label(label, active): return ('✓ ' if active else '')+label
def off_text(uid, values):
    return ', '.join(tr(uid,DAY_AR[k],k) for k in calendar.day_name if k in values) or tr(uid,'بدون راحة أسبوعية','No weekly days off')
def current_value(uid,s,k):
    if k in CHOICES:
        return next((tr(uid,ar,en) for v,ar,en in CHOICES[k] if v==s.get(k)),str(s.get(k,'')))
    if k in MIN_LABELS: return str(s[k])+tr(uid,' دقيقة',' min')
    if k=='shift': return s['start']+' – '+s['end']
    if k=='period': return ' – '.join(date.fromisoformat(s[x]).strftime('%d/%m/%Y') if s.get(x) else tr(uid,'تلقائي','Auto') for x in ('from_date','to_date'))
    return ''
def edit_text(uid,title,value,prompt):
    return title+'\n━━━━━━━━━━━━━━\n'+tr(uid,'الإعداد الحالي: ','Current setting: ')+value+'\n\n'+prompt
async def options(c,m,uid,d):
    d['stage']='config'; d.pop('week_draft',None)
    s=d['settings']; text=tr(uid,'⚙️ تعديل إعدادات التقرير','⚙️ Edit report settings')+'\n'+tr(uid,'اختر الإعداد المطلوب تعديله.','Choose a setting to edit.')+'\n━━━━━━━━━━━━━━\n'+tr(uid,'الإعدادات الحالية','Current settings')+'\n'
    fields=[('shift','الوردية','Shift'),('weekend','الراحة الأسبوعية','Weekly off'),('break_min','الاستراحة','Break'),('late','التأخير','Late allowance'),('early','الانصراف المبكر','Early allowance'),('ot','الحد الأدنى للإضافي','Minimum overtime'),('basis','أساس الشهر','Month basis'),('rest_ot','إضافي الراحة','Rest overtime'),('period','الفترة','Period')]
    text+='\n'.join(tr(uid,ar,en)+': '+(off_text(uid,s['weekend'].split(',')) if k=='weekend' else current_value(uid,s,k)) for k,ar,en in fields)
    await panel(c,m,text,kb([(tr(uid,'الوردية','Shift'),'edit:shift'),(tr(uid,'الراحة الأسبوعية','Weekly off'),'edit:weekend')],[(tr(uid,'التأخير','Late'),'pick:late'),(tr(uid,'المبكر','Early'),'pick:early'),(tr(uid,'الإضافي','Overtime'),'pick:ot')],[(tr(uid,'أساس الشهر','Month basis'),'basis'),(tr(uid,'مدة الاستراحة','Break'),'pick:break_min')],[(tr(uid,'الفترة','Period'),'edit:period'),(tr(uid,'إضافي الراحة','Rest OT'),'rest')],[(tr(uid,'إعدادات متقدمة','Advanced settings'),'advanced')],backrow(uid)))
v8_callback=callback
async def callback(u,c):
    q=u.callback_query; x=q.data; uid=q.from_user.id; d=c.user_data; m=q.message
    if d.get('busy'): return await q.answer(tr(uid,'جاري التحليل','Processing'))
    s=d.get('settings'); back=[(tr(uid,'↩ رجوع','↩ Back'),'options')]
    if s and 'file' in d:
        if x=='edit:weekend' or x.startswith('week:') or x in ('week_save','week_cancel'):
            await q.answer()
            if x=='week_cancel': return await options(c,m,uid,d)
            if x=='week_save':
                if 'week_draft' in d:
                    draft=d.pop('week_draft'); s['weekend']=','.join(k for k in calendar.day_name if k in draft)
                return await options(c,m,uid,d)
            if x=='edit:weekend' or 'week_draft' not in d: d['week_draft']=list(filter(None,s['weekend'].split(',')))
            days=set(d['week_draft'])
            if x.startswith('week:') and x[5:] in DAY_AR: days.symmetric_difference_update({x[5:]})
            d['week_draft']=list(days); d['stage']='config'
            text=edit_text(uid,tr(uid,'📅 الراحة الأسبوعية','📅 Weekly off'),off_text(uid,s['weekend'].split(',')),tr(uid,'الأيام المختارة: ','Selected days: ')+off_text(uid,days)+'\n'+tr(uid,'عدد أيام الراحة: ','Days off: ')+str(len(days))+'\n\n'+tr(uid,'حدد الأيام ثم اضغط حفظ.','Select days and save.'))
            names=list(calendar.day_name); return await panel(c,m,text,kb(*[[(selected_label(tr(uid,DAY_AR[k],k),k in days),'week:'+k) for k in names[i:i+2]] for i in range(0,7,2)],[(tr(uid,'✅ حفظ التعديل','✅ Save'),'week_save')],[(tr(uid,'↩ رجوع بدون حفظ','↩ Cancel'),'week_cancel')]))
        if x in ('basis','rest','advanced'):
            await q.answer(); k={'basis':'basis','rest':'rest_ot','advanced':'grace'}[x]; title={'basis':('أساس الشهر','Month basis'),'rest_ot':('إضافي أيام الراحة','Rest-day overtime'),'grace':('طريقة حساب السماح','Threshold calculation')}[k]
            return await panel(c,m,edit_text(uid,tr(uid,*title),current_value(uid,s,k),tr(uid,'اختر القيمة الجديدة.','Choose a new value.')),kb(*[[(selected_label(tr(uid,ar,en),s.get(k)==v),('grace:'+v if k=='grace' else 'set:'+k+':'+v))] for v,ar,en in CHOICES[k]],back))
        if x.startswith('pick:') and x[5:] in MIN_LABELS:
            await q.answer(); k=x[5:]; vals=[0,5,10,15,20,30,45,60,90]; return await panel(c,m,edit_text(uid,tr(uid,*MIN_LABELS[k]),current_value(uid,s,k),tr(uid,'اختر المدة الجديدة.','Choose minutes.')),kb(*[[(selected_label(str(v),str(v)==s[k]),f'set:{k}:{v}') for v in vals[i:i+3]] for i in range(0,len(vals),3)],[(tr(uid,'✏️ قيمة مخصصة','Custom value'),'custom:'+k)],back))
        if x=='edit:shift':
            await q.answer(); return await panel(c,m,edit_text(uid,tr(uid,'🕒 الوردية','🕒 Shift'),current_value(uid,s,'shift'),tr(uid,'اختر الوردية.','Choose shift.')),kb(*[[(selected_label(a+' – '+b,(a,b)==(s['start'],s['end'])),'shift:'+a+','+b)] for a,b in [('08:00','17:00'),('09:00','17:00'),('08:00','16:00'),('14:00','22:00'),('22:00','06:00')]],[(tr(uid,'مخصص','Custom'),'custom:shift')],back))
        if x=='edit:period':
            await q.answer(); a,b=d['detected']; current=(s['from_date'],s['to_date']); actual=(a.isoformat(),b.isoformat()); full=(a.replace(day=1).isoformat(),b.replace(day=calendar.monthrange(b.year,b.month)[1]).isoformat()); return await panel(c,m,edit_text(uid,tr(uid,'📅 فترة التقرير','📅 Report period'),current_value(uid,s,'period'),tr(uid,'اختر الفترة.','Choose period.')),kb([(selected_label(tr(uid,'فترة الملف','File period'),current==actual),'period:auto'),(selected_label(tr(uid,'الشهر الكامل','Full month'),current==full),'period:month')],[(tr(uid,'فترة مخصصة','Custom dates'),'custom:period')],back))
        if x.startswith('custom:') and x[7:] in (*MIN_LABELS,'shift','period'):
            await q.answer(); k=x[7:]; d['stage']=x; prompt={'shift':'08:00 17:00','period':'2026-11-01 2026-11-30'}.get(k,tr(uid,'اكتب عدد الدقائق.','Enter minutes.')); return await panel(c,m,edit_text(uid,tr(uid,'✏️ قيمة مخصصة','✏️ Custom value'),current_value(uid,s,k),prompt),kb(back))
    return await v8_callback(u,c)


# V10 background synchronization. Network and snapshot I/O run off the event loop.
import threading
cloud_mutex=threading.Lock()
cloud_last_digest=None
cloud_dirty=threading.Event()
_cloud_changed=False
def cloud_trace(sql):
    global _cloud_changed
    q=sql.strip().upper()
    if q.startswith(('UPDATE USERS','UPDATE SETTINGS','UPDATE PAYMENTS','INSERT INTO PAYMENTS','INSERT INTO EVENTS','INSERT INTO TRANSACTIONS','INSERT OR REPLACE INTO PREFERENCES')): _cloud_changed=True
    if q=='COMMIT' and _cloud_changed:
        _cloud_changed=False; cloud_dirty.set()
DB.set_trace_callback(cloud_trace)
if CLOUD_ENABLED and cloud_ready and cloud_version:
    DB.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',('cloud_base_version',cloud_version)); DB.commit()

def cloud_snapshot(force=False):
    global cloud_version,cloud_hash,cloud_status,cloud_last_digest
    if not CLOUD_ENABLED or not cloud_ready: return False
    with cloud_mutex, tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'snapshot.db'
        with sqlite3.connect(DB_PATH,timeout=15) as source, sqlite3.connect(path) as dest:
            source.backup(dest)
        validate_db(path)
        with sqlite3.connect(path) as conn:
            conn.execute("DELETE FROM settings WHERE k='cloud_base_version'"); conn.commit()
            digest=hashlib.sha256('\n'.join(conn.iterdump()).encode()).hexdigest()
            tables={}
            for name in ('users','settings','payments','preferences','events','transactions'):
                cur=conn.execute('SELECT * FROM '+name)
                headers=[c[0] for c in cur.description]
                rows=[list(r) for r in cur.fetchall()]
                if name=='users':
                    for r in rows: r[0]=str(r[0])
                if name in ('payments','preferences','transactions'):
                    for r in rows: r[headers.index('uid')]=str(r[headers.index('uid')])
                for i,h in enumerate(headers):
                    if h in ('wallet_balance','total_deposits','total_spent','amount_cents','balance_cents'):
                        headers[i]=h.replace('_cents','')+'_egp'
                        for r in rows: r[i]=r[i]/100
                tables[name]={'headers':headers,'rows':rows}
        if digest==cloud_last_digest and not force: return True
        data=base64.b64encode(path.read_bytes()).decode('ascii'); checksum=hashlib.sha256(data.encode()).hexdigest()
        result=cloud_api('backup',data=data,hash=checksum,expected_version=cloud_version,tables=tables)
        cloud_version=result['version']; cloud_hash=checksum
        with sqlite3.connect(DB_PATH,timeout=15) as conn:
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',('cloud_base_version',cloud_version)); conn.commit()
        if not result.get('views_ok',False):
            cloud_status='تم النسخ - تعذر تحديث الجداول'; return False
        cloud_last_digest=digest; cloud_status='آخر مزامنة: '+cairo_now().strftime('%d/%m/%Y %H:%M')
        return True

async def cloud_sync(force=False):
    global cloud_status
    try: return await asyncio.to_thread(cloud_snapshot,force)
    except Exception:
        cloud_status='فشل النسخ - ستتم إعادة المحاولة'; logging.exception('Cloud backup failed'); return False

async def cloud_loop(app):
    next_run=0
    retry_after=0
    failures=0
    while True:
        now=time.monotonic()
        if now>=retry_after and (cloud_dirty.is_set() or now>=next_run):
            cloud_dirty.clear()
            ok=await cloud_sync()
            failures=0 if ok else failures+1
            retry_after=0 if ok else time.monotonic()+min(900,60*2**min(failures-1,4))
            next_run=time.monotonic()+CLOUD_INTERVAL if ok else retry_after
        await asyncio.sleep(5)

old_backup_start=backup_start
old_backup_stop=backup_stop
async def backup_start(app):
    await old_backup_start(app)
    if CLOUD_ENABLED: app.bot_data['cloud_task']=asyncio.create_task(cloud_loop(app))
async def backup_stop(app):
    task=app.bot_data.get('cloud_task')
    if task:
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
    await old_backup_stop(app)

old_admin=admin
async def admin(u,c):
    await old_admin(u,c)

old_callback_cloud=callback
async def callback(u,c):
    if u.callback_query.data=='a:cloud':
        await u.callback_query.answer()
        if u.effective_user.id!=ADMIN:return
        return await panel(c,u.effective_message,'☁️ النسخ السحابي\n'+cloud_status+'\nالمزامنة: كل '+str(CLOUD_INTERVAL//60)+' دقيقة',kb([('🔄 مزامنة الآن','a:cloud_now')],[('↩ رجوع','a:home')]))
    if u.callback_query.data=='a:cloud_now':
        await u.callback_query.answer()
        if u.effective_user.id!=ADMIN:return
        cloud_dirty.set()
        return await panel(c,u.effective_message,'تم طلب المزامنة في الخلفية.\n'+cloud_status,kb([('تحديث الحالة','a:cloud')],[('↩ رجوع','a:home')]))
    return await old_callback_cloud(u,c)


# V12 wallet amounts are stored as integer piastres, never floats.
def cents(value):
    return int(Decimal(str(value))*100)
def money(value):
    return f'{Decimal(value)/100:.2f}'
def wallet_move(uid, amount, kind, payment_id=None):
    r=DB.execute('SELECT wallet_balance FROM users WHERE id=?',(uid,)).fetchone()
    if not r or r[0]+amount<0: raise ValueError('Insufficient wallet balance')
    DB.execute('UPDATE users SET wallet_balance=wallet_balance+?,total_deposits=total_deposits+?,total_spent=total_spent+? WHERE id=?',(amount,amount if kind=='deposit' else 0,-amount if kind=='report' else 0,uid))
    DB.execute('INSERT INTO transactions(uid,kind,amount_cents,balance_cents,payment_id,created_at) VALUES (?,?,?,?,?,?)',(uid,kind,amount,r[0]+amount,payment_id,cairo_now().isoformat()))

def migrate_wallet():
    with DB:
        cols={r[1] for r in DB.execute('PRAGMA table_info(users)')}
        for name,typ in [('wallet_balance','INTEGER NOT NULL DEFAULT 0'),('total_deposits','INTEGER NOT NULL DEFAULT 0'),('total_spent','INTEGER NOT NULL DEFAULT 0'),('first_name','TEXT'),('username','TEXT'),('created_at','TEXT'),('last_active','TEXT')]:
            if name not in cols: DB.execute('ALTER TABLE users ADD COLUMN '+name+' '+typ)
        DB.execute('CREATE TABLE IF NOT EXISTS transactions(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER NOT NULL,kind TEXT NOT NULL,amount_cents INTEGER NOT NULL,balance_cents INTEGER NOT NULL,payment_id INTEGER UNIQUE,created_at TEXT NOT NULL)')
        if not DB.execute("SELECT 1 FROM settings WHERE k='wallet_migrated_v12'").fetchone():
            for r in DB.execute('SELECT id,credits FROM users').fetchall():
                if r['credits']>0: wallet_move(r['id'],r['credits']*cents(setting('price')),'legacy_credit')
            DB.execute('UPDATE users SET credits=0')
            DB.execute("INSERT INTO settings VALUES ('wallet_migrated_v12','1')")
migrate_wallet()

def track(u):
    a=u.effective_user
    if not a:return
    user(a.id)
    now=cairo_now().isoformat()
    DB.execute('UPDATE users SET first_name=?,username=?,created_at=coalesce(created_at,?),last_active=? WHERE id=?',(a.first_name,a.username,now,now,a.id));DB.commit()

def welcome(uid):
    return t(uid,'📊 أهلاً بيك في Attendance Pro\n\nحوّل ملف البصمة لتقرير Excel احترافي بكل سهولة.\n\n✅ الحضور والغياب.\n✅ التأخير والانصراف المبكر.\n✅ ساعات العمل والإضافي.\n✅ البصمات الناقصة.\n\n⚡ وفّر وقتك وسيب الحسابات علينا!\n\n🚀 اضغط على «إنشاء تقرير جديد» وارفع ملف البصمة وابدأ دلوقتي.','📊 Welcome to Attendance Pro\n\nTurn your fingerprint attendance file into a professional Excel report with ease.\n\n✅ Attendance and absences.\n✅ Late arrivals and early departures.\n✅ Working hours and overtime.\n✅ Missing punches.\n\n⚡ Save time and leave the calculations to us!\n\n🚀 Tap “New report”, upload your fingerprint file and get started now.')

def account_text(uid):
    r=user(uid);p=cents(setting('price'));n=r['wallet_balance']//p;free=max(0,int(setting('quota'))-r['used'])
    if setting('mode')=='free':
        return t(uid,'👤 حسابي\n━━━━━━━━━━━━━━\n🟢 الاستخدام مجاني بالكامل\nإجمالي التقارير الناجحة: ','👤 My account\n━━━━━━━━━━━━━━\n🟢 Completely free\nCompleted reports: ')+str(r['used'])
    vals=[( 'الرصيد المتاح','Available balance',money(r['wallet_balance'])),('إجمالي الشحن منذ الترقية','Deposits since upgrade',money(r['total_deposits'])),('إجمالي الخصم منذ الترقية','Spent since upgrade',money(r['total_spent'])),('سعر التقرير الحالي','Current report price',money(p)),('التقارير المدفوعة المتاحة','Available paid reports',n),('التقارير المجانية المتبقية','Free quota remaining',free),('إجمالي التقارير الناجحة','Completed reports',r['used'])]
    return t(uid,'👤 حسابي','👤 My account')+'\n━━━━━━━━━━━━━━\n'+ '\n'.join(t(uid,a,b)+': '+str(v)+(t(uid,' ج.م',' EGP') if i<4 else '') for i,(a,b,v) in enumerate(vals))+'\n'+t(uid,'النظام: '+('مجاني' if setting('mode')=='free' else 'مدفوع'),'Mode: '+setting('mode'))

wallet_callback=callback
wallet_receive=receive
wallet_start=start
async def start(u,c):
    track(u);return await wallet_start(u,c)
async def callback(u,c):
    track(u);q=u.callback_query;uid=q.from_user.id;d=c.user_data;m=q.message;x=q.data
    if d.get('busy'):return await wallet_callback(u,c)
    if setting('mode')=='free' and (x in ('pricing','buy','wallet_history') or x.startswith('topup:')):
        await q.answer();d['stage']='config' if 'file' in d else '';d.pop('price',None);d.pop('topup_amount',None)
        return await panel(c,m,welcome(uid),reply_markup=home(uid))
    if x=='account':
        d['stage']='config' if 'file' in d else '';await q.answer()
        rows=[]
        if setting('mode')=='paid':
            rows.extend([[(t(uid,'💳 شحن الرصيد','💳 Top up'),'buy')],[(t(uid,'📜 سجل المعاملات','📜 Transactions'),'wallet_history')]])
        rows.append([(t(uid,'رجوع','Back'),'home')])
        return await panel(c,m,account_text(uid),kb(*rows))
    if x=='wallet_history':
        await q.answer();rows=DB.execute('SELECT * FROM transactions WHERE uid=? ORDER BY id DESC LIMIT 15',(uid,)).fetchall()
        labels={'deposit':('شحن','Deposit'),'report':('تقرير','Report'),'admin_credit':('رصيد إداري','Admin credit'),'legacy_credit':('رصيد سابق','Legacy credit')}
        return await panel(c,m,t(uid,'آخر المعاملات','Recent transactions')+'\n'+('\n'.join(f'{r["created_at"][:10]} | {t(uid,*labels[r["kind"]])} | {money(r["amount_cents"])}' for r in rows) or '—'),kb([(t(uid,'رجوع','Back'),'account')]))
    if x=='buy':
        await q.answer();d['stage']='topup_amount';return await panel(c,m,t(uid,'اختر مبلغ الشحن أو اكتب مبلغاً بالجنيه','Choose or enter top-up amount in EGP'),kb(*[[(str(v),'topup:'+str(v)) for v in group] for group in [(25,50,100),(150,200,500)]],[(t(uid,'رجوع','Back'),'account')]))
    if x.startswith('topup:'):
        await q.answer();return await topup(c,m,uid,d,x.split(':')[1])
    return await wallet_callback(u,c)
async def topup(c,m,uid,d,value):
    if not setting('wallet') or not ADMIN:return await panel(c,m,t(uid,'الدفع غير متاح','Payment unavailable'),kb([(t(uid,'رجوع','Back'),'account')]))
    try: d['price']=valid_price(value)
    except ValueError:return await panel(c,m,t(uid,'اكتب مبلغاً صحيحاً','Enter a valid amount'),kb([(t(uid,'رجوع','Back'),'account')]))
    d['stage']='payment';return await panel(c,m,t(uid,f'حوّل {d["price"]} جنيه إلى {setting("wallet")} وأرسل صورة التحويل.',f'Transfer {d["price"]} EGP to {setting("wallet")} and send a screenshot.'),kb([(t(uid,'إلغاء','Cancel'),'account')]))
async def receive(u,c):
    track(u);d=c.user_data
    if setting('mode')=='free' and d.get('stage') in ('topup_amount','payment') and not d.get('busy'):
        uid=u.effective_user.id;d['stage']='config' if 'file' in d else '';d.pop('price',None);d.pop('topup_amount',None)
        return await panel(c,u.effective_message,t(uid,'الخدمة مجانية حالياً، لا تحتاج إلى شحن الرصيد.','The service is currently free. No top-up needed.'),kb([(t(uid,'رجوع','Back'),'back')]))
    if d.get('stage')=='topup_amount' and u.effective_message.text and not d.get('busy'):
        return await topup(c,u.effective_message,u.effective_user.id,d,u.effective_message.text)
    return await wallet_receive(u,c)

# V18: help navigation only.
help_previous_callback = callback
async def callback(u,c):
    q=u.callback_query; x=q.data; uid=q.from_user.id; m=q.message
    if x!='help' and not x.startswith('guide:') or c.user_data.get('busy'):
        return await help_previous_callback(u,c)
    track(u); await q.answer()
    back=[(t(uid,'🔙 الرجوع للدليل','🔙 Back to guide'),'help')]
    if x=='help':
        msg=t(uid,'📚 دليل استخدام Attendance Pro\n━━━━━━━━━━━━━━\n1️⃣ ملف البصمة\nارفع Excel أو CSV فيه كود الموظف ID وتاريخ ووقت البصمة Timestamp.\n\n2️⃣ إعدادات العمل\nراجع الفترة ومواعيد العمل والراحة الأسبوعية والتأخير والانصراف والإضافي.\n\n3️⃣ بيانات إضافية (اختيارية)\n👥 أسماء الموظفين: لإظهار الأسماء والأقسام.\n🏖️ الإجازات والأذونات: لتسجيل الإجازات والأذونات المعتمدة.\n📅 العطلات الرسمية: لتحديد أيام العطلات.\n🕐 الشيفتات المختلفة: لتحديد مواعيد عمل خاصة أو ليلية.\n\n4️⃣ إنشاء التقرير\nراجع الإعدادات واضغط إنشاء التقرير لاستلام Excel.\n\n💡 ملف البصمة وحده كافي؛ البيانات الإضافية بتساعدك تحصل على نتائج أدق.','📚 Attendance Pro user guide\n━━━━━━━━━━━━━━\n1️⃣ Fingerprint file\nUpload Excel or CSV with employee ID and Timestamp.\n\n2️⃣ Work settings\nReview the period, work hours, weekly rest, lateness, early departure and overtime.\n\n3️⃣ Optional data\n👥 Employee names: show names and departments.\n🏖️ Leaves and permissions: record approved absences and permissions.\n📅 Public holidays: specify holiday dates.\n🕐 Shifts: specify different or overnight schedules.\n\n4️⃣ Generate report\nReview settings and generate your Excel report.\n\n💡 Only the fingerprint file is required; optional data improves accuracy.')
        return await panel(c,m,msg,kb([(t(uid,'📊 محتويات التقرير','📊 Report contents'),'guide:report')],[(t(uid,'📥 النماذج الجاهزة','📥 Templates'),'guide:templates')],[(t(uid,'❓ الأسئلة الشائعة','❓ FAQ'),'guide:faq')],[(t(uid,'🚀 إنشاء تقرير جديد','🚀 New report'),'new')],[(t(uid,'🏠 القائمة الرئيسية','🏠 Home'),'home')]))
    if x=='guide:report':
        msg=t(uid,'📊 محتويات تقرير Excel\n━━━━━━━━━━━━━━\n• Dashboard: نظرة عامة.\n• Attendance Summary: ملخص لكل موظف.\n• Daily Attendance: تفاصيل كل يوم.\n• Monthly Attendance: جدول الحضور الشهري.\n• Attendance Issues: حالات تحتاج مراجعة.\n• Payroll Summary: بيانات الحضور اللازمة للمرتبات، بدون حساب الرواتب.','📊 Excel report contents\n━━━━━━━━━━━━━━\n• Dashboard: overview.\n• Attendance Summary: employee totals.\n• Daily Attendance: daily details.\n• Monthly Attendance: monthly attendance grid.\n• Attendance Issues: records needing review.\n• Payroll Summary: attendance inputs for payroll, not salary calculations.')
        return await panel(c,m,msg,kb(back))
    if x=='guide:faq':
        msg=t(uid,'❓ الأسئلة الشائعة\n━━━━━━━━━━━━━━\nهل لازم أعدل ملف البصمة؟\nلا، لو فيه ID و Timestamp بصيغة مدعومة.\n\nهل لازم أضيف الأسماء؟\nلا، الأكواد كافية.\n\nهل الشيفتات الليلية مدعومة؟\nأيوه.\n\nهل البصمة الناقصة غياب؟\nلا، حالة تحتاج مراجعة.\n\nهل البوت بيحسب المرتبات؟\nلا، بيجهز بيانات الحضور للمرتبات.\n\nموظف مبصمش طول الفترة؟\nضيفه في قائمة الموظفين عشان يظهر.','❓ Frequently asked questions\n━━━━━━━━━━━━━━\nMust I edit the fingerprint file?\nNo, if it contains supported ID and Timestamp columns.\n\nAre employee names required?\nNo, IDs are enough.\n\nAre overnight shifts supported?\nYes.\n\nIs a missing punch an absence?\nNo, it needs review.\n\nDoes the bot calculate salaries?\nNo, it prepares attendance inputs.\n\nEmployee with no punches in the period?\nInclude them in the employee roster.')
        return await panel(c,m,msg,kb(back))
    labels={'file':('ملف البصمة','Fingerprint file'),'roster':('أسماء الموظفين','Employee roster'),'leaves':('الإجازات والأذونات','Leaves and permissions'),'holidays':('العطلات الرسمية','Public holidays'),'shifts':('الشيفتات المختلفة','Shifts')}
    if x.startswith('guide:download:'):
        kind=x.split(':')[-1]
        if kind not in labels:return
        await m.reply_document(template(kind),filename=kind+'_template.xlsx')
        old=c.user_data.pop('_panel',None)
        if old:
            try: await c.bot.delete_message(m.chat_id,old)
            except Exception: pass
    return await panel(c,m,t(uid,'📥 النماذج الجاهزة\nاختار النموذج، املأ صفحة Data واستعين بصفحة Example.','📥 Ready-to-use templates\nChoose a template, fill the Data sheet and refer to Example.'),kb(*[[(t(uid,*label),'guide:download:'+kind)] for kind,label in labels.items()],back))

if __name__=='__main__':main()
