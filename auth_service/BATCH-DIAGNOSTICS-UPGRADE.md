# 批量生产诊断升级 · 1.13.2

配套批量客户端 2026.11.07.1。需要升级服务端及批量客户端；无需更换登录域名、Key 分配、数据库或服务商适配包。Studio 继续使用原协议。

## 使用

后台进入账号的「请求诊断」，类型选「生产任务」。展开模型名称可看到 Key、批次和行号、参考图数量、阶段、联网方式、适配包哈希。复制客户截图中的服务商 request id 到「服务商请求编号」查询，或复制用量 CSV 的 event_id 到「用量记录编号」查询。「导出当前页 JSON」只导出当前页，最多 50 条。

记录由客户端上报，不是服务商账单。结果待确认意味着未收到明确结果，不能据此直接重发。旧版本未记录的错误详情不会自动补回。

客户端断网时保存最多 5,000 条、7 天内的记录，在同账号登录后补报；超限丢弃最旧记录并显示缺失计数。服务端继续保留最近 30 天、全站最多 50,000 条。上报失败不会重发生成任务。

## 宝塔服务器升级

将升级 ZIP 上传到 `/root/respect-studio-auth-1.13.2.zip`。下面命令针对现有 `/www/wwwroot/respect-studio-auth`、数据在其 `data/` 中的部署；若另行设置了数据库目录，请先备份实际目录。这次没有新增运行依赖。

复制命令本身，不要复制终端的 `[root@…]#`。

```bash
set -e
umask 077
APP=/www/wwwroot/respect-studio-auth
test -d "$APP/studio_auth" && test -d "$APP/data" && test -x "$APP/.venv/bin/python"
STAGING="$(mktemp -d /root/studio-auth-1.13.2.XXXXXX)"
unzip -q /root/respect-studio-auth-1.13.2.zip -d "$STAGING"
cd "$STAGING/respect-studio-auth"
sha256sum -c SHA256SUMS
BACKUP="$(mktemp -d /root/studio-auth-backup-1.13.2.XXXXXX)"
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

健康检查应显示 `1.13.2`。网页 Ctrl+F5 更新脚本。

随后在后台选择「对外批量版」，登记配套客户端 `batch-registration.json` 或 `release.json`，再安装测试包。登记测试版本不会自动向所有用户推更。登录客户端后进行一条小任务测试，再到后台查询生产诊断。请勿用历史结果待确认的任务做重复生成测试。

若客户端先升级、服务端尚未升级，会显示「诊断服务需升级，记录已暂存」，后台升级后自动补报。生产及用量流程独立运行。

## 记录边界

自动上报只含结构化排错字段，不含 Key 值、提示词、图片、素材路径、代理地址、完整异常或请求正文。常见错误会归类为模型参数缺失、单参考图限制、代理连接中断、502 网关、R2 授权/配置。未识别错误显示异常类型及 HTTP 状态，仍需本机任务记录补充。
