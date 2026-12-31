package ru.ipchanger.app

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.net.VpnService
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast

class MainActivity : Activity() {

    private val handler = Handler(Looper.getMainLooper())
    private val app: App get() = application as App

    private lateinit var ipText: TextView
    private lateinit var statusText: TextView
    private lateinit var serverText: TextView
    private lateinit var logText: TextView
    private lateinit var logScroll: ScrollView
    private lateinit var changeBtn: Button
    private lateinit var offBtn: Button

    @Volatile
    private var busy = false

    @Volatile
    private var connected = false

    @Volatile
    private var cachedNodes: List<Node> = emptyList()

    @Volatile
    private var cachedAt: Long = 0L

    private val logLines = ArrayList<String>()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(buildUi())
        appendLog("IP Changer ${BuildConfig.VERSION_NAME} · sing-box ${Core.version()}")
        if (Core.lastError != null) appendLog("Ядро: " + Core.lastError)
        requestNotificationPermission()
        refreshStatus()
    }

    override fun onResume() {
        super.onResume()
        autoCheckUpdates()
    }

    // ------------------------------------------------------------------
    // Интерфейс
    // ------------------------------------------------------------------
    private fun dp(v: Int): Int = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP, v.toFloat(), resources.displayMetrics
    ).toInt()

    private fun rounded(fill: Int, radiusDp: Int, stroke: Int? = null, strokeDp: Int = 1): GradientDrawable {
        val g = GradientDrawable()
        g.shape = GradientDrawable.RECTANGLE
        g.setColor(fill)
        g.cornerRadius = dp(radiusDp).toFloat()
        if (stroke != null) g.setStroke(dp(strokeDp), stroke)
        return g
    }

    private fun textView(text: String, sizeSp: Float, color: Int, bold: Boolean = false): TextView {
        val tv = TextView(this)
        tv.text = text
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, sizeSp)
        tv.setTextColor(color)
        if (bold) tv.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
        return tv
    }

    private fun buildUi(): View {
        val root = LinearLayout(this)
        root.orientation = LinearLayout.VERTICAL
        root.setBackgroundColor(Color.parseColor("#0B1220"))
        root.setPadding(dp(18), dp(20), dp(18), dp(20))

        // Заголовок
        val title = textView("IP Changer", 26f, Color.parseColor("#FFC857"), true)
        root.addView(title)
        val sub = textView("Смена публичного IP · v${BuildConfig.VERSION_NAME} · Android", 12f, Color.parseColor("#93A0BC"))
        root.addView(sub)

        val checkUpdatesLink = textView("⟳ Проверить обновления", 13f, Color.parseColor("#60A5FA"))
        checkUpdatesLink.setPadding(0, dp(8), 0, dp(4))
        checkUpdatesLink.setOnClickListener { checkUpdates(manual = true) }
        root.addView(checkUpdatesLink)

        // Предупреждение
        val warn = textView(
            "⚠ Бесплатные серверы — никуда не входите.\n" +
                "Только для сброса лимита DeepSeek V4.1 Flash 1214 Free.\n" +
                "Серверы чужие: банки, почта, личные аккаунты — не входить.",
            12.5f, Color.parseColor("#FFD27A")
        )
        warn.setBackground(rounded(Color.parseColor("#2A2110"), 12, Color.parseColor("#5A4415")))
        warn.setPadding(dp(12), dp(10), dp(12), dp(10))
        val warnLp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        warnLp.topMargin = dp(10)
        root.addView(warn, warnLp)

        // Карточка IP
        val card = LinearLayout(this)
        card.orientation = LinearLayout.VERTICAL
        card.setBackground(rounded(Color.parseColor("#141E33"), 16, Color.parseColor("#263A5C")))
        card.setPadding(dp(16), dp(14), dp(16), dp(14))
        val cardLp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        cardLp.topMargin = dp(14)
        root.addView(card, cardLp)

        card.addView(textView("ТЕКУЩИЙ IP", 11f, Color.parseColor("#93A0BC"), true))
        ipText = textView("…", 30f, Color.parseColor("#F1F5FF"), true)
        ipText.setPadding(0, dp(2), 0, dp(2))
        card.addView(ipText)
        statusText = textView("VPN выключен", 13f, Color.parseColor("#93A0BC"))
        card.addView(statusText)
        serverText = textView("", 11.5f, Color.parseColor("#7C8BA8"))
        serverText.setPadding(0, dp(4), 0, 0)
        card.addView(serverText)

        // Кнопки
        changeBtn = Button(this)
        changeBtn.text = "⇄ Сменить IP"
        changeBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
        changeBtn.setTextColor(Color.parseColor("#1A1408"))
        changeBtn.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
        changeBtn.isAllCaps = false
        changeBtn.background = rounded(Color.parseColor("#FFC857"), 14)
        changeBtn.setOnClickListener { onChangeClicked() }
        val btnLp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(54))
        btnLp.topMargin = dp(16)
        root.addView(changeBtn, btnLp)

        offBtn = Button(this)
        offBtn.text = "Вернуть основной IP"
        offBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
        offBtn.setTextColor(Color.parseColor("#F1F5FF"))
        offBtn.isAllCaps = false
        offBtn.background = rounded(Color.parseColor("#1E293B"), 14, Color.parseColor("#334155"))
        offBtn.setOnClickListener { disconnect() }
        val offLp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(48))
        offLp.topMargin = dp(10)
        root.addView(offBtn, offLp)

        // Журнал
        val logTitle = textView("ЖУРНАЛ", 11f, Color.parseColor("#93A0BC"), true)
        logTitle.setPadding(0, dp(16), 0, dp(6))
        root.addView(logTitle)

        logScroll = ScrollView(this)
        logScroll.setBackground(rounded(Color.parseColor("#0E1628"), 12, Color.parseColor("#1E2A44")))
        val logLp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(200))
        root.addView(logScroll, logLp)

        logText = TextView(this)
        logText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
        logText.setTextColor(Color.parseColor("#B6C2DA"))
        logText.typeface = Typeface.MONOSPACE
        logText.setPadding(dp(10), dp(8), dp(10), dp(8))
        logText.setTextIsSelectable(true)
        logScroll.addView(logText)

        val scroll = ScrollView(this)
        scroll.setBackgroundColor(Color.parseColor("#0B1220"))
        scroll.isFillViewport = true
        scroll.addView(root)
        return scroll
    }

    private fun post(block: () -> Unit) {
        handler.post { try { block() } catch (_: Throwable) {} }
    }

    private fun appendLog(line: String) {
        post {
            val ts = android.text.format.DateFormat.format("HH:mm:ss", System.currentTimeMillis()).toString()
            logLines.add("[$ts] $line")
            while (logLines.size > 200) logLines.removeAt(0)
            logText.text = logLines.joinToString("\n")
            logScroll.post { logScroll.fullScroll(View.FOCUS_DOWN) }
        }
    }

    private fun setStatus(text: String, color: Int = Color.parseColor("#93A0BC")) {
        post {
            statusText.text = text
            statusText.setTextColor(color)
        }
    }

    private fun setBusyUi(value: Boolean) {
        post {
            changeBtn.isEnabled = !value
            offBtn.isEnabled = !value
            changeBtn.alpha = if (value) 0.6f else 1f
            offBtn.alpha = if (value) 0.6f else 1f
            changeBtn.text = if (connected && !value) "⇄ Сменить IP ещё раз" else "⇄ Сменить IP"
        }
    }

    private fun toast(msg: String) {
        post { Toast.makeText(this, msg, Toast.LENGTH_SHORT).show() }
    }

    // ------------------------------------------------------------------
    // Разрешения
    // ------------------------------------------------------------------
    private fun requestNotificationPermission() {
        if (Build.VERSION.SDK_INT >= 33) {
            try {
                if (checkSelfPermission("android.permission.POST_NOTIFICATIONS") !=
                    android.content.pm.PackageManager.PERMISSION_GRANTED
                ) {
                    requestPermissions(arrayOf("android.permission.POST_NOTIFICATIONS"), REQ_NOTIF)
                }
            } catch (_: Throwable) {
            }
        }
    }

    private fun onChangeClicked() {
        if (busy) {
            appendLog("Подождите, операция уже выполняется…")
            return
        }
        val prep = VpnService.prepare(this)
        if (prep != null) {
            try {
                startActivityForResult(prep, REQ_VPN)
            } catch (e: Throwable) {
                appendLog("Не удалось запросить разрешение VPN: ${e.message}")
            }
        } else {
            startChange()
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == REQ_VPN) {
            if (resultCode == RESULT_OK) {
                startChange()
            } else {
                appendLog("Без разрешения VPN сменить IP невозможно.")
                setStatus("Нужно разрешение VPN", Color.parseColor("#F87171"))
            }
        }
    }

    // ------------------------------------------------------------------
    // Смена IP
    // ------------------------------------------------------------------
    private fun startChange() {
        if (busy) return
        busy = true
        setBusyUi(true)
        Thread({ changeIpWorker() }, "change-ip").start()
    }

    private fun shortLabel(n: Node): String {
        val s = n.display
        return if (s.length > 70) s.substring(0, 70) + "…" else s
    }

    private fun waitStopped(timeoutMs: Long) {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline && IpChangerVpnService.instance != null) {
            Thread.sleep(120)
        }
    }

    private fun stopVpnAndWait(timeoutMs: Long) {
        IpChangerVpnService.stop(app)
        waitStopped(timeoutMs)
    }

    private fun waitStarted(timeoutMs: Long): Boolean {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            val svc = IpChangerVpnService.instance
            if (svc != null && svc.coreStarted) return true
            if (IpChangerVpnService.lastError != null) return false
            Thread.sleep(150)
        }
        return false
    }

    private fun changeIpWorker() {
        try {
            appendLog("Смена IP…")
            if (IpChangerVpnService.instance != null) {
                setStatus("Отключаю текущий сервер…")
                stopVpnAndWait(6000)
            }
            connected = false
            val realIp = IpProbe.publicIp(true)
            appendLog("IP провайдера: " + (realIp ?: "не определён"))

            if (cachedNodes.isEmpty() || System.currentTimeMillis() - cachedAt > 15 * 60_000L) {
                setStatus("Обновляю подписку…")
                val links = Subscriptions.fetchLinks { line -> appendLog(line) }
                cachedNodes = Subscriptions.parseAll(links)
                cachedAt = System.currentTimeMillis()
                appendLog("Разобрано серверов: ${cachedNodes.size}")
            }
            if (cachedNodes.isEmpty()) {
                throw RuntimeException("не удалось получить список бесплатных серверов")
            }

            setStatus("Проверяю серверы…")
            val alive = IpProbe.probeAlive(cachedNodes, 90, 10, 16)
            appendLog("Доступно серверов: ${alive.size}")
            if (alive.isEmpty()) {
                throw RuntimeException("серверы недоступны — проверьте подключение к интернету")
            }

            var attempt = 0
            var lastReason = ""
            for (node in alive) {
                attempt++
                setStatus("Подключаюсь (попытка $attempt из ${alive.size})…")
                appendLog("Пробую: ${shortLabel(node)}")
                val cfg = SingBoxConfig.buildTunConfig(node)
                IpChangerVpnService.lastError = null
                IpChangerVpnService.start(app, cfg)
                if (!waitStarted(9000)) {
                    lastReason = IpChangerVpnService.lastError ?: "ядро не запустилось"
                    appendLog("  не запустилось: $lastReason")
                    stopVpnAndWait(4000)
                    continue
                }
                var exit: String? = null
                val deadline = System.currentTimeMillis() + 9000
                while (System.currentTimeMillis() < deadline) {
                    if (IpChangerVpnService.instance == null) break
                    exit = IpProbe.publicIp(false, 3500)
                    if (exit != null) break
                    Thread.sleep(400)
                }
                if (exit != null && exit != realIp) {
                    connected = true
                    val server = shortLabel(node)
                    post {
                        ipText.text = exit
                        serverText.text = "Сервер: $server"
                    }
                    setStatus("VPN подключён · IP изменён", Color.parseColor("#4ADE80"))
                    appendLog("Готово: IP изменён ${realIp ?: "?"} → $exit")
                    return
                }
                lastReason = if (exit == null) "нет ответа через туннель" else "IP не изменился ($exit)"
                appendLog("  не подошёл: $lastReason")
                stopVpnAndWait(4000)
            }
            throw RuntimeException("не удалось подобрать рабочий сервер ($lastReason)")
        } catch (e: Throwable) {
            val msg = e.message ?: e.toString()
            appendLog("Ошибка: $msg")
            setStatus("Ошибка: $msg", Color.parseColor("#F87171"))
            try {
                stopVpnAndWait(3000)
            } catch (_: Throwable) {
            }
            connected = false
        } finally {
            busy = false
            setBusyUi(false)
        }
    }

    private fun disconnect() {
        if (busy) return
        busy = true
        setBusyUi(true)
        Thread({
            try {
                setStatus("Отключаю VPN…")
                stopVpnAndWait(6000)
                connected = false
                val ip = IpProbe.publicIp(true)
                post {
                    ipText.text = ip ?: "—"
                    serverText.text = ""
                }
                setStatus("VPN выключен", Color.parseColor("#93A0BC"))
                appendLog("VPN выключен. IP: " + (ip ?: "не определён"))
            } catch (e: Throwable) {
                appendLog("Ошибка отключения: ${e.message}")
            } finally {
                busy = false
                setBusyUi(false)
            }
        }, "vpn-off").start()
    }

    private fun refreshStatus() {
        Thread({
            try {
                val svc = IpChangerVpnService.instance
                val active = svc != null && svc.coreStarted
                val ip = if (active) IpProbe.publicIp(false) ?: IpProbe.publicIp(true) else IpProbe.publicIp(true)
                connected = active
                post {
                    ipText.text = ip ?: "—"
                    if (!active) {
                        statusText.text = "VPN выключен"
                        statusText.setTextColor(Color.parseColor("#93A0BC"))
                        serverText.text = ""
                    } else {
                        statusText.text = "VPN подключён"
                        statusText.setTextColor(Color.parseColor("#4ADE80"))
                    }
                    setBusyUi(false)
                }
            } catch (e: Throwable) {
                appendLog("Не удалось обновить статус: ${e.message}")
            }
        }, "refresh").start()
    }

    // ------------------------------------------------------------------
    // Обновления
    // ------------------------------------------------------------------
    private fun autoCheckUpdates() {
        // При каждом открытии приложения проверяем обновления через интернет,
        // даже если недавно проверяли или ранее нажимали «Позже».
        checkUpdates(manual = false)
    }

    private fun checkUpdates(manual: Boolean) {
        if (UpdateChecker.repo().isEmpty()) {
            if (manual) toast("Репозиторий обновлений не задан в сборке")
            return
        }
        if (manual) appendLog("Проверяю обновления…")
        Thread({
            try {
                val info = UpdateChecker.check(app)
                UpdateChecker.markChecked(app)
                if (info == null) {
                    if (manual) toast("У вас последняя версия")
                    return@Thread
                }
                if (!manual && info.version == UpdateChecker.skipped(app)) {
                    appendLog("Обновление ${info.version} ранее отложено — при новом запуске предлагаю снова")
                }
                post { showUpdateDialog(info) }
            } catch (e: Throwable) {
                appendLog("Не удалось проверить обновления: ${e.message}")
                if (manual) toast("Не удалось проверить обновления")
            }
        }, "update-check").start()
    }

    private fun showUpdateDialog(info: UpdateInfo) {
        if (isFinishing) return
        UpdateChecker.markNotified(app, info.version)
        val msg = buildString {
            append("Версия ${info.version}\n\n")
            if (info.notes.isNotBlank()) append(info.notes.take(1800))
            append("\n\nСкачать APK и установить?")
        }
        val dlg = AlertDialog.Builder(this)
            .setTitle("Доступно обновление")
            .setMessage(msg)
            .setPositiveButton("Обновить", null)
            .setNegativeButton("Позже", null)
            .create()
        dlg.setOnShowListener {
            dlg.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                dlg.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = false
                dlg.getButton(AlertDialog.BUTTON_NEGATIVE).isEnabled = false
                dlg.setMessage("Загрузка обновления… 0%")
                Thread({
                    try {
                        val apk = UpdateChecker.download(app, info) { pct ->
                            post { dlg.setMessage("Загрузка обновления… $pct%") }
                        }
                        post {
                            dlg.dismiss()
                            appendLog("Обновление скачано: ${apk.name}")
                            try {
                                UpdateChecker.install(app, apk)
                            } catch (e: Throwable) {
                                appendLog("Не удалось открыть установщик: ${e.message}")
                                openInstallPermission()
                            }
                        }
                    } catch (e: Throwable) {
                        val err = e.message ?: e.toString()
                        appendLog("Ошибка загрузки обновления: $err")
                        post {
                            dlg.setMessage("Ошибка загрузки: $err")
                            dlg.getButton(AlertDialog.BUTTON_NEGATIVE).isEnabled = true
                            dlg.getButton(AlertDialog.BUTTON_NEGATIVE).setText("Закрыть")
                        }
                    }
                }, "update-download").start()
            }
            dlg.getButton(AlertDialog.BUTTON_NEGATIVE).setOnClickListener {
                UpdateChecker.skip(app, info.version)
                dlg.dismiss()
            }
        }
        dlg.show()
    }

    private fun openInstallPermission() {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                val i = Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:$packageName"))
                startActivity(i)
                toast("Разрешите установку из этого источника и откройте APK ещё раз")
            }
        } catch (e: Throwable) {
            toast("Не удалось открыть настройки установки: ${e.message}")
        }
    }

    companion object {
        private const val REQ_VPN = 1001
        private const val REQ_NOTIF = 1002
    }
}
