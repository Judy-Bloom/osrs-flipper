#Requires -Version 5.1
<#
.SYNOPSIS
  Batch Windows.Media.Ocr helper for flipper.ocr.WinRtOcr.

.DESCRIPTION
  Pure local bitmap decode + OCR. Never touches UI, mouse, keyboard, or network.
  Reads a JSON manifest (array of PNG paths) from -ManifestPath, runs the
  user-profile WinRT recognizer (fallback: en-US) sequentially over each file,
  and writes a JSON array of strings (one entry per manifest item, in order)
  to -OutputPath via ConvertTo-Json + Set-Content -Encoding UTF8.
  PowerShell 5.1 writes a UTF-8 BOM; Python reads it with encoding="utf-8-sig".
  On any failure writes a message to stderr and exits nonzero without
  writing (or after deleting) any partial output.
#>
param(
    [Parameter(Mandatory = $true)][string]$ManifestPath,
    [Parameter(Mandatory = $true)][string]$OutputPath
)

$ErrorActionPreference = 'Stop'

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() |
        Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

    function Await-Op($op, $resultType) {
        $method = $asTaskGeneric.MakeGenericMethod($resultType)
        $task = $method.Invoke($null, @($op))
        $task.Wait(-1) | Out-Null
        return $task.Result
    }

    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
    $null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]

    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if (-not $engine) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new("en-US"))
    }
    if (-not $engine) {
        [Console]::Error.WriteLine("flipper-ocr: no Windows OCR recognizer available (user-profile or en-US).")
        exit 2
    }

    $manifestRaw = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8
    # Note: @($raw | ConvertFrom-Json) keeps the JSON array as ONE pipeline
    # object in PS 5.1; assign first, then foreach enumerates its elements.
    $files = $manifestRaw | ConvertFrom-Json

    $results = New-Object 'System.Collections.Generic.List[string]'
    foreach ($path in $files) {
        $file = Await-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync([string]$path)) ([Windows.Storage.StorageFile])
        $stream = Await-Op ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        try {
            $decoder = Await-Op ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await-Op ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            # OCR accepts Bgra8/Grey8; convert anything else (PNGs we write are
            # already Bgra8, so this is normally a no-op).
            $fmt = $bitmap.BitmapPixelFormat
            if ($fmt -ne [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8 -and $fmt -ne [Windows.Graphics.Imaging.BitmapPixelFormat]::Grey8) {
                $bitmap = [Windows.Graphics.Imaging.SoftwareBitmap]::Convert($bitmap, [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8)
            }
            $result = Await-Op ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            $text = ""
            if ($null -ne $result -and $null -ne $result.Text) { $text = [string]$result.Text }
            $results.Add($text)
        } finally {
            try { $stream.Dispose() } catch { }
        }
    }

    # -InputObject forces a real JSON array even for 0/1 element results.
    $json = ConvertTo-Json -InputObject @($results.ToArray()) -Compress
    Set-Content -LiteralPath $OutputPath -Value $json -Encoding UTF8
    exit 0
}
catch {
    $msg = $_.Exception.Message
    $inner = $_.Exception.InnerException
    while ($null -ne $inner) { $msg = $msg + " | " + $inner.Message; $inner = $inner.InnerException }
    [Console]::Error.WriteLine("flipper-ocr: " + $msg)
    exit 1
}
