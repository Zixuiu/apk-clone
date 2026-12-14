# 给 AI 的操作说明

这个仓库做一件事：把手机上的某个 App 打包成一个分身，能和原版并排装在同一部手机上。

用户会怎么说话，你就把他的话翻译成一条命令。

## 用户说「把 X 做成分身」

```bash
scripts/make_clone.sh --name "X"
```

`--name` 是**图标下面显示的那个名字**，不是包名。用户说「把夸克做个分身」就传「夸克」。

找不到时它会列出设备上所有能读到的 APK，照着名字再问一次用户。

## 用户说「把 com.foo.bar 做成分身」

```bash
scripts/make_clone.sh --package com.foo.bar
```

## 用户给了一个 APK 文件

```bash
scripts/make_clone.sh --apk /path/to/app.apk
```

## 用户想自己定图标名字

```bash
scripts/make_clone.sh --name "夸克" --label "夸克分身"
```

## 第一次用这个仓库

先装依赖（apktool、aapt2、签名工具）：

```bash
scripts/setup_toolchain.sh
```

这一步在 arm64 手机上要下载 build-tools，跑几分钟。它会装好一切，并且可以重复运行。

## 做完之后

命令会自己打印结果：

```
    分身安装包: /sdcard/Download/apk-clone/xxx.apk
    图标名称:   XXX分身
    包名:       xxx.clone
    大小:       28260134 字节

    装法: 用手机的文件管理器打开上面这个文件，点「安装」。
```

**把「分身安装包」那一行告诉用户**，让他知道去哪儿点安装。产物在 `/sdcard/Download/apk-clone/`，手机上打开就能装。

## 装不上的时候

工具会先检查这个 App 能不能分身。三种情况会直接拒绝：

**加壳的 App** —— 真实代码是加密的，运行时才解开，而且解壳前会检查签名。重新签名过的分身一定起不来。这种情况告诉用户「这个 App 加了壳，做不了分身」，不要反复重试。

**有自校验的 App** —— 启动时读自己的签名证书比对。Play 商店系的 App 多半如此。

**资源被打平的 App** —— 资源文件全被放在 APK 根目录而不是 `res/` 下。这样就分不清哪个文件是布局、哪个是动画，没法重新编译。这种情况告诉用户「这个 App 的资源被打包过，做不了分身」。

这几种情况下，用手机系统自带的「应用分身」功能更合适。

## 想看看设备上有哪些 App

```bash
python3 tools/find_apk.py --list
```

输出每行是：路径、包名、图标名、版本号。

## 其它

```bash
python3 tools/check_clonable.py app.apk     # 能不能分身
python3 tools/rename_package.py --help      # 只换包名
scripts/clone.sh --help                      # 底层命令，自己指定包名
python3 -m pytest tests/ -q                 # 测试
```

## 注意

- **产物目录是 `/sdcard/Download/apk-clone/`**，不是仓库里的 `out/`。手机上要能点到才能装。
- **分身用的是本地自签密钥**（`~/.dsh/apk-clone/clone.jks`），跟官方签名不同。所以分身里的「检查更新」装不了官方新版，升级分身要重新跑一次本工具。
- **换包名只改身份，不改类名。** App 的类住在它自己的 namespace 里，那个 namespace 不动 —— 上游的 `--side` 构建也是这么做的。改了类名，manifest 就指向不存在的类，App 启动即崩，而且构建不会报错。`tools/check_components.py` 专门查这一条。
- **不要手改 `tools/` 里的规则去「让它能装」。** 那些规则是有依据的；改错了会做出一个装得上但一启动就崩的分身。
