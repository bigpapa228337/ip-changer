package ru.ipchanger.app

import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.URL

/** Разобранный сервер из бесплатной подписки. */
data class Node(
    val proto: String,
    val server: String,
    val port: Int,
    val label: String,
    val sec: String,
    val net: String,
    val outbound: JSONObject,
) {
    val display: String
        get() = if (label.isNotBlank()) "$label · $server:$port" else "$proto · $server:$port"
    val key: String
        get() = "$server:$port"
    val priority: Int
        get() = when {
            proto == "vless" && sec == "reality" -> 0
            proto == "vless" && sec == "tls" -> 1
            proto == "vless" -> 2
            proto == "trojan" -> 3
            proto == "hy2" -> 4
            proto == "tuic" -> 5
            proto == "vmess" -> 6
            proto == "ss" -> 7
            else -> 8
        }
}

/**
 * Бесплатные подписки: зеркала FreeProxyList + 7 списков igareck/vpn-configs-for-russia.
 * Парсеры повторяют desktop-версию (subcore.py): VLESS (Reality/TLS), VMess, Trojan,
 * Shadowsocks, Hysteria2, TUIC и простые HTTP/SOCKS-прокси.
 */
object Subscriptions {
    private val MIRRORS = listOf(12, 23, 5, 3, 1, 14, 10, 19, 22, 20, 16, 18)
    private const val MIRROR_URL = "https://raw.githubusercontent.com/nikita29a/FreeProxyList/refs/heads/main/mirror/%d.txt"
    private const val IGARECK = "https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/Export/Base64/PROXIES_ONLY/"

    val SOURCES: List<String> = MIRRORS.map { MIRROR_URL.format(it) } + listOf(
        IGARECK + "BLACK_SS+All_RUS_base64.txt",
        IGARECK + "BLACK_VLESS_RUS_base64.txt",
        IGARECK + "BLACK_VLESS_RUS_mobile_base64.txt",
        IGARECK + "Vless-Reality-White-Lists-Rus-Mobile-base64.txt",
        IGARECK + "WHITE-CIDR-RU-all-base64.txt",
        IGARECK + "WHITE-CIDR-RU-checked-base64.txt",
        IGARECK + "WHITE-SNI-RU-all-base64.txt",
    )

    private val SS_METHODS = setOf(
        "aes-128-gcm", "aes-192-gcm", "aes-256-gcm",
        "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305",
        "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305",
        "aes-128-ctr", "aes-192-ctr", "aes-256-ctr",
        "aes-128-cfb", "aes-192-cfb", "aes-256-cfb",
        "rc4-md5", "chacha20-ietf", "xchacha20", "none",
    )

    // ------------------------------------------------------------------
    // Загрузка
    // ------------------------------------------------------------------
    private fun fetchText(url: String, timeoutMs: Int = 12000): String {
        val conn = URL(url).openConnection() as HttpURLConnection
        try {
            conn.connectTimeout = timeoutMs
            conn.readTimeout = timeoutMs
            conn.instanceFollowRedirects = true
            conn.setRequestProperty("User-Agent", "IPChanger/3.0 (Android)")
            conn.setRequestProperty("Accept", "*/*")
            val code = conn.responseCode
            if (code !in 200..299) throw RuntimeException("HTTP $code")
            return conn.inputStream.use { it.readBytes().toString(Charsets.UTF_8) }
        } finally {
            conn.disconnect()
        }
    }

    /** Скачивает все источники параллельно, возвращает список share-ссылок. */
    fun fetchLinks(log: (String) -> Unit): List<String> {
        val texts = java.util.Collections.synchronizedList(ArrayList<String>())
        val threads = ArrayList<Thread>()
        val queue = java.util.concurrent.LinkedBlockingQueue(SOURCES)
        val workers = 8
        for (i in 0 until workers) {
            val t = Thread({
                while (true) {
                    val url = queue.poll() ?: break
                    try {
                        texts.add(fetchText(url))
                    } catch (_: Throwable) {
                    }
                }
            }, "subs-$i")
            threads.add(t)
            t.start()
        }
        for (t in threads) {
            try {
                t.join(20000)
            } catch (_: InterruptedException) {
            }
        }
        val links = ArrayList<String>()
        val seen = HashSet<String>()
        for (txt in texts) {
            for (l in extractLinks(txt)) {
                if (seen.add(l)) links.add(l)
            }
        }
        log("Подписки: получено ссылок — ${links.size}")
        return links
    }

