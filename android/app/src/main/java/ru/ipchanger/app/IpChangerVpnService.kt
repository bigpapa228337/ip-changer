package ru.ipchanger.app

import android.app.Notification
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.IpPrefix
import android.net.VpnService
import android.os.Build
import android.os.ParcelFileDescriptor
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import io.nekohasekai.libbox.BridgeOptions
import io.nekohasekai.libbox.BridgeSession
import io.nekohasekai.libbox.CommandServer
import io.nekohasekai.libbox.CommandServerHandler
import io.nekohasekai.libbox.ConnectionOwner
import io.nekohasekai.libbox.InterfaceUpdateListener
import io.nekohasekai.libbox.Libbox
import io.nekohasekai.libbox.LocalDNSTransport
import io.nekohasekai.libbox.NeighborUpdateListener
import io.nekohasekai.libbox.NetworkInterface as LibboxNetworkInterface
import io.nekohasekai.libbox.NetworkInterfaceIterator
import io.nekohasekai.libbox.Notification as LibboxNotification
import io.nekohasekai.libbox.OverrideOptions
import io.nekohasekai.libbox.PlatformInterface
import io.nekohasekai.libbox.PlatformUser
import io.nekohasekai.libbox.RoutePrefix
import io.nekohasekai.libbox.ShellSession
import io.nekohasekai.libbox.StringIterator
import io.nekohasekai.libbox.SystemProxyStatus
import io.nekohasekai.libbox.TunOptions
import io.nekohasekai.libbox.WIFIState
import java.net.InetAddress
import java.net.Socket

/**
 * VPN-сервис: TUN-адаптер (VpnService) + ядро sing-box (libbox) + CommandServer.
 *
 * Сервис реализует PlatformInterface (открывает TUN, защищает сокеты ядра,
 * сообщает ядру интерфейс сети по умолчанию) и CommandServerHandler.
 */
class IpChangerVpnService : VpnService(), PlatformInterface, CommandServerHandler {

    private var server: CommandServer? = null
    private var tunFd: ParcelFileDescriptor? = null
    private var netCallback: ConnectivityManager.NetworkCallback? = null
    private var listener: InterfaceUpdateListener? = null

    @Volatile
    var coreStarted: Boolean = false
        private set

