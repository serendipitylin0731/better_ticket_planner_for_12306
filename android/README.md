# Android 个人侧载包

该工程使用 Chaquopy 将 Web UI、12306 适配器和路线规划器打包进 Android APK。WebView 从应用进程内的 `127.0.0.1` 随机端口加载，查询缓存存放在应用私有目录。APK 支持 `arm64-v8a`，最低 API 24。Android 13 及以上需授权通知才能查看后台搜索进度和结果。

## 安装包

当前版本为 1.0.6，Android versionCode 为 40。APK 和 SHA-256 校验文件在主仓库的 Releases 中，使用 Android debug 签名供侧载。[GitHub Releases](https://github.com/serendipitylin0731/better_ticket_planner_for_12306/releases)

## 离线重建

每次改动验证通过后直接递增版本号并打包。小更新递增修订号，较大更新递增次版本号，重大更新递增主版本号。

仓库根目录的 `.android-build` 已准备好 JDK 17、Gradle 8.11.1、Android SDK 34/35 和依赖缓存时，运行：

```bash
scripts/build_android.sh
```

脚本使用 Gradle 离线模式，并直接使用本地 Build Tools 35 的 `aapt2`，不会访问 Google 的 SDK 元数据接口。若换到一台全新的电脑，需要先安装 JDK 17、Android SDK Platform 35、Build Tools 34/35，并在线解析一次 Gradle 与 Chaquopy 依赖。