    /** Разбирает все ссылки в узлы, убирает дубли по host:port, сортирует по приоритету. */
    fun parseAll(links: List<String>): List<Node> {
        val seen = HashSet<String>()
        val nodes = ArrayList<Node>()
        for (link in links) {
            val n = try {
                parseNode(link)
            } catch (_: Throwable) {
                null
            } ?: continue
            if (seen.add(n.key)) nodes.add(n)
        }
        nodes.sortBy { it.priority }
        return nodes
    }

    // ------------------------------------------------------------------
    // Извлечение ссылок / base64
    // ------------------------------------------------------------------
    fun extractLinks(text: String): List<String> {
        val decoded = decodeSubscription(text)
        val out = ArrayList<String>()
        val seen = HashSet<String>()
        for (rawLine in decoded.split('\n')) {
            val s = rawLine.trim()
            if (s.isEmpty() || s.startsWith("#") || s.startsWith("//")) continue
            // несколько ссылок в одной строке
            val parts = Regex("\\s+(?=[a-zA-Z][a-zA-Z0-9+.-]*://)").split(s)
            for (part in parts) {
                val p = part.trim()
                if (!p.contains("://")) continue
                if (seen.add(p)) out.add(p)
            }
        }
        return out
    }

    private fun decodeSubscription(text: String): String {
        val t = text.trim()
        if (t.contains("://")) return t
        val raw = b64decodeAny(t) ?: return t
        val dec = String(raw, Charsets.UTF_8)
        return if (dec.contains("://")) dec else t
    }

    private fun b64decodeAny(s: String): ByteArray? {
        var clean = s.replace(Regex("\\s+"), "")
        if (clean.isEmpty()) return null
        clean = clean.replace('-', '+').replace('_', '/')
        val pad = (4 - clean.length % 4) % 4
        clean += "=".repeat(pad)
        return try {
            Base64.decode(clean, Base64.DEFAULT)
        } catch (_: Throwable) {
            null
        }
    }

    // ------------------------------------------------------------------
    // Разбор ссылки
    // ------------------------------------------------------------------
    private class Link(
        val scheme: String,
        val userinfo: String,
        val host: String,
        val port: Int,
        val path: String,
        val query: Map<String, String>,
        val fragment: String,
    )

    private fun pctDecode(s: String): String {
        if (!s.contains('%')) return s
        val bos = ByteArrayOutputStream()
        var i = 0
        while (i < s.length) {
            val c = s[i]
            if (c == '%' && i + 2 < s.length) {
                val v = s.substring(i + 1, i + 3).toIntOrNull(16)
                if (v != null) {
                    bos.write(v)
                    i += 3
                    continue
                }
            }
            bos.write(c.toString().toByteArray(Charsets.UTF_8))
            i++
        }
        return String(bos.toByteArray(), Charsets.UTF_8)
    }

    private fun parseQuery(q: String): Map<String, String> {
        val map = HashMap<String, String>()
        if (q.isEmpty()) return map
        for (part in q.split('&')) {
            if (part.isEmpty()) continue
            val eq = part.indexOf('=')
            val k = pctDecode(if (eq >= 0) part.substring(0, eq) else part)
            val v = pctDecode(if (eq >= 0) part.substring(eq + 1) else "")
            if (!map.containsKey(k)) map[k] = v
        }
        return map
    }

