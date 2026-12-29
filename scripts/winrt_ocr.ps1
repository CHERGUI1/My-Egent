# Offline Windows WinRT OCR & PDF Rasterizer Bridge for JARVIS
# Runs strictly under Windows PowerShell 5.1 (powershell.exe).
# Reads UTF-8 JSON request from STDIN and writes UTF-8 JSON response to STDOUT.

$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime] | Out-Null
[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType = WindowsRuntime] | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
})[0]

function Await-WinRT {
    param($Op, [Type]$ResultType)
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($Op))
    return $netTask.GetAwaiter().GetResult()
}

function Await-WinRTAction {
    param($Act)
    $netTask = $asTaskAction.Invoke($null, @($Act))
    $netTask.GetAwaiter().GetResult()
}

function Run-OcrOnBitmap {
    param($Bitmap, $Engines)
    $langOut = @{}
    foreach ($tag in $Engines.Keys) {
        $eng = $Engines[$tag]
        $res = Await-WinRT ($eng.RecognizeAsync($Bitmap)) ([Windows.Media.Ocr.OcrResult])
        $words = New-Object System.Collections.ArrayList
        foreach ($line in $res.Lines) {
            foreach ($w in $line.Words) {
                $r = $w.BoundingRect
                [void]$words.Add(@{
                    text = [string]$w.Text
                    x    = [math]::Round([double]$r.X, 1)
                    y    = [math]::Round([double]$r.Y, 1)
                    w    = [math]::Round([double]$r.Width, 1)
                    h    = [math]::Round([double]$r.Height, 1)
                })
            }
        }
        $langOut[$tag] = @{
            text  = [string]$res.Text
            words = $words
        }
    }
    return $langOut
}

