# Respect 账号服务端 1.21.0 宝塔升级与验收

适用于已运行 respect-studio-auth 的站点。默认项目路径为 `/www/wwwroot/respect-studio-auth`，服务端口为 8781。自定义路径请按实际配置替换。先升级服务端，再导入适配包，最后发布两个客户端。

## 1. 备份现有站点

先暂停新提交，等转发队列清空。在宝塔终端核对服务使用的目录和数据库位置，备份现有程序、环境文件、数据目录及自定义配置。SQLite 若仍在运行，使用一致性备份。停服复制时连同 WAL 和 SHM 文件一起保留。备份放在非公开目录。

## 2. 合并解压

将 `Respect-Studio-Auth-1.21.0.zip` 上传到服务器的非公开临时目录。压缩包已含顶层 `respect-studio-auth/`。停止服务后，将包内目录合并到 `/www/wwwroot/`。保留原 `data/`、`.venv/`、`deploy/runtime.env` 和站点配置。不要重复嵌套同名目录，也不要重新执行首次安装脚本。完整升级包会更新 `studio_auth/` 和 `relay_runtime/`，两者需同时更新。

在宝塔终端停止服务后再解压。

```bash
systemctl stop respect-studio-auth
```

解压完成，在宝塔终端执行以下命令。若依赖安装失败或文件校验失败，先解决错误再启动。

```bash
cd /www/wwwroot/respect-studio-auth
sha256sum -c SHA256SUMS --quiet &&
.venv/bin/python -m pip install -r requirements.txt &&
systemctl restart respect-studio-auth &&
curl --retry 8 --retry-connrefused --retry-delay 2 -fsS http://127.0.0.1:8781/health
```

应看到 `ok` 为 true、`version` 为 `1.21.0`。启动时自动创建复核表、次数预留时间表和索引。已有大库第一次建索引可能耗时较长。若仍连接失败，查看以下输出。

```bash
systemctl status respect-studio-auth --no-pager -l
journalctl -u respect-studio-auth -n 100 --no-pager
```

## 3. 在后台发布

1. 管理员登录并强制刷新。检查“模型定价”旁的“异常对账”。普通账号无权访问。
2. 在“服务商适配包”导入 `Studio-providers-2026.12.21.1.json`，核对版本、服务商列表和既有线路，确认后发布。两个应用共用同一个适配包。
3. 在“客户端版本”分别选择 Studio 和批量创作。Studio 导入 `Studio/release.r2.json`，对应 all。批量创作导入 `Batch/release.r2.json`，对应 batch。各自核对构建指纹、下载地址与版本 `2026.12.21.1`。推荐更新时保留原最低可用版本，不要把两个清单互换。
4. 两端更新后登录，刷新后台配置，检查模型、查看生产计划和历史批次。已有待取回任务优先按原号查询。确认提交新单会产生实际服务商费用。

## 4. 对账和回退

默认查最近 7 天，超时阈值为 24 小时。没有时间记录的旧版孤立次数预留单列。转发按服务端确认生成成功计次，明确失败释放，未知结果保留预留。成片缺少时长时保留金额待核实。复核标记不改变账目，也不会自动封号或追扣历史差异。

直连对账选择服务商和 Key，使用同一时段上游已结算的任务号单列 UTF-8 CSV 或 TXT，最多 10,000 行、4 MB。文件在浏览器本地解析。共用 Key、退款、跨期回传和旧客户端都可能造成差异。只有任务号及状态可比对，无法单凭差异判定绕过计费。

回退时暂停新单、等待在途任务结束，恢复原程序和对应的适配包、客户端发布策略。保留最新数据库与新增流水。不要直接用旧备份覆盖新账目。
