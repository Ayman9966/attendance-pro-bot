import os, sqlite3, asyncio, tempfile, sys, re, calendar
from pathlib import Path
from datetime import date
from telegram import Update, InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters
BASE=Path(__file__).resolve().parent
DB_PATH=Path(os.getenv('ATTENDANCE_DB_PATH', str(BASE/'attendance_bot.db')))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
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
def home(uid): return kb([(t(uid,'📊 إنشاء تقرير جديد','📊 New report'),'new')],[(t(uid,'💳 الأسعار','💳 Pricing'),'pricing'),(t(uid,'👤 حسابي','👤 My account'),'account')],[('🌐 العربية / English','language'),(t(uid,'ℹ️ المساعدة','ℹ️ Help'),'help')])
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
def defaults(): return dict(start='08:00',end='17:00',weekend='Sunday',basis='30',late='15',early='15',ot='30',rest_ot='all',from_date='',to_date='',holidays='',break_min='0')
async def start(u,c):
 uid=u.effective_user.id; user(uid)
 if c.user_data.get('busy'): return await u.effective_message.reply_text('Processing…')
 reset(c.user_data); await panel(c,u.effective_message,welcome(uid),reply_markup=home(uid))
async def config(c,msg,uid,d):
 s=d['settings']; ar=user(uid)['lang']=='ar'; labels=['الوردية','الراحة','أساس الشهر','التأخير / المبكر / الإضافي (دقائق)','الفترة','العطلات','الراحة بالدقائق'] if ar else ['Shift','Weekly off','Month basis','Late / early / OT (min)','Period','Holidays','Break minutes']; vals=[s['start']+' – '+s['end'],s['weekend'] or '—',s['basis'],s['late']+' / '+s['early']+' / '+s['ot'],(s['from_date']+' – '+s['to_date']) if s['from_date'] else ('تلقائي' if ar else 'Auto'),s['holidays'] or '—',s['break_min']]; text=t(uid,'⚙️ إعدادات التقرير\n━━━━━━━━━━━━━━\nراجع الإعدادات أو اضغط إنشاء التقرير.\n\n','⚙️ Report settings\n━━━━━━━━━━━━━━\nReview settings or generate your report.\n\n')+'\n'.join(f'{k}: {v}' for k,v in zip(labels,vals)); await panel(c,msg,text,reply_markup=kb([(t(uid,'تعديل الوردية','Shift'),'edit:shift'),(t(uid,'الراحة الأسبوعية','Weekly off'),'edit:weekend')],[(t(uid,'أساس الشهر','Month basis'),'basis'),(t(uid,'السماح بالدقائق','Thresholds'),'edit:threshold')],[(t(uid,'فترة التقرير','Period'),'edit:period'),(t(uid,'العطلات','Holidays'),'edit:holidays')],[(t(uid,'مدة الراحة','Break'),'edit:break'),(t(uid,'إضافي الراحة','Rest OT'),'rest')],[(t(uid,'قائمة الموظفين','Roster'),'aux:roster'),(t(uid,'الإجازات','Leaves'),'aux:leaves'),(t(uid,'الورديات','Shifts'),'aux:shifts')],[(t(uid,'إنشاء التقرير','Generate report'),'run')],[(t(uid,'إلغاء','Cancel'),'cancel')]))
async def admin(u,c):
 if u.effective_user.id!=ADMIN:return
 n=DB.execute('SELECT count(*),coalesce(sum(used),0) FROM users').fetchone(); await u.effective_message.reply_text(f'Users: {n[0]} | Reports: {n[1]}\nMode: {setting("mode")} | Price: {setting("price")} EGP | Free quota: {setting("quota")}\n/mode free or paid\n/price 50\n/quota 1\n/wallet 010xxxxxxxx')
async def adminset(u,c):
 if u.effective_user.id!=ADMIN:return
 k=u.message.text.split()[0].split('@')[0][1:]; v=' '.join(c.args)
 if (k=='mode' and v not in ('free','paid')) or (k in ('price','quota') and (not v.isdigit() or int(v)>100000)) or (k=='wallet' and not re.fullmatch(r'01\d{9}',v)):return await u.message.reply_text('Invalid value')
 DB.execute('UPDATE settings SET v=? WHERE k=?',(v,k)); DB.commit(); await u.message.reply_text('Saved')