try {
    $rawInput = [Console]::In.ReadToEnd()
    if (-not $rawInput) {
        throw "Empty JSON request on stdin."
    }
    $req = $rawInput | ConvertFrom-Json
    $mode = [string]$req.mode
    $filePath = [string]$req.path
    if (-not (Test-Path -LiteralPath $filePath -PathType Leaf)) {
        throw "File not found: $filePath"
    }
    $fullPath = (Resolve-Path -LiteralPath $filePath).Path
    $ext = [System.IO.Path]::GetExtension($fullPath).ToLowerInvariant()

    if ($mode -eq 'render_pdf') {
        if ($ext -ne '.pdf') {
            throw "render_pdf requires a .pdf file."
        }
        $outDir = [string]$req.out_dir
        if (-not (Test-Path -LiteralPath $outDir)) {
            New-Item -ItemType Directory -Path $outDir -Force | Out-Null
        }
        $scale = if ($req.scale) { [double]$req.scale } else { 2.2 }
        $pdfFs = [System.IO.File]::OpenRead($fullPath)
        $pdfRas = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($pdfFs)
        try {
            $pdfDoc = Await-WinRT ([Windows.Data.Pdf.PdfDocument]::LoadFromStreamAsync($pdfRas)) ([Windows.Data.Pdf.PdfDocument])
            $pageCount = [int]$pdfDoc.PageCount

            $wanted = New-Object System.Collections.ArrayList
            if ($req.pages -and $req.pages.Count -gt 0) {
                foreach ($p in $req.pages) {
                    $pi = [int]$p
                    if ($pi -ge 1 -and $pi -le $pageCount) { [void]$wanted.Add($pi) }
                }
            } else {
                $maxP = [math]::Min($pageCount, 20)
                for ($i = 1; $i -le $maxP; $i++) { [void]$wanted.Add($i) }
            }

            $savedFiles = New-Object System.Collections.ArrayList
            foreach ($pNum in $wanted) {
                $page = $pdfDoc.GetPage([uint32]($pNum - 1))
                $opts = New-Object Windows.Data.Pdf.PdfPageRenderOptions
                $opts.DestinationWidth = [uint32]([math]::Max(1000, [math]::Min(3200, [math]::Round($page.Size.Width * $scale))))
                $mem = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
                Await-WinRTAction ($page.RenderToStreamAsync($mem, $opts))
                $mem.Seek(0)
                $outPng = Join-Path $outDir ("page_{0:D4}.png" -f $pNum)
                $netStream = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($mem)
                $fs = [System.IO.File]::Open($outPng, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
                try {
                    $netStream.CopyTo($fs)
                } finally {
                    $fs.Dispose()
                    $netStream.Dispose()
                    $mem.Dispose()
                    $page.Dispose()
                }
                [void]$savedFiles.Add(@{ page = $pNum; path = $outPng })
            }
        } finally {
            $pdfRas.Dispose()
            $pdfFs.Dispose()
        }

        @{
            ok         = $true
            page_count = $pageCount
            rendered   = $savedFiles
        } | ConvertTo-Json -Depth 6 -Compress | Write-Output
        exit 0
    }

    # Default mode: ocr
    $avail = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    $engines = [ordered]@{}
    $requestedLangs = @()
    if ($req.languages -and $req.languages.Count -gt 0) {
        $requestedLangs = @($req.languages | ForEach-Object { [string]$_ })
    }
    foreach ($langObj in $avail) {
        $tag = [string]$langObj.LanguageTag
        if ($requestedLangs.Count -eq 0 -or ($requestedLangs -contains $tag)) {
            $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
            if ($null -ne $eng) { $engines[$tag] = $eng }
        }
    }
    if ($engines.Count -eq 0) {
        $defEng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -ne $defEng) {
            $engines[[string]$defEng.RecognizerLanguage.LanguageTag] = $defEng
        }
    }
    if ($engines.Count -eq 0) {
        throw "No Windows OCR language packs are available on this PC."
    }

    $pagesOut = New-Object System.Collections.ArrayList

    if ($ext -eq '.pdf') {
        $pdfFs = [System.IO.File]::OpenRead($fullPath)
        $pdfRas = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($pdfFs)
        try {
            $pdfDoc = Await-WinRT ([Windows.Data.Pdf.PdfDocument]::LoadFromStreamAsync($pdfRas)) ([Windows.Data.Pdf.PdfDocument])
            $pageCount = [int]$pdfDoc.PageCount

            $wanted = New-Object System.Collections.ArrayList
            if ($req.pages -and $req.pages.Count -gt 0) {
                foreach ($p in $req.pages) {
                    $pi = [int]$p
                    if ($pi -ge 1 -and $pi -le $pageCount) { [void]$wanted.Add($pi) }
                }
            } else {
                $maxP = [math]::Min($pageCount, 20)
                for ($i = 1; $i -le $maxP; $i++) { [void]$wanted.Add($i) }
            }

            foreach ($pNum in $wanted) {
                $page = $pdfDoc.GetPage([uint32]($pNum - 1))
                $opts = New-Object Windows.Data.Pdf.PdfPageRenderOptions
                $opts.DestinationWidth = [uint32]([math]::Max(1200, [math]::Min(2600, [math]::Round($page.Size.Width * 2.2))))
                $mem = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
                Await-WinRTAction ($page.RenderToStreamAsync($mem, $opts))
                $mem.Seek(0)
                $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($mem)) ([Windows.Graphics.Imaging.BitmapDecoder])
                $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
                $langRes = Run-OcrOnBitmap -Bitmap $bitmap -Engines $engines
                $bitmap.Dispose()
                $mem.Dispose()
                $page.Dispose()
                [void]$pagesOut.Add(@{ page = $pNum; languages = $langRes })
            }
        } finally {
            $pdfRas.Dispose()
            $pdfFs.Dispose()
        }

        @{
            ok         = $true
            page_count = $pageCount
            languages  = @($engines.Keys)
            pages      = $pagesOut
        } | ConvertTo-Json -Depth 8 -Compress | Write-Output
    } else {
        $imgFs = [System.IO.File]::OpenRead($fullPath)
        $imgRas = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($imgFs)
        try {
            $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($imgRas)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $langRes = Run-OcrOnBitmap -Bitmap $bitmap -Engines $engines
            $bitmap.Dispose()
        } finally {
            $imgRas.Dispose()
            $imgFs.Dispose()
        }
        [void]$pagesOut.Add(@{ page = 1; languages = $langRes })

        @{
            ok         = $true
            page_count = 1
            languages  = @($engines.Keys)
            pages      = $pagesOut
        } | ConvertTo-Json -Depth 8 -Compress | Write-Output
    }
} catch {
    @{
        ok    = $false
        error = $_.Exception.Message
    } | ConvertTo-Json -Depth 4 -Compress | Write-Output
    exit 1
}
