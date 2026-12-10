#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$IsccPath = '',
    [string]$PythonPath = ''
)

$ErrorActionPreference = 'Stop'
if (-not $IsccPath) {
    $IsccPath = $env:ISCC
}
if (-not $IsccPath) {
    $compiler = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($compiler) {
        $IsccPath = $compiler.Source
    }
}
if (-not $IsccPath) {
    foreach ($folder in @(${env:ProgramFiles(x86)}, $env:ProgramFiles)) {
        if (-not $folder) { continue }
        foreach ($version in @('Inno Setup 7', 'Inno Setup 6')) {
            $candidate = Join-Path $folder "$version\ISCC.exe"
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                $IsccPath = $candidate
                break
            }
        }
        if ($IsccPath) { break }
    }
}
if (-not $IsccPath -or -not (Test-Path -LiteralPath $IsccPath -PathType Leaf)) {
    throw '找不到 Inno Setup 编译器。请用 -IsccPath 指定 ISCC.exe。'
}
$IsccPath = (Resolve-Path -LiteralPath $IsccPath).Path

if (-not $PythonPath) {
    $venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
        $PythonPath = $venvPython
    } else {
        $PythonPath = 'python'
    }
}

Push-Location -LiteralPath $PSScriptRoot
try {
    $version = & $PythonPath -m tools.package_windows
    if ($LASTEXITCODE -ne 0 -or $version -notmatch '\A[0-9]+\.[0-9]+\.[0-9]+\z') {
        throw '无法准备安装文件。请先运行 build_exe.ps1 构建当前版本。'
    }
    $script = Join-Path $PSScriptRoot 'installer\视频号采集器.iss'
    & $IsccPath "/DAppVersion=$version" $script
    if ($LASTEXITCODE -ne 0) {
        throw "Inno Setup 编译失败（退出码 $LASTEXITCODE）。"
    }
    $output = Join-Path $PSScriptRoot "dist_installer\wechat-channels-downloader-v$version-windows-x64-setup.exe"
    if (-not (Test-Path -LiteralPath $output -PathType Leaf)) {
        throw "未找到生成的安装包 $output"
    }
    Write-Host "安装包已生成 $output"
} finally {
    Pop-Location
}
