# 由各插件的 package-and-upload.ps1 调用，保留入口接收到的显式参数。
param(
    [Parameter(Mandatory)] [string] $PluginId,
    [Parameter(Mandatory)] [string] $PackagePath,
    [Parameter(Mandatory)] [System.Collections.IDictionary] $Options,
    [Parameter(Mandatory)] [bool] $FromParent
)

$ErrorActionPreference = "Stop"
$DeployArgs = @("--select", $PluginId)
if ($Options["OnlyPack"]) {
    $DeployArgs += @("--pack-only", $PackagePath)
} else {
    if ($Options.ContainsKey("NasIp")) { $DeployArgs += "--host=$($Options['NasIp'])" }
    if ($Options.ContainsKey("Uid")) { $DeployArgs += "--uid=$($Options['Uid'])" }
    if ($Options.ContainsKey("User")) { $DeployArgs += "--user=$($Options['User'])" }
    if ($Options.ContainsKey("Channel")) { $DeployArgs += "--channel=$($Options['Channel'].ToLowerInvariant())" }
}

$Python = Get-Command python, python3 -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if (-not $Python) { throw "找不到 python 或 python3，请安装 Python 3.10 或更高版本。" }

$Tool = Join-Path $PSScriptRoot "deploy-plugins.py"
$PSNativeCommandUseErrorActionPreference = $false
try {
    # 5.1 收集 2>&1 时会把 stderr 警告转成错误记录。保留日志，让 Python 退出码决定成败。
    if ($PSVersionTable.PSVersion.Major -eq 5) { $ErrorActionPreference = "Continue" }
    & $Python.Path -X utf8 $Tool @DeployArgs
    $ExitCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = "Stop"
}
if ($ExitCode -ne 0 -and $FromParent) {
    throw "deploy-plugins.py 执行失败（退出码 $ExitCode）"
}
exit $ExitCode
