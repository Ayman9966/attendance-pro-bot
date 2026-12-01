import argparse, calendar, bisect
from pathlib import Path
from datetime import datetime, timedelta
import pandas as pd
import xlsxwriter

STATUS=['Present','Absent','Missing','Weekend','Holiday','Weekend Work','Holiday Work','Leave','Leave Work']
CODES=dict(zip(STATUS,['P','A','M','W','H','WW','HW','L','LW']))
AR=dict(zip(STATUS,['حضور','غياب','بصمة ناقصة','راحة أسبوعية','عطلة رسمية','عمل يوم الراحة','عمل يوم العطلة','إجازة','عمل أثناء الإجازة']))
AR.update({'ID':'الكود','Name':'الاسم','Date':'التاريخ','In':'الدخول','Out':'الخروج','Punches':'البصمات','Status':'الحالة','Scheduled':'يوم عمل','Late min':'تأخير (د)','Early min':'انصراف مبكر (د)','OT min':'إضافي (د)','Recorded hours':'ساعات مسجلة','Rest hours':'ساعات أيام الراحة','Shift':'الوردية','Permission min':'إذن (د)','Month basis days':'أساس الشهر','Working days':'أيام العمل','Calendar days':'أيام الفترة','Attendance rate':'نسبة الحضور','Employees':'الموظفون','Total':'الإجمالي','Issue':'المشكلة','Source value':'القيمة الأصلية','Setting':'الإعداد','Value':'القيمة','Timestamp':'وقت البصمة','Department':'القسم','Review':'مراجعة','Confirmed attendance':'الحضور المؤكد','Missing on workdays':'بصمة ناقصة في يوم عمل','Daily trend':'الحضور اليومي','Attendance outcomes':'توزيع الحضور','Top lateness':'أعلى التأخيرات'})
SHEETS=['Dashboard','Attendance Summary','Daily Attendance','Attendance Matrix','Daily Summary','Absence Report','Late Arrivals','Early Departures','Overtime Report','Exceptions','Payroll Summary','Raw Data','Settings','Leaves & Permissions']
AR.update(dict(zip(SHEETS,['لوحة المؤشرات','ملخص الحضور','الحضور اليومي','مصفوفة الحضور','ملخص يومي','الغياب','التأخيرات','الانصراف المبكر','الإضافي','المراجعة','ملخص الحسابات','البيانات الأصلية','الإعدادات','الإجازات والأذونات'])))
def read(path):
    if Path(path).suffix.lower() in ('.xlsx','.xls'): return pd.read_excel(path,dtype=str).fillna('')
    for enc in ['utf-8-sig','cp1256','cp1252']:
        try: return pd.read_csv(path,sep=None,engine='python',dtype=str,encoding=enc,keep_default_na=False).fillna('')
        except UnicodeDecodeError: pass
    raise ValueError('Unsupported encoding')
def clock(v): return datetime.strptime(v,'%H:%M').time()
def day(v): return pd.Timestamp(v).normalize().to_pydatetime()
def basis_days(first,last,basis,working):
    if basis=='working': return working
    if basis=='actual': return (last-first).days+1
    # Fixed basis only for complete calendar months, partial periods remain actual.
    n=0; d=first
    while d<=last:
        end=d.replace(day=calendar.monthrange(d.year,d.month)[1]); stop=min(end,last)
        n+=30 if d.day==1 and stop==end else (stop-d).days+1
        d=stop+timedelta(days=1)
    return n
