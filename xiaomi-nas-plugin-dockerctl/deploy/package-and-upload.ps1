# dockerctl 使用统一部署工具。-OnlyPack 仅在本地生成 ZIP。
[CmdletBinding()]
param(
    [string] $NasIp,
    [string] $Uid,
    [string] $User,
    [switch] $OnlyPack,
    [ValidateSet("auto", "ssh", "socat")] [string] $Channel
)

$ErrorActionPreference = "Stop"
$PluginDir = Split-Path -Parent $PSScriptRoot
$RepoRoot = Split-Path -Parent $PluginDir
# 入口通过 -File 执行时调用行号为 0，父脚本调用时为正数。
& (Join-Path $RepoRoot "deploy-plugin-common.ps1") -PluginId "dockerctl" `
    -PackagePath (Join-Path $RepoRoot "dockerctl-plugin.zip") `
    -Options $PSBoundParameters -FromParent ($MyInvocation.ScriptLineNumber -gt 0)
exit $LASTEXITCODE
