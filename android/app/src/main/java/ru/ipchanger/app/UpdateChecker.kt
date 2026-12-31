package ru.ipchanger.app

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.net.Uri
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

data class UpdateInfo(
    val version: String,
    val notes: String,
    val assetName: String,
    val sha256: String,
)

/**
 * Проверка обновлений через GitHub Releases (latest.json -> запасной путь GitHub API),
 * загрузка APK, проверка SHA-256 и запуск системного установщика.
 */
object UpdateChecker {
    private const val PREFS = "ipchanger"
    private const val KEY_SKIPPED = "skipped_version"
    private const val KEY_LAST_CHECK = "last_update_check"
    private const val KEY_LAST_NOTIFIED = "last_notified_version"

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun repo(): String {
        val r = BuildConfig.UPDATE_REPO.trim().trim('/')
        return if (Regex("[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+").matches(r)) r else ""
    }

    fun skipped(ctx: Context): String = prefs(ctx).getString(KEY_SKIPPED, "") ?: ""
    fun skip(ctx: Context, version: String) {
        prefs(ctx).edit().putString(KEY_SKIPPED, version).apply()
    }

    fun lastCheck(ctx: Context): Long = prefs(ctx).getLong(KEY_LAST_CHECK, 0L)
    fun markChecked(ctx: Context) {
        prefs(ctx).edit().putLong(KEY_LAST_CHECK, System.currentTimeMillis()).apply()
    }

    fun lastNotified(ctx: Context): String = prefs(ctx).getString(KEY_LAST_NOTIFIED, "") ?: ""
    fun markNotified(ctx: Context, version: String) {
        prefs(ctx).edit().putString(KEY_LAST_NOTIFIED, version).apply()
    }

    fun parseVersion(v: String): List<Int> {
        val core = v.trim().removePrefix("v").removePrefix("V").substringBefore('-').substringBefore('+')
        val parts = core.split('.').map { it.toIntOrNull() ?: 0 }.toMutableList()
        while (parts.size < 3) parts.add(0)
        return parts
    }

    fun isNewer(remote: String, current: String): Boolean {
        val a = parseVersion(remote)
        val b = parseVersion(current)
        for (i in 0 until maxOf(a.size, b.size)) {
            val x = a.getOrElse(i) { 0 }
            val y = b.getOrElse(i) { 0 }
            if (x != y) return x > y
        }
        return false
    }

    private fun getText(url: String, timeoutMs: Int = 10000): String {
        val conn = URL(url).openConnection() as HttpURLConnection
        try {
            conn.connectTimeout = timeoutMs
            conn.readTimeout = timeoutMs
            conn.instanceFollowRedirects = true
            conn.setRequestProperty("User-Agent", "IPChanger/${BuildConfig.VERSION_NAME} (Android)")
            conn.setRequestProperty("Accept", "application/json")
            val code = conn.responseCode
            if (code !in 200..299) throw RuntimeException("HTTP $code")
            return conn.inputStream.use { it.readBytes().toString(Charsets.UTF_8) }
        } finally {
            conn.disconnect()
        }
    }

    /** Проверяет наличие новой версии. null — обновлений нет или репозиторий не задан. */
    fun check(ctx: Context): UpdateInfo? {
        val repo = repo()
        if (repo.isEmpty()) return null
        val base = "https://github.com/$repo/releases/latest/download"
        var firstErr: Throwable? = null
        val text: String? = try {
            getText("$base/latest.json")
        } catch (e: Throwable) {
            firstErr = e
            null
        }
        if (text == null) {
            try {
                val api = JSONObject(getText("https://api.github.com/repos/$repo/releases/latest"))
                val tag = api.optString("tag_name", "").removePrefix("v")
                if (tag.isEmpty() || !isNewer(tag, BuildConfig.VERSION_NAME)) return null
                val assets = api.optJSONArray("assets")
                var name = ""
                var sha = ""
                if (assets != null) {
                    for (i in 0 until assets.length()) {
                        val a = assets.getJSONObject(i)
                        val n = a.optString("name", "")
                        if (n.endsWith("-android.apk")) {
                            name = n
                            sha = a.optString("digest", "").removePrefix("sha256:")
                            break
                        }
                    }
                }
                if (name.isEmpty()) return null
                return UpdateInfo(tag, api.optString("body", ""), name, sha)
            } catch (e: Throwable) {
                throw firstErr ?: e
            }
        }
        val d = JSONObject(text)
        val ver = d.optString("version", "").removePrefix("v")
        if (ver.isEmpty() || !isNewer(ver, BuildConfig.VERSION_NAME)) return null
        val asset = d.optJSONObject("assets")?.optJSONObject("android") ?: return null
        val name = asset.optString("name", "")
        if (name.isEmpty()) return null
        return UpdateInfo(ver, d.optString("notes", ""), name, asset.optString("sha256", ""))
    }

