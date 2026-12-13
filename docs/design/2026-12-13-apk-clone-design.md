# apk-clone 设计文档

日期：2026-12-13

## 意图

在同一部手机上，让任意 Android APK 的分身和原版并排存在、各自独立。做成可重复
使用的工具：给一个 APK 和一个新名字，产出一个装得上去的分身。

## 为什么

手机上多开同类 App 的需求很常见 —— 不同账号、不同配置、想留着原版不动。系统自带
的「应用分身」只在部分机型可用，很多 App 也不支持它，而且副本之间共享数据。

改包名重签是唯一能保证**数据完全隔离**的做法：不同 `applicationId` 就是不同的
Android 沙盒。

## 目标

- 输入 APK + 名字 + 新包名，输出可安装的签名 APK。
- 分身与原版数据、会话、密钥完全隔离。
- 动手前能判断这个 App 会不会因为改包名而起不来。
- 工具本身可审查：改了什么、为什么改，都写在代码和测试里。

## 非目标

- 不做图形界面。命令行脚本足够。
- 不做「绕过」自校验。自校验有正当理由，工具只负责**如实告知**，不负责破解。
- 不接管 App 内更新流程。分身靠重新构建来升级。

## 约束

- **Dart AOT 快照不可编辑。** `libapp.so` 里的字符串改了会破坏快照内部偏移。两侧
  共享的 MethodChannel 名必须保持原样。
- **aapt2 的架构问题。** apktool 自带的 aapt2 是 x86_64，arm64 手机跑不了；发行版
  的 aapt2 太老，读不了新版 framework 的 arsc。唯一可行解是 Google build-tools 的
  aapt2 跑在 qemu-user 下。
- **`$` 开头的资源名在 aapt2 里非法。** 某些 App（含 Flutter 应用）带这种资源，
  必须改名并同步改所有引用。
- **重签后 App 内更新必然失效。** 官方渠道 APK 的包名和签名都与分身不符。

## 方案比较

### 方案 A：改包名 + 重签（已选）

改 `applicationId`，重签。

- 优点：数据完全隔离；所有 App 通用；不受机型限制。
- 代价：自校验 App 会闪退；App 内更新失效；深链接会冲突。

### 方案 B：调用系统自带分身

调系统的「应用分身」API 或引导用户去设置里开。

- 优点：不重签，原 App 更新正常；不触发自校验。
- 代价：只有部分机型支持；很多 App 不允许被分身；两个副本**共享数据**，不满足
  「隔离」这个核心诉求。

### 方案 C：两者都做，按需选

- 优点：覆盖面最广。
- 代价：两套路径都要维护；用户在「要隔离」和「要能用」之间本来就得做选择，工具
  替不了这个决定。

**结论**：选 A 作为主路径，C 的 B 部分以「检测到自校验时建议改用系统分身」的形式
体现，不单独实现系统分身的调用。

## 实现

### 流水线

```
APK → 检测(check_clonable) → 换包名(rename_package) → 改标签(set_label)
    → zipalign → apksigner → 成品 APK
```

### 换包名的分层规则

APK 里有三类东西都写着包名，处理方式不同：

**要改的（身份）**

- `AndroidManifest.xml`：`package`、权限名、intent action、`authorities`、
  `taskAffinity`
- `res/**/*.xml`：`targetPackage` 之类

其中 `pkg:id/xxx` 特别关键：它走 `Resources.getIdentifier()`，这个调用**按清单里的
包名做限定**，所以必须跟着新包名走，否则运行时找不到 view id。

**不要改的（类）**

