#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$InstallerPath,
    [Parameter(Mandatory)] [string]$Version
)

$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') {
    throw '安装测试需要一次性的 GitHub Actions Windows 运行器。'
}
$setup = (Resolve-Path -LiteralPath $InstallerPath).Path
$registry = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{5C1E9B7A-3D2F-4A68-8F1C-B0E4A7D95C31}_is1'
if (Test-Path -LiteralPath $registry) {
    throw '测试用户已有安装记录。'
}
$root = Join-Path $env:RUNNER_TEMP ('wxchannels-installer-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $root | Out-Null
$installDir = Join-Path $root '自定义安装目录'
$app = Join-Path $installDir '视频号采集器.exe'
$uninstaller = Join-Path $installDir 'unins000.exe'

function Invoke-Installer {
    param([string]$FilePath, [string]$Label, [string[]]$Extra = @())

    $log = Join-Path $root "$Label.log"
    $arguments = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/LOG="' + $log + '"')) + $Extra
    $process = Start-Process -FilePath $FilePath -ArgumentList $arguments -WindowStyle Hidden -PassThru -Wait
    if ($process.ExitCode -ne 0) {
        if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Tail 45 | Write-Host }
        throw "$Label 失败（退出码 $($process.ExitCode)）。"
    }
}

Invoke-Installer -FilePath $setup -Label 'first-install' -Extra @('/SP-', ('/DIR="' + $installDir + '"'))
if (-not (Test-Path -LiteralPath $app -PathType Leaf) -or -not (Test-Path -LiteralPath $uninstaller -PathType Leaf)) {
    throw '安装目录缺少主程序或卸载入口。'
}
$record = Get-ItemProperty -LiteralPath $registry
if ($record.DisplayVersion -ne $Version -or $record.InstallLocation.TrimEnd('\') -ne $installDir) {
    throw 'Windows 显示版本或安装路径不正确。'
}
$startMenu = [Environment]::GetFolderPath('Programs')
$shortcut = Join-Path $startMenu '视频号采集器\视频号采集器.lnk'
if (-not (Test-Path -LiteralPath $shortcut -PathType Leaf)) {
    throw '找不到开始菜单快捷方式。'
}
if (-not (Test-Path -LiteralPath (Join-Path $installDir 'third-party-licenses\Python-LICENSE.txt') -PathType Leaf)) {
    throw '安装目录缺少运行组件许可证。'
}

$fixtures = @{
    'data\config.json' = '{"folder":"fixture"}'
    'data\index.db' = 'fixture-library'
    'downloads\fixture.mp4' = 'fixture-video'
}
foreach ($entry in $fixtures.GetEnumerator()) {
    $path = Join-Path $installDir $entry.Key
    New-Item -ItemType Directory -Path (Split-Path -Parent $path) -Force | Out-Null
    [IO.File]::WriteAllText($path, $entry.Value)
}

function Assert-UserFiles {
    foreach ($entry in $fixtures.GetEnumerator()) {
        $path = Join-Path $installDir $entry.Key
        if ([IO.File]::ReadAllText($path) -ne $entry.Value) {
            throw "用户文件内容发生变化 $($entry.Key)"
        }
    }
}

$expectedLength = (Get-Item -LiteralPath $app).Length
[IO.File]::WriteAllText($app, 'previous-build-fixture')
Invoke-Installer -FilePath $setup -Label 'upgrade' -Extra @('/SP-')
if ((Get-Item -LiteralPath $app).Length -ne $expectedLength) {
    throw '覆盖安装没有更新原目录中的主程序。'
}
Assert-UserFiles

Invoke-Installer -FilePath $uninstaller -Label 'uninstall'
if ((Test-Path -LiteralPath $app) -or (Test-Path -LiteralPath $shortcut) -or (Test-Path -LiteralPath $registry)) {
    throw '卸载后仍有程序、快捷方式或卸载注册项。'
}
Assert-UserFiles
Write-Host '首次安装、覆盖安装、卸载和用户文件保留均已验证。'
