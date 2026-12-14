<#
.SYNOPSIS
    Create (or update) a Purview DLP policy that blocks sensitive data in prompts and responses
    sent through the TrueFoundry AI Gateway's Purview guardrail.

.DESCRIPTION
    DLP for custom AI apps is created in Security & Compliance PowerShell, not the portal: the
    policy must use EnforcementPlanes "Application" and target the Entra app registration that
    the guardrail authenticates as. Adapted from Microsoft's DLPforCustomAIApps sample.

    Run as a Compliance Administrator (or higher):
        Install-Module ExchangeOnlineManagement -Scope CurrentUser
        ./create-dlp-policy.ps1 -AppId <client-id> [-Mode TestWithNotifications]

    A new policy can take about an hour to apply. Ignore DistributionStatus; check with
    devtools/check_purview.py instead (protection scopes list the app once it is live).
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')]
    [string]$AppId,

    [string]$AppName = "TrueFoundry AI Gateway",

    [ValidateSet("Enable", "TestWithNotifications", "TestWithoutNotifications", "Disable")]
    [string]$Mode = "Enable",

    # Block denies the request; Audit only logs it.
    [ValidateSet("Block", "Audit")]
    [string]$RestrictAction = "Block"
)

$ErrorActionPreference = "Stop"

$DlpPolicyName = "TrueFoundry AI Gateway - Block Sensitive Data"
$DlpRuleName   = "Block sensitive info in TrueFoundry AI Gateway"

# Names must match Purview sensitive information type names in the tenant.
$SensitiveTypes = @(
    @{ Name = "Credit Card Number";                minCount = "1" },
    @{ Name = "U.S. Social Security Number (SSN)"; minCount = "1" }
)

Import-Module ExchangeOnlineManagement -ErrorAction Stop
Connect-IPPSSession

# -Locations takes a JSON array. Wrapped by hand: ConvertTo-Json -AsArray needs PowerShell 7.
$Location = @{
    Workload            = "Applications"
    Location            = $AppId
    LocationDisplayName = $AppName
    LocationSource      = "Entra"
    LocationType        = "Individual"
    Inclusions          = @(@{ Type = "Tenant"; Identity = "All" })
}
$Locations = "[" + ($Location | ConvertTo-Json -Depth 6 -Compress) + "]"

if (-not (Get-DlpCompliancePolicy -Identity $DlpPolicyName -ErrorAction SilentlyContinue)) {
    New-DlpCompliancePolicy -Name $DlpPolicyName `
        -Comment "Blocks sensitive information in prompts and responses through the TrueFoundry AI Gateway." `
        -Locations $Locations -EnforcementPlanes @("Application") -Mode $Mode | Out-Null
    Write-Host "DLP policy created."
}
else {
    Set-DlpCompliancePolicy -Identity $DlpPolicyName -Locations $Locations `
        -EnforcementPlanes @("Application") -Mode $Mode | Out-Null
    Write-Host "DLP policy updated."
}

$ruleParams = @{
    ContentContainsSensitiveInformation = $SensitiveTypes
    RestrictAccess                      = @(
        @{ Setting = "UploadText";   Value = $RestrictAction },
        @{ Setting = "DownloadText"; Value = $RestrictAction }
    )
    ReportSeverityLevel                 = "High"
    Comment                             = "Prompts (UploadText) and responses (DownloadText) with the listed sensitive types."
}

if (-not (Get-DlpComplianceRule -Identity $DlpRuleName -ErrorAction SilentlyContinue)) {
    New-DlpComplianceRule -Name $DlpRuleName -Policy $DlpPolicyName @ruleParams | Out-Null
    Write-Host "DLP rule created."
}
else {
    Set-DlpComplianceRule -Identity $DlpRuleName @ruleParams | Out-Null
    Write-Host "DLP rule updated."
}

Get-DlpCompliancePolicy -Identity $DlpPolicyName | Format-List Name, Mode, EnforcementPlanes, Locations
Get-DlpComplianceRule   -Identity $DlpRuleName   | Format-List Name, Policy, RestrictAccess