    private fun parseLink(link: String): Link? {
        val sep = link.indexOf("://")
        if (sep <= 0) return null
        val scheme = link.substring(0, sep).lowercase()
        var rest = link.substring(sep + 3)
        var fragment = ""
        val hash = rest.indexOf('#')
        if (hash >= 0) {
            fragment = pctDecode(rest.substring(hash + 1))
            rest = rest.substring(0, hash)
        }
        var query = ""
        val qm = rest.indexOf('?')
        if (qm >= 0) {
            query = rest.substring(qm + 1)
            rest = rest.substring(0, qm)
        }
        val slash = rest.indexOf('/')
        val authority = if (slash >= 0) rest.substring(0, slash) else rest
        val path = if (slash >= 0) rest.substring(slash) else ""
        var userinfo = ""
        var hostport = authority
        val at = authority.lastIndexOf('@')
        if (at >= 0) {
            userinfo = pctDecode(authority.substring(0, at))
            hostport = authority.substring(at + 1)
        }
        val host: String
        val portStr: String
        if (hostport.startsWith("[")) {
            val e = hostport.indexOf(']')
            if (e < 0) return null
            host = hostport.substring(1, e)
            portStr = if (e + 1 < hostport.length && hostport[e + 1] == ':') hostport.substring(e + 2) else ""
        } else {
            val c = hostport.lastIndexOf(':')
            if (c >= 0) {
                host = hostport.substring(0, c)
                portStr = hostport.substring(c + 1)
            } else {
                host = hostport
                portStr = ""
            }
        }
        val port = portStr.toIntOrNull() ?: return null
        if (host.isBlank() || port !in 1..65535) return null
        return Link(scheme, userinfo, host, port, path, parseQuery(query), fragment)
    }

    private fun splitHostPort(s: String): Pair<String, Int>? {
        val t = s.trim().trimEnd('/')
        if (t.isEmpty()) return null
        if (t.startsWith("[")) {
            val e = t.indexOf(']')
            if (e < 0) return null
            val host = t.substring(1, e)
            val port = if (e + 1 < t.length && t[e + 1] == ':') t.substring(e + 2).toIntOrNull() else null
            return if (port != null && port in 1..65535) Pair(host, port) else null
        }
        val c = t.lastIndexOf(':')
        if (c < 0) return null
        val host = t.substring(0, c)
        val port = t.substring(c + 1).toIntOrNull() ?: return null
        return if (host.isNotBlank() && port in 1..65535) Pair(host, port) else null
    }

    // ------------------------------------------------------------------
    // Построение outbound-объектов sing-box
    // ------------------------------------------------------------------
    private fun isTrue(v: String?): Boolean = v == "1" || v == "true"

    private fun tls(
        sni: String,
        fp: String?,
        alpn: String?,
        insecure: Boolean,
        realityPbk: String?,
        realitySid: String?,
    ): JSONObject {
        val t = JSONObject()
        t.put("enabled", true)
        t.put("server_name", sni)
        if (!fp.isNullOrBlank()) {
            t.put("utls", JSONObject().put("enabled", true).put("fingerprint", fp))
        } else if (realityPbk != null) {
            t.put("utls", JSONObject().put("enabled", true).put("fingerprint", "chrome"))
        }
        if (!alpn.isNullOrBlank()) {
            val arr = JSONArray()
            for (a in alpn.split(',')) if (a.isNotBlank()) arr.put(a.trim())
            if (arr.length() > 0) t.put("alpn", arr)
        }
        if (realityPbk != null) {
            t.put(
                "reality",
                JSONObject().put("enabled", true).put("public_key", realityPbk)
                    .put("short_id", realitySid ?: "")
            )
        } else if (insecure) {
            t.put("insecure", true)
        }
        return t
    }

    private fun wsTransport(path: String, host: String): JSONObject {
        val tr = JSONObject().put("type", "ws").put("path", path.ifEmpty { "/" })
        if (host.isNotBlank()) tr.put("headers", JSONObject().put("Host", host))
        return tr
    }

