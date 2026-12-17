/*
 * MODULE: MainActivity
 * PURPOSE: Оболочка Android-приложения «ГАРАНТ» — WebView поверх офлайн-UI из assets/www и JS-мост AndroidApp.
 * CONTRACT: UI грузится только с origin https://appassets.androidplatform.net/assets/www/index.html;
 *           внешние ссылки уходят в системный браузер; saveZip сохраняет ZIP в Download/GARANT;
 *           мост не бросает исключения наружу в JS (всегда возвращает строку/JSON).
 * DEPENDENCIES: android.webkit.*, android.provider.MediaStore (API 29+), org.json, android.util.Base64.
 * GRACE-MARKUP: v21.0
 */

package ru.garantplus.mvp;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;
import android.util.Log;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;

/**
 * @class MainActivity
 * @contract Единственная Activity приложения: показывает WebView с офлайн-UI и предоставляет
 *           JS-мост window.AndroidApp (saveZip, openExternal, toast, info). Системные бары не скрывает.
 * @dependencies WebView, WebViewClient, AppBridge, MediaStore (API 29+)
 * @grace-markup v21.0
 */
public class MainActivity extends Activity {

    private static final String TAG = "GarantApp";
    private static final String APP_VERSION = "1.0";
    private static final String ASSET_HOST = "appassets.androidplatform.net";
    private static final String ASSET_PREFIX = "/assets/www/";
    private static final String START_URL = "https://appassets.androidplatform.net/assets/www/index.html";
    private static final String DOWNLOAD_REL_PATH = "Download/GARANT";
    private static final String DOWNLOAD_SUBDIR = "GARANT";
    private static final String FALLBACK_ZIP_NAME = "garant-docs.zip";
    private static final int REQ_STORAGE = 201;
    private static final int WEB_BG_COLOR = 0xFFF4F6FB;

    private WebView web;

    // @belief [INVARIANT] WebView создаётся один раз в onCreate и уничтожается в onDestroy.
    // @belief [INVARIANT: asset_origin] Любой файл UI отдаётся только из assets/www по пути /assets/www/<rel>.

