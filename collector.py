import os,time,logging
from steam_mcp import call
from radar_core import quotes,save
logging.basicConfig(level=logging.INFO)
key=os.environ['STEAMDT_API_KEY']; names=[x.strip() for x in os.environ['RADAR_ITEMS'].splitlines() if x.strip()]; interval=max(60,int(os.getenv('RADAR_INTERVAL','900')))
while True:
    for name in names:
        try: save(name,quotes(call(key,'get_item_prices',{'marketHashName':name}))); logging.info('采集成功 %s',name)
        except Exception as e: logging.error('%s',str(e).replace(key,'[隐藏]')); break
        time.sleep(2)
    time.sleep(interval)
