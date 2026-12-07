# 在常在线服务器运行雷达

Streamlit Community Cloud 适合通过公网访问页面。应用在 12 小时无人访问后会休眠。电脑关机后仍需连续扫描时，在一台常在线且可访问 SteamDT 的 Linux 服务器上运行下列两个服务。[Streamlit 休眠说明](https://docs.streamlit.io/deploy/streamlit-community-cloud/manage-your-app#app-hibernation)

- 网页服务提供登录、候选榜、库存和提醒。默认从服务器的 `127.0.0.1:8501` 接入，可用现有 HTTPS 反向代理向手机提供公网入口。
- 扫描服务默认轮扫悠悠有品。两个进程共用 `radar-data` 数据卷。扫描进度和手动暂停状态在重启后恢复。

## 初次部署

1. 将项目代码放到已安装 Docker Engine 和 Compose 的服务器。使用服务器已有的 HTTPS 域名和反向代理，将该域名转发至 `127.0.0.1:8501`。反向代理需要支持 WebSocket。
2. 在服务器的 `/etc/cs2-radar/secrets.toml` 填写 `APP_PASSWORD`、`STEAMDT_API_KEY`，按需填写 `SERVERCHAN_SENDKEY`。也可通过 `RADAR_SECRETS_FILE` 指定绝对路径。文件需要允许容器用户 UID 10001 读取，例如用服务器管理员将属组设为 GID 10001，权限设为 0640。Compose 以只读方式挂载。
3. 如需迁移现有库存和行情，先用 SQLite 的备份功能导出一致的 `radar.sqlite3`，在首次启动前导入数据卷。先确定由哪台机器负责使用同一个 SteamDT Key 采集，避免双边同时消耗配额。
4. 在项目目录启动并检查服务。

```sh
docker compose up -d --build
docker compose ps
docker compose logs --tail 30 scanner
curl --fail http://127.0.0.1:8501/_stcore/health
```

扫描服务首次取得有效报价后，登录手机页面并查看最近有效报价时间。完成更新后可以重启网页服务，再确认扫描进度继续增加。服务器重启后，Docker 会按 `unless-stopped` 恢复服务。[Docker 重启策略](https://docs.docker.com/engine/containers/start-containers-automatically/)

## GitHub Actions 分批扫描

没有常在线服务器时，可在私有仓库启用 `.github/workflows/radar-scan.yml`。每小时第 17 分钟排一次，执行时间可能延迟。此模式会从独立的加密进度恢复，也能直接发微信提醒。Streamlit 网页和本机各自使用自己的 SQLite 数据库。[GitHub 定时规则](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

1. 在仓库 Settings → Secrets and variables → Actions 添加 `STEAMDT_API_KEY`。需发微信时添加 `SERVERCHAN_SENDKEY`，需按个人持仓复核时添加 `RADAR_STEAM_PROFILE`。
2. 生成 Fernet 密钥并存为 `RADAR_CHECKPOINT_KEY`。可使用安装有 `cryptography` 的 Python 执行下面的命令。加密密钥应留在 Secrets。
3. 设置 Actions 套餐预算后，加仓库变量 `CS2_RADAR_ENABLED`，值为 `1`。在 Actions 手动运行一次，检查三个步骤都完成，再将后续批次交给定时触发。

```sh
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```
