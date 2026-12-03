# Bootstrap only: platform selection, download, and argument forwarding belong
# to the signed installer bundle. GitHub HTTPS is the initial trust anchor.
$ErrorActionPreference = 'Stop'

$Arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
if ($Arch -ne [System.Runtime.InteropServices.Architecture]::X64) {
  [Console]::Error.WriteLine("LedgerMind supports Windows x86_64 only (detected $Arch)")
  exit 3
}

$Asset = "ledgermind-installer-windows-x86_64.zip"
$BaseUrl = if ($env:LEDGERMIND_RELEASE_BASE_URL) { $env:LEDGERMIND_RELEASE_BASE_URL } else { "https://github.com/sl4m3/ledgermind/releases/latest/download" }
$TmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("ledgermind-setup-" + [System.Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $TmpRoot | Out-Null

try {
  try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
  } catch {
  }

  $ArchivePath = Join-Path $TmpRoot $Asset
  Write-Host "LedgerMind Setup"
  Write-Host "  Downloading Windows installer..."
  Invoke-WebRequest -UseBasicParsing -Uri "$BaseUrl/$Asset" -OutFile $ArchivePath

  $ExtractDir = Join-Path $TmpRoot "installer"
  Expand-Archive -LiteralPath $ArchivePath -DestinationPath $ExtractDir -Force

  $env:LEDGERMIND_RELEASE_BASE_URL = $BaseUrl
  $Launcher = Join-Path $ExtractDir "ledgermind-installer.cmd"
  if (-not (Test-Path -LiteralPath $Launcher)) {
    throw "Bundled installer entrypoint missing: $Launcher"
  }
  & $Launcher @args
  exit $LASTEXITCODE
} finally {
  Remove-Item -Recurse -Force -ErrorAction SilentlyContinue -LiteralPath $TmpRoot
}
