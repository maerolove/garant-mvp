// Шаблон конфигурации для локальной отладки в браузере.
// При сборке APK tools/build_web.py перезаписывает этот файл в assets/www/js/config.js
// (API_TOKEN берётся из ENV GARANT_API_TOKEN или C:\Agents\garant-mvp\var\server_api_token.txt).
window.GARANT_CONFIG = {
  API_BASE: "https://gas.45.39.60.127.sslip.io/garant-api",
  API_TOKEN: ""
};
