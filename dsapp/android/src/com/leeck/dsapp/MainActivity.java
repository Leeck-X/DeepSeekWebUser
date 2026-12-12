package com.leeck.dsapp;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.webkit.JsPromptResult;
import android.webkit.JsResult;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.widget.Toast;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class MainActivity extends Activity {
    private static final String VERSION_URL =
        "https://raw.githubusercontent.com/Leeck-X/DeepSeekWebUser/main/dsapp/version.json";
    private static final String JSDELIVR_VER =
        "https://fastly.jsdelivr.net/gh/Leeck-X/DeepSeekWebUser@main/dsapp/version.json";
    private static final String DEFAULT_URL =
        "https://raw.githubusercontent.com/Leeck-X/DeepSeekWebUser/main/dsapp/app.html";
    private static final String JSDELIVR_HTML =
        "https://fastly.jsdelivr.net/gh/Leeck-X/DeepSeekWebUser/main/dsapp/app.html";
    private static final String DEFAULT_APK_URL =
        "https://raw.githubusercontent.com/Leeck-X/DeepSeekWebUser/main/dsapp/DSPocket.apk";
    private static final String JSDELIVR_APK_URL =
        "https://fastly.jsdelivr.net/gh/Leeck-X/DeepSeekWebUser/main/dsapp/DSPocket.apk";

    private WebView web;
    private ValueCallback<Uri[]> fileCb;
    private String myVer = "?";
    private DownloadManager dm;
    private Long pendingDl = null;          // 进行中的 APK 下载 id
    private boolean dlReceiverReg = false;
    private PermissionRequest pendingPerm = null;   // 等待系统授权后要 grant 的 WebView 请求
    private boolean askedMic = false;
    private String pendingSaveText = null;          // 等待“保存到…”对话框返回的内容

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        try {
            myVer = getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception ignored) { }
        dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        // 页面自带 viewport meta：布局宽度就该等于 WebView 宽度，避免被压成窄条
        s.setUseWideViewPort(false);
        s.setLoadWithOverviewMode(false);
        s.setTextZoom(100);
        web.setWebChromeClient(new MyChrome());
        web.addJavascriptInterface(new Bridge(), "DS");
        setContentView(web);
        // 录音权限：启动即申请（长按说话 / ASR 需要）
        if (!micGranted()) requestMic();
        loadLocal();
        new Thread(new AutoCheck(), "autocheck").start();
    }

    private boolean micGranted() {
        return checkSelfPermission(Manifest.permission.RECORD_AUDIO)
            == PackageManager.PERMISSION_GRANTED;
    }

    private void requestMic() {
        if (askedMic || micGranted()) return;
        askedMic = true;
        try { requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, 7); }
        catch (Exception ignored) { }
    }

    @Override public void onRequestPermissionsResult(int req, String[] perms, int[] res) {
        super.onRequestPermissionsResult(req, perms, res);
        if (req != 7) return;
        boolean ok = res.length > 0 && res[0] == PackageManager.PERMISSION_GRANTED;
        if (pendingPerm != null) {          // 有 WebView 正等着这次授权
            try {
                if (ok) pendingPerm.grant(pendingPerm.getResources());
                else pendingPerm.deny();
            } catch (Exception ignored) { }
            pendingPerm = null;
        }
        toast(ok ? "麦克风已授权，可长按输入框说话" : "麦克风权限被拒绝：请在系统设置里开启");
    }

    @Override protected void onActivityResult(int req, int res, Intent data) {
        if (req == 2) { saveResult(res, data); return; }
        if (req != 1 || fileCb == null) { super.onActivityResult(req, res, data); return; }
        fileCb.onReceiveValue(res == RESULT_OK && data != null && data.getData() != null
            ? new Uri[]{data.getData()} : null);
        fileCb = null;
    }

    @Override public void onBackPressed() {
        if (web.canGoBack()) web.goBack();
        else moveTaskToBack(true);
    }

    /* ------------------------------------------------ 本地文件 */
    private File htmlFile()  { return new File(getFilesDir(), "app.html"); }
    private File prefsFile() { return new File(getFilesDir(), "prefs.json"); }

    private void loadLocal() {
        File f = htmlFile();
        if (f.isFile()) web.loadUrl(Uri.fromFile(f).toString());
        else web.loadUrl("file:///android_asset/app.html");
    }

    private static String readAll(InputStream in) throws Exception {
        ByteArrayOutputStream bo = new ByteArrayOutputStream();
        byte[] buf = new byte[8192]; int n;
        while ((n = in.read(buf)) > 0) bo.write(buf, 0, n);
        return new String(bo.toByteArray(), StandardCharsets.UTF_8);
    }

    private String currentHtml() {
        try (InputStream in = new FileInputStream(htmlFile())) { return readAll(in); }
        catch (Exception e) {
            try (InputStream in = getAssets().open("app.html")) { return readAll(in); }
            catch (Exception ignored) { return ""; }
        }
    }

    /* ------------------------------------------------ 导出：系统“保存到…”对话框 */
    private void saveText(String name, String text) {
        pendingSaveText = text == null ? "" : text;
        Intent i = new Intent(Intent.ACTION_CREATE_DOCUMENT);
        i.addCategory(Intent.CATEGORY_OPENABLE);
        i.setType("application/json");
        i.putExtra(Intent.EXTRA_TITLE, name == null ? "dsapp-backup.json" : name);
        try { startActivityForResult(i, 2); }
        catch (Exception e) { pendingSaveText = null; toast("系统没有文件保存对话框，无法导出"); }
    }

    private void saveResult(int res, Intent data) {
        final String text = pendingSaveText;
        pendingSaveText = null;
        if (res != RESULT_OK || data == null || data.getData() == null) { toast("已取消保存"); return; }
        new Thread(new SaveWrite(data.getData(), text), "savefile").start();
    }

    private class SaveWrite implements Runnable {
        private final Uri uri; private final String text;
        SaveWrite(Uri u, String t) { uri = u; text = t; }
        @Override public void run() {
            try (OutputStream o = getContentResolver().openOutputStream(uri)) {
                if (o == null) throw new Exception("无法写入该位置");
                o.write(text.getBytes(StandardCharsets.UTF_8));
                o.flush();
                toast("已保存到所选位置");
            } catch (Exception e) { toast("保存失败：" + e.getMessage()); }
        }
    }

    /* ------------------------------------------------ 网络 */
    private static String httpGet(String url) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url).openConnection();
            c.setConnectTimeout(8000);
            c.setReadTimeout(15000);
            c.setInstanceFollowRedirects(true);
            c.setRequestProperty("User-Agent", "DSPocket-Android");
            int code = c.getResponseCode();
            if (code >= 200 && code < 300) return readAll(c.getInputStream());
            return null;
        } catch (Exception e) { return null; }
        finally { if (c != null) c.disconnect(); }
    }

    private static String firstOk(String... urls) {
        for (String u : urls) { if (u == null || u.isEmpty()) continue;
            String r = httpGet(u); if (r != null) return r; }
        return null;
    }

    private static String versionOf(String html) {
        if (html == null) return "";
        Matcher m = Pattern.compile("APP_VERSION\\s*=\\s*'([^']+)'").matcher(html);
        return m.find() ? m.group(1) : "";
    }

    private static String jsonStr(String s) {
        return s == null ? "" : s.replace("\\", "\\\\").replace("\"", "\\\"");
    }

    private static String extractJsonString(String json, String key) {
        if (json == null) return null;
        Matcher m = Pattern.compile("\\\"" + key + "\\\"\\s*:\\s*\\\"([^\\\"]*)\\\"").matcher(json);
        return m.find() ? m.group(1) : null;
    }

    /* 读 {auto, url} 偏好；缺省自动开 + 官方直链 */
    private String[] readPrefs() {
        try (InputStream in = new FileInputStream(prefsFile())) {
            String j = readAll(in);
            boolean auto = !j.contains("\"auto\"") || j.contains("\"auto\":true");
            String url = extractJsonString(j, "url");
            return new String[]{String.valueOf(auto),
                url == null || url.isEmpty() ? DEFAULT_URL : url};
        } catch (Exception e) { return new String[]{"true", DEFAULT_URL}; }
    }

    private boolean selfUpdate(String... urls) {
        for (String u : urls) {
            if (u == null || u.isEmpty()) continue;
            String remote = httpGet(u);
            if (remote == null || !remote.contains("DS 口袋") || !remote.contains("APP_VERSION"))
                continue;                     // 校验：确是我们的页面
            String cur = currentHtml();
            if (remote.equals(cur)) return true;
            if (writeLocal(remote)) {
                toast("已从 GitHub 更新页面");
                loadLocal();
                return true;
            }
        }
        return false;
    }

    private boolean writeLocal(String html) {
        try (OutputStream o = new FileOutputStream(htmlFile())) {
            o.write(html.getBytes(StandardCharsets.UTF_8));
            return true;
        } catch (Exception e) { return false; }
    }

    private void toast(final String msg) {
        runOnUiThread(new ToastRun(msg));
    }

    /* ---------------- APK 下载 + 安装引导 ---------------- */
    private void downloadApk(String... urls) {
        if (pendingDl != null) { toast("新版 APK 正在下载中…"); return; }
        for (String u : urls) {
            if (u == null || u.isEmpty()) continue;
            try {
                DownloadManager.Request q = new DownloadManager.Request(Uri.parse(u));
                q.setTitle("DSPocket 更新包");
                q.setDescription("新版 APK，下载完自动弹安装");
                q.setMimeType("application/vnd.android.package-archive");
                q.setDestinationInExternalPublicDir(
                    Environment.DIRECTORY_DOWNLOADS, "DSPocket.apk");
                q.setNotificationVisibility(
                    DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                pendingDl = dm.enqueue(q);
                registerDlReceiver();
                toast("新 APK 下载中（通知栏可见），完成后弹出安装");
                return;
            } catch (Exception ignored) { }
        }
        toast("下载失败：改用浏览器打开");
        openInBrowser(urls.length > 0 ? urls[0] : DEFAULT_APK_URL);
    }

    private void registerDlReceiver() {
        if (dlReceiverReg) return;
        dlReceiverReg = true;
        IntentFilter f = new IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE);
        if (Build.VERSION.SDK_INT >= 33)
            registerReceiver(dlReceiver, f, Context.RECEIVER_NOT_EXPORTED);
        else registerReceiver(dlReceiver, f);
    }

    private final BroadcastReceiver dlReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context c, Intent i) {
            long id = i.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1);
            if (pendingDl == null || id != pendingDl) return;
            pendingDl = null;
            Uri uri = null;
            try { uri = dm.getUriForDownloadedFile(id); } catch (Exception ignored) { }
            if (uri == null) { toast("下载未完成：请到设置里再试或浏览器手动下载"); return; }
            runOnUiThread(new InstallRun(uri));
        }
    };

    /* ---------------- 启动自检（页面热更 + APK 自动下载安装） ---------------- */
    private static String maxVer(String a, String b) {
        if (a == null || a.isEmpty()) return b;
        if (b == null || b.isEmpty()) return a;
        try {
            String[] pa = a.split("\\."), pb = b.split("\\.");
            for (int i = 0; i < Math.max(pa.length, pb.length); i++) {
                int x = i < pa.length ? Integer.parseInt(pa[i]) : 0;
                int y = i < pb.length ? Integer.parseInt(pb[i]) : 0;
                if (x != y) return x > y ? a : b;
            }
        } catch (Exception ignored) { }
        return a;
    }

    private void autoCheck() {
        try {
            String[] prefs = readPrefs();
            if (!"true".equals(prefs[0])) return;
            String vj = firstOk(JSDELIVR_VER, VERSION_URL);
            if (vj == null) { selfUpdate(prefs[1], JSDELIVR_HTML, DEFAULT_URL); return; }
            String vj2 = httpGet(VERSION_URL);   // 再直取 raw：jsDelivr CDN 可能缓存旧 version.json
            String apkV = maxVer(extractJsonString(vj, "apk"), extractJsonString(vj2, "apk"));
            String htmlV = maxVer(extractJsonString(vj, "html"), extractJsonString(vj2, "html"));
            if (apkV != null && !apkV.isEmpty() && !apkV.equals(myVer)) {
                toast("发现新 APK v" + apkV);
                String apkUrl = extractJsonString(vj2 != null ? vj2 : vj, "apk_url");
                downloadApk(apkUrl != null && !apkUrl.isEmpty() ? apkUrl : DEFAULT_APK_URL,
                            JSDELIVR_APK_URL);
            }
            String curV = versionOf(currentHtml());
            if (htmlV != null && !htmlV.isEmpty() && !htmlV.equals(curV))
                selfUpdate(prefs[1], JSDELIVR_HTML, DEFAULT_URL);
        } catch (Exception ignored) { }
    }

    private void openInBrowser(String u) {
        runOnUiThread(new OpenRun(u));
    }

    /* ---------------- 具名内部类（d8 对 javac 嵌套匿名类有 bug，具名稳定） ---------------- */
    private class ToastRun implements Runnable {
        private final String msg;
        ToastRun(String msg) { this.msg = msg; }
        @Override public void run() {
            try { Toast.makeText(MainActivity.this, msg, Toast.LENGTH_LONG).show(); }
            catch (Exception ignored) { }
        }
    }

    private class OpenRun implements Runnable {
        private final String u;
        OpenRun(String u) { this.u = u; }
        @Override public void run() {
            try { startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(u))); }
            catch (Exception e) { toast("无法打开链接：" + u); }
        }
    }

    private class InstallRun implements Runnable {
        private final Uri uri;
        InstallRun(Uri uri) { this.uri = uri; }
        @Override public void run() {
            try {
                Intent i = new Intent(Intent.ACTION_VIEW);
                i.setDataAndType(uri, "application/vnd.android.package-archive");
                i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                startActivity(i);
            } catch (Exception e) { toast("无法拉起安装：请从浏览器下载安装"); }
        }
    }

    private class MyChrome extends WebChromeClient {
        @Override public boolean onShowFileChooser(WebView w, ValueCallback<Uri[]> cb,
                                                    FileChooserParams p) {
            if (fileCb != null) fileCb.onReceiveValue(null);
            fileCb = cb;
            Intent i = new Intent(Intent.ACTION_GET_CONTENT);
            i.addCategory(Intent.CATEGORY_OPENABLE);
            i.setType("*/*");
            startActivityForResult(Intent.createChooser(i, "选择文件"), 1);
            return true;
        }
        @Override public void onPermissionRequest(PermissionRequest request) {
            runOnUiThread(new PermRun(request));
        }
        /* 兜底：任何残留的 alert/confirm/prompt 都用 Material 对话框，别露出 file:// 标题 */
        private AlertDialog.Builder dlg() {
            return new AlertDialog.Builder(MainActivity.this,
                android.R.style.Theme_DeviceDefault_Dialog_Alert);
        }
        @Override public boolean onJsAlert(WebView v, String url, String msg, final JsResult r) {
            try {
                dlg().setTitle("DS 口袋").setMessage(msg)
                    .setPositiveButton("知道了", new DialogInterface.OnClickListener() {
                        @Override public void onClick(DialogInterface d, int w) { r.confirm(); }
                    })
                    .setOnCancelListener(new DialogInterface.OnCancelListener() {
                        @Override public void onCancel(DialogInterface d) { r.cancel(); }
                    }).show();
            } catch (Exception e) { r.confirm(); }
            return true;
        }
        @Override public boolean onJsConfirm(WebView v, String url, String msg, final JsResult r) {
            try {
                dlg().setTitle("DS 口袋").setMessage(msg)
                    .setPositiveButton("确定", new DialogInterface.OnClickListener() {
                        @Override public void onClick(DialogInterface d, int w) { r.confirm(); }
                    })
                    .setNegativeButton("取消", new DialogInterface.OnClickListener() {
                        @Override public void onClick(DialogInterface d, int w) { r.cancel(); }
                    })
                    .setOnCancelListener(new DialogInterface.OnCancelListener() {
                        @Override public void onCancel(DialogInterface d) { r.cancel(); }
                    }).show();
            } catch (Exception e) { r.cancel(); }
            return true;
        }
        @Override public boolean onJsPrompt(WebView v, String url, String msg, String def,
                                            final JsPromptResult r) {
            try {
                final android.widget.EditText et = new android.widget.EditText(MainActivity.this);
                et.setText(def == null ? "" : def);
                et.setSelection(et.getText().length());
                dlg().setTitle("DS 口袋").setMessage(msg).setView(et)
                    .setPositiveButton("确定", new DialogInterface.OnClickListener() {
                        @Override public void onClick(DialogInterface d, int w) {
                            r.confirm(et.getText().toString());
                        }
                    })
                    .setNegativeButton("取消", new DialogInterface.OnClickListener() {
                        @Override public void onClick(DialogInterface d, int w) { r.cancel(); }
                    })
                    .setOnCancelListener(new DialogInterface.OnCancelListener() {
                        @Override public void onCancel(DialogInterface d) { r.cancel(); }
                    }).show();
            } catch (Exception e) { r.cancel(); }
            return true;
        }
    }

    /* WebView 的 getUserMedia：已授权就 grant；未授权先弹系统授权，拿到结果再 grant */
    private class PermRun implements Runnable {
        private final PermissionRequest request;
        PermRun(PermissionRequest request) { this.request = request; }
        @Override public void run() {
            for (String r : request.getResources()) {
                if (PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(r)) {
                    if (micGranted()) {
                        try { request.grant(request.getResources()); } catch (Exception ignored) { }
                    } else if (!askedMic) {
                        pendingPerm = request;      // 授权弹窗返回后再决定 grant/deny
                        requestMic();
                    } else {
                        pendingPerm = request;      // 用户之前拒过：再申请一次
                        try {
                            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, 7);
                        } catch (Exception e) { try { request.deny(); } catch (Exception ignored) { } }
                    }
                    return;
                }
            }
            try { request.deny(); } catch (Exception ignored) { }
        }
    }

    private class AutoCheck implements Runnable {
        @Override public void run() { autoCheck(); }
    }

    private class MicRun implements Runnable {
        @Override public void run() {
            askedMic = false;                  // 允许再次弹出系统授权
            requestMic();
        }
    }

    private class SaveRun implements Runnable {
        private final String name; private final String text;
        SaveRun(String n, String t) { name = n; text = t; }
        @Override public void run() { saveText(name, text); }
    }

    private class SettingsRun implements Runnable {
        @Override public void run() {
            try {
                Intent i = new Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS);
                i.setData(Uri.parse("package:" + getPackageName()));
                i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                startActivity(i);
            } catch (Exception e) { toast("请手动到 系统设置 → 应用 → DS 口袋 → 权限 开启麦克风"); }
        }
    }

    /* ------------------------------------------------ JS 桥 */
    private class Bridge {
        @JavascriptInterface public void setPrefs(String json) {
            try (OutputStream o = new FileOutputStream(prefsFile())) {
                o.write(json.getBytes(StandardCharsets.UTF_8));
            } catch (Exception ignored) { }
        }
        @JavascriptInterface public String checkUpdate(String url) {
            String cur = versionOf(currentHtml());
            String remote = httpGet(url);
            return "{\"current\":\"" + jsonStr(cur) + "\",\"remote\":\""
                + jsonStr(versionOf(remote)) + "\",\"has\":" + (remote != null) + "}";
        }
        @JavascriptInterface public String applyUpdate(String url) {
            return selfUpdate(url) ? "ok" : "error";
        }
        @JavascriptInterface public String apkVersion() { return myVer; }
        @JavascriptInterface public boolean micGranted() { return MainActivity.this.micGranted(); }
        @JavascriptInterface public void reqMic() { runOnUiThread(new MicRun()); }
        @JavascriptInterface public void openAppSettings() { runOnUiThread(new SettingsRun()); }
        @JavascriptInterface public void saveFile(String name, String text) {
            runOnUiThread(new SaveRun(name, text));
        }
        @JavascriptInterface public void openUrl(String u) { openInBrowser(u); }
        @JavascriptInterface public void dlApk(String url) {
            downloadApk(url, JSDELIVR_APK_URL, DEFAULT_APK_URL);
        }
    }
}
