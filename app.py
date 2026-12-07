import streamlit as st
from steam_mcp import call, MCPError
import pandas as pd
import numpy as np
import requests,time,json,os
import plotly.graph_objects as go
from pathlib import Path
st.set_page_config(page_title='CS2 短线雷达',layout='wide')
st.title('CS2 短线雷达 V3.0 · 云端测试版')
import hmac
try:
    password = str(st.secrets['APP_PASSWORD'])
    key = str(st.secrets['STEAMDT_API_KEY'])
except Exception:
    st.warning('请在 Streamlit Secrets 配置 APP_PASSWORD 和 STEAMDT_API_KEY。')
    st.stop()
if not password or not key:
    st.stop()
if not st.session_state.get('authenticated'):
    entered = st.text_input('私人访问密码', type='password')
    if st.button('登录'):
        if hmac.compare_digest(entered.encode(), password.encode()):
            st.session_state.authenticated = True
            st.rerun()
        else: st.error('密码错误')
    st.stop()
st.caption('云端测试版：按需扫描，非全天候后台任务。')
platform=st.sidebar.selectbox('交易平台',['BUFF','YOUPIN','C5','ALL'])
period=st.sidebar.selectbox('K线周期',[1,2,3],format_func=lambda x:{1:'日线',2:'4小时',3:'1小时'}[x],index=1)
fee=st.sidebar.number_input('卖出手续费 %',0.,30.,2.5)/100
threshold=st.sidebar.slider('信号阈值',50,100,75)
mode=st.sidebar.radio('数据模式',['演示','真实行情'])
source=st.sidebar.radio('真实 K 线来源',['MCP','OpenAPI'])
with st.expander('SteamDT MCP 连接验证与工具查询',expanded=True):
    if st.button('验证五个 MCP 工具'):
        try:
            st.session_state.schemas=call(key);st.success('已验证恰好五个工具')
        except Exception as e:st.error(str(e).replace(key,'[已隐藏]'))
    if 'schemas' in st.session_state:st.json(st.session_state.schemas)
    if st.button('查询 AK-47 表面淬火（久经沙场）7日均价'):
        try:st.json(call(key,'get_item_average_price_7d',{'marketHashName':'AK-47 | Case Hardened (Field-Tested)'}))
        except Exception as e:st.error(str(e).replace(key,'[已隐藏]'))
    st.caption('查询失败不自动重试。密钥仅在本机会话内使用。')
    tool=st.selectbox('手动查询工具',['get_item_prices','get_item_kline','get_broad_index','get_broad_kline'])
    raw=st.text_area('工具参数 JSON（按上方工具定义填写）','{}')
    if st.button('调用工具'):
        try:st.json(call(key,tool,json.loads(raw)))
        except Exception as e:st.error(str(e).replace(key,'[已隐藏]'))

cache=Path('cache');cache.mkdir(exist_ok=True)
def api(path,body=None):
    if not key: raise ValueError('请填写 API Key')
    r=requests.request('GET' if body is None else 'POST','https://open.steamdt.com'+path,json=body,headers={'Authorization':'Bearer '+key},timeout=25)
    r.raise_for_status();j=r.json()
    if not j.get('success'): raise ValueError(str(j.get('errorMsg')))
    return j['data']
def catalog():
    p=cache/'catalog.json'
    if p.exists() and time.time()-p.stat().st_mtime<86400:return json.loads(p.read_text(encoding='utf8'))
    d=api('/open/cs2/v1/base');p.write_text(json.dumps(d,ensure_ascii=False),encoding='utf8');return d

