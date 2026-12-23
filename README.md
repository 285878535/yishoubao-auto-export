# 易收宝 Windows 自动导出

v2.2 启动时和点击检查更新时查询 Gitee 发行版。确认下载后校验 SHA-256，保存到用户 Downloads 目录。导出完成后退出旧程序，双击新版。无需 GitHub 令牌。

main 构建通过后，发布步骤使用仓库密钥 GITEE_TOKEN 上传 EXE，版本末段为构建号。
