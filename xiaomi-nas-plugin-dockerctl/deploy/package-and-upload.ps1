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

python -X utf8 (Join-Path $RepoRoot "deploy-plugins.py") @DeployArgs
exit $LASTEXITCODE
