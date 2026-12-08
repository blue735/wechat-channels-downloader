# 微信视频号采集器 V1

微信视频号采集器是一个 Windows 桌面工具。开启监听后，它会在列表中显示本机微信中新播放的视频号作品，支持搜索、筛选和批量保存为 MP4。请仅保存你自己的作品或已获授权的内容。

## 下载绿色版

在 V1 发布页的 **Assets** 下载 Windows x64 绿色版 ZIP。 [查看 V1 发布](https://github.com/blue735/wechat-channels-downloader/releases/tag/v1)

将压缩包完整解压到可写目录，双击 `视频号采集器.exe`。绿色版自带运行环境，请把 `_internal/` 与 EXE 放在同一目录。

适用环境为 Windows x64 和微信桌面客户端。V1 的适配基准是微信 `4.2.1.11`，其他客户端版本的采集效果以实际运行结果为准。

## 保存第一个视频

1. 打开并登录微信桌面客户端。
2. 打开采集器，点「开始监听」，等首次扫描完成。
3. 在微信里播放要保存的视频号作品。
4. 在采集器的列表里选中作品，点「下载选中」。可多选后一次提交到下载队列。

首次扫描会把已有作品记录为基线，随后新发现的作品才会自动加入列表。需要查看基线中的作品时，可在列表右键菜单选择「导入启动前的历史记录」。

| 默认位置 | 内容 |
|---|---|
| `downloads/` | 下载完成的 MP4 文件 |
| `data/index.db` | 作品索引和下载记录 |
| `data/config.json` | 保存位置、监听和界面设置 |
| `data/covers/` | 封面缩略图缓存 |

可以在「设置」中更改输出目录。要查看已保存的文件，也可以点「打开输出目录」。

## 常见问题

- **列表暂时为空**。确认顶部显示「监听中」，等首次扫描结束后再在微信里播放一个作品。
- **作品显示「已过期」**。保持监听，在微信里重新播放该作品以刷新下载地址。
- **标题或作者缺失**。部分作品的元数据需要后台补充，暂时缺失时界面会使用占位名称。

## 从源码运行

使用带 Tkinter 的 Windows x64 Python 3.12，在项目目录运行以下命令。安装 Pillow 后可在详情区显示封面。

```powershell
python app.py
```

## 测试与打包

测试使用合成数据。下载与封面用例通过本机回环 HTTP 服务验证。

```powershell
python -m unittest discover -s tests
```

构建绿色目录版时，在项目目录安装打包依赖并运行构建脚本。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\build_exe.ps1
```

构建产物位于 `dist/视频号采集器/`。分发时需要一并保留主程序和 `_internal/` 运行目录。

## 代码结构

| 路径 | 职责 |
|---|---|
| `app.py`、`wechat_dl/gui.py` | 桌面程序入口和界面 |
| `wechat_dl/scanner.py`、`wechat_dl/compat.json` | 作品发现和兼容规则 |
| `wechat_dl/tasks.py`、`wechat_dl/grab.py` | 下载调度和 MP4 校验 |
| `wechat_dl/store.py` | 本地作品索引、去重和状态管理 |
| `tests/` | 解析、下载、存储和界面辅助模块测试 |
| `build_exe.ps1`、`tools/make_icon.py` | 绿色版构建和图标生成 |

## 许可证

项目自有代码以 [MIT 许可证](LICENSE) 发布。第三方组件适用各自的许可证，绿色版随包附有运行组件的许可声明。
