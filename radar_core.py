import sqlite3,time,os
import pandas as pd
import numpy as np

def candles(data):
    f=pd.DataFrame(data['points']).rename(columns={'timestamp':'t','open':'o','high':'h','low':'l','close':'c'})[['t','o','h','l','c']].apply(pd.to_numeric,errors='raise')
    f=f.sort_values('t').drop_duplicates('t'); f.t=pd.to_datetime(f.t,unit='s',utc=True)
    if not np.isfinite(f[['o','h','l','c']]).all().all() or ((f.l<=0)|(f.l>f[['o','c']].min(axis=1))|(f.h<f[['o','c']].max(axis=1))).any(): raise ValueError('异常K线')
    return f

def quotes(data,now=None):
    now=time.time() if now is None else now
    rows=[]
    for q in data['platforms']:
        q=dict(q); age=now-q['updateTime']; valid=q['sellPrice']>0 and q['sellCount']>=0 and -300<=age<=86400
        q['valid']=valid; q['bid_valid']=valid and 0<q['biddingPrice']<=q['sellPrice'] and q['biddingCount']>0
        q['spread']=100*(1-q['biddingPrice']/q['sellPrice']) if q['bid_valid'] else None
        rows.append(q)
    return pd.DataFrame(rows)

def db():
    c=sqlite3.connect(os.getenv('RADAR_DB','radar.sqlite3'),timeout=20)
    c.execute('CREATE TABLE IF NOT EXISTS snapshots(item TEXT, platform TEXT, t INTEGER, price REAL, supply INTEGER, demand INTEGER, PRIMARY KEY(item,platform,t))'); return c

def save(name,f):
    with db() as c:
        c.executemany('INSERT OR IGNORE INTO snapshots VALUES(?,?,?,?,?,?)',[(name,r.platform,int(r.updateTime),float(r.sellPrice),int(r.sellCount),int(r.biddingCount) if r.bid_valid else None) for r in f.itertuples() if r.valid])

def history(name,platform):
    with db() as c: return pd.read_sql_query('SELECT * FROM snapshots WHERE item=? AND platform=? ORDER BY t',c,params=(name,platform))

def indicators(f):
    f=f.copy(); c=f.c
    for n in (5,10,20,60): f[f'MA{n}']=c.rolling(n).mean()
    f['MACD']=c.ewm(span=12,adjust=False).mean()-c.ewm(span=26,adjust=False).mean(); f['DEA']=f.MACD.ewm(span=9,adjust=False).mean(); f['HIST']=2*(f.MACD-f.DEA)
    d=c.diff(); g=d.clip(lower=0).ewm(alpha=1/14,adjust=False,min_periods=14).mean(); l=(-d.clip(upper=0)).ewm(alpha=1/14,adjust=False,min_periods=14).mean(); f['RSI']=100*g/(g+l); f.loc[(g==0)&(l==0),'RSI']=50
    lo=f.l.rolling(9).min(); hi=f.h.rolling(9).max(); r=100*(c-lo)/(hi-lo); r=r.mask(hi==lo,50); f['K']=r.ewm(alpha=1/3,adjust=False).mean(); f['D']=f.K.ewm(alpha=1/3,adjust=False).mean(); f['J']=3*f.K-2*f.D
    sd=c.rolling(20).std(ddof=0); f['UPPER']=f.MA20+2*sd; f['LOWER']=f.MA20-2*sd; f['SUPPORT']=f.l.shift().rolling(20).min(); f['RESIST']=f.h.shift().rolling(20).max(); return f

def score(f,h):
    a=f.iloc[-1]; b=f.iloc[-2]; rules=[]
    def add(n,w,values,up,down):
        if all(pd.notna(v) for v in values): rules.append((n,w,bool(up),bool(down)))
    add('MA',15,[a.MA5,a.MA20],a.MA5>a.MA20,a.MA5<a.MA20)
    add('MACD',15,[a.HIST,b.HIST],a.HIST>0 and a.HIST>b.HIST,a.HIST<0 and a.HIST<b.HIST)
    add('RSI',10,[a.RSI,b.RSI],30<a.RSI<65 and a.RSI>b.RSI,a.RSI>70 or a.RSI<b.RSI)
    add('KDJ',10,[a.K,a.D],a.K>a.D and a.K<80,a.K<a.D)
    add('BOLL',10,[a.MA20,a.UPPER],a.MA20<a.c<a.UPPER,a.c<a.MA20)
    add('支撑压力',10,[a.SUPPORT,a.RESIST],a.c<=a.SUPPORT*1.05 and a.RESIST>a.c*1.03,a.c>=a.RESIST*.98 and a.c<b.c)
    if len(h)>1:
        x=h.iloc[-1]; old=h[h.t<=x.t-3600]
        if len(old):
            y=old.iloc[-1]
            if x.t-y.t<=7200:
                add('在售变化',15,[x.supply,y.supply],x.supply<y.supply,x.supply>y.supply)
                add('求购变化',15,[x.demand,y.demand],x.demand>y.demand,x.demand<y.demand)
    return sum(w for _,w,u,d in rules if u),sum(w for _,w,u,d in rules if d),sum(w for _,w,u,d in rules),rules