def candles(name):
    if mode=='演示':
        rng=np.random.default_rng(sum(map(ord,name)));c=100*np.exp(np.cumsum(rng.normal(.001,.018,150)));o=np.r_[c[0],c[:-1]];return pd.DataFrame({'t':pd.date_range(end=pd.Timestamp.now(),periods=len(c),freq={1:'D',2:'4h',3:'h'}[period]),'o':o,'h':np.maximum(o,c)*1.01,'l':np.minimum(o,c)*.99,'c':c})
    args={'marketHashName':name,'type':period,'platform':platform}
    if source=='MCP':
        d=call(key,'get_item_kline',args)
        if isinstance(d,dict):d=d.get('data',d.get('result',d))
    else:d=api('/open/cs2/item/v1/kline',args)
    if not isinstance(d,list) or not d or any(not isinstance(x,list) or len(x)!=5 for x in d):raise ValueError('K线格式与预期不符，请核对官方文档')
    f=pd.DataFrame(d,columns=['t','o','h','l','c']).apply(pd.to_numeric,errors='raise');f.t=pd.to_datetime(f.t,unit='ms' if f.t.max()>1e12 else 's');f=f.sort_values('t').drop_duplicates('t');
    if ((f.l>f[['o','c']].min(axis=1))|(f.h<f[['o','c']].max(axis=1))|(f.l<=0)).any():raise ValueError('OHLC 数据异常')
    return f

def analyze(f,quote=None,market=None):
    f=f.copy();c=f.c;h=f.h;l=f.l
    if len(f)<40:raise ValueError('历史K线不足40根')
    for n in [5,10,20]:f['ma'+str(n)]=c.rolling(n).mean()
    m=c.ewm(span=12,adjust=False).mean()-c.ewm(span=26,adjust=False).mean();hist=m-m.ewm(span=9,adjust=False).mean();d=c.diff();g=d.clip(lower=0).ewm(alpha=1/14,adjust=False).mean();loss=(-d.clip(upper=0)).ewm(alpha=1/14,adjust=False).mean();r=100*g/(g+loss).replace(0,np.nan);r=r.fillna(50);f['rsi']=r
    raw=100*(c-l.rolling(9).min())/(h.rolling(9).max()-l.rolling(9).min()).replace(0,np.nan);k=raw.ewm(alpha=1/3,adjust=False).mean();kd=k.ewm(alpha=1/3,adjust=False).mean();sd=c.rolling(20).std();f['upper']=f.ma20+2*sd;f['lower']=f.ma20-2*sd
    support=l.shift().rolling(20).min();resist=h.shift().rolling(20).max();f['support']=support;f['resist']=resist
    rules=[('MA',15,(f.ma5>f.ma10)&(f.ma10>f.ma20),(f.ma5<f.ma10)&(f.ma10<f.ma20)),('MACD',15,(hist>0)&(hist>hist.shift()),(hist<0)&(hist<hist.shift())),('RSI',10,(r>r.shift())&(r<65)&(r>30),(r<r.shift())&(r>45)),('KDJ',10,(k>kd)&(k<80),(k<kd)&(k>20)),('BOLL',10,(c>f.lower)&(c>c.shift())&(c<f.upper),(c<c.shift())&(c>f.ma20)),('支撑压力',15,(c/support<1.05)&(resist/c-1>fee+.03),(resist/c<1.03)&(c<c.shift()))]
    f['buy']=sum(w*b.astype(int) for _,w,b,s in rules);f['sell']=sum(w*s.astype(int) for _,w,b,s in rules);details=[(n,w,bool(b.iloc[-1]),bool(s.iloc[-1])) for n,w,b,s in rules];coverage=75
    b=s=0
    if quote and quote.get('sellCount',0)>0 and quote.get('biddingCount',0)>0:
        coverage+=15;ratio=quote['biddingCount']/quote['sellCount'];b=15*(ratio>=1.2);s=15*(ratio<.5);details.append(('供需',15,bool(b),bool(s)))
    if market is not None:
        coverage+=10;b+=10*(market>0);s+=10*(market<0);details.append(('大盘',10,market>0,market<0))
    return f,int(f.buy.iloc[-1]+b),int(f.sell.iloc[-1]+s),coverage,details

if mode=='演示':items=[{'name':x,'marketHashName':x} for x in ['AK-47 | Redline','AWP | Asiimov','Recoil Case','M4A1-S | Printstream']];st.warning('模拟数据，不是真实价格')
else:
    try:items=catalog()
    except Exception as e:st.error(str(e).replace(key,'[已隐藏]'));st.stop()
