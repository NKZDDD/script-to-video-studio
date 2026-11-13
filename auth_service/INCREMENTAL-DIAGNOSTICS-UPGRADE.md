# 服务端 1.13.3：分阶段耗时诊断

配套 Studio **2026.11.11.2**。本包保留服务端 1.13.2 的批量生产诊断、服务商请求编号和用量关联查询，新增 Studio 本地操作的分阶段耗时与文件访问计数。没有新增运行依赖，不需要修改服务商 Key、适配包或数据库配置。

## 宝塔升级

将同目录的 `respect-studio-auth-1.13.3.zip` 上传至服务器 `/root/`。以下命令适用于现有服务目录 `/www/wwwroot/respect-studio-auth`、数据位于其中 `data/`、systemd 服务名为 `respect-studio-auth` 的部署。若实际数据库目录不同，请先备份实际目录；由宝塔 Python 项目管理的进程，应在原项目入口停启，避免重复启动。

终端只复制命令本身，不复制 `[root@…]#`。

```bash
set -e
umask 077
APP=/www/wwwroot/respect-studio-auth
test -d "$APP/studio_auth" && test -d "$APP/data" && test -x "$APP/.venv/bin/python"
STAGING="$(mktemp -d /root/studio-auth-1.13.3.XXXXXX)"
unzip -q /root/respect-studio-auth-1.13.3.zip -d "$STAGING"
cd "$STAGING/respect-studio-auth"
sha256sum -c SHA256SUMS
BACKUP="$(mktemp -d /root/studio-auth-backup-1.13.3.XXXXXX)"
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

健康检查应显示 `"version":"1.13.3"`。浏览器后台按 **Ctrl+F5** 刷新。

保留原 `data/`、`.venv/`、`.env`、`deploy/runtime.env`、现有 systemd 与 Nginx 配置；上面的步骤只覆盖程序目录 `studio_auth/`。若启动不成功，先看错误，不要反复启动第二个进程：

```bash
systemctl status respect-studio-auth --no-pager -l
journalctl -u respect-studio-auth -n 80 --no-pager
```

## 到哪里查看

1. 后台账号列表 → 对应账号的 **请求诊断**。
2. 来源选“客户端上报”、类型选“本地操作”，刷新列表。
3. 展开 **分阶段耗时 / 文件访问**，可看材料、引用、目录扫描、产物校验、历史批次、模型能力、配置、锁等待、响应组装/编码/发送，以及读取和复用次数。
4. **导出当前页 JSON** 保留 `timing.stages_ms` 与 `timing.counts`。主动上报的“客户端日志”也能展开这些字段。

`/api/agent/project` 表示页面读取已确认状态；`/api/agent/project/refresh` 表示后台文件检查。两类记录需分开看，不能把后台读盘时间当成服务商生成时间。正常成功采用采样，慢请求、失败和手动刷新保留。

历史日志不会补出过去没有采集的分阶段数据。新客户端连接旧服务端时，会保留本机完整耗时并兼容上报基础字段；后台展示完整分阶段数据需升级到本服务端包。登录鉴权保持有效，401 不按旧字段兼容重试。

## 客户端发布

建议先升级服务端，再将同目录 `release.r2.json` 导入后台 **Studio → 客户端版本**。推荐版本为 `2026.11.11.2`，清单 `mandatory=false`，可跳过推荐更新。最低可用版本按现有策略保留即可。

本次只交付服务端升级包，尚未替你部署服务器；上传客户端 EXE 到 R2 也不会自动修改后台推荐版本或强更规则。
