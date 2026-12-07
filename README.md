# CS2 Radar V3.1
保留原 Streamlit Secrets: APP_PASSWORD、STEAMDT_API_KEY。上传 app.py、radar_core.py、collector.py、steam_mcp.py、requirements.txt 到原仓库根目录。网页入口仍为 app.py。先用已验证的 AK-47 名称查询。真实接口联调需用户部署验证。
云服务器：pip install -r requirements.txt；streamlit run app.py。后台采集另起进程 python collector.py，环境变量 STEAMDT_API_KEY、RADAR_ITEMS（每行一个名称）、RADAR_INTERVAL（默认900秒）、RADAR_DB（网页和采集器使用同一绝对路径）。使用持久磁盘及进程管理器。不要提交密钥或数据库。免费 Streamlit 不保证后台运行或数据持久化。
评分是未回测的观察规则；异常求购不参与供需评分，历史不足时覆盖分下降。大盘目前仅原始查询，未纳入评分。没有真实成交量。
