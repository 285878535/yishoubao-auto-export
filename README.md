# yishoubao-auto-export
Windows transaction export tool with configurable polling interval

## v2.1 检查更新

右上角“更新设置”中配置 GitHub Fine-grained personal access token：仅选择本仓库，Repository permissions → Actions: Read-only（Metadata 为默认只读）。令牌只保存在 Windows 凭据管理器，不写入程序、配置、日志或上传银行数据，可通过“删除授权”移除。

保存后会检查更新；以后每次启动自动检查一次，也可点击“检查更新”。检查本仓库 main 分支 push 触发的成功构建，仅提示仍有未过期 EXE 产物的新构建。下载页面需要在浏览器登录 GitHub，在 Artifacts 下载 YiShouBao-Windows-x64。停止监测并退出旧程序后运行新 EXE，原有本机配置和登录资料保留。不会自动安装或重启；Windows 安全拦截仍须单独处理。未配置授权不影响交易监测。