def main():
    p=argparse.ArgumentParser(description='Attendance Analyzer V4')
    p.add_argument('file'); p.add_argument('--output',default='Attendance_Report_V4.xlsx')
    for k,v in [('start','08:00'),('end','17:00'),('weekend','Sunday'),('holidays','')]: p.add_argument('--'+k,default=v)
    for k in ['from-date','to-date','roster','shifts','leaves']: p.add_argument('--'+k)
    for k,v in [('late',15),('early',15),('ot',30),('break-min',0),('duplicate-min',0)]: p.add_argument('--'+k,type=int,default=v)
    p.add_argument('--basis',choices=['actual','30','working'],default='actual'); p.add_argument('--grace',choices=['full','excess'],default='full'); p.add_argument('--rest-ot',choices=['all','excess','separate','none'],default='separate'); p.add_argument('--lang',choices=['en','ar'],default='en'); p.add_argument('--dayfirst',action='store_true'); a=p.parse_args()
    if min(a.late,a.early,a.ot,a.break_min,a.duplicate_min)<0: p.error('Minutes must be nonnegative')
    if Path(a.file).resolve()==Path(a.output).resolve(): p.error('Output must differ from input')
    raw=read(a.file); raw.columns=raw.columns.str.strip(); cols={c.lower():c for c in raw.columns}
    if not {'id','timestamp'}<=cols.keys(): p.error('Required headers: ID, Timestamp')
    issues=[]; punches={}
    for i,t in raw[[cols['id'],cols['timestamp']]].itertuples(index=False,name=None):
        i=i.strip(); ts=pd.to_datetime(t,errors='coerce',dayfirst=a.dayfirst)
        if not i or pd.isna(ts) or ts.tzinfo is not None: issues.append([i,None,'Invalid ID or timestamp',t]); continue
        punches.setdefault(i,[]).append(ts.to_pydatetime())
    if not punches: p.error('No valid punches')
    roster=read(a.roster) if a.roster else pd.DataFrame(columns=['ID','Name','Department']); roster['ID']=roster.ID.str.strip()
    names=dict(zip(roster.ID,roster.get('Name',['']*len(roster)))); deps=dict(zip(roster.ID,roster.get('Department',['']*len(roster))))
    shifts={}
    if a.shifts:
        for r in read(a.shifts).to_dict('records'):
            key=(r['ID'].strip(),day(r['Date']))
            if key in shifts: p.error('Only one shift per employee per date is supported')
            shifts[key]=(clock(r['Start']),clock(r['End']))
    leaves={}; leave_rows=[]
    if a.leaves:
        for r in read(a.leaves).to_dict('records'):
            key=(r['ID'].strip(),day(r['Date'])); typ=r['Type'].strip().lower(); m=int(r.get('Minutes') or 0)
            if typ not in ['leave','late','early'] or m<0: p.error('Leave Type must be leave, late or early; Minutes >= 0')
            entry=leaves.setdefault(key,{}); entry[typ]=entry.get(typ,0)+m if typ!='leave' else True
            leave_rows.append([key[0],key[1],typ,m])
    first=day(a.from_date or min(min(v) for v in punches.values())); last=day(a.to_date or max(max(v) for v in punches.values()))
    if last<first: p.error('Invalid period')
    days=list(pd.date_range(first,last).to_pydatetime()); off={v.strip().lower() for v in a.weekend.split(',') if v.strip()}; valid={calendar.day_name[i].lower() for i in range(7)}
    if not off<=valid: p.error('Invalid weekday')
    holidays={day(v.strip()) for v in a.holidays.split(',') if v.strip()}; default=(clock(a.start),clock(a.end))
    ids=sorted(set(punches)|set(roster.ID)-{''}); rows=[]
    def threshold(v,t): return (v if a.grace=='full' else max(0,v-t)) if v>0 and v>=t else 0
    def shift(i,d):
        s,e=shifts.get((i,d),default); st=datetime.combine(d,s); en=datetime.combine(d,e)
        if en<=st: en+=timedelta(days=1)
        if a.break_min>=(en-st).total_seconds()/60: p.error('Break must be shorter than shift')
        return st,en
    for i in ids:
        # Partition punches by midpoint between previous shift end and next shift start.
        extended=[first-timedelta(days=1)]+days+[last+timedelta(days=1)]; windows=[shift(i,d) for d in extended]; cuts=[]
        for (_,end),(start,_) in zip(windows,windows[1:]):
            if end>start: p.error(f'Overlapping shifts for {i}')
            cuts.append(end+(start-end)/2)
        groups={}; prev=None
        for t in sorted(punches.get(i,[])):
            if prev is not None and (t-prev).total_seconds()<=a.duplicate_min*60:
                issues.append([i,day(t),'Duplicate removed',str(t)]); continue
            prev=t; idx=bisect.bisect_right(cuts,t)
            if idx==0 or idx==len(extended)-1: continue
            groups.setdefault(extended[idx],[]).append(t)
        for d in days:
            st,en=shift(i,d); lv=leaves.get((i,d),{}); rest='Holiday' if d in holidays else 'Weekend' if d.strftime('%A').lower() in off else 'Leave' if lv.get('leave') else None
            ts=groups.get(d,[]); n=len(ts); status='Missing' if n==1 else (rest+' Work' if rest else 'Present') if n>=2 else rest or 'Absent'; ci=co=late=early=ot=hours=rhours=None
            if n==1: issues.append([i,d,'Single punch; direction unknown',str(ts[0])])
            if n>=2:
                ci,co=ts[0],ts[-1]; duration=max(0,(co-ci).total_seconds()/60-a.break_min); hours=duration/60; late=early=ot=0
                if rest:
                    rhours=hours; ot=duration if a.rest_ot=='all' else threshold(max(0,duration-((en-st).total_seconds()/60-a.break_min)),a.ot) if a.rest_ot=='excess' else 0
                    if rest=='Leave': issues.append([i,d,'Punches during approved leave',str(ci)])
                else:
                    late=threshold(max(0,(ci-st).total_seconds()/60-lv.get('late',0)),a.late); early=threshold(max(0,(en-co).total_seconds()/60-lv.get('early',0)),a.early); ot=threshold(max(0,(co-en).total_seconds()/60),a.ot)
                if n>2: issues.append([i,d,'Multiple punches; first/last used',str(n)])
            rows.append([d,i,names.get(i,''),deps.get(i,''),st.strftime('%H:%M')+'–'+en.strftime('%H:%M'),ci,co,n,status,not bool(rest),late,early,ot,hours,rhours,lv.get('late',0)+lv.get('early',0)])
    df=pd.DataFrame(rows,columns=['Date','ID','Name','Department','Shift','In','Out','Punches','Status','Scheduled','Late min','Early min','OT min','Recorded hours','Rest hours','Permission min']); metrics=['Late min','Early min','OT min','Recorded hours','Rest hours','Permission min']
    def aggregate(key):
        g=df.groupby(key); result=pd.crosstab(df[key],df.Status).reindex(columns=STATUS,fill_value=0); result=result.join(g[metrics].sum(min_count=1)); result['Working days']=g.Scheduled.sum(); result['Attendance rate']=result.Present.div(result['Working days'].replace(0,float('nan'))); return result.reset_index()
    summary=aggregate('ID'); summary.insert(1,'Name',summary.ID.map(names).fillna('')); summary.insert(2,'Department',summary.ID.map(deps).fillna('')); summary['Calendar days']=len(days); summary['Month basis days']=[basis_days(first,last,a.basis,int(w)) for w in summary['Working days']]; daily=aggregate('Date')
    matrix=df.pivot(index='ID',columns='Date',values='Status').replace(CODES).reset_index(); matrix=matrix.merge(summary[['ID']+STATUS],on='ID'); payroll=summary[['ID','Name','Department','Month basis days','Working days']+STATUS+metrics].copy()
    settings=pd.DataFrame([(key, getattr(a, key)) for key in ('start', 'end', 'weekend', 'holidays', 'from_date', 'to_date', 'late', 'early', 'ot', 'break_min', 'duplicate_min', 'basis', 'grace', 'rest_ot', 'lang', 'dayfirst')]+[('Method','First/last; shift midpoint allocation; one shift per employee/date'),('Roster coverage','Observed IDs plus supplied roster; no employment dates'),('Fixed 30','30 per complete month; partial months actual'),('Permission','Approved late/early minutes offset corresponding deviation'),('Break','Fixed deduction; no actual break inference')],columns=['Setting','Value']).fillna('').astype(str)
    reports=dict(zip(SHEETS[1:],[summary,df,matrix,daily,df[df.Status=='Absent'],df[df['Late min']>0],df[df['Early min']>0],df[(df['OT min']>0)|(df['Rest hours']>0)],pd.DataFrame(issues,columns=['ID','Date','Issue','Source value']),payroll,raw,settings,pd.DataFrame(leave_rows,columns=['ID','Date','Type','Minutes'])]))
    # Keep the detailed engine, simplify the customer-facing workbook.
    for label, status in [('Regular OT min','Present'),('Weekend OT min','Weekend Work'),('Holiday OT min','Holiday Work'),('Leave OT min','Leave Work')]:
        df[label]=df['OT min'].where(df.Status.eq(status),0).fillna(0)
        summary[label]=summary.ID.map(df.groupby('ID')[label].sum())
    summary['Missing Punch (workdays)']=summary.ID.map(df[df.Scheduled & df.Status.eq('Missing')].groupby('ID').size()).fillna(0)
    summary['Approved leave']=summary['Leave']+summary['Leave Work']
    summary['Rest days']=summary['Weekend']+summary['Holiday']+summary['Weekend Work']+summary['Holiday Work']
    identity=['ID']+(['Name'] if a.roster else [])
    summary_cols=identity+['Working days','Present','Absent','Missing Punch (workdays)','Approved leave','Weekend','Weekend Work','Holiday','Holiday Work','Recorded hours','Late min','Early min','OT min','Attendance rate']
    payroll_cols=identity+['Month basis days','Present','Absent','Missing Punch (workdays)','Approved leave','Recorded hours','Late min','Early min','Permission min','Regular OT min','Weekend OT min','Holiday OT min','Leave OT min','OT min']
    matrix=matrix[['ID']+days+['Present','Absent','Missing']]
    if a.roster: matrix.insert(1,'Name',matrix.ID.map(names).fillna(''))
    daily_cols=['Date']+identity+['Shift','In','Out','Status','Late min','Early min','OT min','Recorded hours']
    exceptions=pd.DataFrame(issues,columns=['ID','Date','Issue','Source value'])
    reports={'Attendance Summary':summary[summary_cols], 'Daily Attendance':df[daily_cols].sort_values(['Date','ID']), 'Monthly Attendance':matrix, 'Attendance Issues':exceptions, 'Payroll Summary':summary[payroll_cols], 'Raw Data':raw, 'Settings':settings}
    AR.update({'Monthly Attendance':'الحضور الشهري','Missing Punch (workdays)':'بصمة ناقصة (أيام العمل)','Approved leave':'إجازة معتمدة','Rest days':'أيام الراحة','Regular OT min':'إضافي عادي (د)','Weekend OT min':'إضافي الراحة (د)','Holiday OT min':'إضافي العطلات (د)','Leave OT min':'إضافي الإجازة (د)','Absence rate':'نسبة الغياب','Review rate':'نسبة المراجعة','Cases':'الحالات','Attendance Issues':'مشاكل الحضور','Single punch; direction unknown':'بصمة واحدة - الدخول أو الخروج غير محدد','Duplicate removed':'بصمة مكررة تم استبعادها','Multiple punches; first/last used':'بصمات متعددة - تم استخدام الأولى والأخيرة','Punches during approved leave':'بصمات أثناء إجازة معتمدة','Invalid ID or timestamp':'كود أو وقت بصمة غير صحيح'})
    metrics += ['Regular OT min','Weekend OT min','Holiday OT min','Leave OT min','Missing Punch (workdays)','Approved leave','Rest days']
    tr=lambda x: (AR.get(x,x).replace(' (د)',' (س:د)').replace('ساعات مسجلة','مدة العمل') if a.lang=='ar' else x.replace(' min',' (h:mm)').replace('Recorded hours','Recorded time (h:mm)'))
    duration_cols={c for c in metrics if c.endswith(' min') or c.endswith(' hours')}
    def excel_value(c,v): return float(v)/(1440 if c.endswith(' min') else 24) if c in duration_cols else float(v)
    with xlsxwriter.Workbook(a.output,{'strings_to_formulas':False,'strings_to_urls':False}) as book:
        fmt=lambda **kw:book.add_format(kw)
        header=fmt(bg_color='#173650',font_color='white',bold=True,text_wrap=True,valign='vcenter'); total=fmt(bg_color='#DCE8F2',bold=True,num_format='0.00'); datefmt=fmt(num_format='dd/mm/yyyy'); timefmt=fmt(num_format='dd/mm hh:mm'); num=fmt(num_format='0.00'); durationfmt=fmt(num_format='[h]:mm'); durationtotal=fmt(bg_color='#DCE8F2',bold=True,num_format='[h]:mm'); integer=fmt(num_format='0'); integertotal=fmt(bg_color='#DCE8F2',bold=True,num_format='0'); pct=fmt(num_format='0.0%'); title=fmt(bg_color='#173650',font_color='white',bold=True,font_size=22,valign='vcenter'); klabel=fmt(bg_color='#E5EDF5',bold=True,font_color='#173650',align='center'); kval=fmt(bg_color='#E5EDF5',bold=True,font_size=22,align='center',num_format='0'); kduration=fmt(bg_color='#E5EDF5',bold=True,font_size=22,align='center',num_format='[h]:mm'); kpct=fmt(bg_color='#E5EDF5',bold=True,font_size=22,align='center',num_format='0.0%')
        def setup(ws):
            ws.hide_gridlines(2); ws.set_landscape(); ws.set_paper(9); ws.fit_to_pages(1,0); ws.set_margins(.25,.25,.4,.4); ws.set_footer('&LAttendance Analyzer V7&RPage &P of &N');
            if a.lang=='ar': ws.right_to_left()
        dash=book.add_worksheet(tr('Dashboard')); setup(dash); dash.set_column('A:L',12); dash.merge_range('A1:L2',tr('Dashboard'),title); dash.merge_range('A3:L3',f'{first:%d/%m/%Y} – {last:%d/%m/%Y}'); scheduled=df[df.Scheduled]; rate=(scheduled.Status=='Present').mean() if len(scheduled) else None
        cards=[('Employees',len(ids)),('Attendance rate',rate),('Present',int((df.Status=='Present').sum())),('Absent',int((df.Status=='Absent').sum())),('Missing Punch (workdays)',int((scheduled.Status=='Missing').sum())),('Recorded hours',df['Recorded hours'].sum()),('OT min',df['OT min'].sum()),('Late min',df['Late min'].sum())]
        for j,(label,v) in enumerate(cards):
            r=4+(j//4)*4; c=(j%4)*3; dash.merge_range(r,c,r,c+2,tr(label),klabel); dash.merge_range(r+1,c,r+2,c+2,'N/A' if v is None else excel_value(label,v),kpct if label=='Attendance rate' else kduration if label in duration_cols else kval)
        for j,s in enumerate(STATUS): dash.write(32+j,0,tr(s)); dash.write(32+j,1,int((df.Status==s).sum()))
        for j,r in daily.iterrows(): dash.write_datetime(32+j,3,r.Date.to_pydatetime(),datefmt); dash.write(32+j,4,int(r.Present)); dash.write(32+j,5,int(r.Absent))
        chart=book.add_chart({'type':'doughnut'}); chart.add_series({'categories':[dash.name,32,0,32+len(STATUS)-1,0],'values':[dash.name,32,1,32+len(STATUS)-1,1]}); chart.set_title({'name':tr('Attendance outcomes')}); dash.insert_chart('A14',chart,{'x_scale':.8,'y_scale':.85}); chart=book.add_chart({'type':'line'});
        for c,s in [(4,'Present'),(5,'Absent')]: chart.add_series({'name':tr(s),'categories':[dash.name,32,3,31+len(daily),3],'values':[dash.name,32,c,31+len(daily),c]})
        chart.set_title({'name':tr('Daily trend')}); dash.insert_chart('G14',chart,{'x_scale':.8,'y_scale':.85}); dash.print_area('A1:L30')
        notes=[]
        if not a.roster: notes.append('No roster: employees with no punches may be missing.' if a.lang=='en' else 'بدون قائمة موظفين: قد لا يظهر الموظفون بدون بصمات.')
        if not a.leaves: notes.append('No leave file: approved absences may appear as absent.' if a.lang=='en' else 'بدون ملف إجازات: قد تظهر الإجازات المعتمدة كغياب.')
        notes.append('Work time = first to last punch minus configured break; review attendance issues.' if a.lang=='en' else 'مدة العمل من أول وآخر بصمة بعد خصم الراحة المحددة؛ راجع مشاكل الحضور.')
        for j,note in enumerate(notes): dash.merge_range(28+j,0,28+j,11,note,fmt(font_color='#64748B',font_size=10))
        dash.print_area(0,0,30,11)
        for name,data in reports.items():
            ws=book.add_worksheet(tr(name)); setup(ws);
            if name in ['Raw Data','Settings']: ws.hide()
            ws.freeze_panes(1,1); ws.repeat_rows(0); ws.set_row(0,32)
            for j,c in enumerate(data.columns):
                label=c.strftime('%d/%m') if isinstance(c,datetime) else tr(c); ws.write(0,j,label,header); lengths=[len(str(v)) for v in data[c] if pd.notna(v)]; ws.set_column(j,j,5 if isinstance(c,datetime) else min(28,max(12,len(str(label))+2,min(max(lengths,default=0)+2,28))))
            for r,row in enumerate(data.itertuples(index=False,name=None),1):
                for j,v in enumerate(row):
                    c=data.columns[j]
                    if pd.isna(v): continue
                    if isinstance(v,datetime): ws.write_datetime(r,j,v,datefmt if c=='Date' else timefmt)
                    elif isinstance(v,str): ws.write_string(r,j,tr(v) if c in ('Status','Issue') else v)
                    elif isinstance(v,bool): ws.write_boolean(r,j,v)
                    else: ws.write_number(r,j,excel_value(c,v),pct if c=='Attendance rate' else durationfmt if c in duration_cols else integer)
            if len(data): ws.autofilter(0,0,len(data),len(data.columns)-1)
            if name not in ['Raw Data','Settings']:
                rr=len(data)+1; ws.write(rr,0,tr('Total'),total)
                for j,c in enumerate(data.columns):
                    if c in STATUS+metrics+['Punches','Working days','Minutes','Month basis days','Calendar days'] and j>0: ws.write_number(rr,j,excel_value(c,data[c].sum()),durationtotal if c in duration_cols else integertotal)
                if 'Attendance rate' in data.columns and len(scheduled): ws.write_number(rr,data.columns.get_loc('Attendance rate'),rate,pct)
                if name=='Attendance Issues': ws.write(rr,2,f'{tr("Cases")}: {len(data)}',total)
                if name=='Monthly Attendance':
                    for code,color in zip(CODES.values(),['#DCFCE7','#FECACA','#FED7AA','#E5E7EB','#E5E7EB','#DBEAFE','#DBEAFE','#FDE68A','#FDE68A']): ws.conditional_format(1,len(identity),len(data),len(identity)+len(days)-1,{'type':'cell','criteria':'equal to','value':'"'+code+'"','format':fmt(bg_color=color)})
                    ws.merge_range(rr+2,0,rr+2,len(data.columns)-1,' | '.join(f'{v}={tr(k)}' for k,v in CODES.items()))
            ws.print_area(0,0,len(data)+3,len(data.columns)-1)
    print('Saved:',a.output)
if __name__=='__main__': main()
