# ГАРАНТ — Android APK (WebView-обёртка)

Pure-Java Android-проект (WebView + JS-мост `AndroidApp`) для приложения «ГАРАНТ» —
конструктора комплекта документов (ЕТК, ОРД, ФРДО). UI лежит в `web/` (делается отдельно)
и при сборке копируется в `app/src/main/assets/www/`.

- package/applicationId: `ru.garantplus.mvp`
- minSdk 24, compileSdk/targetSdk 34, AGP 8.5.2, Gradle 8.7, JDK 17
- Origin UI: `https://appassets.androidplatform.net/assets/www/index.html` (файлы отдаются из `assets/www/`)
- API: `https://gas.45.39.60.127.sslip.io/garant-api` (пишется в `js/config.js` при сборке)

## Сборка

```powershell
$env:JAVA_HOME='C:\Tools\jdk17\jdk-17.0.21.1+2'
python C:\Agents\garant-apk\tools\build_web.py     # web/ -> assets/www + js/config.js
cd C:\Agents\garant-apk
gradle assembleDebug --no-daemon
Copy-Item app\build\outputs\apk\debug\app-debug.apk apk\GarantMVP.apk -Force
```

Требования окружения: JDK 17 (`C:\Tools\jdk17\jdk-17.0.21.1+2`), Android SDK (`C:\Android`,
`local.properties`: `sdk.dir=C\:\\Android`), прокси `127.0.0.1:10808` (задан в `gradle.properties`).

## `tools/build_web.py`

- Копирует `web/**` в `app/src/main/assets/www/` (целевой каталог предварительно очищается).
  Если `web/index.html` нет — код возврата 1.
- Генерирует `app/src/main/assets/www/js/config.js`:
  `window.GARANT_CONFIG = { API_BASE: "https://gas.45.39.60.127.sslip.io/garant-api", API_TOKEN: "<token>" };`
- Токен: ENV `GARANT_API_TOKEN`, иначе `API_TOKEN=<hex>` из `C:\Agents\garant-mvp\var\server_api_token.txt`.
  Значение токена не печатается (только `token=present/absent`). Флаг `--no-token` — пустой токен.
- Доп. флаги для проверки на временной папке: `--web <dir> --assets <dir> --token-file <file>`.
- Пока `web/` отсутствует, в `assets/www/index.html` лежит заглушка «ГАРАНТ — загрузка…»,
  чтобы APK собирался и открывался.

## Иконки

```powershell
python C:\Agents\garant-apk\tools\make_icons.py
```

Генерирует `mipmap-{mdpi,hdpi,xhdpi,xxhdpi,xxxhdpi}/ic_launcher.png` (48/72/96/144/192) и
`ic_launcher_round.png` (круглая маска), проверяет adaptive-icon ресурсы
(`mipmap-anydpi-v26/*.xml`, `drawable/ic_launcher_foreground.xml`, `values/colors.xml`).

## JS-мост `window.AndroidApp`

Все методы синхронные: возвращают строку (JSON — строкой, парсить `JSON.parse`).

| Метод | Возврат |
|-------|---------|
| `saveZip(filename, base64)` | `{"ok":true,"path":"Download/GARANT/<name>"}` (API 29+) или `{"ok":true,"path":"<абс. путь>"}` (API<29); `{"ok":false,"needPermission":true}` (API<29, нужно разрешение — повторить вызов после выдачи); `{"ok":false,"error":"<Класс>"}` |
| `openExternal(url)` | `"true"` / `"false"` (только схемы http/https) |
| `toast(text)` | `""` |
| `info()` | `{"version":"1.0","sdk":<int>,"device":"<Build.MODEL>"}` |

## Структура

```
build.gradle.kts, settings.gradle.kts, gradle.properties, local.properties
app/build.gradle.kts
app/src/main/AndroidManifest.xml
app/src/main/java/ru/garantplus/mvp/MainActivity.java
app/src/main/res/{values,drawable,mipmap-*,mipmap-anydpi-v26}/
app/src/main/assets/www/          # копия web/ + js/config.js (заглушка до появления web/)
tools/make_icons.py, tools/build_web.py
web/                              # исходники UI (другой агент)
apk/GarantMVP.apk                 # собранный debug-APK
```
