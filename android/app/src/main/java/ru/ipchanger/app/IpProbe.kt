package ru.ipchanger.app

import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/** Проверка публичного IP и доступности серверов. */
object IpProbe {
    private val IP_HOSTS = listOf(
        "api.ipify.org" to "/",
        "ifconfig.me" to "/ip",
        "icanhazip.com" to "/",
        "ipinfo.io" to "/ip",
    )
    private val IPV4 = Regex("^(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})$")

    private fun parseIp(body: String): String? {
        for (line in body.lineSequence()) {
            val t = line.trim()
            val m = IPV4.matchEntire(t) ?: continue
            if (m.groupValues.drop(1).all { (it.toIntOrNull() ?: 999) in 0..255 }) return t
        }
        return null
    }

    /**
     * Публичный IP.
     * protect = true  — сокет в обход VPN (реальный IP провайдера);
     * protect = false — через VPN-туннель (IP выхода), если VPN включён.
     */
    fun publicIp(protect: Boolean, timeoutMs: Int = 5000): String? {
        for ((host, path) in IP_HOSTS) {
            try {
                val ip = parseIp(Net.httpGet(host, path, timeoutMs, protect))
                if (ip != null) return ip
            } catch (_: Throwable) {
            }
        }
        return null
    }

    fun tcpAlive(host: String, port: Int, timeoutMs: Int = 3500): Boolean {
        return try {
            Net.connect(host, port, timeoutMs).use { true }
        } catch (_: Throwable) {
            false
        }
    }

    /**
     * Параллельно проверяет TCP-доступность серверов (до maxProbe) и возвращает
     * первые «живые» узлы (не более want) в порядке ответа.
     */
    fun probeAlive(nodes: List<Node>, maxProbe: Int, want: Int, workers: Int = 16): List<Node> {
        val list = nodes.take(maxProbe)
        if (list.isEmpty()) return emptyList()
        val pool = Executors.newFixedThreadPool(workers)
        val queue = LinkedBlockingQueue<Node>()
        try {
            for (n in list) {
                pool.submit {
                    try {
                        if (tcpAlive(n.server, n.port)) queue.offer(n)
                    } catch (_: Throwable) {
                    }
                }
            }
            val alive = ArrayList<Node>()
            val deadline = System.currentTimeMillis() + 12000
            while (alive.size < want) {
                val left = deadline - System.currentTimeMillis()
                if (left <= 0) break
                val n = queue.poll(left, TimeUnit.MILLISECONDS) ?: break
                alive.add(n)
            }
            return alive
        } catch (_: InterruptedException) {
            return emptyList()
        } finally {
            pool.shutdownNow()
        }
    }
}