    private fun parseVless(link: String): Node? {
        val u = parseLink(link) ?: return null
        val uuid = u.userinfo
        if (uuid.isBlank()) return null
        val q = u.query
        val sec = (q["security"] ?: "").lowercase()
        val net = (q["type"] ?: "tcp").lowercase()
        if (net in setOf("xhttp", "splithttp", "kcp", "quic", "http3")) return null
        val ob = JSONObject()
            .put("type", "vless").put("tag", "proxy")
            .put("server", u.host).put("server_port", u.port).put("uuid", uuid)
        val flow = q["flow"]
        if (flow == "xtls-rprx-vision" || flow == "xtls-rprx-vision-udp443") ob.put("flow", flow)
        if (sec == "reality" || sec == "tls") {
            val sni = q["sni"] ?: q["peer"] ?: q["host"] ?: u.host
            val pbk = if (sec == "reality") q["pbk"] else null
            if (sec == "reality" && pbk.isNullOrBlank()) return null
            val insecure = (isTrue(q["allowInsecure"]) || isTrue(q["insecure"]))
            ob.put("tls", tls(sni, q["fp"], q["alpn"], insecure, pbk, q["sid"] ?: ""))
        }
        when (net) {
            "ws" -> ob.put("transport", wsTransport(q["path"] ?: "/", q["host"] ?: ""))
            "httpupgrade" -> {
                val tr = JSONObject().put("type", "httpupgrade").put("path", q["path"] ?: "/")
                if (!q["host"].isNullOrBlank()) tr.put("headers", JSONObject().put("Host", q["host"]))
                ob.put("transport", tr)
            }
            "http", "h2" -> {
                val tr = JSONObject().put("type", "http").put("path", q["path"] ?: "/")
                if (!q["host"].isNullOrBlank()) tr.put("host", JSONArray().put(q["host"]))
                ob.put("transport", tr)
            }
            "grpc" -> ob.put("transport", JSONObject().put("type", "grpc").put("service_name", q["serviceName"] ?: ""))
            "tcp", "raw", "" -> {
                if ((q["headerType"] ?: "").lowercase() == "http") {
                    ob.put(
                        "transport",
                        JSONObject().put("type", "http").put("path", JSONArray().put(q["path"] ?: "/"))
                            .put("host", JSONArray().put(q["host"] ?: u.host))
                    )
                }
            }
            else -> return null
        }
        return Node("vless", u.host, u.port, u.fragment, sec.ifEmpty { "none" }, net, ob)
    }

    private fun parseVmess(link: String): Node? {
        val sep = link.indexOf("://")
        if (sep < 0) return null
        var body = link.substring(sep + 3)
        val hash = body.indexOf('#')
        if (hash >= 0) body = body.substring(0, hash)
        val raw = b64decodeAny(body) ?: return null
        val d = try {
            JSONObject(String(raw, Charsets.UTF_8))
        } catch (_: Throwable) {
            return null
        }
        val server = d.optString("add", "").trim()
        val port = d.optString("port", "").trim().toIntOrNull() ?: return null
        val uuid = d.optString("id", "").trim()
        if (server.isEmpty() || port !in 1..65535 || uuid.isEmpty()) return null
        val net = d.optString("net", "tcp").lowercase()
        if (net in setOf("kcp", "quic", "xhttp")) return null
        val tlsFlag = d.optString("tls", "").lowercase()
        val aid = d.optString("aid", "0").trim().toIntOrNull() ?: 0
        val ob = JSONObject()
            .put("type", "vmess").put("tag", "proxy")
            .put("server", server).put("server_port", port).put("uuid", uuid)
            .put("security", d.optString("scy", d.optString("security", "auto")).ifEmpty { "auto" })
            .put("alter_id", aid)
        if (tlsFlag == "tls" || tlsFlag == "reality") {
            val sni = d.optString("sni", "").ifEmpty { d.optString("host", "").ifEmpty { server } }
            val pbk = if (tlsFlag == "reality") d.optString("pbk", "").ifEmpty { null } else null
            val insecure = tlsFlag == "tls" && isTrue(d.optString("allowInsecure", ""))
            ob.put(
                "tls",
                tls(sni, d.optString("fp", ""), d.optString("alpn", ""), insecure, pbk, d.optString("sid", ""))
            )
        }
        val path = d.optString("path", "/").ifEmpty { "/" }
        val host = d.optString("host", "")
        when (net) {
            "ws" -> ob.put("transport", wsTransport(path, host))
            "httpupgrade" -> {
                val tr = JSONObject().put("type", "httpupgrade").put("path", path)
                if (host.isNotBlank()) tr.put("headers", JSONObject().put("Host", host))
                ob.put("transport", tr)
            }
            "grpc" -> ob.put("transport", JSONObject().put("type", "grpc").put("service_name", path))
            "h2", "http" -> ob.put(
                "transport",
                JSONObject().put("type", "http").put("path", path)
                    .put("host", if (host.isNotBlank()) JSONArray().put(host) else JSONArray())
            )
            "tcp", "raw" -> {
                if (d.optString("type", "").lowercase() == "http") {
                    ob.put(
                        "transport",
                        JSONObject().put("type", "http").put("path", JSONArray().put(path))
                            .put("host", if (host.isNotBlank()) JSONArray().put(host) else JSONArray())
                    )
                }
            }
            else -> return null
        }
        return Node("vmess", server, port, d.optString("ps", ""), tlsFlag.ifEmpty { "none" }, net, ob)
    }

