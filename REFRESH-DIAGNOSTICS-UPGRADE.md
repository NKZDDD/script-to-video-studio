# 服务端 1.13.4：共享盘刷新失败原因诊断

配套 Studio **2026.11.13.1**。基于已交付的 1.13.3 升级，保留批量生产诊断、服务商请求编号、用量关联和分阶段耗时。本次新增本地刷新失败原因、失败阶段、系统错误码与重试次数；没有新增运行依赖，无需修改数据库、Key 或服务商适配包。

## 宝塔升级

将 `respect-studio-auth-1.13.4.zip` 上传到服务器 `/root/`。以下沿用原来的服务目录 `/www/wwwroot/respect-studio-auth`、其中的 `data/` 以及 systemd 服务 `respect-studio-auth`。若数据库实际放在其他目录，请先备份实际数据；如果原进程由宝塔 Python 项目管理，请从原项目入口停启，避免重复启动。

只复制命令，不复制终端的 `[root@…]#`。

```bash
set -e
umask 077
APP=/www/wwwroot/respect-studio-auth
test -d "$APP/studio_auth" && test -d "$APP/data" && test -x "$APP/.venv/bin/python"
STAGING="$(mktemp -d /root/studio-auth-1.13.4.XXXXXX)"
unzip -q /root/respect-studio-auth-1.13.4.zip -d "$STAGING"
cd "$STAGING/respect-studio-auth"
sha256sum -c SHA256SUMS
BACKUP="$(mktemp -d /root/studio-auth-backup-1.13.4.XXXXXX)"
cp -a "$APP/studio_auth" "$BACKUP/studio_auth"
systemctl stop respect-studio-auth
trap 'systemctl start respect-studio-auth' EXIT
cp -a "$APP/data" "$BACKUP/data"
cp -a "$STAGING/respect-studio-auth/studio_auth/." "$APP/studio_auth/"
chmod -R u=rwX,go=rX "$APP/studio_auth"
systemctl start respect-studio-auth
trap - EXIT
printf '备份目录：%s\n' "$BACKUP"
curl --retry 10 --retry-connrefused --retry-delay 1 --connect-timeout 3 --max-time 5 -fsS http://127.0.0.1:8781/health
```

健康检查应返回 `"version":"1.13.4"`。后台网页按 **Ctrl+F5** 刷新。

上述命令只覆盖程序目录 `studio_auth/`，保留原 `.env`、`.venv/`、`data/`、运行环境、systemd 和 Nginx 配置。若启动失败，先查看具体错误：

```bash
systemctl status respect-studio-auth --no-pager -l
journalctl -u respect-studio-auth -n 80 --no-pager
```

## 查看诊断和发布客户端

1. 后台账号列表 → 对应账号 → **请求诊断**，来源选“客户端上报”、类型选“本地操作”。
2. 查看 `/api/agent/project/refresh`。新增的“本地读取原因”会区分并发改写、文件缺失、访问被拒绝、格式错误或文件读写错误，并注明发生阶段。有系统错误码时一并显示。
3. 展开“分阶段耗时 / 文件访问”，可看一致性检查耗时和并发变化重试次数。重试成功的记录显示“重试前原因”。导出 JSON 保留 `timing.failure`、`timing.counts.refresh_retries` 等字段。
4. 将同目录 `release.r2.json` 导入 **Studio → 客户端版本**，登记构建校验码，设为推荐版本 `2026.11.13.1`。清单 `mandatory=false`，推荐更新可以跳过；最低可用版本可保持原设置。

诊断不上传原始异常正文、项目路径、提示词或 Key。旧日志不能补出过去没有采集的数据。新客户端连接旧服务端时，会保留本机完整诊断，兼容上报基础记录；展示新增详细原因需要本服务端升级包。

本次交付升级包，没有替你部署服务器或修改线上推荐版本、强更规则。