    private fun sha256(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { inp ->
            val buf = ByteArray(1 shl 16)
            while (true) {
                val n = inp.read(buf)
                if (n < 0) break
                md.update(buf, 0, n)
            }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    /** Скачивает APK в cacheDir/updates и проверяет SHA-256. */
    fun download(ctx: Context, info: UpdateInfo, onProgress: (Int) -> Unit = {}): File {
        val repo = repo()
        if (repo.isEmpty()) throw RuntimeException("репозиторий обновлений не задан")
        val dir = File(ctx.cacheDir, "updates").apply { mkdirs() }
        val safeName = info.assetName.replace(Regex("[^A-Za-z0-9._-]"), "_")
        val target = File(dir, safeName)
        if (target.isFile && target.length() > 0 && info.sha256.isNotBlank() &&
            sha256(target).equals(info.sha256, ignoreCase = true)
        ) {
            onProgress(100)
            return target
        }
        val url = "https://github.com/$repo/releases/download/v${info.version}/${info.assetName}"
        val tmp = File(dir, safeName + ".part")
        val conn = URL(url).openConnection() as HttpURLConnection
        try {
            conn.connectTimeout = 15000
            conn.readTimeout = 30000
            conn.instanceFollowRedirects = true
            conn.setRequestProperty("User-Agent", "IPChanger/${BuildConfig.VERSION_NAME} (Android)")
            conn.setRequestProperty("Accept", "application/octet-stream")
            val code = conn.responseCode
            if (code !in 200..299) throw RuntimeException("HTTP $code")
            val total = conn.contentLengthLong
            var done = 0L
            var lastPct = -1
            conn.inputStream.use { inp ->
                FileOutputStream(tmp).use { out ->
                    val buf = ByteArray(1 shl 16)
                    while (true) {
                        val n = inp.read(buf)
                        if (n < 0) break
                        out.write(buf, 0, n)
                        done += n
                        if (total > 0) {
                            val pct = (done * 100 / total).toInt().coerceIn(0, 100)
                            if (pct != lastPct) {
                                lastPct = pct
                                onProgress(pct)
                            }
                        }
                    }
                }
            }
        } catch (e: Throwable) {
            try {
                tmp.delete()
            } catch (_: Throwable) {
            }
            throw e
        } finally {
            conn.disconnect()
        }
        if (info.sha256.isNotBlank()) {
            val got = sha256(tmp)
            if (!got.equals(info.sha256, ignoreCase = true)) {
                tmp.delete()
                throw RuntimeException("файл повреждён (SHA-256 не совпадает)")
            }
        }
        if (target.exists()) target.delete()
        if (!tmp.renameTo(target)) {
            tmp.copyTo(target, overwrite = true)
            tmp.delete()
        }
        onProgress(100)
        return target
    }

    /** Открывает системный установщик APK через FileProvider. */
    fun install(ctx: Context, apk: File) {
        val uri: Uri = FileProvider.getUriForFile(ctx, "${ctx.packageName}.files", apk)
        val intent = Intent(Intent.ACTION_VIEW)
            .setDataAndType(uri, "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        if (ctx !is Activity) intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        ctx.startActivity(intent)
    }
}
