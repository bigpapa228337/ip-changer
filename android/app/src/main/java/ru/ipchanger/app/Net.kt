package ru.ipchanger.app

import java.io.ByteArrayOutputStream
import java.net.InetSocketAddress
import java.net.Socket

/**
 * Низкоуровневые сетевые помощники.
 *
 * ВАЖНО: собственные сокеты приложения (проверка серверов, запрос публичного IP)
 * создаются через [connect]/[httpGet] и защищаются [IpChangerVpnService.protectSocket],
 * поэтому они всегда идут мимо VPN-туннеля. Запросы без защиты (protect = false)
 * идут через туннель, когда VPN включён — так проверяется IP выхода.
 */
object Net {
    fun connect(host: String, port: Int, timeoutMs: Int = 4000): Socket {
        val s = Socket()
        try {
            IpChangerVpnService.protectSocket(s)
            s.tcpNoDelay = true
            s.connect(InetSocketAddress(host, port), timeoutMs)
            s.soTimeout = timeoutMs
            return s
        } catch (e: Exception) {
            try {
                s.close()
            } catch (_: Exception) {
            }
            throw e
        }
    }

    /** Простой HTTP/1.1 GET (без TLS). protect = true — в обход VPN, false — через VPN. */
    fun httpGet(host: String, path: String, timeoutMs: Int = 5000, protect: Boolean = true): String {
        val s = Socket()
        try {
            if (protect) IpChangerVpnService.protectSocket(s)
            s.connect(InetSocketAddress(host, 80), timeoutMs)
            s.soTimeout = timeoutMs
            val req = "GET $path HTTP/1.1\r\n" +
                "Host: $host\r\n" +
                "User-Agent: Mozilla/5.0 (Linux; Android 13) IPChanger/3.0\r\n" +
                "Accept: */*\r\n" +
                "Connection: close\r\n\r\n"
            val out = s.getOutputStream()
            out.write(req.toByteArray(Charsets.UTF_8))
            out.flush()
            val raw = readAll(s)
            val text = String(raw, Charsets.ISO_8859_1)
            val idx = text.indexOf("\r\n\r\n")
            if (idx < 0) return text.trim()
            val head = text.substring(0, idx).lowercase()
            var body = text.substring(idx + 4)
            if (head.contains("transfer-encoding: chunked")) body = dechunk(body)
            return body.trim()
        } finally {
            try {
                s.close()
            } catch (_: Exception) {
            }
        }
    }

    private fun readAll(s: Socket): ByteArray {
        val buf = ByteArray(8192)
        val out = ByteArrayOutputStream()
        val inp = s.getInputStream()
        while (true) {
            val n = inp.read(buf)
            if (n < 0) break
            out.write(buf, 0, n)
            if (out.size() > 512 * 1024) break
        }
        return out.toByteArray()
    }

    private fun dechunk(body: String): String {
        val sb = StringBuilder()
        var i = 0
        try {
            while (i < body.length) {
                val nl = body.indexOf("\r\n", i)
                if (nl < 0) break
                val sizeStr = body.substring(i, nl).trim().substringBefore(';')
                val size = sizeStr.toInt(16)
                if (size <= 0) break
                val start = nl + 2
                val end = minOf(body.length, start + size)
                sb.append(body, start, end)
                i = end + 2
            }
        } catch (_: Exception) {
        }
        return sb.toString()
    }
}
