# apk-clone

给任意 Android APK 做一份分身，让它和原版**并排装在同一部手机上**，互不干扰。

做法是把 APK 的 `applicationId`（包名）换掉，再用独立密钥重签。Android 允许
不同包名的两个 App 同时存在，各自拥有独立的沙盒 —— 数据、登录态、密钥都不会串。

```bash
scripts/clone.sh --apk app.apk --name "分身版" --id com.example.myclone
```

## 先说清楚它做不到什么

- **原 App 内的「检查更新」会失效。** 官方渠道的 APK 包名和签名都跟分身对不上，
  分身必须靠本工具重新构建安装来升级。
- **有自校验的 App 会闪退。** 很多 App 启动时会读自己的签名证书做比对，Play 商店
  系尤其严格。工具会在动手前用 `tools/check_clonable.py` 检查并给出提示，但这是
  静态启发式判断，不能保证 100% 准确。
- **加固过的 APK 可能解不开。** 壳保护过的 manifest / dex，apktool 可能读不出包名。
- **深链接会冲突。** 原版和分身注册了同一个 scheme 时，点链接会弹选择器。

## 它能做到什么

- 分身与原版**数据完全隔离**（不同 applicationId = 不同沙盒）。
- 分身可以**单独设置图标名称**（`--name`）。
- 换包名的过程可复现、可审查：改了什么、为什么改，都写在代码注释和测试里。

## 怎么用

### 一条命令

```bash
scripts/clone.sh --apk /path/to/app.apk --name "分身版" --id com.example.myclone
```

产物在 `./out/`，已对齐并用本地密钥签好名。

### 先检查能不能分身

```bash
python3 tools/check_clonable.py /path/to/app.apk
```

输出 `ok` / `warn` / `blocked`。`blocked` 表示这 App 有明显的完整性校验，改包名后
大概率起不来 —— 这时候用系统的「应用分身」功能更合适。

## 装依赖

```bash
scripts/setup_toolchain.sh
```

需要 JDK、apktool、`aapt2`、`zipalign`、`apksigner`。脚本会自己装好系统包、把 apktool
2.11.1 和 build-tools r34 下载到 `tools/`，并生成签名用的密钥。

**arm64 机器上的坑**：apktool 自带的 `aapt2` 是 x86_64 二进制，arm64 上跑不起来；
系统 apt 里的 `aapt2` 又太老，认不出 `--no-compile-sdk-metadata`，也读不了新版
framework 的 `arsc`。`setup_toolchain.sh` 的做法是：下载 Google build-tools r34 的
`aapt2`，用 `qemu-user-static` 跑它，再把启动包装器替换进 apktool 的 jar 里
（apktool 调用的是它自带的那个副本，不换掉就还是 `could not exec`）。

跑 amd64 的 aapt2 要先让 apt 能取到 amd64 的包，这里还有两个坑：

- 手机上的 apt 源指向 `ports.ubuntu.com/ubuntu-ports/`，那个目录**没有 amd64 的包**。
  一旦把 amd64 加成外部架构，apt 就会去那里找，然后每个索引都 404。脚本会把原有
  源固定到主机架构，并单独加一个指向 `archive.ubuntu.com` 的 amd64 源。
- 机器上不一定有 `sudo`（Ubuntu 24.04 跑在 proot 里常常没有），而且用户可能就是
  root。脚本统一走一个 `as_root` 辅助函数，两种情况都能跑。

手机网络下载 GitHub 上的文件常常中途断掉，脚本对 apktool 和 build-tools 都做了
重试，并且校验结果是否完整（jar 能打开、zip 能通过 `unzip -t`）才留用。

```bash
# 单独确认工具链是否正常
tools/aapt2 version          # 应输出 Android Asset Packaging Tool (aapt) 2.19-...
```

如果你的路径和默认不同，用环境变量覆盖：

```bash
APK_CLONE_AAPT2=/path/to/aapt2 APK_CLONE_QEMU_PREFIX=/path/to/amd64-root tools/aapt2 version
```

## 工具

| 文件 | 作用 |
|------|------|
| `tools/rename_package.py` | 换包名：清单、资源、dex 里的字符串常量 |
| `tools/check_clonable.py` | 静态检查这 App 有没有自校验 |
| `tools/check_components.py` | 查 manifest 里的组件是否都还能找到对应的类 |
| `tools/set_label.py` | 改桌面图标下的名字 |
| `tools/aapt2` | arm64 上用 qemu 跑 build-tools aapt2 的包装器 |
| `scripts/clone.sh` | 串起全流程：改包名 → 改名 → 对齐 → 签名 |
| `scripts/setup_toolchain.sh` | 装齐依赖（含 arm64 的 qemu 方案） |

## 实现要点

换包名不是简单的全局替换。APK 里有三种东西都写着包名，处理方式各不相同：

**1. 要改的（身份）**

- `AndroidManifest.xml` 里的 `package`、权限名、intent action、`authorities`、
  `taskAffinity`
- `res/**/*.xml` 里的 `targetPackage` 之类

**2. 不要改的（类）**

- **组件的类名**（`pkg.MainActivity`）。类住在 App 的 *namespace* 里，而 namespace 不改 ——
  这正是上游 `--side` 构建的做法：namespace 保持不变，只给 applicationId 加后缀。
  apktool 解包时会把 manifest 里的相对写法（`.MainActivity`）展开成全限定名，改了它，
  manifest 就指向一个不存在的类，**App 启动即崩，而且构建不会报错**。
  `tools/check_components.py` 专门查这一条。
- **代码里写死的包名常量**（`pkg.SomeAction`）。这些是源码里的 `const val`，上游的
  `--side` 构建同样不改。关键是**两边要一致**：manifest 里 activity-alias 叫
  `pkg.LauncherFrost`，代码里发出去的 intent 也得叫 `pkg.LauncherFrost`。改了其中
  一边，图标切换之类的功能就静默失灵。`check_components.py` 查的也是这一条。
- **MethodChannel 名**（`pkg/channel`）。Dart 的 AOT 快照（`libapp.so`）里也有这个
  字符串，改了就破坏快照内部偏移。两边必须一致，所以 native 侧保持原名。
  MethodChannel 是进程内字符串，两个 App 同名不冲突。
- **类描述符**（`Lcom/foo/Bar;`）。类名不改 —— 改了会让所有引用它的代码失效，
  而这本来就没必要。

dex 里只有两类字符串跟着新包名走：**裸包名**（manifest 里也是这么写的）和
**资源 id 前缀**（`pkg:id/xxx`，走 `Resources.getIdentifier()`，按 manifest 包名限定）。

**3. 编译期就会炸的**

- 资源名以 `$` 开头在 aapt2 里非法。有些 App（含 Flutter 应用）会带这种资源，
  apktool 解出来是 `$name__0.xml`。必须改名，并同步改 `public.xml` 和所有引用。

## 测试

```bash
python3 -m pytest tests/ -q
```

覆盖了上面每一类情况，包括幂等性：新包名是旧包名的扩展时（`pkg` → `pkg.clone`），
跑第二遍不能变成 `pkg.clone.clone`。

## 许可

工具代码 MIT。被克隆的 App 归原作者所有。