- **组件的类名**（`pkg.MainActivity`）。类住在 App 的 **namespace** 里，而 namespace
  是不改的 —— 这正是上游 `--side` 构建的做法：`namespace` 恒定，只给
  `applicationId` 加后缀。
  apktool 解包时会把清单里的相对写法（`.MainActivity`）展开成全限定名；照着改，
  清单就指向一个不存在的类，**App 启动即崩，而且构建不报错**（dsh-go 有 36 个组件
  中招）。
  判别靠**元素类型**，不靠命名风格：`activity` / `activity-alias` / `service` /
  `receiver` / `provider` 的 `android:name` 是类；`permission` / `uses-permission` /
  `action` 的 `android:name` 是身份。
- **代码里写死的包名常量**（`pkg.SomeAction`）：源码里的 `const val`，上游同样不改。
  关键是**两边一致** —— 清单里 activity-alias 叫 `pkg.LauncherFrost`，代码里发出去的
  intent 也得叫 `pkg.LauncherFrost`。只改一边，图标切换等功能会静默失灵。
- **MethodChannel 名**（`pkg/channel`）：Dart AOT 快照里也有，native 侧必须保持
  原名。MethodChannel 是进程内字符串，两个 App 同名不冲突。
- **类描述符**（`Lcom/foo/Bar;`）：类名不改，改了会让引用它的代码全部失效。

dex 里只有两类字符串跟着新包名走：**裸包名**和**资源 id 前缀**（`pkg:id/xxx`）。

`tools/check_components.py` 专门查这两条：把清单里的每个组件拿到 dex 里对一遍，
再比一遍代码里对这个组件的称呼。对不上就报错，`clone.sh` 会跑它，构建前拦截。

**编译期会炸的**

- 资源名以 `$` 开头：改名 + 同步改 `public.xml` 和所有引用点。

### 幂等性

新包名常是旧包名的扩展（`pkg` → `pkg.clone`）。朴素的字符串替换在跑第二遍时会
变成 `pkg.clone.clone`。

规则：`old` 只有在**不是**某个已经是新 id 的名字的头部时才匹配。也就是说，
`pkg.clone` 和 `pkg.clone.MainActivity` 里的 `pkg` 都不匹配，而 `pkg.MainActivity`
和 `package="pkg"` 匹配。

这条规则在 XML 和 smali 两边共用同一个 helper，避免两边判定漂移。

### 检测逻辑

`check_clonable.py` 扫 APK 里的静态特征：

- 是否引用了读签名的 API（`getPackageInfo`、`GET_SIGNING_CERTIFICATES`、`SigningInfo`）
- 是否依赖 Google Play（`com.android.vending`）
- 是否带完整性校验的资源（`assets/IntegrityInfo` 之类）
- 原生库里有无 Play 校验

组合出 `ok` / `warn` / `blocked` 三档。这是启发式判断 —— 静态分析无法证明运行时
没有校验，所以 `ok` 不等于「一定能跑起来」。

## 交付形态

GitHub 独立仓库 `Zixuiu/apk-clone`：

```
apk-clone/
├── README.md                  中文说明
├── tools/
│   ├── rename_package.py      换包名
│   ├── check_clonable.py      静态检测
│   └── set_label.py           改图标名
├── scripts/
│   ├── clone.sh               全流程
│   └── setup_toolchain.sh     装依赖（含 arm64 的 qemu 方案）
├── tests/
│   └── test_rewrite.py        回归测试
└── docs/
    └── design/2026-12-13-apk-clone-design.md
```

构建产物（APK、密钥、工具二进制）不入库，由脚本现取现建。

## 已验证

- dsh-go 1.8.2 → `...dsh_app.lianyuan`：成品已装到手机，包名、标签、签名均验证通过。
- dsh-go 1.4.1 → `...dsh_app.clone2`：走本工具脚本的完整流程，197 处改写，
  4 个 `$` 资源改名，产物签名校验通过。
- 12 个单元测试覆盖三层规则和幂等性。

## 留给实现者的

- 安装环节依赖手机的 Shizuku 或 ADB 通道，工具本身不做安装；产物交给用户装。
- 工具针对的是「用户自己拥有、想在同机双开」的 App，不适用于绕过授权。
