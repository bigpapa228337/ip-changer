package ru.ipchanger.app

import android.content.Context
import io.nekohasekai.libbox.Libbox
import io.nekohasekai.libbox.SetupOptions
import java.io.File

/**
 * Инициализация ядра sing-box (libbox 1.14.12).
 * Должна быть выполнена один раз до создания CommandServer.
 */
object Core {
    @Volatile
    var ready: Boolean = false
        private set

    @Volatile
    var lastError: String? = null

    @Synchronized
    fun init(ctx: Context) {
        if (ready) return
        val base = ctx.filesDir
        val working = File(base, "working").apply { mkdirs() }
        val temp = File(ctx.cacheDir, "temp").apply { mkdirs() }
        val opt = SetupOptions()
        opt.setBasePath(base.absolutePath)
        opt.setWorkingPath(working.absolutePath)
        opt.setTempPath(temp.absolutePath)
        opt.setFixAndroidStack(true)
        opt.setCommandServerListenPort(0)
        opt.setCommandServerSecret("")
        opt.setLogMaxLines(3000L)
        opt.setDebug(false)
        opt.setCrashReportSource("IPChanger")
        opt.setAppVersion(BuildConfig.VERSION_CODE.toString())
        opt.setAppMarketingVersion(BuildConfig.VERSION_NAME)
        opt.setOomKillerEnabled(false)
        Libbox.setup(opt)
        ready = true
        lastError = null
    }

    fun version(): String = try {
        Libbox.version()
    } catch (e: Throwable) {
        "?"
    }
}
