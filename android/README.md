# Android 个人侧载包

该工程将现有铁路行程规划 Web UI 和 Python 后端一起打入单个 Android APK。WebView 从应用进程内的 `127.0.0.1` 随机端口加载页面；APK 仅包含 `arm64-v8a`，最低 API 24，并内置按 CC BY 4.0 发布的社区 GTFS 精简保底包供在线规划辅助使用（来源见包内 `SOURCE_AND_LICENSE.txt`）。应用每次启动或从后台重新进入前台时都会在后台尝试更新静态数据；更新失败时继续使用内置或上次成功的数据。辅助候选按用户选择的乘车日期读取 GTFS 日历；行程结果以 12306 查询或已缓存的实际车次为依据，不提供纯静态离线规划。用户在应用可见时发起实时规划后，可由 `dataSync` 前台服务维持后台查询；进行中的通知显示 24 小时制预计完成钟点，结束时同一通知更新为成功方案数或失败原因。Android 13 及以上需要用户允许通知权限。

## 已生成文件

- `../dist/ticket-plan-hyperos-arm64-v1.0.5-debug.apk`
- `../dist/ticket-plan-hyperos-arm64-v1.0.5-debug.apk.sha256`

该包使用 Android 标准 debug 签名，仅用于个人手机侧载。若以后需要公开发布，应改用长期保存的 release 密钥并提高版本号。

## 离线重建

每次改动验证通过后直接递增版本号并打包。小更新递增修订号，较大更新递增次版本号，重大更新递增主版本号。

仓库根目录的 `.android-build` 已准备好 JDK 17、Gradle 8.11.1、Android SDK 34/35 和依赖缓存时，运行：

```bash
scripts/build_android.sh
```

脚本使用 Gradle 离线模式，并直接使用本地 Build Tools 35 的 `aapt2`，不会访问 Google 的 SDK 元数据接口。若换到一台全新的电脑，需要先安装 JDK 17、Android SDK Platform 35、Build Tools 34/35，并在线解析一次 Gradle 与 Chaquopy 依赖。
