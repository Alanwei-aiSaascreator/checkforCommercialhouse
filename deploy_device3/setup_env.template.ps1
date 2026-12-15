# 设备三外部 API 环境变量模板（PowerShell，用户级，不需管理员）
# 先把本文件复制为 setup_env.ps1，填入真实值后再运行：
#   powershell -ExecutionPolicy Bypass -File .\setup_env.ps1
# 环境变量优先级高于 data/config.json。

$vals = @{
    PROXY_URL              = 'http://127.0.0.1:REPLACE_WITH_PROXY_PORT'

    SMARTY_AUTH_ID         = 'REPLACE_WITH_SMARTY_AUTH_ID'
    SMARTY_AUTH_TOKEN      = 'REPLACE_WITH_SMARTY_AUTH_TOKEN'
    SMARTY_DAILY_LIMIT     = '1000000'
    SMARTY_DEMO_KEY        = '21102174564513388'
    SMARTY_DEMO_MINE       = '1'

    DEEPSEEK_API_KEY       = 'REPLACE_WITH_DEEPSEEK_API_KEY'
    DEEPSEEK_BASE_URL      = 'https://cephalon.cloud/user-center/v1'
    DEEPSEEK_VISION_MODEL  = 'deepseek-v4.1-flash'

    OPENCORPORATES_LIMIT   = '5'
    OC_MIN_GAP             = '3'
    OC_READ_TIMEOUT        = '60'
    OC_BREAKER_FAILS       = '8'
    OC_BREAKER_COOLDOWN    = '900'

    HUNTER_API_KEY         = ''
    APOLLO_API_KEY         = ''
    EMAIL_ENRICH_ENABLED   = '1'
    EMAIL_ENRICH_MIN_CONF  = '50'
}

foreach ($k in $vals.Keys) {
    [Environment]::SetEnvironmentVariable($k, [string]$vals[$k], 'User')
    Set-Item -Path "Env:$k" -Value ([string]$vals[$k]) -ErrorAction SilentlyContinue
    Write-Output ("set " + $k)
}
Write-Output "`nDONE. 重新打开 PowerShell / 重启服务后生效。"