    private fun parseTrojan(link: String): Node? {
        val u = parseLink(link) ?: return null
        if (u.userinfo.isBlank()) return null
        val q = u.query
        val sec = (q["security"] ?: "tls").lowercase()
        val t = JSONObject().put("enabled", sec != "none")
        if (sec != "none") {
            t.put("server_name", q["sni"] ?: q["peer"] ?: q["host"] ?: u.host)
            if (!q["fp"].isNullOrBlank()) t.put("utls", JSONObject().put("enabled", true).put("fingerprint", q["fp"]))
            if (!q["alpn"].isNullOrBlank()) {
                val arr = JSONArray()
                for (a in q["alpn"]!!.split(',')) if (a.isNotBlank()) arr.put(a.trim())
                if (arr.length() > 0) t.put("alpn", arr)
            }
            if ((isTrue(q["allowInsecure"]) || isTrue(q["insecure"]))) t.put("insecure", true)
        }
        val ob = JSONObject()
            .put("type", "trojan").put("tag", "proxy")
            .put("server", u.host).put("server_port", u.port).put("password", u.userinfo).put("tls", t)
        val net = (q["type"] ?: "tcp").lowercase()
        when (net) {
            "ws" -> ob.put("transport", wsTransport(q["path"] ?: "/", q["host"] ?: ""))
            "grpc" -> ob.put("transport", JSONObject().put("type", "grpc").put("service_name", q["serviceName"] ?: ""))
            "tcp", "raw", "" -> {}
            else -> return null
        }
        return Node("trojan", u.host, u.port, u.fragment, sec, net, ob)
    }

    private fun parseSs(link: String): Node? {
        val sep = link.indexOf("://")
        if (sep < 0) return null
        var body = link.substring(sep + 3)
        var frag = ""
        val hash = body.indexOf('#')
        if (hash >= 0) {
            frag = pctDecode(body.substring(hash + 1))
            body = body.substring(0, hash)
        }
        val qm = body.indexOf('?')
        if (qm >= 0) {
            val query = body.substring(qm + 1)
            body = body.substring(0, qm)
            if (query.contains("plugin=")) return null
        }
        val method: String
        val pw: String
        val hostport: String
        val at = body.lastIndexOf('@')
        if (at >= 0) {
            var userinfo = body.substring(0, at)
            hostport = body.substring(at + 1)
            if (!userinfo.contains(':')) {
                val raw = b64decodeAny(userinfo) ?: return null
                userinfo = String(raw, Charsets.UTF_8)
            }
            val c = userinfo.indexOf(':')
            if (c < 0) return null
            method = userinfo.substring(0, c).trim().lowercase()
            pw = userinfo.substring(c + 1)
        } else {
            val raw = b64decodeAny(body) ?: return null
            val dec = String(raw, Charsets.UTF_8)
            val a = dec.lastIndexOf('@')
            if (a < 0) return null
            val creds = dec.substring(0, a)
            hostport = dec.substring(a + 1)
            val c = creds.indexOf(':')
            if (c < 0) return null
            method = creds.substring(0, c).trim().lowercase()
            pw = creds.substring(c + 1)
        }
        val hp = splitHostPort(hostport) ?: return null
        if (method !in SS_METHODS) return null
        val ob = JSONObject()
            .put("type", "shadowsocks").put("tag", "proxy")
            .put("server", hp.first).put("server_port", hp.second)
            .put("method", method).put("password", pw)
        return Node("ss", hp.first, hp.second, frag, method, "-", ob)
    }

