import streamlit as st
from steam_mcp import call, MCPError
import pandas as pd
import numpy as np
import requests,time,json,os
import plotly.graph_objects as go
from pathlib import Path
st.set_page_config(page_title='CS2 短线雷达',layout='wide')
st.title('CS2 短线雷达 V3.1 · 中文行情版')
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
from names_zh import zh, resolve, extract
from radar_core import candles,quotes,save,history,indicators,score
st.caption('真实行情 · 按需采集 · 无真实成交量')
with st.expander('MCP 工具诊断'):
    if st.button('获取工具定义'):
        try: st.session_state.schemas=call(key)
        except Exception as e: st.error(str(e).replace(key,'[隐藏]'))
    if 'schemas' in st.session_state: st.json(st.session_state.schemas)
    tool=st.selectbox('工具',['search_items','get_item_prices','get_item_kline','get_item_average_price_7d','get_broad_index','get_broad_kline']); raw=st.text_area('参数','{}')
    if st.button('调用工具'):
        try: st.json(call(key,tool,json.loads(raw)))
        except Exception as e: st.error(str(e).replace(key,'[隐藏]'))
PL={'BUFF':'BUFF','YOUPIN':'悠悠有品','C5':'C5','HALOSKINS':'Halo 饰品','STEAM':'Steam 市场'}
PER={'hour':'小时','day':'日线','week':'周线'}
platform=st.sidebar.selectbox('平台',list(PL),format_func=PL.get); period=st.sidebar.selectbox('周期',list(PER),format_func=PER.get); fee=st.sidebar.number_input('卖出手续费 %',0.,30.,2.5)/100
keyword=st.text_input('中文饰品搜索（也支持英文）')
if st.button('搜索饰品') and keyword.strip():
    try:
        schema=call(key)['search_items']; props=schema.get('properties',{}); field=next((k for k in ('keyword','query','search','searchText','name','marketHashName') if k in props),None)
        if field is None: raise ValueError('搜索参数尚未适配，请使用下方完整中文名称。')
        found=extract(call(key,'search_items',{field:keyword.strip()})); st.session_state.found=found
        if not found: st.info('未找到匹配饰品，可尝试完整名称。')
    except Exception as e: st.error(str(e).replace(key,'[隐藏]'))
found=st.session_state.get('found',{})
selected=st.multiselect('选择搜索结果（最多10件）',list(found),format_func=lambda n:found[n],max_selections=10)
raw_names=st.text_area('监控饰品（每行一个完整中文或英文名称）','AK-47｜表面淬火（久经沙场）')
names=selected or list(dict.fromkeys(x.strip() for x in raw_names.splitlines() if x.strip()))[:10]
labels=lambda n:found.get(n,zh(n))
if st.button('查询 / 扫描'):
    results=[]; details={}
    for name in names:
        try:
            name=resolve(name)
            q=quotes(call(key,'get_item_prices',{'marketHashName':name})); save(name,q)
            f=indicators(candles(call(key,'get_item_kline',{'marketHashName':name,'granularity':period,'platform':platform,'recentPoints':100})))
            if len(f)<40: raise ValueError('K线不足40根')
            h=history(name,platform); b,s,cov,r=score(f,h); results.append({'饰品':labels(name),'上涨观察分':b,'下跌观察分':s,'覆盖分':cov,'收盘价':f.c.iloc[-1]}); details[name]=(q,f,h,r)
        except Exception as e: st.error(name+': '+str(e).replace(key,'[隐藏]'))
    st.session_state.scan=(platform,period,results,details)
if 'scan' in st.session_state:
    p,period0,results,details=st.session_state.scan
    st.caption(f'查询结果：{PL[p]} / {PER[period0]}；最新K线可能未收盘')
    if results:
        table=pd.DataFrame(results).sort_values('上涨观察分',ascending=False); st.dataframe(table); st.download_button('导出结果',table.to_csv(index=False).encode('utf-8-sig'),'scan.csv')
        name=st.selectbox('查看详情',list(details),format_func=labels); q,f,h,r=details[name]; st.dataframe(q[['platform','sellPrice','sellCount','biddingPrice','biddingCount','valid','bid_valid','spread']].assign(platform=q.platform.map(lambda x:PL.get(x,x))).rename(columns={'platform':'平台','sellPrice':'在售价','sellCount':'在售量','biddingPrice':'求购价','biddingCount':'求购量','valid':'在售有效','bid_valid':'求购有效','spread':'价差%'})); st.caption('异常求购不参与评分。')
        fig=go.Figure(go.Candlestick(x=f.t,open=f.o,high=f.h,low=f.l,close=f.c,name='K线'))
        for col in ['MA5','MA10','MA20','MA60','UPPER','LOWER','SUPPORT','RESIST']: fig.add_scatter(x=f.t,y=f[col],name={'UPPER':'布林上轨','LOWER':'布林下轨','SUPPORT':'支撑位','RESIST':'压力位'}.get(col,col),mode='lines')
        fig.update_layout(xaxis_rangeslider_visible=False); st.plotly_chart(fig,use_container_width=True)
        for cols in [['MACD','DEA','HIST'],['RSI'],['K','D','J']]: st.line_chart(f.set_index('t')[cols])
        st.dataframe(pd.DataFrame(r,columns=['指标','权重','上涨条件','下跌条件']))
        if len(h): st.line_chart(h.assign(t=pd.to_datetime(h.t,unit='s',utc=True)).set_index('t')[['supply','demand']].rename(columns={'supply':'在售量','demand':'求购量'}))
        st.write('手续费后保本卖价（以K线收盘价为成本）',round(f.c.iloc[-1]/(1-fee),2))
if st.button('查询大盘原始数据'):
    try: st.json(call(key,'get_broad_index',{}))
    except Exception as e: st.error(str(e).replace(key,'[隐藏]'))
st.caption('评分未回测，不是盈利概率。库存变化不等于成交量。云端本地数据库可能丢失。')
