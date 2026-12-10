#Requires -Version 5.1
<#
.SYNOPSIS
    把「视频号采集器」打包成 --onedir 绿色目录（PyInstaller）。

.DESCRIPTION
    产物是一个可携带的 Windows 目录。
        dist\视频号采集器\视频号采集器.exe     ← 双击这个启动
        dist\视频号采集器\_internal\...        ← 运行时依赖，必须和 exe 放在一起
    分发时把整个「dist\视频号采集器\」目录一起复制，目标电脑不需要安装 Python。
    安装 requirements-dev.txt 中的依赖后，本脚本会从项目的 .venv 或 PATH 查找 PyInstaller。

.PARAMETER PyInstallerPath
    可选，显式指定 PyInstaller 可执行文件路径。

.EXAMPLE
    .\build_exe.ps1
#>
[CmdletBinding()]
param(
    [string]$PyInstallerPath = ''
)

$ErrorActionPreference = 'Stop'

# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
function Exit-WithError {
    param([string]$Message)
    Write-Host ''
    Write-Host ('[错误] ' + $Message) -ForegroundColor Red
    Write-Host ''
    exit 1
}

# ---------------------------------------------------------------------------
# 0) 定位项目根目录：以本脚本所在目录为准，从任何位置调用都行
# ---------------------------------------------------------------------------
$Root = $PSScriptRoot
if (-not $Root) {
    $Root = Split-Path -Parent $MyInvocation.MyCommand.Path
}
if (-not $Root) {
    $Root = (Get-Location).Path
}
Set-Location -LiteralPath $Root

$AppPy      = Join-Path $Root 'app.py'
$CompatJson = Join-Path $Root 'wechat_dl\compat.json'
$IconPath   = Join-Path $Root 'app.ico'
$DistDir    = Join-Path $Root 'dist'
$WorkDir    = Join-Path $Root 'build'
$ExeName    = '视频号采集器'
$AppDir     = Join-Path $DistDir $ExeName
$ExePath    = Join-Path $AppDir ($ExeName + '.exe')

Write-Host '=============================================='
Write-Host ' 视频号采集器 - 打包绿色目录（--onedir）'
Write-Host (' 项目目录：' + $Root)
Write-Host '=============================================='
Write-Host ''

# ---------------------------------------------------------------------------
# 1) 查找并检查 PyInstaller
# ---------------------------------------------------------------------------
if (-not $PyInstallerPath) {
    $LocalPyInstaller = Join-Path $Root '.venv\Scripts\pyinstaller.exe'
    if (Test-Path -LiteralPath $LocalPyInstaller -PathType Leaf) {
        $PyInstallerPath = $LocalPyInstaller
    }
    else {
        $PyInstallerCommand = Get-Command -Name 'pyinstaller' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($PyInstallerCommand) {
            $PyInstallerPath = $PyInstallerCommand.Source
        }
    }
}
if (-not $PyInstallerPath -or -not (Test-Path -LiteralPath $PyInstallerPath -PathType Leaf)) {
    Exit-WithError '未找到 PyInstaller。请按 README 安装打包依赖，或通过 -PyInstallerPath 指定可执行文件。'
}
$PyInstallerPath = (Resolve-Path -LiteralPath $PyInstallerPath).Path

# ---------------------------------------------------------------------------
# 2) 检查程序入口与要随包带上的字段规则
# ---------------------------------------------------------------------------
if (-not (Test-Path -LiteralPath $AppPy -PathType Leaf)) {
    Exit-WithError ('未找到程序入口 app.py：' + $AppPy + "`r`n" + '请确认 app.py 与 wechat_dl 目录都在项目根目录，再重新打包。')
}
if (-not (Test-Path -LiteralPath $CompatJson -PathType Leaf)) {
    Exit-WithError ('未找到字段规则文件：' + $CompatJson + "`r`n" + '该文件必须随包带上（--add-data），否则打包出的程序只能用内置默认规则。')
}