lookup={x['marketHashName']:x.get('name',x['marketHashName']) for x in items};st.caption(f'目录共 {len(lookup)} 种；普通市场名称，不区分特殊模板。')
if not lookup:st.warning('饰品目录为空');st.stop()
if 'results' not in st.session_state:st.session_state.results=[]
if st.button('开始全市场扫描'):
    st.session_state.results=[];bar=st.progress(0);status=st.empty();errors=[];market=None
    if mode=='真实行情':
        try:market=float(api('/open/cs2/broad/v1/index')['diffYesterdayRatio'])
        except Exception:pass
    names=list(lookup)
    if mode=='真实行情': names=names[:100];st.info('云端测试版每次最多扫描100件，避免长时间阻塞。')
    for start in range(0,len(names),100):
        batch=names[start:start+100];quotes={};started=time.monotonic()
        if mode=='真实行情' and platform!='ALL':
            try:
                for item in api('/open/cs2/v1/price/batch',{'marketHashNames':batch}):
                    quotes[item['marketHashName']]=next((q for q in item['dataList'] if q['platform']==platform),None)
            except Exception as e:errors.append(str(e).replace(key,'[已隐藏]'))
        for i,name in enumerate(batch,start):
            try:
                f,b,s,cov,_=analyze(candles(name),quotes.get(name),market);st.session_state.results.append({'饰品':lookup[name],'名称':name,'买入分':b,'卖出分':s,'覆盖分':cov,'价格':float(f.c.iloc[-1]),'信号':'买入观察' if b>=threshold and b>s else '卖出观察' if s>=threshold and s>b else '观望'})
            except Exception as e:
                errors.append(name+': '+str(e).replace(key,'[已隐藏]'));st.error('扫描已停止，避免反复请求：'+str(e).replace(key,'[已隐藏]'));break
            bar.progress((i+1)/len(names));status.write(f'{i+1}/{len(names)}，失败记录 {len(errors)}')
            if mode=='真实行情':time.sleep(.65)
        if errors:break
        if mode=='真实行情' and platform!='ALL' and start+100<len(names):time.sleep(max(0,61-(time.monotonic()-started)))
    if errors:st.warning(f'存在 {len(errors)} 条错误记录');st.text('\n'.join(errors[:10]))
if st.session_state.results:
    table=pd.DataFrame(st.session_state.results).sort_values('买入分',ascending=False);st.dataframe(table);st.download_button('导出扫描结果',table.to_csv(index=False).encode('utf-8-sig'),'scan.csv')
name=st.selectbox('搜索并查看饰品',list(lookup),format_func=lambda n:lookup[n]+' / '+n)
if st.button('查看K线与技术指标'):
    try:
        f,b,s,cov,details=analyze(candles(name));st.write(f'技术买入分 {b}/75 · 技术卖出分 {s}/75（单品图仅技术指标）');fig=go.Figure(go.Candlestick(x=f.t,open=f.o,high=f.h,low=f.l,close=f.c,name='K线'))
        for col in ['ma5','ma10','ma20','upper','lower','support','resist']:fig.add_scatter(x=f.t,y=f[col],name=col,mode='lines')
        for col,symbol in [('buy','triangle-up'),('sell','triangle-down')]:
            z=f[(f[col]>=min(threshold,65))&(f[col]>f[col].shift())];fig.add_scatter(x=z.t,y=z.c,mode='markers',name=col,marker={'symbol':symbol,'size':10})
        fig.update_layout(xaxis_rangeslider_visible=False,height=600);st.plotly_chart(fig,use_container_width=True);st.line_chart(f.set_index('t').rsi);st.dataframe(pd.DataFrame(details,columns=['指标','权重','买入条件','卖出条件']));st.write('支撑位',float(f.support.iloc[-1]),'压力位',float(f.resist.iloc[-1]),'手续费后保本卖价',float(f.c.iloc[-1]/(1-fee)))
    except Exception as e:st.error(str(e).replace(key,'[已隐藏]'))
st.caption('观察信号不是盈利概率。最新K线可能尚未收盘；未计入交易冷却期、滑点及实际成交量。')