    /**
     * @contract Создаёт WebView, настраивает его и загружает локальный index.html.
     * @pre Вызывается системой при старте Activity.
     * @post WebView отображает START_URL, мост AndroidApp зарегистрирован.
     * @param savedInstanceState Состояние Activity (не используется).
     */
    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        web = new WebView(this);
        web.setBackgroundColor(WEB_BG_COLOR);
        configureWebSettings(web.getSettings());
        web.addJavascriptInterface(new AppBridge(), "AndroidApp");
        web.setWebViewClient(new AssetClient());
        setContentView(web);
        web.loadUrl(START_URL);
    }

    /**
     * @contract Настраивает WebSettings под офлайн-UI: JS/DOM storage разрешены, файловый доступ и
     *           mixed content запрещены, зум отключён, масштаб текста 100%.
     * @pre settings != null (вызывается из onCreate до loadUrl).
     * @post Настройки применены; сетевые запросы к API идут только по HTTPS.
     * @param s Настройки WebView.
     * @belief [POSTCONDITION] allowFileAccess=false, allowContentAccess=false, mixedContent=NEVER.
     */
    private void configureWebSettings(WebSettings s) {
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setSupportZoom(false);
        s.setBuiltInZoomControls(false);
        s.setDisplayZoomControls(false);
        s.setUseWideViewPort(true);
        s.setLoadWithOverviewMode(true);
        s.setTextZoom(100);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            s.setSafeBrowsingEnabled(false);
        }
    }

    /**
     * @class AppBridge
     * @contract JS-мост window.AndroidApp. Методы вызываются WebView на фоновом потоке (JavaBridge),
     *           поэтому возвращают строку синхронно; действия с UI (Toast, startActivity, requestPermissions)
     *           выполняются через runOnUiThread.
     * @dependencies MainActivity (внешний класс)
     * @grace-markup v21.0
     */
    private class AppBridge {

        /**
         * @contract Декодирует Base64 и сохраняет ZIP в папку загрузок: API 29+ — MediaStore Downloads
         *           (Download/GARANT), API < 29 — публичный каталог Downloads/GARANT (с запросом разрешения).
         * @pre filename и base64 могут быть null — метод не бросает исключений.
         * @post При успехе возвращает {"ok":true,"path":"..."}; при нехватке разрешения (API<29) —
         *       {"ok":false,"needPermission":true}; при ошибке — {"ok":false,"error":"<Класс>"}.
         * @param filename Желаемое имя файла (очищается до [A-Za-z0-9._-], дополняется .zip).
         * @param base64 Содержимое ZIP в Base64 (DEFAULT).
         * @return JSON-строка результата.
         * @belief [POSTCONDITION] Имя файла всегда безопасное и оканчивается на .zip.
         * @belief [INVARIANT: no_exception_leak] В ответе только класс ошибки, без текста/деталей.
         */
        @JavascriptInterface
        public String saveZip(String filename, String base64) {
            try {
                if (base64 == null || base64.isEmpty()) {
                    return errorJson("EmptyPayload");
                }
                byte[] data = Base64.decode(base64, Base64.DEFAULT);
                String name = sanitizeZipName(filename);
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    return saveViaMediaStore(name, data);
                }
                return saveLegacy(name, data);
            } catch (Exception e) {
                Log.w(TAG, "saveZip failed: " + e.getClass().getSimpleName());
                return errorJson(e.getClass().getSimpleName());
            }
        }

        /**
         * @contract Открывает внешний URL (http/https) в системном браузере или приложении.
         * @pre url может быть null или содержать иную схему — тогда возвращается "false".
         * @post Для http/https запускается Intent.ACTION_VIEW на UI-потоке, возвращается "true".
         * @param url Адрес для открытия (max.ru, t.me, любой https-сайт).
         * @return "true" если схема разрешена и Intent отправлен, иначе "false".
         * @belief [INVARIANT: scheme_allowlist] Разрешены только схемы http и https.
         */
        @JavascriptInterface
        public String openExternal(String url) {
            if (url == null) {
                return "false";
            }
            Uri uri = Uri.parse(url.trim());
            String scheme = uri.getScheme();
            if (scheme == null) {
                return "false";
            }
            scheme = scheme.toLowerCase(Locale.ROOT);
            if (!"http".equals(scheme) && !"https".equals(scheme)) {
                return "false";
            }
            if (uri.getHost() == null) {
                return "false";
            }
            final Uri target = uri;
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, target));
                } catch (Exception e) {
                    Log.w(TAG, "openExternal failed: " + e.getClass().getSimpleName());
                }
            });
            return "true";
        }

        /**
         * @contract Показывает короткий Toast на UI-потоке.
         * @pre text может быть null (показывается пустая строка).
         * @post Toast показан, возвращается пустая строка.
         * @param text Текст сообщения.
         * @return Всегда "".
         */
        @JavascriptInterface
        public String toast(String text) {
            final String msg = text == null ? "" : text;
            runOnUiThread(() -> {
                try {
                    Toast.makeText(MainActivity.this, msg, Toast.LENGTH_SHORT).show();
                } catch (Exception e) {
                    Log.w(TAG, "toast failed: " + e.getClass().getSimpleName());
                }
            });
            return "";
        }

        /**
         * @contract Возвращает сведения о приложении и устройстве для UI.
         * @pre Нет.
         * @post JSON {"version":"1.0","sdk":<int>,"device":"<Build.MODEL>"}.
         * @return JSON-строка (при сбое — "{}").
         */
        @JavascriptInterface
        public String info() {
            try {
                JSONObject o = new JSONObject();
                o.put("version", APP_VERSION);
                o.put("sdk", Build.VERSION.SDK_INT);
                o.put("device", Build.MODEL == null ? "" : Build.MODEL);
                return o.toString();
            } catch (Exception e) {
                return "{}";
            }
        }
    }

    /**
     * @contract Очищает имя ZIP-файла: оставляет только [A-Za-z0-9._-], отбрасывает скрытые/пустые имена
     *           (замена на garant-docs.zip), добавляет .zip при отсутствии расширения.
     * @pre raw может быть null или содержать путь/недопустимые символы.
     * @post Результат непустой, не начинается с точки, оканчивается на .zip.
     * @param raw Исходное имя от JS.
     * @return Безопасное имя файла.
     * @belief [POSTCONDITION] Нет разделителей пути и символов вне [A-Za-z0-9._-].
     */
    static String sanitizeZipName(String raw) {
        String source = raw == null ? "" : raw.trim();
        StringBuilder sb = new StringBuilder(source.length());
        for (int i = 0; i < source.length(); i++) {
            char c = source.charAt(i);
            boolean allowed = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                    || (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-';
            if (allowed) {
                sb.append(c);
            }
        }
        String name = sb.toString();
        if (name.isEmpty() || name.startsWith(".")) {
            return FALLBACK_ZIP_NAME;
        }
        if (!name.toLowerCase(Locale.ROOT).endsWith(".zip")) {
            name = name + ".zip";
        }
        return name;
    }

    /**
     * @contract Сохраняет байты ZIP через MediaStore Downloads в Download/GARANT (API 29+).
     * @pre SDK_INT >= Q; name уже прошёл sanitizeZipName; data != null.
     * @post Файл записан в MediaStore, при ошибке вставленная запись удаляется.
     * @param name Имя файла для DISPLAY_NAME.
     * @param data Содержимое ZIP.
     * @return JSON {"ok":true,"path":"Download/GARANT/<name>"}.
     * @throws Exception При ошибке insert/openOutputStream/write (URI очищается в finally).
     */
    private String saveViaMediaStore(String name, byte[] data) throws Exception {
        ContentResolver resolver = getContentResolver();
        ContentValues values = new ContentValues();
        values.put(MediaStore.MediaColumns.DISPLAY_NAME, name);
        values.put(MediaStore.MediaColumns.MIME_TYPE, "application/zip");
        values.put(MediaStore.MediaColumns.RELATIVE_PATH, DOWNLOAD_REL_PATH);
        Uri uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
        if (uri == null) {
            throw new IOException("insert_null");
        }
        boolean written = false;
        try (OutputStream os = resolver.openOutputStream(uri)) {
            if (os == null) {
                throw new IOException("stream_null");
            }
            os.write(data);
            os.flush();
            written = true;
        } finally {
            if (!written) {
                deleteQuietly(resolver, uri);
            }
        }
        JSONObject o = new JSONObject();
        o.put("ok", true);
        o.put("path", DOWNLOAD_REL_PATH + "/" + name);
        return o.toString();
    }

    /**
     * @contract Сохраняет ZIP в публичный каталог Downloads/GARANT (API < 29).
     * @pre SDK_INT < Q; при отсутствии WRITE_EXTERNAL_STORAGE запрашивает разрешение на UI-потоке
     *      и возвращает {"ok":false,"needPermission":true} (JS повторит вызов после выдачи).
     * @post Файл записан; при успехе возвращается {"ok":true,"path":"<абсолютный путь>"}.
     * @param name Имя файла (уже очищенное).
     * @param data Содержимое ZIP.
     * @return JSON-строка результата.
     * @throws Exception При ошибке файловой системы (пробрасывается в saveZip).
     * @belief [INVARIANT: legacy_retry] Повторный вызов после выдачи разрешения проходит без диалога.
     */
    private String saveLegacy(String name, byte[] data) throws Exception {
        if (checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
            runOnUiThread(() -> {
                try {
                    requestPermissions(new String[]{Manifest.permission.WRITE_EXTERNAL_STORAGE}, REQ_STORAGE);
                } catch (Exception e) {
                    Log.w(TAG, "requestPermissions failed: " + e.getClass().getSimpleName());
                }
            });
            return "{\"ok\":false,\"needPermission\":true}";
        }
        File base = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS);
        File dir = new File(base, DOWNLOAD_SUBDIR);
        if (!dir.exists() && !dir.mkdirs()) {
            throw new IOException("mkdir_failed");
        }
        File out = new File(dir, name);
        try (FileOutputStream fos = new FileOutputStream(out)) {
            fos.write(data);
            fos.flush();
        }
        JSONObject o = new JSONObject();
        o.put("ok", true);
        o.put("path", out.getAbsolutePath());
        return o.toString();
    }

    /**
     * @contract Удаляет неудавшуюся запись MediaStore, не маскируя исходную ошибку.
     * @pre uri != null.
     * @post Ошибка удаления только логируется.
     * @param resolver ContentResolver Activity.
     * @param uri URI вставленной записи.
     */
    private void deleteQuietly(ContentResolver resolver, Uri uri) {
        try {
            resolver.delete(uri, null, null);
        } catch (Exception e) {
            Log.w(TAG, "cleanup failed: " + e.getClass().getSimpleName());
        }
    }

    /**
     * @contract Формирует JSON ошибки только с классом исключения.
     * @pre code непустой (обычно e.getClass().getSimpleName()).
     * @post Возвращает {"ok":false,"error":"<code>"}.
     * @param code Краткий код ошибки.
     * @return JSON-строка.
     */
    private static String errorJson(String code) {
        try {
            JSONObject o = new JSONObject();
            o.put("ok", false);
            o.put("error", code == null ? "Error" : code);
            return o.toString();
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"Error\"}";
        }
    }

    /**
     * @class AssetClient
     * @contract WebViewClient: отдаёт файлы assets/www для https://appassets.androidplatform.net/assets/www/*,
     *           внешние переходы передаёт в системный Intent.ACTION_VIEW.
     * @dependencies MainActivity, getAssets()
     * @grace-markup v21.0
     */
    private class AssetClient extends WebViewClient {

        /**
         * @contract Перехватывает запросы к appassets и отдаёт файл из assets/www.
         * @pre Запрос может быть к любому URL — не-appassets адреса уходят в super.
         * @post 200 с корректным MIME для существующего файла, 404 text/plain для отсутствующего
         *       или выходящего за пределы assets/www пути.
         * @param view WebView-источник.
         * @param request WebResourceRequest с URL.
         * @return WebResourceResponse или результат super.
         * @belief [INVARIANT: asset_origin] Пути с ".." и вне /assets/www/ не читаются с диска.
         */
        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            Uri uri = request.getUrl();
            if (uri == null || !ASSET_HOST.equals(uri.getHost())) {
                return super.shouldInterceptRequest(view, request);
            }
            String path = uri.getPath();
            if (path == null || !path.startsWith(ASSET_PREFIX)) {
                return notFound();
            }
            String rel = path.substring(ASSET_PREFIX.length());
            if (rel.isEmpty() || rel.endsWith("/")) {
                rel = rel + "index.html";
            }
            if (rel.contains("..")) {
                return notFound();
            }
            try {
                InputStream is = getAssets().open("www/" + rel);
                return new WebResourceResponse(mimeOf(rel), null, 200, "OK", extraHeaders(), is);
            } catch (IOException e) {
                return notFound();
            }
        }

        /**
         * @contract Внутренние ссылки appassets грузит в WebView, остальные открывает системным браузером.
         * @pre request.getUrl() может быть null (защита).
         * @post appassets → false; внешний URL → ACTION_VIEW и true.
         * @param view WebView-источник.
         * @param request Запрос перехода.
         * @return true если переход обработан вне WebView.
         */
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            if (u != null && ASSET_HOST.equals(u.getHost())) {
                return false;
            }
            if (u != null) {
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, u));
                } catch (Exception e) {
                    Log.w(TAG, "external link failed: " + e.getClass().getSimpleName());
                }
            }
            return true;
        }

        /**
         * @contract Формирует ответ 404 text/plain.
         * @pre Нет.
         * @post Возвращает WebResourceResponse со статусом 404 и телом "Not found".
         * @return Ответ 404.
         */
        private WebResourceResponse notFound() {
            byte[] body = "Not found".getBytes(StandardCharsets.UTF_8);
            return new WebResourceResponse("text/plain", "utf-8", 404, "Not Found",
                    extraHeaders(), new ByteArrayInputStream(body));
        }

        /**
         * @contract Дополнительные заголовки для локальных ассетов.
         * @pre Нет.
         * @post Возвращает map с CORS и запретом кэширования.
         * @return Заголовки ответа.
         */
        private Map<String, String> extraHeaders() {
            Map<String, String> h = new HashMap<>();
            h.put("Access-Control-Allow-Origin", "*");
            h.put("Cache-Control", "no-cache");
            return h;
        }

        /**
         * @contract Определяет MIME по расширению файла.
         * @pre p — относительный путь (не null).
         * @post Возвращает MIME для html/css/js/json/svg/png/jpg/webp/woff2 и др.
         * @param p Путь файла.
         * @return MIME-тип.
         */
        private String mimeOf(String p) {
            String l = p.toLowerCase(Locale.ROOT);
            if (l.endsWith(".html") || l.endsWith(".htm")) return "text/html";
            if (l.endsWith(".css")) return "text/css";
            if (l.endsWith(".js") || l.endsWith(".mjs")) return "application/javascript";
            if (l.endsWith(".json")) return "application/json";
            if (l.endsWith(".svg")) return "image/svg+xml";
            if (l.endsWith(".png")) return "image/png";
            if (l.endsWith(".jpg") || l.endsWith(".jpeg")) return "image/jpeg";
            if (l.endsWith(".webp")) return "image/webp";
            if (l.endsWith(".woff2")) return "font/woff2";
            if (l.endsWith(".woff")) return "font/woff";
            if (l.endsWith(".ttf")) return "font/ttf";
            if (l.endsWith(".ico")) return "image/x-icon";
            if (l.endsWith(".txt")) return "text/plain";
            return "application/octet-stream";
        }
    }

    /**
     * @contract Кнопка «Назад»: шаг назад по истории WebView, иначе стандартное завершение.
     * @pre web может быть null после onDestroy.
     * @post Либо выполнен web.goBack(), либо вызван super.onBackPressed().
     */
    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
            return;
        }
        super.onBackPressed();
    }

    /**
     * @contract Результат запроса разрешений: повторный вызов saveZip инициирует JS после ответа.
     * @pre Вызывается системой для REQ_STORAGE.
     * @post Пробрасывается в super (состояние не хранится — JS повторяет вызов сам).
     * @param requestCode Код запроса.
     * @param permissions Запрошенные разрешения.
     * @param grantResults Результаты.
     */
    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
    }

    /**
     * @contract Освобождает WebView при уничтожении Activity.
     * @pre web может быть null.
     * @post web.destroy() вызван, ссылка обнулена.
     */
    @Override
    protected void onDestroy() {
        if (web != null) {
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }
}
