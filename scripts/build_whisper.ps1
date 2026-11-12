# Сборка whisper.cpp под видеокарту (Vulkan) без Visual Studio: компилятор LLVM-MinGW, CMake и Ninja из zip.
# Нужен установленный Vulkan SDK (C:\VulkanSDK). Всё остальное скрипт скачивает в data\ проекта:
#   data\toolchain   — LLVM-MinGW, CMake, Ninja (переносные, ничего не устанавливается)
#   data\whisper.cpp — исходники whisper.cpp
#   data\whisper\bin — готовый whisper-cli.exe и его dll
#   data\whisper\models — модель large-v3-turbo (~1,6 ГБ) и VAD silero
# libc++ (clang) строже MSVC: в common.cpp whisper.cpp нет #include <algorithm>, подключаем его сами.
# В конце — проверка на 3-секундном test.wav: в выводе должна быть строка ggml_vulkan с вашей видеокартой.
#
# Запуск из корня проекта:  powershell -ExecutionPolicy Bypass -File scripts\build_whisper.ps1

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # иначе Invoke-WebRequest качает в разы медленнее

$WhisperTag = "v1.9.5"
$MingwTag = "20261104"
$Root = Split-Path $PSScriptRoot -Parent
$Data = Join-Path $Root "data"
$Toolchain = Join-Path $Data "toolchain"
$Mingw = Join-Path $Toolchain "llvm-mingw-$MingwTag-ucrt-x86_64"
$Src = Join-Path $Data "whisper.cpp"
$Build = Join-Path $Src "build"
$Bin = Join-Path $Data "whisper\bin"
$Models = Join-Path $Data "whisper\models"
$TestWav = "C:\Users\User\Desktop\Whisper\test.wav"

function Step($text) { Write-Host "`n=== $text ===" -ForegroundColor Cyan }

function Download($url, $target) {
    if (Test-Path $target) { Write-Host "уже есть: $target"; return }
    Write-Host "качаю $url"
    curl.exe -L --fail -o "$target.part" $url
    if ($LASTEXITCODE -ne 0) { throw "не скачалось: $url" }
    Move-Item "$target.part" $target
}

Step "Vulkan SDK"
$sdk = Get-ChildItem C:\VulkanSDK -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1
if (-not $sdk) { throw "Не найден Vulkan SDK в C:\VulkanSDK. Поставьте его (vulkan.lunarg.com) и запустите скрипт снова" }
$env:VULKAN_SDK = $sdk.FullName
Write-Host "Vulkan SDK: $($sdk.FullName)"

Step "Компилятор LLVM-MinGW"
New-Item -ItemType Directory -Force $Toolchain | Out-Null
if (-not (Test-Path $Mingw)) {
    $zip = Join-Path $Toolchain "llvm-mingw.zip"
    Download "https://github.com/mstorsjo/llvm-mingw/releases/download/$MingwTag/llvm-mingw-$MingwTag-ucrt-x86_64.zip" $zip
    Expand-Archive $zip $Toolchain
    Remove-Item $zip
}
Step "CMake и Ninja"
# Переносные zip с официальных релизов, в PATH только на время скрипта
$CmakeDir = Get-ChildItem $Toolchain -Directory -Filter "cmake-*-windows-x86_64" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $CmakeDir) {
    # Последний релиз CMake: тег берём из перенаправления releases/latest
    $location = (curl.exe -sI https://github.com/Kitware/CMake/releases/latest | Select-String -Pattern "^location:" ).ToString()
    $version = ($location -replace '.*/tag/v', '').Trim()
    $zip = Join-Path $Toolchain "cmake.zip"
    Download "https://github.com/Kitware/CMake/releases/download/v$version/cmake-$version-windows-x86_64.zip" $zip
    Expand-Archive $zip $Toolchain
    Remove-Item $zip
    $CmakeDir = Get-ChildItem $Toolchain -Directory -Filter "cmake-*-windows-x86_64" | Select-Object -First 1
}
$NinjaDir = Join-Path $Toolchain "ninja"
if (-not (Test-Path (Join-Path $NinjaDir "ninja.exe"))) {
    $zip = Join-Path $Toolchain "ninja.zip"
    Download "https://github.com/ninja-build/ninja/releases/latest/download/ninja-win.zip" $zip
    Expand-Archive $zip $NinjaDir
    Remove-Item $zip
}
$env:PATH = "$Mingw\bin;$($CmakeDir.FullName)\bin;$NinjaDir;$env:PATH"
& clang++ --version | Select-Object -First 1
& cmake --version | Select-Object -First 1
& ninja --version

Step "Исходники whisper.cpp $WhisperTag"
if (-not (Test-Path $Src)) {
    git clone --depth 1 --branch $WhisperTag https://github.com/ggml-org/whisper.cpp $Src
    if ($LASTEXITCODE -ne 0) { throw "git clone не удался" }
}

Step "Сборка (несколько минут)"
cmake -S $Src -B $Build -G Ninja `
    -DCMAKE_BUILD_TYPE=Release `
    -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ `
    "-DCMAKE_CXX_FLAGS=-include algorithm" `
    -DGGML_VULKAN=ON -DGGML_NATIVE=ON `
    -DBUILD_SHARED_LIBS=OFF `
    -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_SERVER=OFF
if ($LASTEXITCODE -ne 0) { throw "cmake: настройка не удалась (вывод выше)" }
cmake --build $Build --config Release -j --target whisper-cli
if ($LASTEXITCODE -ne 0) { throw "cmake: сборка не удалась (вывод выше)" }

Step "Готовые файлы в data\whisper\bin"
New-Item -ItemType Directory -Force $Bin | Out-Null
Copy-Item (Join-Path $Build "bin\whisper-cli.exe") $Bin -Force
Get-ChildItem (Join-Path $Build "bin") -Filter *.dll -ErrorAction SilentlyContinue | Copy-Item -Destination $Bin -Force
# Библиотеки C++ рантайма LLVM-MinGW: без них exe не запустится на чистой машине
foreach ($dll in "libc++.dll", "libunwind.dll", "libwinpthread-1.dll", "libomp.dll") {
    Copy-Item (Join-Path $Mingw "x86_64-w64-mingw32\bin\$dll") $Bin -Force
}
Remove-Item (Join-Path $Bin "libclang_rt.asan_dynamic-x86_64.dll") -ErrorAction SilentlyContinue  # лишняя из прошлой сборки
Get-ChildItem $Bin | Select-Object Name, Length | Format-Table -AutoSize

Step "Модели"
New-Item -ItemType Directory -Force $Models | Out-Null
Download "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin" (Join-Path $Models "ggml-large-v3-turbo.bin")
Download "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin" (Join-Path $Models "ggml-silero-v5.1.2.bin")

Step "Проверка на test.wav"
if (Test-Path $TestWav) {
    # whisper-cli пишет журнал в stderr; через cmd, чтобы PowerShell 5.1 не принял это за ошибку
    $ErrorActionPreference = "Continue"
    $cli = Join-Path $Bin "whisper-cli.exe"
    $model = Join-Path $Models "ggml-large-v3-turbo.bin"
    $out = cmd /c "`"$cli`" -m `"$model`" -l ru -f `"$TestWav`" 2>&1"
    $out | Where-Object { $_ -match "ggml_vulkan|Vulkan|\[\d\d:" } | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { Write-Host "whisper-cli завершился с кодом $LASTEXITCODE" -ForegroundColor Red; $out | Select-Object -Last 15 }
} else {
    Write-Host "Нет $TestWav, проверка пропущена"
}

Write-Host "`nГотово. Расшифровка записей: uv run monitor transcribe" -ForegroundColor Green