    private fun parseHy2(link: String): Node? {
        val u = parseLink(link) ?: return null
        val q = u.query
        var pw = u.userinfo
        if (pw.isBlank()) pw = q["auth"] ?: q["password"] ?: ""
        if (pw.isBlank()) return null
        val t = JSONObject().put("enabled", true)
            .put("server_name", q["sni"] ?: q["peer"] ?: u.host)
        if (isTrue(q["insecure"]) || isTrue(q["allowInsecure"])) t.put("insecure", true)
        if (!q["alpn"].isNullOrBlank()) {
            val arr = JSONArray()
            for (a in q["alpn"]!!.split(',')) if (a.isNotBlank()) arr.put(a.trim())
            if (arr.length() > 0) t.put("alpn", arr)
        }
        val ob = JSONObject()
            .put("type", "hysteria2").put("tag", "proxy")
            .put("server", u.host).put("server_port", u.port).put("password", pw).put("tls", t)
        if ((q["obfs"] ?: "").lowercase() == "salamander" && !q["obfs-password"].isNullOrBlank()) {
            ob.put("obfs", JSONObject().put("type", "salamander").put("password", q["obfs-password"]))
        }
        for ((key, sk) in listOf("upmbps" to "up_mbps", "downmbps" to "down_mbps")) {
            val v = q[key]?.toDoubleOrNull()
            if (v != null) ob.put(sk, v.toInt())
        }
        return Node("hy2", u.host, u.port, u.fragment, "tls", "quic", ob)
    }

    private fun parseTuic(link: String): Node? {
        val u = parseLink(link) ?: return null
        val c = u.userinfo.indexOf(':')
        if (c <= 0 || c >= u.userinfo.length - 1) return null
        val uuid = u.userinfo.substring(0, c)
        val pw = u.userinfo.substring(c + 1)
        val q = u.query
        val t = JSONObject().put("enabled", true).put("server_name", q["sni"] ?: u.host)
        if (!q["alpn"].isNullOrBlank()) {
            val arr = JSONArray()
            for (a in q["alpn"]!!.split(',')) if (a.isNotBlank()) arr.put(a.trim())
            if (arr.length() > 0) t.put("alpn", arr)
        }
        if ((isTrue(q["allow_insecure"]) || isTrue(q["insecure"]))) t.put("insecure", true)
        val ob = JSONObject()
            .put("type", "tuic").put("tag", "proxy")
            .put("server", u.host).put("server_port", u.port)
            .put("uuid", uuid).put("password", pw).put("tls", t)
        if (!q["congestion_control"].isNullOrBlank()) ob.put("congestion_control", q["congestion_control"])
        if (!q["udp_relay_mode"].isNullOrBlank()) ob.put("udp_relay_mode", q["udp_relay_mode"])
        return Node("tuic", u.host, u.port, u.fragment, "tls", "quic", ob)
    }

    private fun parsePlainProxy(link: String): Node? {
        val u = parseLink(link) ?: return null
        val scheme = u.scheme
        if (scheme !in setOf("http", "https", "socks", "socks5", "socks5h")) return null
        val ob = JSONObject()
        if (scheme.startsWith("socks")) {
            ob.put("type", "socks").put("tag", "proxy")
                .put("server", u.host).put("server_port", u.port).put("version", "5")
        } else {
            ob.put("type", "http").put("tag", "proxy")
                .put("server", u.host).put("server_port", u.port)
            if (scheme == "https") {
                ob.put("tls", JSONObject().put("enabled", true).put("server_name", u.host).put("insecure", true))
            }
        }
        if (u.userinfo.isNotBlank()) {
            val c = u.userinfo.indexOf(':')
            if (c >= 0) {
                ob.put("username", u.userinfo.substring(0, c))
                ob.put("password", u.userinfo.substring(c + 1))
            } else {
                ob.put("username", u.userinfo)
            }
        }
        return Node(scheme, u.host, u.port, u.fragment, "none", "-", ob)
    }

    fun parseNode(link: String): Node? {
        val sep = link.indexOf("://")
        if (sep <= 0) return null
        val scheme = link.substring(0, sep).lowercase()
        return when (scheme) {
            "vless" -> parseVless(link)
            "vmess" -> parseVmess(link)
            "trojan" -> parseTrojan(link)
            "ss" -> parseSs(link)
            "hy2", "hysteria2" -> parseHy2(link)
            "tuic" -> parseTuic(link)
            "http", "https", "socks", "socks5", "socks5h" -> parsePlainProxy(link)
            else -> null
        }
    }
}