async def callback(u,c):
 q=u.callback_query; await q.answer(); uid=q.from_user.id; d=c.user_data; x=q.data; m=q.message
 if x.startswith(('approve:','reject:')):
  if uid!=ADMIN:return
  pid=int(x.split(':')[1]); p=DB.execute('SELECT * FROM payments WHERE id=? AND status="pending"',(pid,)).fetchone()
  if not p:return await m.reply_text('Already handled')
  ok=x.startswith('approve'); DB.execute('UPDATE payments SET status=? WHERE id=?',('approved' if ok else 'rejected',pid));
  if ok: DB.execute('UPDATE users SET credits=credits+1 WHERE id=?',(p['uid'],))
  DB.commit(); await m.reply_text('Approved' if ok else 'Rejected'); await c.bot.send_message(p['uid'],t(p['uid'],'تم تأكيد الدفع. اضغط إنشاء التقرير أو ابدأ تقرير جديد.' if ok else 'تم رفض الدفع.','Payment approved. Generate your report or start a new one.' if ok else 'Payment rejected.')); return
 if d.get('busy'):return await panel(c,m,t(uid,'جاري التحليل','Processing'))
 if x=='home':reset(d);return await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x=='back':
  d['stage']='config' if 'file' in d else '';return await config(c,m,uid,d) if 'file' in d else await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x in ('pricing','account','help'):
  r=user(uid); price=setting('price'); texts={'pricing':t(uid,f'💳 الأسعار\nسعر التقرير: {price} جنيه\nالوضع الحالي: '+('مجاني' if setting('mode')=='free' else 'مدفوع'),f'💳 Pricing\nReport: {price} EGP\nMode: '+setting('mode')),'account':welcome(uid)+t(uid,f'\nالتقارير المنجزة: {r["used"]}',f'\nCompleted reports: {r["used"]}'),'help':t(uid,'ℹ️ ارفع ملف Excel أو CSV يحتوي على ID و Timestamp. راجع الإعدادات ثم اضغط إنشاء التقرير.','ℹ️ Upload Excel or CSV with ID and Timestamp. Review settings and generate.')}
  return await panel(c,m,texts[x],reply_markup=kb([(t(uid,'شراء تقرير','Buy report'),'buy')],[(t(uid,'رجوع','Back'),'home')]) if x=='pricing' else kb([(t(uid,'رجوع','Back'),'home')]))
 if x=='language':return await panel(c,m,'Language / اللغة',reply_markup=kb([('العربية','lang:ar'),('English','lang:en')]))
 if x.startswith('lang:'):
  DB.execute('UPDATE users SET lang=? WHERE id=?',(x[5:],uid));DB.commit();return await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x=='new':
  reset(d);d['stage']='file';d['settings']=defaults();return await panel(c,m,t(uid,'ارفع ملف Excel أو CSV بأعمدة ID و Timestamp.','Upload Excel or CSV with ID and Timestamp columns.'),reply_markup=kb([(t(uid,'رجوع','Back'),'home')]))
 if x=='cancel':reset(d);return await panel(c,m,welcome(uid),reply_markup=home(uid))
 if x=='buy':
  if not setting('wallet') or not ADMIN:return await panel(c,m,t(uid,'الدفع غير متاح حالياً.','Payment unavailable.'))
  d['stage']='payment';d['price']=setting('price');return await panel(c,m,t(uid,f'حوّل {d["price"]} جنيه إلى {setting("wallet")} وأرسل صورة التحويل.',f'Transfer {d["price"]} EGP to {setting("wallet")} and send a screenshot.'))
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
  if paid and r['credits']<1:return await panel(c,m,t(uid,'تحتاج شراء تقرير','Purchase a report'),reply_markup=kb([('Vodafone Cash','buy')]))
  d['busy']=True
  try:
   await panel(c,m,t(uid,'جاري إعداد التقرير…','Generating report…'))
   async with LOCK:
    with tempfile.TemporaryDirectory() as tmp:
     async def download(item,name):
      fid,ext=item; path=Path(tmp)/(name+ext); f=await c.bot.get_file(fid); await f.download_to_drive(path); return str(path)
     inp=await download(d['file'],'punches'); out=Path(tmp)/'Attendance_Report.xlsx'; args=[sys.executable,str(BASE/'attendance_analyzer_v4.py'),inp,'--output',str(out),'--lang',r['lang']]
     for k,v in d['settings'].items():
      if v or k=='weekend':args.extend(['--'+k.replace('_','-'),v])
     for k in ('roster','leaves','shifts'):
      if k in d:args.extend(['--'+k,await download(d[k],k)])
     proc=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
     try: _,err=await asyncio.wait_for(proc.communicate(),120)
     except asyncio.TimeoutError:proc.kill();await proc.communicate();raise ValueError('Timeout')
     if proc.returncode:raise ValueError('Invalid input or settings')
     with out.open('rb') as f:await m.reply_document(f,filename=out.name,caption=t(uid,'تقرير الحضور جاهز','Your attendance report is ready'))
     DB.execute('UPDATE users SET used=used+1, credits=credits-? WHERE id=?',(int(paid),uid));DB.commit()
   reset(d);d.pop('_panel',None);await panel(c,m,t(uid,'✅ التقرير جاهز.','✅ Report ready.'),reply_markup=home(uid))
  except Exception as e: await panel(c,m,t(uid,'تعذر إنشاء التقرير. راجع الأعمدة والإعدادات. لم يتم خصم رصيد.','Report failed. Check columns and settings. No credit charged.'));await config(c,m,uid,d)
  finally:d.pop('busy',None)
async def receive(u,c):
 m=u.message;uid=m.from_user.id;d=c.user_data;stage=d.get('stage','');user(uid)
 if d.get('busy'):return
 if stage=='payment' and (m.photo or m.document):
  cur=DB.execute('INSERT INTO payments(uid,price) VALUES (?,?)',(uid,d['price']));DB.commit();pid=cur.lastrowid; await c.bot.copy_message(ADMIN,m.chat_id,m.message_id);await c.bot.send_message(ADMIN,f'Payment #{pid} | User {uid} | {d["price"]} EGP',reply_markup=kb([('Approve',f'approve:{pid}'),('Reject',f'reject:{pid}')]));d['stage']='config' if 'file' in d else '';return await m.reply_text(t(uid,'تم إرسال الدفع للمراجعة','Payment sent for review'))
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
 app=Application.builder().token(token).build();app.add_handler(CommandHandler('start',start));app.add_handler(CommandHandler('admin',admin));app.add_handler(CommandHandler(['mode','price','quota','wallet'],adminset));app.add_handler(CallbackQueryHandler(callback));app.add_handler(MessageHandler(~filters.COMMAND,receive));app.run_polling()
if __name__=='__main__':main()
