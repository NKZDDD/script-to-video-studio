# 宝塔 Git 部署与迁移

Studio 和批量客户端共用这套账号服务。服务器拉取 `deploy-server`，根目录包含 `studio_auth/`、`relay_runtime/`、依赖清单、部署模板和校验清单。用 `git rev-parse HEAD` 查看部署提交，`cat SOURCE_REVISION` 查看对应的 Studio 源码提交。推送分支不会自动切换线上版本。

## 新服务器拉取代码

在宝塔 root 终端执行。先配置仓库只读访问权限，避免将令牌写进命令或仓库地址。使用 SSH 部署密钥时可将下方地址换成 `git@github.com:NKZDDD/script-to-video-studio.git`。单分支克隆只控制下载范围，仓库读取权限覆盖整个仓库。

使用站点公开目录之外的**新目录**。已有压缩包安装目录请保留，另选空路径拉取。示例使用 Python 3.11 及以上版本，系统需要 Git、systemd、venv 和 pip。

```bash
git clone --single-branch --branch deploy-server https://github.com/NKZDDD/script-to-video-studio.git /www/server/respect-studio-auth &&
cd /www/server/respect-studio-auth && sha256sum -c SHA256SUMS --quiet
```

校验成功后，按实际情况选择下面一种操作。旧文档中的压缩包解压步骤可跳过。

### 全新空站

仅在没有旧账号、数据和同名服务的新机器上执行。安装脚本会初始化数据库、写入 systemd 单元并启动服务和清理定时器。

```bash
cd /www/server/respect-studio-auth &&
bash deploy/install.sh python3.11 &&
curl --retry 8 --retry-connrefused --retry-delay 2 -fsS http://127.0.0.1:8781/health
```

按 [README](README.md) 创建管理员，配置宝塔域名、HTTPS 证书及到 `127.0.0.1:8781` 的反向代理。只公开代理端口。

### 迁移旧站或将压缩包安装切到 Git

1. 先核对旧机实际工作目录、`STUDIO_AUTH_DB`、systemd 自定义配置、站点反向代理和证书。以下命令按默认数据库 `data/auth.sqlite3` 编写。自定义路径需同步调整主服务、清理服务和可写目录。保留原目录和一份独立备份。
2. 新目录先准备依赖。暂不执行首次安装脚本，暂不切换流量。

```bash
cd /www/server/respect-studio-auth &&
python3.11 -m venv .venv &&
.venv/bin/python -m pip install -r requirements.txt
```

3. 旧机暂停提交，等在途任务结束，停止写入及定时清理。确认没有额外的写库进程。

```bash
systemctl stop respect-studio-auth-prune.timer respect-studio-auth-prune.service respect-studio-auth.service
```

4. 将停服后的完整 `data/` 安全复制到新目录，保留 SQLite 主库、存在的 WAL/SHM 和 `relay-jobs/`。另行复制原有的 `deploy/runtime.env`、其他环境配置和自定义单元。核对归档配置，尤其是 `RESPECT_ARCHIVE_SSEC_HEX` 必须保持原值。不要复制旧虚拟环境。旧、新实例不能各自写一份库，也不要通过共享盘共写 SQLite。
5. 下方命令仅适用于**使用默认路径及标准单元**的站点。先确认新机数据库、配置与备份一致。已有自定义 systemd 单元的站点请合并路径和配置，保留原有定制。以下命令会启用新机服务。

```bash
(
  set -eu
  cd /www/server/respect-studio-auth
  test -s data/auth.sqlite3
  sha256sum -c SHA256SUMS --quiet
  getent passwd studioauth >/dev/null || useradd --system --user-group --home-dir "$PWD/data" --shell /usr/sbin/nologin studioauth
  test "$(id -u studioauth)" -ne 0
  chown -R studioauth:studioauth data
  chmod 700 data
  if test -f deploy/runtime.env; then
    chown root:root deploy/runtime.env
    chmod 600 deploy/runtime.env
  fi
  for unit in respect-studio-auth.service respect-studio-auth-prune.service respect-studio-auth-prune.timer; do
    sed "s|@APP_DIR@|$PWD|g" "deploy/$unit" > "/etc/systemd/system/$unit"
  done
  systemctl daemon-reload
  systemctl enable --now respect-studio-auth.service
  curl --retry 8 --retry-connrefused --retry-delay 2 -fsS http://127.0.0.1:8781/health
  systemctl enable --now respect-studio-auth-prune.timer
)
```

6. 核对健康检查的 `ok` 和版本，再检查管理员登录、账号数、余额、Key 库、已发布适配包、客户端版本和历史任务。测试两个客户端登录后再切换 HTTPS 反代或 DNS。旧域名仍有客户端使用时，代理到同一套服务。防止旧主机重启后自动恢复写入。保留回退所需的备份。

## 后续更新

先检查工作区、差异和本次升级说明。以下命令假设该目录已经是 `deploy-server` 的 Git 工作区。

```bash
cd /www/server/respect-studio-auth &&
git status --short --branch &&
git fetch origin &&
git diff --stat HEAD origin/deploy-server &&
git rev-parse HEAD
```

记录旧提交，确认本地没有需要保留的代码改动、没有本地独立提交。若服务单元有变化，先准备好定制配置的合并方案。暂停提交、排空任务，按上面的停止命令停服并完成数据和配置备份。然后更新。不要执行 `git clean`，特别是会清除忽略文件的选项。

```bash
cd /www/server/respect-studio-auth &&
test "$(git branch --show-current)" = deploy-server &&
git merge --ff-only origin/deploy-server &&
test "$(git rev-parse HEAD)" = "$(git rev-parse origin/deploy-server)" &&
sha256sum -c SHA256SUMS --quiet &&
.venv/bin/python -m pip install -r requirements.txt
```

如单元有变化，更新 `/etc/systemd/system/` 对应文件并执行 `systemctl daemon-reload`。校验和依赖安装都成功后启动。

```bash
systemctl start respect-studio-auth.service &&
curl --retry 8 --retry-connrefused --retry-delay 2 -fsS http://127.0.0.1:8781/health &&
systemctl start respect-studio-auth-prune.timer
```

失败时保持入口暂停，查看 `journalctl -u respect-studio-auth -n 100 --no-pager`。回退时在单独目录检出已记录的旧提交，恢复配套依赖和单元。确认数据库结构兼容性。若已产生新账单或任务，先对账再决定数据恢复方式，避免直接覆盖新数据。

## 维护者生成部署分支

在 Studio 源码仓库的 `v34-cinematic` 分支运行。先提交并测试本次源码，确认本地分支包含远端最新改动。以下命令以 Windows 为例。

```powershell
git fetch origin
py -3 tools/prepare_server_branch.py
git log -1 --stat deploy-server
git push --atomic origin v34-cinematic deploy-server
```

脚本从当前 `HEAD` 调用原升级包构建器，使用独立索引生成本地部署提交，只接续部署历史。检查每一步成功后再继续。遇到分叉或远端拒绝推送时，先核对提交，避免强推。服务端源码和运行模块随分支更新。数据库、私有配置、R2 对象、客户端 EXE、后台适配包发布操作均单独管理。