# ---------------------------------------------------------------------------
# 3) 图标：app.ico 由 tools\make_icon.py 生成；缺失时给出提示并跳过 --icon
# ---------------------------------------------------------------------------
$HasIcon = Test-Path -LiteralPath $IconPath -PathType Leaf
if ($HasIcon) {
    Write-Host ('使用图标：' + $IconPath)
}
else {
    Write-Host '[提示] 未找到 app.ico，本次构建不带图标（不影响运行）。' -ForegroundColor Yellow
    Write-Host '       可先运行下面的命令生成图标，再重新打包：' -ForegroundColor Yellow
    Write-Host '       python tools\make_icon.py' -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# 4) 准备输出目录
# ---------------------------------------------------------------------------
foreach ($dir in @($DistDir, $WorkDir)) {
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
}

# ---------------------------------------------------------------------------
# 5) 组装 PyInstaller 参数（等价于文档里给出的那条命令）
#    --windowed        : 窗口程序，双击不弹黑框
#    --onedir          : 产物为目录（不是单文件），启动快、内存省
#    --distpath        : 产物放 dist\
#    --workpath        : 中间文件放 build\
#    --specpath        : .spec 文件也放 build\（不污染项目根目录）
#    --add-data        : 字段规则外置文件（抗微信更新），必须随包
#    --hidden-import   : Pillow 的 tkinter 适配模块，PyInstaller 静态分析看不到
#    --collect-submodules PIL : 封面缩略图要用 Pillow，整个子模块收进来
# ---------------------------------------------------------------------------
$PyiArgs = @(
    '--noconfirm',
    '--windowed',
    '--uac-admin',
    '--onedir',
    '--name', $ExeName
)
if ($HasIcon) {
    # 绝对路径：--specpath 指向 build 后，相对路径会被按 spec 目录解析
    $PyiArgs += @('--icon', $IconPath)
}
$PyiArgs += @(
    '--distpath', (Join-Path $Root 'dist'),
    '--workpath', (Join-Path $Root 'build'),
    '--specpath', (Join-Path $Root 'build'),
    '--add-data', ($CompatJson + ';wechat_dl')
)
if ($HasIcon) {
    # 让窗口左上角图标在打包后也能显示（gui 会查 _MEIPASS）
    $PyiArgs += @('--add-data', ($IconPath + ';.'))
}
$PyiArgs += @(
    '--hidden-import', 'PIL._tkinter_finder',
    '--hidden-import', 'wechat_dl.tray',
    '--hidden-import', 'wechat_dl.updater',
    '--hidden-import', 'wechat_dl.rules_update',
    '--hidden-import', 'wechat_dl.health',
    '--hidden-import', 'wechat_dl.winver',
    '--collect-submodules', 'PIL',
    $AppPy
)

# ---------------------------------------------------------------------------
# 6) 开始构建
# ---------------------------------------------------------------------------
Write-Host ''
Write-Host ('PyInstaller：' + $PyInstallerPath)
Write-Host ('入口文件  ：' + $AppPy)
Write-Host ('输出目录  ：' + $AppDir)
Write-Host ('命令参数  ：' + ($PyiArgs -join ' '))
Write-Host ''
Write-Host '[1/2] 正在构建，请稍候（首次约 1~3 分钟）...'
Write-Host ''

$stopwatch = [System.Diagnostics.Stopwatch]::StartNew()

# --- 保护用户数据：PyInstaller 会清空输出目录，构建前把 data/ 与 downloads/ 挪走 ---
$DataBackup = Join-Path $env:TEMP ('wechat_dl_build_data_' + [guid]::NewGuid().ToString('N'))
$SavedItems = @()
foreach ($name in @('data', 'downloads')) {
    $src = Join-Path $AppDir $name
    if (Test-Path -LiteralPath $src) {
        New-Item -ItemType Directory -Force -Path $DataBackup | Out-Null
        $dst = Join-Path $DataBackup $name
        Move-Item -LiteralPath $src -Destination $dst -Force
        $SavedItems += $name
        Write-Host ('已暂存 ' + $name + '\（构建后自动恢复）')
    }
}

& $PyInstallerPath @PyiArgs
$exitCode = $LASTEXITCODE
$stopwatch.Stop()

# 恢复构建前暂存的用户数据（data/、downloads/）
foreach ($name in $SavedItems) {
    $from = Join-Path $DataBackup $name
    $to = Join-Path $AppDir $name
    if (Test-Path -LiteralPath $from) {
        New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
        if (Test-Path -LiteralPath $to) {
            Remove-Item -LiteralPath $to -Recurse -Force -ErrorAction SilentlyContinue
        }
        Move-Item -LiteralPath $from -Destination $to -Force
        Write-Host ('已恢复 ' + $name + '\')
    }
}
if (Test-Path -LiteralPath $DataBackup) {
    Remove-Item -LiteralPath $DataBackup -Recurse -Force -ErrorAction SilentlyContinue
}

if ($exitCode -ne 0) {
    Exit-WithError ('PyInstaller 构建失败（退出码 ' + $exitCode + '）。' + "`r`n" +
        '常见原因：源码有语法错误、缺少模块、文件被杀毒软件占用。' + "`r`n" +
        '请往上翻看 PyInstaller 的报错输出；也可以先用源码方式自检：' + "`r`n" +
        '    .venv\Scripts\python.exe app.py --selftest')
}

if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
    Exit-WithError ('构建命令结束了，但没有找到产物：' + $ExePath + "`r`n" +
        '请检查上面的 PyInstaller 输出是否提示了错误，以及 dist 目录里实际生成了什么。')
}

# ---------------------------------------------------------------------------
# 7) 统计产物大小并打印结果
# ---------------------------------------------------------------------------
$files = @(Get-ChildItem -LiteralPath $AppDir -Recurse -File -ErrorAction SilentlyContinue)
$totalBytes = 0
foreach ($f in $files) {
    $totalBytes = $totalBytes + $f.Length
}
$dirMb = [math]::Round($totalBytes / 1MB, 1)
$exeMb = [math]::Round((Get-Item -LiteralPath $ExePath).Length / 1MB, 1)
$elapsed = [math]::Round($stopwatch.Elapsed.TotalSeconds, 1)

Write-Host ''
Write-Host '[2/2] 构建完成' -ForegroundColor Green
Write-Host ('      启动程序：' + $ExePath) -ForegroundColor Green
Write-Host ('      程序目录：' + $AppDir) -ForegroundColor Green
Write-Host ('      目录大小：' + $dirMb + ' MB（共 ' + $files.Count + ' 个文件，其中 exe ' + $exeMb + ' MB）') -ForegroundColor Green
Write-Host ('      耗时    ：' + $elapsed + ' 秒') -ForegroundColor Green
Write-Host ''
Write-Host '启动绿色版时，请将 exe 和 _internal\ 保留在同一目录。'
Write-Host ''

exit 0