    override fun onCreate() {
        super.onCreate()
        instance = this
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopVpn()
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_START -> {
                val config = intent.getStringExtra(EXTRA_CONFIG)
                if (config.isNullOrBlank()) {
                    lastError = "пустой конфиг"
                    stopSelf()
                    return START_NOT_STICKY
                }
                startForegroundSafe("Подключение…")
                Thread({ startCore(config) }, "vpn-start").start()
                return START_NOT_STICKY
            }
        }
        return START_NOT_STICKY
    }

    private fun startCore(config: String) {
        try {
            Core.init(this)
            synchronized(this) {
                if (server == null) {
                    val srv = Libbox.newCommandServer(this, this)
                    srv.start()
                    server = srv
                }
                server!!.startOrReloadService(config, OverrideOptions())
                coreStarted = true
                lastError = null
            }
            Log.i(TAG, "sing-box started, tun=" + (tunFd != null))
        } catch (e: Throwable) {
            Log.e(TAG, "startCore failed", e)
            lastError = e.message ?: e.toString()
            coreStarted = false
            try {
                stopVpn()
            } catch (_: Throwable) {
            }
            stopSelf()
        }
    }

    /** Полное отключение: закрывает сервис ядра и TUN. */
    fun stopVpn() {
        coreStarted = false
        synchronized(this) {
            val srv = server
            server = null
            if (srv != null) {
                try {
                    srv.closeService()
                } catch (e: Throwable) {
                    Log.w(TAG, "closeService: " + e.message)
                }
                try {
                    srv.close()
                } catch (e: Throwable) {
                    Log.w(TAG, "close: " + e.message)
                }
            }
            try {
                tunFd?.close()
            } catch (_: Throwable) {
            }
            tunFd = null
        }
        try {
            closeDefaultInterfaceMonitor(null)
        } catch (_: Throwable) {
        }
        try {
            ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        } catch (_: Throwable) {
        }
        if (instance === this) instance = null
    }

    override fun onRevoke() {
        stopVpn()
        stopSelf()
        super.onRevoke()
    }

    override fun onDestroy() {
        stopVpn()
        super.onDestroy()
    }

    // ------------------------------------------------------------------
    // Уведомление foreground-сервиса
    // ------------------------------------------------------------------
    private fun startForegroundSafe(text: String) {
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notif: Notification = NotificationCompat.Builder(this, App.CHANNEL_STATUS)
            .setSmallIcon(R.mipmap.ic_launcher)
            .setContentTitle("IP Changer")
            .setContentText(text)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setContentIntent(open)
            .build()
        val type = if (Build.VERSION.SDK_INT >= 34) ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE else 0
        try {
            ServiceCompat.startForeground(this, NOTIF_ID, notif, type)
        } catch (e: Throwable) {
            Log.w(TAG, "startForeground: " + e.message)
        }
    }

    // ------------------------------------------------------------------
    // PlatformInterface
    // ------------------------------------------------------------------
    override fun usePlatformAutoDetectInterfaceControl(): Boolean = true

    override fun autoDetectInterfaceControl(fd: Int) {
        try {
            protect(fd)
        } catch (e: Throwable) {
            Log.w(TAG, "protect(fd) failed: " + e.message)
        }
    }

    override fun openTun(options: TunOptions): Int {
        if (prepare(this) != null) error("android: нет разрешения VPN")

        val builder = Builder()
            .setSession("IP Changer")
            .setMtu(options.getMTU())

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            builder.setMetered(false)
        }
        builder.allowBypass()

        val inet4Address = options.getInet4Address()
        val addrs4 = ArrayList<RoutePrefix>()
        while (inet4Address.hasNext()) {
            val a = inet4Address.next()
            addrs4.add(a)
            builder.addAddress(a.address(), a.prefix())
        }
        val inet6Address = options.getInet6Address()
        val addrs6 = ArrayList<RoutePrefix>()
        while (inet6Address.hasNext()) {
            val a = inet6Address.next()
            addrs6.add(a)
            builder.addAddress(a.address(), a.prefix())
        }

        if (options.getAutoRoute()) {
            val dnsMode = options.getDNSMode()?.getValue() ?: ""
            if (dnsMode != "disabled") {
                val dns = options.getDNSServerAddress()
                while (dns.hasNext()) {
                    builder.addDnsServer(dns.next())
                }
            }

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                val r4 = options.getInet4RouteAddress()
                val list4 = ArrayList<RoutePrefix>()
                while (r4.hasNext()) list4.add(r4.next())
                if (list4.isNotEmpty()) {
                    for (a in list4) builder.addRoute(a.toIpPrefix())
                } else if (addrs4.isNotEmpty()) {
                    builder.addRoute("0.0.0.0", 0)
                }

                val r6 = options.getInet6RouteAddress()
                val list6 = ArrayList<RoutePrefix>()
                while (r6.hasNext()) list6.add(r6.next())
                if (list6.isNotEmpty()) {
                    for (a in list6) builder.addRoute(a.toIpPrefix())
                } else if (addrs6.isNotEmpty()) {
                    builder.addRoute("::", 0)
                }

                val ex4 = options.getInet4RouteExcludeAddress()
                while (ex4.hasNext()) builder.excludeRoute(ex4.next().toIpPrefix())
                val ex6 = options.getInet6RouteExcludeAddress()
                while (ex6.hasNext()) builder.excludeRoute(ex6.next().toIpPrefix())
            } else {
                val r4 = options.getInet4RouteRange()
                while (r4.hasNext()) {
                    val a = r4.next()
                    builder.addRoute(a.address(), a.prefix())
                }
                val r6 = options.getInet6RouteRange()
                while (r6.hasNext()) {
                    val a = r6.next()
                    builder.addRoute(a.address(), a.prefix())
                }
            }

            val inc = options.getIncludePackage()
            while (inc.hasNext()) {
                try {
                    builder.addAllowedApplication(inc.next())
                } catch (_: Throwable) {
                }
            }
            val exc = options.getExcludePackage()
            while (exc.hasNext()) {
                try {
                    builder.addDisallowedApplication(exc.next())
                } catch (_: Throwable) {
                }
            }
        }

        val pfd = builder.establish() ?: error("android: VPN не разрешён или отозван")
        tunFd = pfd
        return pfd.fd
    }

    private fun RoutePrefix.toIpPrefix(): IpPrefix {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            IpPrefix(InetAddress.getByName(address()), prefix())
        } else {
            throw IllegalStateException("IpPrefix требует Android 13+")
        }
    }

    override fun startDefaultInterfaceMonitor(listener: InterfaceUpdateListener) {
        this.listener = listener
        val cm = getSystemService(ConnectivityManager::class.java)
        reportDefaultInterface(listener)
        if (netCallback == null && cm != null) {
            val cb = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    reportDefaultInterface(listener)
                }

                override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
                    reportDefaultInterface(listener)
                }

                override fun onLost(network: Network) {
                    reportDefaultInterface(listener)
                }
            }
            try {
                cm.registerDefaultNetworkCallback(cb)
                netCallback = cb
            } catch (e: Throwable) {
                Log.w(TAG, "registerDefaultNetworkCallback: " + e.message)
            }
        }
    }

    private fun reportDefaultInterface(listener: InterfaceUpdateListener) {
        try {
            val cm = getSystemService(ConnectivityManager::class.java) ?: return
            var nw: Network? = cm.activeNetwork
            val caps = if (nw != null) cm.getNetworkCapabilities(nw) else null
            if (caps == null || caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) {
                nw = null
                for (n in cm.allNetworks) {
                    val c = cm.getNetworkCapabilities(n) ?: continue
                    if (!c.hasTransport(NetworkCapabilities.TRANSPORT_VPN) &&
                        c.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    ) {
                        nw = n
                        break
                    }
                }
            }
            val lp = if (nw != null) cm.getLinkProperties(nw) else null
            val name = lp?.interfaceName
            if (name != null) {
                val idx = try {
                    java.net.NetworkInterface.getByName(name)?.index ?: -1
                } catch (_: Throwable) {
                    -1
                }
                if (idx > 0) {
                    listener.updateDefaultInterface(name, idx, false, false)
                } else {
                    listener.updateDefaultInterface("", -1, false, false)
                }
            } else {
                listener.updateDefaultInterface("", -1, false, false)
            }
        } catch (e: Throwable) {
            Log.w(TAG, "reportDefaultInterface: " + e.message)
        }
    }

    override fun closeDefaultInterfaceMonitor(listener: InterfaceUpdateListener?) {
        val cm = getSystemService(ConnectivityManager::class.java)
        val cb = netCallback
        netCallback = null
        if (cb != null && cm != null) {
            try {
                cm.unregisterNetworkCallback(cb)
            } catch (_: Throwable) {
            }
        }
        this.listener = null
        try {
            listener?.close()
        } catch (_: Throwable) {
        }
    }

    override fun getInterfaces(): NetworkInterfaceIterator {
        return object : NetworkInterfaceIterator {
            override fun hasNext(): Boolean = false
            override fun next(): LibboxNetworkInterface? = null
        }
    }

    override fun findConnectionOwner(
        ipProtocol: Int,
        sourceAddress: String,
        sourcePort: Int,
        destinationAddress: String,
        destinationPort: Int
    ): ConnectionOwner? = null

    override fun sendNotification(notification: LibboxNotification?) {
        // Ядро может присылать служебные уведомления — не показываем.
    }

    override fun cancelNotification(identifier: String?, typeID: Int) {}

    override fun registerMyInterface(name: String?) {}

    override fun clearDNSCache() {}

    override fun localDNSTransport(): LocalDNSTransport? = null

    override fun underAppStore(): Boolean = false

    override fun underNetworkExtension(): Boolean = false

    override fun includeAllNetworks(): Boolean = false

    override fun usePlatformBridge(): Boolean = false

    override fun usePlatformShell(): Boolean = false

    override fun checkPlatformShell() {
        throw UnsupportedOperationException("shell не поддерживается")
    }

    override fun openShellSession(
        user: PlatformUser?,
        command: String?,
        environ: StringIterator?,
        term: String?,
        rows: Int,
        cols: Int
    ): ShellSession? = null

    override fun lookupUser(username: String?): PlatformUser? = null

    override fun readSystemSSHHostKey(): String = ""

    override fun lookupSFTPServer(): String = ""

    override fun tailscaleHostname(): String = ""

    override fun readWIFIState(): WIFIState? = null

    override fun startNeighborMonitor(listener: NeighborUpdateListener?) {}

    override fun closeNeighborMonitor(listener: NeighborUpdateListener?) {
        try {
            listener?.close()
        } catch (_: Throwable) {
        }
    }

    override fun createBridge(options: BridgeOptions?): BridgeSession? = null

    // ------------------------------------------------------------------
    // CommandServerHandler
    // ------------------------------------------------------------------
    override fun serviceStop() {
        Thread({
            stopVpn()
            stopSelf()
        }, "vpn-stop").start()
    }

    override fun serviceReload() {}

    override fun getSystemProxyStatus(): SystemProxyStatus {
        val st = SystemProxyStatus()
        st.setAvailable(false)
        st.setEnabled(false)
        return st
    }

    override fun setSystemProxyEnabled(enabled: Boolean) {}

    override fun connectSSHAgent(): Int = -1

    override fun triggerNativeCrash() {}

    override fun writeDebugMessage(message: String?) {
        if (!message.isNullOrBlank()) Log.d(TAG, message)
    }

    companion object {
        private const val TAG = "IPChangerVpn"
        private const val NOTIF_ID = 7001
        const val ACTION_START = "ru.ipchanger.app.action.START"
        const val ACTION_STOP = "ru.ipchanger.app.action.STOP"
        const val EXTRA_CONFIG = "config"

        @Volatile
        var instance: IpChangerVpnService? = null

        @Volatile
        var lastError: String? = null

        /** Защищает сокет от VPN-туннеля (если сервис запущен). */
        fun protectSocket(socket: Socket) {
            try {
                instance?.protect(socket)
            } catch (_: Throwable) {
            }
        }

        fun start(ctx: Context, config: String) {
            val i = Intent(ctx, IpChangerVpnService::class.java)
                .setAction(ACTION_START)
                .putExtra(EXTRA_CONFIG, config)
            ctx.startService(i)
        }

        fun stop(ctx: Context) {
            try {
                ctx.startService(Intent(ctx, IpChangerVpnService::class.java).setAction(ACTION_STOP))
            } catch (_: Throwable) {
                instance?.stopVpn()
            }
        }
    }
}
