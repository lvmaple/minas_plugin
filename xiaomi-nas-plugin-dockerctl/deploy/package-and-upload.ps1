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
$PSNativeCommandUseErrorActionPreference = $false
$PluginDir = Split-Path -Parent $PSScriptRoot
$RepoRoot = Split-Path -Parent $PluginDir
$DeployArgs = @("--select", "dockerctl")
if ($OnlyPack) {
    $DeployArgs += @("--pack-only", (Join-Path $RepoRoot "dockerctl-plugin.zip"))
} else {
    # 仅覆盖显式传入的配置项。
    if ($PSBoundParameters.ContainsKey("NasIp")) { $DeployArgs += "--host=$NasIp" }
    if ($PSBoundParameters.ContainsKey("Uid")) { $DeployArgs += "--uid=$Uid" }
    if ($PSBoundParameters.ContainsKey("User")) { $DeployArgs += "--user=$User" }
    if ($PSBoundParameters.ContainsKey("Channel")) { $DeployArgs += "--channel=$($Channel.ToLowerInvariant())" }
}

$Python = Get-Command python, python3 -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if (-not $Python) { throw "找不到 python 或 python3，请安装 Python 3.10 或更高版本。" }

& $Python.Path -X utf8 (Join-Path $RepoRoot "deploy-plugins.py") @DeployArgs
$ExitCode = $LASTEXITCODE
# -File 入口没有调用行，保留原始退出码。由 PowerShell 调用时让父脚本能捕获失败。
if ($ExitCode -ne 0 -and $MyInvocation.ScriptLineNumber -gt 0) {
    throw "deploy-plugins.py 执行失败（退出码 $ExitCode）"
}
exit $ExitCode
