# 🚢 发布指南

1. 在 Windows 上运行 `python -m unittest discover -s tests` 和 `powershell -ExecutionPolicy Bypass -File scripts/build.ps1`，检查运行包能启动。
2. 同步 `VERSION`、`app_settings.py`、README、NEWS、CHANGELOG 和发布说明。区分本地模拟、旧版实测和新版真实高峰验证。
3. 检查待提交内容：不要包含个人设置、日志、姓名、学号、cookie、订单或支付码。检查无误后提交源码并推送。
4. 将 `dist/NEUCourtBooking` 整个文件夹压缩为带版本号的 Windows zip，计算 SHA-256，生成 `SHA256SUMS.txt`。每次重新压缩都要重新计算。
5. 创建对应版本标签和 GitHub Release，上传 zip 与校验文件。预览版本勾选 **pre-release**；检查 README 的下载地址和附件是否对应。

示例构建命令见 [开发说明](开发说明.md)，发布正文可参考 [Release 模板](../.github/RELEASE_TEMPLATE.md)。反馈请使用 Issue，并提醒用户遮盖私人信息。
