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
    if x=='account':
        d['stage']='config' if 'file' in d else '';await q.answer();return await panel(c,m,account_text(uid),kb([(t(uid,'💳 شحن الرصيد','💳 Top up'),'buy')],[(t(uid,'📜 سجل المعاملات','📜 Transactions'),'wallet_history')],[(t(uid,'رجوع','Back'),'home')]))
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
    if d.get('stage')=='topup_amount' and u.effective_message.text and not d.get('busy'):
        return await topup(c,u.effective_message,u.effective_user.id,d,u.effective_message.text)
    return await wallet_receive(u,c)

if __name__=='__main__':main()
