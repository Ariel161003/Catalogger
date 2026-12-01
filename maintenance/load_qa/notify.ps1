# Windows toast notification for load-qa. Stays on screen until dismissed; "Open report" opens the report file.
#   powershell -NoProfile -File notify.ps1 -Title "..." -Message "..." -Open "C:\...\load-qa-latest.html"
param(
    [Parameter(Mandatory)][string]$Title,
    [Parameter(Mandatory)][string]$Message,
    [string]$Open = ""
)
$ErrorActionPreference = "Stop"
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null

function Escape-Xml([string]$s) { [System.Security.SecurityElement]::Escape($s) }

$t = Escape-Xml $Title
$m = Escape-Xml $Message
$actions = ""
$launch = ""
if ($Open) {
    $uri = Escape-Xml ([System.Uri]$Open).AbsoluteUri
    $launch = "activationType=`"protocol`" launch=`"$uri`""
    $actions = "<action content=`"Open report`" activationType=`"protocol`" arguments=`"$uri`"/>"
}
$xml = @"
<toast $launch scenario="reminder">
  <visual><binding template="ToastGeneric"><text>$t</text><text>$m</text></binding></visual>
  <actions>$actions<action content="Dismiss" activationType="system" arguments="dismiss"/></actions>
</toast>
"@
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
# Windows PowerShell's own app id, registered on every Windows install, so no setup is needed
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show(
    [Windows.UI.Notifications.ToastNotification]::new($doc))
